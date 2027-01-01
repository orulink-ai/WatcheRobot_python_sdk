from __future__ import annotations

import asyncio
import ctypes
import json
import socket
import sys
from collections.abc import Awaitable, Callable, Sequence
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from watcherobot.runtime.daemon import udp_socket
from watcherobot.runtime.daemon.pairing.protocol import PairAccept, encode_udp_message
from watcherobot.runtime.daemon.pairing.session import (
    DevicePairingSession,
    DevicePairingState,
)
from watcherobot.runtime.daemon.pairing.udp import (
    PairingUdpChannel,
    PairingUdpInterface,
    PairingUdpService,
    collect_lan_interfaces,
)
from watcherobot.runtime.daemon.udp_socket import create_udp_socket

DAEMON_ID = "f730f29e670c49f7a3320c4314eb9805"
REQUEST_ID = "21a9dbf05ea3443480e62076f79a3b12"
SESSION_TOKEN = (
    "f84a1e16ce6f35f14d167f227a93ea93"
    "d1a9c4d9eb5517112030f2839d57ae4b"
)

DatagramHandler = Callable[
    [bytes, tuple[str, int], PairingUdpInterface],
    Awaitable[bool],
]


class FakePairingUdpChannel:
    def __init__(
        self,
        interface: PairingUdpInterface,
        *,
        bound_port: int,
        datagram_handler: DatagramHandler,
    ) -> None:
        self.interface = interface
        self.bound_port = bound_port
        self.datagram_handler = datagram_handler
        self.broadcasts: list[bytes] = []
        self.unicasts: list[tuple[bytes, tuple[str, int]]] = []
        self.closed = False

    def send_broadcast(self, data: bytes) -> None:
        self.broadcasts.append(data)

    def send_unicast(self, data: bytes, address: tuple[str, int]) -> None:
        self.unicasts.append((data, address))

    def close(self) -> None:
        self.closed = True


class FakeChannelFactory:
    def __init__(self, *, failing_ips: Sequence[str] = ()) -> None:
        self.failing_ips = set(failing_ips)
        self.created: list[FakePairingUdpChannel] = []

    async def __call__(
        self,
        interface: PairingUdpInterface,
        port: int,
        datagram_handler: DatagramHandler,
    ) -> FakePairingUdpChannel:
        if interface.local_ip in self.failing_ips:
            raise OSError(f"cannot bind {interface.local_ip}")
        channel = FakePairingUdpChannel(
            interface,
            bound_port=port or 40000 + len(self.created),
            datagram_handler=datagram_handler,
        )
        self.created.append(channel)
        return channel


def make_session() -> DevicePairingSession:
    return DevicePairingSession(
        daemon_instance_id=DAEMON_ID,
        request_id_factory=lambda: REQUEST_ID,
    )


def lan(
    name: str,
    local_ip: str,
    broadcast_ip: str,
    *,
    netmask: str = "255.255.255.0",
) -> PairingUdpInterface:
    return PairingUdpInterface(
        interface_name=name,
        local_ip=local_ip,
        netmask=netmask,
        broadcast_ip=broadcast_ip,
    )


@pytest.mark.parametrize("failure", [ctypes.ArgumentError, TypeError, OSError])
def test_windows_adapter_lookup_failure_keeps_source_binding(monkeypatch, failure) -> None:
    api = Mock()
    api.ConvertInterfaceAliasToLuid.side_effect = failure("unsupported alias")
    monkeypatch.setattr(udp_socket, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=api), raising=False)
    sock = Mock(spec=socket.socket)
    udp_socket.select_windows_ipv4_interface(sock, "以太网")
    api.ConvertInterfaceAliasToLuid.assert_called_once()
    sock.setsockopt.assert_not_called()
    sock.close.assert_not_called()


