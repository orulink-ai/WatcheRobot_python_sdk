"""Durable daemon identity and local device bindings.

Persists ``<state root>/device-bindings.json`` atomically via ``.json.tmp`` +
``replace()`` with 0600 permissions:

- ``daemon_instance_id`` so restarted Daemons remain recognizable to devices,
- ``device`` (legacy v1 single-slot binding kept for 1.1 compatibility), and
- ``devices`` (v2 multi-device local bindings indexed by canonical ``WR-...``
  ``device_id`` for LAN discovery / wheel-confirm switching).

Version 1 files load transparently; deleting or corrupting the file regenerates
a fresh identity with empty bindings.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from dataclasses import dataclass, replace
from ipaddress import AddressValueError, IPv4Address
from pathlib import Path

from watcherobot.runtime.daemon.pairing.protocol import ACCOUNT_DEVICE_ID_PATTERN

_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_DEVICE_ID = ACCOUNT_DEVICE_ID_PATTERN
_STORE_VERSION = 1
_TARGET_MODES = frozenset({"desktop_link", "python_sdk"})


@dataclass(frozen=True)
class DeviceBinding:
    binding_secret: str
    target_mode: str
    last_peer_ip: str
    last_ws_port: int
    paired_at_ms: int | None = None
    last_connected_at_ms: int | None = None
    device_id: str | None = None


@dataclass(frozen=True)
class DeviceBindingsSnapshot:
    daemon_instance_id: str
    device: DeviceBinding | None
    devices: tuple[DeviceBinding, ...] = ()


class DeviceBindingsStore:
    """Own ``<state root>/device-bindings.json`` for one Runtime process."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / "device-bindings.json"

    def load(self) -> DeviceBindingsSnapshot:
        """Return the persisted identity, creating it on first use."""

        payload = self._read_payload()
        if payload is None:
            snapshot = DeviceBindingsSnapshot(
                daemon_instance_id=secrets.token_hex(16),
                device=None,
                devices=(),
            )
            self.write(snapshot)
            return snapshot
        return payload

    def write(self, snapshot: DeviceBindingsSnapshot) -> None:
        if _HEX32.fullmatch(snapshot.daemon_instance_id) is None:
            raise ValueError("daemon_instance_id must be 32 lowercase hex characters")
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        devices_payload = [_device_to_json(item, require_device_id=True) for item in snapshot.devices]
        payload: dict[str, object] = {
            "version": _STORE_VERSION,
            "daemon_instance_id": snapshot.daemon_instance_id,
            "device": _device_to_json(snapshot.device),
        }
        if devices_payload:
            payload["devices"] = devices_payload
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(temporary, flags, 0o600)
        try:
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                descriptor = -1
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        temporary.replace(self.path)

    def clear_device(self, *, now_ms: int | None = None) -> bool:
        """Forget the legacy single-slot device while keeping daemon identity."""

        del now_ms
        snapshot = self.load()
        if snapshot.device is None:
            return False
        self.write(replace(snapshot, device=None))
        return True

    def list_devices(self) -> tuple[DeviceBinding, ...]:
        return self.load().devices

    def get_device(self, device_id: str) -> DeviceBinding | None:
        if _DEVICE_ID.fullmatch(device_id) is None:
            return None
        for entry in self.load().devices:
            if entry.device_id == device_id:
                return entry
        return None

    def upsert_device(self, binding: DeviceBinding) -> DeviceBindingsSnapshot:
        """Insert or replace one local device binding indexed by ``device_id``.

        Compatibility note: the store keeps ``version = 1`` and mirrors the most
        recently used local device in ``device`` only for Daemon v1.2+ readers;
        downgrading to a pre-v1.2 Daemon is unsupported for multi-device entries
        (pre-v1.2 readers ignore unknown ``devices`` and do not consume ``device_id``).
        """

        if binding.device_id is None or _DEVICE_ID.fullmatch(binding.device_id) is None:
            raise ValueError("device_id must be a valid WR device identifier")
        snapshot = self.load()
        remaining = [item for item in snapshot.devices if item.device_id != binding.device_id]
        updated = replace(
            snapshot,
            device=binding,
            devices=tuple([binding, *remaining]),
        )
        self.write(updated)
        return updated

    def remove_device(self, device_id: str) -> bool:
        """Remove one remembered local device without disturbing others."""

        if _DEVICE_ID.fullmatch(device_id) is None:
            return False
        snapshot = self.load()
        remaining = tuple(item for item in snapshot.devices if item.device_id != device_id)
        legacy_removed = snapshot.device is not None and snapshot.device.device_id == device_id
        if len(remaining) == len(snapshot.devices) and not legacy_removed:
            return False
        next_legacy = remaining[0] if legacy_removed and remaining else (None if legacy_removed else snapshot.device)
        self.write(replace(snapshot, device=next_legacy, devices=remaining))
        return True

    def _read_payload(self) -> DeviceBindingsSnapshot | None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict) or raw.get("version") != _STORE_VERSION:
            return None
        instance_id = raw.get("daemon_instance_id")
        if not isinstance(instance_id, str) or _HEX32.fullmatch(instance_id) is None:
            return None
        raw_devices = raw.get("devices")
        devices: list[DeviceBinding] = []
        seen: set[str] = set()
        if isinstance(raw_devices, list):
            for entry in raw_devices:
                parsed = _device_from_json(entry, require_device_id=True)
                if parsed is not None and parsed.device_id is not None and parsed.device_id not in seen:
                    seen.add(parsed.device_id)
                    devices.append(parsed)
        return DeviceBindingsSnapshot(
            daemon_instance_id=instance_id,
            device=_device_from_json(raw.get("device")),
            devices=tuple(devices),
        )


