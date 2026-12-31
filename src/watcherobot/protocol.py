from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

PROTOCOL_VERSION = "1.0"

FRAME_AUDIO = 1
FRAME_VIDEO = 2
FRAME_IMAGE = 3
FRAME_OTA = 4
FRAME_APP_PACKAGE = 5
FRAME_RESOURCE = 6
FRAME_RECORDING = 7

FLAG_FIRST = 1 << 0
FLAG_LAST = 1 << 1
FLAG_KEYFRAME = 1 << 2
FLAG_FRAGMENT = 1 << 3
FLAG_CANCEL = 1 << 4

EXPRESSION_DIALOGUE_STATES = frozenset(
    {"standby", "listening", "thinking", "speaking"}
)
EXPRESSION_EYE_STYLES = frozenset({"design09", "minimal"})
EXPRESSION_EMOTION_MAP: Mapping[str, int] = MappingProxyType(
    {
        "neutral": 0,
        "happy": 1,
        "sad": 2,
        "angry": 3,
        "surprised": 4,
        "shy": 5,
        "curious": 6,
    }
)
MOTION_PERFORM_ACTIONS = frozenset(
    {
        "nod",
        "shake",
        "happy",
        "curious",
        "look_around",
        "surprise",
        "shy",
        "wake",
        "sleep",
        "center",
    }
)


class ProtocolError(ValueError):
    pass


@dataclass(frozen=True)
class BinaryFrame:
    frame_type: int
    flags: int
    stream_id: int
    sequence: int
    payload: bytes


def build_command(message_type: str, data: Mapping[str, Any], command_id: str) -> str:
    command_data = dict(data)
    command_data["command_id"] = command_id
    return json.dumps(
        {"type": message_type, "code": 0, "data": command_data},
        separators=(",", ":"),
        ensure_ascii=False,
    )


def build_expression_dialogue(
    state: str,
    *,
    emotion: str | int | None = None,
) -> dict[str, Any]:
    """Validate and build a ``ctrl.expression.dialogue`` command payload."""
    if not isinstance(state, str) or state not in EXPRESSION_DIALOGUE_STATES:
        allowed = ", ".join(sorted(EXPRESSION_DIALOGUE_STATES))
        raise ValueError(f"state must be one of: {allowed}")
    payload: dict[str, Any] = {
        "type": "ctrl.expression.dialogue",
        "state": state,
    }
    if emotion is not None:
        if isinstance(emotion, str):
            mapped = EXPRESSION_EMOTION_MAP.get(emotion)
            if mapped is None:
                allowed = ", ".join(EXPRESSION_EMOTION_MAP)
                raise ValueError(
                    f"emotion must be one of ({allowed}) or an integer between 0 and 6"
                )
            emotion_code = mapped
        elif isinstance(emotion, int) and not isinstance(emotion, bool) and 0 <= emotion <= 6:
            emotion_code = emotion
        else:
            raise ValueError(
                "emotion must be an emotion name or an integer between 0 and 6"
            )
        payload["emotion"] = emotion_code
    return payload


def build_expression_alive_mode(enabled: bool) -> dict[str, Any]:
    """Validate and build a ``ctrl.expression.alive_mode`` command payload."""
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a bool")
    return {
        "type": "ctrl.expression.alive_mode",
        "enabled": enabled,
    }


def build_expression_eye_style(style: str) -> dict[str, Any]:
    """Validate and build a ``ctrl.expression.eye_style`` command payload."""
    if not isinstance(style, str):
        raise TypeError("style must be a str")
    if style not in EXPRESSION_EYE_STYLES:
        allowed = ", ".join(sorted(EXPRESSION_EYE_STYLES))
        raise ValueError(f"style must be one of: {allowed}")
    return {
        "type": "ctrl.expression.eye_style",
        "style": style,
    }


def build_audio_volume(volume: int) -> dict[str, Any]:
    """Validate and build a ``ctrl.audio.volume`` command payload."""
    if isinstance(volume, bool) or not isinstance(volume, int):
        raise TypeError("volume must be an int")
    if not 0 <= volume <= 100:
        raise ValueError("volume must be between 0 and 100")
    return {
        "type": "ctrl.audio.volume",
        "volume": volume,
    }


def build_face_tracking_set(enabled: bool) -> dict[str, Any]:
    """Validate and build a ``ctrl.face_tracking.set`` command payload."""
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a bool")
    return {
        "type": "ctrl.face_tracking.set",
        "enabled": enabled,
    }


def build_motion_perform(action: str) -> dict[str, Any]:
    """Validate and build a ``ctrl.motion.perform`` command payload."""
    if not isinstance(action, str) or action not in MOTION_PERFORM_ACTIONS:
        allowed = ", ".join(sorted(MOTION_PERFORM_ACTIONS))
        raise ValueError(f"action must be one of: {allowed}")
    return {
        "type": "ctrl.motion.perform",
        "action": action,
    }


def build_wspk(
    frame_type: int,
    flags: int,
    stream_id: int,
    sequence: int,
    payload: bytes,
) -> bytes:
    """Build the current 16-byte WSPK binary frame."""
    if not 0 <= frame_type <= 0xFF or not 0 <= flags <= 0xFF:
        raise ValueError("frame_type and flags must fit in one byte")
    if not 0 < stream_id <= 0xFFFF:
        raise ValueError("stream_id must be between 1 and 65535")
    if not 0 <= sequence <= 0xFFFFFFFF:
        raise ValueError("sequence must fit in uint32")
    payload_bytes = bytes(payload)
    return (
        b"WSPK"
        + bytes((frame_type, flags))
        + struct.pack("<HII", stream_id, sequence, len(payload_bytes))
        + payload_bytes
    )


def parse_json_message(raw: str) -> dict[str, Any]:
    try:
        message = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as error:
        raise ProtocolError("invalid JSON message") from error
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        raise ProtocolError("message envelope requires a string type")
    if not isinstance(message.get("data", {}), dict):
        raise ProtocolError("message envelope data must be an object")
    return message


def parse_wspk(packet: bytes) -> BinaryFrame:
    if len(packet) < 14 or packet[:4] != b"WSPK":
        raise ProtocolError("invalid WSPK header")

    frame_type = packet[4]
    flags = packet[5]

    if len(packet) >= 16:
        stream_id, sequence, payload_size = struct.unpack_from("<HII", packet, 6)
        if payload_size == len(packet) - 16:
            return BinaryFrame(frame_type, flags, stream_id, sequence, packet[16:])

    sequence, payload_size = struct.unpack_from("<II", packet, 6)
    if payload_size != len(packet) - 14:
        raise ProtocolError("WSPK payload length mismatch")
    return BinaryFrame(frame_type, flags, 0, sequence, packet[14:])
