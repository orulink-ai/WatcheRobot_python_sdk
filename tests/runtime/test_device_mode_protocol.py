from __future__ import annotations

import asyncio
import json

import pytest

from watcherobot.runtime.daemon.pairing.protocol import (
    PairingProtocolError,
    parse_device_mode,
)
from watcherobot.runtime.daemon.runtime import DaemonRuntime


def test_parse_device_mode_accepts_ai_chat_and_desktop_link() -> None:
    ai_chat_frame = json.dumps(
        {
            "type": "sys.device.mode",
            "code": 0,
            "data": {"firmware_mode": "ai-chat"},
        }
    )
    desktop_link_frame = json.dumps(
        {
            "type": "sys.device.mode",
            "code": 0,
            "data": {"firmware_mode": "desktop-link"},
        }
    )

    assert parse_device_mode(ai_chat_frame) == "ai-chat"
    assert parse_device_mode(desktop_link_frame) == "desktop-link"


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "sys.device.mode", "code": 0, "data": {"firmware_mode": "desktop_link"}},
        {"type": "sys.device.mode", "code": 0, "data": {"firmware_mode": "unknown"}},
        {"type": "sys.device.mode", "code": 1, "data": {"firmware_mode": "ai-chat"}},
        {"type": "sys.device.mode", "code": 0, "data": {"firmware_mode": "ai-chat", "extra": 1}},
        {"type": "sys.other", "code": 0, "data": {"firmware_mode": "ai-chat"}},
    ],
)
def test_parse_device_mode_rejects_invalid_payloads(payload: dict[str, object]) -> None:
    with pytest.raises(PairingProtocolError):
        parse_device_mode(json.dumps(payload))


def test_daemon_runtime_tracks_and_clears_device_firmware_mode(tmp_path) -> None:
    asyncio.run(_check_firmware_mode(tmp_path))


async def _check_firmware_mode(tmp_path) -> None:
    runtime = DaemonRuntime(
        application_dir=tmp_path,
        current_app=None,
        external_host="127.0.0.1",
        external_port=0,
        control_port=0,
        pairing_udp_port=0,
    )
    assert runtime.device_status()["device"]["firmware_mode"] is None

    await runtime._device_mode_reported("ai-chat", "192.168.1.50")
    assert runtime._device_firmware_mode == "ai-chat"
    # Offline devices must never report a stale firmware_mode
    assert runtime.device_status()["device"]["firmware_mode"] is None

    await runtime._device_disconnected("192.168.1.50")
    assert runtime._device_firmware_mode is None


def test_rejected_hello_and_session_end_preserve_active_firmware_mode(tmp_path) -> None:
    asyncio.run(_check_rejected_operations_preserve_firmware_mode(tmp_path))


async def _check_rejected_operations_preserve_firmware_mode(tmp_path) -> None:
    from watcherobot.runtime.daemon.pairing.protocol import (
        DeviceSessionEnd,
        HardwareHello,
        PairAccept,
    )
    from watcherobot.runtime.daemon.pairing.session import PairingSessionError

    runtime = DaemonRuntime(
        application_dir=tmp_path,
        current_app=None,
        external_host="127.0.0.1",
        external_port=0,
        control_port=0,
        pairing_udp_port=0,
    )

    # Connect a valid device first via manual pairing flow
    req = runtime.device_pairing.start_pairing(
        pairing_code="123456",
        target_mode="desktop_link",
        websocket_port=8765,
        now=100.0,
    )
    token = "a" * 64
    runtime.device_pairing.accept_device(
        PairAccept(
            request_id=req.request_id,
            daemon_instance_id=runtime.device_pairing.daemon_instance_id,
            target_mode="desktop_link",
            session_token=token,
        ),
        peer_ip="192.168.1.50",
        now=101.0,
    )
    valid_hello = HardwareHello(
        pair_request_id=req.request_id,
        daemon_instance_id=runtime.device_pairing.daemon_instance_id,
        session_token=token,
        mode="desktop_link",
    )
    await runtime._authorize_hardware_hello(valid_hello, "192.168.1.50")
    await runtime._device_mode_reported("ai-chat", "192.168.1.50")
    assert runtime.device_status()["device"]["firmware_mode"] == "ai-chat"

    # A rejected second hello must NOT clear the active device's firmware_mode
    intruder_hello = HardwareHello(
        pair_request_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        daemon_instance_id=runtime.device_pairing.daemon_instance_id,
        session_token="b" * 64,
        mode="desktop_link",
    )
    with pytest.raises(PairingSessionError):
        await runtime._authorize_hardware_hello(intruder_hello, "192.168.1.99")
    assert runtime._device_firmware_mode == "ai-chat"
    assert runtime.device_status()["device"]["firmware_mode"] == "ai-chat"

    # A rejected session end with wrong pair_request_id must NOT clear firmware_mode
    wrong_end = DeviceSessionEnd(
        pair_request_id="cccccccccccccccccccccccccccccccc",
        reason="mode_exit",
    )
    with pytest.raises(PairingSessionError):
        await runtime._device_session_ended(wrong_end, "192.168.1.50")
    assert runtime._device_firmware_mode == "ai-chat"
    assert runtime.device_status()["device"]["firmware_mode"] == "ai-chat"


def test_publish_device_state_always_includes_firmware_mode(tmp_path) -> None:
    asyncio.run(_check_publish_device_state_firmware_mode(tmp_path))


async def _check_publish_device_state_firmware_mode(tmp_path) -> None:
    runtime = DaemonRuntime(
        application_dir=tmp_path,
        current_app=None,
        external_host="127.0.0.1",
        external_port=0,
        control_port=0,
        pairing_udp_port=0,
    )
    sent_frames: list[dict[str, object]] = []

    async def fake_send_to_role(_role, frame: str) -> int:
        sent_frames.append(json.loads(frame))
        return 1

    runtime.connection_registry.send_to_role = fake_send_to_role  # type: ignore[method-assign]

    # Offline snapshot published without firmware_mode key must explicitly include firmware_mode=None
    await runtime._publish_device_state(runtime.device_pairing.snapshot())
    assert len(sent_frames) == 1
    assert "firmware_mode" in sent_frames[-1]["data"]
    assert sent_frames[-1]["data"]["firmware_mode"] is None

    # Online snapshot with active _device_firmware_mode must carry it even if caller omitted it
    runtime._device_firmware_mode = "ai-chat"
    online_snapshot = dict(runtime.device_pairing.snapshot())
    online_snapshot["online"] = True
    online_snapshot["state"] = "connected"
    await runtime._publish_device_state(online_snapshot)
    assert sent_frames[-1]["data"]["firmware_mode"] == "ai-chat"
