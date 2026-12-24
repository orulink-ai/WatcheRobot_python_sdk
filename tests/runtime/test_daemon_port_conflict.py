from __future__ import annotations

import asyncio
import errno
import json
import socket
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from watcherobot import cli
from watcherobot.runtime import manager
from watcherobot.runtime.daemon import __main__ as daemon_entrypoint
from watcherobot.runtime.daemon.connections.websocket_server import (
    ExternalWebSocketServer,
)
from watcherobot.runtime.daemon.control.rest import DaemonControlServer
from watcherobot.runtime.daemon.pairing.session import DevicePairingSession
from watcherobot.runtime.daemon.pairing.udp import (
    PairingUdpInterface,
    PairingUdpService,
)
from watcherobot.runtime.daemon.port_diagnostics import (
    DEFAULT_EXTERNAL_PORT_FALLBACK_CANDIDATES,
    PortConflictInfo,
    RuntimePortConflictError,
    classify_port_bind_error,
    format_runtime_error_marker,
    parse_netsh_excluded_port_ranges,
    parse_netsh_http_servicestate,
    read_startup_error,
    write_startup_error,
)
from watcherobot.runtime.daemon.preview.udp_service import (
    FaceTrackingUdpPreviewService,
)
from watcherobot.runtime.daemon.runtime import DaemonRuntime


def _win_permission_error(port: int = 8765) -> PermissionError:
    exc = PermissionError(
        errno.EACCES,
        f"error while attempting to bind on address ('0.0.0.0', {port}): [winerror 10013]",
    )
    exc.winerror = 10013  # type: ignore[attr-defined]
    return exc


def _win_addr_in_use_error(port: int = 8765) -> OSError:
    exc = OSError(
        errno.EADDRINUSE,
        f"error while attempting to bind on address ('0.0.0.0', {port}): [winerror 10048]",
    )
    exc.winerror = 10048  # type: ignore[attr-defined]
    return exc


def test_classify_port_bind_error_distinguishes_10013_and_10048() -> None:
    assert classify_port_bind_error(_win_permission_error()) == (
        "permission_denied",
        10013,
    )
    assert classify_port_bind_error(_win_addr_in_use_error()) == (
        "address_in_use",
        10048,
    )
    assert classify_port_bind_error(OSError(errno.EADDRINUSE, "in use")) == (
        "address_in_use",
        None,
    )
    assert classify_port_bind_error(PermissionError(errno.EACCES, "denied")) == (
        "permission_denied",
        None,
    )
    assert classify_port_bind_error(OSError(errno.ENOENT, "missing")) is None


def test_parse_netsh_http_servicestate_extracts_logi_plugin_in_english_and_chinese() -> None:
    english = """
Snapshot of HTTP service state (Server Session View):
------------------------------------------------------
    Request queue name: Request queue is unnamed.
        Version: 2.0
        State: Active
        Request queue 503 verbosity level: Basic
        Max requests: 1000
        Number of active processes attached: 1
        Process IDs:
            4120
        URL groups:
        URL group ID: FE00000140000001
            State: Active
            Number of registered URLs: 1
            Registered URLs:
                HTTP://LOCALHOST:8765/
            Controller process ID: 4120
            Controller process image: C:\\Program Files\\Logi\\LogiPluginService\\LogiPluginService.exe
"""
    chinese = """
HTTP 服务状态快照(服务器会话视图):
------------------------------------------------------
    请求队列名称: 请求队列未命名。
        版本: 2.0
        状态: 活动
        附加的活动进程数: 1
        进程 ID:
            8292
        URL 组:
        URL 组 ID: FE00000140000002
            状态: 活动
            已注册的 URL 数: 1
            已注册的 URL:
                HTTP://LOCALHOST:8765/
            控制器进程 ID: 8292
            控制器进程映像: C:\\Program Files\\Logi\\LogiPluginService\\LogiPluginService.exe
"""
    en_owner = parse_netsh_http_servicestate(english, 8765)
    assert en_owner == (4120, "LogiPluginService.exe")
    assert parse_netsh_http_servicestate(english, 8766) is None

    zh_owner = parse_netsh_http_servicestate(chinese, 8765)
    assert zh_owner == (8292, "LogiPluginService.exe")
    assert parse_netsh_http_servicestate(chinese, 18765) is None

    multi_group = """
    Request queue name: Request queue is unnamed.
        Process IDs:
            1000
        URL groups:
        URL group ID: FE00000140000001
            Registered URLs:
                HTTP://LOCALHOST:8765/
            Controller process ID: 4120
            Controller process image: C:\\Program Files\\Logi\\LogiPluginService\\LogiPluginService.exe
        URL group ID: FE00000140000002
            Registered URLs:
                HTTP://LOCALHOST:9000/
            Controller process ID: 9999
            Controller process image: C:\\Program Files\\Other\\OtherService.exe
"""
    assert parse_netsh_http_servicestate(multi_group, 8765) == (4120, "LogiPluginService.exe")
    assert parse_netsh_http_servicestate(multi_group, 9000) == (9999, "OtherService.exe")


