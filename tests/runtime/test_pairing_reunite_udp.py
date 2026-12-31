"""UDP transport behaviour for the reunite scan: broadcast, unicast, accept."""

from __future__ import annotations

import asyncio
import json

from watcherobot.runtime.daemon.pairing.protocol import (
    LinkReuniteAccept,
    LinkReuniteRequest,
    account_reunite_mac,
    encode_udp_message,
    parse_udp_message,
    reunite_response_mac,
)
from watcherobot.runtime.daemon.pairing.session import (
    DevicePairingSession,
    DevicePairingState,
)
from watcherobot.runtime.daemon.pairing.udp import (
    PairingUdpInterface,
    PairingUdpService,
)

DAEMON_ID = "f730f29e670c49f7a3320c4314eb9805"
REUNITE_REQUEST_ID = "5256e0a52e79fcccc45eb8e91be4a5fe"
NONCE = "7ba1f4a9dd93cdfca35eebf2fa99e0ff"
BINDING_SECRET = "f8e64ced0ed799c6f1a46a0852fdaf0f80babf6b223da440127c4a8c7a8c03dc"
REUNITE_TOKEN = "d" * 64
LAST_PEER_IP = "192.168.31.7"

ETHERNET = PairingUdpInterface(
    interface_name="Ethernet",
    local_ip="192.168.31.99",
    netmask="255.255.255.0",
    broadcast_ip="192.168.31.255",
)


class FakePairingUdpChannel:
    def __init__(self, interface: PairingUdpInterface, bound_port: int) -> None:
        self.interface = interface
        self.bound_port = bound_port or 43000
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
    def __init__(self) -> None:
        self.channels: dict[PairingUdpInterface, FakePairingUdpChannel] = {}

    async def __call__(self, interface, port, _datagram_handler) -> FakePairingUdpChannel:
        channel = FakePairingUdpChannel(interface, port)
        self.channels[interface] = channel
        return channel


def make_service(**kwargs) -> tuple[DevicePairingSession, PairingUdpService, FakeChannelFactory]:
    session = DevicePairingSession(daemon_instance_id=DAEMON_ID)
    factory = FakeChannelFactory()
    service = PairingUdpService(
        session=session,
        clock=kwargs.pop("clock", lambda: 100.0),
        interface_provider=kwargs.pop("interface_provider", lambda: (ETHERNET,)),
        channel_factory=factory,
        **kwargs,
    )
    return session, service, factory


def start_scan(session: DevicePairingSession) -> None:
    session.start_reunite_scan(
        request_id=REUNITE_REQUEST_ID,
        nonce=NONCE,
        target_mode="desktop_link",
        websocket_port=8765,
        binding_secret=BINDING_SECRET,
        now=100.0,
    )


def make_accept(*, secret: str = BINDING_SECRET, **overrides) -> LinkReuniteAccept:
    values = {
        "request_id": REUNITE_REQUEST_ID,
        "daemon_instance_id": DAEMON_ID,
        "nonce": NONCE,
        "target_mode": "desktop_link",
        "response_mac": reunite_response_mac(
            secret,
            request_id=REUNITE_REQUEST_ID,
            nonce=NONCE,
            daemon_instance_id=DAEMON_ID,
            target_mode="desktop_link",
        ),
        "session_token": REUNITE_TOKEN,
    }
    values.update(overrides)
    return LinkReuniteAccept(**values)


def test_broadcast_loop_emits_reunite_request_on_scan() -> None:
    async def scenario() -> None:
        session, service, factory = make_service()
        start_scan(session)
        await service.start()

        assert await service.broadcast_once() is True
        datagram = factory.channels[ETHERNET].broadcasts[-1]
        assert json.loads(datagram.decode("utf-8")) == {
            "type": "link.reunite.request",
            "protocol": "watcher-lan-pairing",
            "version": "1.1",
            "request_id": REUNITE_REQUEST_ID,
            "daemon_instance_id": DAEMON_ID,
            "nonce": NONCE,
            "target_mode": "desktop_link",
            "websocket_port": 8765,
        }
        await service.stop()

    asyncio.run(scenario())


