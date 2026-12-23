"""Strict firmware identity and deliberately limited release version rules."""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_BRAND_PART = r"[a-z0-9][a-z0-9_-]{0,31}"
_BRAND = re.compile(_BRAND_PART)
_VERSION = re.compile(
    rf"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-({_BRAND_PART}))?"
)
_COMPARISON = re.compile(
    rf"(==|>=|<=|>|<)(v?(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-{_BRAND_PART})?)"
)


class FirmwareError(ValueError):
    """Invalid firmware metadata; no hardware operation may follow."""


# Inline thumbnails travel in bounded firmware manifests and Tauri requests.
MAX_FIRMWARE_ICON_BYTES = 16 * 1024
MAX_FIRMWARE_COVER_BYTES = 160 * 1024


def _firmware_inline_image(value: object, *, max_bytes: int, label: str) -> str:
    if value == "":
        return ""
    if not isinstance(value, str) or len(value) > 4 * ((max_bytes + 2) // 3) + 32:
        raise FirmwareError(f"Invalid firmware {label}")
    prefix, separator, encoded = value.partition(",")
    if not separator or not prefix.startswith("data:image/") or not prefix.endswith(";base64"):
        raise FirmwareError(f"Expected an embedded firmware {label}")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise FirmwareError(f"Invalid firmware {label} encoding") from exc
    from watcherobot.distribution.marketplace_icons import image_data_url

    if len(data) > max_bytes or image_data_url(data) != value:
        raise FirmwareError(f"Invalid firmware {label} format or size")
    return value


def firmware_icon(value: object) -> str:
    return _firmware_inline_image(value, max_bytes=MAX_FIRMWARE_ICON_BYTES, label="thumbnail")


def firmware_cover(value: object) -> str:
    return _firmware_inline_image(value, max_bytes=MAX_FIRMWARE_COVER_BYTES, label="cover")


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


def normalize_version(value: object) -> str:
    major, minor, patch, brand_suffix = version_key(value)
    base = f"{major}.{minor}.{patch}"
    return f"{base}-{brand_suffix}" if brand_suffix else base


def validate_brand_version(brand: object, raw_version: object) -> str:
    normalized_brand = firmware_brand(brand)
    suffix = version_brand(raw_version)
    if (
        suffix == "default"
        or (normalized_brand in ("", "default") and suffix)
        or (normalized_brand not in ("", "default") and suffix != normalized_brand)
    ):
        raise FirmwareError("Firmware version brand suffix disagrees with manifest brand")
    return normalized_brand


def validate_range(spec: object) -> str:
    if not isinstance(spec, str) or not spec or len(spec) > 256:
        raise FirmwareError("Invalid firmware version range")
    for part in spec.split(","):
        match = _COMPARISON.fullmatch(part.strip())
        if match is None:
            raise FirmwareError("Unsupported firmware version comparison")
        version_key(match[2])
    return spec


def contains(spec: str, candidate: str) -> bool:
    validate_range(spec)
    actual_key = version_key(candidate)
    actual = actual_key[:3]
    for part in spec.split(","):
        match = _COMPARISON.fullmatch(part.strip())
        assert match is not None
        target_key = version_key(match[2])
        target = target_key[:3]
        if match[1] == "==":
            if actual_key != target_key:
                return False
            continue
        if target_key[3] and actual_key[3] != target_key[3]:
            return False
        accepted = {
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
