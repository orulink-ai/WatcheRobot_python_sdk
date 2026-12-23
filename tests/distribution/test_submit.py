from __future__ import annotations

import json
from pathlib import Path

import pytest

from watcherobot.distribution.catalog_submission import (
    catalog_pull_request_title,
)
from watcherobot.distribution.events import ErrorCode
from watcherobot.distribution.ports import (
    AccessToken,
    CatalogDocument,
    CatalogPullRequest,
)
from watcherobot.distribution.submit import SubmitError, submit_application
from watcherobot.runtime.daemon.application.manifest import (
    ApplicationManifestError,
)

from tests.distribution._publishing_fakes import (
    CATALOG_COMMIT,
    CATALOG_REPO,
    SPACE_COMMIT,
    SPACE_ID,
    FakeCredentialStore,
    FakeIdentityHub,
    FakePublishHub,
    RecordingEvents,
    manifest_document,
    write_application,
)


def _submit(
    root: Path,
    publish_hub: FakePublishHub,
    *,
    commit: str | None = None,
    credentials: FakeCredentialStore | None = None,
    identity_hub: FakeIdentityHub | None = None,
    events: RecordingEvents | None = None,
):
    return submit_application(
        root, provider="huggingface",
        commit=commit,
        credentials=credentials or FakeCredentialStore(AccessToken("token")),
        identity_hub=identity_hub or FakeIdentityHub(),
        publish_hub=publish_hub,
        events=events or RecordingEvents(),
        watcherobot_version="0.1.1a3",
    )


def test_submit_uses_published_snapshot_and_never_uploads_source(
    tmp_path: Path,
) -> None:
    write_application(tmp_path)
    hub = FakePublishHub()
    events = RecordingEvents()

    result = _submit(tmp_path, hub, events=events)

    assert result.to_dict() == {
        "repo_id": SPACE_ID,
        "commit": SPACE_COMMIT,
        "source_url": (
            f"https://huggingface.co/spaces/{SPACE_ID}/tree/{SPACE_COMMIT}"
        ),
        "pr_url": (
            "https://huggingface.co/datasets/Orulink/"
            "watcherobot-app-store/discussions/7"
        ),
        "pr_status": "pending",
    }
    assert [name for name, _ in hub.calls] == [
        "head",
        "read_repository_file",
        "read_repository_file",
        "read_repository_file",
        "read_catalog_directory",
        "list_prs",
        "create_pr",
    ]
    assert [event.stage for event in events.events] == [
        "checking",
        "authenticating",
        "resolving_commit",
        "verifying_source",
        "updating_catalog",
    ]
    create_pr_call = hub.calls[-1][1]
    assert isinstance(create_pr_call, tuple)
    assert create_pr_call[0] == CATALOG_REPO
    assert create_pr_call[1] == "apps/com.orulink.demo.json"
    assert create_pr_call[3] == CATALOG_COMMIT
    assert create_pr_call[4] == catalog_pull_request_title(
        SPACE_ID,
        SPACE_COMMIT,
    )
    assert json.loads(create_pr_call[2]) == {
        "repo_id": SPACE_ID,
        "commit": SPACE_COMMIT,
    }
    description = create_pr_call[5]
    assert isinstance(description, str)
    assert "| Name | Demo |" in description
    assert "| Author | Developer |" in description
    assert "| Host platforms | Windows, macOS |" in description
    assert "| Icon | `icon.png` |" in description
    assert "| Images | `cover.png` |" in description
    assert (
        "![Application icon](https://huggingface.co/spaces/"
        f"{SPACE_ID}/resolve/{SPACE_COMMIT}/icon.png)"
    ) in description
    assert (
        "![Application cover](https://huggingface.co/spaces/"
        f"{SPACE_ID}/resolve/{SPACE_COMMIT}/cover.png)"
    ) in description
    assert f"[View fixed source]({result.source_url})" in description


def test_submit_can_target_an_explicit_published_commit(tmp_path: Path) -> None:
    write_application(tmp_path)
    hub = FakePublishHub()
    fixed_commit = "c" * 40

    result = _submit(tmp_path, hub, commit=fixed_commit)

    assert result.commit == fixed_commit
    assert "head" not in [name for name, _ in hub.calls]
    assert hub.calls[0] == (
        "read_repository_file",
        (SPACE_ID, fixed_commit, "app.json"),
    )