@pytest.mark.parametrize("alias", ["以太网", "Clash Meta"])
def test_windows_adapter_alias_selects_network_order_index(monkeypatch, alias) -> None:
    def to_luid(name, out):
        assert name.value == alias
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint64))[0] = 1234
        return 0

    def to_index(luid, out):
        assert ctypes.cast(luid, ctypes.POINTER(ctypes.c_uint64))[0] == 1234
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint32))[0] = 0x1234
        return 0

    api = Mock()
    api.ConvertInterfaceAliasToLuid.side_effect = to_luid
    api.ConvertInterfaceLuidToIndex.side_effect = to_index
    monkeypatch.setattr(udp_socket, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=api), raising=False)
    sock = Mock(spec=socket.socket)
    udp_socket.select_windows_ipv4_interface(sock, alias)
    sock.setsockopt.assert_called_once_with(socket.IPPROTO_IP, 31, b"\x00\x00\x12\x34")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows IP_UNICAST_IF")
def test_windows_pairing_sockets_pin_each_available_adapter_without_sending() -> None:
    async def scenario() -> None:
        async def receive(_data: bytes, _address: tuple[str, int]) -> bool:
            return False

        interfaces = collect_lan_interfaces()
        if not interfaces:
            pytest.skip("no active IPv4 adapter")
        indices: dict[str, int] = {}
        for interface in interfaces:
            channel = await PairingUdpChannel.open(interface, 0, receive)
            try:
                assert channel._transport is not None
                sock = channel._transport.get_extra_info("socket")
                # Winsock returns the index in host order, unlike setsockopt.
                index = sock.getsockopt(socket.IPPROTO_IP, udp_socket.IP_UNICAST_IF)
                assert index in dict(socket.if_nameindex())
                indices[interface.interface_name] = index
            finally:
                channel.close()
        assert len(set(indices.values())) == len(indices)

    asyncio.run(scenario())


def test_lan_precedes_tunnel_for_overlapping_subnet_even_after_hotplug() -> None:
    async def scenario() -> None:
        tun = lan("A-VPN", "192.168.1.9", "192.168.1.255")
        wifi = lan("Wi-Fi", "192.168.1.20", "192.168.1.255")
        visible = [tun]
        factory = FakeChannelFactory()
        session = make_session()
        service = PairingUdpService(session=session, interface_provider=lambda: tuple(visible),
                                    channel_factory=factory, clock=lambda: 1.0)
        await service.start()
        try:
            visible.append(wifi)
            await service.refresh_channels()
            session.start_pairing(pairing_code="123456", target_mode="desktop_link",
                                  websocket_port=8765, now=1.0)
            service.activate(peer_ip="192.168.1.42")
            await service.broadcast_once()
            assert factory.created[1].unicasts
            assert not factory.created[0].unicasts
            assert factory.created[0].broadcasts
            assert service.lan_diagnostics()["lan_interfaces"] == 1
            visible.remove(wifi)
            await service.refresh_channels()
            assert service.lan_diagnostics()["lan_interfaces"] == 0
        finally:
            await service.stop()

    asyncio.run(scenario())


def test_collect_lan_interfaces_keeps_same_broadcast_on_distinct_interfaces() -> None:
    interfaces = collect_lan_interfaces(
        interface_addresses={
            "Ethernet": [
                {
                    "family": socket.AF_INET,
                    "address": "192.168.1.20",
                    "netmask": "255.255.255.0",
                }
            ],
            "Wi-Fi": [
                {
                    "family": socket.AF_INET,
                    "address": "192.168.1.21",
                    "netmask": "255.255.255.0",
                }
            ],
            "WSL": [
                {
                    "family": socket.AF_INET,
                    "address": "172.22.48.1",
                    "netmask": "255.255.240.0",
                }
            ],
            "PointToPoint": [
                {
                    "family": socket.AF_INET,
                    "address": "10.1.1.1",
                    "netmask": "255.255.255.255",
                }
            ],
        },
        interface_stats={
            "Ethernet": {"isup": True},
            "Wi-Fi": {"isup": True},
            "WSL": {"isup": True},
            "PointToPoint": {"isup": True},
        },
    )

    assert interfaces == (
        lan("Ethernet", "192.168.1.20", "192.168.1.255"),
        lan("Wi-Fi", "192.168.1.21", "192.168.1.255"),
        lan(
            "WSL",
            "172.22.48.1",
            "172.22.63.255",
            netmask="255.255.240.0",
        ),
    )
    assert all(item.broadcast_ip != "255.255.255.255" for item in interfaces)


