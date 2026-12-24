"""Port conflict classification, Windows HTTP.sys diagnosis, and startup error I/O."""

from __future__ import annotations

import errno
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from watcherobot.runtime.background_process import CREATE_NO_WINDOW

DEFAULT_EXTERNAL_PORT = 8765
DEFAULT_EXTERNAL_PORT_FALLBACK_CANDIDATES: tuple[int, ...] = (
    18765,
    18766,
    18767,
    18768,
    18769,
    18770,
    18771,
    18772,
    18773,
    18774,
    18775,
    0,
)
STARTUP_ERROR_FILENAME = "last-startup-error.json"
RUNTIME_ERROR_MARKER_PREFIX = "WATCHER_RUNTIME_ERROR"

PortConflictKind = Literal["permission_denied", "address_in_use"]
PortProtocol = Literal["tcp", "udp"]
PortOwnerSource = Literal[
    "http_sys",
    "process",
    "windows_excluded_port_range",
    "unknown",
]

_WINERROR_ACCESS_DENIED = 10013
_WINERROR_ADDR_IN_USE = 10048
_NETSH_TIMEOUT_SECONDS = 3.0
_REQUEST_QUEUE_HEADER_RE = re.compile(
    r"^\s*(?:Request queue name|请求队列名称)\s*[:：]",
    re.IGNORECASE,
)
_URL_GROUP_HEADER_RE = re.compile(
    r"^\s*(?:URL group ID|URL\s*组\s*ID)\s*[:：]",
    re.IGNORECASE,
)
_URL_PORT_RE = re.compile(r"https?://[^/\s:]+:(\d+)(?:/|\b)", re.IGNORECASE)
_CONTROLLER_PID_RE = re.compile(
    r"(?:Controller process ID|控制器进程\s*ID)\s*[:：]\s*(\d+)",
    re.IGNORECASE,
)
_CONTROLLER_IMAGE_RE = re.compile(
    r"(?:Controller process image|控制器进程映像)\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
_PROCESS_IDS_HEADER_RE = re.compile(
    r"^\s*(?:Process IDs|进程\s*ID)\s*[:：]\s*$",
    re.IGNORECASE,
)
_EXCLUDED_RANGE_RE = re.compile(r"^\s*(\d+)\s+(\d+)\s*\*?\s*$")


@dataclass(frozen=True)
class PortConflictInfo:
    """Structured details for a local port bind failure."""

    port: int
    protocol: PortProtocol
    service: str
    error_kind: PortConflictKind
    winerror: int | None = None
    owner_pid: int | None = None
    owner_name: str | None = None
    owner_source: PortOwnerSource = "unknown"

    def summary(self) -> str:
        owner_bits: list[str] = []
        if self.owner_name:
            owner_bits.append(self.owner_name)
        if self.owner_pid is not None:
            owner_bits.append(f"PID {self.owner_pid}")
        if self.owner_source == "http_sys":
            owner_bits.append("HTTP.sys")
        elif self.owner_source == "windows_excluded_port_range":
            owner_bits.append("Windows excluded port range")
        owner_text = f" ({', '.join(owner_bits)})" if owner_bits else ""
        code_text = f", WinError {self.winerror}" if self.winerror is not None else ""
        return (
            f"Local port {self.port} ({self.protocol}, {self.service}) "
            f"is unavailable [{self.error_kind}{code_text}]{owner_text}"
        )

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": "port_conflict",
            "port": self.port,
            "protocol": self.protocol,
            "service": self.service,
            "error_kind": self.error_kind,
            "owner_source": self.owner_source,
            "message": self.summary(),
        }
        if self.winerror is not None:
            payload["winerror"] = self.winerror
        if self.owner_pid is not None:
            payload["owner_pid"] = self.owner_pid
        if self.owner_name:
            payload["owner_name"] = self.owner_name
        return payload


class RuntimePortConflictError(RuntimeError):
    """Raised when a required Daemon port cannot be bound."""

    def __init__(self, info: PortConflictInfo) -> None:
        self.info = info
        super().__init__(info.summary())