@pytest.mark.parametrize(
    ("missing_field", "empty_value"),
    [("description", ""), ("author", ""), ("images", [])],
)
def test_submit_requires_complete_storefront_metadata_before_remote_calls(
    tmp_path: Path,
    missing_field: str,
    empty_value: object,
) -> None:
    write_application(tmp_path, **{missing_field: empty_value})
    credentials = FakeCredentialStore(AccessToken("token"))
    identity_hub = FakeIdentityHub()
    hub = FakePublishHub()

    with pytest.raises(ApplicationManifestError) as captured:
        _submit(
            tmp_path,
            hub,
            credentials=credentials,
            identity_hub=identity_hub,
        )

    assert str(captured.value) == (
        "Catalog submission requires non-empty app.json fields: "
        f"{missing_field}"
    )
    assert credentials.load_count == 0
    assert identity_hub.calls == []
    assert hub.calls == []


def test_submit_allows_missing_icon_and_uses_default_display(
    tmp_path: Path,
) -> None:
    write_application(tmp_path, icon="")
    hub = FakePublishHub(remote_manifest=manifest_document(icon=""))

    result = _submit(tmp_path, hub)

    assert result.pr_status == "pending"
    assert [name for name, _ in hub.calls] == [
        "head",
        "read_repository_file",
        "read_repository_file",
        "read_catalog_directory",
        "list_prs",
        "create_pr",
    ]
    create_pr_call = hub.calls[-1][1]
    assert isinstance(create_pr_call, tuple)
    description = create_pr_call[5]
    assert isinstance(description, str)
    assert "| Icon | Default WatcherRobot icon |" in description
    assert "![Application icon]" not in description


def test_submit_rejects_local_manifest_that_differs_from_fixed_source(
    tmp_path: Path,
) -> None:
    write_application(tmp_path)
    hub = FakePublishHub(remote_manifest=manifest_document(version="2.0.0"))

    with pytest.raises(SubmitError) as captured:
        _submit(tmp_path, hub)

    assert captured.value.code is ErrorCode.APP_MANIFEST_INVALID
    assert "does not match the published commit" in str(captured.value)
    assert [name for name, _ in hub.calls] == ["head", "read_repository_file"]


def test_catalog_already_contains_commit_without_creating_pr(
    tmp_path: Path,
) -> None:
    write_application(tmp_path)
    hub = FakePublishHub(
        catalog=CatalogDocument(
            content=json.dumps(
                [{"repo_id": SPACE_ID, "commit": SPACE_COMMIT}]
            ).encode("utf-8"),
            commit=CATALOG_COMMIT,
        )
    )

    result = _submit(tmp_path, hub)

    assert result.pr_status == "already_listed"
    assert result.pr_url == ""
    assert "create_pr" not in [name for name, _ in hub.calls]


def test_same_open_pull_request_is_reused(tmp_path: Path) -> None:
    write_application(tmp_path)
    existing = CatalogPullRequest(
        number=9,
        title=catalog_pull_request_title(SPACE_ID, SPACE_COMMIT),
        url="https://huggingface.co/datasets/catalog/discussions/9",
        status="open",
    )
    hub = FakePublishHub(open_pull_requests=(existing,))

    result = _submit(tmp_path, hub)

    assert result.pr_status == "pending"
    assert result.pr_url == existing.url
    assert "create_pr" not in [name for name, _ in hub.calls]


def test_different_open_pull_request_reports_conflict_without_upload(
    tmp_path: Path,
) -> None:
    write_application(tmp_path)
    existing = CatalogPullRequest(
        number=10,
        title=catalog_pull_request_title(SPACE_ID, "c" * 40),
        url="https://huggingface.co/datasets/catalog/discussions/10",
        status="open",
    )
    hub = FakePublishHub(open_pull_requests=(existing,))

    with pytest.raises(SubmitError) as captured:
        _submit(tmp_path, hub)

    assert captured.value.code is ErrorCode.CATALOG_PR_CONFLICT
    assert captured.value.details["pr_url"] == existing.url
    assert "ensure" not in [name for name, _ in hub.calls]
    assert "upload" not in [name for name, _ in hub.calls]