def test_udp_service_reconciles_added_removed_and_changed_interfaces() -> None:
    async def scenario() -> None:
        snapshots = [
            (lan("Ethernet", "192.168.31.99", "192.168.31.255"),),
            (
                lan("Ethernet", "192.168.31.99", "192.168.31.255"),
                lan("Wi-Fi", "192.168.1.20", "192.168.1.255"),
            ),
            (lan("Wi-Fi", "192.168.1.21", "192.168.1.255"),),
        ]
        snapshot_index = 0
        factory = FakeChannelFactory()
        session = make_session()
        service = PairingUdpService(
            session=session,
            interface_provider=lambda: snapshots[snapshot_index],
            channel_factory=factory,
        )

        await service.start()
        assert service.active_interfaces == snapshots[0]
        ethernet_channel = factory.created[0]

        session.start_pairing(
            pairing_code="123456",
            target_mode="python_sdk",
            websocket_port=8765,
            now=10.0,
        )
        snapshot_index = 1
        assert await service.broadcast_once()
        assert service.active_interfaces == snapshots[1]
        wifi_old_channel = factory.created[1]
        assert len(ethernet_channel.broadcasts) == 1
        assert len(wifi_old_channel.broadcasts) == 1

        snapshot_index = 2
        assert await service.broadcast_once()
        assert service.active_interfaces == snapshots[2]
        wifi_new_channel = factory.created[2]
        assert ethernet_channel.closed
        assert wifi_old_channel.closed
        assert not wifi_new_channel.closed
        assert len(wifi_new_channel.broadcasts) == 1

        await service.stop()
        assert wifi_new_channel.closed

    asyncio.run(scenario())


def test_udp_service_closes_stale_same_ip_channel_before_rebinding() -> None:
    class SingleBindPerIpFactory(FakeChannelFactory):
        async def __call__(
            self,
            interface: PairingUdpInterface,
            port: int,
            datagram_handler: DatagramHandler,
        ) -> FakePairingUdpChannel:
            if any(
                not channel.closed
                and channel.interface.local_ip == interface.local_ip
                for channel in self.created
            ):
                raise OSError(f"address already in use: {interface.local_ip}")
            return await super().__call__(
                interface,
                port,
                datagram_handler,
            )

    async def scenario() -> None:
        old_wifi = lan(
            "Wi-Fi",
            "192.168.1.20",
            "192.168.1.255",
        )
        updated_wifi = lan(
            "Wi-Fi",
            "192.168.1.20",
            "192.168.255.255",
            netmask="255.255.0.0",
        )
        current = (old_wifi,)
        factory = SingleBindPerIpFactory()
        session = make_session()
        service = PairingUdpService(
            session=session,
            interface_provider=lambda: current,
            channel_factory=factory,
        )

        await service.start()
        old_channel = factory.created[0]
        session.start_pairing(
            pairing_code="123456",
            target_mode="python_sdk",
            websocket_port=8765,
            now=10.0,
        )
        current = (updated_wifi,)

        assert await service.broadcast_once()
        assert old_channel.closed
        assert service.active_interfaces == (updated_wifi,)
        assert len(factory.created) == 2
        assert len(factory.created[1].broadcasts) == 1
        await service.stop()

    asyncio.run(scenario())


def test_udp_service_discovers_interface_added_after_daemon_start() -> None:
    async def scenario() -> None:
        current: tuple[PairingUdpInterface, ...] = ()
        factory = FakeChannelFactory()
        session = make_session()
        service = PairingUdpService(
            session=session,
            interface_provider=lambda: current,
            channel_factory=factory,
        )

        await service.start()
        assert service.active_interfaces == ()

        session.start_pairing(
            pairing_code="123456",
            target_mode="python_sdk",
            websocket_port=8765,
            now=10.0,
        )
        current = (lan("Wi-Fi", "192.168.1.20", "192.168.1.255"),)

        assert await service.broadcast_once()
        assert service.active_interfaces == current
        assert len(factory.created[0].broadcasts) == 1
        await service.stop()

    asyncio.run(scenario())


