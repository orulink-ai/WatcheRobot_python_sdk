"""Tests for mandatory icon/cover publication gates and marketplace fetch caching."""

from __future__ import annotations

import base64
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from PIL import Image

from watcherobot.distribution.hf_marketplace import HuggingFaceMarketplaceHubClient
from watcherobot.distribution.marketplace import load_official_marketplace
from watcherobot.distribution.ports import (
    AccessToken,
    CatalogDirectoryDocument,
)
from watcherobot.firmware import operations, platforms
from watcherobot.firmware.catalog import FirmwareRelease
from watcherobot.firmware.cli import run as run_firmware_cli
from watcherobot.firmware.contract import FirmwareError
from watcherobot.firmware.platforms import FirmwarePlatform
from watcherobot.firmware.publication import inspect_publication
from watcherobot.project.model import load_project

from tests.distribution.test_firmware_installation import (
    SAMPLE_FIRMWARE_COVER_DATA_URL,
    SAMPLE_FIRMWARE_ICON_DATA_URL,
    package as make_firmware_package,
    release_artifact,
)


def _png_bytes(color: tuple[int, int, int] = (20, 140, 180)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="PNG")
    return buf.getvalue()


def test_firmware_publication_requires_both_icon_and_cover(tmp_path: Path) -> None:
    missing_both = make_firmware_package(
        tmp_path / "no-visuals.zip", full=True, include_visuals=False
    )
    with pytest.raises(FirmwareError, match="icon_data_url.*cover_data_url"):
        inspect_publication(missing_both)

    # Full package with visuals passes
    with_visuals = make_firmware_package(
        tmp_path / "with-visuals.zip", full=True, include_visuals=True
    )
    info = inspect_publication(with_visuals)
    assert info.package.icon_data_url == SAMPLE_FIRMWARE_ICON_DATA_URL
    assert info.package.cover_data_url == SAMPLE_FIRMWARE_COVER_DATA_URL


def test_firmware_submit_requires_icon_path_and_cover_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, _ = release_artifact(tmp_path, full=True)
    monkeypatch.setattr(
        platforms, "acquire_package", lambda *a, **kw: tmp_path / "source.zip"
    )
    monkeypatch.setattr(
        platforms,
        "HuggingFacePublishHubClient",
        lambda: pytest.fail("Should reject missing icon_path/cover_path before catalog access"),
    )
    backend = FirmwarePlatform("huggingface")
    for missing in (
        replace(release, icon_path=""),
        replace(release, cover_path=""),
    ):
        with pytest.raises(FirmwareError, match="icon_path and cover_path"):
            backend.submit(missing, AccessToken("secret"), cache_root=tmp_path)


def test_firmware_project_json_and_cli_prepare_support_cover(tmp_path: Path) -> None:
    from tests.distribution.test_firmware_preparation import build

    project_root = tmp_path / "fw-proj"
    fw_dir = project_root / "firmware"
    fw_dir.mkdir(parents=True)
    build(fw_dir / "build")
    (fw_dir / "icon.png").write_bytes(_png_bytes((10, 20, 30)))
    (fw_dir / "cover.png").write_bytes(_png_bytes((40, 180, 90)))
    (project_root / "watcherobot.project.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "firmware",
                "firmware_path": "firmware",
            }
        ),
        encoding="utf-8",
    )
    (fw_dir / "firmware.project.json").write_text(
        json.dumps(
            {
                "id": "demo-fw",
                "name": "Demo FW",
                "version": "1.0.0",
                "description": "Demo firmware with icon and cover",
                "icon": "icon.png",
                "cover": "cover.png",
            }
        ),
        encoding="utf-8",
    )
    project = load_project(project_root)
    assert project.firmware_metadata is not None
    assert project.firmware_metadata["icon_data_url"].startswith("data:image/png;base64,")
    assert project.firmware_metadata["cover_data_url"].startswith("data:image/")

    # Also test CLI `firmware prepare --icon --cover`
    build_dir = build(tmp_path / "cli-build")
    icon_file = tmp_path / "cli-icon.png"
    cover_file = tmp_path / "cli-cover.png"
    icon_file.write_bytes(_png_bytes((5, 5, 5)))
    cover_file.write_bytes(_png_bytes((90, 90, 90)))
    args = SimpleNamespace(
        firmware_command="prepare",
        source=build_dir,
        cache_root=tmp_path / "prep-cache",
        id="cli-fw",
        name="CLI FW",
        version="1.2.3",
        description="Prepared via CLI",
        icon=icon_file,
        cover=cover_file,
        mode="full",
        application=None,
        jsonl=True,
    )
    assert run_firmware_cli(args) == 0


