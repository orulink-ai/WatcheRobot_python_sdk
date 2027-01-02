from __future__ import annotations

import hashlib
import json
import platform
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import watcherobot.distribution.install as install_module
import watcherobot.runtime.repository as runtime_repository
from watcherobot.distribution.events import ErrorCode
from watcherobot.distribution.install import (
    ApplicationEnvironmentCommand,
    ApplicationEnvironmentOutput,
    ApplicationInstallError,
    SystemApplicationEnvironmentRunner,
    install_application,
    list_installed_applications,
    uninstall_application,
)
from watcherobot.distribution.ports import RepositoryRevision


SPACE_ID = "developer/WatcherRobot-com.example.demo"
COMMIT = "a" * 40


class FakeHub:
    def __init__(self, source: Path) -> None:
        self.source = source

    def download_repository_snapshot(
        self,
        *,
        repo_id: str,
        commit: str,
        target: Path,
    ) -> RepositoryRevision:
        assert repo_id == SPACE_ID
        assert commit == COMMIT
        for source in self.source.rglob("*"):
            relative = source.relative_to(self.source)
            destination = target / relative
            if source.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(source.read_bytes())
        return RepositoryRevision(
            commit=COMMIT,
            url=f"https://huggingface.co/spaces/{SPACE_ID}/tree/{COMMIT}",
        )


class FakeEnvironmentRunner:
    def __init__(self) -> None:
        self.commands: list[ApplicationEnvironmentCommand] = []

    def run(self, command: ApplicationEnvironmentCommand) -> ApplicationEnvironmentOutput:
        self.commands.append(command)
        if command.stage == "creating_environment":
            python = command.environment_root / (
                "Scripts/python.exe" if platform.system() == "Windows" else "bin/python"
            )
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_bytes(b"python")
        if command.stage == "listing_dependencies":
            return ApplicationEnvironmentOutput(
                stdout=json.dumps(
                    [
                        {"name": "watcherobot", "version": "0.1.1a3"},
                        {"name": "requests", "version": "2.32.0"},
                    ]
                ).encode()
            )
        if command.stage == "freezing_dependencies":
            return ApplicationEnvironmentOutput(
                stdout=b"watcherobot==0.1.1a3\nrequests==2.32.0\n"
            )
        return ApplicationEnvironmentOutput()


def test_cross_provider_install_requires_explicit_uninstall(tmp_path):
    source = tmp_path / "source"
    runtime = tmp_path / "runtime"
    _write_source(source)
    _write_runtime(runtime)
    kwargs = dict(repo_id=SPACE_ID, commit=COMMIT, store_root=tmp_path / "store",
                  runtime_root=runtime, hub=FakeHub(source), environment_runner=FakeEnvironmentRunner())
    install_application(provider="gitee", **kwargs)
    assert list_installed_applications(tmp_path / "store")[0].provider == "gitee"
    with pytest.raises(ApplicationInstallError, match="different source"):
        install_application(provider="huggingface", **kwargs)
    assert list_installed_applications(tmp_path / "store")[0].provider == "gitee"


def test_runtime_publication_retries_one_transient_filesystem_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "published-source"
    _write_source(source)
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    real_copy_bundle = runtime_repository._copy_bundle
    runtime_copy_attempts = 0

    def flaky_copy_bundle(source_root: Path, destination: Path) -> None:
        nonlocal runtime_copy_attempts
        runtime_copy_attempts += 1
        if runtime_copy_attempts == 1:
            raise OSError("temporary Windows file lock")
        real_copy_bundle(source_root, destination)

    monkeypatch.setattr(runtime_repository, "_copy_bundle", flaky_copy_bundle)
    monkeypatch.setattr(install_module.time, "sleep", lambda _: None)

    installed = install_application(provider="huggingface",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=tmp_path / "application-store",
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=FakeEnvironmentRunner(),
    )

    assert installed.application_id == "com.example.demo"
    assert runtime_copy_attempts == 2


