"""Tests for optional bounded firmware cover_data_url metadata."""

from __future__ import annotations

import base64
import json
import pytest

from watcherobot.firmware.catalog import FirmwareRelease, parse_catalog
from watcherobot.firmware.contract import (
    MAX_FIRMWARE_COVER_BYTES,
    FirmwareError,
    firmware_cover,
)
from watcherobot.firmware.transfer import release_record


# Minimal valid 1x1 WebP image
VALID_WEBP = base64.b64decode(
    "UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="
)
VALID_COVER_DATA_URL = "data:image/webp;base64," + base64.b64encode(VALID_WEBP).decode(
    "ascii"
)


def test_firmware_cover_accepts_empty_and_valid_bounded_image() -> None:
    assert firmware_cover("") == ""
    assert firmware_cover(VALID_COVER_DATA_URL) == VALID_COVER_DATA_URL


def test_firmware_cover_rejects_invalid_and_oversized_payloads() -> None:
    with pytest.raises(FirmwareError):
        firmware_cover("https://example.com/cover.webp")
    with pytest.raises(FirmwareError):
        firmware_cover("data:image/webp;base64,not-valid-base64!!!")
    oversized = "data:image/png;base64," + base64.b64encode(
        b"\x89PNG\r\n\x1a\n" + b"\x00" * (MAX_FIRMWARE_COVER_BYTES + 16)
    ).decode("ascii")
    with pytest.raises(FirmwareError):
        firmware_cover(oversized)


def test_parse_catalog_supports_cover_data_url_and_remains_backward_compatible() -> None:
    base_entry = {
        "firmware_id": "watcher-snake",
        "version": "0.2.0",
        "repo_id": "orulink/WatcherRobot-Firmware-watcher-snake",
        "commit": "a" * 40,
        "size": 1024,
        "sha256": "b" * 64,
        "withdrawn": False,
        "asset_id": 1,
        "download_url": "https://gitee.com/orulink/WatcherRobot-Firmware-watcher-snake/releases/download/v0.2.0/firmware.zip",
    }
    doc = json.dumps(
        {
            "schema_version": 1,
            "firmwares": [
                base_entry,
                {
                    **base_entry,
                    "firmware_id": "watcher-dino",
                    "repo_id": "orulink/WatcherRobot-Firmware-watcher-dino",
                    "download_url": "https://gitee.com/orulink/WatcherRobot-Firmware-watcher-dino/releases/download/v0.2.0/firmware.zip",
                    "cover_data_url": VALID_COVER_DATA_URL,
                },
            ],
        }
    ).encode("utf-8")
    releases = parse_catalog(doc, provider="gitee")
    assert len(releases) == 2
    assert releases[0].cover_data_url == ""
    assert releases[1].cover_data_url == VALID_COVER_DATA_URL

    rec_without = release_record(releases[0])
    assert "cover_data_url" not in rec_without
    rec_with = release_record(releases[1])
    assert rec_with["cover_data_url"] == VALID_COVER_DATA_URL
