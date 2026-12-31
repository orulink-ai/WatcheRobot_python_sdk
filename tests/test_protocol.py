import json
import struct

import pytest

from watcherobot.protocol import (
    EXPRESSION_DIALOGUE_STATES,
    EXPRESSION_EMOTION_MAP,
    FRAME_AUDIO,
    FRAME_IMAGE,
    FLAG_FIRST,
    FLAG_LAST,
    MOTION_PERFORM_ACTIONS,
    ProtocolError,
    build_audio_volume,
    build_command,
    build_expression_alive_mode,
    build_expression_dialogue,
    build_expression_eye_style,
    build_face_tracking_set,
    build_motion_perform,
    build_wspk,
    parse_wspk,
)


def test_build_command_uses_existing_envelope_and_command_id():
    message = build_command("ctrl.behavior.play", {"behavior_id": "greeting", "repeat": 2}, "cmd-1")

    assert json.loads(message) == {
        "type": "ctrl.behavior.play",
        "code": 0,
        "data": {"behavior_id": "greeting", "repeat": 2, "command_id": "cmd-1"},
    }


def test_parse_legacy_wspk_audio_frame():
    payload = b"\x01\x02\x03\x04"
    packet = b"WSPK" + bytes([FRAME_AUDIO, FLAG_FIRST]) + struct.pack("<II", 7, len(payload)) + payload

    frame = parse_wspk(packet)

    assert frame.frame_type == FRAME_AUDIO
    assert frame.flags == FLAG_FIRST
    assert frame.stream_id == 0
    assert frame.sequence == 7
    assert frame.payload == payload


def test_parse_current_wspk_image_frame():
    payload = b"jpeg"
    packet = (
        b"WSPK"
        + bytes([FRAME_IMAGE, FLAG_FIRST | FLAG_LAST])
        + struct.pack("<HII", 23, 9, len(payload))
        + payload
    )

    frame = parse_wspk(packet)

    assert frame.stream_id == 23
    assert frame.sequence == 9
    assert frame.payload == payload


def test_build_current_wspk_audio_frame_round_trips():
    packet = build_wspk(FRAME_AUDIO, FLAG_FIRST | FLAG_LAST, 23, 7, b"pcm")

    frame = parse_wspk(packet)

    assert frame.frame_type == FRAME_AUDIO
    assert frame.flags == FLAG_FIRST | FLAG_LAST
    assert frame.stream_id == 23
    assert frame.sequence == 7
    assert frame.payload == b"pcm"


def test_parse_wspk_rejects_corrupt_lengths():
    with pytest.raises(ProtocolError):
        parse_wspk(b"WSPK" + bytes([FRAME_AUDIO, 0]) + struct.pack("<II", 1, 99) + b"short")


def test_build_expression_dialogue_and_envelope():
    assert EXPRESSION_DIALOGUE_STATES == frozenset(
        {"standby", "listening", "thinking", "speaking"}
    )
    assert EXPRESSION_EMOTION_MAP == {
        "neutral": 0,
        "happy": 1,
        "sad": 2,
        "angry": 3,
        "surprised": 4,
        "shy": 5,
        "curious": 6,
    }
    msg = build_expression_dialogue("thinking", emotion="curious")
    assert msg == {"type": "ctrl.expression.dialogue", "state": "thinking", "emotion": 6}
    envelope = json.loads(
        build_command(msg["type"], {k: v for k, v in msg.items() if k != "type"}, "cmd-d1")
    )
    assert envelope == {
        "type": "ctrl.expression.dialogue",
        "code": 0,
        "data": {"state": "thinking", "emotion": 6, "command_id": "cmd-d1"},
    }


def test_build_face_tracking_set_and_motion_perform():
    assert MOTION_PERFORM_ACTIONS == frozenset(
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
    assert build_face_tracking_set(True) == {
        "type": "ctrl.face_tracking.set",
        "enabled": True,
    }
    assert build_motion_perform("nod") == {
        "type": "ctrl.motion.perform",
        "action": "nod",
    }


def test_build_expression_alive_mode_and_envelope():
    msg = build_expression_alive_mode(True)
    assert msg == {"type": "ctrl.expression.alive_mode", "enabled": True}
    assert build_expression_alive_mode(False) == {
        "type": "ctrl.expression.alive_mode",
        "enabled": False,
    }
    envelope = json.loads(
        build_command(msg["type"], {"enabled": msg["enabled"]}, "cmd-alive-1")
    )
    assert envelope == {
        "type": "ctrl.expression.alive_mode",
        "code": 0,
        "data": {"enabled": True, "command_id": "cmd-alive-1"},
    }
    for invalid in (1, 0, "true", None):
        with pytest.raises(TypeError, match="enabled"):
            build_expression_alive_mode(invalid)  # type: ignore[arg-type]


def test_build_expression_eye_style_and_envelope():
    msg = build_expression_eye_style("minimal")
    assert msg == {"type": "ctrl.expression.eye_style", "style": "minimal"}
    assert build_expression_eye_style("design09") == {
        "type": "ctrl.expression.eye_style",
        "style": "design09",
    }
    envelope = json.loads(
        build_command(msg["type"], {"style": msg["style"]}, "cmd-style-1")
    )
    assert envelope == {
        "type": "ctrl.expression.eye_style",
        "code": 0,
        "data": {"style": "minimal", "command_id": "cmd-style-1"},
    }
    for invalid_type in (1, True, None):
        with pytest.raises(TypeError, match="style"):
            build_expression_eye_style(invalid_type)  # type: ignore[arg-type]
    for invalid_val in ("", "stackchan", "MINIMAL"):
        with pytest.raises(ValueError, match="style"):
            build_expression_eye_style(invalid_val)


def test_build_audio_volume_and_envelope():
    assert build_audio_volume(0) == {"type": "ctrl.audio.volume", "volume": 0}
    msg = build_audio_volume(95)
    assert msg == {"type": "ctrl.audio.volume", "volume": 95}
    envelope = json.loads(
        build_command(msg["type"], {"volume": msg["volume"]}, "cmd-vol-1")
    )
    assert envelope == {
        "type": "ctrl.audio.volume",
        "code": 0,
        "data": {"volume": 95, "command_id": "cmd-vol-1"},
    }
    for invalid_type in (True, False, "95", 95.0, None):
        with pytest.raises(TypeError, match="volume"):
            build_audio_volume(invalid_type)  # type: ignore[arg-type]
    for invalid_val in (-1, 101):
        with pytest.raises(ValueError, match="volume"):
            build_audio_volume(invalid_val)