def test_install_allows_an_application_for_another_host_platform(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "published-source"
    _write_source(source, supported_host_platforms=["windows"])
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    # The former host-platform gate consulted this symbol. Installation must
    # remain possible after Desktop has shown and received confirmation for
    # this mismatch.
    monkeypatch.setattr(
        install_module,
        "current_host_platform",
        lambda: "macos",
        raising=False,
    )

    installed = install_application(provider="huggingface",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=tmp_path / "application-store",
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=FakeEnvironmentRunner(),
    )

    assert installed.application_id == "com.example.demo"


def test_environment_runner_retries_one_transient_nonzero_exit(
    tmp_path: Path,
    monkeypatch,
) -> None:
    attempts = 0

    def flaky_run(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        return SimpleNamespace(
            returncode=1 if attempts == 1 else 0,
            stdout=b"",
            stderr=b"temporary file lock" if attempts == 1 else b"",
        )

    monkeypatch.setattr(install_module.subprocess, "run", flaky_run)
    monkeypatch.setattr(install_module.time, "sleep", lambda _: None)
    command = ApplicationEnvironmentCommand(
        stage="installing_dependencies",
        executable=tmp_path / "uv.exe",
        arguments=("pip", "install"),
        current_dir=tmp_path,
        environment_root=tmp_path / ".venv",
    )

    output = SystemApplicationEnvironmentRunner().run(command)

    assert output == ApplicationEnvironmentOutput()
    assert attempts == 2


def test_environment_runner_keeps_bytecode_cache_out_of_locked_runtime(
    tmp_path: Path,
    monkeypatch,
) -> None:
    captured_environment = None

    def capture_run(*args, **kwargs):
        nonlocal captured_environment
        captured_environment = kwargs["env"]
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(install_module.subprocess, "run", capture_run)
    environment_root = tmp_path / "application" / ".venv"
    command = ApplicationEnvironmentCommand(
        stage="creating_environment",
        executable=tmp_path / "runtime" / "uv.exe",
        arguments=("venv",),
        current_dir=tmp_path,
        environment_root=environment_root,
    )

    SystemApplicationEnvironmentRunner().run(command)

    assert captured_environment is not None
    assert captured_environment["PYTHONDONTWRITEBYTECODE"] == "1"
    pycache_root = Path(captured_environment["PYTHONPYCACHEPREFIX"])
    assert pycache_root.name.startswith("watcher-application-pycache-")
    assert environment_root not in pycache_root.parents
    assert not pycache_root.exists()


def test_legacy_runtime_is_preserved_when_publishing_new_runtime(tmp_path: Path) -> None:
    source = tmp_path / "published-source"
    _write_source(source)
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    store_root = tmp_path / "application-store"
    stale_runtime = store_root / "runtime"
    stale_runtime.mkdir(parents=True)
    stale_runtime.joinpath("invalid.txt").write_text("stale", encoding="utf-8")

    installed = install_application(provider="huggingface",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=store_root,
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=FakeEnvironmentRunner(),
    )

    archived_runtimes = list(store_root.joinpath("trash").glob("*-runtime"))
    assert installed.application_id == "com.example.demo"
    assert list(store_root.glob("runtimes/*/runtime.json"))
    assert len(archived_runtimes) == 0
    assert stale_runtime.joinpath("invalid.txt").read_text(encoding="utf-8") == "stale"


@pytest.mark.parametrize(
    ("damage", "expected_code", "expected_message"),
    [
        (
            lambda root: root.joinpath("runtime.json").unlink(),
            ErrorCode.RUNTIME_RESOURCES_MISSING,
            "Application Runtime resources are missing",
        ),
        (
            lambda root: root.joinpath("runtime.json").write_text("not-json", encoding="utf-8"),
            ErrorCode.RUNTIME_MANIFEST_INVALID,
            "Application Runtime manifest is invalid",
        ),
        (
            lambda root: root.joinpath("uv.exe" if platform.system() == "Windows" else "uv").unlink(),
            ErrorCode.RUNTIME_RESOURCES_MISSING,
            "Application Runtime resources are missing",
        ),
        (
            lambda root: root.joinpath(
                "python/python.exe" if platform.system() == "Windows" else "python/bin/python"
            ).write_bytes(b"modified-python"),
            ErrorCode.RUNTIME_PYTHON_INTEGRITY_FAILED,
            "Application Runtime Python integrity verification failed",
        ),
        (
            lambda root: root.joinpath(
                "uv.exe" if platform.system() == "Windows" else "uv"
            ).write_bytes(b"modified-uv"),
            ErrorCode.RUNTIME_UV_INTEGRITY_FAILED,
            "Application Runtime uv integrity verification failed",
        ),
        (
            lambda root: root.joinpath(
                "wheels/watcherobot-0.1.1a3-py3-none-any.whl"
            ).write_bytes(b"modified-wheel"),
            ErrorCode.RUNTIME_SDK_WHEEL_INTEGRITY_FAILED,
            "Application Runtime SDK wheel integrity verification failed",
        ),
    ],
)
def test_source_runtime_failures_have_stable_sanitized_errors(
    tmp_path: Path,
    damage,
    expected_code: ErrorCode,
    expected_message: str,
) -> None:
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    damage(runtime)

    with pytest.raises(ApplicationInstallError) as captured:
        install_module._load_runtime(runtime)

    assert captured.value.code is expected_code
    assert str(captured.value) == expected_message
    assert str(tmp_path) not in str(captured.value)


def test_runtime_root_resolution_failure_is_sanitized(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    original_resolve = Path.resolve

    def fail_runtime_root(path: Path, *args, **kwargs):
        if path == runtime:
            raise RuntimeError(f"symlink loop at {tmp_path}")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fail_runtime_root)

    with pytest.raises(ApplicationInstallError) as captured:
        install_module._load_runtime(runtime)

    assert captured.value.code is ErrorCode.RUNTIME_RESOURCES_MISSING
    assert str(captured.value) == "Application Runtime resources are missing"
    assert str(tmp_path) not in str(captured.value)


def test_runtime_manifest_path_resolution_failure_is_sanitized(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    monkeypatch.setattr(
        install_module,
        "_manifest_path",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError(f"symlink loop at {tmp_path}")
        ),
    )

    with pytest.raises(ApplicationInstallError) as captured:
        install_module._load_runtime(runtime)

    assert captured.value.code is ErrorCode.RUNTIME_MANIFEST_INVALID
    assert str(captured.value) == "Application Runtime manifest is invalid"
    assert str(tmp_path) not in str(captured.value)


def test_install_list_and_uninstall_keep_one_application_root(tmp_path: Path) -> None:
    source = tmp_path / "published-source"
    _write_source(source)
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    store_root = tmp_path / "application-store"
    runner = FakeEnvironmentRunner()

    installed = install_application(provider="huggingface",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=store_root,
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=runner,
    )

    assert installed.application_id == "com.example.demo"
    assert installed.application_root == store_root / "apps/com.example.demo"
    assert installed.application_root.joinpath("source/app.py").is_file()
    assert installed.application_root.joinpath(".venv").is_dir()
    if platform.system() == "Windows":
        bootstrap = installed.application_root / ".venv/Lib/site-packages/_w.pth"
        assert bootstrap.is_file()
        assert str(store_root) not in bootstrap.read_text()
    record = json.loads(installed.application_root.joinpath("install.json").read_text())
    assert record["source"]["repo_id"] == SPACE_ID
    assert record["source"]["commit"] == COMMIT
    assert record["runtime"]["watcherobot_version"] == "0.1.1a3"
    assert [command.stage for command in runner.commands] == [
        "creating_environment",
        "installing_dependencies",
        "checking_dependencies",
        "compiling_entrypoint",
        "importing_watcherobot",
        "listing_dependencies",
        "freezing_dependencies",
    ]
    compile_command = next(
        command for command in runner.commands if command.stage == "compiling_entrypoint"
    )
    assert compile_command.arguments[-1] == str(
        compile_command.environment_root / ".watcher" / "app.pyc"
    )

    applications = list_installed_applications(store_root)

    assert [(item.application_id, item.status) for item in applications] == [
        ("com.example.demo", "installed")
    ]
    assert applications[0].to_dict()["launcher"] == {
        "kind": "python",
        "executable": str(
            installed.application_root
            / ".venv"
            / (
                "Scripts/python.exe"
                if platform.system() == "Windows"
                else "bin/python"
            )
        ),
    }
    assert applications[0].to_dict()["application_directory"] == str(
        installed.application_root / "source"
    )

    removed = uninstall_application(store_root=store_root, application_id="com.example.demo")

    assert not installed.application_root.exists()
    assert not removed.trash_root.exists()
    assert list_installed_applications(store_root) == ()


def test_schema_three_installs_only_exact_lock_pins(tmp_path: Path) -> None:
    source = tmp_path / "published-source"
    _write_source_v3(source)
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    runner = FakeEnvironmentRunner()

    install_application(
        provider="huggingface",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=tmp_path / "application-store",
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=runner,
    )

    command = next(
        item for item in runner.commands if item.stage == "installing_dependencies"
    )
    assert "--no-deps" in command.arguments
    assert "watcherobot==0.1.1a3" in command.arguments
    assert "requests==2.32.0" in command.arguments
    assert "watcherobot>=0.1.0a4,<0.2" not in command.arguments
    assert "requests>=2.32,<3" not in command.arguments
    assert str(runtime / "wheels/watcherobot-0.1.1a3-py3-none-any.whl") not in command.arguments


def _write_source(
    root: Path,
    *,
    supported_host_platforms: list[str] | None = None,
) -> None:
    root.mkdir(parents=True)
    root.joinpath("app.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": "com.example.demo",
                "name": "Demo",
                "version": "1.0.0",
                "requires_watcherobot": ">=0.1.0a4,<0.2",
                "dependencies": ["requests>=2.32,<3"],
                "supported_host_platforms": supported_host_platforms
                or ["windows", "macos"],
            }
        ),
        encoding="utf-8",
    )
    root.joinpath("app.py").write_text("print('demo')\n", encoding="utf-8")