def test_marketplace_catalog_commit_short_circuit_and_incremental_entry_cache(
    tmp_path: Path,
) -> None:
    png = _png_bytes()
    commit_1 = "1" * 40
    commit_2 = "2" * 40
    commit_2_new = "3" * 40
    catalog_commit_a = "a" * 40
    catalog_commit_b = "b" * 40

    def _manifest(app_id: str, ver: str) -> bytes:
        return json.dumps(
            {
                "schema_version": 2,
                "id": app_id,
                "name": app_id,
                "version": ver,
                "requires_watcherobot": ">=0.1,<1.0",
                "dependencies": [],
                "supported_host_platforms": ["windows", "macos"],
                "description": "demo",
                "author": "dev",
                "icon": "icon.png",
                "images": ["cover.png"],
            }
        ).encode("utf-8")

    class CachingHub:
        def __init__(self) -> None:
            self.catalog_commit = catalog_commit_a
            self.entries = [
                ("alice/WatcherRobot-com.demo.one", commit_1),
                ("bob/WatcherRobot-com.demo.two", commit_2),
            ]
            self.latest_calls = 0
            self.dir_calls = 0
            self.file_calls: list[tuple[str, str, str]] = []

        def latest_catalog_commit(self, *, repo_id: str) -> str:
            self.latest_calls += 1
            return self.catalog_commit

        def read_public_catalog_directory(
            self, *, repo_id: str, prefix: str
        ) -> CatalogDirectoryDocument:
            self.dir_calls += 1
            return CatalogDirectoryDocument(
                commit=self.catalog_commit,
                files=tuple(
                    (
                        f"apps/{repo.split('WatcherRobot-', 1)[1]}.json",
                        json.dumps({"repo_id": repo, "commit": commit}).encode("utf-8"),
                    )
                    for repo, commit in self.entries
                ),
            )

        def read_repository_file(
            self, *, repo_id: str, commit: str, path: str
        ) -> bytes:
            self.file_calls.append((repo_id, commit, path))
            if path == "app.json":
                app_id = repo_id.split("WatcherRobot-", 1)[1]
                ver = "1.1.0" if commit == commit_2_new else "1.0.0"
                return _manifest(app_id, ver)
            return png

    hub = CachingHub()
    cache_dir = tmp_path / "mp-cache"

    # 1. Cold load: fetches catalog + both apps
    first = load_official_marketplace(
        provider="gitee", hub=hub, watcherobot_version="0.1.22", cache_root=cache_dir
    )
    assert len(first.applications) == 2
    assert hub.dir_calls == 1
    assert len(hub.file_calls) == 6

    # 2. Second load with unchanged catalog_commit: short-circuits with ZERO dir or file reads!
    hub.file_calls.clear()
    second = load_official_marketplace(
        provider="gitee", hub=hub, watcherobot_version="0.1.22", cache_root=cache_dir
    )
    assert second == first
    assert hub.dir_calls == 1
    assert hub.file_calls == []

    # 3. Incremental update: only app 2 changes commit -> app 1 hits immutable entry cache!
    hub.catalog_commit = catalog_commit_b
    hub.entries[1] = ("bob/WatcherRobot-com.demo.two", commit_2_new)
    third = load_official_marketplace(
        provider="gitee", hub=hub, watcherobot_version="0.1.22", cache_root=cache_dir
    )
    assert hub.dir_calls == 2
    assert [app.version for app in third.applications] == ["1.0.0", "1.1.0"]
    # Only app 2's 3 files were read; app 1 made 0 remote file requests!
    assert {repo for repo, _, _ in hub.file_calls} == {"bob/WatcherRobot-com.demo.two"}
    assert len(hub.file_calls) == 3


def test_hf_marketplace_deduplicates_space_commit_verification(tmp_path: Path) -> None:
    app_file = tmp_path / "app.json"
    app_file.write_bytes(b"{}")
    icon_file = tmp_path / "icon.png"
    icon_file.write_bytes(_png_bytes())
    cover_file = tmp_path / "cover.png"
    cover_file.write_bytes(_png_bytes())
    commit = "d" * 40
    calls: list[str] = []

    class FakeHfApi:
        def repo_exists(self, **kwargs: Any) -> bool:
            calls.append("repo_exists")
            return True

        def repo_info(self, **kwargs: Any) -> Any:
            calls.append("repo_info")
            return SimpleNamespace(sha=commit)

        def hf_hub_download(self, *, filename: str, **kwargs: Any) -> str:
            calls.append(f"download:{filename}")
            return str({"app.json": app_file, "icon.png": icon_file, "cover.png": cover_file}[filename])

    client = HuggingFaceMarketplaceHubClient(api_factory=lambda: FakeHfApi())
    client.read_repository_file(repo_id="alice/WatcherRobot-demo", commit=commit, path="app.json")
    client.read_repository_file(repo_id="alice/WatcherRobot-demo", commit=commit, path="icon.png")
    client.read_repository_file(repo_id="alice/WatcherRobot-demo", commit=commit, path="cover.png")

    # Verified only ONCE for all 3 files at the same immutable (repo_id, commit).
    assert calls == [
        "repo_exists",
        "repo_info",
        "download:app.json",
        "download:icon.png",
        "download:cover.png",
    ]


