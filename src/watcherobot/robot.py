from __future__ import annotations

import logging
import math
import queue
import re
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Callable

from ._internal.audio_status import AudioStatusKind, classify_audio_status
from .errors import CameraCaptureError, CommandError, WatcheRobotError
from .audio import AudioPlayback, ContinuousAudioPlayback, MAX_AUDIO_BYTES, PCMAudio, load_audio_file
from .job import Job, JobState
from .inputs import InputDomain, parse_input_event
from .media import AudioFormat, AudioRecording, ImageFrame, MicrophoneSession
from .opus import OpusDecoder
from .protocol import (
    FLAG_FIRST,
    FLAG_FRAGMENT,
    FLAG_LAST,
    FRAME_AUDIO,
    FRAME_IMAGE,
    FRAME_VIDEO,
    BinaryFrame,
    build_audio_volume,
    build_expression_alive_mode,
    build_expression_dialogue,
    build_expression_eye_style,
    build_motion_perform,
)
from .vision import (
    FaceTrackingController,
    FaceTrackingDomain,
    FaceTrackingPreview,
    FaceTrackingStopPolicy,
    VisionDomain,
)
from .recordings import RecordingsDomain


MAX_IMAGE_BYTES = 8 * 1024 * 1024
_LOGGER = logging.getLogger(__name__)


@dataclass
class _ImageAssembly:
    next_sequence: int
    data: bytearray


class _Domain:
    def __init__(self, robot: WatcheRobot) -> None:
        self._robot = robot


class BehaviorDomain(_Domain):
    def play(self, behavior_id: str, *, repeat: int = 1) -> Job:
        if not behavior_id or repeat <= 0:
            raise ValueError("behavior_id and a positive repeat are required")
        job = self._robot._start_job("ctrl.behavior.play", {"behavior_id": behavior_id, "repeat": repeat})
        self._robot.expression_runtime._mark_display_released()
        return job

    def stop(self) -> None:
        self._robot._command("ctrl.behavior.stop", {})


class AnimationDomain(_Domain):
    @property
    def available_ids(self) -> tuple[str, ...]:
        """Return the playable animation IDs advertised by the connected device."""

        return tuple(getattr(self._robot._transport, "animation_ids", ()))

    def play(self, animation_id: str) -> Job:
        if not animation_id:
            raise ValueError("animation_id is required")
        job = self._robot._start_job("ctrl.animation.play", {"animation_id": animation_id})
        self._robot.expression_runtime._mark_display_released()
        return job

    def prefetch(self, animation_id: str) -> None:
        """Prepare an installed animation in the device's decoded-frame cache."""

        if re.fullmatch(r"[a-z][a-z0-9_]{0,62}", animation_id or "") is None:
            raise ValueError("animation_id must be a catalog-safe resource id")
        self._robot._require_capability("animation.prefetch.v1")
        self._robot._command("ctrl.animation.prefetch", {"animation_id": animation_id})

    def stop(self) -> None:
        self._robot._command("ctrl.animation.stop", {})


_EXPRESSION_RUNTIME_PRESETS = frozenset({"standby", "thinking", "speaking"})
_EXPRESSION_RUNTIME_STYLES = frozenset(
    {"watcher", "watcher_compact", "watcher_focus", "watcher_open", "watcher_pulse"}
)
_EXPRESSION_RUNTIME_TAGS = frozenset({"none", "thinking", "question", "love"})
_EXPRESSION_RUNTIME_ACCESSORIES = frozenset(
    {
        "none", "halo", "devil_horns", "ninja_mask", "hero_mask", "eyepatch", "antenna",
        "custom_pixel", "custom_vector",
    }
)
_EXPRESSION_CUSTOM_ACCESSORY_MASK_HEX_LENGTH = 652
_EXPRESSION_CUSTOM_ACCESSORY_LAYERS = frozenset({"back", "front"})
_EXPRESSION_VECTOR_MAX_STROKES = 12
_EXPRESSION_VECTOR_MAX_POINTS_PER_STROKE = 48
_EXPRESSION_VECTOR_MAX_POINTS = 192
_EXPRESSION_VECTOR_MAX_WIDTH = 48
_EXPRESSION_VECTOR_MAX_HEX_LENGTH = 1588