def _write_source_v3(root: Path) -> None:
    root.mkdir(parents=True)
    root.joinpath("app.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "id": "com.example.demo",
                "name": "Demo",
                "version": "1.0.0",
                "requires_sdk": ">=0.1.0a4,<0.2",
                "requires_daemon": {"application_protocol": ">=1,<2"},
                "dependencies": ["requests>=2.32,<3"],
                "supported_host_platforms": ["windows", "macos"],
            }
        ),
        encoding="utf-8",
    )
    root.joinpath("app.lock.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "dependencies": [
                    "watcherobot==0.1.1a3",
                    "requests==2.32.0",
                ],
            }
        ),
        encoding="utf-8",
    )
    root.joinpath("app.py").write_text("print('demo')\n", encoding="utf-8")


def _write_runtime(root: Path) -> None:
    python = root / ("python/python.exe" if platform.system() == "Windows" else "python/bin/python")
    uv = root / ("uv.exe" if platform.system() == "Windows" else "uv")
    wheel = root / "wheels/watcherobot-0.1.1a3-py3-none-any.whl"
    python.parent.mkdir(parents=True)
    wheel.parent.mkdir(parents=True)
    python.write_bytes(b"python")
    uv.write_bytes(b"uv")
    wheel.write_bytes(b"wheel")
    runtime = {
        "schema_version": 1,
        "runtime_id": f"{_platform_name()}-python-3.12.13-watcherobot-0.1.1a3",
        "platform": _platform_name(),
        "python": {
            "implementation": "cpython",
            "version": "3.12.13",
            "source_url": "https://example.com/python",
            "source_sha256": "0" * 64,
            "root": "python",
            "executable": python.relative_to(root).as_posix(),
            "tree_sha256": _tree_sha256(root / "python"),
        },
        "uv": {
            "version": "0.11.16",
            "source_url": "https://example.com/uv",
            "source_sha256": "1" * 64,
            "executable": uv.relative_to(root).as_posix(),
            "sha256": _sha256(uv),
        },
        "watcherobot": {
            "version": "0.1.1a3",
            "sdk_commit": "2" * 40,
            "wheel": wheel.relative_to(root).as_posix(),
            "sha256": _sha256(wheel),
        },
    }
    root.joinpath("runtime.json").write_text(json.dumps(runtime), encoding="utf-8")