def test_parse_netsh_excluded_port_ranges_matches_single_and_range_entries() -> None:
    sample = """
协议 tcp 端口排除范围

开始端口    结束端口
----------    --------
      5357        5357
      8765        8765
     50000       50059
* - 管理的端口排除。
"""
    assert parse_netsh_excluded_port_ranges(sample, 8765) is True
    assert parse_netsh_excluded_port_ranges(sample, 50020) is True
    assert parse_netsh_excluded_port_ranges(sample, 18765) is False


def test_external_websocket_server_falls_back_on_10013_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from watcherobot.runtime.daemon.connections import websocket_server as ws_mod

    attempted: list[int] = []
    events: list[str] = []

    class FakeSocket:
        def __init__(self, port: int) -> None:
            self._port = port

        def getsockname(self) -> tuple[str, int]:
            return ("0.0.0.0", self._port)

    class FakeServer:
        def __init__(self, port: int) -> None:
            self.sockets = [FakeSocket(port)]

        def close(self) -> None:
            return None

        async def wait_closed(self) -> None:
            return None

    async def fake_serve(_handler, _host: str, port: int, **_kwargs):
        attempted.append(port)
        if port == 8765:
            raise _win_permission_error(8765)
        return FakeServer(port if port != 0 else 19999)

    monkeypatch.setattr(ws_mod, "serve", fake_serve)
    monkeypatch.setattr(
        ws_mod,
        "diagnose_port_conflict",
        lambda port, **_kwargs: PortConflictInfo(
            port=port,
            protocol="tcp",
            service="external_websocket",
            error_kind="permission_denied",
            winerror=10013,
            owner_pid=4120,
            owner_name="LogiPluginService.exe",
            owner_source="http_sys",
        ),
    )

    async def scenario() -> None:
        server = ExternalWebSocketServer(
            host="0.0.0.0",
            port=8765,
            fallback_ports=(18765, 18766),
            event_logger=events.append,
        )
        await server.start()
        try:
            assert attempted == [8765, 18765]
            assert server.bound_port == 18765
            assert server.url == "ws://0.0.0.0:18765"
            assert any(
                "8765" in line and "18765" in line and "LogiPluginService.exe" in line
                for line in events
            )
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_external_websocket_server_strict_port_raises_port_conflict_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from watcherobot.runtime.daemon.connections import websocket_server as ws_mod

    async def fake_serve(_handler, _host: str, port: int, **_kwargs):
        raise _win_permission_error(port)

    monkeypatch.setattr(ws_mod, "serve", fake_serve)
    monkeypatch.setattr(
        ws_mod,
        "diagnose_port_conflict",
        lambda port, **_kwargs: PortConflictInfo(
            port=port,
            protocol="tcp",
            service="external_websocket",
            error_kind="permission_denied",
            winerror=10013,
            owner_pid=4120,
            owner_name="LogiPluginService.exe",
            owner_source="http_sys",
        ),
    )

    async def scenario() -> None:
        server = ExternalWebSocketServer(
            host="0.0.0.0",
            port=8765,
            fallback_ports=(),
        )
        with pytest.raises(RuntimePortConflictError) as exc_info:
            await server.start()
        assert exc_info.value.info.port == 8765
        assert exc_info.value.info.owner_name == "LogiPluginService.exe"
        assert exc_info.value.info.owner_source == "http_sys"

    asyncio.run(scenario())