def _expression_choice(name: str, value: str, allowed: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        choices = ", ".join(sorted(allowed))
        raise ValueError(f"{name} must be one of: {choices}")
    return value


def _expression_scaled_number(name: str, value: float, minimum: float, maximum: float) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    numeric = float(value)
    if not math.isfinite(numeric) or not minimum <= numeric <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return int(round(numeric * 1000.0))


def _expression_custom_accessory_mask(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(
        rf"[0-9A-Fa-f]{{{_EXPRESSION_CUSTOM_ACCESSORY_MASK_HEX_LENGTH}}}", value
    ) is None:
        raise ValueError(
            "custom_accessory_mask must contain exactly 652 hexadecimal characters"
        )
    return value.lower()


def _expression_custom_vector_path(value: str) -> str:
    message = "custom_vector_path must be a valid bounded vector path"
    if (
        not isinstance(value, str)
        or len(value) < 4
        or len(value) > _EXPRESSION_VECTOR_MAX_HEX_LENGTH
        or len(value) % 2 != 0
        or re.fullmatch(r"[0-9A-Fa-f]+", value) is None
    ):
        raise ValueError(message)
    encoded = bytes.fromhex(value)
    if encoded[0] != 1 or encoded[1] > _EXPRESSION_VECTOR_MAX_STROKES:
        raise ValueError(message)
    offset = 2
    total_points = 0
    for _ in range(encoded[1]):
        if offset + 2 > len(encoded):
            raise ValueError(message)
        width = encoded[offset]
        point_count = encoded[offset + 1]
        offset += 2
        total_points += point_count
        if (
            width < 1
            or width > _EXPRESSION_VECTOR_MAX_WIDTH
            or point_count < 1
            or point_count > _EXPRESSION_VECTOR_MAX_POINTS_PER_STROKE
            or total_points > _EXPRESSION_VECTOR_MAX_POINTS
            or offset + point_count * 4 > len(encoded)
        ):
            raise ValueError(message)
        for point_offset in range(offset, offset + point_count * 4, 4):
            x = int.from_bytes(encoded[point_offset : point_offset + 2], "big")
            y = int.from_bytes(encoded[point_offset + 2 : point_offset + 4], "big")
            if x >= 412 or y >= 412:
                raise ValueError(message)
        offset += point_count * 4
    if offset != len(encoded):
        raise ValueError(message)
    return value.lower()


def _expression_color_rgb565(value: str) -> int:
    if not isinstance(value, str) or len(value) != 7 or value[0] != "#":
        raise ValueError("color must be a #RRGGBB value")
    try:
        red = int(value[1:3], 16)
        green = int(value[3:5], 16)
        blue = int(value[5:7], 16)
    except ValueError as error:
        raise ValueError("color must be a #RRGGBB value") from error
    return ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3)


class ExpressionRuntimeDomain(_Domain):
    """Control the negotiated device-side procedural Watcher expression runtime."""

    def __init__(self, robot: WatcheRobot) -> None:
        super().__init__(robot)
        self._lock = threading.RLock()
        self._owns_display = False
        self._audio_follow_enabled = False
        self._audio_follow_device_id: object = None
        self._alive_mode_owned = False
        self._eye_style_owned = False

    def _close(self) -> None:
        with self._lock:
            cleanup_error: Exception | None = None
            if self._eye_style_owned:
                try:
                    self.set_eye_style("design09")
                except Exception:
                    try:
                        self.set_eye_style("design09")
                    except Exception as error:
                        cleanup_error = error
            if self._alive_mode_owned:
                try:
                    self.set_alive_mode(False)
                except Exception:
                    try:
                        self.set_alive_mode(False)
                    except Exception as error:
                        cleanup_error = error
            if self._audio_follow_enabled:
                try:
                    self.set_audio_follow(False)
                except Exception:
                    try:
                        self.set_audio_follow(False)
                    except Exception as error:
                        cleanup_error = cleanup_error or error
            if self._owns_display:
                try:
                    self.stop()
                except Exception:
                    # A transient command failure should not make the only
                    # cleanup attempt impossible before the transport closes.
                    try:
                        self.stop()
                    except Exception as error:
                        cleanup_error = cleanup_error or error
            if cleanup_error is not None:
                raise cleanup_error

    def set_audio_follow(self, enabled: bool, *, emotion: int | None = None) -> None:
        """Draw the device's procedural mouth from successfully played PCM.

        Requires ``expression.audio_follow.v1``. Firmware owns the audio clock
        and mouth calculation; no browser microphone levels are transmitted.
        Enabling selects the radial design without SD animation reads. Disabling
        closes the mouth and returns display ownership to the built-in state.
        Optional emotion (0..6) requires ``expression.audio_follow.v2`` and changes
        only the retained eye target; the device's PCM mouth clock keeps running.
        Non-RTC audio.play_pcm additionally needs firmware advertising
        ``expression.audio_follow.local_pcm.v1``; v1/v2 alone guarantees RTC only.
        """
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a bool")
        payload: dict[str, Any] = {"enabled": enabled}
        if emotion is not None:
            if isinstance(emotion, bool) or not isinstance(emotion, int) or not 0 <= emotion <= 6:
                raise ValueError("emotion must be an integer between 0 and 6")
            if not enabled:
                raise ValueError("emotion requires enabled audio-follow")
            self._robot._require_capability("expression.audio_follow.v2")
            payload["emotion"] = emotion
        self._robot._require_capability("expression.audio_follow.v1")
        with self._lock:
            if enabled and (self._robot._closed or self._robot._closing):
                raise WatcheRobotError("robot is closing or closed")
            device_id = self._robot.device_info.get("device_id")
            if self._audio_follow_enabled and self._audio_follow_device_id is not None and self._audio_follow_device_id != device_id:
                raise WatcheRobotError("Reconnect the original device before audio-follow cleanup")
            # The device may apply enable even if its ACK is lost. Keep cleanup
            # ownership until disable is acknowledged, including uncertain start.
            if enabled:
                self._audio_follow_enabled = True
                self._audio_follow_device_id = device_id
            self._robot._command("ctrl.expression.audio_follow", payload)
            self._audio_follow_enabled = enabled
            if not enabled:
                self._audio_follow_device_id = None

    def set_dialogue_state(
        self,
        state: str,
        *,
        emotion: str | int | None = None,
    ) -> None:
        """Transition the device expression to a silky dialogue state.

        Validates ``state`` (``standby``/``listening``/``thinking``/``speaking``)
        and optional ``emotion`` (emotion name or integer ``0..6``) via
        :func:`watcherobot.protocol.build_expression_dialogue`.
        """
        message = build_expression_dialogue(state, emotion=emotion)
        payload = {key: value for key, value in message.items() if key != "type"}
        with self._lock:
            if self._robot._closed or self._robot._closing:
                raise WatcheRobotError("robot is closing or closed")
            self._robot._command(message["type"], payload)

    def set_alive_mode(self, enabled: bool) -> None:
        """Enable or disable companion alive mode via ``ctrl.expression.alive_mode``."""
        message = build_expression_alive_mode(enabled)
        with self._lock:
            if enabled and (self._robot._closed or self._robot._closing):
                raise WatcheRobotError("robot is closing or closed")
            self._robot._command(message["type"], {"enabled": message["enabled"]})
            self._alive_mode_owned = enabled

    def set_eye_style(self, style: str) -> None:
        """Select device expression eye style (``design09`` or ``minimal``)."""
        message = build_expression_eye_style(style)
        with self._lock:
            if message["style"] != "design09" and (self._robot._closed or self._robot._closing):
                raise WatcheRobotError("robot is closing or closed")
            self._robot._command(message["type"], {"style": message["style"]})
            self._eye_style_owned = message["style"] != "design09"

    def _mark_display_released(self) -> None:
        """Forget local cleanup ownership after firmware takes the display back."""

        with self._lock:
            self._owns_display = False

    @staticmethod
    def _build_payload(
        *,
        preset: str | None = None,
        style: str | None = None,
        gaze_x: float | None = None,
        gaze_y: float | None = None,
        openness: float | None = None,
        spacing: float | None = None,
        scale: float | None = None,
        scale_x: float | None = None,
        scale_y: float | None = None,
        stroke: float | None = None,
        roundness: float | None = None,
        left_openness: float | None = None,
        right_openness: float | None = None,
        tilt_deg: int | None = None,
        left_tilt_deg: int | None = None,
        right_tilt_deg: int | None = None,
        left_upper_lid_y: int | None = None,
        left_upper_lid_rotation_deg: int | None = None,
        right_upper_lid_y: int | None = None,
        right_upper_lid_rotation_deg: int | None = None,
        left_lower_lid_y: int | None = None,
        left_lower_lid_rotation_deg: int | None = None,
        right_lower_lid_y: int | None = None,
        right_lower_lid_rotation_deg: int | None = None,
        tag: str | None = None,
        accessory: str | None = None,
        accessory_scale: float | None = None,
        accessory_x: float | None = None,
        accessory_y: float | None = None,
        accessory_rotation_deg: int | None = None,
        custom_accessory_mask: str | None = None,
        custom_vector_path: str | None = None,
        custom_accessory_layer: str | None = None,
        auto_blink: bool | None = None,
        blink_interval_ms: int | None = None,
        blink_duration_ms: int | None = None,
        color: str | None = None,
        sphere_strength: float | None = None,
        transition_ms: int | None = None,
        require_any: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if preset is not None:
            payload["preset"] = _expression_choice("preset", preset, _EXPRESSION_RUNTIME_PRESETS)
        if style is not None:
            payload["style"] = _expression_choice("style", style, _EXPRESSION_RUNTIME_STYLES)
        if gaze_x is not None:
            payload["gaze_x_milli"] = _expression_scaled_number("gaze_x", gaze_x, -1.0, 1.0)
        if gaze_y is not None:
            payload["gaze_y_milli"] = _expression_scaled_number("gaze_y", gaze_y, -1.0, 1.0)
        if openness is not None:
            payload["openness_milli"] = _expression_scaled_number("openness", openness, 0.05, 1.2)
        if spacing is not None:
            payload["spacing_milli"] = _expression_scaled_number("spacing", spacing, 0.4, 1.6)
        if scale is not None:
            payload["scale_milli"] = _expression_scaled_number("scale", scale, 0.5, 1.5)
        if scale_x is not None:
            payload["scale_x_milli"] = _expression_scaled_number("scale_x", scale_x, 0.75, 2.2)
        if scale_y is not None:
            payload["scale_y_milli"] = _expression_scaled_number("scale_y", scale_y, 0.75, 2.2)
        if stroke is not None:
            payload["stroke_milli"] = _expression_scaled_number("stroke", stroke, 0.5, 2.0)
        if roundness is not None:
            payload["roundness_milli"] = _expression_scaled_number("roundness", roundness, 0.0, 1.0)
        if left_openness is not None:
            payload["left_openness_milli"] = _expression_scaled_number(
                "left_openness", left_openness, 0.1, 1.5
            )
        if right_openness is not None:
            payload["right_openness_milli"] = _expression_scaled_number(
                "right_openness", right_openness, 0.1, 1.5
            )
        if tilt_deg is not None:
            if isinstance(tilt_deg, bool) or not isinstance(tilt_deg, int) or not -30 <= tilt_deg <= 30:
                raise ValueError("tilt_deg must be an integer between -30 and 30")
            payload["tilt_deg"] = tilt_deg
        for name, value in (("left_tilt_deg", left_tilt_deg), ("right_tilt_deg", right_tilt_deg)):
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, int) or not -30 <= value <= 30:
                    raise ValueError(f"{name} must be an integer between -30 and 30")
                payload[name] = value
        for name, value in (
            ("left_upper_lid_y", left_upper_lid_y),
            ("right_upper_lid_y", right_upper_lid_y),
            ("left_lower_lid_y", left_lower_lid_y),
            ("right_lower_lid_y", right_lower_lid_y),
        ):
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, int) or not -80 <= value <= 80:
                    raise ValueError(f"{name} must be an integer between -80 and 80")
                payload[name] = value
        for name, value in (
            ("left_upper_lid_rotation_deg", left_upper_lid_rotation_deg),
            ("right_upper_lid_rotation_deg", right_upper_lid_rotation_deg),
            ("left_lower_lid_rotation_deg", left_lower_lid_rotation_deg),
            ("right_lower_lid_rotation_deg", right_lower_lid_rotation_deg),
        ):
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, int) or not -45 <= value <= 45:
                    raise ValueError(f"{name} must be an integer between -45 and 45")
                payload[name] = value
        if tag is not None:
            payload["tag"] = _expression_choice("tag", tag, _EXPRESSION_RUNTIME_TAGS)
        if accessory is not None:
            payload["accessory"] = _expression_choice(
                "accessory", accessory, _EXPRESSION_RUNTIME_ACCESSORIES
            )
        if accessory_scale is not None:
            payload["accessory_scale_milli"] = _expression_scaled_number(
                "accessory_scale", accessory_scale, 0.25, 2.0
            )
        if accessory_x is not None:
            payload["accessory_x_milli"] = _expression_scaled_number(
                "accessory_x", accessory_x, -1.0, 1.0
            )
        if accessory_y is not None:
            payload["accessory_y_milli"] = _expression_scaled_number(
                "accessory_y", accessory_y, -1.0, 1.0
            )
        if accessory_rotation_deg is not None:
            if (
                isinstance(accessory_rotation_deg, bool)
                or not isinstance(accessory_rotation_deg, int)
                or not -180 <= accessory_rotation_deg <= 180
            ):
                raise ValueError("accessory_rotation_deg must be an integer between -180 and 180")
            payload["accessory_rotation_deg"] = accessory_rotation_deg
        if custom_accessory_mask is not None:
            payload["custom_accessory_mask"] = _expression_custom_accessory_mask(custom_accessory_mask)
        if custom_vector_path is not None:
            payload["custom_vector_path"] = _expression_custom_vector_path(custom_vector_path)
        if custom_accessory_layer is not None:
            payload["custom_accessory_layer"] = _expression_choice(
                "custom_accessory_layer", custom_accessory_layer, _EXPRESSION_CUSTOM_ACCESSORY_LAYERS
            )
        if auto_blink is not None:
            if not isinstance(auto_blink, bool):
                raise TypeError("auto_blink must be a bool")
            payload["auto_blink"] = auto_blink
        for name, value, minimum, maximum in (
            ("blink_interval_ms", blink_interval_ms, 1200, 10000),
            ("blink_duration_ms", blink_duration_ms, 100, 800),
        ):
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                    raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
                payload[name] = value
        if color is not None:
            payload["color_rgb565"] = _expression_color_rgb565(color)
        if sphere_strength is not None:
            payload["sphere_strength_milli"] = _expression_scaled_number(
                "sphere_strength", sphere_strength, 0.0, 1.0
            )
        if transition_ms is not None:
            if (
                isinstance(transition_ms, bool)
                or not isinstance(transition_ms, int)
                or not 0 <= transition_ms <= 2000
            ):
                raise ValueError("transition_ms must be an integer between 0 and 2000")
            payload["transition_ms"] = transition_ms
        if require_any and not payload:
            raise ValueError("at least one expression parameter is required")
        return payload

    def start(
        self,
        preset: str,
        *,
        style: str | None = None,
        gaze_x: float | None = None,
        gaze_y: float | None = None,
        openness: float | None = None,
        spacing: float | None = None,
        scale: float | None = None,
        scale_x: float | None = None,
        scale_y: float | None = None,
        stroke: float | None = None,
        roundness: float | None = None,
        left_openness: float | None = None,
        right_openness: float | None = None,
        tilt_deg: int | None = None,
        left_tilt_deg: int | None = None,
        right_tilt_deg: int | None = None,
        left_upper_lid_y: int | None = None,
        left_upper_lid_rotation_deg: int | None = None,
        right_upper_lid_y: int | None = None,
        right_upper_lid_rotation_deg: int | None = None,
        left_lower_lid_y: int | None = None,
        left_lower_lid_rotation_deg: int | None = None,
        right_lower_lid_y: int | None = None,
        right_lower_lid_rotation_deg: int | None = None,
        tag: str | None = None,
        accessory: str | None = None,
        accessory_scale: float | None = None,
        accessory_x: float | None = None,
        accessory_y: float | None = None,
        accessory_rotation_deg: int | None = None,
        custom_accessory_mask: str | None = None,
        custom_vector_path: str | None = None,
        custom_accessory_layer: str | None = None,
        auto_blink: bool | None = None,
        blink_interval_ms: int | None = None,
        blink_duration_ms: int | None = None,
        color: str | None = None,
        sphere_strength: float | None = None,
        transition_ms: int | None = None,
    ) -> None:
        payload = self._build_payload(
            preset=preset,
            style=style,
            gaze_x=gaze_x,
            gaze_y=gaze_y,
            openness=openness,
            spacing=spacing,
            scale=scale,
            scale_x=scale_x,
            scale_y=scale_y,
            stroke=stroke,
            roundness=roundness,
            left_openness=left_openness,
            right_openness=right_openness,
            tilt_deg=tilt_deg,
            left_tilt_deg=left_tilt_deg,
            right_tilt_deg=right_tilt_deg,
            left_upper_lid_y=left_upper_lid_y,
            left_upper_lid_rotation_deg=left_upper_lid_rotation_deg,
            right_upper_lid_y=right_upper_lid_y,
            right_upper_lid_rotation_deg=right_upper_lid_rotation_deg,
            left_lower_lid_y=left_lower_lid_y,
            left_lower_lid_rotation_deg=left_lower_lid_rotation_deg,
            right_lower_lid_y=right_lower_lid_y,
            right_lower_lid_rotation_deg=right_lower_lid_rotation_deg,
            tag=tag,
            accessory=accessory,
            accessory_scale=accessory_scale,
            accessory_x=accessory_x,
            accessory_y=accessory_y,
            accessory_rotation_deg=accessory_rotation_deg,
            custom_accessory_mask=custom_accessory_mask,
            custom_vector_path=custom_vector_path,
            custom_accessory_layer=custom_accessory_layer,
            auto_blink=auto_blink,
            blink_interval_ms=blink_interval_ms,
            blink_duration_ms=blink_duration_ms,
            color=color,
            sphere_strength=sphere_strength,
            transition_ms=transition_ms,
        )
        self._robot._require_capability("expression.runtime.v3")
        # Claim cleanup ownership only after the firmware acknowledges takeover.
        with self._lock:
            if self._robot._closed or self._robot._closing:
                raise WatcheRobotError("robot is closing or closed")
            self._robot._command("ctrl.expression.runtime.start", payload)
            self._owns_display = True

    def update(
        self,
        *,
        preset: str | None = None,
        style: str | None = None,
        gaze_x: float | None = None,
        gaze_y: float | None = None,
        openness: float | None = None,
        spacing: float | None = None,
        scale: float | None = None,
        scale_x: float | None = None,
        scale_y: float | None = None,
        stroke: float | None = None,
        roundness: float | None = None,
        left_openness: float | None = None,
        right_openness: float | None = None,
        tilt_deg: int | None = None,
        left_tilt_deg: int | None = None,
        right_tilt_deg: int | None = None,
        left_upper_lid_y: int | None = None,
        left_upper_lid_rotation_deg: int | None = None,
        right_upper_lid_y: int | None = None,
        right_upper_lid_rotation_deg: int | None = None,
        left_lower_lid_y: int | None = None,
        left_lower_lid_rotation_deg: int | None = None,
        right_lower_lid_y: int | None = None,
        right_lower_lid_rotation_deg: int | None = None,
        tag: str | None = None,
        accessory: str | None = None,
        accessory_scale: float | None = None,
        accessory_x: float | None = None,
        accessory_y: float | None = None,
        accessory_rotation_deg: int | None = None,
        custom_accessory_mask: str | None = None,
        custom_vector_path: str | None = None,
        custom_accessory_layer: str | None = None,
        auto_blink: bool | None = None,
        blink_interval_ms: int | None = None,
        blink_duration_ms: int | None = None,
        color: str | None = None,
        sphere_strength: float | None = None,
        transition_ms: int | None = None,
    ) -> None:
        payload = self._build_payload(
            preset=preset,
            style=style,
            gaze_x=gaze_x,
            gaze_y=gaze_y,
            openness=openness,
            spacing=spacing,
            scale=scale,
            scale_x=scale_x,
            scale_y=scale_y,
            stroke=stroke,
            roundness=roundness,
            left_openness=left_openness,
            right_openness=right_openness,
            tilt_deg=tilt_deg,
            left_tilt_deg=left_tilt_deg,
            right_tilt_deg=right_tilt_deg,
            left_upper_lid_y=left_upper_lid_y,
            left_upper_lid_rotation_deg=left_upper_lid_rotation_deg,
            right_upper_lid_y=right_upper_lid_y,
            right_upper_lid_rotation_deg=right_upper_lid_rotation_deg,
            left_lower_lid_y=left_lower_lid_y,
            left_lower_lid_rotation_deg=left_lower_lid_rotation_deg,
            right_lower_lid_y=right_lower_lid_y,
            right_lower_lid_rotation_deg=right_lower_lid_rotation_deg,
            tag=tag,
            accessory=accessory,
            accessory_scale=accessory_scale,
            accessory_x=accessory_x,
            accessory_y=accessory_y,
            accessory_rotation_deg=accessory_rotation_deg,
            custom_accessory_mask=custom_accessory_mask,
            custom_vector_path=custom_vector_path,
            custom_accessory_layer=custom_accessory_layer,
            auto_blink=auto_blink,
            blink_interval_ms=blink_interval_ms,
            blink_duration_ms=blink_duration_ms,
            color=color,
            sphere_strength=sphere_strength,
            transition_ms=transition_ms,
            require_any=True,
        )
        self._robot._require_capability("expression.runtime.v3")
        self._robot._command("ctrl.expression.runtime.update", payload)

    def stop(self) -> None:
        """Return the display to the firmware's current built-in state.

        Firmware implementing display ownership also releases custom rendering
        caches. Close retries one failed stop before the transport is closed;
        a persistent failure is finally handled by device-session teardown.
        """
        with self._lock:
            self._robot._require_capability("expression.runtime.v3")
            self._robot._command("ctrl.expression.runtime.stop", {})
            self._owns_display = False


