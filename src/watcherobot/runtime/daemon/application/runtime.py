"""Application subprocess supervision for the single runtime session."""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

import psutil


MAX_GRACEFUL_SHUTDOWN_SECONDS = 3.0

from watcherobot.runtime.daemon.application.bridge import (
    LocalWebSocketApplicationBridge,
)
from watcherobot.runtime.daemon.application.logging import ApplicationLogService
from watcherobot.runtime.daemon.application.launcher import (
    DEFAULT_APPLICATION_ID,
    ApplicationLauncher,
    ApplicationLauncherKind,
    ApplicationLaunchSpec,
)
from watcherobot.runtime.daemon.application.manifest import ApplicationManifest
from watcherobot.runtime.daemon.application.session import (
    ApplicationChannel,
    ApplicationNotSelectedError,
    ApplicationSelectionChangedError,
    ApplicationRun,
    ApplicationSessionRegistry,
    ApplicationState,
    SessionOccupiedError,
)


class ApplicationRuntimeError(RuntimeError):
    """Base error for Application process supervision."""


class ApplicationStartError(ApplicationRuntimeError):
    """Raised when the current Application doesn't become ready."""


DEFAULT_APPLICATION_STARTUP_TIMEOUT = 90.0
DEFAULT_APPLICATION_CHANNEL_LOSS_GRACE_TIMEOUT = 2.0
DEFAULT_APPLICATION_ENVIRONMENT_NAMES = (
    "WATCHER_SERVER_PROJECT_ROOT",
    "WATCHER_SERVER_ROOT",
    "WATCHER_SERVER_SOURCE_ROOT",
    "WATCHER_SERVER_SOURCE_KIND",
    "WATCHER_SERVER_CONFIG_ROOT",
    "WATCHER_SERVER_DATA_DIR",
    "WATCHER_SERVER_LOG_DIR",
    "WATCHER_WEATHER_MCP_COMMAND",
)


