from __future__ import annotations

import asyncio
import inspect
import json
import sys
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from watcherobot.errors import WatcheRobotError
from watcherobot.protocol import (
    EXPRESSION_DIALOGUE_STATES,
    EXPRESSION_EMOTION_MAP,
    MOTION_PERFORM_ACTIONS,
    build_command,
    build_expression_alive_mode,
    build_expression_dialogue,
    build_expression_eye_style,
    build_face_tracking_set,
    build_motion_perform,
)
from watcherobot.robot import FaceTrackingController, WatcheRobot
from watcherobot.runtime.daemon.application.bridge import ApplicationBridge
from watcherobot.runtime.daemon.application.session import (
    ApplicationChannel,
    ApplicationSessionRegistry,
    ApplicationState,
)
from watcherobot.runtime.daemon.connections.registry import ExternalConnectionRegistry
from watcherobot.runtime.daemon.routing import raw as raw_routing_module
from watcherobot.runtime.daemon.routing.raw import RawFrameRouter
from watcherobot.runtime.daemon.runtime import DaemonRuntime
from watcherobot.vision import FaceTrackingDomain
from tests.runtime.pairing_helpers import connect_runtime_hardware


class FakeTransport:
    def __init__(self, *, capabilities: tuple[str, ...] = ()) -> None:
        self.capabilities = capabilities
        self.device_info = {"device_id": "watcher-dialogue-test", "firmware_version": "test"}
        self.commands: list[tuple[str, dict[str, object]]] = []
        self.message_callback = None
        self.binary_callback = None
        self.disconnect_callback = None
        self.closed = False
        self.next_operation_id = 1

    def set_callbacks(self, message_callback, binary_callback, disconnect_callback) -> None:
        self.message_callback = message_callback
        self.binary_callback = binary_callback
        self.disconnect_callback = disconnect_callback

    def send_command(self, message_type, data, timeout=None):
        self.commands.append((message_type, dict(data)))
        response = {"type": "sys.ack", "code": 0, "data": {}}
        if message_type.endswith(".play"):
            response["data"]["operation_id"] = self.next_operation_id
            self.next_operation_id += 1
        return response

    def close(self) -> None:
        self.closed = True


class RecordingWebSocket:
    def __init__(self) -> None:
        self.sent: list[str | bytes] = []

    async def send(self, frame: str | bytes) -> None:
        self.sent.append(frame)


class RecordingApplicationBridge(ApplicationBridge):
    def __init__(self) -> None:
        self.sent: list[tuple[ApplicationChannel, str | bytes]] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_to_application(
        self,
        channel: ApplicationChannel,
        frame: str | bytes,
    ) -> None:
        self.sent.append((channel, frame))


@pytest.mark.parametrize("state", sorted(EXPRESSION_DIALOGUE_STATES))
def test_build_expression_dialogue_accepts_all_valid_states(state: str) -> None:
    assert build_expression_dialogue(state) == {
        "type": "ctrl.expression.dialogue",
        "state": state,
    }


@pytest.mark.parametrize(("name", "code"), sorted(EXPRESSION_EMOTION_MAP.items()))
def test_build_expression_dialogue_maps_emotion_names_and_ints(name: str, code: int) -> None:
    assert build_expression_dialogue("speaking", emotion=name) == {
        "type": "ctrl.expression.dialogue",
        "state": "speaking",
        "emotion": code,
    }
    assert build_expression_dialogue("speaking", emotion=code) == {
        "type": "ctrl.expression.dialogue",
        "state": "speaking",
        "emotion": code,
    }


@pytest.mark.parametrize("state", ["", "idle", "STANDBY", "awake", None, 1, True])
def test_build_expression_dialogue_rejects_invalid_state(state: object) -> None:
    with pytest.raises(ValueError, match="state"):
        build_expression_dialogue(state)  # type: ignore[arg-type]


@pytest.mark.parametrize("emotion", ["", "HAPPY", "joy", -1, 7, 1.5, True, False])
def test_build_expression_dialogue_rejects_invalid_emotion(emotion: object) -> None:
    with pytest.raises(ValueError, match="emotion"):
        build_expression_dialogue("standby", emotion=emotion)  # type: ignore[arg-type]


def test_build_face_tracking_set_validates_strict_boolean() -> None:
    assert build_face_tracking_set(True) == {
        "type": "ctrl.face_tracking.set",
        "enabled": True,
    }
    assert build_face_tracking_set(False) == {
        "type": "ctrl.face_tracking.set",
        "enabled": False,
    }
    for invalid in (1, 0, "true", None):
        with pytest.raises(TypeError, match="enabled"):
            build_face_tracking_set(invalid)  # type: ignore[arg-type]


