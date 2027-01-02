"""SDK-owned local installation of immutable Applications.

The Desktop supplies the locked Application Runtime bundle, but this module
owns every mutable App Store operation: Runtime publication, source delivery,
isolated environment creation, install records, inventory, and removal.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit

from watcherobot.runtime.cleanup import reference_lock, store_operation
from watcherobot.runtime.daemon.application.manifest import ApplicationManifestError, parse_application_manifest
from watcherobot.runtime.windows_paths import filesystem_path

from .download import (
    DownloadError,
    DownloadResult,
    download_application_snapshot,
)
from .events import DistributionEvent, ErrorCode, EventSink, ProgressEvent
from .ports import MarketplaceHubClient
from .providers import get_provider

_RUNTIME_MANIFEST = "runtime.json"
_RUNTIME_TREE_PREFIX = b"watcher-application-runtime-tree-sha256-v1\0"
_MAX_OUTPUT_BYTES = 1024 * 1024
_MAX_LOCAL_OPERATION_ATTEMPTS = 2
_LOCAL_OPERATION_RETRY_DELAY_SECONDS = 0.25
_APPLICATION_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_RUNTIME_SCHEMA_VERSION = 1
_TREE_HASH_CHUNK_BYTES = 1024 * 1024
_TREE_HASH_PARALLEL_THRESHOLD = 4
_TREE_HASH_PREFETCH_MAX_FILE_BYTES = 512 * 1024
_TREE_HASH_PREFETCH_BATCH_BYTES = 8 * 1024 * 1024
_TREE_HASH_PREFETCH_BATCH_FILES = 32
CN_PYPI_MIRROR_INDEX_URL = "https://mirrors.aliyun.com/pypi/simple/"


class ApplicationInstallError(RuntimeError):
    """A non-sensitive failure suitable for the distribution command boundary."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class ApplicationEnvironmentCommand:
    """One argument-array environment command, never interpreted by a shell."""

    stage: str
    executable: Path
    arguments: tuple[str, ...]
    current_dir: Path
    environment_root: Path
    environment: tuple[tuple[str, str], ...] = ()
    fallback_arguments: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class ApplicationEnvironmentOutput:
    stdout: bytes = b""
    stderr: bytes = b""


class ApplicationEnvironmentRunner(Protocol):
    """Run a bounded environment command."""

    def run(
        self,
        command: ApplicationEnvironmentCommand,
    ) -> ApplicationEnvironmentOutput: ...


class SystemApplicationEnvironmentRunner:
    """The production runner for the locked Python and uv Runtime resources."""

    def __init__(self, events: EventSink | None = None) -> None:
        self.events = events

    def run(
        self,
        command: ApplicationEnvironmentCommand,
    ) -> ApplicationEnvironmentOutput:
        environment = dict(os.environ)
        for name in (
            "PYTHONHOME",
            "PYTHONPATH",
            "UV_PROJECT_ENVIRONMENT",
            "UV_PYTHON",
            "UV_PYTHON_INSTALL_DIR",
            "VIRTUAL_ENV",
        ):
            environment.pop(name, None)
        with tempfile.TemporaryDirectory(
            prefix="watcher-application-pycache-"
        ) as pycache_directory:
            environment.update(
                {
                    "PYTHONIOENCODING": "utf-8",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONPYCACHEPREFIX": pycache_directory,
                    "PYTHONNOUSERSITE": "1",
                    "PYTHONUTF8": "1",
                    "UV_NO_SYSTEM_CONFIG": "1",
                    "UV_PYTHON_DOWNLOADS": "never",
                    "UV_PYTHON_PREFERENCE": "only-system",
                }
            )
            environment.update(dict(command.environment))
            # Parse only uv's plain, locale-independent summaries, never ANSI/TTY output.
            attempt_arguments: tuple[tuple[str, ...], ...] = (
                (command.arguments, *command.fallback_arguments)
                if command.fallback_arguments
                else tuple(command.arguments for _ in range(_MAX_LOCAL_OPERATION_ATTEMPTS))
            )
            total_attempts = len(attempt_arguments)
            for attempt, active_arguments in enumerate(attempt_arguments):
                try:
                    if command.stage == "installing_dependencies" and self.events is not None:
                        from .dependency_progress import run_dependency_install

                        completed = run_dependency_install(
                            [str(command.executable), "--color", "never", *active_arguments],
                            cwd=command.current_dir, env=environment, events=self.events,
                            max_output_bytes=_MAX_OUTPUT_BYTES,
                        )
                    else:
                        completed = subprocess.run(
                            [str(command.executable), *active_arguments],
                            cwd=command.current_dir,
                            env=environment,
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            check=False,
                            timeout=300,
                        )
                except (subprocess.TimeoutExpired, ValueError) as exc:
                    if attempt + 1 < total_attempts and command.fallback_arguments:
                        time.sleep(_LOCAL_OPERATION_RETRY_DELAY_SECONDS)
                        continue
                    raise ApplicationInstallError(
                        ErrorCode.INTERNAL_ERROR,
                        "Application environment command failed",
                    ) from exc
                except OSError as exc:
                    if attempt + 1 < total_attempts:
                        time.sleep(_LOCAL_OPERATION_RETRY_DELAY_SECONDS)
                        continue
                    raise ApplicationInstallError(
                        ErrorCode.INTERNAL_ERROR,
                        "Application environment command failed",
                    ) from exc
                if (
                    len(completed.stdout) > _MAX_OUTPUT_BYTES
                    or len(completed.stderr) > _MAX_OUTPUT_BYTES
                ):
                    raise ApplicationInstallError(
                        ErrorCode.INTERNAL_ERROR,
                        "Application environment command failed",
                    )
                if completed.returncode == 0:
                    return ApplicationEnvironmentOutput(
                        stdout=completed.stdout,
                        stderr=completed.stderr,
                    )
                if attempt + 1 < total_attempts:
                    time.sleep(_LOCAL_OPERATION_RETRY_DELAY_SECONDS)
                    continue
                raise ApplicationInstallError(
                    ErrorCode.INTERNAL_ERROR,
                    "Application environment command failed",
                )
        raise AssertionError("unreachable")


