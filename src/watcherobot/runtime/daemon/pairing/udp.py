"""Daemon-initiated multi-interface UDP transport for watcher-lan-pairing/1.0."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import logging
import re
import socket
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from watcherobot.runtime.daemon.pairing.protocol import (
    DiscoverRequest,
    DiscoverResponse,
    LinkReuniteAccept,
    LinkReuniteAvailable,
    LinkReuniteRequest,
    PairAccept,
    PairBusy,
    PairCancel,
    PairConfirmAccept,
    PairConfirmCancel,
    PairConfirmPending,
    PairConfirmReject,
    PairConfirmRequest,
    PairingProtocolError,
    encode_udp_message,
    parse_udp_message,
)
from watcherobot.runtime.daemon.pairing.session import (
    DevicePairingSession,
    DevicePairingState,
    PairingSessionError,
)
from watcherobot.runtime.daemon.port_diagnostics import (
    RuntimePortConflictError,
    classify_port_bind_error,
    diagnose_port_conflict,
)
from watcherobot.runtime.daemon.udp_socket import (
    create_udp_socket,
    select_windows_ipv4_interface,
)

PAIRING_UDP_PORT = 37021
PAIRING_BROADCAST_ADDRESS = "255.255.255.255"
DEFAULT_BROADCAST_INTERVAL_SECONDS = 1.0

_LOGGER = logging.getLogger(__name__)
_ACCOUNT_PROBE_LIMIT = 3
_LAN_NETWORKS = tuple(
    ipaddress.IPv4Network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
    )
)


def is_account_peer_ip(value: object) -> bool:
    """Only a single literal private IPv4 address. Never resolve a name or range."""
    if not isinstance(value, str) or len(value) > 15:
        return False
    try:
        peer = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return False
    return any(peer in network for network in _LAN_NETWORKS)


StateListener = Callable[
    [Mapping[str, object]],
    Awaitable[None] | None,
]


@dataclass(frozen=True)
class PairingUdpInterface:
    """One active IPv4 LAN path used by the pairing service."""

    interface_name: str
    local_ip: str
    netmask: str
    broadcast_ip: str

    @property
    def tunnel_hint(self) -> bool:
        # A hint only: a VPN or bridged adapter may be the only usable path.
        return self.local_ip.startswith(("198.18.", "198.19.")) or bool(
            re.search(r"(?:^|[\s_-])(?:utun|tun|tap|vpn|wireguard|tailscale|wintun|clash|meta|wg)(?:\d+|\b|_)",
                      self.interface_name, re.IGNORECASE)
        )

    def contains_peer(self, peer: ipaddress.IPv4Address) -> bool:
        network = ipaddress.IPv4Interface(f"{self.local_ip}/{self.netmask}").network
        return peer in network and peer not in (network.network_address, network.broadcast_address)


@dataclass(frozen=True)
class PairingExpiredEvent:
    """Snapshot of the pairing attempt that just expired."""

    request_id: str | None
    last_error: str | None
    reuniting: bool
    confirming: bool
    local_device_id: str | None
    account_device_id: str | None


@dataclass(frozen=True)
class _AccountPeer:
    scope: tuple[str, bytes] = field(repr=False)
    interface: PairingUdpInterface | None
    ip: str = field(repr=False)
    expires_at: float


DatagramHandler = Callable[
    [bytes, tuple[str, int]],
    Coroutine[Any, Any, bool],
]


class PairingUdpChannelContract(Protocol):
    """Transport boundary used to test channel reconciliation without real NICs."""

    interface: PairingUdpInterface

    @property
    def bound_port(self) -> int: ...

    def send_broadcast(self, data: bytes) -> None: ...

    def send_unicast(self, data: bytes, address: tuple[str, int]) -> None: ...

    def close(self) -> None: ...


ChannelFactory = Callable[
    [PairingUdpInterface, int, DatagramHandler],
    Awaitable[PairingUdpChannelContract],
]
InterfaceProvider = Callable[[], Sequence[PairingUdpInterface]]
EventLogger = Callable[[str], object]


def _field(value: object, name: str, default: object = None) -> object:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def collect_lan_interfaces(
    *,
    interface_addresses: Mapping[str, Sequence[object]] | None = None,
    interface_stats: Mapping[str, object] | None = None,
) -> tuple[PairingUdpInterface, ...]:
    """Return active broadcast-capable IPv4 interfaces without cross-NIC deduplication."""
    if interface_addresses is None or interface_stats is None:
        import psutil

        if interface_addresses is None:
            interface_addresses = psutil.net_if_addrs()
        if interface_stats is None:
            interface_stats = psutil.net_if_stats()

    interfaces: set[PairingUdpInterface] = set()
    for interface_name, addresses in interface_addresses.items():
        stats = interface_stats.get(interface_name)
        if stats is not None and not bool(_field(stats, "isup", False)):
            continue
        for address in addresses:
            if _field(address, "family") != socket.AF_INET:
                continue
            ip_value = _field(address, "address")
            netmask = _field(address, "netmask")
            if not isinstance(ip_value, str) or not isinstance(netmask, str):
                continue
            try:
                ip = ipaddress.IPv4Address(ip_value)
                ipv4_interface = ipaddress.IPv4Interface(
                    f"{ip_value}/{netmask}"
                )
            except (ipaddress.AddressValueError, ipaddress.NetmaskValueError):
                continue
            if (
                ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_unspecified
            ):
                continue
            network = ipv4_interface.network
            if network.prefixlen >= 31:
                continue
            broadcast_ip = str(network.broadcast_address)
            if broadcast_ip == PAIRING_BROADCAST_ADDRESS:
                continue
            interfaces.add(
                PairingUdpInterface(
                    interface_name=interface_name,
                    local_ip=ip_value,
                    netmask=netmask,
                    broadcast_ip=broadcast_ip,
                )
            )

    return tuple(
        sorted(
            interfaces,
            key=lambda item: (
                item.interface_name.casefold(),
                ipaddress.IPv4Address(item.local_ip),
                item.netmask,
            ),
        )
    )


class PairingUdpChannel(asyncio.DatagramProtocol):
    """One UDP socket bound to one local interface IPv4 address."""

    def __init__(
        self,
        *,
        interface: PairingUdpInterface,
        datagram_handler: DatagramHandler,
    ) -> None:
        self.interface = interface
        self._datagram_handler = datagram_handler
        self._transport: asyncio.DatagramTransport | None = None
        self._receive_tasks: set[asyncio.Task[bool]] = set()
        self._receive_failed = False
        self._sending = False
        self._send_error: OSError | None = None

    @classmethod
    async def open(
        cls,
        interface: PairingUdpInterface,
        port: int,
        datagram_handler: DatagramHandler,
    ) -> PairingUdpChannel:
        protocol = cls(
            interface=interface,
            datagram_handler=datagram_handler,
        )
        loop = asyncio.get_running_loop()
        sock = create_udp_socket((interface.local_ip, port), allow_broadcast=True)
        try:
            select_windows_ipv4_interface(sock, interface.interface_name)
            transport, _ = await loop.create_datagram_endpoint(
                lambda: protocol,
                sock=sock,
            )
        except BaseException:
            sock.close()
            raise
        if protocol._transport is None:
            transport.close()
            raise RuntimeError(
                "pairing UDP channel transport did not initialize"
            )
        return protocol

    @property
    def is_healthy(self) -> bool:
        return (
            self._transport is not None
            and not self._transport.is_closing()
            and not self._receive_failed
        )

    @property
    def bound_port(self) -> int:
        transport = self._transport
        if transport is None:
            raise RuntimeError("pairing UDP channel is not running")
        socket_info = transport.get_extra_info("sockname")
        if socket_info is None:
            raise RuntimeError("pairing UDP channel has no socket address")
        return int(socket_info[1])

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = cast(asyncio.DatagramTransport, transport)
        self._receive_failed = False

    def connection_lost(self, _exc: Exception | None) -> None:
        self._transport = None

    def error_received(self, exc: Exception) -> None:
        # Some asyncio transports report sendto errors inline instead of
        # raising. A rejected destination does not break the receive loop.
        if self._sending and isinstance(exc, OSError):
            self._send_error = exc
            return
        self._receive_failed = True
        _LOGGER.warning(
            "Pairing UDP channel error interface=%s local=%s error=%s",
            self.interface.interface_name,
            self.interface.local_ip,
            exc,
        )

    def datagram_received(
        self,
        data: bytes,
        address: tuple[str, int],
    ) -> None:
        task: asyncio.Task[bool] = asyncio.create_task(
            self._datagram_handler(data, address),
            name=(
                "daemon-pairing-udp-receive-"
                f"{self.interface.interface_name}-{self.interface.local_ip}"
            ),
        )
        self._receive_tasks.add(task)
        task.add_done_callback(self._receive_tasks.discard)

    def send_broadcast(self, data: bytes) -> None:
        self._send(data, (self.interface.broadcast_ip, PAIRING_UDP_PORT))

    def send_unicast(
        self,
        data: bytes,
        address: tuple[str, int],
    ) -> None:
        self._send(data, address)

    def _send(self, data: bytes, address: tuple[str, int]) -> None:
        transport = self._transport
        if transport is None:
            raise RuntimeError("pairing UDP channel is not running")
        self._sending = True
        try:
            transport.sendto(data, address)
            if self._send_error is not None:
                raise self._send_error
        finally:
            self._sending = False
            self._send_error = None

    def close(self) -> None:
        for task in tuple(self._receive_tasks):
            task.cancel()
        self._receive_tasks.clear()
        transport = self._transport
        self._transport = None
        if transport is not None:
            transport.close()


async def _open_pairing_udp_channel(
    interface: PairingUdpInterface,
    port: int,
    datagram_handler: DatagramHandler,
) -> PairingUdpChannelContract:
    return await PairingUdpChannel.open(
        interface,
        port,
        datagram_handler,
    )


class PairingUdpService:
    """Own one global pairing session and a dynamic channel per local IPv4."""

    def __init__(
        self,
        *,
        session: DevicePairingSession,
        port: int = PAIRING_UDP_PORT,
        broadcast_interval_seconds: float = DEFAULT_BROADCAST_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        state_listener: StateListener | None = None,
        interface_provider: InterfaceProvider = collect_lan_interfaces,
        channel_factory: ChannelFactory = _open_pairing_udp_channel,
        event_logger: EventLogger | None = None,
        idle_listener: Callable[[], Awaitable[None]] | None = None,
        availability_listener: Callable[[LinkReuniteAvailable, str], Awaitable[bool]] | None = None,
        discovery_listener: Callable[
            [DiscoverResponse, str, PairingUdpInterface | None],
            Awaitable[bool] | bool,
        ] | None = None,
        expired_listener: Callable[
            [PairingExpiredEvent],
            Awaitable[bool] | bool,
        ] | None = None,
    ) -> None:
        self._session = session
        self._requested_port = port
        self._broadcast_interval_seconds = broadcast_interval_seconds
        self._clock = clock
        self._state_listener = state_listener
        self._interface_provider = interface_provider
        self._channel_factory = channel_factory
        self._event_logger = event_logger
        self._idle_listener = idle_listener
        self._availability_listener = availability_listener
        self._discovery_listener = discovery_listener
        self._expired_listener = expired_listener
        self._channels: dict[
            PairingUdpInterface,
            PairingUdpChannelContract,
        ] = {}
        self._channel_errors: dict[PairingUdpInterface, str] = {}
        self._broadcast_task: asyncio.Task[None] | None = None
        self._selected_interface: PairingUdpInterface | None = None
        self._account_hint: _AccountPeer | None = None
        self._scan_peer: _AccountPeer | None = None
        self._scan_id: str | None = None
        self._probe_status = "no_candidate"
        self._probe_count = 0
        self._unicast_probe = False
        self._target_peer_ip: str | None = None
        self._submitted_request_id: str | None = None
        self._last_receive_context: dict[str, str] | None = None
        self._refresh_lock = asyncio.Lock()
        self._running = False

    @property
    def bound_port(self) -> int:
        if not self._running:
            raise RuntimeError("pairing UDP service is not running")
        first_channel = next(iter(self._channels.values()), None)
        if first_channel is not None:
            return first_channel.bound_port
        return self._requested_port

    @property
    def active_interfaces(self) -> tuple[PairingUdpInterface, ...]:
        return tuple(sorted(self._channels, key=lambda item: item.tunnel_hint))

    def lan_diagnostics(self) -> dict[str, object]:
        # Late transport errors have no reliable send/receive attribution.
        # Report the affected interface until refresh replaces the channel.
        failed = set(self._channel_errors)
        failed.update(
            nic for nic, channel in self._channels.items()
            if not getattr(channel, "is_healthy", True)
        )
        return {
            "lan_interfaces": sum(not nic.tunnel_hint for nic in self._channels),
            "udp_interfaces": len(self._channels),
            "failed_interfaces": len(failed),
            "unicast_probe": self._unicast_probe,
            "probe_status": self._probe_status,
        }

    @property
    def channel_errors(self) -> Mapping[PairingUdpInterface, str]:
        return dict(self._channel_errors)

    @property
    def last_receive_context(self) -> Mapping[str, str] | None:
        if self._last_receive_context is None:
            return None
        return dict(self._last_receive_context)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        try:
            await self.refresh_channels(require_channel=True)
        except Exception:
            self._running = False
            self._close_all_channels()
            raise
        if self._idle_listener is not None:
            self._broadcast_task = asyncio.create_task(
                self._broadcast_loop(), name="daemon-pairing-udp-broadcast"
            )

    async def stop(self) -> None:
        task = self._broadcast_task
        self._broadcast_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._close_all_channels()
        self._channel_errors.clear()
        self._account_hint = None
        self._scan_peer = None
        self._scan_id = None
        self._probe_status = "no_candidate"
        self._unicast_probe = False
        self._selected_interface = None
        self._target_peer_ip = None
        self._submitted_request_id = None
        self._running = False

    async def refresh_channels(
        self,
        *,
        require_channel: bool = False,
    ) -> tuple[PairingUdpInterface, ...]:
        """Reconcile live sockets with the current network interface snapshot."""
        if not self._running:
            raise RuntimeError("pairing UDP service is not running")
        async with self._refresh_lock:
            desired = tuple(dict.fromkeys(self._interface_provider()))
            desired_set = set(desired)

            stale = [
                interface
                for interface in self._channels
                if interface not in desired_set
            ]
            for interface in stale:
                channel = self._channels.pop(interface)
                channel.close()
                if self._account_hint and self._account_hint.interface == interface:
                    self._account_hint = None
                if self._selected_interface == interface:
                    self._selected_interface = None
                self._emit_event(
                    "Pairing UDP channel removed "
                    f"(interface={interface.interface_name}, "
                    f"local={interface.local_ip})"
                )

            last_conflict_error: OSError | None = None
            for interface in desired:
                existing = self._channels.get(interface)
                if existing is not None:
                    if getattr(existing, "is_healthy", True):
                        self._channel_errors.pop(interface, None)
                        continue
                    self._channels.pop(interface, None)
                    existing.close()
                    if self._selected_interface == interface:
                        self._selected_interface = None
                    self._emit_event(
                        "Pairing UDP channel rebuilding after receive error "
                        f"(interface={interface.interface_name}, "
                        f"local={interface.local_ip})",
                        warning=True,
                    )
                handler = self._handler_for(interface)
                try:
                    channel = await self._channel_factory(
                        interface,
                        self._requested_port,
                        handler,
                    )
                except (OSError, RuntimeError) as exc:
                    if isinstance(exc, OSError) and classify_port_bind_error(exc) is not None:
                        last_conflict_error = exc
                    self._channel_errors[interface] = str(exc)
                    self._emit_event(
                        "Unable to open pairing UDP channel "
                        f"(interface={interface.interface_name}, "
                        f"local={interface.local_ip}, "
                        f"broadcast={interface.broadcast_ip}, "
                        f"error={exc})",
                        warning=True,
                    )
                    continue
                self._channels[interface] = channel
                self._channel_errors.pop(interface, None)
                self._emit_event(
                    "Pairing UDP channel ready "
                    f"(interface={interface.interface_name}, "
                    f"local={interface.local_ip}, "
                    f"broadcast={interface.broadcast_ip}, "
                    f"port={channel.bound_port})"
                )

            for interface in tuple(self._channel_errors):
                if interface not in desired_set:
                    self._channel_errors.pop(interface, None)

            if require_channel and desired and not self._channels:
                if last_conflict_error is not None and self._requested_port > 0:
                    raise RuntimePortConflictError(
                        diagnose_port_conflict(
                            self._requested_port,
                            protocol="udp",
                            service="pairing_udp",
                            exc=last_conflict_error,
                        )
                    ) from last_conflict_error
                raise RuntimeError(
                    "no pairing UDP interface could be bound"
                )

            return self.active_interfaces

    def _account_interface(self, address: str) -> PairingUdpInterface | None:
        if not is_account_peer_ip(address):
            return None
        peer = ipaddress.IPv4Address(address)
        matches = []
        for nic in self.active_interfaces:
            if address in (nic.local_ip, nic.broadcast_ip):
                return None
            if not nic.tunnel_hint and nic.contains_peer(peer):
                matches.append(nic)
        return matches[0] if len(matches) == 1 else None

    def clear_account_hint(self) -> None:
        self._account_hint = None
        self._scan_peer = None

    def forget_idle_peer(self, device_id: str) -> None:
        # A callback timeout releases the session before logout can arrive.
        if (
            self._session.state is DevicePairingState.IDLE
            and self._account_hint
            and self._account_hint.scope[0] == device_id
        ):
            self.clear_account_hint()

    def _start_probe(self, address: str | None) -> None:
        request = self._session.current_request
        self._scan_id = request.request_id if request else None
        self._probe_count = 0
        self._unicast_probe = False
        self._probe_status = "no_candidate"
        self._scan_peer = None
        scope = self._session.account_retry_scope
        now = self._clock()
        hint = self._account_hint
        if hint and (scope != hint.scope or now >= hint.expires_at):
            self._account_hint = None
        if not scope:
            return
        if address is not None:
            # A USB or user-supplied address expires with this request. Only a verified
            # account reply can promote an address into the existing retry cache.
            self._account_hint = None
            # The user may have just switched networks. Bind only after the
            # first channel refresh, and never migrate a target between NICs.
            self._scan_peer = _AccountPeer(scope, None, address, now + 10.0)
        else:
            self._scan_peer = self._account_hint
        if self._scan_peer:
            self._probe_status = "not_attempted"

    def activate(self, *, peer_ip: str | None = None, account_peer_ip: str | None = None) -> None:
        if not self._running:
            raise RuntimeError("pairing UDP service is not running")
        if self._session.state not in {
            DevicePairingState.DISCOVERING,
            DevicePairingState.CONNECTING,
            DevicePairingState.RECONNECTING,
        }:
            raise PairingSessionError("invalid_state_transition")
        if self._session.state is DevicePairingState.DISCOVERING:
            self._selected_interface = None
            self._start_probe(account_peer_ip)
        if peer_ip is not None:
            try:
                parsed_peer = ipaddress.IPv4Address(peer_ip)
            except ipaddress.AddressValueError as exc:
                raise PairingSessionError("invalid_device_ip") from exc
            allow_routed = isinstance(self._session.current_request, PairConfirmRequest) or (
                isinstance(self._session.current_request, LinkReuniteRequest)
                and self._session.local_device_id is not None
            )
            if (
                parsed_peer.is_loopback
                or parsed_peer.is_multicast
                or parsed_peer.is_unspecified
                or (
                    not allow_routed
                    and self._channel_for_peer(str(parsed_peer)) is None
                )
                or (allow_routed and not self._channels)
            ):
                raise PairingSessionError("invalid_device_ip")
            self._target_peer_ip = str(parsed_peer)
        else:
            self._target_peer_ip = None
        if self._broadcast_task is None or self._broadcast_task.done():
            self._broadcast_task = asyncio.create_task(
                self._broadcast_loop(),
                name="daemon-pairing-udp-broadcast",
            )

    def _probe_target(self) -> tuple[PairingUdpChannelContract | None, str | None]:
        scope = self._session.account_retry_scope
        if not self._session.account_device_id and self._target_peer_ip:
            channel = self._channel_for_peer(self._target_peer_ip)
            if channel is None and self._session.local_device_id is not None:
                # Prefer non-tunnel physical LAN interfaces (active_interfaces sorts
                # tunnel_hint=False first) rather than arbitrary dict insertion order.
                channel = next(
                    (
                        ch
                        for iface in self.active_interfaces
                        if (ch := self._channels.get(iface)) is not None
                    ),
                    None,
                )
            return channel, self._target_peer_ip
        # An account response is only a short-lived destination hint. The new
        # request is signed for the original adapter and authenticated as usual.
        hint = self._scan_peer
        if hint is None:
            return None, None
        if self._clock() >= hint.expires_at or hint.scope != scope:
            self.clear_account_hint()
            if self._probe_status == "not_attempted":
                self._probe_status = "no_candidate"
            return None, None
        interface = self._account_interface(hint.ip)
        if not interface or (hint.interface is not None and hint.interface != interface):
            self.clear_account_hint()
            self._probe_status = "outside_lan"
            return None, None
        if hint.interface is None:
            self._scan_peer = _AccountPeer(hint.scope, interface, hint.ip, hint.expires_at)
        return self._channels.get(interface), hint.ip

    async def send_discover(
        self,
        request: DiscoverRequest,
        *,
        peer_ip: str | None = None,
    ) -> bool:
        """Send one stateless LAN discovery probe without touching session state."""

        if not self._running:
            raise RuntimeError("pairing UDP service is not running")
        await self.refresh_channels()
        datagram = encode_udp_message(request)
        if peer_ip is not None:
            try:
                parsed_peer = ipaddress.IPv4Address(peer_ip)
            except ipaddress.AddressValueError as exc:
                raise PairingSessionError("invalid_device_ip") from exc
            if (
                parsed_peer.is_loopback
                or parsed_peer.is_multicast
                or parsed_peer.is_unspecified
            ):
                raise PairingSessionError("invalid_device_ip")
            target_ip = str(parsed_peer)
            matched = self._channel_for_peer(target_ip)
            channels_to_try = (
                [matched]
                if matched is not None
                else [
                    ch
                    for iface in self.active_interfaces
                    if (ch := self._channels.get(iface)) is not None
                ]
            )
            if not channels_to_try:
                return False
            sent = False
            for channel in channels_to_try:
                try:
                    channel.send_unicast(datagram, (target_ip, PAIRING_UDP_PORT))
                except (OSError, RuntimeError) as exc:
                    self._emit_event(
                        f"Discovery UDP unicast failed (peer={target_ip}, error={exc})",
                        warning=True,
                    )
                    continue
                sent = True
                if matched is not None:
                    break
            return sent

        sent = False
        for interface in self.active_interfaces:
            broadcast_channel = self._channels.get(interface)
            if broadcast_channel is None:
                continue
            try:
                broadcast_channel.send_broadcast(datagram)
            except (OSError, RuntimeError) as exc:
                self._channel_errors[interface] = str(exc)
                self._emit_event(
                    "Discovery UDP broadcast failed "
                    f"(interface={interface.interface_name}, "
                    f"local={interface.local_ip}, error={exc})",
                    warning=True,
                )
                continue
            sent = True
        return sent

    async def broadcast_once(self) -> bool:
        request = self._session.current_request
        if (
            not self._running
            or request is None
            or self._session.state is not DevicePairingState.DISCOVERING
        ):
            return False

        await self.refresh_channels()
        if (
            self._session.state is not DevicePairingState.DISCOVERING
            or self._session.current_request is not request
        ):
            return False
        if isinstance(request, PairConfirmRequest):
            if self._session.confirm_pending:
                return True
            target_ip = self._target_peer_ip or self._session.expected_peer_ip
            if not target_ip:
                return False
            confirm_datagram = encode_udp_message(request)
            matched = self._channel_for_peer(target_ip)
            channels_to_try = (
                [matched]
                if matched is not None
                else [
                    ch
                    for iface in self.active_interfaces
                    if (ch := self._channels.get(iface)) is not None
                ]
            )
            sent = False
            for channel in channels_to_try:
                try:
                    channel.send_unicast(confirm_datagram, (target_ip, PAIRING_UDP_PORT))
                except (OSError, RuntimeError) as exc:
                    self._emit_event(
                        f"Confirm pairing UDP unicast failed (peer={target_ip}, error={exc})",
                        warning=True,
                    )
                    continue
                self._unicast_probe = True
                sent = True
                if matched is not None:
                    break
            return sent
        account_scan = self._session.account_device_id is not None
        if request.request_id != self._scan_id:
            self._start_probe(None)
        datagram = None if account_scan else encode_udp_message(request)
        sent = False
        if not account_scan:
            self._unicast_probe = False
        target_channel, target_peer_ip = self._probe_target()
        for interface in self.active_interfaces:
            iface_channel = self._channels.get(interface)
            if iface_channel is None:
                continue
            interface_datagram = datagram
            if interface_datagram is None:
                interface_datagram = encode_udp_message(
                    self._session.account_request_for_interface(interface.local_ip),
                )
            if iface_channel is target_channel and target_peer_ip and (
                not account_scan or self._probe_count < _ACCOUNT_PROBE_LIMIT
            ):
                if account_scan:
                    self._probe_count += 1
                try:
                    iface_channel.send_unicast(interface_datagram, (target_peer_ip, PAIRING_UDP_PORT))
                except (OSError, RuntimeError) as exc:
                    self._channel_errors[interface] = str(exc)
                    if account_scan and not self._unicast_probe and self._probe_status != "reply_rejected":
                        self._probe_status = "send_failed"
                    self._emit_event("Pairing UDP unicast failed", warning=True)
                else:
                    if account_scan and not self._unicast_probe:
                        if self._probe_status != "reply_rejected":
                            self._probe_status = "sent"
                        self._emit_event("Pairing UDP directed probe submitted")
                    self._unicast_probe = True
                    sent = True
            try:
                iface_channel.send_broadcast(interface_datagram)
            except (OSError, RuntimeError) as exc:
                self._channel_errors[interface] = str(exc)
                # Broadcast may be prohibited even though directed UDP works.
                # Keep the receiving socket alive for the pending reply.
                if iface_channel is not target_channel or not self._unicast_probe:
                    iface_channel.close()
                    self._channels.pop(interface, None)
                    if self._selected_interface == interface:
                        self._selected_interface = None
                self._emit_event(
                    "Pairing UDP broadcast failed "
                    f"(interface={interface.interface_name}, "
                    f"local={interface.local_ip}, "
                    f"broadcast={interface.broadcast_ip}, "
                    f"error={exc})",
                    warning=True,
                )
                continue
            sent = True
        # Local socket submission only. Do not imply delivery or log request contents.
        if sent and self._submitted_request_id != request.request_id:
            self._submitted_request_id = request.request_id
            self._emit_event("Pairing UDP probe submitted")
        return sent

    async def handle_datagram(
        self,
        data: bytes,
        address: tuple[str, int],
        *,
        interface: PairingUdpInterface | None = None,
    ) -> bool:
        try:
            message = parse_udp_message(data)
            if isinstance(message, LinkReuniteAvailable):
                if self._availability_listener is None:
                    return False
                return await self._availability_listener(message, address[0])
            if isinstance(message, DiscoverResponse):
                if self._discovery_listener is None:
                    return False
                outcome = self._discovery_listener(message, address[0], interface)
                if inspect.isawaitable(outcome):
                    return bool(await outcome)
                return bool(outcome)
            if isinstance(message, PairAccept):
                self._session.accept_device(
                    message,
                    peer_ip=address[0],
                    now=self._clock(),
                )
                self._selected_interface = interface
                self._record_receive_context(address[0], interface)
            elif isinstance(message, PairConfirmPending):
                self._session.mark_confirm_pending(
                    message,
                    peer_ip=address[0],
                    now=self._clock(),
                )
                self._selected_interface = interface
                self._record_receive_context(address[0], interface)
            elif isinstance(message, PairConfirmAccept):
                self._session.accept_confirm(
                    message,
                    peer_ip=address[0],
                    now=self._clock(),
                )
                self._selected_interface = interface
                self._record_receive_context(address[0], interface)
            elif isinstance(message, PairConfirmReject):
                self._session.reject_confirm(
                    message,
                    peer_ip=address[0],
                )
                self._record_receive_context(address[0], interface)
            elif isinstance(message, LinkReuniteAccept):
                # MAC verification happens inside the session; a wrong MAC
                # raises PairingSessionError and lands in the shared reject
                # path below without disturbing the scan.
                try:
                    self._session.accept_reunite(
                        message,
                        peer_ip=address[0],
                        now=self._clock(),
                        local_ip=interface.local_ip if interface is not None else None,
                    )
                except PairingSessionError:
                    current = self._session.current_request
                    if (
                        self._session.account_retry_scope
                        and current
                        and self._session.state is DevicePairingState.DISCOVERING
                        and message.request_id == current.request_id
                        and self._probe_status != "reply_rejected"
                    ):
                        self._probe_status = "reply_rejected"
                        self._emit_event("Pairing UDP response rejected", warning=True)
                    raise
                scope = self._session.account_retry_scope
                if scope:
                    self._probe_status = "reply_accepted"
                    self._scan_peer = None
                if scope and interface and interface.contains_peer(ipaddress.IPv4Address(address[0])):
                    self._account_hint = _AccountPeer(scope, interface, address[0], self._clock() + 300)
                self._selected_interface = interface
                self._record_receive_context(address[0], interface)
            elif isinstance(message, PairBusy):
                self._session.reject_busy(message)
                self._record_receive_context(address[0], interface)
            else:
                return False
        except (PairingProtocolError, PairingSessionError):
            return False

        await self._notify_state()
        return True

    async def cancel_pairing(self, *, notify: bool = True) -> bool:
        cancel_message = self._session.pending_cancel_message()
        confirm_cancel = self._session.pending_confirm_cancel_message()
        peer_ip = self._session.expected_peer_ip
        cancelled = self._session.cancel()
        if not cancelled:
            return False
        self.clear_account_hint()
        self._scan_id = None
        self._send_cancel_message(
            cancel_message or confirm_cancel,
            peer_ip,
            event_prefix="Pairing UDP cancel failed",
        )
        self._selected_interface = None
        self._target_peer_ip = None
        if notify:
            await self._notify_state()
        return True

    async def expire_once(self) -> bool:
        cancel_message = self._session.pending_cancel_message()
        confirm_cancel = self._session.pending_confirm_cancel_message()
        peer_ip = self._session.expected_peer_ip
        expired_request = self._session.current_request
        was_reuniting = self._session.reuniting
        was_confirming = self._session.confirming
        expired_local_device_id = self._session.local_device_id
        expired_account_device_id = self._session.account_device_id
        expired = self._session.expire(now=self._clock())
        if expired:
            last_error_raw = self._session.snapshot()["last_error"]
            last_error = last_error_raw if isinstance(last_error_raw, str) else None
            self._scan_peer = None
            self._scan_id = None
            if last_error == "reunite_unavailable":
                self._account_hint = None
                if self._probe_status == "sent":
                    self._probe_status = "no_valid_reply"
            self._emit_event(
                f"Device pairing expired (reason={last_error}, "
                f"network={self.lan_diagnostics()})",
                warning=True,
            )
            self._send_cancel_message(
                cancel_message or confirm_cancel,
                peer_ip,
                event_prefix="Pairing UDP timeout cancel failed",
            )
            self._selected_interface = None
            self._target_peer_ip = None
            handled = False
            if self._expired_listener is not None:
                event = PairingExpiredEvent(
                    request_id=(
                        expired_request.request_id
                        if expired_request is not None
                        else None
                    ),
                    last_error=last_error,
                    reuniting=was_reuniting,
                    confirming=was_confirming,
                    local_device_id=expired_local_device_id,
                    account_device_id=expired_account_device_id,
                )
                outcome = self._expired_listener(event)
                handled = bool(
                    await outcome if inspect.isawaitable(outcome) else outcome
                )
            if not handled:
                await self._notify_state()
        return expired

    def _send_cancel_message(
        self,
        cancel_message: PairCancel | PairConfirmCancel | None,
        peer_ip: str | None,
        *,
        event_prefix: str,
    ) -> None:
        if cancel_message is None or peer_ip is None:
            return
        channel = self._channel_for_peer(peer_ip)
        if channel is None:
            first_iface = next(iter(self.active_interfaces), None)
            channel = self._channels.get(first_iface) if first_iface is not None else None
        if channel is None:
            return
        try:
            channel.send_unicast(
                encode_udp_message(cancel_message),
                (peer_ip, PAIRING_UDP_PORT),
            )
        except (OSError, RuntimeError) as exc:
            self._emit_event(
                f"{event_prefix} (peer={peer_ip}, error={exc})",
                warning=True,
            )

    def _handler_for(
        self,
        interface: PairingUdpInterface,
    ) -> DatagramHandler:
        async def handler(
            data: bytes,
            address: tuple[str, int],
        ) -> bool:
            return await self.handle_datagram(
                data,
                address,
                interface=interface,
            )

        return handler

    def _record_receive_context(
        self,
        peer_ip: str,
        interface: PairingUdpInterface | None,
    ) -> None:
        if interface is None:
            self._last_receive_context = None
            return
        self._last_receive_context = {
            "peer_ip": peer_ip,
            "local_ip": interface.local_ip,
            "interface_name": interface.interface_name,
        }
        self._emit_event(
            "Pairing UDP response accepted "
            f"(peer={peer_ip}, local={interface.local_ip}, "
            f"interface={interface.interface_name})"
        )

    def _emit_event(
        self,
        message: str,
        *,
        warning: bool = False,
    ) -> None:
        if warning:
            _LOGGER.warning(message)
        else:
            _LOGGER.info(message)
        logger = self._event_logger
        if logger is not None:
            logger(message)

    def _channel_for_peer(
        self,
        peer_ip: str,
    ) -> PairingUdpChannelContract | None:
        selected = self._selected_interface
        if selected is not None:
            selected_channel = self._channels.get(selected)
            if selected_channel is not None:
                return selected_channel
        try:
            peer = ipaddress.IPv4Address(peer_ip)
        except ipaddress.AddressValueError:
            return None
        for interface in self.active_interfaces:
            if interface.contains_peer(peer):
                return self._channels[interface]
        return None

    def _close_all_channels(self) -> None:
        for channel in self._channels.values():
            channel.close()
        self._channels.clear()

    async def _broadcast_loop(self) -> None:
        while self._running and (
            self._idle_listener is not None
            or self._session.state in {
                DevicePairingState.DISCOVERING,
                DevicePairingState.CONNECTING,
                DevicePairingState.RECONNECTING,
            }
        ):
            if (
                self._session.state is DevicePairingState.IDLE
                and self._idle_listener is not None
            ):
                await self._idle_listener()
            if self._session.state is DevicePairingState.DISCOVERING:
                await self.broadcast_once()
            await asyncio.sleep(self._broadcast_interval_seconds)
            await self.expire_once()

    async def _notify_state(self) -> None:
        listener = self._state_listener
        if listener is None:
            return
        result = listener(self._session.snapshot())
        if inspect.isawaitable(result):
            await result