def _platform_name() -> str:
    if platform.system() == "Windows":
        return "win32-x64"
    if platform.system() == "Darwin":
        return "darwin-arm64"
    return "linux-x64"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_sha256(root: Path) -> str:
    digest = hashlib.sha256(b"watcher-application-runtime-tree-sha256-v1\0")
    for path in sorted(root.rglob("*"), key=lambda value: value.as_posix()):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix().encode()
        payload = path.read_bytes()
        digest.update(len(relative).to_bytes(8, "little"))
        digest.update(relative)
        digest.update(len(payload).to_bytes(8, "little"))
        digest.update(payload)
    return digest.hexdigest()


def test_runtime_tree_hash_ignores_regenerable_python_bytecode(tmp_path: Path) -> None:
    runtime_python = tmp_path / "python"
    package = runtime_python / "Lib" / "example"
    cache = package / "__pycache__"
    cache.mkdir(parents=True)
    package.joinpath("module.py").write_text("VALUE = 1\n", encoding="utf-8")
    clean_hash = install_module._runtime_tree_sha256(runtime_python)

    package.joinpath("module.pyc").write_bytes(b"legacy-bytecode")
    package.joinpath("module.pyo").write_bytes(b"optimized-bytecode")
    cache.joinpath("module.cpython-312.pyc").write_bytes(b"bytecode")

    assert install_module._runtime_tree_sha256(runtime_python) == clean_hash
    cache.joinpath("owned.txt").write_text("unexpected", encoding="utf-8")
    assert install_module._runtime_tree_sha256(runtime_python) != clean_hash


