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