class ExpressionDomain(_Domain):
    """Play named expression resources installed in the official SD catalog."""

    def play_official(self, resource_id: str) -> None:
        WorkDomain._validate_id(resource_id, field_name="resource_id")
        self._robot._require_capability("resource.expression.official")
        self._robot._command(
            "resource.expression.play",
            {"source": "official", "resource_id": resource_id},
        )
        self._robot.expression_runtime._mark_display_released()


class MotionDomain(_Domain):
    def move_to(
        self,
        *,
        pan_deg: int,
        tilt_deg: int,
        duration_ms: int,
        profile: str = "ease_in_out",
    ) -> Job:
        if (
            isinstance(duration_ms, bool)
            or not isinstance(duration_ms, int)
            or not 1 <= duration_ms <= 65535
        ):
            raise ValueError("duration_ms must be an integer between 1 and 65535")
        return self._robot._start_job(
            "ctrl.motion.move_to",
            {
                "pan_deg": int(pan_deg),
                "tilt_deg": int(tilt_deg),
                "duration_ms": duration_ms,
                "profile": profile,
            },
        )

    def set_target(self, *, pan_deg: int | None = None, tilt_deg: int | None = None) -> None:
        if pan_deg is None and tilt_deg is None:
            raise ValueError("pan_deg or tilt_deg is required")
        data = {}
        if pan_deg is not None:
            data["pan_deg"] = int(pan_deg)
        if tilt_deg is not None:
            data["tilt_deg"] = int(tilt_deg)
        self._robot._command("ctrl.motion.set_target", data)

    def play_action(self, action_id: str) -> Job:
        if not action_id:
            raise ValueError("action_id is required")
        return self._robot._start_job("ctrl.motion.action.play", {"action_id": action_id})

    def perform_action(self, action: str) -> None:
        """Perform a named expressive head/body choreography action."""
        message = build_motion_perform(action)
        self._robot._command(message["type"], {"action": message["action"]})

    def stop(self) -> None:
        self._robot._command("ctrl.motion.stop", {})


