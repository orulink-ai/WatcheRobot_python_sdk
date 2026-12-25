from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from watcherobot.distribution.catalog_submission import parse_catalog_directory_entries
from watcherobot.distribution.gitee_repository import GiteeRepository
from watcherobot.distribution.ports import AccessToken
from watcherobot.firmware.catalog import parse_catalog_directory
from watcherobot.firmware.operations import _resolve_external_firmware_image

_ONE_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aU9sAAAAASUVORK5CYII="
)
_ONE_PIXEL_DATA_URL = "data:image/png;base64," + base64.b64encode(_ONE_PIXEL_PNG).decode("ascii")
_COMMIT_A = "a" * 40
_COMMIT_B = "b" * 40


def _load_migration_module() -> Any:
    script_path = Path(__file__).resolve().parents[2] / "tools" / "migrate_store_to_directory.py"
    spec = importlib.util.spec_from_file_location("migrate_store_to_directory", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migrate_store_checkout_splits_apps_firmwares_and_exports_images(tmp_path: Path) -> None:
    migration = _load_migration_module()
    store_root = tmp_path / "store"
    store_root.mkdir()
    export_dir = tmp_path / "exported"

    (store_root / "app-list.json").write_text(
        json.dumps(
            [
                {"repo_id": "alice/WatcherRobot-demo.app", "commit": _COMMIT_A},
            ],
            indent=2,
        ),
        encoding="utf-8",
    )
    (store_root / "firmware-list.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "firmwares": [
                    {
                        "firmware_id": "demo-fw",
                        "name": "Demo Firmware",
                        "version": "1.2.0",
                        "description": "Demo summary",
                        "repo_id": "alice/WatcherRobot-firmware-demo-fw",
                        "commit": _COMMIT_B,
                        "size": 1024,
                        "sha256": "c" * 64,
                        "withdrawn": False,
                        "asset_id": 12345,
                        "download_url": "https://gitee.com/alice/WatcherRobot-firmware-demo-fw/releases/download/v1.2.0/firmware.zip",
                        "icon_data_url": _ONE_PIXEL_DATA_URL,
                        "cover_data_url": _ONE_PIXEL_DATA_URL,
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    dry_summary = migration.migrate_store_checkout(
        store_root,
        provider="gitee",
        export_images_dir=export_dir,
        dry_run=True,
    )
    assert dry_summary["apps_migrated"] == 1
    assert dry_summary["firmwares_migrated"] == 1
    assert len(dry_summary["exported_images"]) == 2
    assert not (store_root / "apps").exists()
    assert not export_dir.exists()

    summary = migration.migrate_store_checkout(
        store_root,
        provider="gitee",
        export_images_dir=export_dir,
        dry_run=False,
    )
    assert summary["apps_migrated"] == 1
    assert summary["firmwares_migrated"] == 1
    assert not (store_root / "app-list.json").exists()
    assert not (store_root / "firmware-list.json").exists()

    app_file = store_root / "apps" / "demo.app.json"
    fw_file = store_root / "firmwares" / "demo-fw" / "1.2.0.json"
    assert app_file.is_file()
    assert fw_file.is_file()

    # Validate strict SDK directory parsers accept migrated files.
    apps = parse_catalog_directory_entries((("apps/demo.app.json", app_file.read_bytes()),))
    assert len(apps) == 1
    assert apps[0].repo_id == "alice/WatcherRobot-demo.app"

    firmwares = parse_catalog_directory(
        (("firmwares/demo-fw/1.2.0.json", fw_file.read_bytes()),),
        provider="gitee",
    )
    assert len(firmwares) == 1
    assert firmwares[0].icon_path == "versions/1.2.0/icon.png"
    assert firmwares[0].cover_path == "versions/1.2.0/cover.png"
    assert firmwares[0].icon_data_url == ""
    assert firmwares[0].cover_data_url == ""

    assert (
        export_dir / "alice" / "WatcherRobot-firmware-demo-fw" / "versions" / "1.2.0" / "icon.png"
    ).read_bytes() == _ONE_PIXEL_PNG
    assert (
        export_dir / "alice" / "WatcherRobot-firmware-demo-fw" / "versions" / "1.2.0" / "cover.png"
    ).read_bytes() == _ONE_PIXEL_PNG


def test_resolve_external_firmware_image_caches_by_commit_and_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str, str]] = []

    class _FakeGitRepo:
        def read_repository_file(self, *, repo_id: str, commit: str, path: str) -> bytes:
            calls.append((repo_id, commit, path))
            if path.endswith("missing.png"):
                raise RuntimeError("404 not found")
            return _ONE_PIXEL_PNG

    monkeypatch.setattr(
        "watcherobot.distribution.gitee_git.GiteeGitRepository",
        lambda: _FakeGitRepo(),
    )

    first = _resolve_external_firmware_image(
        provider="gitee",
        repo_id="alice/WatcherRobot-firmware-demo",
        commit=_COMMIT_A,
        rel_path="versions/1.0.0/icon.png",
        cache_root=tmp_path,
        is_cover=False,
    )
    assert first.startswith("data:image/png;base64,")
    assert len(calls) == 1

    # Second read hits permanent disk cache with zero remote requests.
    second = _resolve_external_firmware_image(
        provider="gitee",
        repo_id="alice/WatcherRobot-firmware-demo",
        commit=_COMMIT_A,
        rel_path="versions/1.0.0/icon.png",
        cache_root=tmp_path,
        is_cover=False,
    )
    assert second == first
    assert len(calls) == 1

    # Missing image degrades gracefully to empty string without raising.
    missing = _resolve_external_firmware_image(
        provider="gitee",
        repo_id="alice/WatcherRobot-firmware-demo",
        commit=_COMMIT_A,
        rel_path="versions/1.0.0/missing.png",
        cache_root=tmp_path,
        is_cover=False,
    )
    assert missing == ""

    # Store-hosted migrated assets resolve from catalog_repo_id at catalog_commit.
    migrated = _resolve_external_firmware_image(
        provider="gitee",
        repo_id="alice/WatcherRobot-firmware-demo",
        commit=_COMMIT_A,
        rel_path="firmwares/demo/assets/1.0.0/icon.png",
        cache_root=tmp_path,
        is_cover=False,
        catalog_repo_id="orulink-sz/watcherobot-app-store",
        catalog_commit=_COMMIT_B,
    )
    assert migrated.startswith("data:image/png;base64,")
    assert calls[-1] == (
        "orulink-sz/watcherobot-app-store",
        _COMMIT_B,
        "firmwares/demo/assets/1.0.0/icon.png",
    )


def test_resolve_external_firmware_image_hf_explicitly_disables_local_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_tokens: list[object] = []
    img_file = tmp_path / "icon.png"
    img_file.write_bytes(_ONE_PIXEL_PNG)

    class _FakeHfApi:
        def __init__(self, *, token: object = None) -> None:
            seen_tokens.append(token)

        def hf_hub_download(self, **kwargs: Any) -> str:
            return str(img_file)

    monkeypatch.setattr("huggingface_hub.HfApi", _FakeHfApi)

    resolved = _resolve_external_firmware_image(
        provider="huggingface",
        repo_id="alice/WatcherRobot-Firmware-demo",
        commit=_COMMIT_A,
        rel_path="versions/1.0.0/icon.png",
        cache_root=tmp_path / "cache",
        is_cover=False,
    )
    assert resolved.startswith("data:image/png;base64,")
    assert seen_tokens == [False]


def test_gitee_create_catalog_pr_uses_create_action_for_new_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = GiteeRepository()
    captured_commits: list[dict[str, Any]] = []

    class _FakeIdentity:
        def whoami(self, token: AccessToken) -> Any:
            return SimpleNamespace(username="alice")

    class _FakeApi:
        def request(
            self,
            method: str,
            path: str,
            token: AccessToken | None,
            payload: dict[str, Any] | None = None,
        ) -> tuple[int, Any]:
            if method == "GET" and path == "repos/alice/watcherobot-app-store":
                return 200, {
                    "full_name": "alice/watcherobot-app-store",
                    "parent": {"full_name": "orulink-sz/watcherobot-app-store"},
                }
            raise AssertionError(f"Unexpected api.request: {method} {path}")

    def _fake_request(
        method: str,
        path: str,
        token: AccessToken | None,
        payload: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        if method == "GET" and path == "repos/orulink-sz/watcherobot-app-store":
            return {"default_branch": "main"}
        if method == "GET" and path == "repos/orulink-sz/watcherobot-app-store/branches/main":
            return {"commit": {"sha": _COMMIT_A}}
        if method == "GET" and path.startswith("repos/orulink-sz/watcherobot-app-store/commits?"):
            return []  # File does not exist yet
        if method == "GET" and path == f"repos/alice/watcherobot-app-store/commits/{_COMMIT_A}":
            return {"sha": _COMMIT_A}
        if method == "POST" and path == "repos/alice/watcherobot-app-store/branches":
            return {"name": payload["branch_name"] if payload else "", "commit": {"sha": _COMMIT_A}}
        if method == "POST" and path == "repos/alice/watcherobot-app-store/commits":
            assert payload is not None
            captured_commits.append(payload)
            return {"sha": _COMMIT_B}
        if method == "POST" and path == "repos/orulink-sz/watcherobot-app-store/pulls":
            return {
                "number": 99,
                "title": "Submit demo.app",
                "html_url": "https://gitee.com/orulink-sz/watcherobot-app-store/pulls/99",
            }
        raise AssertionError(f"Unexpected Gitee API call: {method} {path}")

    monkeypatch.setattr(repo, "identity", _FakeIdentity())
    monkeypatch.setattr(repo, "api", _FakeApi())
    monkeypatch.setattr(repo, "_request", _fake_request)

    pr = repo.create_catalog_pull_request(
        AccessToken("secret"),
        repo_id="orulink-sz/watcherobot-app-store",
        path="apps/demo.app.json",
        parent_commit=_COMMIT_A,
        content=(
            b'{"repo_id": "alice/WatcherRobot-demo.app", "commit": "'
            + _COMMIT_A.encode()
            + b'"}\n'
        ),
        title="Submit demo.app",
        description="desc",
    )
    assert pr.url == "https://gitee.com/orulink-sz/watcherobot-app-store/pulls/99"
    assert len(captured_commits) == 1
    action = captured_commits[0]["actions"][0]
    assert action["action"] == "create"
    assert action["path"] == "apps/demo.app.json"
    assert "last_commit_id" not in action