@pytest.mark.parametrize("action", sorted(MOTION_PERFORM_ACTIONS))
def test_build_motion_perform_accepts_all_valid_actions(action: str) -> None:
    assert build_motion_perform(action) == {
        "type": "ctrl.motion.perform",
        "action": action,
    }


@pytest.mark.parametrize("action", ["", "NOD", "backflip", "spin", None, 3])
def test_build_motion_perform_rejects_invalid_action(action: object) -> None:
    with pytest.raises(ValueError, match="action"):
        build_motion_perform(action)  # type: ignore[arg-type]


def test_robot_expression_set_dialogue_state_and_audio_follow_backwards_compat() -> None:
    transport = FakeTransport(
        capabilities=("expression.audio_follow.v1", "expression.audio_follow.v2")
    )
    robot = WatcheRobot._from_transport(transport)

    assert robot.expression is robot.expression_runtime
    robot.expression.set_audio_follow(True)
    robot.expression.set_dialogue_state("listening")
    robot.expression.set_dialogue_state("thinking", emotion="curious")
    robot.expression.set_dialogue_state("speaking", emotion=1)
    robot.expression_runtime.set_audio_follow(True, emotion=2)
    robot.expression.set_dialogue_state("standby", emotion="neutral")
    robot.close()

    assert transport.commands == [
        ("ctrl.expression.audio_follow", {"enabled": True}),
        ("ctrl.expression.dialogue", {"state": "listening"}),
        ("ctrl.expression.dialogue", {"state": "thinking", "emotion": 6}),
        ("ctrl.expression.dialogue", {"state": "speaking", "emotion": 1}),
        ("ctrl.expression.audio_follow", {"enabled": True, "emotion": 2}),
        ("ctrl.expression.dialogue", {"state": "standby", "emotion": 0}),
        ("ctrl.expression.audio_follow", {"enabled": False}),
    ]


def test_robot_expression_dialogue_validation_sends_no_command() -> None:
    transport = FakeTransport()
    robot = WatcheRobot._from_transport(transport)

    with pytest.raises(ValueError, match="state"):
        robot.expression.set_dialogue_state("invalid")
    with pytest.raises(ValueError, match="emotion"):
        robot.expression.set_dialogue_state("standby", emotion="unknown")

    assert transport.commands == []
    robot.close()
    assert transport.commands == []


def test_build_expression_alive_mode_validates_strict_boolean() -> None:
    assert build_expression_alive_mode(True) == {
        "type": "ctrl.expression.alive_mode",
        "enabled": True,
    }
    assert build_expression_alive_mode(False) == {
        "type": "ctrl.expression.alive_mode",
        "enabled": False,
    }
    for invalid in (1, 0, "true", None):
        with pytest.raises(TypeError, match="enabled"):
            build_expression_alive_mode(invalid)  # type: ignore[arg-type]


def test_robot_expression_set_alive_mode_and_close_cleanup() -> None:
    transport = FakeTransport()
    robot = WatcheRobot._from_transport(transport)

    robot.expression.set_alive_mode(True)
    robot.expression_runtime.set_alive_mode(False)
    robot.expression.set_alive_mode(True)
    robot.close()

    assert transport.commands == [
        ("ctrl.expression.alive_mode", {"enabled": True}),
        ("ctrl.expression.alive_mode", {"enabled": False}),
        ("ctrl.expression.alive_mode", {"enabled": True}),
        ("ctrl.expression.alive_mode", {"enabled": False}),
    ]
    assert transport.closed


def test_robot_expression_alive_mode_skips_cleanup_when_disabled_or_failed() -> None:
    transport = FakeTransport()
    robot = WatcheRobot._from_transport(transport)

    with pytest.raises(TypeError, match="enabled"):
        robot.expression.set_alive_mode(1)  # type: ignore[arg-type]
    robot.expression.set_alive_mode(True)
    robot.expression.set_alive_mode(False)
    robot.close()
    assert transport.commands == [
        ("ctrl.expression.alive_mode", {"enabled": True}),
        ("ctrl.expression.alive_mode", {"enabled": False}),
    ]

    failing_transport = FakeTransport()

    def fail_enable(message_type, data, timeout=None):
        failing_transport.commands.append((message_type, dict(data)))
        raise TimeoutError("alive mode ack lost")

    failing_transport.send_command = fail_enable
    failing_robot = WatcheRobot._from_transport(failing_transport)
    with pytest.raises(TimeoutError, match="alive mode ack lost"):
        failing_robot.expression.set_alive_mode(True)
    failing_robot.close()
    assert failing_transport.commands == [
        ("ctrl.expression.alive_mode", {"enabled": True})
    ]