def test_install_transaction_uses_short_id_and_reserves_directory(tmp_path):
    paths = install_module._open_store(tmp_path / "store")
    transaction_id, transaction = install_module._create_install_transaction(paths)
    assert len(transaction_id) == 8
    assert all(c in "0123456789abcdef" for c in transaction_id)
    assert transaction == paths.staging / transaction_id
    assert transaction.is_dir()


def test_install_transaction_collision_keeps_staging_and_rollback_data(
    tmp_path, monkeypatch
):
    paths = install_module._open_store(tmp_path / "store")
    ids = ["a" * 8, "b" * 8, "c" * 8, "d" * 8]
    protected = [
        paths.staging / ids[0],
        paths.trash / ids[1],
        paths.trash / (ids[2] + "-previous"),
    ]
    for directory in protected:
        directory.mkdir()
        (directory / "keep").write_text("original")
    choices = iter(ids)
    monkeypatch.setattr(
        install_module.secrets, "token_hex", lambda count: next(choices)
    )
    selected, transaction = install_module._create_install_transaction(paths)
    assert selected == ids[-1]
    assert transaction.is_dir()
    for directory in protected:
        assert (directory / "keep").read_text() == "original"


def test_install_transaction_collision_limit_preserves_existing_files(
    tmp_path, monkeypatch
):
    paths = install_module._open_store(tmp_path / "store")
    existing = paths.staging / ("a" * 8)
    existing.mkdir()
    (existing / "keep").write_text("original")
    monkeypatch.setattr(install_module.secrets, "token_hex", lambda count: "a" * 8)
    with pytest.raises(ApplicationInstallError) as error:
        install_module._create_install_transaction(paths)
    assert error.value.code is ErrorCode.INTERNAL_ERROR
    assert (existing / "keep").read_text() == "original"
    assert list(paths.staging.iterdir()) == [existing]


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows environment startup")
def test_managed_environment_bootstrap_normalizes_long_paths_without_fixed_locations(
    tmp_path,
):
    import ntpath
    from types import SimpleNamespace

    environment = tmp_path / "managed-env"
    install_module._prepare_windows_environment(environment)
    bootstrap = environment / "Lib/site-packages/_w.pth"
    paths = [r"C:\deep\Lib", r"\\server\share\Lib", r"\\?\C:\already", "relative", ""]
    fake_sys = SimpleNamespace(path=list(paths))
    fake_os = SimpleNamespace(path=ntpath)

    def importer(name, *args, **kwargs):
        return {"os": fake_os, "sys": fake_sys}[name]

    exec(bootstrap.read_text(), {"__builtins__": {"__import__": importer}})
    assert fake_sys.path == [
        r"\\?\C:\deep\Lib",
        r"\\?\UNC\server\share\Lib",
        r"\\?\C:\already",
        "relative",
        "",
    ]
    assert str(tmp_path) not in bootstrap.read_text()


def test_uninstall_deletes_files_and_reports_measured_items(tmp_path):
    from types import SimpleNamespace
    paths = install_module._open_store(tmp_path / "store")
    app = paths.app("com.example.demo")
    (app / "source").mkdir(parents=True)
    (app / "source/app.py").write_text("pass")
    (app / "install.json").write_text("{}")
    events = []
    result = uninstall_application(store_root=paths.root, application_id="com.example.demo",
                                   events=SimpleNamespace(emit=events.append))
    assert not app.exists()
    assert not result.trash_root.exists()
    counts = [e.data["completed_items"] for e in events if "completed_items" in e.data]
    assert counts == sorted(counts)
    assert counts[0] == 0 and counts[-1] == 4
    assert events[-1].data["total_items"] == 4