class ApplicationRuntimeManager:
    """Start, observe, and stop the selected Application process tree."""

    def __init__(
        self,
        *,
        application_dir: Path,
        current_app: str | None,
        application_launcher: ApplicationLauncher,
        startup_timeout: float = DEFAULT_APPLICATION_STARTUP_TIMEOUT,
        channel_loss_grace_timeout: float = (
            DEFAULT_APPLICATION_CHANNEL_LOSS_GRACE_TIMEOUT
        ),
        stop_timeout: float = 5.0,
        log_service: ApplicationLogService | None = None,
        on_run_ended: Callable[
            [str | None, ApplicationState, str],
            Awaitable[None] | None,
        ]
        | None = None,
    ) -> None:
        self._application_dir = (
            Path(application_dir).resolve()
            if current_app is not None
            else None
        )
        self._application_launcher = application_launcher
        self._launch_spec: ApplicationLaunchSpec | None = None
        self._startup_timeout = startup_timeout
        self._channel_loss_grace_timeout = channel_loss_grace_timeout
        self._stop_timeout = stop_timeout
        self._log_service = log_service
        self._on_run_ended = on_run_ended
        self.registry = ApplicationSessionRegistry(current_app=current_app)
        self.bridge = LocalWebSocketApplicationBridge(
            registry=self.registry,
            on_channel_lost=self._on_channel_lost,
        )
        self.last_state = (
            ApplicationState.NOT_RUNNING
            if current_app is not None
            else ApplicationState.NOT_SELECTED
        )
        self.last_exit_code: int | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._operation_lock = asyncio.Lock()
        self.selection_id: str | None = uuid.uuid4().hex if current_app is not None else None
        self._closing = False
        self._log_tasks: list[asyncio.Task[None]] = []
        self._device_status_url: str | None = None
        self._shutdown_signal_path: Path | None = None
        self._shutdown_signal_directory: Path | None = None

    @property
    def process_id(self) -> int | None:
        process = self._process
        if process is None or process.returncode is not None:
            return None
        return process.pid

    @property
    def launch_spec(self) -> ApplicationLaunchSpec | None:
        return self._launch_spec

    def set_device_status_url(self, url: str) -> None:
        """Inject the Daemon's read-only device status endpoint into Applications."""

        value = url.strip()
        if not value:
            raise ValueError("device status URL cannot be empty")
        if self._process is not None or self.registry.active_run is not None:
            raise SessionOccupiedError(
                "Device status URL cannot change while an Application run exists"
            )
        self._device_status_url = value

    def select_application(
        self,
        application_dir: Path,
        *,
        launcher_kind: str | ApplicationLauncherKind,
        launcher_executable: Path,
    ) -> ApplicationManifest:
        """Select a validated Application while preserving the Runtime."""

        launch_spec, manifest = self.prepare_application_selection(
            application_dir,
            launcher_kind=launcher_kind,
            launcher_executable=launcher_executable,
        )
        return self.commit_application_selection(launch_spec, manifest)

    def prepare_application_selection(
        self,
        application_dir: Path,
        *,
        launcher_kind: str | ApplicationLauncherKind,
        launcher_executable: Path,
    ) -> tuple[ApplicationLaunchSpec, ApplicationManifest]:
        """Validate and register one selection without mutating Runtime state."""

        if self._process is not None or self.registry.active_run is not None:
            raise SessionOccupiedError(
                "Application cannot change while a process exists"
            )
        launch_spec = self._application_launcher.build_spec(
            application_dir=Path(application_dir),
            kind=launcher_kind,
            executable=launcher_executable,
        )
        selected_dir = launch_spec.application_dir
        manifest = ApplicationManifest.load(selected_dir, daemon=True)
        return launch_spec, manifest

    def commit_application_selection(
        self,
        launch_spec: ApplicationLaunchSpec,
        manifest: ApplicationManifest,
    ) -> ApplicationManifest:
        """Commit a prepared selection on the Daemon event-loop thread."""

        if self._process is not None or self.registry.active_run is not None:
            raise SessionOccupiedError(
                "Application cannot change while a process exists"
            )
        selected_dir = launch_spec.application_dir
        self.registry.set_current_app(manifest.app_id)
        self._application_dir = selected_dir
        self._launch_spec = launch_spec
        self.selection_id = uuid.uuid4().hex
        self.last_state = ApplicationState.NOT_RUNNING
        self.last_exit_code = None
        return manifest

    def unselect_application(self, expected_app_id: str) -> None:
        """Clear an idle selection atomically on the Daemon event loop."""

        if (
            self._operation_lock.locked()
            or self._closing
            or self._process is not None
            or self.registry.active_run is not None
        ):
            raise SessionOccupiedError(
                "Application cannot be unselected during a lifecycle operation"
            )
        self.registry.clear_current_app(expected_app_id)
        self._application_dir = None
        self._launch_spec = None
        self.selection_id = None
        self.last_state = ApplicationState.NOT_SELECTED
        self.last_exit_code = None

    async def start(self, *, expected_selection_id: str | None = None) -> ApplicationRun:
        async with self._operation_lock:
            if expected_selection_id is not None and expected_selection_id != self.selection_id:
                raise ApplicationSelectionChangedError(
                    "Application selection changed; retry the requested demo"
                )
            if self._process is not None or self.registry.active_run is not None:
                raise SessionOccupiedError("an Application process already exists")

            if self._application_dir is None or self.registry.current_app is None:
                raise ApplicationNotSelectedError("No Application is selected")
            if self._launch_spec is None:
                raise ApplicationStartError(
                    "No controlled Application launch specification is selected"
                )

            manifest = ApplicationManifest.load(self._application_dir, daemon=True)
            if manifest.app_id != self.registry.current_app:
                raise ApplicationStartError(
                    "Application manifest id does not match current app"
                )
            try:
                refreshed_spec = self._application_launcher.refresh_spec(
                    self._launch_spec
                )
            except (OSError, ValueError) as exc:
                raise ApplicationStartError(
                    "Selected Application launch specification is no longer valid"
                ) from exc
            if refreshed_spec.app_id != self.registry.current_app:
                raise ApplicationStartError(
                    "Application launch spec does not match current app"
                )
            self._launch_spec = refreshed_spec
            command = tuple(os.fspath(item) for item in refreshed_spec.command)

            run = self.registry.begin_start()
            self.last_state = ApplicationState.STARTING
            self.last_exit_code = None
            self._prepare_shutdown_signal(run)
            await self._record_lifecycle_log(
                manifest.app_id,
                "Application launch requested",
            )
            try:
                await self.bridge.start()
                self._process = await asyncio.create_subprocess_exec(
                    *command,
                    cwd=str(self._application_dir),
                    env=self._build_environment(run),
                    stdout=(
                        asyncio.subprocess.PIPE
                        if self._log_service is not None
                        else asyncio.subprocess.DEVNULL
                    ),
                    stderr=(
                        asyncio.subprocess.PIPE
                        if self._log_service is not None
                        else asyncio.subprocess.DEVNULL
                    ),
                    creationflags=_application_creation_flags(),
                )
            except Exception as exc:
                await self._record_lifecycle_log(
                    manifest.app_id,
                    f"Application process spawn failed: {type(exc).__name__}",
                )
                await self.bridge.stop()
                self._remove_shutdown_signal()
                self.registry.end_run(ApplicationState.ERROR)
                self.last_state = ApplicationState.ERROR
                raise
            await self._record_lifecycle_log(
                manifest.app_id,
                f"Application process started: pid={self._process.pid}",
            )
            self._start_log_readers(self._process, manifest.app_id)
            self._monitor_task = asyncio.create_task(
                self._monitor_process(self._process),
                name=f"application-monitor-{manifest.app_id}",
            )

        await self._wait_until_ready(run)
        return run

    async def stop(self) -> None:
        async with self._operation_lock:
            if self._process is None and self.registry.active_run is None:
                return
            self._closing = True
            self.last_state = ApplicationState.STOPPING
            ended_app_id = (
                self.registry.active_run.app_id
                if self.registry.active_run is not None
                else self.registry.current_app
            )
            process = self._process
            monitor_task = self._monitor_task
            try:
                if process is not None:
                    tracked_processes = await asyncio.to_thread(
                        _collect_process_tree,
                        process.pid,
                    )
                    tracked_descendants = [
                        pid for pid in tracked_processes if pid != process.pid
                    ]
                    self._request_graceful_shutdown()
                    graceful_timeout = min(
                        self._stop_timeout,
                        MAX_GRACEFUL_SHUTDOWN_SECONDS,
                    )
                    await asyncio.gather(
                        _wait_for_asyncio_process(process, graceful_timeout),
                        asyncio.to_thread(
                            _wait_for_process_ids,
                            tracked_descendants,
                            graceful_timeout,
                        ),
                    )
                    await self.bridge.stop()
                    await asyncio.to_thread(
                        _terminate_process_ids,
                        tracked_descendants,
                        self._stop_timeout,
                    )
                    await _terminate_asyncio_process(process, self._stop_timeout)
                    await self._wait_for_log_tasks()
                    self.last_exit_code = process.returncode
                else:
                    await self.bridge.stop()
                if self.registry.active_run is not None:
                    self.registry.end_run(ApplicationState.ENDED)
                self.last_state = ApplicationState.ENDED
                self._process = None
                self._monitor_task = None
                await self._notify_run_ended(
                    app_id=ended_app_id,
                    state=ApplicationState.ENDED,
                    reason="application_stopped",
                )
            finally:
                self._remove_shutdown_signal()
                self._closing = False

        if monitor_task is not None:
            await monitor_task

    def _build_environment(self, run: ApplicationRun) -> dict[str, str]:
        environment = dict(os.environ)
        if self._launch_spec is not None:
            environment.update(self._launch_spec.environment)
        for name in (
            "PYTHONPATH",
            "PYTHONHOME",
            "VIRTUAL_ENV",
            "WATCHER_APP_DEVICE_STATUS_URL",
        ):
            environment.pop(name, None)
        if run.app_id != DEFAULT_APPLICATION_ID:
            for name in DEFAULT_APPLICATION_ENVIRONMENT_NAMES:
                environment.pop(name, None)
        environment.update(
            {
                "PYTHONNOUSERSITE": "1",
                "PYTHONUNBUFFERED": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
                "WATCHER_APP_ID": run.app_id,
                "WATCHER_APP_RUN_CREDENTIAL": run.credential,
                "WATCHER_APP_DESKTOP_WS_URL": self.bridge.channel_url(
                    ApplicationChannel.DESKTOP,
                    credential=run.credential,
                ),
                "WATCHER_APP_DEVICE_WS_URL": self.bridge.channel_url(
                    ApplicationChannel.DEVICE,
                    credential=run.credential,
                ),
            }
        )
        if self._shutdown_signal_path is not None:
            environment["WATCHER_APP_SHUTDOWN_SIGNAL"] = os.fspath(
                self._shutdown_signal_path
            )
        proxy_names = ("NO_PROXY", "no_proxy")
        if os.name == "nt":
            entries = [
                value.strip()
                for name in proxy_names
                for value in environment.get(name, "").split(",")
                if value.strip()
            ]
            entries = list(dict.fromkeys(entries))
            for loopback in ("127.0.0.1", "localhost", "::1"):
                if loopback not in entries:
                    entries.append(loopback)
            value = ",".join(entries)
            for name in proxy_names:
                environment[name] = value
        else:
            for name in proxy_names:
                entries = [
                    value.strip()
                    for value in environment.get(name, "").split(",")
                    if value.strip()
                ]
                for loopback in ("127.0.0.1", "localhost", "::1"):
                    if loopback not in entries:
                        entries.append(loopback)
                environment[name] = ",".join(entries)
        if self._device_status_url is not None:
            environment["WATCHER_APP_DEVICE_STATUS_URL"] = self._device_status_url
        return environment

    def _prepare_shutdown_signal(self, run: ApplicationRun) -> None:
        configured_root = os.environ.get("WATCHER_APP_SHUTDOWN_ROOT", "").strip()
        if configured_root:
            root = Path(configured_root)
            root.mkdir(parents=True, exist_ok=True)
            self._shutdown_signal_directory = None
        else:
            temp_root = Path(tempfile.gettempdir())
            temp_root.mkdir(parents=True, exist_ok=True)
            root = Path(
                tempfile.mkdtemp(
                    prefix="watcherobot-application-signals-",
                    dir=temp_root,
                )
            )
            self._shutdown_signal_directory = root
        signal_path = root / f"{run.app_id}-{run.credential}.stop"
        signal_path.unlink(missing_ok=True)
        self._shutdown_signal_path = signal_path

    def _request_graceful_shutdown(self) -> None:
        signal_path = self._shutdown_signal_path
        if signal_path is not None:
            signal_path.touch(exist_ok=True)

    def _remove_shutdown_signal(self) -> None:
        signal_path = self._shutdown_signal_path
        signal_directory = self._shutdown_signal_directory
        self._shutdown_signal_path = None
        self._shutdown_signal_directory = None
        if signal_path is not None:
            signal_path.unlink(missing_ok=True)
        if signal_directory is not None:
            shutil.rmtree(signal_directory, ignore_errors=True)

    async def _record_lifecycle_log(self, app_id: str, message: str) -> None:
        if self._log_service is None:
            return
        await self._log_service.record(
            app_id=app_id,
            stream="lifecycle",
            message=message,
            forward_to_desktop=False,
        )

    async def _wait_until_ready(self, run: ApplicationRun) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._startup_timeout
        while loop.time() < deadline:
            if run.state is ApplicationState.RUNNING:
                self.last_state = ApplicationState.RUNNING
                return
            if self.registry.active_run is None:
                raise ApplicationStartError(
                    "Application exited before startup completed: "
                    f"code={self.last_exit_code}"
                )
            await asyncio.sleep(0.01)

        await self._abort_for_error()
        raise ApplicationStartError("Application startup timed out")

    async def _monitor_process(
        self,
        process: asyncio.subprocess.Process,
    ) -> None:
        return_code = await process.wait()
        await self._wait_for_log_tasks()
        app_id = self.registry.current_app
        if app_id is not None:
            await self._record_lifecycle_log(
                app_id,
                f"Application process exited: code={return_code}",
            )
        self.last_exit_code = return_code
        if not self._closing and self._process is process:
            await self._finalize_exited_process(
                process,
                return_code=return_code,
            )

    def _on_channel_lost(self, channel: ApplicationChannel) -> None:
        if not self._closing:
            asyncio.create_task(
                self._handle_channel_lost(channel),
                name="application-channel-loss-cleanup",
            )

    async def _handle_channel_lost(
        self,
        channel: ApplicationChannel | None = None,
    ) -> None:
        app_id = self.registry.current_app
        if app_id is not None:
            channel_label = channel.value if channel is not None else "unknown"
            await self._record_lifecycle_log(
                app_id,
                f"Application channel lost: channel={channel_label}",
            )
        process = self._process
        if process is None:
            await self._abort_for_error()
            return
        try:
            return_code = await asyncio.wait_for(
                asyncio.shield(process.wait()),
                timeout=self._channel_loss_grace_timeout,
            )
        except asyncio.TimeoutError:
            if app_id is not None:
                await self._record_lifecycle_log(
                    app_id,
                    "Application channel-loss grace timeout expired; terminating process tree",
                )
            await self._abort_for_error()
            return
        await self._finalize_exited_process(
            process,
            return_code=return_code,
        )

    async def _finalize_exited_process(
        self,
        process: asyncio.subprocess.Process,
        *,
        return_code: int,
    ) -> None:
        async with self._operation_lock:
            if self._closing or self._process is not process:
                return
            self._closing = True
            ended_app_id = (
                self.registry.active_run.app_id
                if self.registry.active_run is not None
                else self.registry.current_app
            )
            try:
                await self._wait_for_log_tasks()
                self.last_exit_code = return_code
                await self.bridge.stop()
                final_state = (
                    ApplicationState.ENDED
                    if return_code == 0
                    else ApplicationState.ERROR
                )
                if self.registry.active_run is not None:
                    self.registry.end_run(final_state)
                self.last_state = final_state
                self._process = None
                self._monitor_task = None
                await self._notify_run_ended(
                    app_id=ended_app_id,
                    state=final_state,
                    reason=(
                        "application_exited"
                        if final_state is ApplicationState.ENDED
                        else "application_error"
                    ),
                )
            finally:
                self._remove_shutdown_signal()
                self._closing = False

    async def _abort_for_error(self) -> None:
        async with self._operation_lock:
            if self._closing:
                return
            self._closing = True
            had_run = self._process is not None or self.registry.active_run is not None
            ended_app_id = (
                self.registry.active_run.app_id
                if self.registry.active_run is not None
                else self.registry.current_app
            )
            process = self._process
            monitor_task = self._monitor_task
            try:
                if process is not None and process.returncode is None:
                    await asyncio.to_thread(
                        _terminate_process_tree,
                        process.pid,
                        self._stop_timeout,
                    )
                    await process.wait()
                    await self._wait_for_log_tasks()
                    self.last_exit_code = process.returncode
                await self.bridge.stop()
                if self.registry.active_run is not None:
                    self.registry.end_run(ApplicationState.ERROR)
                self.last_state = ApplicationState.ERROR
                self._process = None
                self._monitor_task = None
                if had_run:
                    await self._notify_run_ended(
                        app_id=ended_app_id,
                        state=ApplicationState.ERROR,
                        reason="application_error",
                    )
            finally:
                self._remove_shutdown_signal()
                self._closing = False

        current_task = asyncio.current_task()
        if monitor_task is not None and monitor_task is not current_task:
            await monitor_task

    async def _notify_run_ended(
        self,
        *,
        app_id: str | None,
        state: ApplicationState,
        reason: str,
    ) -> None:
        if self._on_run_ended is None:
            return
        try:
            result = self._on_run_ended(app_id, state, reason)
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=0.5)
        except Exception:
            # Device lifecycle notification is best-effort and must never
            # block or break Application supervision transitions.
            pass

    def _start_log_readers(
        self,
        process: asyncio.subprocess.Process,
        app_id: str,
    ) -> None:
        if self._log_service is None:
            return
        for stream_name, stream in (
            ("stdout", process.stdout),
            ("stderr", process.stderr),
        ):
            if stream is None:
                continue
            self._log_tasks.append(
                asyncio.create_task(
                    self._read_log_stream(
                        app_id=app_id,
                        stream_name=stream_name,
                        stream=stream,
                    ),
                    name=f"application-{stream_name}-{app_id}",
                )
            )

    async def _read_log_stream(
        self,
        *,
        app_id: str,
        stream_name: str,
        stream: asyncio.StreamReader,
    ) -> None:
        while True:
            line = await stream.readline()
            if not line:
                return
            assert self._log_service is not None
            await self._log_service.record(
                app_id=app_id,
                stream=stream_name,
                message=line.decode("utf-8", errors="replace").rstrip("\r\n"),
            )

    async def _wait_for_log_tasks(self) -> None:
        tasks = self._log_tasks
        self._log_tasks = []
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _application_creation_flags() -> int:
    """Keep Windows Application subprocesses detached from any terminal host."""

    if os.name != "nt":
        return 0
    return (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )


