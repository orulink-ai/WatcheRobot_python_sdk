"""Cross-module brand isolation, legacy idempotency, and preparation tests."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import struct

import pytest

from watcherobot.firmware.catalog import FirmwareRelease, parse_catalog, resolve_release
from watcherobot.firmware.contract import FirmwareError, FirmwareRequirement
from watcherobot.firmware.package import inspect_package
from watcherobot.firmware.preparation import prepare_package
from watcherobot.firmware.status import firmware_status
from watcherobot.firmware.transfer import verify_identity
from tests.distribution.test_firmware_contract import make_package
from tests.distribution.test_firmware_installation import table, valid_image


def _make_release(version_str: str, *, firmware_id: str = "com.example.firmware", size: int = 1024, sha256: str = "a" * 64) -> FirmwareRelease:
    return FirmwareRelease(
        provider="huggingface",
        firmware_id=firmware_id,
        version=version_str,
        repo_id="orulink/WatcherRobot-Firmware-demo",
        commit="b" * 40,
        size=size,
        sha256=sha256,
        withdrawn=False,
        path=f"releases/{version_str}/firmware.zip",
        publisher_kind="official",
        ota_supported=True,
    )


def test_catalog_and_resolve_release_isolate_same_semver_across_brands():
    doc = {
        "schema_version": 1,
        "firmwares": [
            {
                "firmware_id": "com.example.firmware",
                "version": "2.3.11",
                "repo_id": "orulink/WatcherRobot-Firmware-demo",
                "commit": "b" * 40,
                "path": "releases/2.3.11/firmware.zip",
                "size": 1024,
                "sha256": "a" * 64,
                "withdrawn": False,
            },
            {
                "firmware_id": "com.example.firmware",
                "version": "2.3.11-joby",
                "repo_id": "orulink/WatcherRobot-Firmware-demo",
                "commit": "c" * 40,
                "path": "releases/2.3.11-joby/firmware.zip",
                "size": 2048,
                "sha256": "d" * 64,
                "withdrawn": False,
            },
        ],
    }
    releases = parse_catalog(json.dumps(doc).encode("utf-8"), provider="huggingface")
    assert [item.version for item in releases] == ["2.3.11", "2.3.11-joby"]

    req_joby = FirmwareRequirement.parse(
        {
            "mode": "required",
            "firmware_id": "com.example.firmware",
            "version_spec": ">=2.0.0,<3.0.0",
            "recommended_version": "2.3.11-joby",
            "tested_versions": ["2.3.11-joby"],
        }
    )
    assert resolve_release(req_joby, releases, provider="huggingface").version == "2.3.11-joby"

    req_default = FirmwareRequirement.parse(
        {
            "mode": "required",
            "firmware_id": "com.example.firmware",
            "version_spec": ">=2.0.0,<3.0.0",
            "recommended_version": "2.3.11",
            "tested_versions": ["2.3.11"],
        }
    )
    assert resolve_release(req_default, releases, provider="huggingface").version == "2.3.11"


def test_status_and_transfer_reject_cross_brand_version_confusion(tmp_path):
    default_rel = _make_release("2.3.11")
    joby_rel = _make_release("2.3.11-joby")

    # Device reporting v2.3.11-joby must NOT match official standard 2.3.11 release.
    only_default = firmware_status(
        {"firmware_id": "com.example.firmware", "firmware_version": "v2.3.11-joby", "observed_at": 100.0},
        (default_rel,),
        now=105.0,
    )
    assert only_default["runtime_version_verified"] is True
    assert only_default["official"] is False

    # With matching 2.3.11-joby release, official/ota status resolves cleanly.
    with_joby = firmware_status(
        {"firmware_id": "com.example.firmware", "firmware_version": "v2.3.11-joby", "observed_at": 100.0},
        (default_rel, joby_rel),
        now=105.0,
    )
    assert with_joby["official"] is True
    assert with_joby["ota_allowed"] is True

    # verify_identity rejects cross-brand mismatch even when size & sha256 match.
    pkg_path = tmp_path / "std.zip"
    make_package(pkg_path)
    pkg = inspect_package(pkg_path)
    matching = _make_release("v1.0.0", size=pkg.size, sha256=pkg.sha256)
    verify_identity(pkg, matching)
    mismatched_brand = _make_release("1.0.0-joby", size=pkg.size, sha256=pkg.sha256)
    with pytest.raises(FirmwareError, match="does not match"):
        verify_identity(pkg, mismatched_brand)


def test_legacy_publication_metadata_remains_idempotent_without_brand_key(tmp_path):
    from watcherobot.firmware.platforms import _same_publication_metadata

    pkg_path = tmp_path / "legacy.zip"
    make_package(pkg_path)
    pkg = inspect_package(pkg_path)
    current = asdict(pkg)
    assert current["brand"] == ""

    legacy_remote = dict(current)
    legacy_remote.pop("brand")
    assert _same_publication_metadata(
        json.dumps(legacy_remote).encode("utf-8"),
        json.dumps(current).encode("utf-8"),
    )

    branded_current = dict(current, brand="joby", version="1.0.0-joby")
    assert not _same_publication_metadata(
        json.dumps(legacy_remote).encode("utf-8"),
        json.dumps(branded_current).encode("utf-8"),
    )


def test_operations_selected_isolates_same_semver_across_brands():
    from watcherobot.firmware.operations import _selected

    releases = (_make_release("2.3.11"), _make_release("2.3.11-joby"))
    chosen = _selected({"firmware_id": "com.example.firmware", "version": "v2.3.11-joby"}, releases)
    assert chosen.version == "2.3.11-joby"
    chosen_std = _selected({"firmware_id": "com.example.firmware", "version": "2.3.11"}, releases)
    assert chosen_std.version == "2.3.11"


def test_prepare_package_preserves_and_accepts_brand_metadata(tmp_path):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    img = valid_image()
    pt = table()
    (build_dir / "bootloader.bin").write_bytes(img)
    (build_dir / "partition-table.bin").write_bytes(pt)
    (build_dir / "app.bin").write_bytes(img)
    (build_dir / "project_description.json").write_text(
        json.dumps({"project_name": "watcher-joby", "project_version": "2.3.11-joby"})
    )
    (build_dir / "flasher_args.json").write_text(
        json.dumps(
            {
                "extra_esptool_args": {"chip": "esp32s3"},
                "flash_settings": {"flash_size": "32MB", "flash_mode": "dio", "flash_freq": "80m"},
                "flash_files": {
                    "0x0": "bootloader.bin",
                    "0x8000": "partition-table.bin",
                    "0x20000": "app.bin",
                },
            }
        )
    )
    (build_dir / "firmware.json").write_text(
        json.dumps({"id": "watcherobot-joby-joyinside", "version": "2.3.11-joby", "brand": "joby"})
    )

    prepared = prepare_package(build_dir, tmp_path / "out")
    pkg = inspect_package(Path(prepared["package_path"]))
    assert pkg.brand == "joby"
    assert pkg.version == "2.3.11-joby"

    # Explicit metadata override with brand also works.
    prepared2 = prepare_package(
        build_dir,
        tmp_path / "out2",
        metadata={"brand": "acme", "version": "2.3.12-acme"},
    )
    pkg2 = inspect_package(Path(prepared2["package_path"]))
    assert pkg2.brand == "acme"
    assert pkg2.version == "2.3.12-acme"