def test_invalid_remote_catalog_has_stable_error(tmp_path: Path) -> None:
    write_application(tmp_path)
    hub = FakePublishHub(
        catalog=CatalogDocument(
            content=b'{"not":"a list"}',
            commit=CATALOG_COMMIT,
        )
    )

    with pytest.raises(SubmitError) as captured:
        _submit(tmp_path, hub)

    assert captured.value.code is ErrorCode.CATALOG_INVALID


def _required_firmware_manifest() -> dict[str, object]:
    return {
        "mode": "required",
        "firmware_id": "com.example.firmware",
        "version_spec": ">=1.0.0,<2.0.0",
        "recommended_version": "1.2.0",
        "tested_versions": ["1.2.0"],
    }


def test_submit_allows_pending_required_firmware_and_notes_review_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from watcherobot.firmware import platforms

    req = _required_firmware_manifest()
    write_application(tmp_path, requires_firmware=req)
    manifest_bytes = (tmp_path / "app.json").read_bytes()
    hub = FakePublishHub(remote_manifest=manifest_bytes)

    class EmptyFirmwarePlatform:
        def __init__(self, provider: str) -> None:
            self.provider = provider

        def catalog(self):
            return "f" * 40, ()

    monkeypatch.setattr(platforms, "FirmwarePlatform", EmptyFirmwarePlatform)

    result = _submit(tmp_path, hub)

    assert result.pr_status == "pending"
    assert len(result.warnings) == 1
    assert "com.example.firmware" in result.warnings[0]
    assert result.to_dict()["warnings"] == list(result.warnings)
    create_pr_call = next(payload for name, payload in hub.calls if name == "create_pr")
    description = str(create_pr_call[5])
    assert "Required firmware" in description
    assert "Pending firmware review" in description
    assert "before" in description.lower()


def test_submit_marks_reviewed_required_firmware_without_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from watcherobot.firmware import platforms
    from watcherobot.firmware.catalog import FirmwareRelease

    req = _required_firmware_manifest()
    write_application(tmp_path, requires_firmware=req)
    manifest_bytes = (tmp_path / "app.json").read_bytes()
    hub = FakePublishHub(remote_manifest=manifest_bytes)

    reviewed_release = FirmwareRelease(
        provider="huggingface",
        firmware_id="com.example.firmware",
        version="1.2.0",
        repo_id="orulink/WatcherRobot-Firmware-com.example.firmware",
        commit="a" * 40,
        size=1024,
        sha256="b" * 64,
        withdrawn=False,
        path="releases/1.2.0/firmware.zip",
    )

    class ReviewedFirmwarePlatform:
        def __init__(self, provider: str) -> None:
            self.provider = provider

        def catalog(self):
            return "f" * 40, (reviewed_release,)

    monkeypatch.setattr(platforms, "FirmwarePlatform", ReviewedFirmwarePlatform)

    result = _submit(tmp_path, hub)

    assert result.pr_status == "pending"
    assert result.warnings == ()
    assert "warnings" not in result.to_dict()
    create_pr_call = next(payload for name, payload in hub.calls if name == "create_pr")
    description = str(create_pr_call[5])
    assert "Required firmware" in description
    assert "Reviewed" in description
    assert "Pending firmware review" not in description


def test_submit_does_not_block_when_firmware_catalog_lookup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from watcherobot.firmware import platforms

    req = _required_firmware_manifest()
    write_application(tmp_path, requires_firmware=req)
    manifest_bytes = (tmp_path / "app.json").read_bytes()
    hub = FakePublishHub(remote_manifest=manifest_bytes)

    class FailingFirmwarePlatform:
        def __init__(self, provider: str) -> None:
            self.provider = provider

        def catalog(self):
            raise RuntimeError("transient network error")

    monkeypatch.setattr(platforms, "FirmwarePlatform", FailingFirmwarePlatform)

    result = _submit(tmp_path, hub)

    assert result.pr_status == "pending"
    assert len(result.warnings) == 1
    create_pr_call = next(payload for name, payload in hub.calls if name == "create_pr")
    description = str(create_pr_call[5])
    assert "Required firmware" in description
    assert "Unavailable" in description or "verify" in description.lower()
