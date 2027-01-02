"""TDD tests for watcher-lan-pairing/1.2 LAN discovery, ECDH confirm, and multi-device local bindings."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import x25519 as crypto_x25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient

from watcherobot.runtime.daemon.pairing.bindings_store import (
    DeviceBinding,
    DeviceBindingsSnapshot,
    DeviceBindingsStore,
)
from watcherobot.runtime.daemon.pairing.discovery import LanDiscoveryCatalog
from watcherobot.runtime.daemon.pairing.protocol import (
    LAN_PAIRING_CONFIRM_VERSION,
    LAN_PAIRING_PROTOCOL,
    LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
    DiscoverRequest,
    DiscoverResponse,
    LinkReuniteAccept,
    LinkReuniteAvailable,
    LinkReuniteRequest,
    PairConfirmAccept,
    PairConfirmCancel,
    PairConfirmPending,
    PairConfirmReject,
    PairConfirmRequest,
    PairingProtocolError,
    derive_confirm_secrets,
    derive_desktop_mcp_key,
    encode_udp_message,
    parse_hardware_hello,
    parse_udp_message,
    reunite_response_mac,
    sanitize_host_name,
)
from watcherobot.runtime.daemon.pairing.session import (
    DevicePairingSession,
    DevicePairingState,
    PairingSessionError,
)
from watcherobot.runtime.daemon.pairing.udp import (
    PAIRING_UDP_PORT,
    PairingUdpInterface,
    PairingUdpService,
)
from watcherobot.runtime.daemon.pairing.x25519 import (
    X25519Error,
    generate_keypair,
    public_key_from_private,
    x25519,
)
from watcherobot.runtime.daemon.runtime import DaemonRuntime

INSTANCE_ID = "d" * 32
REQUEST_ID = "a" * 32
SCAN_ID = "1" * 32
DEVICE_ID_A = "WR-1111-2222-3333-4444"
DEVICE_ID_B = "WR-5555-6666-7777-8888"


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeChannel:
    def __init__(self, interface: PairingUdpInterface, handler: Any) -> None:
        self.interface = interface
        self.handler = handler
        self.broadcasts: list[bytes] = []
        self.unicasts: list[tuple[bytes, tuple[str, int]]] = []
        self.closed = False

    @property
    def bound_port(self) -> int:
        return PAIRING_UDP_PORT

    @property
    def is_healthy(self) -> bool:
        return not self.closed

    def send_broadcast(self, data: bytes) -> None:
        self.broadcasts.append(data)

    def send_unicast(self, data: bytes, address: tuple[str, int]) -> None:
        self.unicasts.append((data, address))

    def close(self) -> None:
        self.closed = True


def test_x25519_matches_rfc7748_vectors_and_cryptography() -> None:
    # RFC 7748 Section 6.1 test vector
    alice_priv = bytes.fromhex(
        "77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a"
    )
    alice_pub_expected = bytes.fromhex(
        "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a"
    )
    bob_priv = bytes.fromhex(
        "5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb"
    )
    bob_pub_expected = bytes.fromhex(
        "de9edb7d7b7dc1b4d35b61c2ece435373f8343c85b78674dadfc7e146f882b4f"
    )
    shared_expected = bytes.fromhex(
        "4a5d9d5ba4ce2de1728e3bf480350f25e07e21c947d19e3376f09b3c1e161742"
    )

    assert public_key_from_private(alice_priv) == alice_pub_expected
    assert public_key_from_private(bob_priv) == bob_pub_expected
    assert x25519(alice_priv, bob_pub_expected) == shared_expected
    assert x25519(bob_priv, alice_pub_expected) == shared_expected

    # Cross-check fresh keypairs against cryptography library
    priv_a, pub_a = generate_keypair()
    ref_b = crypto_x25519.X25519PrivateKey.generate()
    pub_b = ref_b.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    assert x25519(priv_a, pub_b) == ref_b.exchange(
        crypto_x25519.X25519PublicKey.from_public_bytes(pub_a)
    )

    # Reject low-order all-zero point
    with pytest.raises(X25519Error):
        x25519(alice_priv, b"\x00" * 32)


def test_protocol_v1_2_roundtrip_and_strict_validation() -> None:
    alice_priv = bytes.fromhex(
        "77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a"
    )
    bob_priv = bytes.fromhex(
        "5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb"
    )
    alice_pub = public_key_from_private(alice_priv).hex()
    bob_pub = public_key_from_private(bob_priv).hex()
    shared = x25519(alice_priv, bytes.fromhex(bob_pub))

    token, secret, mac = derive_confirm_secrets(
        shared_secret=shared,
        request_id=REQUEST_ID,
        daemon_instance_id=INSTANCE_ID,
        device_id=DEVICE_ID_A,
        target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
        websocket_port=8765,
        client_public_key=alice_pub,
        device_public_key=bob_pub,
    )
    assert len(token) == 64 and len(secret) == 64 and len(mac) == 64
    assert token != secret and secret != mac

    messages = [
        DiscoverRequest(scan_id=SCAN_ID, daemon_instance_id=INSTANCE_ID),
        DiscoverResponse(
            scan_id=SCAN_ID,
            device_id=DEVICE_ID_A,
            firmware_mode="ai-chat",
            availability="ready",
            confirm_supported=True,
        ),
        PairConfirmRequest(
            request_id=REQUEST_ID,
            daemon_instance_id=INSTANCE_ID,
            device_id=DEVICE_ID_A,
            target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
            websocket_port=8765,
            host_name="MacBook Pro",
            client_public_key=alice_pub,
        ),
        PairConfirmPending(
            request_id=REQUEST_ID,
            daemon_instance_id=INSTANCE_ID,
            device_id=DEVICE_ID_A,
            expires_in_ms=30000,
        ),
        PairConfirmAccept(
            request_id=REQUEST_ID,
            daemon_instance_id=INSTANCE_ID,
            device_id=DEVICE_ID_A,
            target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
            device_public_key=bob_pub,
            confirm_mac=mac,
        ),
        PairConfirmReject(
            request_id=REQUEST_ID,
            daemon_instance_id=INSTANCE_ID,
            device_id=DEVICE_ID_A,
            reason="modal_blocked",
        ),
        PairConfirmCancel(
            request_id=REQUEST_ID,
            daemon_instance_id=INSTANCE_ID,
            device_id=DEVICE_ID_A,
        ),
    ]
    for msg in messages:
        encoded = encode_udp_message(msg)
        decoded = parse_udp_message(encoded)
        assert decoded == msg

    # Reject unknown field on discover.response
    bad = json.loads(encode_udp_message(messages[1]).decode())
    bad["extra"] = 1
    with pytest.raises(PairingProtocolError):
        parse_udp_message(bad)

    # Hardware hello accepts pairing_version 1.2
    hello = parse_hardware_hello(
        {
            "type": "sys.client.hello",
            "code": 0,
            "data": {
                "role": "hardware",
                "pairing_protocol": LAN_PAIRING_PROTOCOL,
                "pairing_version": LAN_PAIRING_CONFIRM_VERSION,
                "pair_request_id": REQUEST_ID,
                "daemon_instance_id": INSTANCE_ID,
                "session_token": token,
                "mode": LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
            },
        }
    )
    assert hello.session_token == token

    assert sanitize_host_name("  My\x00Mac\nBook  ") == "MyMacBook"
    assert sanitize_host_name("   ") == "Watcher Desktop"


def test_discovery_catalog_dedupes_filters_scan_id_and_expires() -> None:
    catalog = LanDiscoveryCatalog(ttl_seconds=10.0)
    catalog.begin_scan(SCAN_ID, now=100.0)
    # Wrong scan_id ignored
    assert not catalog.record(
        DiscoverResponse(
            scan_id="2" * 32,
            device_id=DEVICE_ID_A,
            firmware_mode="ai-chat",
            availability="ready",
            confirm_supported=True,
        ),
        peer_ip="192.168.1.20",
        interface_name="en0",
        local_ip="192.168.1.10",
        now=100.5,
    )
    assert catalog.record(
        DiscoverResponse(
            scan_id=SCAN_ID,
            device_id=DEVICE_ID_A,
            firmware_mode="ai-chat",
            availability="ready",
            confirm_supported=True,
        ),
        peer_ip="192.168.1.20",
        interface_name="en0",
        local_ip="192.168.1.10",
        now=100.5,
    )
    listed = catalog.list_devices(now=105.0)
    assert len(listed) == 1
    assert listed[0]["device_id"] == DEVICE_ID_A
    assert listed[0]["ip"] == "192.168.1.20"
    assert listed[0]["firmware_mode"] == "ai-chat"
    assert listed[0]["availability"] == "ready"

    # Expired after TTL
    assert catalog.list_devices(now=111.0) == []


def test_discovery_catalog_overlapping_scans_do_not_clobber_scan_hits() -> None:
    catalog = LanDiscoveryCatalog(ttl_seconds=10.0)
    scan_1 = "1" * 32
    scan_2 = "2" * 32
    catalog.begin_scan(scan_1, now=100.0)
    catalog.begin_scan(scan_2, now=100.1)

    assert catalog.record(
        DiscoverResponse(
            scan_id=scan_1,
            device_id=DEVICE_ID_A,
            firmware_mode="ai-chat",
            availability="ready",
            confirm_supported=True,
        ),
        peer_ip="192.168.1.20",
        interface_name="en0",
        local_ip="192.168.1.10",
        now=100.2,
    )
    assert catalog.record(
        DiscoverResponse(
            scan_id=scan_2,
            device_id=DEVICE_ID_A,
            firmware_mode="ai-chat",
            availability="busy",
            confirm_supported=True,
        ),
        peer_ip="192.168.1.20",
        interface_name="en0",
        local_ip="192.168.1.10",
        now=100.3,
    )

    hit_1 = catalog.get_for_scan(DEVICE_ID_A, scan_1, now=100.4)
    hit_2 = catalog.get_for_scan(DEVICE_ID_A, scan_2, now=100.4)
    assert hit_1 is not None and hit_1.availability == "ready"
    assert hit_2 is not None and hit_2.availability == "busy"
    assert len(catalog.list_devices_for_scan(scan_1, now=100.4)) == 1
    assert len(catalog.list_devices_for_scan(scan_2, now=100.4)) == 1


def test_bindings_store_multi_device_and_v1_migration(tmp_path: Path) -> None:
    store = DeviceBindingsStore(tmp_path)
    legacy_secret = "1" * 64
    # Write a v1 file directly
    (tmp_path / "device-bindings.json").write_text(
        json.dumps(
            {
                "version": 1,
                "daemon_instance_id": INSTANCE_ID,
                "device": {
                    "binding_secret": legacy_secret,
                    "target_mode": "desktop_link",
                    "last_peer_ip": "192.168.1.20",
                    "last_ws_port": 8765,
                    "paired_at_ms": 1000,
                    "last_connected_at_ms": 1000,
                },
            }
        ),
        encoding="utf-8",
    )
    snap = store.load()
    assert snap.daemon_instance_id == INSTANCE_ID
    assert snap.device is not None and snap.device.binding_secret == legacy_secret
    assert snap.devices == ()

    # Upsert two distinct local devices
    b1 = DeviceBinding(
        device_id=DEVICE_ID_A,
        binding_secret="2" * 64,
        target_mode="desktop_link",
        last_peer_ip="192.168.1.21",
        last_ws_port=8765,
        paired_at_ms=2000,
        last_connected_at_ms=2000,
    )
    b2 = DeviceBinding(
        device_id=DEVICE_ID_B,
        binding_secret="3" * 64,
        target_mode="desktop_link",
        last_peer_ip="192.168.1.22",
        last_ws_port=8765,
        paired_at_ms=3000,
        last_connected_at_ms=3000,
    )
    store.upsert_device(b1)
    store.upsert_device(b2)
    assert store.get_device(DEVICE_ID_A) == b1
    assert store.get_device(DEVICE_ID_B) == b2
    assert len(store.list_devices()) == 2

    # Remove A keeps B intact
    assert store.remove_device(DEVICE_ID_A) is True
    assert store.get_device(DEVICE_ID_A) is None
    assert store.get_device(DEVICE_ID_B) == b2
    assert store.remove_device(DEVICE_ID_A) is False


def test_session_confirm_ecdh_lifecycle_and_mcp_key() -> None:
    session = DevicePairingSession(
        daemon_instance_id=INSTANCE_ID,
        request_id_factory=lambda: REQUEST_ID,
    )
    alice_priv = bytes.fromhex(
        "77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a"
    )
    bob_priv = bytes.fromhex(
        "5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb"
    )
    bob_pub = public_key_from_private(bob_priv).hex()

    req = session.start_confirm_pairing(
        device_id=DEVICE_ID_A,
        peer_ip="192.168.1.25",
        target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
        websocket_port=8765,
        host_name="TestMac",
        now=100.0,
        private_key=alice_priv,
    )
    assert session.state is DevicePairingState.DISCOVERING
    assert session.confirming is True
    assert session.confirm_pending is False
    assert session.confirm_target_device_id == DEVICE_ID_A
    assert session.local_device_id is None

    # Pending notification from robot
    session.mark_confirm_pending(
        PairConfirmPending(
            request_id=REQUEST_ID,
            daemon_instance_id=INSTANCE_ID,
            device_id=DEVICE_ID_A,
            expires_in_ms=30000,
        ),
        peer_ip="192.168.1.25",
        now=100.2,
    )
    assert session.confirm_pending is True

    # Bad MAC rejected without breaking confirm state
    with pytest.raises(PairingSessionError):
        session.accept_confirm(
            PairConfirmAccept(
                request_id=REQUEST_ID,
                daemon_instance_id=INSTANCE_ID,
                device_id=DEVICE_ID_A,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                device_public_key=bob_pub,
                confirm_mac="0" * 64,
            ),
            peer_ip="192.168.1.25",
            now=102.0,
        )
    assert session.state is DevicePairingState.DISCOVERING

    shared = x25519(bob_priv, bytes.fromhex(req.client_public_key))
    token, secret, mac = derive_confirm_secrets(
        shared_secret=shared,
        request_id=REQUEST_ID,
        daemon_instance_id=INSTANCE_ID,
        device_id=DEVICE_ID_A,
        target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
        websocket_port=8765,
        client_public_key=req.client_public_key,
        device_public_key=bob_pub,
    )
    session.accept_confirm(
        PairConfirmAccept(
            request_id=REQUEST_ID,
            daemon_instance_id=INSTANCE_ID,
            device_id=DEVICE_ID_A,
            target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
            device_public_key=bob_pub,
            confirm_mac=mac,
        ),
        peer_ip="192.168.1.25",
        now=102.5,
    )
    assert session.state is DevicePairingState.CONNECTING
    assert session.confirming is False

    hello = parse_hardware_hello(
        {
            "type": "sys.client.hello",
            "code": 0,
            "data": {
                "role": "hardware",
                "pairing_protocol": LAN_PAIRING_PROTOCOL,
                "pairing_version": LAN_PAIRING_CONFIRM_VERSION,
                "pair_request_id": REQUEST_ID,
                "daemon_instance_id": INSTANCE_ID,
                "session_token": token,
                "mode": LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
            },
        }
    )
    session.connect_device(hello, peer_ip="192.168.1.25", now=103.0)
    assert session.state is DevicePairingState.CONNECTED
    assert session.local_desktop_mcp_key() == derive_desktop_mcp_key(secret)
    assert session.take_confirm_binding() == (DEVICE_ID_A, secret)
    assert session.take_confirm_binding() is None


def test_udp_confirm_is_unicast_only_and_cancel_notifies_robot() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        iface = PairingUdpInterface("en0", "192.168.1.10", "255.255.255.0", "192.168.1.255")
        channels: list[FakeChannel] = []

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            ch = FakeChannel(interface, handler)
            channels.append(ch)
            return ch

        session = DevicePairingSession(
            daemon_instance_id=INSTANCE_ID,
            request_id_factory=lambda: REQUEST_ID,
        )
        discovered: list[tuple[DiscoverResponse, str]] = []

        async def on_discover(msg: DiscoverResponse, peer_ip: str, _iface: Any) -> bool:
            discovered.append((msg, peer_ip))
            return True

        udp = PairingUdpService(
            session=session,
            clock=clock,
            interface_provider=lambda: (iface,),
            channel_factory=factory,
            discovery_listener=on_discover,
        )
        await udp.start()
        try:
            # Stateless broadcast discover
            req = DiscoverRequest(scan_id=SCAN_ID, daemon_instance_id=INSTANCE_ID)
            assert await udp.send_discover(req) is True
            assert len(channels[0].broadcasts) == 1
            assert len(channels[0].unicasts) == 0

            # Unicast IP discover
            assert await udp.send_discover(req, peer_ip="192.168.1.88") is True
            assert len(channels[0].unicasts) == 1
            assert channels[0].unicasts[0][1] == ("192.168.1.88", PAIRING_UDP_PORT)

            # Receive discover.response
            resp = DiscoverResponse(
                scan_id=SCAN_ID,
                device_id=DEVICE_ID_A,
                firmware_mode="ai-chat",
                availability="ready",
                confirm_supported=True,
            )
            assert await udp.handle_datagram(
                encode_udp_message(resp), ("192.168.1.88", PAIRING_UDP_PORT), interface=iface
            )
            assert discovered == [(resp, "192.168.1.88")]

            # Start confirm pairing -> MUST be unicast only, NEVER broadcast!
            channels[0].broadcasts.clear()
            channels[0].unicasts.clear()
            session.start_confirm_pairing(
                device_id=DEVICE_ID_A,
                peer_ip="192.168.1.88",
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                websocket_port=8765,
                host_name="TestMac",
                now=clock(),
            )
            udp.activate(peer_ip="192.168.1.88")
            assert await udp.broadcast_once() is True
            assert len(channels[0].broadcasts) == 0
            assert len(channels[0].unicasts) == 1
            sent_msg = parse_udp_message(channels[0].unicasts[0][0])
            assert isinstance(sent_msg, PairConfirmRequest)
            assert sent_msg.device_id == DEVICE_ID_A

            # Pending arrives -> subsequent broadcast_once does not spam
            pending = PairConfirmPending(
                request_id=REQUEST_ID,
                daemon_instance_id=INSTANCE_ID,
                device_id=DEVICE_ID_A,
                expires_in_ms=30000,
            )
            assert await udp.handle_datagram(
                encode_udp_message(pending), ("192.168.1.88", PAIRING_UDP_PORT), interface=iface
            )
            channels[0].unicasts.clear()
            await udp.broadcast_once()
            assert len(channels[0].unicasts) == 0

            # Cancel sends pair.confirm.cancel unicast to robot
            assert await udp.cancel_pairing() is True
            assert len(channels[0].unicasts) == 1
            cancel_msg = parse_udp_message(channels[0].unicasts[0][0])
            assert isinstance(cancel_msg, PairConfirmCancel)
            assert cancel_msg.device_id == DEVICE_ID_A
        finally:
            await udp.stop()

    asyncio.run(scenario())


def test_runtime_rest_discover_confirm_local_devices_and_mcp_key(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock()
        iface = PairingUdpInterface("en0", "192.168.1.10", "255.255.255.0", "192.168.1.255")
        channels: list[FakeChannel] = []

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            ch = FakeChannel(interface, handler)
            channels.append(ch)
            return ch

        app_dir = tmp_path / "apps"
        app_dir.mkdir(parents=True, exist_ok=True)
        store = DeviceBindingsStore(tmp_path / "state")
        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app=None,
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
            device_bindings_store=store,
            managed_app_root=app_dir,
            clock=clock,
            pairing_interface_provider=lambda: (iface,),
            pairing_channel_factory=factory,
        )
        await runtime.start()
        try:
            # Verify REST routes exist and behave cleanly
            # 1. Discover
            discover_task = asyncio.create_task(
                runtime.discover_devices(timeout_seconds=0.15)
            )
            await asyncio.sleep(0.03)
            assert len(channels[0].broadcasts) >= 1
            disc_req = parse_udp_message(channels[0].broadcasts[0])
            assert isinstance(disc_req, DiscoverRequest)
            await runtime.pairing_udp.handle_datagram(
                encode_udp_message(
                    DiscoverResponse(
                        scan_id=disc_req.scan_id,
                        device_id=DEVICE_ID_A,
                        firmware_mode="ai-chat",
                        availability="ready",
                        confirm_supported=True,
                    )
                ),
                ("192.168.1.50", PAIRING_UDP_PORT),
                interface=iface,
            )
            disc_result = await discover_task
            assert len(disc_result["discovered"]) == 1
            assert disc_result["discovered"][0]["device_id"] == DEVICE_ID_A

            # 2. Confirm + robot accept + hardware hello
            channels[0].unicasts.clear()
            await runtime.confirm_device(
                device_id=DEVICE_ID_A,
                device_ip="192.168.1.50",
                host_name="MyMac",
            )
            await runtime.pairing_udp.broadcast_once()
            confirm_req = parse_udp_message(channels[0].unicasts[0][0])
            assert isinstance(confirm_req, PairConfirmRequest)

            bob_priv, bob_pub_bytes = generate_keypair()
            bob_pub = bob_pub_bytes.hex()
            shared = x25519(bob_priv, bytes.fromhex(confirm_req.client_public_key))
            token, secret, mac = derive_confirm_secrets(
                shared_secret=shared,
                request_id=confirm_req.request_id,
                daemon_instance_id=confirm_req.daemon_instance_id,
                device_id=DEVICE_ID_A,
                target_mode=confirm_req.target_mode,
                websocket_port=confirm_req.websocket_port,
                client_public_key=confirm_req.client_public_key,
                device_public_key=bob_pub,
            )
            await runtime.pairing_udp.handle_datagram(
                encode_udp_message(
                    PairConfirmAccept(
                        request_id=confirm_req.request_id,
                        daemon_instance_id=confirm_req.daemon_instance_id,
                        device_id=DEVICE_ID_A,
                        target_mode=confirm_req.target_mode,
                        device_public_key=bob_pub,
                        confirm_mac=mac,
                    )
                ),
                ("192.168.1.50", PAIRING_UDP_PORT),
                interface=iface,
            )
            hello = parse_hardware_hello(
                {
                    "type": "sys.client.hello",
                    "code": 0,
                    "data": {
                        "role": "hardware",
                        "pairing_protocol": LAN_PAIRING_PROTOCOL,
                        "pairing_version": LAN_PAIRING_CONFIRM_VERSION,
                        "pair_request_id": confirm_req.request_id,
                        "daemon_instance_id": confirm_req.daemon_instance_id,
                        "session_token": token,
                        "mode": confirm_req.target_mode,
                    },
                }
            )
            await runtime._authorize_hardware_hello(hello, "192.168.1.50")

            # Verify status exposes local_devices WITHOUT secret and MCP key matches!
            status = runtime.device_status()
            assert status["device"]["online"] is True
            assert status["device"]["local_device_id"] == DEVICE_ID_A
            local_devices = status["local_devices"]
            assert len(local_devices) == 1
            assert local_devices[0]["device_id"] == DEVICE_ID_A
            assert "binding_secret" not in local_devices[0]
            assert runtime.desktop_mcp_bridge_key() == derive_desktop_mcp_key(secret)

            # 3. Local disconnect preserves binding; reconnect uses reunite without confirm!
            assert await runtime.disconnect_local_device() is True
            assert len(runtime.device_status()["local_devices"]) == 1
            await runtime.connect_local_device(DEVICE_ID_A, device_ip="192.168.1.50")
            assert runtime.device_pairing.state is DevicePairingState.DISCOVERING
            assert runtime.device_pairing.reuniting is True
            assert runtime.device_pairing.local_device_id == DEVICE_ID_A

            # 4. Local forget removes binding
            assert await runtime.forget_local_device(DEVICE_ID_A) is True
            assert runtime.device_status()["local_devices"] == []

            # 5. Exercise real HTTP REST routes over loopback control server
            import httpx

            async with httpx.AsyncClient(base_url=runtime.control_server.base_url) as client:
                r = await client.get("/daemon/devices")
                assert r.status_code == 200
                body = r.json()
                assert body["local_devices"] == []
                assert "discovered" in body

                r = await client.post("/daemon/devices/discover", json={"timeout_ms": 100})
                assert r.status_code == 200
                assert "discovered" in r.json()

                r = await client.post(
                    "/daemon/devices/confirm",
                    json={
                        "device_id": DEVICE_ID_B,
                        "device_ip": "192.168.1.51",
                        "host_name": "RestMac",
                    },
                )
                assert r.status_code == 202
                assert r.json()["device"]["confirming"] is True
                assert r.json()["device"]["local_device_id"] == DEVICE_ID_B

                r = await client.post("/daemon/devices/confirm/cancel")
                assert r.status_code == 200
                assert r.json()["device"]["confirming"] is False

                r = await client.post(
                    "/daemon/devices/local-connect",
                    json={"device_id": DEVICE_ID_B},
                )
                assert r.status_code == 404
                assert r.json()["error"] == "local_device_not_found"

                r = await client.post("/daemon/devices/local-disconnect", json={})
                assert r.status_code == 200

                r = await client.post(
                    "/daemon/devices/local-forget",
                    json={"device_id": DEVICE_ID_B},
                )
                assert r.status_code == 200
                assert r.json()["forgotten"] is False
        finally:
            await runtime.stop()

    asyncio.run(scenario())


def test_runtime_auto_reunite_and_availability_preserve_local_device_id(tmp_path: Path) -> None:
    """Auto-reunite and availability wakeups must keep local_device_id and multi-device matching."""

    async def scenario() -> None:
        clock = FakeClock(500.0)
        store = DeviceBindingsStore(tmp_path / "state")
        secret_a = "1" * 64
        secret_b = "2" * 64
        store.upsert_device(
            DeviceBinding(
                device_id=DEVICE_ID_A,
                binding_secret=secret_a,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                last_peer_ip="192.168.1.50",
                last_ws_port=8765,
                paired_at_ms=1000,
                last_connected_at_ms=1000,
            )
        )
        # Upsert B second so legacy `device` points to B while A remains in `devices`
        store.upsert_device(
            DeviceBinding(
                device_id=DEVICE_ID_B,
                binding_secret=secret_b,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                last_peer_ip="192.168.1.51",
                last_ws_port=8765,
                paired_at_ms=2000,
                last_connected_at_ms=2000,
            )
        )
        app_dir = tmp_path / "apps"
        app_dir.mkdir()
        iface = PairingUdpInterface(
            interface_name="en0",
            local_ip="192.168.1.10",
            netmask="255.255.255.0",
            broadcast_ip="192.168.1.255",
        )
        channels: list[FakeChannel] = []

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            ch = FakeChannel(interface, handler)
            channels.append(ch)
            return ch

        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app=None,
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
            device_bindings_store=store,
            managed_app_root=app_dir,
            clock=clock,
            pairing_interface_provider=lambda: (iface,),
            pairing_channel_factory=factory,
        )
        await runtime.start()
        try:
            # 1. Auto reunite scan triggered on startup picks legacy/latest binding B with local_device_id=B
            assert runtime.device_pairing.state is DevicePairingState.DISCOVERING
            assert runtime.device_pairing.local_device_id == DEVICE_ID_B

            # Simulate B responding and completing hardware hello
            req_b = runtime.device_pairing.current_request
            assert isinstance(req_b, LinkReuniteRequest)
            token_b = "b" * 64
            await runtime.pairing_udp.handle_datagram(
                encode_udp_message(
                    LinkReuniteAccept(
                        request_id=req_b.request_id,
                        daemon_instance_id=req_b.daemon_instance_id,
                        nonce=req_b.nonce,
                        session_token=token_b,
                        target_mode=req_b.target_mode,
                        response_mac=reunite_response_mac(
                            secret_b,
                            request_id=req_b.request_id,
                            nonce=req_b.nonce,
                            daemon_instance_id=req_b.daemon_instance_id,
                            target_mode=req_b.target_mode,
                        ),
                    )
                ),
                ("192.168.1.51", PAIRING_UDP_PORT),
                interface=iface,
            )
            await runtime._authorize_hardware_hello(
                parse_hardware_hello(
                    {
                        "type": "sys.client.hello",
                        "code": 0,
                        "data": {
                            "role": "hardware",
                            "pairing_protocol": LAN_PAIRING_PROTOCOL,
                            "pairing_version": "1.1",
                            "pair_request_id": req_b.request_id,
                            "daemon_instance_id": req_b.daemon_instance_id,
                            "session_token": token_b,
                            "mode": req_b.target_mode,
                        },
                    }
                ),
                "192.168.1.51",
            )
            status_b = runtime.device_status()
            assert status_b["device"]["online"] is True
            assert status_b["device"]["local_device_id"] == DEVICE_ID_B
            assert runtime.desktop_mcp_bridge_key() == derive_desktop_mcp_key(secret_b)

            # Disconnecting by explicit device_id must succeed after auto-reunite and stay paused!
            assert await runtime.disconnect_local_device(DEVICE_ID_B) is True
            assert runtime.device_pairing.state is DevicePairingState.IDLE
            assert runtime.desktop_mcp_bridge_key() is None

            # 2. When auto-reunite is active (not user-paused), availability hint from secondary remembered
            # device A (192.168.1.50) wakes reunite for A!
            runtime._local_auto_reunite_paused = False
            clock.advance(31.0)
            woke = await runtime._device_available(
                LinkReuniteAvailable(
                    daemon_instance_id=runtime.device_pairing.daemon_instance_id,
                    target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                ),
                "192.168.1.50",
            )
            assert woke is True
            assert runtime.device_pairing.state is DevicePairingState.DISCOVERING
            assert runtime.device_pairing.local_device_id == DEVICE_ID_A
        finally:
            await runtime.stop()

    asyncio.run(scenario())


def test_confirm_cancel_never_leaks_session_token_and_pending_deadline_is_capped() -> None:
    session = DevicePairingSession(
        daemon_instance_id="aa" * 16,
        request_id_factory=lambda: "11" * 16,
    )
    req = session.start_confirm_pairing(
        device_id=DEVICE_ID_A,
        peer_ip="192.168.1.50",
        target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
        websocket_port=8765,
        host_name="Studio",
        now=100.0,
    )
    # Repeated pair.confirm.pending cannot extend deadline indefinitely.
    session.mark_confirm_pending(
        PairConfirmPending(
            request_id=req.request_id,
            daemon_instance_id="aa" * 16,
            device_id=DEVICE_ID_A,
            expires_in_ms=30_000,
        ),
        peer_ip="192.168.1.50",
        now=110.0,
    )
    session.mark_confirm_pending(
        PairConfirmPending(
            request_id=req.request_id,
            daemon_instance_id="aa" * 16,
            device_id=DEVICE_ID_A,
            expires_in_ms=30_000,
        ),
        peer_ip="192.168.1.50",
        now=134.0,
    )
    assert session.expire(now=139.5) is False
    assert session.expire(now=140.1) is True

    # After accept_confirm transitions to CONNECTING, pending_cancel_message MUST be None
    # so the ECDH-derived session_token never leaves in plaintext UDP.
    req2 = session.start_confirm_pairing(
        device_id=DEVICE_ID_A,
        peer_ip="192.168.1.50",
        target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
        websocket_port=8765,
        host_name="Studio",
        now=200.0,
    )
    dev_priv, dev_pub = generate_keypair()
    shared = x25519(dev_priv, bytes.fromhex(req2.client_public_key))
    _, _, mac = derive_confirm_secrets(
        shared_secret=shared,
        request_id=req2.request_id,
        daemon_instance_id="aa" * 16,
        device_id=DEVICE_ID_A,
        target_mode=req2.target_mode,
        websocket_port=req2.websocket_port,
        client_public_key=req2.client_public_key,
        device_public_key=dev_pub.hex(),
    )
    session.accept_confirm(
        PairConfirmAccept(
            request_id=req2.request_id,
            daemon_instance_id="aa" * 16,
            device_id=DEVICE_ID_A,
            target_mode=req2.target_mode,
            device_public_key=dev_pub.hex(),
            confirm_mac=mac,
        ),
        peer_ip="192.168.1.50",
        now=205.0,
    )
    assert session.state is DevicePairingState.CONNECTING
    assert session.pending_cancel_message() is None


def test_local_disconnect_revokes_mcp_key_pauses_reunite_and_guards_account_sessions(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        clock = FakeClock(300.0)
        app_dir = tmp_path / "apps"
        app_dir.mkdir()
        iface = PairingUdpInterface(
            interface_name="en0",
            local_ip="192.168.1.10",
            netmask="255.255.255.0",
            broadcast_ip="192.168.1.255",
        )
        channels: list[FakeChannel] = []

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            ch = FakeChannel(interface, handler)
            channels.append(ch)
            return ch

        store = DeviceBindingsStore(tmp_path / "state")
        secret_a = "a1" * 32
        store.upsert_device(
            DeviceBinding(
                binding_secret=secret_a,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                last_peer_ip="192.168.1.50",
                last_ws_port=8765,
                device_id=DEVICE_ID_A,
            )
        )
        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app=None,
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
            device_bindings_store=store,
            managed_app_root=app_dir,
            clock=clock,
            pairing_interface_provider=lambda: (iface,),
            pairing_channel_factory=factory,
        )
        await runtime.start()
        try:
            # Connect local device A first
            await runtime.connect_local_device(DEVICE_ID_A)
            assert runtime.desktop_mcp_bridge_key() is None  # not CONNECTED yet
            req = runtime.device_pairing.current_request
            assert isinstance(req, LinkReuniteRequest)
            runtime.device_pairing.accept_reunite(
                LinkReuniteAccept(
                    request_id=req.request_id,
                    daemon_instance_id=runtime.device_pairing.daemon_instance_id,
                    nonce=req.nonce,
                    target_mode=req.target_mode,
                    session_token="ee" * 32,
                    response_mac=reunite_response_mac(
                        secret_a,
                        request_id=req.request_id,
                        nonce=req.nonce,
                        daemon_instance_id=runtime.device_pairing.daemon_instance_id,
                        target_mode=req.target_mode,
                    ),
                ),
                peer_ip="192.168.1.50",
                now=clock(),
            )
            await runtime._authorize_hardware_hello(
                parse_hardware_hello(
                    {
                        "type": "sys.client.hello",
                        "code": 0,
                        "data": {
                            "role": "hardware",
                            "pairing_protocol": LAN_PAIRING_PROTOCOL,
                            "pairing_version": "1.2",
                            "pair_request_id": req.request_id,
                            "daemon_instance_id": runtime.device_pairing.daemon_instance_id,
                            "session_token": "ee" * 32,
                            "mode": req.target_mode,
                        },
                    }
                ),
                "192.168.1.50",
            )
            assert runtime.desktop_mcp_bridge_key() == derive_desktop_mcp_key(secret_a)

            # Explicit local disconnect must revoke MCP key and pause auto-reunite.
            assert await runtime.disconnect_local_device(DEVICE_ID_A) is True
            assert runtime.desktop_mcp_bridge_key() is None
            clock.advance(60.0)
            await runtime._maybe_start_reunite_scan()
            assert runtime.device_pairing.state is DevicePairingState.IDLE

            # disconnect_local_device(None) must NOT touch an active account session.
            await runtime.connect_account_device(DEVICE_ID_B, "b2" * 32)
            assert runtime.device_pairing.account_device_id == DEVICE_ID_B
            assert await runtime.disconnect_local_device(None) is False
            assert runtime.device_pairing.account_device_id == DEVICE_ID_B
            assert runtime.device_pairing.state is DevicePairingState.DISCOVERING

            # Luxiao review regression: cancel_confirm_device must reject when no confirm is active
            # so it never cancels an unrelated account/manual pairing session.
            with pytest.raises(PairingSessionError) as exc_info:
                await runtime.cancel_confirm_device()
            assert exc_info.value.code == "no_confirm_in_progress"
            assert runtime.device_pairing.account_device_id == DEVICE_ID_B
        finally:
            await runtime.stop()

    asyncio.run(scenario())


def test_confirm_target_isolated_from_remembered_bindings_and_local_disconnect(
    tmp_path: Path,
) -> None:
    """Confirming an already-remembered device must never let disconnect wipe its binding."""

    async def scenario() -> None:
        clock = FakeClock(400.0)
        app_dir = tmp_path / "apps"
        app_dir.mkdir()
        iface = PairingUdpInterface(
            interface_name="en0",
            local_ip="192.168.1.10",
            netmask="255.255.255.0",
            broadcast_ip="192.168.1.255",
        )

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            return FakeChannel(interface, handler)

        store = DeviceBindingsStore(tmp_path / "state")
        secret_a = "a1" * 32
        secret_b = "b2" * 32
        store.upsert_device(
            DeviceBinding(
                binding_secret=secret_b,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                last_peer_ip="192.168.1.60",
                last_ws_port=8765,
                device_id=DEVICE_ID_B,
            )
        )
        store.upsert_device(
            DeviceBinding(
                binding_secret=secret_a,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                last_peer_ip="192.168.1.50",
                last_ws_port=8765,
                device_id=DEVICE_ID_A,
            )
        )
        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app=None,
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
            device_bindings_store=store,
            managed_app_root=app_dir,
            clock=clock,
            pairing_interface_provider=lambda: (iface,),
            pairing_channel_factory=factory,
        )
        await runtime.start()
        try:
            # Start re-confirming remembered device A: confirm_target_device_id is A,
            # internal active local_device_id stays None while REST status still exposes A.
            status = await runtime.confirm_device(
                device_id=DEVICE_ID_A,
                device_ip="192.168.1.50",
                host_name="TestMac",
            )
            assert runtime.device_pairing.confirming is True
            assert runtime.device_pairing.confirm_target_device_id == DEVICE_ID_A
            assert runtime.device_pairing.local_device_id is None
            assert status["device"]["local_device_id"] == DEVICE_ID_A

            # disconnect_local_device during confirm must be a no-op (not connected/reconnecting).
            assert await runtime.disconnect_local_device(DEVICE_ID_A) is False
            assert runtime.device_pairing.confirming is True

            # Generic disconnect_device while confirming cancels the prompt WITHOUT deleting
            # A's existing remembered binding.
            assert await runtime.disconnect_device() is True
            assert runtime.device_pairing.state is DevicePairingState.IDLE
            assert store.get_device(DEVICE_ID_A) is not None
            assert store.get_device(DEVICE_ID_B) is not None

            # Confirm cancel path holds _device_control_lock and cleanly resets to IDLE.
            await runtime.confirm_device(
                device_id=DEVICE_ID_A,
                device_ip="192.168.1.50",
                host_name="TestMac",
            )
            cancelled = await runtime.cancel_confirm_device()
            assert cancelled["device"]["state"] == "idle"
            assert cancelled["device"]["confirming"] is False
            assert store.get_device(DEVICE_ID_A) is not None

            # Forgetting active local device A preserves device B in both devices and legacy mirror.
            await runtime.connect_local_device(DEVICE_ID_A)
            assert runtime.device_pairing.local_device_id == DEVICE_ID_A
            assert runtime._forget_device_binding("test forget active A") is True
            snap = store.load()
            assert store.get_device(DEVICE_ID_A) is None
            assert store.get_device(DEVICE_ID_B) is not None
            assert snap.device is not None
            assert snap.device.device_id == DEVICE_ID_B
        finally:
            await runtime.stop()

    asyncio.run(scenario())


def test_udp_handle_datagram_dispatches_discover_response_sync_and_async() -> None:
    """Verify real UDP DiscoverResponse dispatch (including inspect.isawaitable async callbacks)."""

    async def scenario() -> None:
        clock = FakeClock(500.0)
        iface = PairingUdpInterface(
            interface_name="en0",
            local_ip="192.168.1.10",
            netmask="255.255.255.0",
            broadcast_ip="192.168.1.255",
        )
        seen: list[tuple[str, str, str | None]] = []

        async def async_listener(
            msg: DiscoverResponse,
            peer_ip: str,
            nic: PairingUdpInterface | None,
        ) -> bool:
            seen.append((msg.device_id, peer_ip, nic.local_ip if nic else None))
            return True

        session = DevicePairingSession(daemon_instance_id=INSTANCE_ID)
        udp = PairingUdpService(
            session=session,
            clock=clock,
            discovery_listener=async_listener,
        )
        raw = encode_udp_message(
            DiscoverResponse(
                scan_id=SCAN_ID,
                device_id=DEVICE_ID_A,
                firmware_mode="ai-chat",
                availability="ready",
                confirm_supported=True,
            )
        )
        assert await udp.handle_datagram(raw, ("192.168.1.50", PAIRING_UDP_PORT), interface=iface) is True
        assert seen == [(DEVICE_ID_A, "192.168.1.50", "192.168.1.10")]

        sync_seen: list[str] = []
        udp_sync = PairingUdpService(
            session=session,
            clock=clock,
            discovery_listener=lambda msg, _ip, _nic: (sync_seen.append(msg.device_id) or True),
        )
        assert await udp_sync.handle_datagram(raw, ("192.168.1.50", PAIRING_UDP_PORT), interface=iface) is True
        assert sync_seen == [DEVICE_ID_A]

    asyncio.run(scenario())


def test_discover_rest_returns_503_when_pairing_udp_not_running(tmp_path: Path) -> None:
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    runtime = DaemonRuntime(
        application_dir=app_dir,
        current_app=None,
        external_port=0,
        control_port=0,
        pairing_udp_port=0,
        device_bindings_store=DeviceBindingsStore(tmp_path / "state"),
        managed_app_root=app_dir,
    )
    # Intentionally do NOT call runtime.start(), so pairing_udp is not running.
    from watcherobot.runtime.daemon.control.rest import DaemonControlAPI

    api = DaemonControlAPI(controller=runtime)
    client = TestClient(api.create_app())
    resp = client.post("/daemon/devices/discover", json={"timeout_ms": 200})
    assert resp.status_code == 503
    assert resp.json()["error"] == "pairing_udp_unavailable"


def test_discover_directed_ip_terminates_with_frozen_clock(tmp_path: Path) -> None:
    """Directed device_ip discovery must terminate deterministically even under a frozen clock."""

    async def scenario() -> None:
        clock = FakeClock(700.0)
        app_dir = tmp_path / "apps"
        app_dir.mkdir()
        iface = PairingUdpInterface(
            interface_name="en0",
            local_ip="192.168.1.10",
            netmask="255.255.255.0",
            broadcast_ip="192.168.1.255",
        )

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            return FakeChannel(interface, handler)

        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app=None,
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
            device_bindings_store=DeviceBindingsStore(tmp_path / "state"),
            managed_app_root=app_dir,
            clock=clock,
            pairing_interface_provider=lambda: (iface,),
            pairing_channel_factory=factory,
        )
        await runtime.start()
        try:
            result = await asyncio.wait_for(
                runtime.discover_devices(device_ip="192.168.1.99", timeout_seconds=0.12),
                timeout=2.0,
            )
            assert result["discovered"] == []
        finally:
            await runtime.stop()

    asyncio.run(scenario())


def test_manual_local_connect_stale_binding_auto_escalates_to_reconfirm_and_heals(
    tmp_path: Path,
) -> None:
    """Manual local-connect whose reunite times out while robot is ready on LAN auto-escalates."""

    async def scenario() -> None:
        clock = FakeClock(1000.0)
        app_dir = tmp_path / "apps"
        app_dir.mkdir()
        iface = PairingUdpInterface(
            interface_name="en0",
            local_ip="192.168.1.10",
            netmask="255.255.255.0",
            broadcast_ip="192.168.1.255",
        )
        channels: list[FakeChannel] = []

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            ch = FakeChannel(interface, handler)
            channels.append(ch)
            return ch

        store = DeviceBindingsStore(tmp_path / "state")
        stale_secret = "11" * 32
        store.upsert_device(
            DeviceBinding(
                device_id=DEVICE_ID_A,
                binding_secret=stale_secret,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                last_peer_ip="192.168.1.50",
                last_ws_port=8765,
                paired_at_ms=1000,
                last_connected_at_ms=1000,
            )
        )
        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app=None,
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
            device_bindings_store=store,
            managed_app_root=app_dir,
            clock=clock,
            pairing_interface_provider=lambda: (iface,),
            pairing_channel_factory=factory,
        )
        await runtime.start()
        try:
            # Explicit manual connect_local_device with stale secret; robot moved to .88 via DHCP.
            await runtime.connect_local_device(
                DEVICE_ID_A,
                host_name="AliceMac",
                reconfirm_on_stale=True,
            )
            assert runtime.device_pairing.state is DevicePairingState.DISCOVERING
            assert runtime.device_pairing.reuniting is True
            assert runtime.device_status()["device"]["reconfirm_reason"] is None

            # Robot ignores link.reunite.request because secret is stale; expire reunite scan.
            channels[0].broadcasts.clear()
            channels[0].unicasts.clear()
            clock.advance(4.0)

            async def answer_broadcast_discover() -> None:
                for _ in range(100):
                    for raw in list(channels[0].broadcasts):
                        msg = parse_udp_message(raw)
                        if isinstance(msg, DiscoverRequest):
                            await runtime.pairing_udp.handle_datagram(
                                encode_udp_message(
                                    DiscoverResponse(
                                        scan_id=msg.scan_id,
                                        device_id=DEVICE_ID_A,
                                        firmware_mode="ai-chat",
                                        availability="ready",
                                        confirm_supported=True,
                                    )
                                ),
                                ("192.168.1.88", PAIRING_UDP_PORT),
                                interface=iface,
                            )
                            return
                    await asyncio.sleep(0.02)

            responder = asyncio.create_task(answer_broadcast_discover())
            expired = await runtime.pairing_udp.expire_once()
            await responder
            assert expired is True

            # Daemon must have auto-escalated to on-device confirmation targeting new IP .88
            status = runtime.device_status()
            assert status["device"]["state"] == "discovering"
            assert status["device"]["confirming"] is True
            assert status["device"]["local_device_id"] == DEVICE_ID_A
            assert status["device"]["reconfirm_reason"] == "local_binding_stale"
            assert status["device"]["last_error"] is None

            # Existing remembered binding must stay intact until confirm actually succeeds!
            preserved = store.get_device(DEVICE_ID_A)
            assert preserved is not None
            assert preserved.binding_secret == stale_secret

            # Send confirm unicast and verify target IP + host_name
            channels[0].unicasts.clear()
            assert await runtime.pairing_udp.broadcast_once() is True
            assert len(channels[0].unicasts) == 1
            confirm_bytes, confirm_dest = channels[0].unicasts[0]
            assert confirm_dest == ("192.168.1.88", PAIRING_UDP_PORT)
            confirm_req = parse_udp_message(confirm_bytes)
            assert isinstance(confirm_req, PairConfirmRequest)
            assert confirm_req.device_id == DEVICE_ID_A
            assert confirm_req.host_name == "AliceMac"

            # Robot accepts confirm + completes HardwareHello -> binding heals automatically!
            dev_priv, dev_pub = generate_keypair()
            shared = x25519(dev_priv, bytes.fromhex(confirm_req.client_public_key))
            token, new_secret, mac = derive_confirm_secrets(
                shared_secret=shared,
                request_id=confirm_req.request_id,
                daemon_instance_id=confirm_req.daemon_instance_id,
                device_id=DEVICE_ID_A,
                target_mode=confirm_req.target_mode,
                websocket_port=confirm_req.websocket_port,
                client_public_key=confirm_req.client_public_key,
                device_public_key=dev_pub.hex(),
            )
            await runtime.pairing_udp.handle_datagram(
                encode_udp_message(
                    PairConfirmAccept(
                        request_id=confirm_req.request_id,
                        daemon_instance_id=confirm_req.daemon_instance_id,
                        device_id=DEVICE_ID_A,
                        target_mode=confirm_req.target_mode,
                        device_public_key=dev_pub.hex(),
                        confirm_mac=mac,
                    )
                ),
                ("192.168.1.88", PAIRING_UDP_PORT),
                interface=iface,
            )
            await runtime._authorize_hardware_hello(
                parse_hardware_hello(
                    {
                        "type": "sys.client.hello",
                        "code": 0,
                        "data": {
                            "role": "hardware",
                            "pairing_protocol": LAN_PAIRING_PROTOCOL,
                            "pairing_version": LAN_PAIRING_CONFIRM_VERSION,
                            "pair_request_id": confirm_req.request_id,
                            "daemon_instance_id": confirm_req.daemon_instance_id,
                            "session_token": token,
                            "mode": confirm_req.target_mode,
                        },
                    }
                ),
                "192.168.1.88",
            )
            healed = store.get_device(DEVICE_ID_A)
            assert healed is not None
            assert healed.binding_secret == new_secret
            assert healed.binding_secret != stale_secret
            assert healed.last_peer_ip == "192.168.1.88"
            assert runtime.device_status()["device"]["online"] is True
            assert runtime.device_status()["device"]["reconfirm_reason"] is None
        finally:
            await runtime.stop()

    asyncio.run(scenario())


def test_manual_local_connect_stale_outcomes_unreachable_busy_and_no_auto_reconfirm(
    tmp_path: Path,
) -> None:
    """Distinguish offline (reunite_unavailable), busy (device_busy), and stale without confirm."""

    async def scenario() -> None:
        clock = FakeClock(2000.0)
        app_dir = tmp_path / "apps"
        app_dir.mkdir()
        iface = PairingUdpInterface(
            interface_name="en0",
            local_ip="192.168.1.10",
            netmask="255.255.255.0",
            broadcast_ip="192.168.1.255",
        )
        channels: list[FakeChannel] = []

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            ch = FakeChannel(interface, handler)
            channels.append(ch)
            return ch

        store = DeviceBindingsStore(tmp_path / "state")
        store.upsert_device(
            DeviceBinding(
                device_id=DEVICE_ID_A,
                binding_secret="22" * 32,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                last_peer_ip="192.168.1.50",
                last_ws_port=8765,
            )
        )
        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app=None,
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
            device_bindings_store=store,
            managed_app_root=app_dir,
            clock=clock,
            pairing_interface_provider=lambda: (iface,),
            pairing_channel_factory=factory,
        )
        await runtime.start()
        try:
            # 1. Truly unreachable on LAN -> reunite_unavailable
            await runtime.connect_local_device(DEVICE_ID_A)
            clock.advance(4.0)
            assert await runtime.pairing_udp.expire_once() is True
            status = runtime.device_status()
            assert status["device"]["state"] == "idle"
            assert status["device"]["confirming"] is False
            assert status["device"]["last_error"] == "reunite_unavailable"
            assert status["device"]["reconfirm_reason"] is None

            async def answer_unicast_discover(
                *, availability: str, confirm_supported: bool
            ) -> None:
                for _ in range(100):
                    for raw, _dest in list(channels[0].unicasts):
                        msg = parse_udp_message(raw)
                        if isinstance(msg, DiscoverRequest):
                            await runtime.pairing_udp.handle_datagram(
                                encode_udp_message(
                                    DiscoverResponse(
                                        scan_id=msg.scan_id,
                                        device_id=DEVICE_ID_A,
                                        firmware_mode="ai-chat",
                                        availability=availability,
                                        confirm_supported=confirm_supported,
                                    )
                                ),
                                ("192.168.1.50", PAIRING_UDP_PORT),
                                interface=iface,
                            )
                            return
                    await asyncio.sleep(0.01)

            # 2. Alive on LAN with availability="busy" -> device_busy (never pop confirm!)
            await runtime.connect_local_device(DEVICE_ID_A)
            channels[0].unicasts.clear()
            clock.advance(4.0)
            responder = asyncio.create_task(
                answer_unicast_discover(availability="busy", confirm_supported=True)
            )
            assert await runtime.pairing_udp.expire_once() is True
            await responder
            status = runtime.device_status()
            assert status["device"]["state"] == "idle"
            assert status["device"]["confirming"] is False
            assert status["device"]["last_error"] == "device_busy"

            # 3. Alive & ready on LAN, but confirm_supported=False -> local_binding_stale
            await runtime.connect_local_device(DEVICE_ID_A)
            channels[0].unicasts.clear()
            clock.advance(4.0)
            responder = asyncio.create_task(
                answer_unicast_discover(availability="ready", confirm_supported=False)
            )
            assert await runtime.pairing_udp.expire_once() is True
            await responder
            status = runtime.device_status()
            assert status["device"]["state"] == "idle"
            assert status["device"]["confirming"] is False
            assert status["device"]["last_error"] == "local_binding_stale"

            # 4. Alive & ready on LAN with confirm_supported=True, but reconfirm_on_stale=False -> local_binding_stale
            await runtime.connect_local_device(DEVICE_ID_A, reconfirm_on_stale=False)
            channels[0].unicasts.clear()
            clock.advance(4.0)
            responder = asyncio.create_task(
                answer_unicast_discover(availability="ready", confirm_supported=True)
            )
            assert await runtime.pairing_udp.expire_once() is True
            await responder
            status = runtime.device_status()
            assert status["device"]["state"] == "idle"
            assert status["device"]["confirming"] is False
            assert status["device"]["last_error"] == "local_binding_stale"

            # 5. Robot powers off shortly after being cached (<30s TTL): must NOT trust stale
            # discovery cache to falsely escalate into confirm!
            await runtime.connect_local_device(DEVICE_ID_A, reconfirm_on_stale=True)
            channels[0].unicasts.clear()
            channels[0].broadcasts.clear()
            clock.advance(4.0)
            assert await runtime.pairing_udp.expire_once() is True
            status = runtime.device_status()
            assert status["device"]["state"] == "idle"
            assert status["device"]["confirming"] is False
            assert status["device"]["last_error"] == "reunite_unavailable"
            assert status["device"]["reconfirm_reason"] is None
        finally:
            await runtime.stop()

    asyncio.run(scenario())


def test_background_auto_reunite_never_escalates_to_physical_confirm(
    tmp_path: Path,
) -> None:
    """Background auto-reunite timeouts must NEVER probe or pop an unsolicited robot confirm."""

    async def scenario() -> None:
        clock = FakeClock(3000.0)
        app_dir = tmp_path / "apps"
        app_dir.mkdir()
        iface = PairingUdpInterface(
            interface_name="en0",
            local_ip="192.168.1.10",
            netmask="255.255.255.0",
            broadcast_ip="192.168.1.255",
        )
        channels: list[FakeChannel] = []

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            ch = FakeChannel(interface, handler)
            channels.append(ch)
            return ch

        store = DeviceBindingsStore(tmp_path / "state")
        store.upsert_device(
            DeviceBinding(
                device_id=DEVICE_ID_A,
                binding_secret="33" * 32,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                last_peer_ip="192.168.1.50",
                last_ws_port=8765,
            )
        )
        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app=None,
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
            device_bindings_store=store,
            managed_app_root=app_dir,
            clock=clock,
            pairing_interface_provider=lambda: (iface,),
            pairing_channel_factory=factory,
        )
        await runtime.start()
        try:
            # Startup triggered background auto-reunite for DEVICE_ID_A
            assert runtime.device_pairing.state is DevicePairingState.DISCOVERING
            assert runtime.device_pairing.reuniting is True
            channels[0].broadcasts.clear()
            channels[0].unicasts.clear()

            clock.advance(11.0)
            assert await runtime.pairing_udp.expire_once() is True

            # Zero DiscoverRequest sent and zero physical confirmation escalated
            sent_discover = [
                parse_udp_message(raw)
                for raw in [*channels[0].broadcasts, *(raw for raw, _ in channels[0].unicasts)]
                if isinstance(parse_udp_message(raw), DiscoverRequest)
            ]
            assert sent_discover == []
            status = runtime.device_status()
            assert status["device"]["state"] == "idle"
            assert status["device"]["confirming"] is False
            assert status["device"]["reconfirm_reason"] is None
            assert status["device"]["last_error"] == "reunite_unavailable"
        finally:
            await runtime.stop()

    asyncio.run(scenario())


def test_rest_local_connect_accepts_host_name_reconfirm_flag_and_exposes_reconfirm_reason(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        clock = FakeClock(4000.0)
        app_dir = tmp_path / "apps"
        app_dir.mkdir()
        iface = PairingUdpInterface(
            interface_name="en0",
            local_ip="192.168.1.10",
            netmask="255.255.255.0",
            broadcast_ip="192.168.1.255",
        )

        async def factory(interface: PairingUdpInterface, _port: int, handler: Any) -> FakeChannel:
            return FakeChannel(interface, handler)

        store = DeviceBindingsStore(tmp_path / "state")
        store.upsert_device(
            DeviceBinding(
                device_id=DEVICE_ID_A,
                binding_secret="44" * 32,
                target_mode=LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
                last_peer_ip="192.168.1.50",
                last_ws_port=8765,
            )
        )
        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app=None,
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
            device_bindings_store=store,
            managed_app_root=app_dir,
            clock=clock,
            pairing_interface_provider=lambda: (iface,),
            pairing_channel_factory=factory,
        )
        await runtime.start()
        try:
            import httpx

            async with httpx.AsyncClient(base_url=runtime.control_server.base_url) as client:
                r = await client.post(
                    "/daemon/devices/local-connect",
                    json={
                        "device_id": DEVICE_ID_A,
                        "host_name": "DeskMac",
                        "reconfirm_on_stale": False,
                    },
                )
                assert r.status_code == 202
                body = r.json()
                assert body["device"]["reuniting"] is True
                assert body["device"]["reconfirm_reason"] is None

                g = await client.get("/daemon/devices")
                assert g.status_code == 200
                assert "reconfirm_reason" in g.json()["device"]
        finally:
            await runtime.stop()

    asyncio.run(scenario())