def classify_port_bind_error(
    exc: BaseException | None,
) -> tuple[PortConflictKind, int | None] | None:
    """Classify an OSError/PermissionError as a local port bind conflict."""
    if not isinstance(exc, OSError):
        return None
    raw_winerror = getattr(exc, "winerror", None)
    winerror = raw_winerror if isinstance(raw_winerror, int) else None
    if winerror == _WINERROR_ACCESS_DENIED:
        return ("permission_denied", _WINERROR_ACCESS_DENIED)
    if winerror == _WINERROR_ADDR_IN_USE:
        return ("address_in_use", _WINERROR_ADDR_IN_USE)
    if exc.errno == errno.EADDRINUSE:
        return ("address_in_use", winerror)
    if isinstance(exc, PermissionError) or exc.errno == errno.EACCES:
        return ("permission_denied", winerror)
    return None


def _basename_from_image(raw_image: str) -> str | None:
    cleaned = raw_image.strip().strip('"').strip("'")
    if not cleaned:
        return None
    parts = re.split(r"[\\/]", cleaned)
    name = parts[-1].strip()
    return name or None


def parse_netsh_http_servicestate(
    output: str,
    port: int,
) -> tuple[int | None, str | None] | None:
    """Extract (pid, process_name) owning an HTTP.sys URL reservation on `port`."""
    if not output or port <= 0:
        return None
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in output.splitlines():
        if _REQUEST_QUEUE_HEADER_RE.match(line):
            if current:
                blocks.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        blocks.append(current)
    if not blocks:
        blocks = [output.splitlines()]

    for block in blocks:
        queue_pids: list[int] = []
        reading_pids = False
        url_groups: list[list[str]] = []
        current_group: list[str] = []
        for line in block:
            stripped = line.strip()
            if reading_pids:
                if stripped.isdigit():
                    queue_pids.append(int(stripped))
                    continue
                if stripped:
                    reading_pids = False
            if _PROCESS_IDS_HEADER_RE.match(line):
                reading_pids = True
                continue
            if _URL_GROUP_HEADER_RE.match(line):
                if current_group:
                    url_groups.append(current_group)
                current_group = [line]
                continue
            if current_group:
                current_group.append(line)
        if current_group:
            url_groups.append(current_group)
        if not url_groups:
            url_groups = [block]

        for group in url_groups:
            matched_port = False
            controller_pid: int | None = None
            controller_name: str | None = None
            for line in group:
                for match in _URL_PORT_RE.finditer(line):
                    if int(match.group(1)) == port:
                        matched_port = True
                pid_match = _CONTROLLER_PID_RE.search(line)
                if pid_match:
                    controller_pid = int(pid_match.group(1))
                image_match = _CONTROLLER_IMAGE_RE.search(line)
                if image_match:
                    controller_name = _basename_from_image(image_match.group(1))
            if matched_port:
                pid = (
                    controller_pid
                    if controller_pid is not None
                    else (queue_pids[0] if queue_pids else None)
                )
                if pid is not None and controller_name is None:
                    controller_name = _process_name_for_pid(pid)
                return (pid, controller_name)
    return None


def parse_netsh_excluded_port_ranges(output: str, port: int) -> bool:
    """Return True if `port` falls inside a Windows TCP/UDP excluded port range."""
    if not output or port <= 0:
        return False
    for line in output.splitlines():
        match = _EXCLUDED_RANGE_RE.match(line)
        if not match:
            continue
        start_port = int(match.group(1))
        end_port = int(match.group(2))
        if start_port <= port <= end_port:
            return True
    return False


def _process_name_for_pid(pid: int) -> str | None:
    if pid <= 0:
        return None
    try:
        import psutil

        name = psutil.Process(pid).name()
        return name.strip() or None
    except Exception:
        return None


def _collect_psutil_connections(
    psutil_mod: Any,
    kind: str,
) -> list[tuple[int | None, Any]]:
    try:
        return [
            (getattr(conn, "pid", None), conn)
            for conn in psutil_mod.net_connections(kind=kind)
        ]
    except psutil_mod.AccessDenied:
        # On macOS (and restricted Unix), system-wide net_connections() requires root,
        # while per-process inspection succeeds for every process owned by the current user.
        collected: list[tuple[int | None, Any]] = []
        for proc in psutil_mod.process_iter():
            inspect_connections = getattr(proc, "net_connections", None)
            if inspect_connections is None:
                inspect_connections = getattr(proc, "connections", None)
            if inspect_connections is None:
                continue
            try:
                proc_conns = inspect_connections(kind=kind)
            except (
                psutil_mod.AccessDenied,
                psutil_mod.NoSuchProcess,
                psutil_mod.ZombieProcess,
            ):
                continue
            for conn in proc_conns:
                collected.append((proc.pid, conn))
        return collected