def test_udp_service_keeps_healthy_interface_when_another_bind_fails() -> None:
    async def scenario() -> None:
        interfaces = (
            lan("Ethernet", "192.168.31.99", "192.168.31.255"),
            lan("Wi-Fi", "192.168.1.20", "192.168.1.255"),
        )
        factory = FakeChannelFactory(failing_ips=("192.168.1.20",))
        session = make_session()
        service = PairingUdpService(
            session=session,
            interface_provider=lambda: interfaces,
            channel_factory=factory,
        )

        await service.start()
        assert service.active_interfaces == (interfaces[0],)
        assert service.channel_errors == {
            interfaces[1]: "cannot bind 192.168.1.20"
        }

        session.start_pairing(
            pairing_code="123456",
            target_mode="python_sdk",
            websocket_port=8765,
            now=10.0,
        )
        assert await service.broadcast_once()
        assert len(factory.created[0].broadcasts) == 1
        await service.stop()

    asyncio.run(scenario())


def test_udp_service_start_fails_when_every_visible_interface_cannot_bind() -> None:
    async def scenario() -> None:
        wifi = lan("Wi-Fi", "192.168.1.20", "192.168.1.255")
        service = PairingUdpService(
            session=make_session(),
            interface_provider=lambda: (wifi,),
            channel_factory=FakeChannelFactory(
                failing_ips=("192.168.1.20",)
            ),
        )

        with pytest.raises(
            RuntimeError,
            match="no pairing UDP interface could be bound",
        ):
            await service.start()
        with pytest.raises(
            RuntimeError,
            match="pairing UDP service is not running",
        ):
            _ = service.bound_port

    asyncio.run(scenario())


def test_udp_service_reopens_channel_after_broadcast_failure() -> None:
    class FailingBroadcastChannel(FakePairingUdpChannel):
        def send_broadcast(self, data: bytes) -> None:
            raise OSError("network path unavailable")

    class RecoveringFactory(FakeChannelFactory):
        async def __call__(
            self,
            interface: PairingUdpInterface,
            port: int,
            datagram_handler: DatagramHandler,
        ) -> FakePairingUdpChannel:
            if not self.created:
                channel: FakePairingUdpChannel = FailingBroadcastChannel(
                    interface,
                    bound_port=port,
                    datagram_handler=datagram_handler,
                )
            else:
                channel = FakePairingUdpChannel(
                    interface,
                    bound_port=port,
                    datagram_handler=datagram_handler,
                )
            self.created.append(channel)
            return channel

    async def scenario() -> None:
        wifi = lan("Wi-Fi", "192.168.1.20", "192.168.1.255")
        factory = RecoveringFactory()
        session = make_session()
        events: list[str] = []
        service = PairingUdpService(
            session=session,
            interface_provider=lambda: (wifi,),
            channel_factory=factory,
            event_logger=events.append,
        )
        await service.start()
        session.start_pairing(
            pairing_code="123456",
            target_mode="python_sdk",
            websocket_port=8765,
            now=10.0,
        )

        assert not await service.broadcast_once()
        assert not any("probe submitted" in e for e in events)
        assert factory.created[0].closed
        assert service.active_interfaces == ()
        assert service.lan_diagnostics()["failed_interfaces"] == 1

        assert await service.broadcast_once()
        assert service.lan_diagnostics()["failed_interfaces"] == 0
        assert len(factory.created) == 2
        assert len(factory.created[1].broadcasts) == 1
        assert await service.broadcast_once()
        assert [e for e in events if "probe submitted" in e] == [
            "Pairing UDP probe submitted"
        ]
        await service.stop()

    asyncio.run(scenario())