@dataclass(frozen=True)
class InstalledApplication:
    application_id: str
    name: str
    version: str
    status: str
    application_root: Path
    repo_id: str = ""
    provider: str = ""
    commit: str = ""
    requires_firmware: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "id": self.application_id,
            "name": self.name,
            "version": self.version,
            "status": self.status,
            "application_root": str(self.application_root),
            "application_directory": str(self.application_root / "source"),
            "launcher": {
                "kind": "python",
                "executable": str(_environment_python(self.application_root / ".venv")),
            },
            "repo_id": self.repo_id,
            "provider": self.provider,
            "commit": self.commit,
        }
        if self.requires_firmware is not None:
            result["requires_firmware"] = self.requires_firmware
        return result


@dataclass(frozen=True)
class ApplicationInstallResult:
    application_id: str
    name: str
    version: str
    application_root: Path
    source_url: str
    commit: str
    runtime_id: str
    replaced_existing: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.application_id,
            "name": self.name,
            "version": self.version,
            "application_root": str(self.application_root),
            "source_url": self.source_url,
            "commit": self.commit,
            "runtime_id": self.runtime_id,
            "replaced_existing": self.replaced_existing,
        }


@dataclass(frozen=True)
class ApplicationUninstallResult:
    application_id: str
    trash_root: Path

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.application_id,
            "trash_root": str(self.trash_root),
        }


@dataclass(frozen=True)
class _RuntimeResources:
    root: Path
    runtime_id: str
    python_executable: Path
    uv_executable: Path
    watcherobot_wheel: Path
    watcherobot_version: str
    watcherobot_sdk_commit: str


@dataclass(frozen=True)
class _StorePaths:
    root: Path

    @property
    def runtime(self) -> Path:
        return self.root / "runtime"

    @property
    def apps(self) -> Path:
        return self.root / "apps"

    @property
    def staging(self) -> Path:
        return self.root / "staging"

    @property
    def trash(self) -> Path:
        return self.root / "trash"

    def app(self, application_id: str) -> Path:
        _require_application_id(application_id)
        return self.apps / application_id


@store_operation
def install_application(
    *,
    provider: str,
    repo_id: str,
    commit: str,
    store_root: Path,
    runtime_root: Path,
    hub: MarketplaceHubClient,
    events: EventSink | None = None,
    environment_runner: ApplicationEnvironmentRunner | None = None,
) -> ApplicationInstallResult:
    """Install one immutable remote Application into a single managed root."""

    get_provider(provider)
    events = _InstallationEvents(events) if events is not None else None
    paths = _open_store(store_root)
    _cleanup_uninstall_residue(paths)
    _emit(events, "preparing_runtime", "Preparing locked Application Runtime")
    runtime = _prepare_runtime(paths, runtime_root, events=events)
    transaction_id, transaction = _create_install_transaction(paths)
    candidate = transaction / "candidate"
    source = candidate / "source"
    source.mkdir(parents=True, exist_ok=False)
    try:
        snapshot = download_application_snapshot(
            provider=provider,
            repo_id=repo_id,
            commit=commit,
            target=source,
            hub=hub,
            events=events,
            watcherobot_version=runtime.watcherobot_version,
        )
        application_id = snapshot.application.app_id
        _require_application_id(application_id)
        destination = paths.app(application_id)
        if destination.exists():
            existing = _read_installed_application(destination)
            if existing.provider != provider or existing.repo_id != repo_id:
                raise ApplicationInstallError(
                    ErrorCode.APP_CONTENT_FORBIDDEN,
                    "Application ID belongs to a different source; uninstall it before switching provider or publisher",
                )
        environment = candidate / ".venv"
        runner = environment_runner or SystemApplicationEnvironmentRunner(events=events)
        dependencies = snapshot.application.dependencies
        if snapshot.application.schema_version >= 3:
            from .dependency_lock import read_dependency_lock

            dependencies = read_dependency_lock(
                source,
                snapshot.application.requires_watcherobot,
                snapshot.application.dependencies,
            )
        resolved_dependencies = _create_environment(
            candidate=candidate,
            environment=environment,
            runtime=runtime,
            dependencies=dependencies,
            provider=provider,
            sdk_requirement=(snapshot.application.requires_watcherobot if snapshot.application.schema_version >= 3 else None),
            runner=runner,
            events=events,
        )
        _write_install_record(
            candidate=candidate,
            snapshot=snapshot,
            runtime=runtime,
            resolved_dependencies=resolved_dependencies,
        )
        _emit(events, "promoting_installation", "Publishing installed Application")
        destination = paths.app(application_id)
        replaced_existing = _promote_candidate(paths, transaction_id, candidate, destination)
        _remove_empty_directory(transaction)
        _emit(events, "installation_complete", "Application installation complete")
        return ApplicationInstallResult(
            application_id=application_id,
            name=snapshot.application.name,
            version=snapshot.application.version,
            application_root=destination,
            source_url=snapshot.source_url,
            commit=snapshot.commit,
            runtime_id=runtime.runtime_id,
            replaced_existing=replaced_existing,
        )
    except DownloadError as exc:
        _move_transaction_to_trash(paths, transaction_id, transaction)
        raise ApplicationInstallError(exc.code, str(exc)) from exc
    except ApplicationManifestError as exc:
        _move_transaction_to_trash(paths, transaction_id, transaction)
        try:
            code = ErrorCode(exc.code)
        except ValueError:
            code = ErrorCode.APP_MANIFEST_INVALID
        raise ApplicationInstallError(code, str(exc)) from exc
    except ApplicationInstallError:
        _move_transaction_to_trash(paths, transaction_id, transaction)
        raise
    except OSError as exc:
        _move_transaction_to_trash(paths, transaction_id, transaction)
        raise ApplicationInstallError(
            ErrorCode.INTERNAL_ERROR,
            "Application installation failed",
        ) from exc