def test_daemon_control_server_converts_uvicorn_system_exit_to_port_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from watcherobot.runtime.daemon.control import rest as rest_mod

    class FailingUvicornServer:
        def __init__(self, _config) -> None:
            self.started = False
            self.servers = []
            self.should_exit = False

        async def serve(self) -> None:
            raise SystemExit(1)

    monkeypatch.setattr(rest_mod.uvicorn, "Server", FailingUvicornServer)
    monkeypatch.setattr(
        rest_mod,
        "diagnose_port_conflict",
        lambda port, **_kwargs: PortConflictInfo(
            port=port,
            protocol="tcp",
            service="control_rest",
            error_kind="address_in_use",
            winerror=10048,
            owner_pid=5555,
            owner_name="other-control.exe",
            owner_source="process",
        ),
    )

    async def scenario() -> None:
        server = DaemonControlServer(controller=Mock(), host="127.0.0.1", port=8767)
        with pytest.raises(RuntimePortConflictError) as exc_info:
            await server.start()
        assert exc_info.value.info.service == "control_rest"
        assert exc_info.value.info.port == 8767
        assert exc_info.value.info.owner_name == "other-control.exe"

    asyncio.run(scenario())


def test_pairing_and_preview_udp_report_port_conflict_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from watcherobot.runtime.daemon.pairing import udp as pairing_udp_mod
    from watcherobot.runtime.daemon.preview import udp_service as preview_udp_mod

    interface = PairingUdpInterface(
        interface_name="Wi-Fi",
        local_ip="192.168.1.20",
        netmask="255.255.255.0",
        broadcast_ip="192.168.1.255",
    )

    async def failing_channel_factory(_iface, port: int, _handler):
        raise _win_addr_in_use_error(port)

    monkeypatch.setattr(
        pairing_udp_mod,
        "diagnose_port_conflict",
        lambda port, **_kwargs: PortConflictInfo(
            port=port,
            protocol="udp",
            service="pairing_udp",
            error_kind="address_in_use",
            winerror=10048,
            owner_pid=7777,
            owner_name="udp-blocker.exe",
            owner_source="process",
        ),
    )

    async def scenario_pairing() -> None:
        service = PairingUdpService(
            session=DevicePairingSession(daemon_instance_id="a" * 32),
            port=37021,
            interface_provider=lambda: (interface,),
            channel_factory=failing_channel_factory,
        )
        with pytest.raises(RuntimePortConflictError) as exc_info:
            await service.start()
        assert exc_info.value.info.service == "pairing_udp"
        assert exc_info.value.info.port == 37021
        assert exc_info.value.info.protocol == "udp"

    asyncio.run(scenario_pairing())

    monkeypatch.setattr(
        preview_udp_mod,
        "create_udp_socket",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(_win_addr_in_use_error(37022)),
    )
    monkeypatch.setattr(
        preview_udp_mod,
        "diagnose_port_conflict",
        lambda port, **_kwargs: PortConflictInfo(
            port=port,
            protocol="udp",
            service="preview_udp",
            error_kind="address_in_use",
            winerror=10048,
            owner_pid=8888,
            owner_name="preview-blocker.exe",
            owner_source="process",
        ),
    )

    async def scenario_preview() -> None:
        service = FaceTrackingUdpPreviewService(
            session=DevicePairingSession(daemon_instance_id="a" * 32),
            registry=Mock(),
            port=37022,
        )
        with pytest.raises(RuntimePortConflictError) as exc_info:
            await service.start()
        assert exc_info.value.info.service == "preview_udp"
        assert exc_info.value.info.port == 37022
        assert exc_info.value.info.protocol == "udp"

    asyncio.run(scenario_preview())


def test_daemon_runtime_default_8765_uses_fallback_candidates_and_propagates_bound_port(
    tmp_path: Path,
) -> None:
    runtime = DaemonRuntime(
        application_dir=tmp_path / "app",
        current_app=None,
        external_port=8765,
        control_port=0,
        pairing_udp_port=0,
        preview_udp_port=0,
    )
    assert runtime.external_server._fallback_ports == DEFAULT_EXTERNAL_PORT_FALLBACK_CANDIDATES

    strict_runtime = DaemonRuntime(
        application_dir=tmp_path / "app-strict",
        current_app=None,
        external_port=8765,
        external_port_fallback=False,
        control_port=0,
        pairing_udp_port=0,
        preview_udp_port=0,
    )
    assert strict_runtime.external_server._fallback_ports == ()

    custom_runtime = DaemonRuntime(
        application_dir=tmp_path / "app-custom",
        current_app=None,
        external_port=28765,
        control_port=0,
        pairing_udp_port=0,
        preview_udp_port=0,
    )
    assert custom_runtime.external_server._fallback_ports == ()