def test_scan_unicasts_remembered_device_when_peer_ip_given() -> None:
    async def scenario() -> None:
        session, service, factory = make_service()
        start_scan(session)
        await service.start()
        service.activate(peer_ip=LAST_PEER_IP)

        assert await service.broadcast_once() is True
        unicasts = list(factory.channels[ETHERNET].unicasts)
        assert (json.loads(unicasts[0][0].decode("utf-8"))["type"]) == "link.reunite.request"
        assert unicasts[0][1] == (LAST_PEER_IP, 37021)
        await service.stop()

    asyncio.run(scenario())


def test_account_scan_signs_each_interface_and_keeps_session_token_off_udp() -> None:
    async def scenario() -> None:
        wifi = PairingUdpInterface("Wi-Fi", "192.168.32.9", "255.255.255.0", "192.168.32.255")
        session, service, factory = make_service(interface_provider=lambda: (ETHERNET, wifi))
        session.start_reunite_scan(
            request_id=REUNITE_REQUEST_ID,
            nonce=NONCE,
            target_mode="desktop_link",
            websocket_port=8765,
            binding_secret=BINDING_SECRET,
            now=100.0,
            device_id="WR-0123-4567-89AB-CDEF",
        )
        await service.start()
        try:
            assert await service.broadcast_once()
            ethernet_request = parse_udp_message(factory.channels[ETHERNET].broadcasts[-1])
            wifi_request = parse_udp_message(factory.channels[wifi].broadcasts[-1])
            assert isinstance(ethernet_request, LinkReuniteRequest)
            assert isinstance(wifi_request, LinkReuniteRequest)
            assert ethernet_request.daemon_ip == ETHERNET.local_ip
            assert wifi_request.daemon_ip == wifi.local_ip
            assert ethernet_request.request_mac != wifi_request.request_mac

            response = make_accept(session_token=account_reunite_mac(
                BINDING_SECRET, ethernet_request, purpose="account-accept",
            ))
            data = encode_udp_message(response)
            peer = (LAST_PEER_IP, 37021)
            assert not await service.handle_datagram(data, peer, interface=wifi)
            assert await service.handle_datagram(data, peer, interface=ETHERNET)
            assert await service.cancel_pairing()
            assert not factory.channels[ETHERNET].unicasts
            assert session.account_device_id is None
        finally:
            await service.stop()

    asyncio.run(scenario())


def test_account_retry_uses_only_recent_authenticated_peer_on_same_interface() -> None:
    async def scenario() -> None:
        now = [100.0]
        vpn = PairingUdpInterface("Meta", "192.168.31.8", "255.255.255.0", "192.168.31.255")
        visible = [vpn, ETHERNET]
        session, service, factory = make_service(
            clock=lambda: now[0], interface_provider=lambda: tuple(visible),
        )
        device = "WR-0123-4567-89AB-CDEF"

        def scan(target: str) -> None:
            session.start_reunite_scan(
                request_id=REUNITE_REQUEST_ID, nonce=NONCE, target_mode="desktop_link",
                websocket_port=8765, binding_secret=BINDING_SECRET, now=now[0], device_id=target,
            )

        await service.start()
        try:
            scan(device)
            await service.broadcast_once()
            eth = factory.channels[ETHERNET]
            request = parse_udp_message(eth.broadcasts[-1])
            assert isinstance(request, LinkReuniteRequest)
            accept = make_accept(session_token=account_reunite_mac(
                BINDING_SECRET, request, purpose="account-accept",
            ))
            peer = (LAST_PEER_IP, 37021)
            assert not await service.handle_datagram(encode_udp_message(accept), peer, interface=vpn)
            await service.broadcast_once()
            assert not factory.channels[vpn].unicasts
            assert await service.handle_datagram(encode_udp_message(accept), peer, interface=ETHERNET)
            now[0] += 60
            assert await service.expire_once()
            scan(device)
            await service.broadcast_once()
            assert eth.unicasts == [(eth.broadcasts[-1], peer)]
            assert not factory.channels[vpn].unicasts
            assert service.lan_diagnostics()["unicast_probe"] is True

            def blocked_broadcast(_data: bytes) -> None:
                raise OSError("broadcast disabled")

            eth.send_broadcast = blocked_broadcast  # type: ignore[method-assign]
            await service.broadcast_once()
            assert not eth.closed, "unicast replies must still be receivable"
            assert len(eth.unicasts) == 2
            await service.cancel_pairing()
            scan("WR-0123-4567-89AB-0000")
            await service.broadcast_once()
            assert len(eth.unicasts) == 2
            await service.cancel_pairing()
            now[0] += 600
            scan(device)
            await service.broadcast_once()
            assert not factory.channels[ETHERNET].unicasts
            assert await service.handle_datagram(encode_udp_message(accept), peer, interface=ETHERNET)
            now[0] += 60
            assert await service.expire_once()
            scan(device)
            visible.remove(ETHERNET)
            await service.broadcast_once()
            assert not factory.channels[vpn].unicasts
            visible.append(ETHERNET)
            await service.broadcast_once()
            assert not factory.channels[ETHERNET].unicasts
        finally:
            await service.stop()

    asyncio.run(scenario())


