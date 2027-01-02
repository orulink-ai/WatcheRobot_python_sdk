"""In-memory LAN device discovery catalog.

Pure state container decoupled from UDP sockets and pairing sessions.
Entries come from unauthenticated ``discover.response`` datagrams and are
never treated as trusted identity until verified via account link or
on-device wheel confirmation.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from watcherobot.runtime.daemon.pairing.protocol import DiscoverResponse


DEFAULT_DISCOVERY_TTL_SECONDS = 30.0
DEFAULT_MAX_DISCOVERED_DEVICES = 64


@dataclass(frozen=True)
class DiscoveredDevice:
    device_id: str
    ip: str
    firmware_mode: str
    availability: str
    confirm_supported: bool
    interface_name: str | None
    local_ip: str | None
    last_seen_monotonic: float
    last_seen_ms: int

    def to_public_dict(self) -> dict[str, object]:
        return {
            "device_id": self.device_id,
            "ip": self.ip,
            "firmware_mode": self.firmware_mode,
            "availability": self.availability,
            "confirm_supported": self.confirm_supported,
            "last_seen_ms": self.last_seen_ms,
        }


class LanDiscoveryCatalog:
    """Short-lived deduplicated directory of LAN Watcher devices."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_DISCOVERY_TTL_SECONDS,
        max_devices: int = DEFAULT_MAX_DISCOVERED_DEVICES,
    ) -> None:
        if ttl_seconds <= 0 or max_devices <= 0:
            raise ValueError("ttl_seconds and max_devices must be positive")
        self._ttl_seconds = ttl_seconds
        self._max_devices = max_devices
        self._active_scan_ids: dict[str, float] = {}
        self._scan_devices: dict[str, dict[str, DiscoveredDevice]] = {}
        self._devices: dict[str, DiscoveredDevice] = {}

    def begin_scan(self, scan_id: str, *, now: float) -> None:
        self._prune(now)
        self._active_scan_ids[scan_id] = now + self._ttl_seconds
        self._scan_devices.setdefault(scan_id, {})
        while len(self._active_scan_ids) > 8:
            oldest = min(self._active_scan_ids, key=lambda key: self._active_scan_ids[key])
            self._active_scan_ids.pop(oldest, None)
            self._scan_devices.pop(oldest, None)

    def record(
        self,
        response: DiscoverResponse,
        *,
        peer_ip: str,
        interface_name: str | None,
        local_ip: str | None,
        now: float,
        wall_ms: int | None = None,
    ) -> bool:
        self._prune(now)
        if not peer_ip:
            return False
        expiry = self._active_scan_ids.get(response.scan_id)
        if expiry is None or now > expiry:
            return False
        if response.device_id not in self._devices and len(self._devices) >= self._max_devices:
            oldest_id = min(
                self._devices,
                key=lambda key: self._devices[key].last_seen_monotonic,
            )
            self._devices.pop(oldest_id, None)
        entry = DiscoveredDevice(
            device_id=response.device_id,
            ip=peer_ip,
            firmware_mode=response.firmware_mode,
            availability=response.availability,
            confirm_supported=response.confirm_supported,
            interface_name=interface_name,
            local_ip=local_ip,
            last_seen_monotonic=now,
            last_seen_ms=int(time.time() * 1000) if wall_ms is None else wall_ms,
        )
        self._devices[response.device_id] = entry
        self._scan_devices.setdefault(response.scan_id, {})[response.device_id] = entry
        return True

    def get(self, device_id: str, *, now: float) -> DiscoveredDevice | None:
        self._prune(now)
        return self._devices.get(device_id)

    def get_for_scan(
        self,
        device_id: str,
        scan_id: str,
        *,
        now: float,
    ) -> DiscoveredDevice | None:
        self._prune(now)
        scan_hits = self._scan_devices.get(scan_id)
        if scan_hits is None:
            return None
        return scan_hits.get(device_id)

    def list_devices_for_scan(
        self,
        scan_id: str,
        *,
        now: float,
    ) -> list[dict[str, object]]:
        self._prune(now)
        scan_hits = self._scan_devices.get(scan_id)
        if not scan_hits:
            return []
        ordered = sorted(
            scan_hits.values(),
            key=lambda item: (-item.last_seen_monotonic, item.device_id),
        )
        return [item.to_public_dict() for item in ordered]

    def list_devices(self, *, now: float) -> list[dict[str, object]]:
        self._prune(now)
        ordered = sorted(
            self._devices.values(),
            key=lambda item: (-item.last_seen_monotonic, item.device_id),
        )
        return [item.to_public_dict() for item in ordered]

    def clear(self) -> None:
        self._active_scan_ids.clear()
        self._scan_devices.clear()
        self._devices.clear()

    def _prune(self, now: float) -> None:
        expired_scans = [
            scan_id for scan_id, expires_at in self._active_scan_ids.items() if now > expires_at
        ]
        for scan_id in expired_scans:
            self._active_scan_ids.pop(scan_id, None)
            self._scan_devices.pop(scan_id, None)
        expired_devices = [
            device_id
            for device_id, entry in self._devices.items()
            if now - entry.last_seen_monotonic > self._ttl_seconds
        ]
        for device_id in expired_devices:
            self._devices.pop(device_id, None)