def test_robot_expression_set_eye_style_and_close_cleanup() -> None:
    transport = FakeTransport()
    robot = WatcheRobot._from_transport(transport)

    robot.expression.set_eye_style("minimal")
    robot.expression_runtime.set_eye_style("design09")
    robot.expression.set_eye_style("minimal")
    robot.close()

    assert transport.commands == [
        ("ctrl.expression.eye_style", {"style": "minimal"}),
        ("ctrl.expression.eye_style", {"style": "design09"}),
        ("ctrl.expression.eye_style", {"style": "minimal"}),
        ("ctrl.expression.eye_style", {"style": "design09"}),
    ]
    assert transport.closed


def test_robot_expression_eye_style_validation_and_skip_cleanup() -> None:
    transport = FakeTransport()
    robot = WatcheRobot._from_transport(transport)

    with pytest.raises(TypeError, match="style"):
        robot.expression.set_eye_style(1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="style"):
        robot.expression.set_eye_style("stackchan")
    robot.expression.set_eye_style("minimal")
    robot.expression.set_eye_style("design09")
    robot.close()
    assert transport.commands == [
        ("ctrl.expression.eye_style", {"style": "minimal"}),
        ("ctrl.expression.eye_style", {"style": "design09"}),
    ]


def test_robot_audio_set_volume_and_validation() -> None:
    transport = FakeTransport()
    robot = WatcheRobot._from_transport(transport)

    assert robot.audio.set_volume(95) == 95
    assert robot.audio.set_volume(0) == 0
    assert robot.audio.set_volume(100) == 100
    with pytest.raises(TypeError, match="volume"):
        robot.audio.set_volume(True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="volume"):
        robot.audio.set_volume(101)
    with pytest.raises(ValueError, match="volume"):
        robot.audio.set_volume(-1)
    robot.close()

    assert transport.commands == [
        ("ctrl.audio.volume", {"volume": 95}),
        ("ctrl.audio.volume", {"volume": 0}),
        ("ctrl.audio.volume", {"volume": 100}),
    ]


def test_robot_face_tracking_controller_enable_disable_and_close_cleanup() -> None:
    transport = FakeTransport()
    robot = WatcheRobot._from_transport(transport)

    assert isinstance(robot.face_tracking, FaceTrackingDomain)
    assert isinstance(robot.face_tracking, FaceTrackingController)

    robot.face_tracking.enable()
    robot.face_tracking.set_enabled(False)
    robot.face_tracking.set_enabled(True)
    robot.face_tracking.disable()
    robot.close()

    assert transport.commands == [
        ("ctrl.face_tracking.set", {"enabled": True}),
        ("ctrl.face_tracking.set", {"enabled": False}),
        ("ctrl.face_tracking.set", {"enabled": True}),
        ("ctrl.face_tracking.set", {"enabled": False}),
    ]


def test_robot_face_tracking_enable_auto_disables_on_close() -> None:
    transport = FakeTransport()
    with WatcheRobot._from_transport(transport) as robot:
        robot.face_tracking.enable()

    assert transport.commands == [
        ("ctrl.face_tracking.set", {"enabled": True}),
        ("ctrl.face_tracking.set", {"enabled": False}),
    ]
    assert transport.closed


def test_robot_face_tracking_failed_enable_does_not_claim_cleanup() -> None:
    transport = FakeTransport()

    def fail_enable(message_type, data, timeout=None):
        transport.commands.append((message_type, dict(data)))
        raise TimeoutError("no ack")

    transport.send_command = fail_enable
    robot = WatcheRobot._from_transport(transport)

    with pytest.raises(TimeoutError, match="no ack"):
        robot.face_tracking.set_enabled(True)
    robot.close()

    assert transport.commands == [("ctrl.face_tracking.set", {"enabled": True})]


def test_robot_face_tracking_set_enabled_rejects_non_bool() -> None:
    transport = FakeTransport()
    robot = WatcheRobot._from_transport(transport)

    with pytest.raises(TypeError, match="enabled"):
        robot.face_tracking.set_enabled(1)  # type: ignore[arg-type]

    assert transport.commands == []
    robot.close()