def test_account_peer_hint_is_not_reused_after_credential_change_for_same_device() -> None:
    async def scenario() -> None:
        session, service, factory = make_service()
        await service.start()
        try:
            for secret in (BINDING_SECRET, "bc" * 32):
                session.start_reunite_scan(
                    request_id=REUNITE_REQUEST_ID, nonce=NONCE, target_mode="desktop_link",
                    websocket_port=8765, binding_secret=secret, now=100.0,
                    device_id="WR-0123-4567-89AB-CDEF",
                )
                assert await service.broadcast_once()
                channel = factory.channels[ETHERNET]
                assert not channel.unicasts
                request = parse_udp_message(channel.broadcasts[-1])
                assert isinstance(request, LinkReuniteRequest)
                response = make_accept(secret=secret, session_token=account_reunite_mac(
                    secret, request, purpose="account-accept",
                ))
                assert await service.handle_datagram(
                    encode_udp_message(response), (LAST_PEER_IP, 37021), interface=ETHERNET,
                )
                assert await service.cancel_pairing()
        finally:
            await service.stop()

    asyncio.run(scenario())


def test_valid_accept_moves_session_to_connecting() -> None:
    async def scenario() -> None:
        session, service, _factory = make_service()
        start_scan(session)
        await service.start()

        accepted = await service.handle_datagram(
            json.dumps(
                {
                    "type": "link.reunite.accept",
                    "protocol": "watcher-lan-pairing",
                    "version": "1.1",
                    "request_id": REUNITE_REQUEST_ID,
                    "daemon_instance_id": DAEMON_ID,
                    "nonce": NONCE,
                    "target_mode": "desktop_link",
                    "response_mac": make_accept().response_mac,
                    "session_token": REUNITE_TOKEN,
                }
            ).encode("utf-8"),
            (LAST_PEER_IP, 40000),
        )

        assert accepted is True
        assert session.state is DevicePairingState.CONNECTING
        assert session.expected_peer_ip == LAST_PEER_IP
        await service.stop()

    asyncio.run(scenario())


def test_bad_mac_is_swallowed_and_scan_continues() -> None:
    async def scenario() -> None:
        session, service, _factory = make_service()
        start_scan(session)
        await service.start()

        accepted = await service.handle_datagram(
            encode_accept(response_mac="e" * 64),
            (LAST_PEER_IP, 40000),
        )
        still_scanning = await service.broadcast_once()

        assert accepted is False
        assert still_scanning is True
        assert session.state is DevicePairingState.DISCOVERING
        await service.stop()

    asyncio.run(scenario())


def encode_accept(**overrides) -> bytes:
    values = {
        "type": "link.reunite.accept",
        "protocol": "watcher-lan-pairing",
        "version": "1.1",
        "request_id": REUNITE_REQUEST_ID,
        "daemon_instance_id": DAEMON_ID,
        "nonce": NONCE,
        "target_mode": "desktop_link",
        "response_mac": make_accept().response_mac,
        "session_token": REUNITE_TOKEN,
    }
    values.update(overrides)
    return json.dumps(values).encode("utf-8")
