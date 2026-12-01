"""Process entrypoint for the single per-user SDK Runtime."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from watcherobot.runtime.daemon.control.rest import RuntimeInstanceGroup
    from watcherobot.runtime.daemon.runtime import DaemonRuntime
from watcherobot.runtime.daemon.instance import (
    RuntimeAlreadyRunningError,
    RuntimeInstanceLock,
    RuntimeProcessState,
    RuntimeStateStore,
    default_runtime_instance_root,
    default_runtime_state_root,
    runtime_instance_id,
    system_runtime_instance_root,
    system_runtime_state_root,
)
from watcherobot.runtime.daemon.pairing.bindings_store import DeviceBindingsStore
from watcherobot.runtime.daemon.port_diagnostics import (
    DEFAULT_EXTERNAL_PORT,
    clear_startup_error,
    write_startup_error,
)


def __getattr__(name: str) -> Any:
    if name == "DaemonRuntime":
        from watcherobot.runtime.daemon.runtime import DaemonRuntime

        return DaemonRuntime
    raise AttributeError(name)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="watcherobot-runtime")
    parser.add_argument(
        "--prepare-bundle",
        type=Path,
        help="Publish an immutable shared bundle and print its path; do not start a Daemon",
    )
    parser.add_argument("--ensure-shared", action="store_true")
    parser.add_argument("--activate-shared", action="store_true")
    parser.add_argument("--stop-shared", action="store_true")
    parser.add_argument("--describe-runtime", action="store_true")
    parser.add_argument("--check-runtime", action="store_true")
    parser.add_argument("--begin-installation", nargs=2, metavar=("PID", "HANDSHAKE"))
    parser.add_argument(
        "--guard-installation",
        nargs=2,
        metavar=("PID", "HANDSHAKE"),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--state-root",
        type=Path,
        default=default_runtime_state_root(),
    )
    parser.add_argument(
        "--instance-root",
        type=Path,
        default=default_runtime_instance_root(),
        help=(
            "per-user coordination directory shared by all Runtime launchers; "
            "changing it bypasses the default single-instance group"
        ),
    )
    parser.add_argument(
        "--control-port",
        type=int,
        default=int(os.environ.get("WATCHER_RUNTIME_CONTROL_PORT", "8767")),
    )
    parser.add_argument(
        "--external-port",
        type=int,
        default=int(os.environ.get("WATCHER_RUNTIME_EXTERNAL_PORT", str(DEFAULT_EXTERNAL_PORT))),
    )
    parser.add_argument(
        "--strict-external-port",
        action="store_true",
        help="Disable automatic fallback when the default external port 8765 is occupied",
    )
    parser.add_argument(
        "--pairing-port",
        type=int,
        default=int(os.environ.get("WATCHER_RUNTIME_PAIRING_PORT", "37021")),
    )
    parser.add_argument(
        "--preview-udp-port",
        type=int,
        default=int(os.environ.get("WATCHER_RUNTIME_PREVIEW_UDP_PORT", "37022")),
    )
    parser.add_argument("--managed-app-root", type=Path)
    parser.add_argument("--bundled-resource-root", type=Path)
    parser.add_argument("--source-default-application-root", type=Path)
    parser.add_argument("--source-default-launcher", type=Path)
    return parser


def _should_fallback_external_port(args: argparse.Namespace) -> bool:
    if getattr(args, "strict_external_port", False):
        return False
    if os.environ.get("WATCHER_RUNTIME_EXTERNAL_PORT", "").strip():
        return False
    return int(args.external_port) == DEFAULT_EXTERNAL_PORT


def _validate_source_default_options(args: argparse.Namespace) -> None:
    has_application_root = args.source_default_application_root is not None
    has_launcher = args.source_default_launcher is not None
    if has_application_root != has_launcher:
        raise ValueError(
            "--source-default-application-root and "
            "--source-default-launcher must be provided together"
        )


async def run_runtime(args: argparse.Namespace) -> int:
    # Bundle publication and identity probes do not need the server dependency tree.
    runtime_type = getattr(sys.modules[__name__], "DaemonRuntime")
    # Keep programmatic callers subject to the same invariant as the CLI.
    _validate_source_default_options(args)
    state_root = Path(args.state_root).resolve()
    instance_root = Path(args.instance_root).resolve()
    system_instance_root = system_runtime_instance_root().resolve()
    if instance_root == system_instance_root:
        # The shared coordination lock must remain first for every default-group
        # launcher.  Acquiring it before compatibility locks prevents cycles
        # between launchers that use different private state roots.
        lock_roots = tuple(
            dict.fromkeys(
                (instance_root, system_runtime_state_root().resolve(), state_root)
            )
        )
    else:
        lock_roots = (instance_root,)
    instance_group: RuntimeInstanceGroup = (
        "default" if instance_root == system_instance_root else "isolated"
    )
    instance_id = runtime_instance_id(instance_root)
    state_roots = (
        tuple(dict.fromkeys((*lock_roots, state_root)))
        if instance_group == "default"
        else (instance_root,)
    )
    instance_locks = [RuntimeInstanceLock(root / "runtime.lock") for root in lock_roots]
    state_stores = [RuntimeStateStore(root) for root in state_roots]
    acquired_locks: list[RuntimeInstanceLock] = []

    def release_acquired_locks() -> list[BaseException]:
        errors: list[BaseException] = []
        for acquired_lock in reversed(acquired_locks):
            try:
                acquired_lock.release()
            except BaseException as exc:
                errors.append(exc)
        return errors

    try:
        for instance_lock in instance_locks:
            instance_lock.acquire()
            acquired_locks.append(instance_lock)
    except RuntimeAlreadyRunningError:
        release_errors = release_acquired_locks()
        if release_errors:
            raise release_errors[0]
        return 3
    except BaseException:
        release_acquired_locks()
        raise

    runtime: DaemonRuntime | None = None
    published_state: RuntimeProcessState | None = None
    published_stores: list[RuntimeStateStore] = []
    try:
        runtime = runtime_type(
            application_dir=state_root / "unselected",
            current_app=None,
            external_port=args.external_port,
            external_port_fallback=_should_fallback_external_port(args),
            control_port=args.control_port,
            pairing_udp_port=args.pairing_port,
            preview_udp_port=args.preview_udp_port,
            application_log_dir=state_root / "logs" / "applications",
            daemon_log_path=state_root / "logs" / "daemon.jsonl",
            device_bindings_store=DeviceBindingsStore(state_root),
            managed_app_root=(
                Path(args.managed_app_root).resolve()
                if args.managed_app_root is not None
                else state_root / "application-store"
            ),
            bundled_resource_root=(
                Path(args.bundled_resource_root).resolve()
                if args.bundled_resource_root is not None
                else state_root / "bundled-resources"
            ),
            source_default_application_root=(
                Path(args.source_default_application_root).resolve()
                if args.source_default_application_root is not None
                else None
            ),
            source_default_launcher_executable=(
                Path(os.path.abspath(args.source_default_launcher))
                if args.source_default_launcher is not None
                else None
            ),
            instance_group=instance_group,
            instance_id=instance_id,
        )
        loop = asyncio.get_running_loop()

        def request_shutdown() -> None:
            if runtime is not None:
                loop.call_soon_threadsafe(runtime.request_shutdown)

        for signal_number in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(
                    signal_number,
                    lambda _signum, _frame: request_shutdown(),
                )
            except (OSError, ValueError):
                pass

        try:
            await runtime.start()
        except Exception as exc:
            write_startup_error(
                state_root,
                launch_id=os.environ.get("WATCHER_RUNTIME_LAUNCH_ID"),
                error=exc,
            )
            runtime.logs.record(
                f"Daemon Runtime startup failed ({type(exc).__name__}: {exc})"
            )
            raise
        clear_startup_error(state_root)
        runtime_metadata = runtime.runtime_metadata()
        state = RuntimeProcessState(
            pid=int(runtime_metadata["pid"]),
            control_url=runtime.control_server.base_url,
            external_url=str(runtime_metadata["external_url"]),
            started_at=float(runtime_metadata["started_at"]),
        )
        published_state = state
        for state_store in state_stores:
            state_store.write(state)
            published_stores.append(state_store)
        await runtime.wait_for_shutdown()
        return 0
    finally:
        original_error = sys.exc_info()[1]
        cleanup_errors: list[BaseException] = []
        if runtime is not None:
            try:
                await runtime.stop()
            except BaseException as exc:
                cleanup_errors.append(exc)
        if published_state is not None:
            for state_store in published_stores:
                try:
                    state_store.remove_if_matches(published_state)
                except BaseException as exc:
                    cleanup_errors.append(exc)
        cleanup_errors.extend(release_acquired_locks())
        if original_error is None and cleanup_errors:
            raise cleanup_errors[0]


def main(argv: list[str] | None = None) -> int:
    from watcherobot.runtime.stdio import configure_runtime_stdio
    from watcherobot.runtime.windows_paths import configure_frozen_native_paths

    configure_runtime_stdio()
    configure_frozen_native_paths()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.begin_installation or args.guard_installation:
        from watcherobot.runtime.installation import begin_installation, guard_installer

        owner, handshake = args.begin_installation or args.guard_installation
        operation = begin_installation if args.begin_installation else guard_installer
        operation(int(owner), Path(handshake))
        return 0
    if args.stop_shared or args.ensure_shared or args.activate_shared:
        os.environ["WATCHER_RUNTIME_CONTROL_PORT"] = str(args.control_port)
    if args.describe_runtime or args.check_runtime:
        from watcherobot.runtime.identity import runtime_identity

        if args.check_runtime:
            from watcherobot.runtime.daemon.runtime import DaemonRuntime as _DaemonRuntime

            del _DaemonRuntime
        print(json.dumps(runtime_identity()))
        return 0
    if args.stop_shared:
        from watcherobot.runtime.manager import stop_shared_runtime

        os.environ["WATCHER_RUNTIME_INSTANCE_ROOT"] = str(args.instance_root.resolve())
        os.environ["WATCHER_RUNTIME_STATE_ROOT"] = str(args.state_root.resolve())
        stop_shared_runtime(args.state_root.resolve())
        return 0
    if args.prepare_bundle is not None:
        from watcherobot.runtime.repository import prepare_bundle

        print(prepare_bundle(args.prepare_bundle))
        return 0
    if args.ensure_shared or args.activate_shared:
        from watcherobot.runtime.manager import ensure_command

        os.environ["WATCHER_RUNTIME_INSTANCE_ROOT"] = str(args.instance_root.resolve())
        os.environ["WATCHER_RUNTIME_STATE_ROOT"] = str(args.state_root.resolve())
        forwarded = [
            value
            for value in (argv if argv is not None else sys.argv[1:])
            if value not in ("--ensure-shared", "--activate-shared")
        ]
        command = [sys.executable]
        if not getattr(sys, "frozen", False):
            command.extend(["-m", "watcherobot.runtime.daemon"])
        ensure_command(
            command + forwarded,
            activate=args.activate_shared,
            force=False,
            state_root=args.state_root,
        )
        return 0
    try:
        # Convert the invariant failure into an actionable argparse message.
        _validate_source_default_options(args)
    except ValueError as exc:
        parser.error(str(exc))
    return asyncio.run(run_runtime(args))


if __name__ == "__main__":
    sys.exit(main())