def test_entrypoint_writes_structured_startup_error_and_manager_surfaces_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psutil

    state_root = (tmp_path / "state").resolve()
    instance_root = (tmp_path / "instance").resolve()
    conflict = PortConflictInfo(
        port=8765,
        protocol="tcp",
        service="external_websocket",
        error_kind="permission_denied",
        winerror=10013,
        owner_pid=4120,
        owner_name="LogiPluginService.exe",
        owner_source="http_sys",
    )

    class FakeLock:
        def __init__(self, _path: Path) -> None:
            return None

        def acquire(self) -> None:
            return None

        def release(self) -> None:
            return None

    class FailingRuntime:
        def __init__(self, **_kwargs: object) -> None:
            self.logs = SimpleNamespace(record=Mock())

        async def start(self) -> None:
            raise RuntimePortConflictError(conflict)

        async def stop(self) -> None:
            return None

    monkeypatch.setenv("WATCHER_RUNTIME_LAUNCH_ID", "launch-abc")
    monkeypatch.setattr(daemon_entrypoint, "RuntimeInstanceLock", FakeLock)
    monkeypatch.setattr(daemon_entrypoint, "DaemonRuntime", FailingRuntime)
    args = daemon_entrypoint.build_parser().parse_args(
        ["--state-root", str(state_root), "--instance-root", str(instance_root)]
    )

    with pytest.raises(RuntimePortConflictError):
        asyncio.run(daemon_entrypoint.run_runtime(args))

    recorded = read_startup_error(state_root, launch_id="launch-abc")
    assert recorded is not None
    assert recorded["code"] == "port_conflict"
    assert recorded["port"] == 8765
    assert recorded["owner_name"] == "LogiPluginService.exe"
    assert read_startup_error(state_root, launch_id="other-launch") is None

    # Verify manager.ensure_command surfaces the structured error for the matching launch_id.
    monkeypatch.setenv("WATCHER_RUNTIME_INSTANCE_ROOT", str(instance_root))
    monkeypatch.setattr(manager, "operation_lock", lambda **_: nullcontext())
    monkeypatch.setattr(cli, "_live_runtime_state", lambda *_: None)
    monkeypatch.setattr(
        manager,
        "describe_command",
        lambda *_args, **_kwargs: {"sdk_version": "0.1.17", "build_id": "test-build"},
    )
    monkeypatch.setattr(manager, "_candidate_live_state", lambda *_: None)

    def fake_popen(_cmd, **kwargs):
        launch_id = kwargs["env"]["WATCHER_RUNTIME_LAUNCH_ID"]
        write_startup_error(state_root, launch_id=launch_id, error=RuntimePortConflictError(conflict))
        proc = Mock(pid=9999)
        proc.poll.return_value = 1
        return proc

    monkeypatch.setattr(manager.subprocess, "Popen", fake_popen)
    parent = Mock(pid=9999)
    parent.create_time.return_value = 1.0
    parent.children.return_value = []
    monkeypatch.setattr(psutil, "Process", Mock(return_value=parent))
    monkeypatch.setattr(manager, "_terminate_process_tree", Mock())

    with pytest.raises(RuntimeError) as exc_info:
        manager.ensure_command(["candidate-runtime"], activate=True, state_root=state_root)

    message = str(exc_info.value)
    assert message.startswith("WATCHER_RUNTIME_ERROR:port_conflict:")
    assert "LogiPluginService.exe" in message
    assert "8765" in message
    marker_payload = format_runtime_error_marker(conflict.to_payload())
    assert marker_payload in message