def test_uninstall_failure_restores_remaining_root_and_reports_failure(tmp_path, monkeypatch):
    paths = install_module._open_store(tmp_path / "store")
    app = paths.app("com.example.demo")
    app.mkdir()
    (app / "keep").write_text("retained")
    original = Path.unlink
    def fail(path, *args, **kwargs):
        if path.name == "keep":
            raise PermissionError("locked")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", fail)
    with pytest.raises(ApplicationInstallError):
        uninstall_application(store_root=paths.root, application_id="com.example.demo")
    assert (app / "keep").read_text() == "retained"


def test_install_progress_reports_completed_checkpoints_after_success(tmp_path):
    from types import SimpleNamespace
    source = tmp_path / "source"
    _write_source(source)
    runtime = tmp_path / "runtime"
    _write_runtime(runtime)
    events = []
    install_application(provider="huggingface", repo_id=SPACE_ID, commit=COMMIT,
                        store_root=tmp_path / "store", runtime_root=runtime,
                        hub=FakeHub(source), environment_runner=FakeEnvironmentRunner(),
                        events=SimpleNamespace(emit=events.append))
    checkpoints = [e.data["completed_steps"] for e in events if "completed_steps" in e.data]
    assert checkpoints == sorted(checkpoints)
    assert checkpoints[0] == 0 and checkpoints[-1] == 12
    assert events[-1].stage == "installation_complete"
    assert events[-1].data["total_steps"] == 12


def test_runtime_verification_reports_bytes_without_changing_digest(tmp_path):
    runtime = tmp_path / "python"
    runtime.mkdir()
    (runtime / "a.py").write_bytes(b"abc")
    (runtime / "b.dll").write_bytes(b"12345")
    expected = install_module._runtime_tree_sha256(runtime)
    reports = []
    actual = install_module._runtime_tree_sha256(runtime, on_progress=lambda done, total: reports.append((done, total)))
    assert actual == expected
    assert reports[0] == (0, 8)
    assert reports[-1] == (8, 8)
    assert [done for done, _ in reports] == sorted(done for done, _ in reports)


def test_install_isolates_uv_cache_inside_store_root(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    _write_source(source)
    runtime = tmp_path / "runtime"
    _write_runtime(runtime)
    store_root = tmp_path / "application-store"
    runner = FakeEnvironmentRunner()

    install_application(
        provider="huggingface",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=store_root,
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=runner,
    )

    expected_cache = str(store_root.resolve() / "cache" / "uv")
    creating = next(cmd for cmd in runner.commands if cmd.stage == "creating_environment")
    assert dict(creating.environment).get("UV_CACHE_DIR") == expected_cache

    captured_env: dict[str, str] = {}

    def fake_run(args, *, cwd, env, stdin, capture_output, check, timeout):
        captured_env.update(env)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "host-locked-uv-cache"))
    monkeypatch.setattr(install_module.subprocess, "run", fake_run)
    sys_runner = SystemApplicationEnvironmentRunner()
    sys_runner.run(
        ApplicationEnvironmentCommand(
            stage="creating_environment",
            executable=tmp_path / "uv",
            arguments=("venv",),
            current_dir=tmp_path,
            environment_root=tmp_path / ".venv",
            environment=(("UV_CACHE_DIR", expected_cache),),
        )
    )
    assert captured_env["UV_CACHE_DIR"] == expected_cache
    assert Path(expected_cache).is_dir()

    captured_default: dict[str, str] = {}

    def fake_run_default(args, *, cwd, env, stdin, capture_output, check, timeout):
        captured_default.update(env)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(install_module.subprocess, "run", fake_run_default)
    sys_runner.run(
        ApplicationEnvironmentCommand(
            stage="creating_environment",
            executable=tmp_path / "uv",
            arguments=("venv",),
            current_dir=tmp_path,
            environment_root=tmp_path / ".venv",
        )
    )
    assert captured_default.get("UV_CACHE_DIR") != str(tmp_path / "host-locked-uv-cache")
    assert captured_default.get("UV_CACHE_DIR")