def _terminate_process_tree(pid: int, timeout: float) -> None:
    _terminate_process_ids(_collect_process_tree(pid), timeout)


def _collect_process_tree(pid: int) -> list[int]:
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return []

    return [
        *(process.pid for process in parent.children(recursive=True)),
        parent.pid,
    ]


def _terminate_process_ids(pids: list[int], timeout: float) -> None:
    processes: list[psutil.Process] = []
    for pid in pids:
        try:
            processes.append(psutil.Process(pid))
        except psutil.NoSuchProcess:
            continue
    for process in reversed(processes):
        try:
            process.terminate()
        except psutil.NoSuchProcess:
            continue

    _gone, alive = psutil.wait_procs(processes, timeout=timeout)
    for process in alive:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            continue
    if alive:
        psutil.wait_procs(alive, timeout=timeout)


def _wait_for_process_ids(pids: list[int], timeout: float) -> None:
    processes: list[psutil.Process] = []
    for pid in pids:
        try:
            processes.append(psutil.Process(pid))
        except psutil.NoSuchProcess:
            continue
    if processes:
        psutil.wait_procs(processes, timeout=timeout)


async def _wait_for_asyncio_process(
    process: asyncio.subprocess.Process,
    timeout: float,
) -> None:
    """Wait without letting psutil reap asyncio's direct child process."""

    try:
        await asyncio.wait_for(asyncio.shield(process.wait()), timeout=timeout)
    except asyncio.TimeoutError:
        return


async def _terminate_asyncio_process(
    process: asyncio.subprocess.Process,
    timeout: float,
) -> None:
    """Terminate an asyncio-owned process while preserving its real exit code."""

    if process.returncode is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(asyncio.shield(process.wait()), timeout=timeout)
        return
    except asyncio.TimeoutError:
        pass
    try:
        process.kill()
    except ProcessLookupError:
        pass
    await process.wait()
