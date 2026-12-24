from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from watcherobot.runtime import process_shutdown


@pytest.mark.parametrize(
    "connection_api", ["connections", "net_connections"]
)
@pytest.mark.parametrize(
    "status,port,accepted",
    [("LISTEN", 8767, True), ("LISTEN", 9999, False), ("ESTABLISHED", 8767, False)],
)
def test_capture_runtime_supports_psutil_connection_apis(
    monkeypatch, connection_api, status, port, accepted
):
    # A strict spec prevents Mock from inventing APIs missing in psutil 5.9.
    process = Mock(spec=["cmdline", "exe", "children", "parent", connection_api])
    process.cmdline.return_value = ["python", "-m", "watcherobot.runtime.daemon"]
    process.exe.return_value = "/bin/python"
    child = Mock()
    process.children.return_value = [child]
    process.parent.return_value = None
    inspect = getattr(process, connection_api)
    inspect.return_value = [
        SimpleNamespace(status=status, laddr=SimpleNamespace(port=port))
    ]
    monkeypatch.setattr(process_shutdown.psutil, "Process", lambda pid: process)

    if accepted:
        assert process_shutdown.capture_runtime(123, 8767) == [child, process]
        process.children.assert_called_once_with(recursive=True)
    else:
        with pytest.raises(RuntimeError, match="listener"):
            process_shutdown.capture_runtime(123, 8767)
        process.children.assert_not_called()
    inspect.assert_called_once_with(kind="tcp")


def test_capture_runtime_prefers_modern_api_and_propagates_access_denied(monkeypatch):
    process = Mock(spec=["cmdline", "exe", "net_connections", "connections"])
    process.cmdline.return_value = ["python", "-m", "watcherobot.runtime.daemon"]
    process.exe.return_value = "/bin/python"
    process.net_connections.side_effect = process_shutdown.psutil.AccessDenied(123)
    monkeypatch.setattr(process_shutdown.psutil, "Process", lambda pid: process)

    with pytest.raises(process_shutdown.psutil.AccessDenied):
        process_shutdown.capture_runtime(123, 8767)
    process.net_connections.assert_called_once_with(kind="tcp")
    process.connections.assert_not_called()


def test_unrelated_listener_is_never_selected(monkeypatch):
    process = Mock()
    process.cmdline.return_value = ["python", "unrelated.py"]
    process.exe.return_value = "/bin/python"
    process.net_connections.return_value = [
        SimpleNamespace(status="LISTEN", laddr=SimpleNamespace(port=8767))
    ]
    monkeypatch.setattr(process_shutdown.psutil, "Process", lambda pid: process)
    with pytest.raises(RuntimeError, match="identity"):
        process_shutdown.capture_runtime(123, 8767)
    process.terminate.assert_not_called()


def test_runtime_must_own_control_listener(monkeypatch):
    process = Mock()
    process.cmdline.return_value = ["python", "-m", "watcherobot.runtime.daemon"]
    process.exe.return_value = "/bin/python"
    process.net_connections.return_value = []
    monkeypatch.setattr(process_shutdown.psutil, "Process", lambda pid: process)
    with pytest.raises(RuntimeError, match="listener"):
        process_shutdown.capture_runtime(123, 8767)


def test_hung_verified_process_is_killed_and_waited(monkeypatch):
    process = Mock()
    wait = Mock(side_effect=[([], [process]), ([process], [])])
    monkeypatch.setattr(process_shutdown.psutil, "wait_procs", wait)
    process_shutdown.force_stop([process])
    process.terminate.assert_called_once()
    process.kill.assert_called_once()
    assert wait.call_count == 2


def test_isolated_launcher_cannot_migrate_default_runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("WATCHER_RUNTIME_INSTANCE_ROOT", str(tmp_path))
    inspect = Mock()
    monkeypatch.setattr(process_shutdown.psutil, "net_connections", inspect)
    assert process_shutdown.stop_legacy_listener() is False
    inspect.assert_not_called()


def test_legacy_migration_ignores_connections_without_local_address(monkeypatch):
    from watcherobot.runtime.daemon import instance

    monkeypatch.setattr(
        instance, "default_runtime_instance_root", instance.system_runtime_instance_root
    )
    monkeypatch.setenv("WATCHER_RUNTIME_CONTROL_PORT", "8767")
    monkeypatch.setattr(
        process_shutdown.psutil,
        "net_connections",
        lambda **kwargs: [SimpleNamespace(pid=123, status="LISTEN", laddr=())],
    )
    assert process_shutdown.stop_legacy_listener() is False


