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


def test_parse_catalog_directory_supports_external_cover_path_and_rejects_inline_data_url() -> None:
    from watcherobot.firmware.catalog import parse_catalog_directory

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
    files = (
        (
            "firmwares/watcher-snake/0.2.0.json",
            json.dumps({"schema_version": 2, "firmware": base_entry}).encode("utf-8"),
        ),
        (
            "firmwares/watcher-dino/0.2.0.json",
            json.dumps(
                {
                    "schema_version": 2,
                    "firmware": {
                        **base_entry,
                        "firmware_id": "watcher-dino",
                        "repo_id": "orulink/WatcherRobot-Firmware-watcher-dino",
                        "download_url": "https://gitee.com/orulink/WatcherRobot-Firmware-watcher-dino/releases/download/v0.2.0/firmware.zip",
                        "cover_path": "versions/0.2.0/cover.webp",
                    },
                }
            ).encode("utf-8"),
        ),
    )
    releases = parse_catalog_directory(files, provider="gitee")
    by_id = {r.firmware_id: r for r in releases}
    assert by_id["watcher-snake"].cover_path == ""
    assert by_id["watcher-dino"].cover_path == "versions/0.2.0/cover.webp"

    rec_without = release_record(by_id["watcher-snake"])
    assert "cover_path" not in rec_without
    assert "cover_data_url" not in rec_without
    rec_with = release_record(by_id["watcher-dino"])
    assert rec_with["cover_path"] == "versions/0.2.0/cover.webp"
    assert "cover_data_url" not in rec_with

    # Inline base64 cover_data_url is rejected in directory catalog entries
    inline_files = (
        (
            "firmwares/watcher-snake/0.2.0.json",
            json.dumps(
                {
                    "schema_version": 2,
                    "firmware": {**base_entry, "cover_data_url": VALID_COVER_DATA_URL},
                }
            ).encode("utf-8"),
        ),
    )
    with pytest.raises(FirmwareError):
        parse_catalog_directory(inline_files, provider="gitee")


def test_firmware_catalog_operation_deduplicates_default_visual_templates(tmp_path, monkeypatch) -> None:
    from watcherobot.distribution.visual_templates import (
        default_firmware_cover_data_url,
        default_firmware_icon_data_url,
    )
    from watcherobot.firmware import operations

    snake = FirmwareRelease(
        provider="gitee",
        firmware_id="watcher-snake",
        version="0.2.0",
        repo_id="orulink/WatcherRobot-Firmware-watcher-snake",
        commit="a" * 40,
        size=1024,
        sha256="b" * 64,
        withdrawn=False,
        name="Snake Game",
    )
    dino = FirmwareRelease(
        provider="gitee",
        firmware_id="watcher-dino",
        version="0.2.0",
        repo_id="orulink/WatcherRobot-Firmware-watcher-dino",
        commit="c" * 40,
        size=1024,
        sha256="d" * 64,
        withdrawn=False,
        name="Dino Runner",
        cover_data_url=VALID_COVER_DATA_URL,
    )

    class FakeBackend:
        def catalog(self):
            return "f" * 40, (snake, dino)

    monkeypatch.setattr(operations, "FirmwarePlatform", lambda _provider: FakeBackend())
    result = operations.execute(
        "marketplace",
        {},
        provider="gitee",
        cache_root=tmp_path / "cache",
        store_root=tmp_path,
        progress=lambda **_kw: None,
    )
    firmwares = result["firmwares"]
    assert len(firmwares) == 2
    assert firmwares[0]["visual_template_category"] == "games"
    assert firmwares[0]["icon_data_url"] == ""
    assert firmwares[0]["cover_data_url"] == ""
    assert firmwares[1]["visual_template_category"] == "games"
    assert firmwares[1]["cover_data_url"] == VALID_COVER_DATA_URL
    assert result["visual_templates"] == {
        "games": {
            "firmware_icon_data_url": default_firmware_icon_data_url("games"),
            "firmware_cover_data_url": default_firmware_cover_data_url("games"),
        }
    }