def _find_psutil_port_owner(
    port: int,
    protocol: PortProtocol,
) -> tuple[int | None, str | None]:
    try:
        import psutil

        kind = "tcp" if protocol == "tcp" else "udp"
        connections = _collect_psutil_connections(psutil, kind)
    except Exception:
        return (None, None)

    system_pid: int | None = None
    for pid, conn in connections:
        laddr = getattr(conn, "laddr", None)
        if not laddr or getattr(laddr, "port", None) != port:
            continue
        if protocol == "tcp" and getattr(conn, "status", None) != psutil.CONN_LISTEN:
            continue
        if not isinstance(pid, int) or pid <= 0:
            continue
        if os.name == "nt" and pid == 4:
            system_pid = 4
            continue
        return (pid, _process_name_for_pid(pid))
    if system_pid is not None:
        return (system_pid, "System")
    return (None, None)


def _run_netsh(args: list[str]) -> str:
    if os.name != "nt":
        return ""
    try:
        completed = subprocess.run(
            ["netsh", *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_NETSH_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
        return completed.stdout or ""
    except Exception:
        return ""


def diagnose_port_conflict(
    port: int,
    *,
    protocol: PortProtocol = "tcp",
    service: str = "unknown",
    exc: BaseException | None = None,
) -> PortConflictInfo:
    """Inspect local sockets and Windows HTTP.sys reservations for a port conflict."""
    classified = classify_port_bind_error(exc)
    error_kind: PortConflictKind = classified[0] if classified is not None else "address_in_use"
    raw_winerror = getattr(exc, "winerror", None)
    winerror: int | None = (
        classified[1]
        if classified is not None
        else (raw_winerror if isinstance(raw_winerror, int) else None)
    )

    owner_pid, owner_name = _find_psutil_port_owner(port, protocol)
    owner_source: PortOwnerSource = "unknown"

    if owner_pid is not None and not (os.name == "nt" and owner_pid == 4):
        owner_source = "process"
    elif os.name == "nt" and protocol == "tcp":
        http_owner = parse_netsh_http_servicestate(
            _run_netsh(["http", "show", "servicestate"]),
            port,
        )
        if http_owner is not None:
            owner_pid, owner_name = http_owner
            owner_source = "http_sys"
        elif parse_netsh_excluded_port_ranges(
            _run_netsh(["interface", "ipv4", "show", "excludedportrange", "protocol=tcp"]),
            port,
        ):
            owner_source = "windows_excluded_port_range"
            if owner_pid == 4:
                owner_pid = None
                owner_name = None
    elif os.name == "nt" and protocol == "udp":
        if parse_netsh_excluded_port_ranges(
            _run_netsh(["interface", "ipv4", "show", "excludedportrange", "protocol=udp"]),
            port,
        ):
            owner_source = "windows_excluded_port_range"

    return PortConflictInfo(
        port=port,
        protocol=protocol,
        service=service,
        error_kind=error_kind,
        winerror=winerror,
        owner_pid=owner_pid,
        owner_name=owner_name,
        owner_source=owner_source,
    )


def format_runtime_error_marker(payload: dict[str, Any]) -> str:
    """Build a single-line machine-readable marker safe for stderr propagation."""
    code = str(payload.get("code") or "startup_failed")
    compact = {
        key: payload[key]
        for key in (
            "port",
            "protocol",
            "service",
            "error_kind",
            "winerror",
            "owner_pid",
            "owner_name",
            "owner_source",
        )
        if key in payload and payload[key] is not None
    }
    return f"{RUNTIME_ERROR_MARKER_PREFIX}:{code}:{json.dumps(compact, ensure_ascii=False, separators=(',', ':'))}"


def write_startup_error(
    state_root: Path,
    *,
    launch_id: str | None,
    error: BaseException,
) -> None:
    """Persist the latest structured startup error for the parent launcher."""
    if not launch_id:
        return
    if isinstance(error, RuntimePortConflictError):
        payload = error.info.to_payload()
    else:
        return
    payload["launch_id"] = launch_id
    path = Path(state_root) / STARTUP_ERROR_FILENAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError:
        pass


def clear_startup_error(state_root: Path) -> None:
    path = Path(state_root) / STARTUP_ERROR_FILENAME
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def read_startup_error(
    state_root: Path,
    *,
    launch_id: str | None,
) -> dict[str, Any] | None:
    """Read a structured startup error matching `launch_id`, if present."""
    if not launch_id:
        return None
    path = Path(state_root) / STARTUP_ERROR_FILENAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("launch_id") != launch_id:
        return None
    return raw