def test_firmware_store_hosted_image_cache_survives_catalog_commit_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str, str]] = []
    png = _png_bytes()

    class FakeGitRepo:
        def read_repository_file(self, *, repo_id: str, commit: str, path: str) -> bytes:
            calls.append((repo_id, commit, path))
            return png

    monkeypatch.setattr(
        "watcherobot.distribution.gitee_git.GiteeGitRepository",
        lambda: FakeGitRepo(),
    )

    first = operations._resolve_external_firmware_image(
        provider="gitee",
        repo_id="alice/WatcherRobot-Firmware-dino",
        commit="1" * 40,
        rel_path="firmwares/watcher-dino/assets/0.7.5/icon.png",
        cache_root=tmp_path,
        is_cover=False,
        catalog_repo_id="orulink-sz/watcherobot-app-store",
        catalog_commit="a" * 40,
    )
    assert first.startswith("data:image/png;base64,")
    assert len(calls) == 1

    # Different catalog_commit must still hit cache for the same immutable versioned asset path!
    second = operations._resolve_external_firmware_image(
        provider="gitee",
        repo_id="alice/WatcherRobot-Firmware-dino",
        commit="1" * 40,
        rel_path="firmwares/watcher-dino/assets/0.7.5/icon.png",
        cache_root=tmp_path,
        is_cover=False,
        catalog_repo_id="orulink-sz/watcherobot-app-store",
        catalog_commit="b" * 40,
    )
    assert second == first
    assert len(calls) == 1


def test_validate_application_icon_bytes_rejects_fake_gif_and_accepts_real_gif() -> None:
    from watcherobot.distribution.marketplace_icons import validate_application_icon_bytes

    assert validate_application_icon_bytes(b"GIF89a" + b"not-a-real-gif" * 20) is False

    buf = BytesIO()
    Image.new("RGB", (8, 8), (12, 180, 90)).save(buf, format="GIF")
    assert validate_application_icon_bytes(buf.getvalue()) is True


def test_gitee_prune_skips_locked_entries_and_cleans_abandoned_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import time
    from filelock import FileLock
    from watcherobot.distribution import gitee_git

    monkeypatch.setattr(gitee_git, "_MAX_CACHE_BYTES", 10)
    repo = gitee_git.GiteeGitRepository(cache_root=tmp_path)
    locks_dir = tmp_path / ".locks"
    locks_dir.mkdir(parents=True, exist_ok=True)

    keep = tmp_path / "keep-entry"
    locked = tmp_path / "locked-entry"
    unlocked = tmp_path / "unlocked-entry"
    abandoned = tmp_path / ".fetch-stale-123"
    for directory, age in ((keep, 0), (locked, 100), (unlocked, 200), (abandoned, 1200)):
        directory.mkdir()
        payload = directory / "blob.bin"
        payload.write_bytes(b"x" * 32)
        ts = time.time() - age
        os.utime(directory, (ts, ts))

    with FileLock(str(locks_dir / "locked-entry.lock"), timeout=5):
        repo._prune(keep)

    assert keep.is_dir()
    assert locked.is_dir()
    assert not unlocked.exists()
    assert not abandoned.exists()


def test_firmware_snapshot_requires_matching_sdk_version_and_catalog_json(
    tmp_path: Path,
) -> None:
    commit = "e" * 40
    operations._write_marketplace_snapshot(tmp_path, "gitee", commit, [{"firmware_id": "demo"}])
    # Missing catalog.json -> must not short-circuit
    assert operations._read_marketplace_snapshot(tmp_path, "gitee", commit) is None

    (tmp_path / "gitee" / "catalog.json").write_text('{"schema_version":1,"firmwares":[]}', encoding="utf-8")
    hit = operations._read_marketplace_snapshot(tmp_path, "gitee", commit)
    assert hit is not None
    assert hit["catalog_commit"] == commit

    # Mismatched watcherobot_version -> must not short-circuit
    snap_path = tmp_path / "gitee" / "marketplace_snapshot.json"
    snap_payload = json.loads(snap_path.read_text(encoding="utf-8"))
    snap_payload["watcherobot_version"] = "0.0.0-old"
    snap_path.write_text(json.dumps(snap_payload), encoding="utf-8")
    assert operations._read_marketplace_snapshot(tmp_path, "gitee", commit) is None