@pytest.mark.parametrize(
    "identity", [{"instance_group": "isolated"}, {"instance_id": "sha256:foreign"}]
)
def test_legacy_migration_rejects_other_instances(monkeypatch, identity):
    from watcherobot import cli
    from watcherobot.runtime.daemon import instance

    monkeypatch.setattr(
        instance, "default_runtime_instance_root", instance.system_runtime_instance_root
    )
    monkeypatch.setenv("WATCHER_RUNTIME_CONTROL_PORT", "8767")
    monkeypatch.setattr(
        process_shutdown.psutil,
        "net_connections",
        lambda **kwargs: [
            SimpleNamespace(pid=123, status="LISTEN", laddr=SimpleNamespace(port=8767))
        ],
    )
    monkeypatch.setattr(
        cli, "_request_json", lambda *args, **kwargs: {"runtime": identity}
    )
    capture = Mock()
    monkeypatch.setattr(process_shutdown, "capture_runtime", capture)
    with pytest.raises(RuntimeError, match="belongs to"):
        process_shutdown.stop_legacy_listener()
    capture.assert_not_called()


def test_legacy_migration_falls_back_to_per_process_scan_on_access_denied(
    monkeypatch,
):
    from watcherobot import cli
    from watcherobot.runtime.daemon import instance

    monkeypatch.setattr(
        instance, "default_runtime_instance_root", instance.system_runtime_instance_root
    )
    monkeypatch.setenv("WATCHER_RUNTIME_CONTROL_PORT", "8767")
    monkeypatch.setattr(
        process_shutdown.psutil,
        "net_connections",
        Mock(side_effect=process_shutdown.psutil.AccessDenied(0)),
    )

    denied_proc = Mock(spec=["pid", "net_connections"])
    denied_proc.pid = 10
    denied_proc.net_connections.side_effect = process_shutdown.psutil.AccessDenied(10)

    owner_proc = Mock(spec=["pid", "net_connections"])
    owner_proc.pid = 456
    owner_proc.net_connections.return_value = [
        SimpleNamespace(
            status=process_shutdown.psutil.CONN_LISTEN,
            laddr=SimpleNamespace(port=8767),
        )
    ]

    monkeypatch.setattr(
        process_shutdown.psutil, "process_iter", lambda: [denied_proc, owner_proc]
    )
    monkeypatch.setattr(cli, "_request_json", lambda *args, **kwargs: {})

    captured_runtime = Mock()
    captured_runtime.username.return_value = "tester"
    current_proc = Mock()
    current_proc.username.return_value = "tester"
    monkeypatch.setattr(process_shutdown.psutil, "Process", lambda: current_proc)
    capture = Mock(return_value=[captured_runtime])
    force_stop = Mock()
    monkeypatch.setattr(process_shutdown, "capture_runtime", capture)
    monkeypatch.setattr(process_shutdown, "force_stop", force_stop)

    assert process_shutdown.stop_legacy_listener() is True
    capture.assert_called_once_with(456, 8767)
    force_stop.assert_called_once_with([captured_runtime])


def test_legacy_migration_handles_real_socket_without_access_denied(monkeypatch):
    import os
    import socket
    from watcherobot import cli
    from watcherobot.runtime.daemon import instance

    monkeypatch.setattr(
        instance, "default_runtime_instance_root", instance.system_runtime_instance_root
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        monkeypatch.setenv("WATCHER_RUNTIME_CONTROL_PORT", str(port))
        monkeypatch.setattr(cli, "_request_json", lambda *args, **kwargs: {})
        captured = Mock()
        captured.username.return_value = process_shutdown.psutil.Process().username()
        capture = Mock(return_value=[captured])
        force_stop = Mock()
        monkeypatch.setattr(process_shutdown, "capture_runtime", capture)
        monkeypatch.setattr(process_shutdown, "force_stop", force_stop)

        assert process_shutdown.stop_legacy_listener() is True
        capture.assert_called_once_with(os.getpid(), port)
        force_stop.assert_called_once_with([captured])


def test_importing_cli_does_not_eagerly_load_dulwich():
    import subprocess
    import sys

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, watcherobot.cli; assert 'dulwich' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