class AudioDomain(_Domain):
    def play(self, sound_id: str) -> Job:
        if not sound_id:
            raise ValueError("sound_id is required")
        return self._robot._start_local_audio(sound_id)

    def play_file(self, path: str | Path) -> AudioPlayback:
        return self._robot._start_audio_playback(load_audio_file(path))

    def play_pcm(
        self,
        data: bytes,
        *,
        sample_rate_hz: int = 24000,
        channels: int = 1,
        sample_width_bytes: int = 2,
    ) -> AudioPlayback:
        return self._robot._start_audio_playback(
            PCMAudio(
                bytes(data),
                AudioFormat(
                    sample_rate_hz=sample_rate_hz,
                    channels=channels,
                    sample_width_bytes=sample_width_bytes,
                    encoding="pcm_s16le",
                ),
            )
        )

    def open_stream(self, *, max_bytes: int = MAX_AUDIO_BYTES) -> ContinuousAudioPlayback:
        """Open one continuous 24 kHz mono S16LE stream (firmware capability required)."""
        return self._robot._start_continuous_audio(max_bytes)

    def set_volume(self, volume: int) -> int:
        """Set the robot's hardware speaker volume percentage (0..100)."""
        message = build_audio_volume(volume)
        reply = self._robot._command(message["type"], {"volume": message["volume"]})
        applied = reply.get("volume", message["volume"]) if isinstance(reply, dict) else message["volume"]
        return int(applied) if isinstance(applied, int) and not isinstance(applied, bool) else message["volume"]

    def stop(self) -> None:
        self._robot._stop_audio_playback()


class WorkDomain(_Domain):
    """Control Creator Mode works already installed on the robot SD card."""

    @staticmethod
    def _validate_id(value: str, *, field_name: str = "work_id") -> None:
        if not isinstance(value, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,22}", value) is None:
            raise ValueError(
                f"{field_name} must start with a lowercase letter and contain at most "
                "23 lowercase letters, digits, or underscores"
            )

    @staticmethod
    def _validate_clip_id(clip_id: str) -> None:
        if not isinstance(clip_id, str) or re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", clip_id) is None:
            raise ValueError(
                "clip_id must contain 1 to 96 letters, digits, dots, underscores, colons, or dashes"
            )

    def play(self, work_id: str) -> None:
        self._validate_id(work_id)
        self._robot._command("resource.work.play", {"work_id": work_id})
        self._robot.expression_runtime._mark_display_released()

    def play_expression(self, work_id: str, *, clip_id: str) -> None:
        """Play one authored expression clip from an installed SD work."""

        self._validate_id(work_id)
        self._validate_clip_id(clip_id)
        self._robot._require_capability("resource.work.expression.play")
        self._robot._command(
            "resource.expression.play",
            {"source": "work", "work_id": work_id, "clip_id": clip_id},
        )
        self._robot.expression_runtime._mark_display_released()

    def delete(self, work_id: str) -> None:
        self._validate_id(work_id)
        self._robot._command("resource.work.delete", {"work_id": work_id})


class LightsDomain(_Domain):
    def set_color(self, color: str, *, brightness: float = 1.0, zone: str = "all") -> None:
        _validate_light(color, brightness)
        self._robot._command(
            "ctrl.light.set", {"color": color.upper(), "brightness": brightness, "zone": zone}
        )

    def play_effect(
        self,
        effect: str,
        *,
        color: str = "#FFFFFF",
        brightness: float = 1.0,
        zone: str = "all",
        period_ms: int = 500,
        repeat: int = 0,
    ) -> Job:
        _validate_light(color, brightness)
        if not effect or repeat < 0:
            raise ValueError("invalid light effect options")
        if (
            isinstance(period_ms, bool)
            or not isinstance(period_ms, int)
            or not 0 <= period_ms <= 65535
        ):
            raise ValueError("period_ms must be an integer between 0 and 65535")
        return self._robot._start_job(
            "ctrl.light.effect.play",
            {
                "effect": effect,
                "color": color.upper(),
                "brightness": brightness,
                "zone": zone,
                "period_ms": period_ms,
                "repeat": repeat,
            },
        )

    def off(self) -> None:
        self._robot._command("ctrl.light.off", {})


class MicrophoneDomain(_Domain):
    def open(self, *, queue_size: int = 32) -> MicrophoneSession:
        """Open the legacy microphone stream with raw Opus packet payloads."""
        return self._robot._open_microphone(queue_size=queue_size, decode_opus=False)

    def open_pcm(self, *, queue_size: int = 32) -> MicrophoneSession:
        """Open a microphone stream decoded from device Opus to PCM."""
        return self._robot._open_microphone(queue_size=queue_size, decode_opus=True)

    def record(
        self,
        *,
        duration: float,
        timeout: float | None = None,
        queue_size: int = 32,
    ) -> AudioRecording:
        """Reject raw Opus recording; use ``open`` or ``record_pcm`` instead."""
        raise WatcheRobotError(
            "raw Opus recording is not supported; use microphone.open() for "
            "packets or microphone.record_pcm() for a PCM WAV recording"
        )

    def record_pcm(
        self,
        *,
        duration: float,
        timeout: float | None = None,
        queue_size: int = 32,
    ) -> AudioRecording:
        """Record microphone audio decoded from device Opus to PCM."""
        if duration <= 0:
            raise ValueError("duration must be positive")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be positive")

        with self.open_pcm(queue_size=queue_size) as microphone:
            audio_format = microphone.format
            target_frames = max(1, round(audio_format.sample_rate_hz * duration))
            target_bytes = (
                target_frames
                * audio_format.channels
                * audio_format.sample_width_bytes
            )
            deadline = time.monotonic() + (timeout if timeout is not None else duration + 2.0)
            chunks: list[bytes] = []
            recorded_bytes = 0
            while recorded_bytes < target_bytes:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    frame = microphone.read(timeout=min(1.0, remaining))
                except TimeoutError:
                    continue
                chunks.append(frame.data)
                recorded_bytes += len(frame.data)
        pcm = b"".join(chunks)[:target_bytes]
        if len(pcm) != target_bytes:
            raise TimeoutError(
                f"microphone recording incomplete: expected {target_bytes} bytes, got {len(pcm)}"
            )
        return AudioRecording(
            data=pcm,
            format=audio_format,
            dropped_frames=microphone.dropped_frames,
            decode_failures=microphone.decode_failures,
        )


