"""Strict firmware identity and deliberately limited release version rules."""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_BRAND = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_VERSION = re.compile(
    r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([a-z0-9][a-z0-9_-]{0,31}))?"
)
_COMPARISON = re.compile(
    r"(==|>=|<=|>|<)(v?(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))"
)


class FirmwareError(ValueError):
    """Invalid firmware metadata; no hardware operation may follow."""


# Inline thumbnails travel in bounded firmware manifests and Tauri requests.
MAX_FIRMWARE_ICON_BYTES = 16 * 1024


def firmware_icon(value: object) -> str:
    if value == "":
        return ""
    if not isinstance(value, str) or len(value) > 4 * ((MAX_FIRMWARE_ICON_BYTES + 2) // 3) + 32:
        raise FirmwareError("Invalid firmware thumbnail")
    prefix, separator, encoded = value.partition(",")
    if not separator or not prefix.startswith("data:image/") or not prefix.endswith(";base64"):
        raise FirmwareError("Expected an embedded firmware thumbnail")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise FirmwareError("Invalid firmware thumbnail encoding") from exc
    from watcherobot.distribution.marketplace_icons import image_data_url

    if len(data) > MAX_FIRMWARE_ICON_BYTES or image_data_url(data) != value:
        raise FirmwareError("Invalid firmware thumbnail format or size")
    return value


def firmware_id(value: object) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise FirmwareError("Invalid firmware ID")
    return value


def firmware_brand(value: object) -> str:
    if value == "":
        return ""
    if not isinstance(value, str) or _BRAND.fullmatch(value) is None:
        raise FirmwareError("Invalid firmware brand")
    return value


def version_key(value: object) -> tuple[int, int, int, str]:
    if not isinstance(value, str) or len(value) > 48:
        raise FirmwareError("Firmware version must use three release numbers")
    match = _VERSION.fullmatch(value)
    if match is None:
        raise FirmwareError("Firmware version must use three release numbers")
    return int(match[1]), int(match[2]), int(match[3]), match[4] or ""


def version_brand(value: object) -> str:
    return version_key(value)[3]


def version(value: object) -> tuple[int, int, int]:
    major, minor, patch, _ = version_key(value)
    return major, minor, patch


def validate_range(spec: object) -> str:
    if not isinstance(spec, str) or not spec or len(spec) > 256:
        raise FirmwareError("Invalid firmware version range")
    for part in spec.split(","):
        match = _COMPARISON.fullmatch(part.strip())
        if match is None:
            raise FirmwareError("Unsupported firmware version comparison")
        version(match[2])
    return spec


def contains(spec: str, candidate: str) -> bool:
    validate_range(spec)
    actual = version(candidate)
    for part in spec.split(","):
        match = _COMPARISON.fullmatch(part.strip())
        assert match is not None
        target = version(match[2])
        accepted = {
            "==": actual == target,
            ">=": actual >= target,
            "<=": actual <= target,
            ">": actual > target,
            "<": actual < target,
        }
        if not accepted[match[1]]:
            return False
    return True


@dataclass(frozen=True)
class FirmwareRequirement:
    mode: str
    firmware_id: str = ""
    version_spec: str = ""
    recommended_version: str = ""
    tested_versions: tuple[str, ...] = ()

    @classmethod
    def parse(cls, value: object) -> FirmwareRequirement | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise FirmwareError("requires_firmware must be an object")
        if value == {"mode": "not_required"}:
            return cls(mode="not_required")
        fields = {
            "mode",
            "firmware_id",
            "version_spec",
            "recommended_version",
            "tested_versions",
        }
        if set(value) != fields or value["mode"] != "required":
            raise FirmwareError("Invalid required firmware fields")
        identity = firmware_id(value["firmware_id"])
        spec = validate_range(value["version_spec"])
        recommended = value["recommended_version"]
        version(recommended)
        if not contains(spec, recommended):
            raise FirmwareError(
                "Recommended firmware is outside the compatibility range"
            )
        tested = value["tested_versions"]
        if not isinstance(tested, list) or len(tested) > 100:
            raise FirmwareError("tested_versions must be a bounded list")
        normalized = []
        for item in tested:
            if not contains(spec, item):
                raise FirmwareError(
                    "Tested firmware is outside the compatibility range"
                )
            normalized.append(version_key(item))
        if len(set(normalized)) != len(normalized):
            raise FirmwareError("Duplicate tested firmware version")
        return cls("required", identity, spec, recommended, tuple(tested))

    def accepts(self, identity: str, candidate: str) -> bool:
        return (
            self.mode == "required"
            and identity == self.firmware_id
            and contains(self.version_spec, candidate)
        )

    def to_dict(self) -> dict[str, object]:
        if self.mode == "not_required":
            return {"mode": self.mode}
        return {
            "mode": self.mode,
            "firmware_id": self.firmware_id,
            "version_spec": self.version_spec,
            "recommended_version": self.recommended_version,
            "tested_versions": list(self.tested_versions),
        }