def test_entrypoint_external_port_fallback_respects_env_and_strict_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WATCHER_RUNTIME_EXTERNAL_PORT", raising=False)
    default_args = daemon_entrypoint.build_parser().parse_args([])
    assert daemon_entrypoint._should_fallback_external_port(default_args) is True

    strict_args = daemon_entrypoint.build_parser().parse_args(
        ["--strict-external-port"]
    )
    assert daemon_entrypoint._should_fallback_external_port(strict_args) is False

    custom_args = daemon_entrypoint.build_parser().parse_args(
        ["--external-port", "28765"]
    )
    assert daemon_entrypoint._should_fallback_external_port(custom_args) is False

    monkeypatch.setenv("WATCHER_RUNTIME_EXTERNAL_PORT", "8765")
    env_locked_args = daemon_entrypoint.build_parser().parse_args([])
    assert daemon_entrypoint._should_fallback_external_port(env_locked_args) is False


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS permits overlapping TCP listeners")
def test_wildcard_listener_skips_port_occupied_on_one_interface() -> None:
    async def scenario() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            other.bind(("127.0.0.1", 0))
            other.listen()
            occupied = other.getsockname()[1]
            server = ExternalWebSocketServer(
                host="0.0.0.0", port=occupied, fallback_ports=(0,)
            )
            await server.start()
            try:
                assert server.bound_port != occupied
                other.settimeout(1)
                with socket.create_connection(("127.0.0.1", occupied), timeout=1) as client:
                    connection, address = other.accept()
                    with connection:
                        assert address == client.getsockname()
            finally:
                await server.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("platform", "expected_reuse"),
    [("darwin", False), ("win32", None), ("linux", None)],
)
def test_external_listener_reuse_policy(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected_reuse: bool | None
) -> None:
    from watcherobot.runtime.daemon.connections import websocket_server as ws_mod

    # Exercise all three platform policies even on Linux CI.
    monkeypatch.setattr(ws_mod, "sys", SimpleNamespace(platform=platform), raising=False)
    serve = AsyncMock(side_effect=RuntimeError("stop before binding"))
    monkeypatch.setattr(ws_mod, "serve", serve)
    server = ExternalWebSocketServer(host="0.0.0.0", port=8765)
    with pytest.raises(RuntimeError, match="stop before binding"):
        asyncio.run(server.start())
    assert serve.await_args.kwargs.get("reuse_address") is expected_reuse


def test_find_psutil_port_owner_falls_back_to_process_iter_on_access_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psutil
    from watcherobot.runtime.daemon import port_diagnostics

    monkeypatch.setattr(
        psutil, "net_connections", Mock(side_effect=psutil.AccessDenied(0))
    )

    denied_proc = Mock(spec=["pid", "net_connections"])
    denied_proc.pid = 11
    denied_proc.net_connections.side_effect = psutil.AccessDenied(11)

    tcp_proc = Mock(spec=["pid", "net_connections"])
    tcp_proc.pid = 222
    tcp_proc.net_connections.return_value = [
        SimpleNamespace(
            status=psutil.CONN_LISTEN, laddr=SimpleNamespace(port=8765)
        )
    ]

    udp_proc = Mock(spec=["pid", "connections"])
    udp_proc.pid = 333
    udp_proc.connections.return_value = [
        SimpleNamespace(status="NONE", laddr=SimpleNamespace(port=37021))
    ]

    monkeypatch.setattr(
        psutil, "process_iter", lambda: [denied_proc, tcp_proc, udp_proc]
    )
    monkeypatch.setattr(
        port_diagnostics,
        "_process_name_for_pid",
        lambda pid: {222: "watcher-app", 333: "pairing-app"}.get(pid),
    )

    assert port_diagnostics._find_psutil_port_owner(8765, "tcp") == (
        222,
        "watcher-app",
    )
    assert port_diagnostics._find_psutil_port_owner(37021, "udp") == (
        333,
        "pairing-app",
    )


def test_diagnose_port_conflict_identifies_real_local_listener_on_host() -> None:
    import os
    from watcherobot.runtime.daemon.port_diagnostics import diagnose_port_conflict

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        info = diagnose_port_conflict(
            port,
            protocol="tcp",
            service="external_ws",
            exc=OSError(errno.EADDRINUSE, "Address already in use"),
        )

    assert info.owner_source == "process"
    assert info.owner_pid == os.getpid()
    assert info.owner_name is not None