class CameraDomain(_Domain):
    def capture(
        self,
        *,
        width: int = 0,
        height: int = 0,
        quality: int = 0,
        timeout: float = 5.0,
    ) -> ImageFrame:
        """Capture a JPEG; timeout includes waiting for any previous capture.

        Raises CameraCaptureError if the device reports a terminal failure.
        """
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        # Preserve the legacy command when the startup capability sync is unavailable.
        return self._robot._capture_image(
            command_type="ctrl.camera.capture",
            operation_name="camera capture",
            width=width,
            height=height,
            quality=quality,
            timeout=timeout,
        )

    def capture_with_feedback(
        self,
        *,
        width: int = 0,
        height: int = 0,
        quality: int = 0,
        timeout: float = 10.0,
    ) -> ImageFrame:
        """Capture a JPEG with the firmware-owned photo animation and shutter sound.

        Raises CameraCaptureError if the device reports a terminal failure.
        """
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self._robot._require_capability("camera.capture.feedback.v1")
        return self._robot._capture_image(
            command_type="ctrl.camera.capture_with_feedback",
            operation_name="camera capture with feedback",
            width=width,
            height=height,
            quality=quality,
            timeout=timeout,
        )


def _validate_light(color: str, brightness: float) -> None:
    if re.fullmatch(r"#[0-9A-Fa-f]{6}", color) is None:
        raise ValueError("color must use #RRGGBB")
    if not 0.0 <= brightness <= 1.0:
        raise ValueError("brightness must be between 0 and 1")


