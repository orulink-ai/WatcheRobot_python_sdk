"""Composition root for Daemon connection and Application runtime modules."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from websockets.exceptions import ConnectionClosed

from watcherobot.runtime.daemon.application.bridge import ChannelNotConnectedError
from watcherobot.runtime.daemon.application.logging import ApplicationLogService
from watcherobot.runtime.daemon.application.launcher import (
    ApplicationLauncher,
    ApplicationLaunchSpec,
)
from watcherobot.runtime.daemon.application.manifest import ApplicationManifest
from watcherobot.runtime.daemon.application.runtime import (
    ApplicationRuntimeError,
    ApplicationRuntimeManager,
)
from watcherobot.runtime.daemon.application.session import (
    ApplicationChannel,
    ApplicationRun,
    ApplicationState,
)
from watcherobot.runtime.daemon.connections.registry import (
    ExternalClientRole,
    ExternalConnectionRegistry,
)
from watcherobot.runtime.daemon.connections.websocket_server import (
    ExternalWebSocketServer,
)
from watcherobot.runtime.daemon.control.rest import (
    DaemonControlServer,
    RuntimeDiscoveryMetadata,
    RuntimeInstanceGroup,
)
from watcherobot.runtime.daemon.instance import (
    default_runtime_instance_root,
    runtime_instance_id,
)
from watcherobot.runtime.daemon.logging import DaemonLogService
from watcherobot.runtime.daemon.maintenance import MaintenanceError, MaintenanceService
from watcherobot.runtime.daemon.pairing.bindings_store import (
    DeviceBinding,
    DeviceBindingsStore,
)
from watcherobot.runtime.daemon.pairing.discovery import LanDiscoveryCatalog
from watcherobot.runtime.daemon.pairing.protocol import (
    ACCOUNT_DEVICE_ID_PATTERN,
    LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
    DiscoverRequest,
    DiscoverResponse,
    LinkReuniteAvailable,
    DeviceSessionEnd,
    HardwareHello,
    build_device_state_event,
    derive_binding_secret,
    derive_desktop_mcp_key,
    is_account_link_key,
    sanitize_host_name,
)
from watcherobot.runtime.daemon.pairing.session import (
    DevicePairingSession,
    DevicePairingState,
    PairingSessionError,
)
from watcherobot.runtime.daemon.pairing.udp import (
    ChannelFactory,
    InterfaceProvider,
    PairingExpiredEvent,
    PairingUdpInterface,
    PairingUdpService,
    is_account_peer_ip,
)
from watcherobot.runtime.daemon.port_diagnostics import (
    DEFAULT_EXTERNAL_PORT,
    DEFAULT_EXTERNAL_PORT_FALLBACK_CANDIDATES,
)
from watcherobot.runtime.daemon.preview.face_tracking import (
    FaceTrackingPreviewBroker,
)
from watcherobot.runtime.daemon.preview.udp_service import (
    FaceTrackingUdpPreviewService,
)
from watcherobot.runtime.daemon.routing.raw import RawFrameRouter


_REUNITE_SCAN_INTERVAL_SECONDS = 30.0
_LOCAL_CONNECT_REUNITE_TIMEOUT_SECONDS = 3.5
_STALE_LOCAL_DISCOVER_UNICAST_TIMEOUT_SECONDS = 0.4
_STALE_LOCAL_DISCOVER_BROADCAST_TIMEOUT_SECONDS = 0.6


@dataclass(frozen=True)
class _PendingLocalConnect:
    """Explicit user-initiated local-connect attempt eligible for stale-binding recovery."""

    generation: int
    request_id: str
    device_id: str
    probe_ip: str | None
    host_name: str | None
    reconfirm_on_stale: bool


def _utc_now_ms() -> int:
    """Informational wall clock for binding metadata; never drives decisions."""

    return int(time.time() * 1000)


class DaemonRuntime:
    """Own long-lived external connections and the current Application."""

    def __init__(
        self,
        *,
        application_dir: Path,
        current_app: str | None,
        external_host: str = "0.0.0.0",
        external_port: int = DEFAULT_EXTERNAL_PORT,
        external_port_fallback: bool = True,
        control_host: str = "127.0.0.1",
        control_port: int = 8767,
        auto_start_application: bool = False,
        application_log_dir: Path | None = None,
        daemon_log_path: Path | None = None,
        pairing_udp_port: int = 37021,
        preview_udp_port: int = 0,
        device_bindings_store: DeviceBindingsStore | None = None,
        managed_app_root: Path | None = None,
        bundled_resource_root: Path | None = None,
        source_default_application_root: Path | None = None,
        source_default_launcher_executable: Path | None = None,
        instance_group: RuntimeInstanceGroup = "default",
        instance_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        pairing_interface_provider: InterfaceProvider | None = None,
        pairing_channel_factory: ChannelFactory | None = None,
    ) -> None:
        connection_registry = ExternalConnectionRegistry()
        self.logs = DaemonLogService(
            log_path=(
                Path(daemon_log_path)
                if daemon_log_path is not None
                else Path(application_dir) / "logs" / "daemon.jsonl"
            )
        )
        self.application_logs = ApplicationLogService(
            log_dir=(
                Path(application_log_dir)
                if application_log_dir is not None
                else Path(application_dir) / "logs" / "applications"
            ),
            desktop_forwarder=lambda frame: connection_registry.send_to_role(
                ExternalClientRole.DESKTOP,
                frame,
            ),
        )
        application_parent = Path(application_dir).resolve().parent
        application_launcher = ApplicationLauncher(
            managed_app_root=managed_app_root or application_parent,
            bundled_resource_root=bundled_resource_root or application_parent,
            source_default_application_root=source_default_application_root,
            source_default_launcher_executable=source_default_launcher_executable,
        )
        self.application = ApplicationRuntimeManager(
            application_dir=application_dir,
            current_app=current_app,
            application_launcher=application_launcher,
            log_service=self.application_logs,
            on_run_ended=self._notify_device_application_ended,
        )
        self.router = RawFrameRouter(
            connection_registry,
            application_registry=self.application.registry,
            application_bridge=self.application.bridge,
        )
        # watcher-lan-pairing/1.1: with a persistent bindings store the
        # instance id survives restarts so remembered devices can recognise
        # this daemon again; without one the legacy ephemeral identity keeps
        # every existing caller behaviour unchanged.
        self._device_bindings = device_bindings_store
        if device_bindings_store is not None:
            daemon_instance_id = device_bindings_store.load().daemon_instance_id
        else:
            daemon_instance_id = secrets.token_hex(16)
        self._device_control_lock = asyncio.Lock()
        self.device_pairing = DevicePairingSession(
            daemon_instance_id=daemon_instance_id,
        )
        self._clock = clock
        self._next_reunite_scan_at = 0.0
        self._availability_suppressed_until = 0.0
        self._local_auto_reunite_paused = False
        self._local_connect_generation = 0
        self._pending_local_connect: _PendingLocalConnect | None = None
        self._probing_stale_local_connect: _PendingLocalConnect | None = None
        self._reconfirm_reason: str | None = None
        self._instance_group = instance_group
        if instance_id is None and instance_group != "default":
            raise ValueError("isolated DaemonRuntime requires an explicit instance_id")
        self._instance_id = instance_id or runtime_instance_id(default_runtime_instance_root())
        self._started_at = time.time()
        self.connection_registry = connection_registry
        self.face_tracking_preview = FaceTrackingPreviewBroker(connection_registry)
        self.application.bridge.set_frame_callback(
            self._route_application_frame
        )
        self.application.bridge.add_channel_lost_listener(
            self.face_tracking_preview.application_channel_lost
        )
        fallback_ports = (
            DEFAULT_EXTERNAL_PORT_FALLBACK_CANDIDATES
            if external_port_fallback and external_port == DEFAULT_EXTERNAL_PORT
            else ()
        )
        self._device_firmware_mode: str | None = None
        self.external_server = ExternalWebSocketServer(
            host=external_host,
            port=external_port,
            fallback_ports=fallback_ports,
            registry=connection_registry,
            router=self.router,
            hardware_hello_authorizer=self._authorize_hardware_hello,
            device_disconnect_listener=self._device_disconnected,
            device_session_end_listener=self._device_session_ended,
            device_mode_listener=self._device_mode_reported,
            business_frame_listener=self.face_tracking_preview.observe_frame,
            external_disconnect_listener=(self.face_tracking_preview.connection_lost),
            event_logger=self.logs.record,
        )
        self.lan_discovery = LanDiscoveryCatalog()
        udp_kwargs: dict[str, object] = {}
        if pairing_interface_provider is not None:
            udp_kwargs["interface_provider"] = pairing_interface_provider
        if pairing_channel_factory is not None:
            udp_kwargs["channel_factory"] = pairing_channel_factory
        self.pairing_udp = PairingUdpService(
            session=self.device_pairing,
            port=pairing_udp_port,
            clock=clock,
            state_listener=self._publish_device_state,
            event_logger=self.logs.record,
            idle_listener=self._maybe_start_reunite_scan,
            availability_listener=self._device_available,
            discovery_listener=self._device_discovered,
            expired_listener=self._handle_pairing_expired,
            **udp_kwargs,  # type: ignore[arg-type]
        )
        self.preview_udp = FaceTrackingUdpPreviewService(
            session=self.device_pairing,
            registry=connection_registry,
            publisher=self._publish_preview_frame,
            port=preview_udp_port,
        )
        self.maintenance = MaintenanceService()
        self.control_server = DaemonControlServer(
            controller=self,
            host=control_host,
            port=control_port,
            runtime_metadata=self.runtime_metadata,
        )
        self._auto_start_enabled = auto_start_application
        self.auto_start_attempted = False
        self.auto_start_error: str | None = None
        self._shutdown_event = asyncio.Event()

    def runtime_metadata(self) -> RuntimeDiscoveryMetadata:
        """Return stable discovery metadata for trusted local launchers."""

        return {
            "instance_group": self._instance_group,
            "instance_id": self._instance_id,
            "external_url": self.external_server.url,
            "pid": os.getpid(),
            "started_at": self._started_at,
        }

    async def start(self) -> None:
        self.logs.record("Daemon Runtime starting")
        await self.external_server.start()
        try:
            await self.pairing_udp.start()
        except Exception:
            await self.external_server.stop()
            raise
        try:
            await self.preview_udp.start()
        except Exception:
            await self.pairing_udp.stop()
            await self.external_server.stop()
            raise
        try:
            await self.control_server.start()
        except Exception:
            await self.preview_udp.stop()
            await self.pairing_udp.stop()
            await self.external_server.stop()
            raise
        self.application.set_device_status_url(
            f"{self.control_server.base_url}/daemon/devices"
        )
        await self._maybe_start_reunite_scan()
        self.logs.record(
            "Daemon Runtime ready "
            f"(external={self.external_server.url}, "
            f"control={self.control_server.base_url}, "
            f"pairing_udp={self.pairing_udp.bound_port}, "
            f"preview_udp={self.preview_udp.bound_port})"
        )
        if self._auto_start_enabled and not self.auto_start_attempted:
            self.auto_start_attempted = True
            try:
                await self.start_application()
            except ApplicationRuntimeError as exc:
                self.auto_start_error = str(exc)

    async def stop(self) -> None:
        self.logs.record("Daemon Runtime stopping")
        await self.control_server.stop()
        await self.application.stop()
        await self.preview_udp.stop()
        await self.pairing_udp.stop()
        await self.external_server.stop()

    async def start_application(self, *, expected_selection_id: str | None = None) -> ApplicationRun:
        self.logs.record(
            "Application start requested "
            f"(app_id={self.application.registry.current_app})"
        )
        try:
            run = await self.application.start(expected_selection_id=expected_selection_id)
        except Exception as exc:
            self.logs.record(f"Application start failed ({exc})")
            raise
        self.logs.record(
            "Application running "
            f"(app_id={run.app_id}, pid={self.application.process_id})"
        )
        return run

    async def stop_application(self) -> None:
        app_id = self.application.registry.current_app
        self.logs.record(f"Application stop requested (app_id={app_id})")
        await self.application.stop()
        self.logs.record(f"Application stopped (app_id={app_id})")

    async def restart_application(self) -> ApplicationRun:
        """Restart the selected Application as one Daemon-owned operation."""

        app_id = self.application.registry.current_app
        self.logs.record(f"Application restart requested (app_id={app_id})")
        await self.application.stop()
        try:
            run = await self.application.start()
        except Exception as exc:
            self.logs.record(f"Application restart failed ({exc})")
            raise
        self.logs.record(
            "Application restarted "
            f"(app_id={run.app_id}, pid={self.application.process_id})"
        )
        return run

    def select_application(
        self,
        application_dir: str,
        launcher_kind: str,
        launcher_executable: str,
    ) -> dict[str, object]:
        self.application.select_application(
            Path(application_dir),
            launcher_kind=launcher_kind,
            launcher_executable=Path(launcher_executable),
        )
        self.logs.record(
            "Application selected "
            f"(app_id={self.application.registry.current_app}, "
            f"path={Path(application_dir).resolve()}, "
            f"launcher={launcher_kind})"
        )
        return self.application_status()

    def prepare_application_selection(
        self,
        application_dir: str,
        launcher_kind: str,
        launcher_executable: str,
    ) -> tuple[ApplicationLaunchSpec, ApplicationManifest]:
        return self.application.prepare_application_selection(
            Path(application_dir),
            launcher_kind=launcher_kind,
            launcher_executable=Path(launcher_executable),
        )

    def commit_application_selection(
        self,
        prepared: tuple[ApplicationLaunchSpec, ApplicationManifest],
    ) -> None:
        launch_spec, manifest = prepared
        self.application.commit_application_selection(launch_spec, manifest)
        selected = self.application.launch_spec
        assert selected is not None
        self.logs.record(
            "Application selected "
            f"(app_id={self.application.registry.current_app}, "
            f"path={selected.application_dir.resolve()}, "
            f"launcher={selected.kind.value})"
        )

    def unselect_application(self, application_id: str) -> None:
        self.application.unselect_application(application_id)
        self.logs.record(f"Application unselected (app_id={application_id})")

    def request_shutdown(self) -> None:
        self.logs.record("Daemon shutdown requested")
        self._shutdown_event.set()

    def daemon_logs(self, after_id: int = 0) -> list[dict[str, object]]:
        return [dict(event) for event in self.logs.recent(after_id=after_id)]

    def maintenance_ports(self) -> list[dict[str, object]]:
        return self.maintenance.ports()

    def maintenance_releases(self, kind: str) -> list[dict[str, object]]:
        try:
            return self.maintenance.releases(kind)
        except Exception as exc:
            raise MaintenanceError(str(exc)) from exc

    def validate_maintenance_package(self, kind: str, package_path: str) -> dict[str, object]:
        return self.maintenance.validate_package(kind, package_path)

    def maintenance_device_info(self, port: str) -> dict[str, object]:
        return self.maintenance.device_info(port)

    def maintenance_works(
        self,
        *,
        transport: str,
        port: str = "",
    ) -> list[dict[str, object]]:
        return self.maintenance.works(transport=transport, port=port)

    def read_maintenance_work(
        self,
        *,
        transport: str,
        work_id: str,
        port: str = "",
    ) -> dict[str, object]:
        return self.maintenance.read_work(
            transport=transport,
            work_id=work_id,
            port=port,
        )

    def start_maintenance_job(
        self,
        kind: str,
        package_path: str,
        port: str,
        *,
        transport: str = "serial",
        release_version: str = "",
        release_asset: str = "",
    ) -> dict[str, object]:
        return self.maintenance.start(
            kind,
            package_path,
            port,
            transport=transport,
            release_version=release_version,
            release_asset=release_asset,
        )

    def maintenance_job(self, job_id: str) -> dict[str, object]:
        return self.maintenance.get(job_id)

    def active_maintenance_job(self) -> dict[str, object] | None:
        return self.maintenance.active()

    def start_maintenance_work(
        self,
        composition: dict[str, object] | None,
        package_path: str,
        port: str,
        *,
        transport: str = "serial",
    ) -> dict[str, object]:
        return self.maintenance.start_work(
            composition,
            package_path,
            port,
            transport=transport,
        )

    def export_maintenance_work(self, composition: dict[str, object]) -> dict[str, object]:
        return self.maintenance.export_work_package(composition)

    def import_maintenance_work(self, package_path: str) -> dict[str, object]:
        return self.maintenance.import_work_package(package_path)

    def delete_maintenance_work(
        self,
        *,
        transport: str,
        work_id: str,
        port: str = "",
    ) -> None:
        self.maintenance.delete_work(
            transport=transport,
            work_id=work_id,
            port=port,
        )

    async def wait_for_shutdown(self) -> None:
        await self._shutdown_event.wait()

    async def pair_device(
        self,
        pairing_code: str,
        target_mode: str,
        device_ip: str | None = None,
    ) -> dict[str, object]:
        async with self._device_control_lock:
            return await self._pair_device_control(pairing_code, target_mode, device_ip)

    def _invalidate_pending_local_connect(self) -> None:
        self._local_connect_generation += 1
        self._pending_local_connect = None
        self._probing_stale_local_connect = None

    async def _pair_device_control(
        self, pairing_code: str, target_mode: str, device_ip: str | None,
    ) -> dict[str, object]:
        """Reserve the single slot and start Daemon-owned UDP discovery."""

        self._invalidate_pending_local_connect()
        self._reconfirm_reason = None
        if (
            self.device_pairing.reuniting
            and self.device_pairing.state is DevicePairingState.DISCOVERING
        ):
            self._next_reunite_scan_at = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
            await self.pairing_udp.cancel_pairing()
        self.device_pairing.start_pairing(
            pairing_code=pairing_code,
            target_mode=target_mode,
            websocket_port=self.external_server.bound_port,
            now=self._clock(),
        )
        try:
            self.pairing_udp.activate(peer_ip=device_ip)
        except Exception:
            self.device_pairing.release()
            raise
        request = self.device_pairing.current_request
        assert request is not None
        self.logs.record(
            "Device pairing started "
            f"(mode={target_mode}, request_id={request.request_id})"
        )
        await self._publish_device_state(self.device_pairing.snapshot())
        return self.device_status()

    async def cancel_device_pairing(self) -> dict[str, object]:
        async with self._device_control_lock:
            return await self._cancel_device_pairing_control()

    async def _cancel_device_pairing_control(self) -> dict[str, object]:
        was_probing = self._probing_stale_local_connect is not None
        self._invalidate_pending_local_connect()
        self._reconfirm_reason = None
        self._availability_suppressed_until = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
        self._next_reunite_scan_at = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
        cancelled = await self.pairing_udp.cancel_pairing()
        if not cancelled and was_probing and self.device_pairing.state is DevicePairingState.IDLE:
            self.device_pairing.set_idle_error("pairing_cancelled")
            await self._publish_device_state(self.device_pairing.snapshot())
        self.logs.record("Device pairing cancelled")
        return self.device_status()

    async def connect_account_device(
        self, device_id: str, link_key: str, *, peer_ip: str | None = None,
    ) -> dict[str, object]:
        async with self._device_control_lock:
            return await self._connect_account_device_control(device_id, link_key, peer_ip=peer_ip)

    async def _connect_account_device_control(
        self, device_id: str, link_key: str, *, peer_ip: str | None = None,
    ) -> dict[str, object]:
        """Scan for the account's chosen device without replacing an active session."""

        if ACCOUNT_DEVICE_ID_PATTERN.fullmatch(device_id) is None or not is_account_link_key(link_key):
            raise PairingSessionError("invalid_account_device")
        if peer_ip is not None and not is_account_peer_ip(peer_ip):
            raise PairingSessionError("invalid_account_device")
        if self.device_pairing.account_device_id == device_id:
            if self.device_pairing.matches_account_credential(device_id, link_key):
                return self.device_status()
            raise PairingSessionError("device_slot_occupied")

        if self.device_pairing.reuniting and self.device_pairing.account_device_id is None:
            # Publish the replacement scan as the next state. Yielding while
            # the slot is idle would let a concurrent logout miss the scan.
            await self.pairing_udp.cancel_pairing(notify=False)
        self._invalidate_pending_local_connect()
        self._reconfirm_reason = None
        self.device_pairing.start_reunite_scan(
            request_id=secrets.token_hex(16),
            nonce=secrets.token_hex(16),
            target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
            websocket_port=self.external_server.bound_port,
            binding_secret=link_key,
            now=self._clock(),
            device_id=device_id,
        )
        try:
            self.pairing_udp.activate(account_peer_ip=peer_ip)
        except Exception:
            self.device_pairing.release()
            raise
        self._availability_suppressed_until = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
        self._next_reunite_scan_at = self._availability_suppressed_until
        await self._publish_device_state(self.device_pairing.snapshot())
        return self.device_status()

    async def disconnect_account_device(self, device_id: str, link_key: str | None = None) -> bool:
        async with self._device_control_lock:
            return await self._disconnect_account_device_control(device_id, link_key)

    async def _disconnect_account_device_control(self, device_id: str, link_key: str | None) -> bool:
        """Release the matching account session and preserve any manual binding."""

        if self.device_pairing.account_device_id != device_id:
            self.pairing_udp.forget_idle_peer(device_id)
            return False
        if link_key is not None and not self.device_pairing.matches_account_credential(device_id, link_key):
            return False
        self._availability_suppressed_until = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
        self._next_reunite_scan_at = self._availability_suppressed_until
        self.device_pairing.revoke_account_desktop_mcp_key()
        return await self._disconnect_device_session(reason="account_binding_revoked")

    async def disconnect_device(self) -> bool:
        async with self._device_control_lock:
            return await self._disconnect_device_control()

    async def _disconnect_device_control(self) -> bool:
        """Release the single device session without involving Application."""

        forgotten = self._forget_device_binding("disconnect requested")
        return await self._disconnect_device_session() or forgotten

    async def _disconnect_device_session(self, *, reason: str = "disconnect_requested") -> bool:
        self._invalidate_pending_local_connect()
        self._reconfirm_reason = None
        self.pairing_udp.clear_account_hint()
        state = self.device_pairing.state
        if state is DevicePairingState.IDLE:
            self.logs.record("Device disconnect ignored (no active session)")
            return False
        if state in {
            DevicePairingState.DISCOVERING,
            DevicePairingState.CONNECTING,
        }:
            await self.pairing_udp.cancel_pairing()
            self.logs.record("Device pairing cancelled by disconnect request")
            return True

        request = self.device_pairing.current_request
        if state is DevicePairingState.CONNECTED and request is not None:
            with suppress(ConnectionClosed):
                await self.connection_registry.send_to_role(
                    ExternalClientRole.DEVICE,
                    json.dumps(
                        {
                            "type": "sys.device.session.close",
                            "code": 0,
                            "data": {
                                "pair_request_id": request.request_id,
                                "reason": reason,
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            if self.device_pairing.current_request is not request:
                return True
        self.device_pairing.release()
        await self.connection_registry.close_role(
            ExternalClientRole.DEVICE,
            code=1000,
            reason="device session released",
        )
        await self._publish_device_state(self.device_pairing.snapshot())
        self.logs.record("Device disconnected by desktop request")
        return True

    def application_status(self) -> dict[str, object]:
        # Channel admission marks a lost channel immediately, while the process
        # supervisor still grants a bounded clean-exit window. Publish only the
        # supervisor-owned state so a normal Application shutdown cannot flash
        # a false terminal error to CLI and desktop clients.
        state = self.application.last_state
        return {
            "selected": self.application.registry.current_app is not None,
            "current_app": self.application.registry.current_app,
            "selection_id": self.application.selection_id,
            "state": state.value,
            "process_id": self.application.process_id,
            "last_exit_code": self.application.last_exit_code,
        }

    async def discover_devices(
        self,
        *,
        device_ip: str | None = None,
        timeout_seconds: float = 1.8,
    ) -> dict[str, object]:
        """Scan the LAN (or one target IPv4) for Watcher devices without occupying the slot."""

        clamped_timeout = max(0.05, min(float(timeout_seconds), 5.0))
        scan_id = secrets.token_hex(16)
        self.lan_discovery.begin_scan(scan_id, now=self._clock())
        request = DiscoverRequest(
            scan_id=scan_id,
            daemon_instance_id=self.device_pairing.daemon_instance_id,
        )
        rounds = 3 if clamped_timeout >= 0.8 else 1
        interval = clamped_timeout / rounds
        sent_any = False
        for index in range(rounds):
            try:
                if await self.pairing_udp.send_discover(request, peer_ip=device_ip):
                    sent_any = True
            except RuntimeError as exc:
                raise PairingSessionError("pairing_udp_unavailable", str(exc)) from exc
            if device_ip is not None:
                # Use a bounded step count rather than relying on `self._clock()`
                # advancing across `asyncio.sleep`, so injected frozen clocks in tests
                # still terminate deterministically.
                step_seconds = 0.05
                steps = max(1, int(interval / step_seconds) + (1 if interval % step_seconds > 1e-9 else 0))
                found_target = False
                for step_index in range(steps):
                    if any(
                        item.get("ip") == device_ip
                        for item in self.lan_discovery.list_devices_for_scan(
                            scan_id, now=self._clock()
                        )
                    ):
                        found_target = True
                        break
                    remaining = interval - step_index * step_seconds
                    await asyncio.sleep(min(step_seconds, max(0.0, remaining)))
                if found_target or any(
                    item.get("ip") == device_ip
                    for item in self.lan_discovery.list_devices_for_scan(
                        scan_id, now=self._clock()
                    )
                ):
                    break
            else:
                await asyncio.sleep(interval)
        discovered = self.lan_discovery.list_devices(now=self._clock())
        self.logs.record(
            f"LAN device discovery completed (scan_id={scan_id}, count={len(discovered)}, "
            f"target_ip={device_ip or 'broadcast'}, sent={sent_any})"
        )
        return {
            "scan_id": scan_id,
            "discovered": discovered,
            "local_devices": self._public_local_devices(),
            "lan": self.pairing_udp.lan_diagnostics(),
        }

    async def confirm_device(
        self,
        *,
        device_id: str,
        device_ip: str,
        host_name: str | None = None,
        target_mode: str = LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
    ) -> dict[str, object]:
        async with self._device_control_lock:
            return await self._confirm_device_control(
                device_id=device_id,
                device_ip=device_ip,
                host_name=host_name,
                target_mode=target_mode,
            )

    async def _confirm_device_control(
        self,
        *,
        device_id: str,
        device_ip: str,
        host_name: str | None,
        target_mode: str,
        reconfirm_reason: str | None = None,
    ) -> dict[str, object]:
        self._invalidate_pending_local_connect()
        if (
            self.device_pairing.reuniting
            and self.device_pairing.state is DevicePairingState.DISCOVERING
        ):
            await self.pairing_udp.cancel_pairing(notify=False)
        elif self.device_pairing.state is not DevicePairingState.IDLE:
            if self.application.registry.active_run is not None:
                raise PairingSessionError("device_slot_occupied")
            await self._disconnect_device_session(reason="session_disconnected")

        display_host = sanitize_host_name(host_name or socket.gethostname())
        self._local_auto_reunite_paused = False
        self._reconfirm_reason = reconfirm_reason
        request = self.device_pairing.start_confirm_pairing(
            device_id=device_id,
            peer_ip=device_ip,
            target_mode=target_mode,
            websocket_port=self.external_server.bound_port,
            host_name=display_host,
            now=self._clock(),
        )
        try:
            self.pairing_udp.activate(peer_ip=device_ip)
        except Exception:
            self._reconfirm_reason = None
            self.device_pairing.release()
            raise
        self._availability_suppressed_until = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
        self._next_reunite_scan_at = self._availability_suppressed_until
        self.logs.record(
            f"Device confirmation pairing started (device_id={device_id}, "
            f"peer_ip={device_ip}, request_id={request.request_id}, "
            f"reconfirm_reason={reconfirm_reason or 'none'})"
        )
        await self._publish_device_state(self.device_pairing.snapshot())
        return self.device_status()

    async def cancel_confirm_device(self) -> dict[str, object]:
        async with self._device_control_lock:
            if not self.device_pairing.confirming:
                raise PairingSessionError("no_confirm_in_progress")
            return await self._cancel_device_pairing_control()

    async def connect_local_device(
        self,
        device_id: str,
        *,
        device_ip: str | None = None,
        host_name: str | None = None,
        reconfirm_on_stale: bool = True,
    ) -> dict[str, object]:
        async with self._device_control_lock:
            return await self._connect_local_device_control(
                device_id,
                device_ip=device_ip,
                host_name=host_name,
                reconfirm_on_stale=reconfirm_on_stale,
            )

    async def _connect_local_device_control(
        self,
        device_id: str,
        *,
        device_ip: str | None,
        host_name: str | None = None,
        reconfirm_on_stale: bool = True,
    ) -> dict[str, object]:
        if ACCOUNT_DEVICE_ID_PATTERN.fullmatch(device_id or "") is None:
            raise PairingSessionError("invalid_device_id")
        if self._device_bindings is None:
            raise PairingSessionError("local_device_not_found")
        binding = self._device_bindings.get_device(device_id)
        if binding is None:
            raise PairingSessionError("local_device_not_found")
        if (
            self.device_pairing.state is DevicePairingState.CONNECTED
            and self.device_pairing.local_device_id == device_id
        ):
            return self.device_status()
        self._invalidate_pending_local_connect()
        self._reconfirm_reason = None
        if (
            self.device_pairing.reuniting
            and self.device_pairing.state is DevicePairingState.DISCOVERING
        ):
            await self.pairing_udp.cancel_pairing(notify=False)
        elif self.device_pairing.state is not DevicePairingState.IDLE:
            if self.application.registry.active_run is not None:
                raise PairingSessionError("device_slot_occupied")
            await self._disconnect_device_session(reason="session_disconnected")

        discovered = self.lan_discovery.get(device_id, now=self._clock())
        probe_ip = device_ip or (discovered.ip if discovered is not None else binding.last_peer_ip)
        self._local_auto_reunite_paused = False
        request = self.device_pairing.start_reunite_scan(
            request_id=secrets.token_hex(16),
            nonce=secrets.token_hex(16),
            target_mode=binding.target_mode,
            websocket_port=self.external_server.bound_port,
            binding_secret=binding.binding_secret,
            now=self._clock(),
            local_device_id=device_id,
            timeout_seconds=_LOCAL_CONNECT_REUNITE_TIMEOUT_SECONDS,
        )
        try:
            self.pairing_udp.activate(peer_ip=probe_ip)
        except Exception as initial_exc:
            try:
                self.pairing_udp.activate()
            except Exception as fallback_exc:
                self.device_pairing.release()
                raise fallback_exc from initial_exc
        self._pending_local_connect = _PendingLocalConnect(
            generation=self._local_connect_generation,
            request_id=request.request_id,
            device_id=device_id,
            probe_ip=probe_ip,
            host_name=host_name,
            reconfirm_on_stale=reconfirm_on_stale,
        )
        self._availability_suppressed_until = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
        self._next_reunite_scan_at = self._availability_suppressed_until
        self.logs.record(
            f"Local remembered device connect started (device_id={device_id}, "
            f"probe_ip={probe_ip}, request_id={request.request_id}, "
            f"reconfirm_on_stale={reconfirm_on_stale})"
        )
        await self._publish_device_state(self.device_pairing.snapshot())
        return self.device_status()

    async def _probe_lan_for_device(
        self,
        *,
        device_id: str,
        probe_ip: str | None,
    ) -> dict[str, object] | None:
        if probe_ip:
            try:
                unicast_result = await self.discover_devices(
                    device_ip=probe_ip,
                    timeout_seconds=_STALE_LOCAL_DISCOVER_UNICAST_TIMEOUT_SECONDS,
                )
            except PairingSessionError:
                unicast_result = None
            if unicast_result is not None:
                unicast_scan_id = str(unicast_result.get("scan_id") or "")
                fresh = self.lan_discovery.get_for_scan(
                    device_id, unicast_scan_id, now=self._clock()
                )
                if fresh is not None:
                    return fresh.to_public_dict()
        try:
            broadcast_result = await self.discover_devices(
                timeout_seconds=_STALE_LOCAL_DISCOVER_BROADCAST_TIMEOUT_SECONDS,
            )
        except PairingSessionError:
            return None
        broadcast_scan_id = str(broadcast_result.get("scan_id") or "")
        fresh = self.lan_discovery.get_for_scan(
            device_id, broadcast_scan_id, now=self._clock()
        )
        return fresh.to_public_dict() if fresh is not None else None

    async def _handle_pairing_expired(self, event: PairingExpiredEvent) -> bool:
        if event.confirming:
            self._reconfirm_reason = None
        if (
            event.last_error != "reunite_unavailable"
            or not event.reuniting
            or event.account_device_id is not None
            or event.local_device_id is None
        ):
            return False

        pending = self._pending_local_connect
        if (
            pending is None
            or pending.request_id != event.request_id
            or pending.device_id != event.local_device_id
        ):
            return False

        self._pending_local_connect = None
        self._probing_stale_local_connect = pending
        found: dict[str, object] | None = None
        try:
            found = await self._probe_lan_for_device(
                device_id=pending.device_id,
                probe_ip=pending.probe_ip,
            )
        finally:
            if (
                self._probing_stale_local_connect is not None
                and self._probing_stale_local_connect.generation == pending.generation
            ):
                self._probing_stale_local_connect = None

        async with self._device_control_lock:
            if self._local_connect_generation != pending.generation:
                return True
            if self.device_pairing.state is not DevicePairingState.IDLE:
                return True
            if self._device_bindings is None:
                return False
            binding = self._device_bindings.get_device(pending.device_id)
            if binding is None:
                return True
            if found is None:
                self.logs.record(
                    "Local remembered device unreachable on LAN after reunite timeout "
                    f"(device_id={pending.device_id})"
                )
                return False
            availability = found.get("availability")
            peer_ip = str(found.get("ip") or "")
            if availability == "busy":
                self.device_pairing.set_idle_error("device_busy")
                self.logs.record(
                    "Local remembered device is busy on LAN after reunite timeout "
                    f"(device_id={pending.device_id}, peer_ip={peer_ip})"
                )
                await self._publish_device_state(self.device_pairing.snapshot())
                return True
            confirm_supported = bool(found.get("confirm_supported"))
            if confirm_supported and pending.reconfirm_on_stale and peer_ip:
                try:
                    await self._confirm_device_control(
                        device_id=pending.device_id,
                        device_ip=peer_ip,
                        host_name=pending.host_name,
                        target_mode=binding.target_mode,
                        reconfirm_reason="local_binding_stale",
                    )
                except Exception as exc:
                    self.logs.record(
                        "Failed to escalate stale local binding to confirmation "
                        f"(device_id={pending.device_id}, peer_ip={peer_ip}, error={exc})"
                    )
                    if self.device_pairing.state is DevicePairingState.IDLE:
                        self.device_pairing.set_idle_error("local_binding_stale")
                        await self._publish_device_state(self.device_pairing.snapshot())
                    return True
                self.logs.record(
                    "Local remembered device binding appears stale on LAN; "
                    f"escalated to on-device confirmation (device_id={pending.device_id}, peer_ip={peer_ip})"
                )
                return True
            self.device_pairing.set_idle_error("local_binding_stale")
            self.logs.record(
                "Local remembered device binding appears stale on LAN "
                f"(device_id={pending.device_id}, peer_ip={peer_ip}, "
                f"confirm_supported={confirm_supported}, "
                f"reconfirm_on_stale={pending.reconfirm_on_stale})"
            )
            await self._publish_device_state(self.device_pairing.snapshot())
            return True

    async def disconnect_local_device(self, device_id: str | None = None) -> bool:
        """Disconnect active local session while preserving remembered credentials."""

        async with self._device_control_lock:
            if (
                self.device_pairing.account_device_id is not None
                or self.device_pairing.confirming
                or self.device_pairing.local_device_id is None
                or self.device_pairing.state
                not in {DevicePairingState.CONNECTED, DevicePairingState.RECONNECTING}
            ):
                return False
            if device_id is not None and self.device_pairing.local_device_id != device_id:
                return False
            self._local_auto_reunite_paused = True
            self._availability_suppressed_until = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
            self._next_reunite_scan_at = self._availability_suppressed_until
            return await self._disconnect_device_session(reason="session_disconnected")

    async def forget_local_device(self, device_id: str) -> bool:
        """Remove a local device binding and disconnect it if currently active."""

        async with self._device_control_lock:
            if ACCOUNT_DEVICE_ID_PATTERN.fullmatch(device_id or "") is None:
                raise PairingSessionError("invalid_device_id")
            removed = False
            if self._device_bindings is not None:
                removed = self._device_bindings.remove_device(device_id)
            disconnected = False
            if device_id in (
                self.device_pairing.local_device_id,
                self.device_pairing.confirm_target_device_id,
                self._probing_stale_local_connect.device_id
                if self._probing_stale_local_connect is not None
                else None,
            ):
                self._invalidate_pending_local_connect()
                self._reconfirm_reason = None
                self._availability_suppressed_until = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
                self._next_reunite_scan_at = self._availability_suppressed_until
                disconnected = await self._disconnect_device_session(reason="disconnect_requested")
            if removed:
                self.logs.record(f"Local device forgotten (device_id={device_id})")
            return removed or disconnected

    def desktop_mcp_bridge_key(self) -> str | None:
        if self.device_pairing.account_device_id is not None:
            return self.device_pairing.account_desktop_mcp_key()
        if self.device_pairing.local_device_id is not None:
            return self.device_pairing.local_desktop_mcp_key()
        if self._local_auto_reunite_paused or self._device_bindings is None:
            return None
        binding = self._device_bindings.load().device
        if (
            binding is None
            or binding.device_id is not None
            or binding.target_mode != "desktop_link"
        ):
            return None
        return derive_desktop_mcp_key(binding.binding_secret)

    def _public_local_devices(self) -> list[dict[str, object]]:
        if self._device_bindings is None:
            return []
        result: list[dict[str, object]] = []
        for item in self._device_bindings.list_devices():
            if item.device_id is None:
                continue
            result.append(
                {
                    "device_id": item.device_id,
                    "target_mode": item.target_mode,
                    "last_peer_ip": item.last_peer_ip,
                    "paired_at_ms": item.paired_at_ms,
                    "last_connected_at_ms": item.last_connected_at_ms,
                }
            )
        return result

    def device_status(self) -> dict[str, object]:
        device = self.device_pairing.snapshot()
        peer_ip = self.device_pairing.expected_peer_ip
        probing = self._probing_stale_local_connect
        if (
            probing is not None
            and self.device_pairing.state is DevicePairingState.IDLE
            and device["last_error"] == "reunite_unavailable"
        ):
            device["state"] = DevicePairingState.DISCOVERING.value
            device["last_error"] = None
            device["reuniting"] = True
            device["confirming"] = False
            device["confirm_pending"] = False
            device["account_device_id"] = None
            device["local_device_id"] = probing.device_id
            device["reconfirm_reason"] = None
        else:
            device["reuniting"] = self.device_pairing.reuniting
            device["confirming"] = self.device_pairing.confirming
            device["confirm_pending"] = self.device_pairing.confirm_pending
            device["account_device_id"] = self.device_pairing.account_device_id
            device["local_device_id"] = (
                self.device_pairing.local_device_id
                or self.device_pairing.confirm_target_device_id
            )
            device["reconfirm_reason"] = (
                self._reconfirm_reason if self.device_pairing.confirming else None
            )
        device["firmware_mode"] = (
            self._device_firmware_mode if device["online"] else None
        )
        device["preview_websocket_url"] = (
            f"ws://{peer_ip}:81/ws/face-track"
            if device["online"] and peer_ip is not None
            else None
        )
        device["mjpeg_websocket_url"] = (
            f"ws://{peer_ip}:82/ws/mjpeg"
            if device["online"] and peer_ip is not None
            else None
        )
        device["preview_transport"] = self.preview_udp.snapshot()
        device["lan"] = self.pairing_udp.lan_diagnostics()
        return {
            "device": device,
            "discovered": self.lan_discovery.list_devices(now=self._clock()),
            "local_devices": self._public_local_devices(),
        }

    def _device_discovered(
        self,
        response: DiscoverResponse,
        peer_ip: str,
        interface: PairingUdpInterface | None,
    ) -> bool:
        return self.lan_discovery.record(
            response,
            peer_ip=peer_ip,
            interface_name=interface.interface_name if interface is not None else None,
            local_ip=interface.local_ip if interface is not None else None,
            now=self._clock(),
        )

    async def _authorize_hardware_hello(
        self,
        hello: HardwareHello,
        peer_ip: str,
    ) -> None:
        account_request = (
            self.device_pairing.current_request
            if self.device_pairing.account_device_id is not None
            else None
        )
        self.device_pairing.connect_device(
            hello,
            peer_ip=peer_ip,
            now=self._clock(),
        )
        self._invalidate_pending_local_connect()
        self._reconfirm_reason = None
        self._device_firmware_mode = None
        self.logs.record(
            "Device connected "
            f"(peer_ip={peer_ip}, request_id={hello.pair_request_id})"
        )
        self._save_device_binding(hello, peer_ip)
        await self._publish_device_state(self.device_pairing.snapshot())
        if account_request is not None and self.device_pairing.current_request is not account_request:
            raise PairingSessionError("pairing_session_required")

    async def _device_available(self, message: LinkReuniteAvailable, peer_ip: str) -> bool:
        """An availability hint wakes discovery; it never authenticates a device."""
        if self._device_bindings is None:
            return False
        state = self.device_pairing.state
        waking_reconnecting = (
            state is DevicePairingState.RECONNECTING
            and self.device_pairing.account_device_id is None
        )
        if state is not DevicePairingState.IDLE and not waking_reconnecting:
            return False
        if self._clock() < self._availability_suppressed_until:
            return False
        if message.daemon_instance_id != self.device_pairing.daemon_instance_id:
            return False
        snapshot = self._device_bindings.load()
        candidates: list[DeviceBinding] = []
        if snapshot.device is not None:
            candidates.append(snapshot.device)
        if not self._local_auto_reunite_paused:
            for item in snapshot.devices:
                if item not in candidates:
                    candidates.append(item)
        matched: DeviceBinding | None = None
        for candidate in candidates:
            if self._local_auto_reunite_paused and candidate.device_id is not None:
                continue
            if message.target_mode != candidate.target_mode:
                continue
            allowed_peer_ips = {candidate.last_peer_ip}
            if candidate is snapshot.device and self.device_pairing.expected_peer_ip:
                allowed_peer_ips.add(self.device_pairing.expected_peer_ip)
            if peer_ip in allowed_peer_ips:
                matched = candidate
                break
        if matched is None:
            return False
        if waking_reconnecting:
            self.device_pairing.release()
            self.logs.record(
                "Device availability hint woke reconnect grace window "
                f"(peer_ip={peer_ip}, mode={matched.target_mode})"
            )
        self._next_reunite_scan_at = 0.0
        await self._maybe_start_reunite_scan(binding=matched)
        if self.device_pairing.state is not DevicePairingState.DISCOVERING:
            return False
        await self.pairing_udp.broadcast_once()
        return True

    async def _maybe_start_reunite_scan(self, *, binding: DeviceBinding | None = None) -> None:
        """Retry remembered-device discovery using the existing UDP tick."""

        if self._device_bindings is None:
            return
        if self.device_pairing.state is not DevicePairingState.IDLE:
            return
        if self._clock() < self._next_reunite_scan_at:
            return
        if binding is None:
            snapshot = self._device_bindings.load()
            if self._local_auto_reunite_paused:
                binding = (
                    snapshot.device
                    if snapshot.device is not None and snapshot.device.device_id is None
                    else None
                )
            else:
                binding = snapshot.device or (snapshot.devices[0] if snapshot.devices else None)
        if binding is None:
            return
        self._next_reunite_scan_at = self._clock() + _REUNITE_SCAN_INTERVAL_SECONDS
        request = self.device_pairing.start_reunite_scan(
            request_id=secrets.token_hex(16),
            nonce=secrets.token_hex(16),
            target_mode=binding.target_mode,
            websocket_port=self.external_server.bound_port,
            binding_secret=binding.binding_secret,
            now=self._clock(),
            local_device_id=binding.device_id,
        )
        try:
            self.pairing_udp.activate(peer_ip=binding.last_peer_ip)
        except Exception as exc:
            # A stale or currently absent interface must not kill the scan:
            # fall back to broadcast-only reachability before giving up.
            self.logs.record(f"Reunite unicast probe unavailable ({exc})")
            try:
                self.pairing_udp.activate()
            except Exception as fallback_exc:
                self.device_pairing.release()
                self.logs.record(f"Device reunite scan aborted ({fallback_exc})")
                return
        self.logs.record(
            "Device reunite scan started "
            f"(mode={binding.target_mode}, request_id={request.request_id}, "
            f"last_peer_ip={binding.last_peer_ip})"
        )

    def _save_device_binding(self, hello: HardwareHello, peer_ip: str) -> None:
        """Seed/refresh the durable binding after confirm, manual pairing, or reunite."""

        if self._device_bindings is None:
            return
        now_ms = _utc_now_ms()
        confirm_binding = self.device_pairing.take_confirm_binding()
        if confirm_binding is not None:
            device_id, binding_secret = confirm_binding
            existing_local = self._device_bindings.get_device(device_id)
            try:
                self._device_bindings.upsert_device(
                    DeviceBinding(
                        device_id=device_id,
                        binding_secret=binding_secret,
                        target_mode=hello.mode,
                        last_peer_ip=peer_ip,
                        last_ws_port=self.external_server.bound_port,
                        paired_at_ms=(
                            existing_local.paired_at_ms
                            if existing_local is not None and existing_local.paired_at_ms is not None
                            else now_ms
                        ),
                        last_connected_at_ms=now_ms,
                    )
                )
            except (OSError, ValueError) as exc:
                self.logs.record(f"Confirmed local device binding save failed ({exc})")
                return
            self.logs.record(f"Confirmed local device binding saved (device_id={device_id})")
            return

        local_device_id = self.device_pairing.local_device_id
        if local_device_id is not None and self.device_pairing.account_device_id is None:
            existing_local = self._device_bindings.get_device(local_device_id)
            if existing_local is not None:
                try:
                    self._device_bindings.upsert_device(
                        replace(
                            existing_local,
                            last_peer_ip=peer_ip,
                            last_ws_port=self.external_server.bound_port,
                            last_connected_at_ms=now_ms,
                        )
                    )
                except (OSError, ValueError) as exc:
                    self.logs.record(f"Local device binding refresh failed ({exc})")
                return

        token = self.device_pairing.take_manual_binding_token()
        snapshot = self._device_bindings.load()
        existing = snapshot.device
        if token is None:
            if (
                self.device_pairing.account_device_id is not None
                or existing is None
                or (
                    existing.last_peer_ip == peer_ip
                    and existing.last_ws_port == self.external_server.bound_port
                )
            ):
                return
            try:
                self._device_bindings.write(
                    replace(
                        snapshot,
                        device=replace(
                            existing,
                            last_peer_ip=peer_ip,
                            last_ws_port=self.external_server.bound_port,
                            last_connected_at_ms=now_ms,
                        ),
                    )
                )
            except (OSError, ValueError) as exc:
                self.logs.record(f"Device binding peer IP refresh failed ({exc})")
                return
            self.logs.record(f"Device binding peer IP refreshed (peer_ip={peer_ip})")
            return
        try:
            self._device_bindings.write(
                replace(
                    snapshot,
                    device=DeviceBinding(
                        binding_secret=derive_binding_secret(token),
                        target_mode=hello.mode,
                        last_peer_ip=peer_ip,
                        last_ws_port=self.external_server.bound_port,
                        paired_at_ms=(
                            existing.paired_at_ms if existing is not None else now_ms
                        ),
                        last_connected_at_ms=now_ms,
                    ),
                )
            )
        except (OSError, ValueError) as exc:
            self.logs.record(f"Device binding persistence failed ({exc})")
            return
        self.logs.record("Device binding saved (fast reconnect armed)")

    def _forget_device_binding(self, reason: str) -> bool:
        if self._device_bindings is None or self.device_pairing.confirming:
            return False
        local_device_id = self.device_pairing.local_device_id
        removed = False
        try:
            if local_device_id is not None:
                removed = self._device_bindings.remove_device(local_device_id)
            else:
                removed = self._device_bindings.clear_device()
        except OSError as exc:
            self.logs.record(f"Device binding clear failed ({exc})")
            return False
        if removed:
            self.logs.record(f"Device binding forgotten ({reason})")
        return removed

    async def _device_mode_reported(
        self,
        firmware_mode: str,
        peer_ip: str,
    ) -> None:
        self._device_firmware_mode = firmware_mode
        self.logs.record(
            f"Device firmware mode reported (peer_ip={peer_ip}, firmware_mode={firmware_mode})"
        )
        snapshot = dict(self.device_pairing.snapshot())
        snapshot["firmware_mode"] = firmware_mode if snapshot.get("online") else None
        await self._publish_device_state(snapshot)

    async def _device_disconnected(self, _peer_ip: str) -> None:
        self._reconfirm_reason = None
        self._device_firmware_mode = None
        if self.device_pairing.state is not DevicePairingState.CONNECTED:
            return
        self.device_pairing.device_disconnected(now=self._clock())
        self.logs.record(f"Device connection lost (peer_ip={_peer_ip})")
        peer_ip = (
            self.device_pairing.expected_peer_ip
            if self.device_pairing.account_device_id is None
            else None
        )
        try:
            try:
                self.pairing_udp.activate(peer_ip=peer_ip)
            except Exception as exc:
                self.logs.record(f"Reconnect unicast probe unavailable ({exc})")
                try:
                    self.pairing_udp.activate()
                except Exception as fallback_exc:
                    self.logs.record(
                        f"Reconnect UDP activation unavailable ({fallback_exc})"
                    )
        finally:
            await self._publish_device_state(self.device_pairing.snapshot())

    async def _device_session_ended(
        self,
        message: DeviceSessionEnd,
        _peer_ip: str,
    ) -> None:
        account_session = self.device_pairing.account_device_id is not None
        self.device_pairing.end_device_session(
            pair_request_id=message.pair_request_id,
        )
        self._invalidate_pending_local_connect()
        self._reconfirm_reason = None
        self._device_firmware_mode = None
        if not account_session:
            self._next_reunite_scan_at = 0.0
        self.logs.record(
            "Device session ended "
            f"(request_id={message.pair_request_id}, reason={message.reason})"
        )
        await self._publish_device_state(self.device_pairing.snapshot())

    async def _notify_device_application_ended(
        self,
        app_id: str | None,
        state: ApplicationState,
        reason: str,
    ) -> None:
        if state not in {ApplicationState.ENDED, ApplicationState.ERROR}:
            return
        payload: dict[str, object] = {
            "type": "sys.application.state",
            "code": 0,
            "data": {
                "state": state.value,
                "app_id": app_id,
                "reason": reason,
            },
        }
        delivered = await self.connection_registry.send_to_role(
            ExternalClientRole.DEVICE,
            json.dumps(payload, separators=(",", ":")),
        )
        if delivered > 0:
            self.logs.record(
                "Notified device of Application end "
                f"(app_id={app_id}, state={state.value}, reason={reason})"
            )

    async def _publish_device_state(
        self,
        snapshot: Mapping[str, object],
    ) -> None:
        payload = dict(snapshot)
        if "firmware_mode" not in payload:
            payload["firmware_mode"] = (
                self._device_firmware_mode if payload.get("online") else None
            )
        with suppress(ConnectionClosed):
            await self.connection_registry.send_to_role(
                ExternalClientRole.DESKTOP,
                json.dumps(
                    build_device_state_event(payload),
                    separators=(",", ":"),
                ),
            )

    async def _route_application_frame(
        self,
        source: ApplicationChannel,
        frame: str | bytes,
    ) -> int:
        delivered = await self.router.route_application(source, frame)
        if delivered > 0:
            await self.face_tracking_preview.observe_application_frame(
                source,
                frame,
            )
        return delivered

    async def _publish_preview_frame(self, frame: str | bytes) -> int:
        if self.application.registry.active_run is not None:
            try:
                await self.application.bridge.send_to_application(
                    ApplicationChannel.DEVICE,
                    frame,
                )
            except ChannelNotConnectedError:
                return 0
            return 1
        return await self.connection_registry.send_to_role(
            ExternalClientRole.DESKTOP,
            frame,
        )