def test_robot_motion_perform_action_complements_play_action() -> None:
    transport = FakeTransport()
    robot = WatcheRobot._from_transport(transport)

    result = robot.motion.perform_action("nod")
    assert result is None
    robot.motion.perform_action("look_around")
    robot.motion.perform_action("center")
    job = robot.motion.play_action("legacy_wave")

    assert job.id == 1
    assert transport.commands == [
        ("ctrl.motion.perform", {"action": "nod"}),
        ("ctrl.motion.perform", {"action": "look_around"}),
        ("ctrl.motion.perform", {"action": "center"}),
        ("ctrl.motion.action.play", {"action_id": "legacy_wave"}),
    ]

    with pytest.raises(ValueError, match="action"):
        robot.motion.perform_action("invalid_action")
    robot.close()


def test_daemon_router_remains_content_agnostic_for_new_and_microphone_commands() -> None:
    source = inspect.getsource(raw_routing_module)
    for forbidden in (
        "ctrl.expression.alive_mode",
        "ctrl.expression.eye_style",
        "ctrl.expression.dialogue",
        "ctrl.audio.volume",
        "ctrl.face_tracking.set",
        "ctrl.motion.perform",
        "ctrl.microphone.open",
        "ctrl.microphone.close",
    ):
        assert forbidden not in source

    async def scenario() -> None:
        external = ExternalConnectionRegistry()
        device_socket = RecordingWebSocket()
        desktop_socket = RecordingWebSocket()
        device = external.add(device_socket)
        desktop = external.add(desktop_socket)
        external.declare_role(device, role="hardware")
        external.declare_role(desktop, role="desktop")

        application = ApplicationSessionRegistry(current_app="com.orulink.openai_live_sdk")
        run = application.begin_start()
        application.attach_channel(ApplicationChannel.DESKTOP, credential=run.credential)
        application.attach_channel(ApplicationChannel.DEVICE, credential=run.credential)
        assert run.state is ApplicationState.RUNNING

        bridge = RecordingApplicationBridge()
        router = RawFrameRouter(
            external,
            application_registry=application,
            application_bridge=bridge,
        )

        # 1. Application running: Application -> Daemon Device channel -> Device
        alive = build_expression_alive_mode(True)
        eye_style = build_expression_eye_style("minimal")
        dialogue = build_expression_dialogue("thinking", emotion="curious")
        tracking = build_face_tracking_set(True)
        motion = build_motion_perform("nod")
        app_frames = [
            build_command(alive["type"], {k: v for k, v in alive.items() if k != "type"}, "cmd-0"),
            build_command(eye_style["type"], {k: v for k, v in eye_style.items() if k != "type"}, "cmd-0b"),
            build_command(dialogue["type"], {k: v for k, v in dialogue.items() if k != "type"}, "cmd-1"),
            build_command(tracking["type"], {k: v for k, v in tracking.items() if k != "type"}, "cmd-2"),
            build_command(motion["type"], {k: v for k, v in motion.items() if k != "type"}, "cmd-3"),
        ]
        for frame in app_frames:
            assert await router.route_application(ApplicationChannel.DEVICE, frame) == 1
        assert device_socket.sent == app_frames

        # 2. Application running: Desktop mic shortcuts -> Application Desktop channel ONLY (never Device)
        mic_open = build_command("ctrl.microphone.open", {"sample_rate_hz": 16000}, "mic-1")
        mic_close = build_command("ctrl.microphone.close", {"session_id": 1}, "mic-2")
        assert await router.route_external(desktop, mic_open) == 1
        assert await router.route_external(desktop, mic_close) == 1
        assert bridge.sent == [
            (ApplicationChannel.DESKTOP, mic_open),
            (ApplicationChannel.DESKTOP, mic_close),
        ]
        assert len(device_socket.sent) == len(app_frames)

        # 3. Application stopped: Desktop business frames traverse transparently to Device
        application.end_run(ApplicationState.ENDED)
        assert await router.route_external(desktop, mic_open) == 1
        assert await router.route_external(desktop, mic_close) == 1
        assert await router.route_external(desktop, app_frames[0]) == 1
        assert device_socket.sent[-3:] == [mic_open, mic_close, app_frames[0]]

    asyncio.run(scenario())