class WatcheRobot:
    def __init__(
        self,
        transport: Any,
        *,
        opus_decoder_factory: Callable[[], Any] = OpusDecoder,
    ) -> None:
        self._transport = transport
        self._opus_decoder_factory = opus_decoder_factory
        self._jobs: dict[int, Job] = {}
        self._pending_job_events: dict[int, tuple[str, int | None, str | None]] = {}
        self._terminal_job_ids: dict[int, None] = {}
        self._jobs_lock = threading.Lock()
        self._microphone: MicrophoneSession | None = None
        self._microphone_opening = False
        self._pending_audio_frames: list[tuple[bytes, int, int, int]] = []
        self._media_lock = threading.Lock()
        self._image_queue: queue.Queue[ImageFrame] = queue.Queue(maxsize=1)
        self._camera_results = threading.Condition()
        self._camera_failures: dict[int, CameraCaptureError] = {}
        self._camera_waiting = False
        self._image_assemblies: dict[int, _ImageAssembly] = {}
        self._image_assembly_lock = threading.Lock()
        self._camera_lock = threading.Lock()
        self._face_tracking_lock = threading.Lock()
        self._face_tracking_preview: FaceTrackingPreview | None = None
        self._audio_playback_lock = threading.Lock()
        self._audio_api_lock = threading.Lock()
        self._audio_playback: AudioPlayback | None = None
        self._audio_send_future: Any | None = None
        self._audio_cleanup_future: Any | None = None
        self._audio_cleanup_required = False
        self._audio_transition_in_progress = False
        self._next_audio_stream_id = 1
        self._closed = False
        self._closing = False
        self.behavior = BehaviorDomain(self)
        self.animation = AnimationDomain(self)
        self.expression_runtime = ExpressionRuntimeDomain(self)
        self.expression = self.expression_runtime
        self.motion = MotionDomain(self)
        self.audio = AudioDomain(self)
        from .speech import SpeechDomain

        self.speech = SpeechDomain(self)
        self.expressions = ExpressionDomain(self)
        self.works = WorkDomain(self)
        self.lights = LightsDomain(self)
        self.microphone = MicrophoneDomain(self)
        self.camera = CameraDomain(self)
        self.recordings = RecordingsDomain(self)
        self.vision = VisionDomain(self)
        self.face_tracking = FaceTrackingDomain(self)
        self.inputs = InputDomain()
        transport.set_callbacks(self._on_message, self._on_binary, self._on_disconnect)

    @classmethod
    def _from_transport(
        cls,
        transport: Any,
        *,
        opus_decoder_factory: Callable[[], Any] = OpusDecoder,
    ) -> WatcheRobot:
        return cls(transport, opus_decoder_factory=opus_decoder_factory)

    @property
    def capabilities(self) -> tuple[str, ...]:
        return tuple(self._transport.capabilities)

    @property
    def device_info(self) -> dict[str, Any]:
        return dict(self._transport.device_info)

    @property
    def resource_evidence(self) -> dict[str, Any]:
        """Return resources with their matching receipt, device, and generation."""
        evidence = getattr(self._transport, "resource_evidence", None)
        if isinstance(evidence, dict):
            return evidence
        # Test/custom transports may not implement the event lock. Validate
        # their identity before/after copying rather than inventing freshness.
        from copy import deepcopy

        before = (self.resource_snapshot_received_at, self.device_info.get("device_id"))
        snapshot = deepcopy(self.resource_snapshot)
        after = (self.resource_snapshot_received_at, self.device_info.get("device_id"))
        return {"snapshot": snapshot, "received_at": before[0], "device_id": before[1],
                "generation": None, "consistent": before == after}

    @property
    def resource_snapshot(self) -> dict[str, Any]:
        """Return the latest device-wide resource snapshot."""

        return dict(getattr(self._transport, "resource_snapshot", {}))

    @property
    def resource_snapshot_received_at(self) -> float | None:
        """Host monotonic receipt time for the latest device resource event.

        This is not a device timestamp. ``None`` means no receipt evidence;
        reconnecting alone does not make a cached snapshot fresh.
        """
        received = getattr(self._transport, "resource_snapshot_received_at", None)
        return float(received) if isinstance(received, (int, float)) else None

    @property
    def resource_baseline(self) -> dict[str, Any]:
        """Return the device resource baseline captured for this connection."""

        return dict(getattr(self._transport, "resource_baseline", {}))

    # Temporarily disabled pending future RTC/WebRTC optimization:
    # @property
    # def resource_rtc_baseline(self) -> dict[str, Any]:
    #     """Return the resource snapshot captured before the latest RTC start."""
    #
    #     return dict(getattr(self._transport, "resource_rtc_baseline", {}))

    @property
    def resource_history(self) -> list[dict[str, Any]]:
        """Return recent device-wide resource snapshots in capture order."""

        return [
            dict(snapshot)
            for snapshot in getattr(self._transport, "resource_history", [])
        ]

    def refresh_device_info(self, *, timeout: float = 1.0) -> dict[str, Any]:
        """Request a fresh capability and device-information snapshot.

        Managed Applications can call this after the Daemon reports that a
        device has reconnected without restarting the Application process.
        """

        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        self._command("sys.sdk.ready.get", {}, timeout=timeout)
        return self.device_info

    def supports(self, capability: str) -> bool:
        if not isinstance(capability, str) or not capability:
            raise ValueError("capability must be a non-empty string")
        return capability in self.capabilities

    def _require_capability(self, capability: str) -> None:
        if capability not in self.capabilities:
            raise WatcheRobotError(
                f"robot firmware does not advertise {capability}; update the firmware before using this API"
            )

    def close(self) -> None:
        with self._media_lock:
            if self._closed or self._closing:
                return
            self._closing = True
            microphone = self._microphone
        try:
            self.speech._close()
        except Exception:
            _LOGGER.warning("Speech cleanup failed while closing robot", exc_info=True)
        try:
            self.expression_runtime._close()
        except Exception:
            _LOGGER.warning("Custom display cleanup failed while closing robot", exc_info=True)
        try:
            self.vision._close()
        except Exception:
            _LOGGER.warning("Inference cleanup failed while closing robot", exc_info=True)
        try:
            self.face_tracking._close()
        except Exception:
            _LOGGER.warning("Face tracking cleanup failed while closing robot", exc_info=True)
        if microphone is not None:
            try:
                microphone.close()
            except Exception:
                pass
        with self._face_tracking_lock:
            preview = self._face_tracking_preview
        if preview is not None and not preview.closed:
            try:
                preview.close()
            except Exception:
                pass
        with self._media_lock:
            self._closed = True
            self._closing = False
        self.inputs._close("connection_closed")
        self._transport.close()
        self._fail_all_jobs(reason="connection_closed")

    def __enter__(self) -> WatcheRobot:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _command(self, message_type: str, data: dict, timeout: float | None = None) -> dict:
        if self._closed:
            raise WatcheRobotError("robot connection is closed")
        return self._transport.send_command(message_type, data, timeout=timeout)

    def _start_job(self, message_type: str, data: dict) -> Job:
        response = self._command(message_type, data)
        operation_id = response.get("data", {}).get("operation_id")
        if not isinstance(operation_id, int) or operation_id <= 0:
            raise WatcheRobotError(f"{message_type} ACK did not include operation_id")
        job = Job(operation_id, self._transport)
        with self._jobs_lock:
            # Firmware operation ids are session-local and restart from one after
            # a device reboot. A successful ACK is authoritative evidence that
            # this id belongs to a new command, so retire any terminal tombstone
            # left by the previous device session before tracking the job.
            self._terminal_job_ids.pop(operation_id, None)
            self._jobs[operation_id] = job
            pending_event = self._pending_job_events.pop(operation_id, None)
        if pending_event is not None:
            job._update(pending_event[0], pending_event[1], pending_event[2])
            if job.state.terminal:
                with self._jobs_lock:
                    if self._jobs.get(operation_id) is job:
                        self._jobs.pop(operation_id, None)
                    self._remember_terminal_job_locked(operation_id)
        return job

    def _remember_terminal_job_locked(self, operation_id: int) -> None:
        if len(self._terminal_job_ids) >= 64:
            self._terminal_job_ids.pop(next(iter(self._terminal_job_ids)))
        self._terminal_job_ids[operation_id] = None

    def _replace_audio_playback(self) -> None:
        with self._audio_playback_lock:
            playback = self._audio_playback
            send_future = self._audio_send_future
        if isinstance(playback, ContinuousAudioPlayback):
            playback._close_sender()
        with self._audio_playback_lock:
            if self._audio_playback is playback:
                self._audio_playback = None
                self._audio_send_future = None
        if playback is not None and not playback.state.terminal:
            playback._update(JobState.CANCELLED)
        if send_future is not None and not send_future.done():
            send_future.cancel()

    def _cancel_audio_sender(self) -> None:
        with self._audio_playback_lock:
            send_future = self._audio_send_future
            self._audio_send_future = None
        if send_future is not None and not send_future.done():
            send_future.cancel()

    def _assert_no_continuous_audio(self) -> None:
        with self._audio_playback_lock:
            if isinstance(self._audio_playback, ContinuousAudioPlayback):
                raise WatcheRobotError("continuous audio owns playback; stop it before starting another")

    def _start_continuous_audio(self, max_bytes: int) -> ContinuousAudioPlayback:
        if type(max_bytes) is not int or not 0 < max_bytes <= MAX_AUDIO_BYTES or max_bytes % 2:
            raise ValueError("max_bytes must be a positive even integer no greater than 4 MiB")
        if "audio.stream.continuous.v1" not in self.capabilities:
            raise WatcheRobotError("robot firmware does not advertise audio.stream.continuous.v1")
        with self._audio_api_lock:
            with self._audio_playback_lock:
                if self._audio_playback is not None:
                    raise WatcheRobotError("another audio playback owns the device")
            self._begin_audio_transition()
            stream_id = self._next_audio_stream_id
            self._next_audio_stream_id = 1 if stream_id >= 0xFFFF else stream_id + 1
            playback = ContinuousAudioPlayback(stream_id, self._transport, max_bytes, self._cancel_audio_playback)
            try:
                self._command("ctrl.audio.stream.begin", {
                    "stream_id": stream_id, "mode": "continuous", "max_bytes": max_bytes,
                    "sample_rate_hz": 24000, "channels": 1, "sample_width_bytes": 2,
                })
                with self._audio_playback_lock:
                    self._audio_playback = playback
                self._transport.open_audio_stream(stream_id).result(
                    timeout=getattr(self._transport, "command_timeout", 5) + 1)
            except Exception:
                # begin may have succeeded: retain ownership until stop confirms release.
                with self._audio_playback_lock:
                    self._audio_playback = playback
                self._end_audio_transition(command_succeeded=False)
                raise
            self._end_audio_transition(command_succeeded=True)
            return playback

    def _start_local_audio(self, sound_id: str) -> Job:
        with self._audio_api_lock:
            self._assert_no_continuous_audio()
            self._begin_audio_transition()
            try:
                job = self._start_job("ctrl.audio.play", {"sound_id": sound_id})
            except Exception:
                self._end_audio_transition(command_succeeded=False)
                raise
            self._replace_audio_playback()
            self._end_audio_transition(command_succeeded=True)
            return job

    def _start_audio_playback(self, audio: PCMAudio) -> AudioPlayback:
        if "audio.stream" not in self.capabilities:
            raise WatcheRobotError("robot firmware does not advertise audio.stream")
        with self._audio_api_lock:
            self._assert_no_continuous_audio()
            self._begin_audio_transition()
            with self._audio_playback_lock:
                stream_id = self._next_audio_stream_id
                self._next_audio_stream_id = 1 if stream_id >= 0xFFFF else stream_id + 1
            try:
                self._command(
                    "ctrl.audio.stream.begin",
                    {
                        "stream_id": stream_id,
                        "total_bytes": len(audio.data),
                        "sample_rate_hz": audio.audio_format.sample_rate_hz,
                        "channels": audio.audio_format.channels,
                        "sample_width_bytes": audio.audio_format.sample_width_bytes,
                        "audio_sha256": audio.sha256,
                    },
                )
            except Exception:
                self._end_audio_transition(command_succeeded=False)
                raise
            self._replace_audio_playback()
            playback = AudioPlayback(
                stream_id,
                self._transport,
                audio.sha256,
                len(audio.data) / (
                    audio.audio_format.sample_rate_hz
                    * audio.audio_format.channels
                    * audio.audio_format.sample_width_bytes
                ),
                self._cancel_audio_playback,
            )
            with self._audio_playback_lock:
                self._audio_playback = playback
            try:
                send_future = self._transport.send_audio_stream(audio.data, stream_id=stream_id)
                with self._audio_playback_lock:
                    if self._audio_playback is playback:
                        self._audio_send_future = send_future
            except Exception:
                self._handle_audio_sender_failure(playback)
                self._end_audio_transition(command_succeeded=False)
                raise

            self._end_audio_transition(command_succeeded=True)

            def finish_send(future: Future[None]) -> None:
                if future.cancelled():
                    return
                try:
                    future.result()
                except Exception:
                    self._handle_audio_sender_failure(playback)

            send_future.add_done_callback(finish_send)
            return playback

    def _begin_audio_transition(self) -> None:
        while True:
            with self._audio_playback_lock:
                if self._audio_cleanup_required and self._audio_cleanup_future is None:
                    self._schedule_audio_cleanup_locked()
                cleanup_future = self._audio_cleanup_future
                if cleanup_future is None:
                    self._audio_transition_in_progress = True
                    return
            self._wait_for_audio_cleanup(cleanup_future)

    def _end_audio_transition(self, *, command_succeeded: bool) -> None:
        cleanup_future = None
        with self._audio_playback_lock:
            self._audio_transition_in_progress = False
            if self._audio_cleanup_required:
                if command_succeeded:
                    self._audio_cleanup_required = False
                else:
                    self._schedule_audio_cleanup_locked()
                    cleanup_future = self._audio_cleanup_future
        if cleanup_future is not None:
            self._wait_for_audio_cleanup(cleanup_future)

    def _schedule_audio_cleanup_locked(self) -> None:
        self._audio_cleanup_required = False
        try:
            self._audio_cleanup_future = self._transport.send_command_nowait(
                "ctrl.audio.stop",
                {},
            )
        except Exception:
            self._audio_cleanup_future = None

    def _wait_for_audio_cleanup(self, cleanup_future: Any) -> None:
        timeout = getattr(self._transport, "command_timeout", 5.0) + 1.0
        try:
            cleanup_future.result(timeout=timeout)
        except Exception:
            cleanup_future.cancel()
        finally:
            with self._audio_playback_lock:
                if self._audio_cleanup_future is cleanup_future:
                    self._audio_cleanup_future = None

    def _handle_audio_sender_failure(self, playback: AudioPlayback) -> None:
        with self._audio_playback_lock:
            if self._audio_playback is not playback:
                return
            self._audio_playback = None
            self._audio_send_future = None
            self._audio_cleanup_required = True
            if not self._audio_transition_in_progress:
                self._schedule_audio_cleanup_locked()
        playback._update(JobState.FAILED, reason="audio_send_failed")

    def _cancel_audio_playback(self, playback: AudioPlayback) -> None:
        with self._audio_api_lock:
            with self._audio_playback_lock:
                if self._audio_playback is not playback or (playback.state.terminal and
                        not isinstance(playback, ContinuousAudioPlayback)):
                    return
            self._begin_audio_transition()
            try:
                self._command("ctrl.audio.stop", {})
            except Exception:
                self._end_audio_transition(command_succeeded=False)
                raise
            try:
                self._cancel_audio_sender()
                if isinstance(playback, ContinuousAudioPlayback):
                    playback._close_sender()
            except Exception:
                self._end_audio_transition(command_succeeded=False)
                raise
            playback._update(JobState.CANCELLED)
            with self._audio_playback_lock:
                if self._audio_playback is playback:
                    self._audio_playback = None
            self._end_audio_transition(command_succeeded=True)

    def _stop_audio_playback(self) -> None:
        with self._audio_api_lock:
            self._begin_audio_transition()
            try:
                self._command("ctrl.audio.stop", {})
            except Exception:
                self._end_audio_transition(command_succeeded=False)
                raise
            try:
                self._replace_audio_playback()
            except Exception:
                self._end_audio_transition(command_succeeded=False)
                raise
            self._end_audio_transition(command_succeeded=True)

    def _open_microphone(self, *, queue_size: int, decode_opus: bool) -> MicrophoneSession:
        if queue_size <= 0:
            raise ValueError("queue_size must be positive")
        with self._media_lock:
            if self._closed or self._closing:
                raise WatcheRobotError("robot connection is closed")
            if self._microphone_opening or self._microphone is not None:
                raise WatcheRobotError("microphone session is already open or opening")
            self._microphone_opening = True
            self._pending_audio_frames.clear()
        try:
            response = self._command("ctrl.microphone.open", {"sample_rate_hz": 16000})
        except Exception:
            with self._media_lock:
                self._microphone_opening = False
                self._pending_audio_frames.clear()
            raise
        session_id = response.get("data", {}).get("session_id")
        if not isinstance(session_id, int) or session_id <= 0:
            with self._media_lock:
                self._microphone_opening = False
                self._pending_audio_frames.clear()
            raise WatcheRobotError("microphone ACK did not include session_id")
        decoder = None
        if decode_opus:
            try:
                decoder = self._opus_decoder_factory()
            except Exception:
                self._abort_microphone_open(session_id)
                raise
        session = MicrophoneSession(
            self,
            session_id,
            audio_format=(
                AudioFormat()
                if decode_opus
                else AudioFormat(sample_width_bytes=0, encoding="opus")
            ),
            decoder=decoder,
            queue_size=queue_size,
        )
        with self._media_lock:
            if self._closed or self._closing:
                should_abort_open = True
            else:
                should_abort_open = False
                self._microphone = session
                buffered_frames = self._pending_audio_frames
                self._pending_audio_frames = []
                self._microphone_opening = False
        if should_abort_open:
            self._abort_microphone_open(session_id)
            raise WatcheRobotError("robot connection closed while opening microphone")
        expected_stream_id = session_id & 0xFFFF
        for payload, sequence, flags, stream_id in buffered_frames:
            if stream_id not in (0, expected_stream_id):
                continue
            if payload:
                session._push_device_packet(payload, sequence)
            if flags & FLAG_LAST:
                session._mark_remote_closed()
        return session

    def _abort_microphone_open(self, session_id: int) -> None:
        """Best-effort close for a device session that cannot be published locally."""
        try:
            self._command("ctrl.microphone.close", {"session_id": session_id})
        except Exception:
            pass
        finally:
            with self._media_lock:
                self._microphone_opening = False
                self._pending_audio_frames.clear()

    def _close_microphone(self, session_id: int) -> None:
        try:
            self._command("ctrl.microphone.close", {"session_id": session_id})
        finally:
            with self._media_lock:
                if self._microphone is not None and self._microphone.id == session_id:
                    self._microphone = None

    def _capture_image(
        self,
        *,
        command_type: str,
        operation_name: str,
        width: int,
        height: int,
        quality: int,
        timeout: float,
    ) -> ImageFrame:
        deadline = time.monotonic() + timeout
        if not self._camera_lock.acquire(timeout=timeout):
            raise TimeoutError(f"{operation_name}: camera did not become idle before timeout")
        try:
            with self._image_assembly_lock:
                self._image_assemblies.clear()
            with self._camera_results:
                self._camera_failures.clear()
                # Arm before sending: terminal events can arrive before ACK.
                self._camera_waiting = True
            while True:
                try:
                    self._image_queue.get_nowait()
                except queue.Empty:
                    break
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("camera remained busy before capture timeout")
                try:
                    response = self._command(
                        command_type,
                        {"width": int(width), "height": int(height), "quality": int(quality)},
                        timeout=max(remaining, 0),
                    )
                    break
                except TimeoutError as error:
                    raise TimeoutError(
                        f"{operation_name} command was not acknowledged before timeout"
                    ) from error
                except CommandError as error:
                    if error.reason != "busy":
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("camera remained busy before capture timeout") from error
                    time.sleep(min(0.1, remaining))
            session_id = response.get("data", {}).get("session_id")
            if not isinstance(session_id, int) or session_id <= 0:
                raise WatcheRobotError("camera ACK did not include session_id")
            expected_stream_id = session_id & 0xFFFF
            while True:
                with self._camera_results:
                    failure = self._camera_failures.pop(session_id, None)
                    if failure is not None:
                        raise failure
                    try:
                        image = self._image_queue.get_nowait()
                    except queue.Empty:
                        image = None
                    remaining = deadline - time.monotonic()
                    if image is None and remaining <= 0:
                        raise TimeoutError(
                            f"{operation_name} did not return a JPEG before timeout"
                        )
                    if image is None:
                        self._camera_results.wait(timeout=remaining)
                        continue
                if image.session_id in (0, expected_stream_id):
                    return image
        finally:
            with self._camera_results:
                self._camera_waiting = False
                self._camera_failures.clear()
            self._camera_lock.release()

    def _open_face_tracking_preview(
        self,
        *,
        width: int,
        height: int,
        frame_stride: int,
        stop_policy: FaceTrackingStopPolicy,
        queue_size: int,
        timeout: float | None = 10.0,
    ) -> FaceTrackingPreview:
        if "face_tracking.preview.v1" not in self.capabilities:
            raise WatcheRobotError(
                "robot firmware does not advertise face_tracking.preview.v1"
            )
        with self._face_tracking_lock:
            if self._closed:
                raise WatcheRobotError("robot connection is closed")
            if self._face_tracking_preview is not None:
                raise WatcheRobotError("face tracking preview is already open")
            preview = FaceTrackingPreview(
                self,
                stop_policy=stop_policy,
                queue_size=queue_size,
            )
            self._face_tracking_preview = preview
        try:
            self._command(
                "ctrl.face_tracking.preview.start",
                {
                    "frame_stride": frame_stride,
                    "width": width,
                    "height": height,
                },
                timeout=timeout,
            )
        except Exception:
            with self._face_tracking_lock:
                if self._face_tracking_preview is preview:
                    self._face_tracking_preview = None
            preview._mark_closed("start_failed")
            raise
        return preview

    def _close_face_tracking_preview(
        self,
        preview: FaceTrackingPreview,
        policy: FaceTrackingStopPolicy,
        *,
        timeout: float | None = None,
    ) -> None:
        with self._face_tracking_lock:
            if self._face_tracking_preview is not preview:
                preview._mark_closed("closed")
                return
        try:
            self._command("ctrl.face_tracking.preview.stop", {"policy": policy}, timeout=timeout)
        finally:
            with self._face_tracking_lock:
                if self._face_tracking_preview is preview:
                    self._face_tracking_preview = None
            preview._mark_closed("closed")

    def _stop_face_tracking_preview(
        self,
        policy: FaceTrackingStopPolicy,
        *,
        timeout: float | None = None,
    ) -> bool:
        with self._face_tracking_lock:
            preview = self._face_tracking_preview
        if preview is None:
            return False
        self._close_face_tracking_preview(preview, policy, timeout=timeout)
        return True

    def _on_message(self, message: dict[str, Any]) -> None:
        if message.get("type") == "evt.speech":
            self.speech._event(message.get("data"))
            return
        if message.get("type") == "evt.sdk.camera.capture":
            data = message.get("data")
            if not isinstance(data, dict) or data.get("state") != "failed":
                return
            session_id = data.get("session_id")
            reason = data.get("reason")
            if type(session_id) is not int or not 0 < session_id <= 0xFFFFFFFF:
                return
            if not isinstance(reason, str) or not reason:
                reason = "failed"
            with self._camera_results:
                if self._camera_waiting:
                    if len(self._camera_failures) >= 16:
                        self._camera_failures.pop(next(iter(self._camera_failures)))
                    self._camera_failures[session_id] = CameraCaptureError(session_id, reason)
                    self._camera_results.notify_all()
            return
        if message.get("type") == "daemon.device.state":
            data = message.get("data", {})
            if isinstance(data, dict) and data.get("online") is False:
                self.recordings.device_connection_lost()
                self.speech._disconnected()
            return
        if message.get("type") == "evt.face_tracking.preview.frame":
            with self._face_tracking_lock:
                preview = self._face_tracking_preview
            if preview is not None:
                preview._push_telemetry(message.get("data"))
            return
        if message.get("type") == "evt.sdk.input":
            event = parse_input_event(message.get("data", {}))
            if event is not None:
                self.inputs._push(event)
            return
        if message.get("type") == "evt.audio.buffer_status":
            self._on_audio_buffer_status(message.get("data", {}))
            return
        if message.get("type") != "evt.sdk.operation":
            return
        data = message.get("data", {})
        operation_id = data.get("operation_id")
        if not isinstance(operation_id, int):
            return
        state = data.get("state", "failed")
        error_code = data.get("error_code")
        reason = data.get("reason")
        if not isinstance(reason, str):
            reason = None
        with self._jobs_lock:
            if operation_id in self._terminal_job_ids:
                return
            job = self._jobs.get(operation_id)
            if job is None:
                if len(self._pending_job_events) >= 32:
                    self._pending_job_events.pop(next(iter(self._pending_job_events)))
                self._pending_job_events[operation_id] = (state, error_code, reason)
        if job is None:
            return
        try:
            job._update(state, error_code, reason)
        except ValueError:
            job._update(JobState.FAILED, reason="invalid_operation_state")
        if job.state.terminal:
            with self._jobs_lock:
                if self._jobs.get(operation_id) is job:
                    self._jobs.pop(operation_id, None)
                self._remember_terminal_job_locked(operation_id)

    def _on_audio_buffer_status(self, data: dict[str, Any]) -> None:
        with self._audio_playback_lock:
            playback = self._audio_playback
        if playback is None or playback.state.terminal:
            return
        stream_id = data.get("stream_id", 0)
        if stream_id != playback.id:
            return
        reason = data.get("reason", "")
        status = classify_audio_status(reason)
        if status is AudioStatusKind.COMPLETED:
            actual_sha256 = data.get("audio_sha256")
            if ((isinstance(playback, ContinuousAudioPlayback) and
                 (not playback.expected_sha256 or actual_sha256 != playback.expected_sha256)) or
                (isinstance(actual_sha256, str) and actual_sha256 != playback.expected_sha256)):
                playback._update(JobState.FAILED, reason="checksum_mismatch")
            elif isinstance(playback, ContinuousAudioPlayback) and any(
                isinstance(data.get(key), int) and data[key] > 0
                for key in ("dropped_frames", "drop_timeout_frames", "seq_gap_frames")
            ):
                # RX hashing can precede the device queue: a matching checksum
                # alone does not prove every accepted frame reached playback.
                playback._update(JobState.FAILED, reason="audio_frames_lost")
            else:
                playback._update(JobState.COMPLETED)
        elif status is AudioStatusKind.FAILED:
            playback._update(JobState.FAILED, reason=str(reason) or "audio_failed")
        elif status is AudioStatusKind.CANCELLED:
            playback._update(JobState.CANCELLED, reason=str(reason) or "cancelled")
        else:
            playback._update(JobState.RUNNING)
        if playback.state.terminal:
            if isinstance(playback, ContinuousAudioPlayback) and playback.state is not JobState.COMPLETED:
                return
            send_future = None
            with self._audio_playback_lock:
                if self._audio_playback is playback:
                    send_future = self._audio_send_future
                    self._audio_playback = None
                    self._audio_send_future = None
            if send_future is not None and not send_future.done():
                send_future.cancel()

    def _on_binary(self, frame: BinaryFrame) -> None:
        if self.recordings._on_binary(frame):
            return
        if frame.frame_type == FRAME_VIDEO:
            with self._face_tracking_lock:
                preview = self._face_tracking_preview
            if preview is not None:
                preview._push_image(frame.payload)
            return
        if frame.frame_type == FRAME_AUDIO:
            with self._media_lock:
                microphone = self._microphone
                if microphone is None and self._microphone_opening:
                    if len(self._pending_audio_frames) >= 4:
                        self._pending_audio_frames.pop(0)
                    self._pending_audio_frames.append(
                        (frame.payload, frame.sequence, frame.flags, frame.stream_id)
                    )
                    return
            if microphone is not None:
                if frame.stream_id not in (0, microphone.id & 0xFFFF):
                    return
                if frame.payload:
                    microphone._push_device_packet(frame.payload, frame.sequence)
                if frame.flags & FLAG_LAST:
                    microphone._mark_remote_closed()
            return
        if frame.frame_type == FRAME_IMAGE:
            self._on_image_frame(frame)

    def _on_image_frame(self, frame: BinaryFrame) -> None:
        if not frame.flags & FLAG_FRAGMENT:
            if not frame.payload:
                return
            self._enqueue_image(
                ImageFrame(frame.payload, frame.sequence, time.time(), session_id=frame.stream_id)
            )
            return

        with self._image_assembly_lock:
            if frame.flags & FLAG_FIRST:
                if len(self._image_assemblies) >= 2:
                    self._image_assemblies.pop(next(iter(self._image_assemblies)))
                self._image_assemblies[frame.stream_id] = _ImageAssembly(
                    next_sequence=frame.sequence,
                    data=bytearray(),
                )
            assembly = self._image_assemblies.get(frame.stream_id)
            if assembly is None or frame.sequence != assembly.next_sequence:
                self._image_assemblies.pop(frame.stream_id, None)
                return
            if len(assembly.data) + len(frame.payload) > MAX_IMAGE_BYTES:
                self._image_assemblies.pop(frame.stream_id, None)
                return
            assembly.data.extend(frame.payload)
            assembly.next_sequence = (frame.sequence + 1) & 0xFFFFFFFF
            if not frame.flags & FLAG_LAST:
                return
            payload = bytes(assembly.data)
            self._image_assemblies.pop(frame.stream_id, None)

        self._enqueue_image(
            ImageFrame(payload, frame.sequence, time.time(), session_id=frame.stream_id)
        )

    def _enqueue_image(self, image: ImageFrame) -> None:
        with self._camera_results:
            try:
                self._image_queue.put_nowait(image)
            except queue.Full:
                try:
                    self._image_queue.get_nowait()
                except queue.Empty:
                    pass
                self._image_queue.put_nowait(image)
            self._camera_results.notify_all()

    def _on_disconnect(self) -> None:
        self.speech._disconnected()
        self.recordings.device_connection_lost()
        with self._media_lock:
            was_closed = self._closed
            self._closed = True
            self._closing = False
            self._microphone_opening = False
            self._pending_audio_frames.clear()
            microphone = self._microphone
        self._fail_all_jobs(reason="disconnected")
        self.inputs._close("disconnected")
        if microphone is not None:
            microphone._mark_remote_closed()
        with self._face_tracking_lock:
            preview = self._face_tracking_preview
            self._face_tracking_preview = None
        if preview is not None:
            preview._mark_closed("disconnected")
        if not was_closed:
            self._transport.close()

    def _fail_all_jobs(self, *, reason: str) -> None:
        with self._jobs_lock:
            jobs = list(self._jobs.values())
            self._jobs.clear()
            self._pending_job_events.clear()
            self._terminal_job_ids.clear()
        for job in jobs:
            if not job.state.terminal:
                job._update(JobState.FAILED, reason=reason)
        with self._audio_playback_lock:
            playback = self._audio_playback
            send_future = self._audio_send_future
            cleanup_future = self._audio_cleanup_future
            self._audio_playback = None
            self._audio_send_future = None
            self._audio_cleanup_future = None
            self._audio_cleanup_required = False
            self._audio_transition_in_progress = False
        if send_future is not None and not send_future.done():
            send_future.cancel()
        if cleanup_future is not None and not cleanup_future.done():
            cleanup_future.cancel()
        if playback is not None and not playback.state.terminal:
            playback._update(JobState.FAILED, reason=reason)