def test_lan_diagnostics_track_async_failure_recovery_and_adapter_removal() -> None:
    async def scenario() -> None:
        loopback = lan("Loopback", "127.0.0.1", "127.255.255.255", netmask="255.0.0.0")
        visible = [loopback]
        channels: list[PairingUdpChannel] = []

        async def factory(interface, port, handler):
            channel = await PairingUdpChannel.open(interface, port, handler)
            channels.append(channel)
            return channel

        service = PairingUdpService(
            session=make_session(), port=0, interface_provider=lambda: visible, channel_factory=factory,
        )
        await service.start()
        try:
            for remove in (False, True):
                asyncio.get_running_loop().call_soon(
                    channels[-1].error_received, ConnectionResetError("delayed UDP error"),
                )
                await asyncio.sleep(0)
                assert service.lan_diagnostics()["failed_interfaces"] == 1
                if remove:
                    visible.clear()
                await service.refresh_channels()
                assert service.lan_diagnostics()["failed_interfaces"] == 0
                assert service.lan_diagnostics()["udp_interfaces"] == len(visible)
        finally:
            await service.stop()

    asyncio.run(scenario())


def test_pair_accept_and_cancel_stay_on_the_receiving_interface() -> None:
    async def scenario() -> None:
        ethernet = lan("Ethernet", "192.168.31.99", "192.168.31.255")
        wifi = lan("Wi-Fi", "192.168.1.20", "192.168.1.255")
        factory = FakeChannelFactory()
        events: list[str] = []
        session = make_session()
        service = PairingUdpService(
            session=session,
            interface_provider=lambda: (ethernet, wifi),
            channel_factory=factory,
            clock=lambda: 12.0,
            event_logger=events.append,
        )
        await service.start()
        session.start_pairing(
            pairing_code="123456",
            target_mode="python_sdk",
            websocket_port=8765,
            now=10.0,
        )
        response = PairAccept(
            request_id=REQUEST_ID,
            daemon_instance_id=DAEMON_ID,
            target_mode="python_sdk",
            session_token=SESSION_TOKEN,
        )

        assert await service.handle_datagram(
            encode_udp_message(response),
            ("192.168.1.88", 37021),
            interface=wifi,
        )
        assert session.state is DevicePairingState.CONNECTING
        assert service.last_receive_context == {
            "peer_ip": "192.168.1.88",
            "local_ip": "192.168.1.20",
            "interface_name": "Wi-Fi",
        }
        assert any(
            "peer=192.168.1.88" in event
            and "local=192.168.1.20" in event
            and "interface=Wi-Fi" in event
            for event in events
        )

        assert await service.cancel_pairing()
        ethernet_channel, wifi_channel = factory.created
        assert ethernet_channel.unicasts == []
        assert len(wifi_channel.unicasts) == 1
        payload, address = wifi_channel.unicasts[0]
        assert address == ("192.168.1.88", 37021)
        assert json.loads(payload)["type"] == "pair.cancel"
        await service.stop()

    asyncio.run(scenario())


def test_pairing_udp_channel_keeps_receiving_after_icmp_port_unreachable() -> None:
    async def scenario() -> None:
        received: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue()

        async def on_datagram(data: bytes, address: tuple[str, int]) -> bool:
            await received.put((data, address))
            return True

        loopback = lan("Loopback", "127.0.0.1", "127.255.255.255", netmask="255.0.0.0")
        channel = await PairingUdpChannel.open(loopback, 0, on_datagram)
        try:
            # Reserve and close a local UDP port so sending to it produces ICMP Port Unreachable.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as closed_sock:
                closed_sock.bind(("127.0.0.1", 0))
                closed_port = closed_sock.getsockname()[1]

            channel.send_unicast(b"probe-closed-port", ("127.0.0.1", closed_port))
            await asyncio.sleep(0.05)

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.sendto(b"reply-after-icmp", ("127.0.0.1", channel.bound_port))

            data, _addr = await asyncio.wait_for(received.get(), timeout=1.0)
            assert data == b"reply-after-icmp"
            assert channel.is_healthy
        finally:
            channel.close()

    asyncio.run(scenario())