def list_installed_applications(store_root: Path) -> tuple[InstalledApplication, ...]:
    """Return safe inventory records without starting or contacting the Daemon."""

    paths = _open_store(store_root)
    if not paths.apps.is_dir():
        return ()
    applications: list[InstalledApplication] = []
    for entry in sorted(paths.apps.iterdir(), key=lambda path: path.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            applications.append(_read_installed_application(entry))
        except ApplicationInstallError:
            applications.append(
                InstalledApplication(
                    application_id=entry.name,
                    name=entry.name,
                    version="",
                    status="broken",
                    application_root=entry,
                )
            )
    return tuple(applications)


@store_operation
def uninstall_application(
    *,
    store_root: Path,
    application_id: str,
    events: EventSink | None = None,
) -> ApplicationUninstallResult:
    """Remove the managed source/environment and verify physical removal."""

    paths = _open_store(store_root)
    _cleanup_uninstall_residue(paths)
    destination = paths.app(application_id)
    if (destination.is_symlink() or getattr(destination, "is_junction", lambda: False)()
            or not destination.is_dir()):
        raise ApplicationInstallError(
            ErrorCode.APP_CONTENT_FORBIDDEN,
            "Application is not installed",
        )
    trash_root = paths.trash / f"{uuid.uuid4().hex}-uninstall"
    try:
        os.replace(destination, trash_root)
        _delete_application_tree(trash_root, events)
        if destination.exists() or destination.is_symlink() or trash_root.exists():
            raise OSError("Application removal is incomplete")
    except OSError as exc:
        if trash_root.exists() and not destination.exists():
            try:
                os.replace(trash_root, destination)
            except OSError:
                pass
        raise ApplicationInstallError(
            ErrorCode.INTERNAL_ERROR,
            "Unable to remove installed Application",
        ) from exc
    return ApplicationUninstallResult(application_id=application_id, trash_root=trash_root)


def cleanup_uninstalled_applications(*, store_root: Path) -> dict[str, int]:
    """Retry disposable historical uninstall roots; never collect rollback roots."""
    with reference_lock():
        return _cleanup_uninstall_residue(_open_store(store_root))


def _cleanup_uninstall_residue(paths: _StorePaths) -> dict[str, int]:
    removed = failed = 0
    try:
        roots = sorted(paths.trash.iterdir())
    except OSError:
        return {"removed_count": 0, "failed_count": 1}
    for root in roots:
        if not re.fullmatch(r"[0-9a-f]{32}-uninstall", root.name):
            continue
        try:
            info = root.lstat()
            if (not stat.S_ISDIR(info.st_mode) or root.is_symlink()
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                continue
            _delete_application_tree(root, None)
            removed += 1
        except OSError:
            failed += 1
    return {"removed_count": removed, "failed_count": failed}


def _remove_owned_entry(path: Path, *, directory: bool, link: bool, windows: bool) -> None:
    remove = path.rmdir if directory else path.unlink
    try:
        remove()
    except PermissionError:
        # Do not chmod links/junctions: that could affect an external target.
        if not windows or link:
            raise
        path.chmod(path.lstat().st_mode | stat.S_IWRITE)
        remove()


def _delete_application_tree(root: Path, events: EventSink | None) -> None:
    root = filesystem_path(root)
    entries: list[tuple[Path, bool, bool]] = []
    def collect(path: Path) -> None:
        info = path.lstat()
        reparse = bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        directory = stat.S_ISDIR(info.st_mode)
        if directory and not reparse and not path.is_symlink():
            for child in path.iterdir():
                collect(child)
        entries.append((path, directory, reparse or stat.S_ISLNK(info.st_mode)))
    collect(root)
    total = len(entries)
    last_report = 0.0
    def report(completed: int) -> None:
        if events is not None:
            events.emit(ProgressEvent("uninstalling_application", "Removing Application files and environment",
                                      {"completed_items": completed, "total_items": total}))
    report(0)
    for completed, (path, directory, link) in enumerate(entries, 1):
        _remove_owned_entry(path, directory=directory, link=link, windows=os.name == "nt")
        now = time.monotonic()
        if completed == total or now - last_report >= 0.1:
            report(completed)
            last_report = now


_INSTALL_STAGES = (
    "preparing_runtime", "downloading_snapshot", "validating_snapshot", "delivering_snapshot",
    "creating_environment", "installing_dependencies", "checking_dependencies",
    "compiling_entrypoint", "importing_watcherobot", "listing_dependencies",
    "freezing_dependencies", "promoting_installation", "installation_complete",
)
_DEPENDENCY_STAGES = frozenset({
    "resolving_dependencies", "preparing_dependencies",
    "downloading_dependencies", "installing_dependency_files",
})


class _InstallationEvents:
    """Report completed checkpoints, not an estimate of remaining time."""
    def __init__(self, destination: EventSink) -> None:
        self.destination = destination

    def emit(self, event: DistributionEvent) -> None:
        if isinstance(event, ProgressEvent) and (event.stage in _INSTALL_STAGES or event.stage in _DEPENDENCY_STAGES):
            stage = "installing_dependencies" if event.stage in _DEPENDENCY_STAGES else event.stage
            event = ProgressEvent(event.stage, event.message, {
                **event.data,
                "completed_steps": _INSTALL_STAGES.index(stage),
                "total_steps": len(_INSTALL_STAGES) - 1,
            })
        self.destination.emit(event)


def _open_store(store_root: Path) -> _StorePaths:
    root = Path(store_root)
    try:
        root.mkdir(parents=True, exist_ok=True)
        if (root.is_symlink()
                or getattr(root.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not root.is_dir()):
            raise OSError("store root is not a regular directory")
        root = root.resolve()
        paths = _StorePaths(root)
        for directory in (paths.apps, paths.staging, paths.trash):
            directory.mkdir(parents=True, exist_ok=True)
            if (directory.is_symlink()
                    or getattr(directory.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or not directory.is_dir()):
                raise OSError("store directory is not a regular directory")
        return paths
    except OSError as exc:
        raise ApplicationInstallError(
            ErrorCode.INTERNAL_ERROR,
            "Application Store is unavailable",
        ) from exc


def _create_install_transaction(paths: _StorePaths) -> tuple[str, Path]:
    """Reserve a 32-bit transaction ID without overwriting staging or rollback."""
    for _ in range(16):
        transaction_id = secrets.token_hex(4)
        transaction = paths.staging / transaction_id
        retained = (
            paths.trash / transaction_id,
            paths.trash / f"{transaction_id}-previous",
        )
        if any(path.exists() or path.is_symlink() for path in retained):
            continue
        try:
            transaction.mkdir(exist_ok=False)
        except FileExistsError:
            continue
        except OSError as exc:
            raise ApplicationInstallError(
                ErrorCode.INTERNAL_ERROR,
                "Unable to create Application installation staging",
            ) from exc
        return transaction_id, transaction
    raise ApplicationInstallError(
        ErrorCode.INTERNAL_ERROR,
        "Unable to reserve a unique Application installation transaction",
    )


def _prepare_windows_environment(environment: Path) -> None:
    """Normalize import roots at startup in this SDK-owned environment only.

    A long pyvenv.cfg home may be canonicalized back to a regular path by
    CPython. FileFinder can then miss standard-library packages beyond
    MAX_PATH. A relative, location-independent site hook also survives promotion.
    """
    if os.name != "nt":
        return
    site_packages = filesystem_path(environment / "Lib" / "site-packages")
    site_packages.mkdir(parents=True, exist_ok=True)
    prefix = chr(92) * 2 + "?" + chr(92)
    unc = prefix + "UNC" + chr(92)
    network = chr(92) * 2
    bootstrap = (
        "import os,sys; sys.path[:] = [p if not os.path.isabs(p) "
        f"or p.startswith({prefix!r}) else {unc!r}+p[2:] "
        f"if p.startswith({network!r}) else {prefix!r}+p for p in sys.path]\n"
    )
    (site_packages / "_w.pth").write_text(bootstrap, encoding="utf-8")


def _prepare_runtime(
    paths: _StorePaths, source_root: Path, *, events: EventSink | None = None,
) -> _RuntimeResources:
    from watcherobot.runtime.repository import prepare_bundle

    last_total = 1

    def report_source(completed: int, total: int) -> None:
        nonlocal last_total
        last_total = max(1, total)
        if events is not None:
            events.emit(ProgressEvent("preparing_runtime", "Verifying locked Application Runtime", {
                "stage_completed": completed,
                "stage_total": 2 * last_total,
            }))

    source = _load_runtime(source_root, on_progress=report_source if events else None)
    for attempt in range(_MAX_LOCAL_OPERATION_ATTEMPTS):
        try:
            published = prepare_bundle(source.root, paths.runtime.parent / "runtimes")
            bound = _bind_published_runtime(published, source)
            if events is not None:
                events.emit(ProgressEvent("preparing_runtime", "Verifying locked Application Runtime", {
                    "stage_completed": 2 * last_total,
                    "stage_total": 2 * last_total,
                }))
            return bound
        except ApplicationInstallError:
            raise
        except (OSError, ValueError) as exc:
            if isinstance(exc, OSError) and attempt + 1 < _MAX_LOCAL_OPERATION_ATTEMPTS:
                time.sleep(_LOCAL_OPERATION_RETRY_DELAY_SECONDS)
                continue
            raise ApplicationInstallError(
                ErrorCode.INTERNAL_ERROR,
                "Unable to prepare immutable Application Runtime",
            ) from exc
    raise AssertionError("unreachable")


def _bind_published_runtime(
    published_root: Path, verified_source: _RuntimeResources
) -> _RuntimeResources:
    """Rebind verified Runtime paths onto the published directory without rehashing the tree.

    prepare_bundle() already proved published_root is byte-for-byte identical to
    verified_source.root via canonical bundle_digest.
    """
    root = Path(published_root)
    try:
        if root.is_symlink() or not root.is_dir():
            raise OSError("Published Application Runtime root is unavailable")
        root = root.resolve()
        source_manifest_bytes = (verified_source.root / _RUNTIME_MANIFEST).read_bytes()
        published_manifest_path = root / _RUNTIME_MANIFEST
        if published_manifest_path.is_symlink() or not published_manifest_path.is_file():
            raise OSError("Published Application Runtime manifest is missing")
        published_manifest_bytes = published_manifest_path.read_bytes()
        if published_manifest_bytes != source_manifest_bytes:
            raise ValueError("Published Application Runtime manifest mismatch")
        manifest = json.loads(published_manifest_bytes.decode("utf-8"))
        _require_runtime_identity(manifest)
        python_root = _manifest_path(root, manifest["python"]["root"], "Python Runtime")
        python = _manifest_path(root, manifest["python"]["executable"], "Python executable")
        uv = _manifest_path(root, manifest["uv"]["executable"], "uv executable")
        wheel = _manifest_path(root, manifest["watcherobot"]["wheel"], "watcherobot wheel")
        if not python.is_relative_to(python_root):
            raise ValueError("Python executable escapes its Runtime root")
    except (
        OSError,
        RuntimeError,
        UnicodeError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        raise ApplicationInstallError(
            ErrorCode.INTERNAL_ERROR,
            "Unable to prepare immutable Application Runtime",
        ) from exc

    if (
        python_root.is_symlink()
        or not python_root.is_dir()
        or python.is_symlink()
        or not python.is_file()
        or uv.is_symlink()
        or not uv.is_file()
        or wheel.is_symlink()
        or not wheel.is_file()
    ):
        raise ApplicationInstallError(
            ErrorCode.RUNTIME_RESOURCES_MISSING,
            "Application Runtime resources are missing",
        )

    return _RuntimeResources(
        root=root,
        runtime_id=verified_source.runtime_id,
        python_executable=python,
        uv_executable=uv,
        watcherobot_wheel=wheel,
        watcherobot_version=verified_source.watcherobot_version,
        watcherobot_sdk_commit=verified_source.watcherobot_sdk_commit,
    )


def _load_runtime(
    runtime_root: Path, *, on_progress: Callable[[int, int], None] | None = None,
) -> _RuntimeResources:
    root = Path(runtime_root)
    try:
        if root.is_symlink() or not root.is_dir():
            raise OSError("Application Runtime root is unavailable")
        root = root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ApplicationInstallError(
            ErrorCode.RUNTIME_RESOURCES_MISSING,
            "Application Runtime resources are missing",
        ) from exc

    manifest_path = root / _RUNTIME_MANIFEST
    try:
        manifest_missing = manifest_path.is_symlink() or not manifest_path.is_file()
    except (OSError, RuntimeError) as exc:
        raise ApplicationInstallError(
            ErrorCode.RUNTIME_RESOURCES_MISSING,
            "Application Runtime resources are missing",
        ) from exc
    if manifest_missing:
        raise ApplicationInstallError(
            ErrorCode.RUNTIME_RESOURCES_MISSING,
            "Application Runtime resources are missing",
        )

    try:
        if manifest_path.stat().st_size > _MAX_OUTPUT_BYTES:
            raise ValueError("manifest is too large")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        _require_runtime_identity(manifest)
        python_root = _manifest_path(root, manifest["python"]["root"], "Python Runtime")
        python = _manifest_path(root, manifest["python"]["executable"], "Python executable")
        uv = _manifest_path(root, manifest["uv"]["executable"], "uv executable")
        wheel = _manifest_path(root, manifest["watcherobot"]["wheel"], "watcherobot wheel")
        if not python.is_relative_to(python_root):
            raise ValueError("Python executable escapes its Runtime root")
        if not wheel.name.startswith("watcherobot-") or wheel.suffix != ".whl":
            raise ValueError("watcherobot wheel is invalid")
    except (
        OSError,
        RuntimeError,
        UnicodeError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        raise ApplicationInstallError(
            ErrorCode.RUNTIME_MANIFEST_INVALID,
            "Application Runtime manifest is invalid",
        ) from exc

    if (
        python_root.is_symlink()
        or not python_root.is_dir()
        or python.is_symlink()
        or not python.is_file()
        or uv.is_symlink()
        or not uv.is_file()
        or wheel.is_symlink()
        or not wheel.is_file()
    ):
        raise ApplicationInstallError(
            ErrorCode.RUNTIME_RESOURCES_MISSING,
            "Application Runtime resources are missing",
        )

    try:
        if _runtime_tree_sha256(python_root, on_progress=on_progress) != manifest["python"]["tree_sha256"]:
            raise ApplicationInstallError(
                ErrorCode.RUNTIME_PYTHON_INTEGRITY_FAILED,
                "Application Runtime Python integrity verification failed",
            )
    except (OSError, ValueError) as exc:
        raise ApplicationInstallError(
            ErrorCode.RUNTIME_PYTHON_INTEGRITY_FAILED,
            "Application Runtime Python integrity verification failed",
        ) from exc

    try:
        if _sha256(uv) != manifest["uv"]["sha256"]:
            raise ApplicationInstallError(
                ErrorCode.RUNTIME_UV_INTEGRITY_FAILED,
                "Application Runtime uv integrity verification failed",
            )
    except OSError as exc:
        raise ApplicationInstallError(
            ErrorCode.RUNTIME_UV_INTEGRITY_FAILED,
            "Application Runtime uv integrity verification failed",
        ) from exc

    try:
        if _sha256(wheel) != manifest["watcherobot"]["sha256"]:
            raise ApplicationInstallError(
                ErrorCode.RUNTIME_SDK_WHEEL_INTEGRITY_FAILED,
                "Application Runtime SDK wheel integrity verification failed",
            )
    except OSError as exc:
        raise ApplicationInstallError(
            ErrorCode.RUNTIME_SDK_WHEEL_INTEGRITY_FAILED,
            "Application Runtime SDK wheel integrity verification failed",
        ) from exc

    return _RuntimeResources(
        root=root,
        runtime_id=manifest["runtime_id"],
        python_executable=python,
        uv_executable=uv,
        watcherobot_wheel=wheel,
        watcherobot_version=manifest["watcherobot"]["version"],
        watcherobot_sdk_commit=manifest["watcherobot"]["sdk_commit"],
    )


def _require_runtime_identity(manifest: object) -> None:
    if not isinstance(manifest, dict) or set(manifest) != {
        "schema_version",
        "runtime_id",
        "platform",
        "python",
        "uv",
        "watcherobot",
    }:
        raise ValueError("runtime manifest schema is invalid")
    if manifest["schema_version"] != _RUNTIME_SCHEMA_VERSION:
        raise ValueError("runtime manifest version is unsupported")
    if manifest["platform"] != _platform_resource_name():
        raise ValueError("runtime platform does not match host")
    python = manifest["python"]
    uv = manifest["uv"]
    watcherobot = manifest["watcherobot"]
    if not all(isinstance(value, dict) for value in (python, uv, watcherobot)):
        raise ValueError("runtime resources are invalid")
    if python.get("implementation") != "cpython":
        raise ValueError("runtime Python implementation is invalid")
    for value in (
        python.get("version"),
        uv.get("version"),
        watcherobot.get("version"),
    ):
        if not _safe_version(value):
            raise ValueError("runtime version is invalid")
    for value in (
        python.get("source_sha256"),
        python.get("tree_sha256"),
        uv.get("source_sha256"),
        uv.get("sha256"),
        watcherobot.get("sha256"),
    ):
        if not _lower_hex(value, 64):
            raise ValueError("runtime hash is invalid")
    if not _lower_hex(watcherobot.get("sdk_commit"), 40):
        raise ValueError("runtime SDK commit is invalid")
    expected_id = (
        f"{manifest['platform']}-python-{python['version']}-"
        f"watcherobot-{watcherobot['version']}"
    )
    if manifest["runtime_id"] != expected_id:
        raise ValueError("runtime ID does not match locked versions")


def _validated_https_index_url(raw: str | None) -> str | None:
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        return None
    parsed = urlsplit(candidate)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    return candidate


def _resolve_pip_index_url(provider: str) -> str | None:
    override = _validated_https_index_url(os.environ.get("WATCHER_PIP_INDEX_URL"))
    if override is not None:
        return override
    if provider == "gitee":
        return CN_PYPI_MIRROR_INDEX_URL
    return None


def _create_environment(
    *,
    candidate: Path,
    environment: Path,
    runtime: _RuntimeResources,
    dependencies: tuple[str, ...],
    provider: str = "huggingface",
    sdk_requirement: str | None = None,
    runner: ApplicationEnvironmentRunner,
    events: EventSink | None,
) -> tuple[dict[str, str], ...]:
    python = _environment_python(environment)
    command_environment = (
        ("WATCHER_EXPECTED_SDK_VERSION", sdk_requirement or ('==' + runtime.watcherobot_version)),
    )
    official_install_args = (
        "--no-config",
        "--no-python-downloads",
        "pip",
        "install",
        "--python",
        str(python),
        *(("--no-deps",) if sdk_requirement else ()),
        *((str(runtime.watcherobot_wheel),) if not sdk_requirement else ()),
        *dependencies,
    )
    index_url = _resolve_pip_index_url(provider)
    if index_url is not None:
        primary_install_args = (
            "--no-config",
            "--no-python-downloads",
            "pip",
            "install",
            "--default-index",
            index_url,
            "--python",
            str(python),
            *(("--no-deps",) if sdk_requirement else ()),
            *((str(runtime.watcherobot_wheel),) if not sdk_requirement else ()),
            *dependencies,
        )
        fallback_install_args: tuple[tuple[str, ...], ...] = (official_install_args,)
    else:
        primary_install_args = official_install_args
        fallback_install_args = ()
    commands = (
        ApplicationEnvironmentCommand(
            stage="creating_environment",
            executable=runtime.uv_executable,
            arguments=(
                "--no-config",
                "--no-python-downloads",
                "venv",
                "--python",
                str(runtime.python_executable),
                str(environment),
            ),
            current_dir=candidate,
            environment_root=environment,
            environment=command_environment,
        ),
        ApplicationEnvironmentCommand(
            stage="installing_dependencies",
            executable=runtime.uv_executable,
            arguments=primary_install_args,
            current_dir=candidate,
            environment_root=environment,
            environment=command_environment,
            fallback_arguments=fallback_install_args,
        ),
        ApplicationEnvironmentCommand(
            stage="checking_dependencies",
            executable=runtime.uv_executable,
            arguments=(
                "--no-config",
                "--no-python-downloads",
                "pip",
                "check",
                "--python",
                str(python),
            ),
            current_dir=candidate,
            environment_root=environment,
            environment=command_environment,
        ),
        ApplicationEnvironmentCommand(
            stage="compiling_entrypoint",
            executable=python,
            arguments=(
                "-c",
                "import py_compile,sys;py_compile.compile(sys.argv[1], cfile=sys.argv[2], doraise=True)",
                str(candidate / "source/app.py"),
                str(environment / ".watcher" / "app.pyc"),
            ),
            current_dir=candidate,
            environment_root=environment,
            environment=command_environment,
        ),
        ApplicationEnvironmentCommand(
            stage="importing_watcherobot",
            executable=python,
            arguments=(
                "-c",
                "import os,sys,watcherobot;from packaging.specifiers import SpecifierSet;sys.exit(0 if SpecifierSet(os.environ['WATCHER_EXPECTED_SDK_VERSION']).contains(watcherobot.__version__) else 1)",
            ),
            current_dir=candidate,
            environment_root=environment,
            environment=command_environment,
        ),
        ApplicationEnvironmentCommand(
            stage="listing_dependencies",
            executable=runtime.uv_executable,
            arguments=(
                "--no-config",
                "--no-python-downloads",
                "pip",
                "list",
                "--python",
                str(python),
                "--format",
                "json",
            ),
            current_dir=candidate,
            environment_root=environment,
            environment=command_environment,
        ),
        ApplicationEnvironmentCommand(
            stage="freezing_dependencies",
            executable=runtime.uv_executable,
            arguments=(
                "--no-config",
                "--no-python-downloads",
                "pip",
                "freeze",
                "--python",
                str(python),
            ),
            current_dir=candidate,
            environment_root=environment,
            environment=command_environment,
        ),
    )
    outputs: dict[str, ApplicationEnvironmentOutput] = {}
    for command in commands:
        _emit(events, command.stage, _stage_message(command.stage))
        try:
            output = runner.run(command)
        except ApplicationInstallError:
            raise
        except Exception as exc:
            raise ApplicationInstallError(
                ErrorCode.INTERNAL_ERROR,
                "Application environment command failed",
            ) from exc
        if len(output.stdout) > _MAX_OUTPUT_BYTES or len(output.stderr) > _MAX_OUTPUT_BYTES:
            raise ApplicationInstallError(
                ErrorCode.INTERNAL_ERROR,
                "Application environment command failed",
            )
        if command.stage == "creating_environment":
            _prepare_windows_environment(environment)
        outputs[command.stage] = output
    return _resolved_dependencies(
        outputs["listing_dependencies"].stdout,
        sdk_requirement or ('==' + runtime.watcherobot_version),
    )


def _write_install_record(
    *,
    candidate: Path,
    snapshot: DownloadResult,
    runtime: _RuntimeResources,
    resolved_dependencies: tuple[dict[str, str], ...],
) -> None:
    application = snapshot.application
    record = {
        "schema_version": 1,
        "id": application.app_id,
        "name": application.name,
        "version": application.version,
        "installed_at": (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        ),
        "source": {
            "provider": snapshot.provider,
            "repo_id": snapshot.repo_id,
            "commit": snapshot.commit,
            "source_url": snapshot.source_url,
        },
        "runtime": {
            "runtime_id": runtime.runtime_id,
            "root": str(runtime.root),
            "watcherobot_version": next(item["version"] for item in resolved_dependencies if item["name"] == "watcherobot"),
            "sdk_commit": runtime.watcherobot_sdk_commit if application.schema_version < 3 else None,
            "runtime_bundle_sdk_commit": runtime.watcherobot_sdk_commit,
            "sdk_source": "application-lock" if application.schema_version >= 3 else "bundled-wheel",
        },
        "launcher": {
            "kind": "python",
            "executable": _environment_python(Path(".venv")).as_posix(),
            "arguments": ["source/app.py"],
        },
        "dependencies": list(resolved_dependencies),
    }
    try:
        candidate.joinpath("install.json").write_text(
            json.dumps(record, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
    except OSError as exc:
        raise ApplicationInstallError(
            ErrorCode.INTERNAL_ERROR,
            "Unable to write Application install record",
        ) from exc


def _promote_candidate(
    paths: _StorePaths,
    transaction_id: str,
    candidate: Path,
    destination: Path,
) -> bool:
    replaced = destination.exists()
    previous = paths.trash / f"{transaction_id}-previous"
    try:
        if replaced:
            if destination.is_symlink() or not destination.is_dir():
                raise OSError("existing Application root is invalid")
            os.replace(destination, previous)
        os.replace(candidate, destination)
        return replaced
    except OSError as exc:
        if replaced and previous.exists() and not destination.exists():
            try:
                os.replace(previous, destination)
            except OSError:
                pass
        raise ApplicationInstallError(
            ErrorCode.INTERNAL_ERROR,
            "Unable to publish installed Application",
        ) from exc


def _read_installed_application(root: Path) -> InstalledApplication:
    try:
        record = json.loads(root.joinpath("install.json").read_text(encoding="utf-8"))
        application_id = record["id"]
        source = record["source"]
        if (
            not isinstance(application_id, str)
            or application_id != root.name
            or not _APPLICATION_ID.fullmatch(application_id)
            or not root.joinpath("source/app.json").is_file()
            or not root.joinpath("source/app.py").is_file()
            or not _environment_python(root / ".venv").is_file()
        ):
            raise ValueError("invalid Application record")
        metadata = parse_application_manifest(root.joinpath("source/app.json").read_bytes())
        return InstalledApplication(
            application_id=application_id,
            name=_required_text(record["name"]),
            version=_required_text(record["version"]),
            status="installed",
            application_root=root,
            repo_id=_required_text(source["repo_id"]),
            provider=get_provider(_required_text(source["provider"])).name,
            commit=_required_text(source["commit"]),
            requires_firmware=(metadata.requires_firmware.to_dict() if metadata.requires_firmware else None),
        )
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, json.JSONDecodeError, ApplicationManifestError) as exc:
        raise ApplicationInstallError(
            ErrorCode.APP_CONTENT_FORBIDDEN,
            "Installed Application record is invalid",
        ) from exc


def _resolved_dependencies(payload: bytes, expected_watcherobot_version: str) -> tuple[dict[str, str], ...]:
    from packaging.specifiers import SpecifierSet
    try:
        listed = json.loads(payload)
        if not isinstance(listed, list):
            raise ValueError("package list is invalid")
        resolved = tuple(
            {
                "name": _required_text(item["name"]).lower(),
                "version": _required_text(item["version"]),
            }
            for item in listed
            if isinstance(item, dict)
        )
        versions = {item["name"]: item["version"] for item in resolved}
        requirement = expected_watcherobot_version if expected_watcherobot_version.startswith(('=', '<', '>', '~', '!')) else '==' + expected_watcherobot_version
        if len(resolved) != len(listed) or not versions.get("watcherobot") or not SpecifierSet(requirement).contains(versions["watcherobot"]):
            raise ValueError("watcherobot version is invalid")
        return tuple(sorted(resolved, key=lambda item: item["name"]))
    except (UnicodeError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ApplicationInstallError(
            ErrorCode.INTERNAL_ERROR,
            "Application environment dependency report is invalid",
        ) from exc


def _manifest_path(root: Path, value: object, label: str) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError(f"{label} path is invalid")
    relative = PurePosixPath(value)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise ValueError(f"{label} path is invalid")
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"{label} path contains a symbolic link")
    resolved = current.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"{label} path escapes Runtime")
    return resolved


def _scan_runtime_files(root: Path) -> list[tuple[Path, str, int]]:
    collected: list[tuple[Path, str, int]] = []
    pending = [root]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                metadata = entry.stat(follow_symlinks=False)
                is_link = stat.S_ISLNK(metadata.st_mode) or bool(
                    getattr(metadata, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                )
                if is_link:
                    raise ValueError("Runtime contains a symbolic link")
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append(entry_path)
                elif stat.S_ISREG(metadata.st_mode):
                    if entry_path.suffix.lower() in {".pyc", ".pyo"}:
                        continue
                    collected.append(
                        (entry_path, entry_path.relative_to(root).as_posix(), metadata.st_size)
                    )
                else:
                    raise ValueError("Runtime contains an unsupported entry")
    collected.sort(key=lambda item: item[1])
    return collected


def _runtime_tree_sha256(
    root: Path, *, on_progress: Callable[[int, int], None] | None = None,
) -> str:
    digest = hashlib.sha256(_RUNTIME_TREE_PREFIX)
    files = _scan_runtime_files(root)
    total = sum(size for _, _, size in files)
    completed = 0
    last_report = 0.0
    if on_progress:
        on_progress(0, total)

    def report_if_due() -> None:
        nonlocal last_report
        if not on_progress:
            return
        now = time.monotonic()
        if now - last_report >= 0.1:
            on_progress(completed, total)
            last_report = now

    def flush_batch(
        batch: list[tuple[Path, str, int]],
        pool: ThreadPoolExecutor | None,
    ) -> None:
        nonlocal completed
        if not batch:
            return
        if pool is not None and len(batch) >= _TREE_HASH_PARALLEL_THRESHOLD:
            payloads = list(pool.map(lambda item: item[0].read_bytes(), batch))
        else:
            payloads = [item[0].read_bytes() for item in batch]
        for (_, rel_posix, size), data in zip(batch, payloads):
            if len(data) != size:
                raise ValueError("Runtime file changed during verification")
            relative = rel_posix.encode("utf-8")
            digest.update(len(relative).to_bytes(8, "little"))
            digest.update(relative)
            digest.update(size.to_bytes(8, "little"))
            digest.update(data)
            completed += len(data)
            report_if_due()
        batch.clear()

    small_batch: list[tuple[Path, str, int]] = []
    small_batch_bytes = 0
    use_pool = len(files) >= _TREE_HASH_PARALLEL_THRESHOLD
    workers = min(8, max(2, os.cpu_count() or 4))
    pool = ThreadPoolExecutor(max_workers=workers) if use_pool else None
    try:
        for path, rel_posix, size in files:
            if size <= _TREE_HASH_PREFETCH_MAX_FILE_BYTES:
                if (
                    len(small_batch) >= _TREE_HASH_PREFETCH_BATCH_FILES
                    or small_batch_bytes + size > _TREE_HASH_PREFETCH_BATCH_BYTES
                ):
                    flush_batch(small_batch, pool)
                    small_batch_bytes = 0
                small_batch.append((path, rel_posix, size))
                small_batch_bytes += size
                continue

            flush_batch(small_batch, pool)
            small_batch_bytes = 0
            relative = rel_posix.encode("utf-8")
            digest.update(len(relative).to_bytes(8, "little"))
            digest.update(relative)
            digest.update(size.to_bytes(8, "little"))
            read_bytes = 0
            with path.open("rb") as file:
                while block := file.read(_TREE_HASH_CHUNK_BYTES):
                    digest.update(block)
                    read_bytes += len(block)
                    completed += len(block)
                    report_if_due()
            if read_bytes != size:
                raise ValueError("Runtime file changed during verification")
        flush_batch(small_batch, pool)
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)

    if on_progress:
        on_progress(completed, total)
    return digest.hexdigest()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while block := file.read(64 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _environment_python(environment: Path) -> Path:
    if os.name == "nt":
        return environment / "Scripts/python.exe"
    return environment / "bin/python"


def _move_transaction_to_trash(
    paths: _StorePaths,
    transaction_id: str,
    transaction: Path,
) -> None:
    if not transaction.exists():
        return
    try:
        os.replace(transaction, paths.trash / transaction_id)
    except OSError:
        _remove_tree(transaction)


def _remove_empty_directory(directory: Path) -> None:
    try:
        directory.rmdir()
    except OSError:
        pass


def _remove_tree(directory: Path) -> None:
    if directory.exists() and not directory.is_symlink():
        shutil.rmtree(directory, ignore_errors=True)


def _require_application_id(application_id: str) -> None:
    if _APPLICATION_ID.fullmatch(application_id) is None:
        raise ApplicationInstallError(
            ErrorCode.APP_CONTENT_FORBIDDEN,
            "Application ID is invalid",
        )


def _safe_version(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= 64
        and all(character.isascii() and (character.isalnum() or character in ".-+_") for character in value)
    )


def _lower_hex(value: object, length: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == length
        and all(character in "0123456789abcdef" for character in value)
    )


def _required_text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("required record field is invalid")
    return value


def _platform_resource_name() -> str:
    machine = platform.machine().lower()
    if sys.platform == "win32" and machine in {"amd64", "x86_64"}:
        return "win32-x64"
    if sys.platform.startswith("linux") and machine in {"amd64", "x86_64"}:
        return "linux-x64"
    if sys.platform == "darwin" and machine in {"arm64", "aarch64"}:
        return "darwin-arm64"
    raise ValueError("host platform has no supported Application Runtime")


def _stage_message(stage: str) -> str:
    return {
        "creating_environment": "Creating isolated Application environment",
        "installing_dependencies": "Installing Application dependencies",
        "checking_dependencies": "Checking Application dependencies",
        "compiling_entrypoint": "Validating Application entrypoint",
        "importing_watcherobot": "Checking Application SDK runtime",
        "listing_dependencies": "Recording installed dependencies",
        "freezing_dependencies": "Freezing installed dependencies",
    }[stage]


def _emit(events: EventSink | None, stage: str, message: str) -> None:
    if events is not None:
        events.emit(ProgressEvent(stage=stage, message=message))