BRIDGE_APP_SCRIPT = """
import asyncio
import json
import os

from websockets.asyncio.client import connect


async def main():
    async with (
        connect(os.environ["WATCHER_APP_DESKTOP_WS_URL"]) as desktop,
        connect(os.environ["WATCHER_APP_DEVICE_WS_URL"]) as device,
    ):
        async def desktop_loop():
            async for frame in desktop:
                await desktop.send(frame)

        async def device_loop():
            async for frame in device:
                await device.send(frame)

        await device.send(os.environ["TEST_ALIVE_FRAME"])
        await device.send(os.environ["TEST_DIALOGUE_FRAME"])
        await device.send(os.environ["TEST_TRACKING_FRAME"])
        await device.send(os.environ["TEST_MOTION_FRAME"])
        await asyncio.gather(desktop_loop(), device_loop())


asyncio.run(main())
"""


def test_daemon_runtime_transparently_routes_new_ctrl_commands_and_keeps_mic_inside_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_dir = tmp_path / "application"
    app_dir.mkdir(parents=True, exist_ok=True)
    app_dir.joinpath("app.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "routing_probe_app",
                "name": "Routing Probe App",
                "version": "1.0.0",
                "requires_watcherobot": ">=0.1.0a4,<0.2",
                "dependencies": [],
            }
        ),
        encoding="utf-8",
    )
    app_dir.joinpath("app.py").write_text(BRIDGE_APP_SCRIPT, encoding="utf-8")

    alive = build_expression_alive_mode(True)
    dialogue = build_expression_dialogue("speaking", emotion="happy")
    tracking = build_face_tracking_set(True)
    motion = build_motion_perform("happy")
    alive_frame = build_command(
        alive["type"], {k: v for k, v in alive.items() if k != "type"}, "alive-1"
    )
    dialogue_frame = build_command(
        dialogue["type"], {k: v for k, v in dialogue.items() if k != "type"}, "dlg-1"
    )
    tracking_frame = build_command(
        tracking["type"], {k: v for k, v in tracking.items() if k != "type"}, "ft-1"
    )
    motion_frame = build_command(
        motion["type"], {k: v for k, v in motion.items() if k != "type"}, "mot-1"
    )
    monkeypatch.setenv("TEST_ALIVE_FRAME", alive_frame)
    monkeypatch.setenv("TEST_DIALOGUE_FRAME", dialogue_frame)
    monkeypatch.setenv("TEST_TRACKING_FRAME", tracking_frame)
    monkeypatch.setenv("TEST_MOTION_FRAME", motion_frame)

    async def scenario() -> None:
        runtime = DaemonRuntime(
            application_dir=app_dir,
            current_app="routing_probe_app",
            managed_app_root=Path(sys.executable).parent,
            external_host="127.0.0.1",
            external_port=0,
            control_port=0,
            pairing_udp_port=0,
        )
        runtime.select_application(
            str(app_dir.resolve()),
            "python",
            str(Path(sys.executable)),
        )
        await runtime.start()
        device = await connect_runtime_hardware(runtime)
        desktop = await connect(runtime.external_server.url, max_size=None)
        await desktop.send(json.dumps({"type": "sys.client.hello", "data": {"role": "desktop"}}))
        await asyncio.wait_for(desktop.recv(), timeout=1)

        try:
            await runtime.start_application()
            received_on_device = [
                await asyncio.wait_for(device.recv(), timeout=2),
                await asyncio.wait_for(device.recv(), timeout=2),
                await asyncio.wait_for(device.recv(), timeout=2),
                await asyncio.wait_for(device.recv(), timeout=2),
            ]
            assert received_on_device == [
                alive_frame,
                dialogue_frame,
                tracking_frame,
                motion_frame,
            ]

            mic_open = build_command("ctrl.microphone.open", {"sample_rate_hz": 16000}, "mic-10")
            mic_close = build_command("ctrl.microphone.close", {"session_id": 1}, "mic-11")
            for mic_frame in (mic_open, mic_close):
                await desktop.send(mic_frame)
                assert await asyncio.wait_for(desktop.recv(), timeout=1) == mic_frame
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(device.recv(), timeout=0.05)

            await runtime.stop_application()
            ended_notice = json.loads(await asyncio.wait_for(device.recv(), timeout=1))
            assert ended_notice["type"] == "sys.application.state"
            assert ended_notice["data"]["state"] == "ended"
            for direct_frame in (mic_open, mic_close, alive_frame, dialogue_frame):
                await desktop.send(direct_frame)
                assert await asyncio.wait_for(device.recv(), timeout=1) == direct_frame
        finally:
            await desktop.close()
            await device.close()
            await runtime.stop()

    asyncio.run(scenario())