def _device_to_json(
    device: DeviceBinding | None,
    *,
    require_device_id: bool = False,
) -> dict[str, object] | None:
    if device is None:
        return None
    if _HEX64.fullmatch(device.binding_secret) is None:
        raise ValueError("binding_secret must be 64 lowercase hex characters")
    if not _binding_metadata_valid(device.target_mode, device.last_peer_ip, device.last_ws_port):
        raise ValueError("device binding metadata is invalid")
    if require_device_id and (device.device_id is None or _DEVICE_ID.fullmatch(device.device_id) is None):
        raise ValueError("device_id must be a valid WR device identifier")
    if device.device_id is not None and _DEVICE_ID.fullmatch(device.device_id) is None:
        raise ValueError("device_id must be a valid WR device identifier")
    result: dict[str, object] = {
        "binding_secret": device.binding_secret,
        "target_mode": device.target_mode,
        "last_peer_ip": device.last_peer_ip,
        "last_ws_port": device.last_ws_port,
        "paired_at_ms": device.paired_at_ms,
        "last_connected_at_ms": device.last_connected_at_ms,
    }
    if device.device_id is not None:
        result["device_id"] = device.device_id
    return result


def _device_from_json(
    value: object,
    *,
    require_device_id: bool = False,
) -> DeviceBinding | None:
    if not isinstance(value, dict):
        return None
    try:
        secret = value["binding_secret"]
        target_mode = value["target_mode"]
        peer_ip = value["last_peer_ip"]
        ws_port = value["last_ws_port"]
    except KeyError:
        return None
    device_id = value.get("device_id")
    if device_id is not None:
        if not isinstance(device_id, str) or _DEVICE_ID.fullmatch(device_id) is None:
            return None
    elif require_device_id:
        return None
    if (
        not isinstance(secret, str)
        or _HEX64.fullmatch(secret) is None
        or not isinstance(target_mode, str)
        or not isinstance(peer_ip, str)
        or type(ws_port) is not int
        or not _binding_metadata_valid(target_mode, peer_ip, ws_port)
    ):
        return None
    return DeviceBinding(
        binding_secret=secret,
        target_mode=target_mode,
        last_peer_ip=peer_ip,
        last_ws_port=ws_port,
        paired_at_ms=_optional_int(value.get("paired_at_ms")),
        last_connected_at_ms=_optional_int(value.get("last_connected_at_ms")),
        device_id=device_id,
    )


def _optional_int(value: object) -> int | None:
    return value if type(value) is int else None


def _binding_metadata_valid(target_mode: str, peer_ip: str, ws_port: int) -> bool:
    if target_mode not in _TARGET_MODES or type(ws_port) is not int or not 1 <= ws_port <= 65535:
        return False
    try:
        IPv4Address(peer_ip)
    except (AddressValueError, ValueError):
        return False
    return True


def utc_now_ms() -> int:
    """Informational wall-clock milliseconds; never used for decisions."""

    return int(time.time() * 1000)