def test_prepare_runtime_verifies_published_tree_once_and_rejects_mid_publish_tampering(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "published-source"
    _write_source(source)
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    original_tree_hash = install_module._runtime_tree_sha256
    tree_hash_calls: list[Path] = []

    def tracking_tree_hash(root: Path, **kwargs) -> str:
        tree_hash_calls.append(root)
        return original_tree_hash(root, **kwargs)

    monkeypatch.setattr(install_module, "_runtime_tree_sha256", tracking_tree_hash)

    store_root = tmp_path / "application-store"
    installed = install_application(
        provider="huggingface",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=store_root,
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=FakeEnvironmentRunner(),
    )

    assert installed.application_id == "com.example.demo"
    # _prepare_runtime verifies the published immutable directory exactly once (no double hash, no TOCTOU).
    assert len(tree_hash_calls) == 1
    normalized_checked = Path(str(tree_hash_calls[0].resolve()).removeprefix("\\\\?\\"))
    assert (store_root / "runtimes").resolve() in normalized_checked.parents

    # Tampering with source right before publication must still be rejected by published verification.
    real_prepare = runtime_repository.prepare_bundle

    def tampering_prepare(src: Path, repo: Path | None = None) -> Path:
        uv_file = src / ("uv.exe" if platform.system() == "Windows" else "uv")
        uv_file.write_bytes(b"tampered-after-manifest-parse")
        return real_prepare(src, repo)

    monkeypatch.setattr(runtime_repository, "prepare_bundle", tampering_prepare)
    with pytest.raises(ApplicationInstallError) as exc_info:
        install_application(
            provider="huggingface",
            repo_id=SPACE_ID,
            commit=COMMIT,
            store_root=tmp_path / "application-store-tampered",
            runtime_root=runtime,
            hub=FakeHub(source),
            environment_runner=FakeEnvironmentRunner(),
        )
    assert exc_info.value.code is ErrorCode.RUNTIME_UV_INTEGRITY_FAILED


def test_gitee_provider_uses_cn_mirror_with_official_pypi_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("WATCHER_PIP_INDEX_URL", raising=False)
    source = tmp_path / "published-source"
    _write_source(source)
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)
    runner = FakeEnvironmentRunner()

    install_application(
        provider="gitee",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=tmp_path / "application-store-cn",
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=runner,
    )

    install_cmd = next(
        cmd for cmd in runner.commands if cmd.stage == "installing_dependencies"
    )
    assert "--default-index" in install_cmd.arguments
    idx = install_cmd.arguments.index("--default-index")
    assert install_cmd.arguments[idx + 1] == install_module.CN_PYPI_MIRROR_INDEX_URL
    assert len(install_cmd.fallback_arguments) == 1
    assert "--default-index" not in install_cmd.fallback_arguments[0]

    # Global provider keeps official PyPI directly without CN mirror.
    global_runner = FakeEnvironmentRunner()
    install_application(
        provider="huggingface",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=tmp_path / "application-store-global",
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=global_runner,
    )
    global_cmd = next(
        cmd for cmd in global_runner.commands if cmd.stage == "installing_dependencies"
    )
    assert "--default-index" not in global_cmd.arguments
    assert global_cmd.fallback_arguments == ()


def test_environment_runner_switches_to_fallback_arguments_after_primary_failure(
    tmp_path: Path, monkeypatch
) -> None:
    invocations: list[list[str]] = []

    def fake_run(args, *a, **kwargs):
        invocations.append(list(args))
        return SimpleNamespace(
            returncode=1 if len(invocations) == 1 else 0,
            stdout=b"",
            stderr=b"mirror unavailable" if len(invocations) == 1 else b"",
        )

    monkeypatch.setattr(install_module.subprocess, "run", fake_run)
    monkeypatch.setattr(install_module.time, "sleep", lambda _: None)
    command = ApplicationEnvironmentCommand(
        stage="installing_dependencies",
        executable=tmp_path / "uv.exe",
        arguments=("--no-config", "pip", "install", "--default-index", "https://mirrors.aliyun.com/pypi/simple/", "requests"),
        current_dir=tmp_path,
        environment_root=tmp_path / ".venv",
        fallback_arguments=(("--no-config", "pip", "install", "requests"),),
    )

    output = SystemApplicationEnvironmentRunner().run(command)

    assert output == ApplicationEnvironmentOutput()
    assert len(invocations) == 2
    assert "--default-index" in invocations[0]
    assert "--default-index" not in invocations[1]