def test_udp_service_reopens_channel_when_existing_channel_becomes_unhealthy() -> None:
    async def scenario() -> None:
        wifi = lan("Wi-Fi", "192.168.1.20", "192.168.1.255")
        factory = FakeChannelFactory()
        events: list[str] = []
        session = make_session()
        service = PairingUdpService(
            session=session,
            interface_provider=lambda: (wifi,),
            channel_factory=factory,
            event_logger=events.append,
        )
        await service.start()
        first_channel = factory.created[0]
        first_channel.is_healthy = False

        session.start_pairing(
            pairing_code="123456",
            target_mode="python_sdk",
            websocket_port=8765,
            now=10.0,
        )
        assert await service.broadcast_once() is True
        assert first_channel.closed
        assert len(factory.created) == 2
        assert len(factory.created[1].broadcasts) == 1
        assert any("rebuilding" in event.lower() or "removed" in event.lower() for event in events)
        await service.stop()

    asyncio.run(scenario())


def test_create_udp_socket_suppresses_sync_winerror_10054_before_proactor_recvfrom() -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        errors: list[Exception] = []
        received: asyncio.Queue[bytes] = asyncio.Queue()

        class ProbeProtocol(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, _addr: tuple[str, int]) -> None:
                received.put_nowait(data)

            def error_received(self, exc: Exception) -> None:
                errors.append(exc)

        sock = create_udp_socket(("127.0.0.1", 0), allow_broadcast=True)
        transport: asyncio.DatagramTransport | None = None
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as closed_sock:
                closed_sock.bind(("127.0.0.1", 0))
                closed_port = closed_sock.getsockname()[1]

            # Queue ICMP Port Unreachable before WSARecvFrom is first posted.
            sock.sendto(b"trigger-sync-connreset", ("127.0.0.1", closed_port))
            await asyncio.sleep(0.05)

            transport, _ = await loop.create_datagram_endpoint(ProbeProtocol, sock=sock)
            await asyncio.sleep(0.05)

            bound_port = transport.get_extra_info("sockname")[1]
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.sendto(b"must-arrive", ("127.0.0.1", bound_port))

            assert await asyncio.wait_for(received.get(), timeout=1.0) == b"must-arrive"
            assert errors == []
        finally:
            if transport is not None:
                transport.close()
            else:
                sock.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("deny_broadcast", [True, False])
def test_inline_udp_send_error_keeps_the_other_discovery_path(deny_broadcast: bool) -> None:
    async def scenario() -> None:
        wifi = lan("Wi-Fi", "192.168.1.20", "192.168.1.255")
        session = make_session()
        opened = []

        async def factory(interface, port, handler):
            channel = PairingUdpChannel(interface=interface, datagram_handler=handler)

            class Transport(asyncio.DatagramTransport):
                def get_extra_info(self, name, default=None):
                    return (interface.local_ip, port) if name == "sockname" else default

                def is_closing(self):
                    return False

                def sendto(self, data, addr=None):
                    # asyncio can report a synchronous send failure via the protocol.
                    if (addr[0] == interface.broadcast_ip) == deny_broadcast:
                        channel.error_received(PermissionError("blocked by adapter"))

                def close(self):
                    pass

            channel.connection_made(Transport())
            opened.append(channel)
            return channel

        service = PairingUdpService(
            session=session, interface_provider=lambda: (wifi,), channel_factory=factory,
        )
        await service.start()
        try:
            session.start_pairing(pairing_code="123456", target_mode="python_sdk", websocket_port=8765, now=10.0)
            service.activate(peer_ip="192.168.1.21")
            for _ in range(2):
                assert await service.broadcast_once()
                assert service.lan_diagnostics()["failed_interfaces"] == 1
                assert service.lan_diagnostics()["unicast_probe"] is deny_broadcast
            assert len(opened) == 1 and opened[0].is_healthy
        finally:
            await service.stop()

    asyncio.run(scenario())


def test_pairing_udp_channel_error_received_marks_channel_unhealthy() -> None:
    async def scenario() -> None:
        loopback = lan("Loopback", "127.0.0.1", "127.255.255.255", netmask="255.0.0.0")

        async def noop(_data: bytes, _address: tuple[str, int]) -> bool:
            return False

        channel = await PairingUdpChannel.open(loopback, 0, noop)
        try:
            assert channel.is_healthy is True
            channel.error_received(ConnectionResetError(10054, "simulated connreset"))
            assert channel.is_healthy is False
        finally:
            channel.close()

    asyncio.run(scenario())
