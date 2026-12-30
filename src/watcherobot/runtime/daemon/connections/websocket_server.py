"""External desktop and hardware WebSocket listener owned by Daemon."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from watcherobot.runtime.daemon.port_diagnostics import (
    PortConflictInfo,
    RuntimePortConflictError,
    classify_port_bind_error,
    diagnose_port_conflict,
)

from watcherobot.runtime.daemon.connections.registry import (
    ClientRoleLockedError,
    ExternalClientRole,
    ExternalConnection,
    ExternalConnectionRegistry,
    InvalidClientRoleError,
)
from watcherobot.runtime.daemon.pairing.protocol import (
    DeviceSessionEnd,
    HardwareHello,
    LAN_PAIRING_HELLO_VERSIONS,
    LAN_PAIRING_PROTOCOL,
    PairingProtocolError,
    build_hardware_hello_ack,
    build_hardware_hello_nack,
    parse_device_mode,
    parse_device_session_end,
    parse_hardware_hello,
)
from watcherobot.runtime.daemon.pairing.session import PairingSessionError
from watcherobot.runtime.daemon.routing.raw import RawFrameRouter

_LOGGER = logging.getLogger(__name__)

HardwareHelloAuthorizer = Callable[
    [HardwareHello, str],
    Awaitable[None] | None,
]
DeviceDisconnectListener = Callable[[str], Awaitable[None] | None]
DeviceSessionEndListener = Callable[
    [DeviceSessionEnd, str],
    Awaitable[None] | None,
]
DeviceModeListener = Callable[
    [str, str],
    Awaitable[None] | None,
]
BusinessFrameListener = Callable[
    [ExternalConnection, str | bytes],
    Awaitable[None] | None,
]
ExternalDisconnectListener = Callable[
    [ExternalConnection],
    Awaitable[None] | None,
]


class ExternalWebSocketServer:
    """Accept external clients and route non-control frames unchanged."""

    CLOSE_ROLE_REQUIRED = 4401
    CLOSE_INVALID_ROLE = 4403
    CLOSE_ROLE_LOCKED = 4409
    CLOSE_PAIRING_SESSION_REQUIRED = 4410
    CLOSE_PAIRING_CREDENTIAL_INVALID = 4411
    CLOSE_DEVICE_SLOT_OCCUPIED = 4412
    CLOSE_PAIRING_PROTOCOL_MISMATCH = 4413
    CLOSE_DESKTOP_LOOPBACK_REQUIRED = 4414

    DEVICE_PING_INTERVAL = 3.0
    DEVICE_PING_TIMEOUT = 5.0

    def __init__(
        self,
        *,
        host: str,
        port: int,
        registry: ExternalConnectionRegistry | None = None,
        router: RawFrameRouter | None = None,
        hardware_hello_authorizer: HardwareHelloAuthorizer | None = None,
        device_disconnect_listener: DeviceDisconnectListener | None = None,
        device_session_end_listener: DeviceSessionEndListener | None = None,
        device_mode_listener: DeviceModeListener | None = None,
        business_frame_listener: BusinessFrameListener | None = None,
        external_disconnect_listener: ExternalDisconnectListener | None = None,
        hello_timeout_seconds: float = 5.0,
        event_logger: Callable[[str], object] | None = None,
        fallback_ports: Sequence[int] = (),
    ) -> None:
        if hello_timeout_seconds <= 0:
            raise ValueError("hello_timeout_seconds must be positive")
        self._host = host
        self._requested_port = port
        self._fallback_ports = tuple(
            candidate for candidate in fallback_ports if candidate != port
        )
        self._bound_port: int | None = None
        self.registry = registry or ExternalConnectionRegistry()
        self.router = router or RawFrameRouter(self.registry)
        self._hardware_hello_authorizer = hardware_hello_authorizer
        self._device_disconnect_listener = device_disconnect_listener
        self._device_session_end_listener = device_session_end_listener
        self._device_mode_listener = device_mode_listener
        self._business_frame_listener = business_frame_listener
        self._external_disconnect_listener = external_disconnect_listener
        self._hello_timeout_seconds = hello_timeout_seconds
        self._event_logger = event_logger
        self._server: Server | None = None

    def _record_connection_event(self, message: str) -> None:
        if self._event_logger is not None:
            try:
                self._event_logger(message)
            except Exception:
                # Observability must never change connection or routing behavior.
                pass

    @property
    def url(self) -> str:
        if self._bound_port is None:
            raise RuntimeError("external WebSocket server is not running")
        return f"ws://{self._host}:{self._bound_port}"

    @property
    def bound_port(self) -> int:
        if self._bound_port is None:
            raise RuntimeError("external WebSocket server is not running")
        return self._bound_port

    async def start(self) -> None:
        if self._server is not None:
            return
        candidates = (self._requested_port, *self._fallback_ports)
        primary_conflict: PortConflictInfo | None = None
        for index, candidate_port in enumerate(candidates):
            try:
                self._server = await serve(
                    self._handle_connection,
                    self._host,
                    candidate_port,
                    max_size=None,
                    # On macOS SO_REUSEADDR lets a wildcard bind succeed even
                    # when a specific interface already owns this TCP port.
                    # Surface EADDRINUSE so pairing advertises a usable fallback.
                    reuse_address=False if sys.platform == "darwin" else None,
                )
            except OSError as exc:
                if classify_port_bind_error(exc) is None:
                    raise
                if index == 0:
                    primary_conflict = diagnose_port_conflict(
                        candidate_port,
                        protocol="tcp",
                        service="external_websocket",
                        exc=exc,
                    )
                if index + 1 < len(candidates):
                    continue
                final_conflict = primary_conflict or diagnose_port_conflict(
                    candidate_port,
                    protocol="tcp",
                    service="external_websocket",
                    exc=exc,
                )
                raise RuntimePortConflictError(final_conflict) from exc
            sockets = self._server.sockets
            if not sockets:
                await self.stop()
                raise RuntimeError("external WebSocket server has no listening socket")
            self._bound_port = int(next(iter(sockets)).getsockname()[1])
            if primary_conflict is not None:
                self._record_connection_event(
                    f"External WebSocket port {primary_conflict.port} unavailable "
                    f"({primary_conflict.summary()}); fell back to port {self._bound_port}"
                )
            return

    async def stop(self) -> None:
        await self.registry.close_all(
            code=1001,
            reason="Daemon external WebSocket server stopping",
        )
        server = self._server
        self._server = None
        self._bound_port = None
        if server is not None:
            server.close()
            await server.wait_closed()

    @staticmethod
    async def _probe_device(websocket: ServerConnection) -> None:
        pong = await websocket.ping()
        await pong

    async def _watch_device(self, websocket: ServerConnection) -> None:
        try:
            while True:
                await asyncio.sleep(self.DEVICE_PING_INTERVAL)
                await asyncio.wait_for(self._probe_device(websocket), self.DEVICE_PING_TIMEOUT)
        except asyncio.TimeoutError:
            # A silent peer cannot complete a graceful close. Release the device
            # through the normal connection handler without another close timeout.
            self._record_connection_event("Device WebSocket ping timeout")
            transport = getattr(websocket, "transport", None)
            if transport is not None:
                transport.abort()
        except OSError as exc:
            self._record_connection_event(f"Device WebSocket ping failed ({exc})")
            transport = getattr(websocket, "transport", None)
            if transport is not None:
                transport.abort()
        except ConnectionClosed:
            pass

    async def _handle_connection(self, websocket: ServerConnection) -> None:
        watchdog = None
        connection = self.registry.add(websocket)
        self._record_connection_event(f"WebSocket connection opened (peer_ip={self._peer_ip(websocket)})")
        try:
            try:
                try:
                    first_frame = await asyncio.wait_for(
                        websocket.recv(),
                        timeout=self._hello_timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    self._record_connection_event(
                        f"Client hello timeout (peer_ip={self._peer_ip(websocket)})"
                    )
                    await websocket.send(
                        json.dumps(
                            build_hardware_hello_nack(
                                code=401,
                                error="client_hello_required",
                            ),
                            separators=(",", ":"),
                        )
                    )
                    await websocket.close(
                        code=self.CLOSE_ROLE_REQUIRED,
                        reason="sys.client.hello timeout",
                    )
                    return
                if not await self._handle_hello(connection, first_frame):
                    self._record_connection_event(
                        f"Client hello not accepted (peer_ip={self._peer_ip(websocket)})"
                    )
                    return

                if connection.role is ExternalClientRole.DEVICE:
                    watchdog = asyncio.create_task(self._watch_device(websocket))

                async for frame in websocket:
                    if self._is_control_message(frame, "sys.client.hello"):
                        await websocket.close(
                            code=self.CLOSE_ROLE_LOCKED,
                            reason="client role is already locked",
                        )
                        return
                    if self._is_control_message(frame, "sys.ping"):
                        await websocket.send(
                            json.dumps(
                                {
                                    "type": "sys.pong",
                                    "code": 0,
                                    "data": {},
                                },
                                separators=(",", ":"),
                            )
                        )
                        continue
                    if (
                        connection.role is ExternalClientRole.DEVICE
                        and self._is_control_message(
                            frame,
                            "sys.device.session.end",
                        )
                    ):
                        await self._handle_device_session_end(connection, frame)
                        return
                    if (
                        connection.role is ExternalClientRole.DEVICE
                        and self._is_control_message(
                            frame,
                            "sys.device.mode",
                        )
                    ):
                        await self._handle_device_mode(connection, frame)
                        continue

                    if self._business_frame_listener is not None:
                        result = self._business_frame_listener(
                            connection,
                            frame,
                        )
                        if inspect.isawaitable(result):
                            await result
                    try:
                        await self.router.route_external(connection, frame)
                    except ConnectionClosed as exc:
                        _LOGGER.debug(
                            "Ignored downstream ConnectionClosed while routing external %s frame (%s)",
                            connection.role.value,
                            type(exc).__name__,
                        )
                        continue
            except ConnectionClosed:
                pass
        finally:
            if watchdog is not None:
                watchdog.cancel()
                await asyncio.gather(watchdog, return_exceptions=True)
            removed = self.registry.remove(websocket)
            if (
                removed is not None
                and self._external_disconnect_listener is not None
            ):
                result = self._external_disconnect_listener(removed)
                if inspect.isawaitable(result):
                    await result
            if (
                removed is not None
                and removed.role is ExternalClientRole.DEVICE
                and self._device_disconnect_listener is not None
            ):
                result = self._device_disconnect_listener(
                    self._peer_ip(websocket),
                )
                if inspect.isawaitable(result):
                    await result

    async def _handle_device_mode(
        self,
        connection: ExternalConnection,
        frame: str | bytes,
    ) -> None:
        try:
            firmware_mode = parse_device_mode(frame)
        except PairingProtocolError:
            await connection.websocket.send(
                json.dumps(
                    {
                        "type": "sys.nack",
                        "code": 400,
                        "data": {
                            "type": "sys.device.mode",
                            "error": "invalid_device_mode",
                        },
                    },
                    separators=(",", ":"),
                )
            )
            return

        if self._device_mode_listener is not None:
            result = self._device_mode_listener(
                firmware_mode,
                self._peer_ip(connection.websocket),
            )
            if inspect.isawaitable(result):
                await result
        await connection.websocket.send(
            json.dumps(
                {
                    "type": "sys.ack",
                    "code": 0,
                    "data": {
                        "type": "sys.device.mode",
                        "firmware_mode": firmware_mode,
                    },
                },
                separators=(",", ":"),
            )
        )

    async def _handle_device_session_end(
        self,
        connection: ExternalConnection,
        frame: str | bytes,
    ) -> None:
        try:
            message = parse_device_session_end(frame)
        except PairingProtocolError:
            await connection.websocket.send(
                json.dumps(
                    {
                        "type": "sys.nack",
                        "code": 400,
                        "data": {
                            "type": "sys.device.session.end",
                            "error": "invalid_session_end",
                        },
                    },
                    separators=(",", ":"),
                )
            )
            return

        listener = self._device_session_end_listener
        if listener is None:
            await connection.websocket.send(
                json.dumps(
                    {
                        "type": "sys.nack",
                        "code": 500,
                        "data": {
                            "type": "sys.device.session.end",
                            "error": "internal_error",
                        },
                    },
                    separators=(",", ":"),
                )
            )
            return
        try:
            result = listener(
                message,
                self._peer_ip(connection.websocket),
            )
            if inspect.isawaitable(result):
                await result
        except PairingSessionError as exc:
            await connection.websocket.send(
                json.dumps(
                    {
                        "type": "sys.nack",
                        "code": 401,
                        "data": {
                            "type": "sys.device.session.end",
                            "error": exc.code,
                        },
                    },
                    separators=(",", ":"),
                )
            )
            return

        await connection.websocket.send(
            json.dumps(
                {
                    "type": "sys.ack",
                    "code": 0,
                    "data": {"type": "sys.device.session.end"},
                },
                separators=(",", ":"),
            )
        )
        await connection.websocket.close(
            code=1000,
            reason="device session ended",
        )

    async def _handle_hello(
        self,
        connection: ExternalConnection,
        frame: str | bytes,
    ) -> bool:
        payload = self._parse_control_payload(frame, "sys.client.hello")
        if payload is None:
            await connection.websocket.close(
                code=self.CLOSE_ROLE_REQUIRED,
                reason="sys.client.hello is required",
            )
            return False
        declared_role = str(payload.get("role", "")).strip().lower()
        hardware_ack: dict[str, object] | None = None
        if (
            declared_role == ExternalClientRole.DESKTOP.value
            and not self.is_loopback_address(self._peer_ip(connection.websocket))
        ):
            await connection.websocket.send(
                json.dumps(
                    {
                        "type": "sys.nack",
                        "code": 403,
                        "data": {
                            "type": "sys.client.hello",
                            "error": "desktop_loopback_required",
                        },
                    },
                    separators=(",", ":"),
                )
            )
            await connection.websocket.close(
                code=self.CLOSE_DESKTOP_LOOPBACK_REQUIRED,
                reason="desktop clients must use loopback",
            )
            return False
        if declared_role == ExternalClientRole.DEVICE.value:
            if self._hardware_hello_authorizer is None:
                await self._reject_hardware_hello(
                    connection,
                    code=401,
                    error="pairing_session_required",
                    close_code=self.CLOSE_PAIRING_SESSION_REQUIRED,
                )
                return False
            try:
                hello = parse_hardware_hello(frame)
            except PairingProtocolError:
                protocol_matches = (
                    payload.get("pairing_protocol") == LAN_PAIRING_PROTOCOL
                    and payload.get("pairing_version") in LAN_PAIRING_HELLO_VERSIONS
                )
                if protocol_matches:
                    error = "pairing_credential_invalid"
                    code = 401
                    close_code = self.CLOSE_PAIRING_CREDENTIAL_INVALID
                else:
                    error = "pairing_protocol_mismatch"
                    code = 426
                    close_code = self.CLOSE_PAIRING_PROTOCOL_MISMATCH
                await self._reject_hardware_hello(
                    connection,
                    code=code,
                    error=error,
                    close_code=close_code,
                )
                return False
            try:
                result = self._hardware_hello_authorizer(
                    hello,
                    self._peer_ip(connection.websocket),
                )
                if inspect.isawaitable(result):
                    await result
            except PairingSessionError as exc:
                code, close_code = self._pairing_error_transport(exc.code)
                await self._reject_hardware_hello(
                    connection,
                    code=code,
                    error=exc.code,
                    close_code=close_code,
                )
                return False
            hardware_ack = build_hardware_hello_ack()
        try:
            role = self.registry.declare_role(
                connection,
                role=payload.get("role", ""),
            )
        except InvalidClientRoleError:
            await connection.websocket.close(
                code=self.CLOSE_INVALID_ROLE,
                reason="invalid client role",
            )
            return False
        except ClientRoleLockedError:
            await connection.websocket.close(
                code=self.CLOSE_ROLE_LOCKED,
                reason="client role is already locked",
            )
            return False

        if role is ExternalClientRole.DEVICE:
            assert hardware_ack is not None
            acknowledgement = hardware_ack
        else:
            acknowledgement = {
                "type": "sys.ack",
                "code": 0,
                "data": {
                    "type": "sys.client.hello",
                    "role": role.value,
                },
            }
        await connection.websocket.send(
            json.dumps(
                acknowledgement,
                separators=(",", ":"),
            )
        )
        return True

    async def _reject_hardware_hello(
        self,
        connection: ExternalConnection,
        *,
        code: int,
        error: str,
        close_code: int,
    ) -> None:
        self._record_connection_event(
            f"Hardware hello rejected (peer_ip={self._peer_ip(connection.websocket)}, "
            f"error={error}, close_code={close_code})"
        )
        await connection.websocket.send(
            json.dumps(
                build_hardware_hello_nack(code=code, error=error),
                separators=(",", ":"),
            )
        )
        await connection.websocket.close(
            code=close_code,
            reason=error,
        )

    @classmethod
    def _pairing_error_transport(cls, error: str) -> tuple[int, int]:
        if error == "pairing_credential_invalid":
            return 401, cls.CLOSE_PAIRING_CREDENTIAL_INVALID
        if error == "device_slot_occupied":
            return 409, cls.CLOSE_DEVICE_SLOT_OCCUPIED
        if error == "pairing_protocol_mismatch":
            return 426, cls.CLOSE_PAIRING_PROTOCOL_MISMATCH
        return 401, cls.CLOSE_PAIRING_SESSION_REQUIRED

    @staticmethod
    def _peer_ip(websocket: ServerConnection) -> str:
        remote = websocket.remote_address
        if isinstance(remote, tuple) and remote:
            return str(remote[0])
        return ""

    @staticmethod
    def is_loopback_address(address: str) -> bool:
        try:
            return ipaddress.ip_address(address).is_loopback
        except ValueError:
            return False

    @classmethod
    def _is_control_message(cls, frame: str | bytes, expected_type: str) -> bool:
        return cls._parse_control_payload(frame, expected_type) is not None

    @staticmethod
    def _parse_control_payload(
        frame: str | bytes,
        expected_type: str,
    ) -> dict[str, Any] | None:
        if not isinstance(frame, str):
            return None
        try:
            message = json.loads(frame)
        except json.JSONDecodeError:
            return None
        if (
            not isinstance(message, dict)
            or message.get("type") != expected_type
            or not isinstance(message.get("data"), dict)
        ):
            return None
        return dict(message["data"])