@pytest.mark.parametrize(
    "primary_outcome",
    [
        SimpleNamespace(returncode=1, stdout=b"", stderr=b"mirror error"),
        subprocess.TimeoutExpired(["uv"], 300),
        OSError("pipe failed"),
    ],
)
def test_environment_runner_events_path_falls_back_on_error_timeout_and_oserror(
    tmp_path: Path, monkeypatch, primary_outcome
) -> None:
    from watcherobot.distribution import dependency_progress

    invocations: list[list[str]] = []
    emitted: list[object] = []

    class Sink:
        def emit(self, event) -> None:
            emitted.append(event)

    def fake_run_dependency_install(args, *, cwd, env, events, max_output_bytes):
        invocations.append(list(args))
        if len(invocations) == 1:
            if isinstance(primary_outcome, BaseException):
                raise primary_outcome
            return primary_outcome
        return SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")

    monkeypatch.setattr(
        dependency_progress, "run_dependency_install", fake_run_dependency_install
    )
    monkeypatch.setattr(install_module.time, "sleep", lambda _: None)
    command = ApplicationEnvironmentCommand(
        stage="installing_dependencies",
        executable=tmp_path / "uv.exe",
        arguments=("--no-config", "pip", "install", "--default-index", "https://mirrors.aliyun.com/pypi/simple/", "requests"),
        current_dir=tmp_path,
        environment_root=tmp_path / ".venv",
        fallback_arguments=(("--no-config", "pip", "install", "requests"),),
    )

    output = SystemApplicationEnvironmentRunner(events=Sink()).run(command)

    assert output == ApplicationEnvironmentOutput(stdout=b"ok", stderr=b"")
    assert len(invocations) == 2
    assert "--default-index" in invocations[0]
    assert "--default-index" not in invocations[1]


def test_custom_pip_index_override_validates_https_without_credentials(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "published-source"
    _write_source(source)
    runtime = tmp_path / "runtime-source"
    _write_runtime(runtime)

    monkeypatch.setenv("WATCHER_PIP_INDEX_URL", "https://mirror.example.com/simple/")
    runner = FakeEnvironmentRunner()
    install_application(
        provider="huggingface",
        repo_id=SPACE_ID,
        commit=COMMIT,
        store_root=tmp_path / "store-custom",
        runtime_root=runtime,
        hub=FakeHub(source),
        environment_runner=runner,
    )
    cmd = next(c for c in runner.commands if c.stage == "installing_dependencies")
    idx = cmd.arguments.index("--default-index")
    assert cmd.arguments[idx + 1] == "https://mirror.example.com/simple/"
    assert len(cmd.fallback_arguments) == 1
    assert "--default-index" not in cmd.fallback_arguments[0]

    # Non-HTTPS, credential-bearing, query, fragment, or malformed IPv6 overrides must be ignored safely.
    for unsafe in (
        "http://insecure.example/simple/",
        "https://user:pass@mirror.example/simple/",
        "https://mirror.example/simple/?token=secret",
        "https://mirror.example/simple/#frag",
        "https://[::1/simple/",
    ):
        monkeypatch.setenv("WATCHER_PIP_INDEX_URL", unsafe)
        safe_runner = FakeEnvironmentRunner()
        install_application(
            provider="huggingface",
            repo_id=SPACE_ID,
            commit=COMMIT,
            store_root=tmp_path / f"store-unsafe-{abs(hash(unsafe))}",
            runtime_root=runtime,
            hub=FakeHub(source),
            environment_runner=safe_runner,
        )
        safe_cmd = next(c for c in safe_runner.commands if c.stage == "installing_dependencies")
        assert "--default-index" not in safe_cmd.arguments


def test_esptool_is_optional_maintenance_dependency_not_core_dependency() -> None:
    import sys

    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib

    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    core_deps = [dep.lower() for dep in data["project"]["dependencies"]]
    optional_deps = data["project"]["optional-dependencies"]
    maintenance_deps = [dep.lower() for dep in optional_deps.get("maintenance", [])]
    test_deps = [dep.lower() for dep in optional_deps.get("test", [])]

    assert not any(dep.startswith("esptool") for dep in core_deps)
    maintenance_esptool = [dep for dep in maintenance_deps if dep.startswith("esptool")]
    assert len(maintenance_esptool) == 1
    assert maintenance_esptool[0] in test_deps
