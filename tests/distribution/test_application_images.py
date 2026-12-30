from __future__ import annotations

import base64
import json
import os
import random
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from watcherobot.cli import main as cli_main
from watcherobot.distribution.check import check_application
from watcherobot.distribution.events import ErrorCode
from watcherobot.distribution.gitee_git import GiteeGitRepository
from watcherobot.distribution.marketplace import load_official_marketplace
from watcherobot.distribution.marketplace_icons import (
    MAX_CATALOG_COVER_BYTES,
    cover_data_url,
    read_marketplace_cover,
)
from watcherobot.distribution.ports import (
    AccessToken,
    CatalogDirectoryDocument,
    CatalogDocument,
    HubFileNotFound,
    HubInvalidResponse,
)
from watcherobot.distribution.submit import SubmitError, submit_application
from watcherobot.application.images import (
    MAX_APPLICATION_IMAGE_BYTES,
    MAX_APPLICATION_IMAGE_PIXELS,
    MAX_APPLICATION_IMAGES,
    validate_application_image_bytes,
    validate_local_application_image,
)
from watcherobot.runtime.daemon.application.manifest import (
    ApplicationManifest,
    ApplicationManifestError,
    parse_application_manifest,
)

from tests.distribution._publishing_fakes import (
    CATALOG_COMMIT,
    SPACE_COMMIT,
    SPACE_ID,
    FakeCredentialStore,
    FakeIdentityHub,
    FakePublishHub,
    RecordingEvents,
)
from tests.distribution.test_gitee_git import REPO as GITEE_REPO
from tests.distribution.test_gitee_git import Transport as GiteeGitTestTransport
from tests.distribution.test_gitee_git import revision as gitee_revision


def _make_image_bytes(
    size: tuple[int, int] = (320, 240),
    *,
    fmt: str = "PNG",
    color: tuple[int, int, int] = (40, 120, 200),
    noisy: bool = False,
) -> bytes:
    buf = BytesIO()
    if noisy:
        pixels = random.Random(42).randbytes(size[0] * size[1] * 3)
        img = Image.frombytes("RGB", size, pixels)
    else:
        img = Image.new("RGB", size, color)
    img.save(buf, format=fmt)
    return buf.getvalue()


def _write_app(
    root: Path,
    *,
    images: object = None,
    create_images: dict[str, bytes] | None = None,
    schema_version: int = 2,
    extra: dict[str, object] | None = None,
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "schema_version": schema_version,
        "id": "com.orulink.demo",
        "name": "Demo",
        "version": "1.2.3",
        "requires_watcherobot": ">=0.1,<0.2",
        "dependencies": [],
        "supported_host_platforms": ["windows", "macos"],
        "description": "A demo app",
        "author": "Developer",
        "icon": "",
    }
    if images is not None:
        payload["images"] = images
    if extra:
        payload.update(extra)
    root.joinpath("app.json").write_text(json.dumps(payload), encoding="utf-8")
    root.joinpath("app.py").write_text("print('demo')\n", encoding="utf-8")
    if create_images:
        for rel, data in create_images.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


def test_manifest_accepts_up_to_five_valid_images_preserving_order(tmp_path: Path) -> None:
    files = {
        "assets/cover.png": _make_image_bytes((400, 300), fmt="PNG"),
        "assets/shot-1.jpg": _make_image_bytes((300, 300), fmt="JPEG"),
        "assets/shot-2.webp": _make_image_bytes((300, 400), fmt="WEBP"),
        "assets/shot-3.jpeg": _make_image_bytes((200, 200), fmt="JPEG"),
        "assets/shot-4.png": _make_image_bytes((100, 100), fmt="PNG"),
    }
    ordered = list(files.keys())
    _write_app(tmp_path, images=ordered, create_images=files)

    manifest = ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5")

    assert manifest.images == tuple(ordered)
    assert MAX_APPLICATION_IMAGES == 5
    assert MAX_APPLICATION_IMAGE_BYTES == 5 * 1024 * 1024


def test_manifest_allows_omitted_or_empty_images_for_local_dev(tmp_path: Path) -> None:
    _write_app(tmp_path)
    assert ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5").images == ()

    _write_app(tmp_path, images=[])
    assert ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5").images == ()


@pytest.mark.parametrize(
    "bad_images",
    [
        "assets/cover.png",
        None,
        [123],
        [""],
        ["   "],
        ["assets/1.png", "assets/2.png", "assets/3.png", "assets/4.png", "assets/5.png", "assets/6.png"],
        ["assets/cover.png", "assets/cover.png"],
        ["assets/Cover.png", "assets/cover.png"],
        ["/abs/cover.png"],
        ["../escape.png"],
        ["assets\\cover.png"],
        ["./assets/cover.png"],
        ["assets//cover.png"],
        ["assets/cover.svg"],
        ["assets/cover.gif"],
        ["assets/cover.txt"],
        ["assets/bad?.png"],
        ["assets/cover.png "],
        ["assets/CON.png"],
        ["assets/aux/cover.png"],
    ],
)
def test_parse_manifest_rejects_invalid_images_declarations(bad_images: object) -> None:
    payload = {
        "schema_version": 2,
        "id": "com.orulink.demo",
        "name": "Demo",
        "version": "1.2.3",
        "requires_watcherobot": ">=0.1,<0.2",
        "dependencies": [],
        "supported_host_platforms": ["windows"],
        "images": bad_images,
    }
    with pytest.raises(ApplicationManifestError):
        parse_application_manifest(json.dumps(payload).encode("utf-8"), watcherobot_version="0.1.5")


def test_manifest_load_rejects_missing_corrupt_or_oversized_image(tmp_path: Path) -> None:
    _write_app(tmp_path, images=["assets/missing.png"])
    with pytest.raises(ApplicationManifestError, match="does not exist"):
        ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5")

    _write_app(
        tmp_path,
        images=["assets/fake.png"],
        create_images={"assets/fake.png": b"<html>not an image</html>"},
    )
    with pytest.raises(ApplicationManifestError, match="valid"):
        ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5")

    _write_app(
        tmp_path,
        images=["assets/huge.png"],
        create_images={"assets/huge.png": b"\x89PNG\r\n\x1a\n" + b"0" * MAX_APPLICATION_IMAGE_BYTES},
    )
    with pytest.raises(ApplicationManifestError, match="5 MiB"):
        ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5")

    _write_app(
        tmp_path,
        images=["assets/mismatched.png"],
        create_images={"assets/mismatched.png": _make_image_bytes((64, 64), fmt="JPEG")},
    )
    with pytest.raises(ApplicationManifestError, match="extension"):
        ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5")

    # 20 MP phone photo (5000x4000) under 5 MiB is allowed; 45 MP bomb (7500x6000) is rejected.
    phone_photo = _make_image_bytes((5000, 4000), fmt="PNG")
    assert len(phone_photo) < MAX_APPLICATION_IMAGE_BYTES
    _write_app(
        tmp_path,
        images=["assets/phone.png"],
        create_images={"assets/phone.png": phone_photo},
    )
    assert ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5").images == ("assets/phone.png",)

    bomb = _make_image_bytes((7500, 6000), fmt="PNG")
    assert len(bomb) < MAX_APPLICATION_IMAGE_BYTES
    assert 7500 * 6000 > MAX_APPLICATION_IMAGE_PIXELS
    _write_app(
        tmp_path,
        images=["assets/bomb.png"],
        create_images={"assets/bomb.png": bomb},
    )
    with pytest.raises(ApplicationManifestError, match="maximum resolution"):
        ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5")
    assert cover_data_url(bomb) is None


def test_local_image_validation_handles_relative_root_and_traversing_regular_file(
    tmp_path: Path, monkeypatch
) -> None:
    _write_app(
        tmp_path,
        images=["assets/cover.png"],
        create_images={"assets/cover.png": _make_image_bytes()},
    )
    monkeypatch.chdir(tmp_path.parent)
    validate_local_application_image(
        Path(tmp_path.name),
        "assets/cover.png",
        error_type=ApplicationManifestError,
    )

    _write_app(tmp_path, images=["app.py/cover.png"])
    with pytest.raises(ApplicationManifestError):
        ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5")


def test_validate_image_bytes_default_error_normalizes_pillow_value_error(monkeypatch) -> None:
    from PIL import Image as PilImage

    def boom(_stream):
        raise ValueError("raw pillow internal detail")

    monkeypatch.setattr(PilImage, "open", boom)
    with pytest.raises(ValueError, match="must be a valid JPG, PNG, or WebP image") as caught:
        validate_application_image_bytes(b"not-empty", label="cover")
    assert "raw pillow internal detail" not in str(caught.value)


def test_daemon_manifest_load_skips_storefront_image_decoding(tmp_path: Path) -> None:
    _write_app(
        tmp_path,
        images=["assets/missing.png"],
        schema_version=3,
        extra={
            "requires_sdk": ">=0.1,<0.2",
            "requires_daemon": {"application_protocol": ">=1,<2"},
        },
    )
    manifest_path = tmp_path / "app.json"
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    doc.pop("requires_watcherobot", None)
    manifest_path.write_text(json.dumps(doc), encoding="utf-8")

    loaded = ApplicationManifest.load(tmp_path, daemon=True)
    assert loaded.images == ("assets/missing.png",)


def test_manifest_load_rejects_case_mismatched_filename_on_disk(tmp_path: Path) -> None:
    _write_app(
        tmp_path,
        images=["assets/Cover.png"],
        create_images={"assets/cover.png": _make_image_bytes()},
    )
    with pytest.raises(ApplicationManifestError, match="case|exist"):
        ApplicationManifest.load(tmp_path, watcherobot_version="0.1.5")


def test_check_application_rejects_image_excluded_by_watcherignore_or_build_dir(tmp_path: Path) -> None:
    _write_app(
        tmp_path,
        images=["assets/cover.png"],
        create_images={"assets/cover.png": _make_image_bytes()},
    )
    tmp_path.joinpath(".watcherignore").write_text("assets/\n", encoding="utf-8")
    with pytest.raises(ApplicationManifestError, match="excluded"):
        check_application(tmp_path, watcherobot_version="0.1.5")

    tmp_path.joinpath(".watcherignore").unlink()
    _write_app(
        tmp_path,
        images=["build/cover.png"],
        create_images={"build/cover.png": _make_image_bytes()},
    )
    with pytest.raises(ApplicationManifestError, match="excluded"):
        check_application(tmp_path, watcherobot_version="0.1.5")


def test_check_application_exposes_images_in_result_and_human_cli(tmp_path: Path, capsys) -> None:
    _write_app(
        tmp_path,
        images=["assets/cover.png", "assets/demo.jpg"],
        create_images={
            "assets/cover.png": _make_image_bytes(),
            "assets/demo.jpg": _make_image_bytes(fmt="JPEG"),
        },
    )
    result = check_application(tmp_path, watcherobot_version="0.1.5")
    assert result.images == ("assets/cover.png", "assets/demo.jpg")
    assert result.to_dict()["images"] == ["assets/cover.png", "assets/demo.jpg"]

    assert cli_main(["app", "check", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "assets/cover.png, assets/demo.jpg" in out


def test_submit_requires_at_least_one_image_before_remote_calls(tmp_path: Path) -> None:
    _write_app(tmp_path, images=[])
    credentials = FakeCredentialStore(AccessToken("token"))
    identity_hub = FakeIdentityHub()
    hub = FakePublishHub()

    with pytest.raises(ApplicationManifestError, match="images"):
        submit_application(
            tmp_path,
            provider="huggingface",
            commit=None,
            credentials=credentials,
            identity_hub=identity_hub,
            publish_hub=hub,
            events=RecordingEvents(),
            watcherobot_version="0.1.5",
        )
    assert credentials.load_count == 0
    assert identity_hub.calls == []
    assert hub.calls == []


@pytest.mark.parametrize("provider,raw_segment", [("huggingface", "resolve"), ("gitee", "raw")])
def test_submit_verifies_all_remote_images_and_embeds_them_in_pr(
    tmp_path: Path, provider: str, raw_segment: str
) -> None:
    cover = _make_image_bytes((600, 400), fmt="PNG")
    shot = _make_image_bytes((400, 300), fmt="JPEG")
    icon = _make_image_bytes((64, 64), fmt="PNG")
    _write_app(
        tmp_path,
        images=["assets/cover.png", "assets/shot.jpg"],
        create_images={"assets/icon.png": icon, "assets/cover.png": cover, "assets/shot.jpg": shot},
        extra={"icon": "assets/icon.png"},
    )
    remote_manifest = (tmp_path / "app.json").read_bytes()

    class ImagePublishHub(FakePublishHub):
        def read_repository_file(self, token, *, repo_id, commit, path):
            self.calls.append(("read_repository_file", (repo_id, commit, path)))
            if path == "app.json":
                return remote_manifest
            if path == "assets/icon.png":
                return icon
            if path == "assets/cover.png":
                return cover
            if path == "assets/shot.jpg":
                return shot
            raise HubFileNotFound(path)

    hub = ImagePublishHub(remote_manifest=remote_manifest)
    result = submit_application(
        tmp_path,
        provider=provider,
        commit=SPACE_COMMIT,
        credentials=FakeCredentialStore(AccessToken("token")),
        identity_hub=FakeIdentityHub(),
        publish_hub=hub,
        events=RecordingEvents(),
        watcherobot_version="0.1.5",
    )

    assert result.pr_status == "pending"
    read_paths = [args[2] for name, args in hub.calls if name == "read_repository_file"]
    assert read_paths == ["app.json", "assets/icon.png", "assets/cover.png", "assets/shot.jpg"]
    description = hub.calls[-1][1][5]
    assert "| Images | `assets/cover.png`, `assets/shot.jpg` |" in description
    assert f"/{raw_segment}/{SPACE_COMMIT}/assets/cover.png" in description
    assert f"/{raw_segment}/{SPACE_COMMIT}/assets/shot.jpg" in description


def test_submit_rejects_corrupt_remote_image_without_creating_pr(tmp_path: Path) -> None:
    cover = _make_image_bytes()
    icon = _make_image_bytes((64, 64), fmt="PNG")
    _write_app(
        tmp_path,
        images=["assets/cover.png"],
        create_images={"assets/icon.png": icon, "assets/cover.png": cover},
        extra={"icon": "assets/icon.png"},
    )
    remote_manifest = (tmp_path / "app.json").read_bytes()

    class CorruptRemoteHub(FakePublishHub):
        def read_repository_file(self, token, *, repo_id, commit, path):
            self.calls.append(("read_repository_file", (repo_id, commit, path)))
            if path == "app.json":
                return remote_manifest
            if path == "assets/icon.png":
                return icon
            return b"corrupted-not-an-image"

    hub = CorruptRemoteHub(remote_manifest=remote_manifest)
    with pytest.raises(SubmitError) as caught:
        submit_application(
            tmp_path,
            provider="huggingface",
            commit=SPACE_COMMIT,
            credentials=FakeCredentialStore(AccessToken("token")),
            identity_hub=FakeIdentityHub(),
            publish_hub=hub,
            events=RecordingEvents(),
            watcherobot_version="0.1.5",
        )
    assert caught.value.code is ErrorCode.APP_MANIFEST_INVALID
    assert "create_pr" not in [name for name, _ in hub.calls]


def test_cover_data_url_resizes_large_image_to_bounded_webp_thumbnail() -> None:
    raw = _make_image_bytes((1200, 900), fmt="PNG", noisy=True)
    assert len(raw) <= MAX_APPLICATION_IMAGE_BYTES
    url = cover_data_url(raw)
    assert url is not None
    assert url.startswith("data:image/webp;base64,")
    decoded = base64.b64decode(url.split(",", 1)[1])
    assert len(decoded) < len(raw)
    with Image.open(BytesIO(decoded)) as thumb:
        assert max(thumb.size) <= 640
        assert thumb.size == (640, 480)


@pytest.mark.parametrize(
    "payload",
    [
        b"<html>error</html>",
        b'<svg xmlns="http://www.w3.org/2000/svg"/>',
        b"x" * (MAX_APPLICATION_IMAGE_BYTES + 1),
        HubFileNotFound("missing"),
    ],
    ids=["html", "svg", "oversized", "missing"],
)
def test_read_marketplace_cover_returns_none_on_invalid_or_missing(payload: object) -> None:
    class Hub:
        def read_repository_file(self, **kwargs):
            if isinstance(payload, Exception):
                raise payload
            assert isinstance(payload, bytes)
            return payload

    assert read_marketplace_cover(Hub(), repo_id="alice/app", commit="a" * 40, path="assets/cover.png") is None


@pytest.mark.parametrize("provider", ["gitee", "huggingface"])
def test_marketplace_fetches_only_first_image_as_cover_data_url(provider: str) -> None:
    cover = _make_image_bytes((800, 600), fmt="PNG")
    second = _make_image_bytes((800, 600), fmt="JPEG")
    manifest = json.dumps(
        {
            "schema_version": 2,
            "id": "com.example.first",
            "name": "First",
            "version": "1.2.3",
            "requires_watcherobot": ">=1.0,<2.0",
            "dependencies": [],
            "supported_host_platforms": ["windows", "macos"],
            "description": "First app",
            "author": "Alice",
            "icon": "",
            "images": ["assets/cover.png", "assets/second.jpg"],
        }
    ).encode("utf-8")

    class Hub:
        def __init__(self) -> None:
            self.calls: list[tuple[str, object]] = []

        def read_public_catalog_directory(self, *, repo_id: str, prefix: str) -> CatalogDirectoryDocument:
            return CatalogDirectoryDocument(
                commit=CATALOG_COMMIT,
                files=(
                    (
                        "apps/com.example.first.json",
                        json.dumps({"repo_id": "alice/WatcherRobot-com.example.first", "commit": SPACE_COMMIT}).encode(),
                    ),
                ),
            )

        def read_repository_file(self, *, repo_id: str, commit: str, path: str) -> bytes:
            self.calls.append(("file", (repo_id, commit, path)))
            if path == "app.json":
                return manifest
            if path == "assets/cover.png":
                return cover
            if path == "assets/second.jpg":
                return second
            raise HubFileNotFound(path)

    hub = Hub()
    result = load_official_marketplace(provider=provider, hub=hub, watcherobot_version="1.5.0")
    app_dict = result.to_dict()["applications"][0]
    assert app_dict["images"] == ["assets/cover.png", "assets/second.jpg"]
    assert isinstance(app_dict["cover_data_url"], str)
    assert app_dict["cover_data_url"].startswith("data:image/webp;base64,")
    assert [args[2] for _, args in hub.calls] == ["app.json", "assets/cover.png"]


def test_marketplace_keeps_icon_and_cover_budgets_independent_and_handles_missing_cover(
    monkeypatch,
) -> None:
    import watcherobot.distribution.marketplace as mp_module

    svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    cover = _make_image_bytes((600, 600), fmt="PNG")
    requested_covers: list[str] = []
    m1 = json.dumps(
        {
            "schema_version": 2,
            "id": "com.example.one",
            "name": "One",
            "version": "1.0.0",
            "requires_watcherobot": ">=1.0,<2.0",
            "dependencies": [],
            "supported_host_platforms": ["windows"],
            "icon": "icon.svg",
            "images": ["cover.png"],
        }
    ).encode()
    m2 = json.dumps(
        {
            "schema_version": 2,
            "id": "com.example.two",
            "name": "Two",
            "version": "1.0.0",
            "requires_watcherobot": ">=1.0,<2.0",
            "dependencies": [],
            "supported_host_platforms": ["windows"],
            "icon": "icon.svg",
            "images": ["missing.png"],
        }
    ).encode()

    class Hub:
        def read_public_catalog_directory(self, *, repo_id: str, prefix: str) -> CatalogDirectoryDocument:
            return CatalogDirectoryDocument(
                commit=CATALOG_COMMIT,
                files=(
                    (
                        "apps/com.example.one.json",
                        json.dumps({"repo_id": "alice/WatcherRobot-com.example.one", "commit": "a" * 40}).encode(),
                    ),
                    (
                        "apps/com.example.two.json",
                        json.dumps({"repo_id": "bob/WatcherRobot-com.example.two", "commit": "b" * 40}).encode(),
                    ),
                ),
            )

        def read_repository_file(self, *, repo_id: str, commit: str, path: str) -> bytes:
            if path == "app.json":
                return m1 if "one" in repo_id else m2
            if path == "icon.svg":
                return svg
            requested_covers.append(path)
            if path == "cover.png":
                return cover
            raise HubFileNotFound(path)

    # Without cover budget, no remote cover requests happen and no visual_templates are injected.
    expected_icon = "data:image/svg+xml;base64," + base64.b64encode(svg).decode("ascii")
    monkeypatch.setattr(mp_module, "MAX_CATALOG_COVER_BYTES", 10)
    res_tiny = load_official_marketplace(provider="huggingface", hub=Hub(), watcherobot_version="1.5.0")
    assert requested_covers == []
    assert len(res_tiny.applications) == 2
    for app in res_tiny.applications:
        assert app.icon_data_url == expected_icon
        assert app.cover_data_url is None
    assert "visual_templates" not in res_tiny.to_dict()

    # With normal budget, app 1 keeps its user-uploaded cover and app 2 leaves cover empty (no fallback template).
    monkeypatch.setattr(mp_module, "MAX_CATALOG_COVER_BYTES", MAX_CATALOG_COVER_BYTES)
    res = load_official_marketplace(provider="huggingface", hub=Hub(), watcherobot_version="1.5.0")
    assert requested_covers == ["cover.png", "missing.png"]
    thumbnail = cover_data_url(cover)
    assert thumbnail is not None
    assert res.applications[0].cover_data_url == thumbnail
    assert res.applications[1].cover_data_url is None
    assert "cover_data_url" not in res.to_dict()["applications"][1]
    assert "visual_templates" not in res.to_dict()


def test_gitee_git_reads_image_above_one_mib_and_keeps_metadata_at_one_mib(tmp_path: Path) -> None:
    from dulwich.repo import Repo

    remote = Repo.init_bare(str(tmp_path / "remote"), mkdir=True)
    try:
        big_ok = _make_image_bytes((750, 750), fmt="PNG", noisy=True)
        assert 1024 * 1024 < len(big_ok) <= MAX_APPLICATION_IMAGE_BYTES
        too_big_image = b"x" * (MAX_APPLICATION_IMAGE_BYTES + 1)
        too_big_meta = b"{" + b" " * (1024 * 1024) + b"}"
        sha = gitee_revision(
            remote,
            [
                ("app.json", b"{}", 0o100644),
                ("cover.png", big_ok, 0o100644),
                ("too_big.png", too_big_image, 0o100644),
                ("big_meta.json", too_big_meta, 0o100644),
            ],
        )
        reader = GiteeGitRepository(
            cache_root=tmp_path / "cache",
            transport=GiteeGitTestTransport(remote, sha),
        )
        assert reader.read_repository_file(repo_id=GITEE_REPO, commit=sha, path="cover.png") == big_ok
        with pytest.raises(HubInvalidResponse):
            reader.read_repository_file(repo_id=GITEE_REPO, commit=sha, path="too_big.png")
        with pytest.raises(HubInvalidResponse):
            reader.read_repository_file(repo_id=GITEE_REPO, commit=sha, path="big_meta.json")
    finally:
        remote.close()


def test_hf_read_downloaded_file_rejects_oversized_single_file(tmp_path: Path) -> None:
    from watcherobot.distribution.hf_marketplace import _read_downloaded_file

    oversized = tmp_path / "huge.png"
    oversized.write_bytes(b"x" * (MAX_APPLICATION_IMAGE_BYTES + 1))
    with pytest.raises(HubInvalidResponse, match="size limit"):
        _read_downloaded_file(str(oversized))


def test_gitee_repository_uploads_and_reads_back_image_above_one_mib(tmp_path: Path) -> None:
    from watcherobot.distribution.gitee_repository import GiteeRepository
    from watcherobot.distribution.ports import UploadFile
    from tests.distribution.test_gitee_repository import NEW_SHA, PublishApi, tree

    big_png = _make_image_bytes((750, 750), fmt="PNG", noisy=True)
    assert 1024 * 1024 < len(big_png) <= MAX_APPLICATION_IMAGE_BYTES
    cover_file = tmp_path / "cover.png"
    cover_file.write_bytes(big_png)

    initial = {"app.json": b"{}"}
    desired = {"app.json": b"{}", "assets/cover.png": big_png}
    source_tree = tree(desired)
    blobs = {item["sha"]: desired[item["path"]] for item in source_tree["tree"]}

    class UploadAndReadApi(PublishApi):
        def request(self, method, path, token, data=None):
            if method == "GET" and token is None:
                if "/commits/" in path:
                    return 200, {"sha": NEW_SHA}
                if "/git/trees/" in path:
                    return 200, source_tree
                if "/git/blobs/" in path:
                    return 200, {
                        "encoding": "base64",
                        "content": base64.b64encode(blobs[path.rsplit("/", 1)[-1]]).decode(),
                    }
            return super().request(method, path, token, data)

    repo = GiteeRepository(api=UploadAndReadApi(initial, desired))
    repo.replace_repository_files(
        AccessToken("test"),
        repo_id="alice/app",
        files=(
            UploadFile.from_bytes("app.json", b"{}"),
            UploadFile.from_path("assets/cover.png", cover_file),
        ),
        commit_message="Upload cover",
    )
    read_back = repo.read_repository_file(
        repo_id="alice/app", commit=NEW_SHA, path="assets/cover.png"
    )
    assert read_back == big_png


def test_hf_adapters_upload_and_read_back_image_above_one_mib(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from watcherobot.distribution.hf_marketplace import HuggingFaceMarketplaceHubClient
    from watcherobot.distribution.hf_publish import HuggingFacePublishHubClient
    from watcherobot.distribution.ports import UploadFile

    big_png = _make_image_bytes((750, 750), fmt="PNG", noisy=True)
    assert 1024 * 1024 < len(big_png) <= MAX_APPLICATION_IMAGE_BYTES
    cover_file = tmp_path / "cover.png"
    cover_file.write_bytes(big_png)
    uploaded: dict[str, bytes] = {}

    class FakeHfApi:
        def list_repo_files(self, **kwargs):
            return []

        def create_commit(self, *, operations, **kwargs):
            for op in operations:
                if hasattr(op, "path_in_repo") and hasattr(op, "path_or_fileobj"):
                    src = op.path_or_fileobj
                    uploaded[op.path_in_repo] = (
                        Path(src).read_bytes() if isinstance(src, (str, Path)) else bytes(src)
                    )

        def repo_exists(self, *, repo_id, repo_type):
            return True

        def repo_info(self, *, repo_id, repo_type, revision):
            return SimpleNamespace(sha=SPACE_COMMIT)

        def hf_hub_download(self, *, repo_id, repo_type, filename, revision):
            out = tmp_path / "downloaded" / filename
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(uploaded[filename])
            return str(out)

    api = FakeHfApi()
    pub = HuggingFacePublishHubClient(api_factory=lambda _token: api)
    pub.replace_repository_files(
        AccessToken("tok"),
        repo_id=SPACE_ID,
        files=(UploadFile.from_path("assets/cover.png", cover_file),),
        commit_message="Upload cover",
    )
    assert pub.read_repository_file(
        AccessToken("tok"),
        repo_id=SPACE_ID,
        commit=SPACE_COMMIT,
        path="assets/cover.png",
    ) == big_png

    mp = HuggingFaceMarketplaceHubClient(api_factory=lambda: api)
    cover_url = read_marketplace_cover(
        mp, repo_id=SPACE_ID, commit=SPACE_COMMIT, path="assets/cover.png"
    )
    assert cover_url is not None and cover_url.startswith("data:image/webp;base64,")


def test_submit_classifies_oversized_remote_image_consistently_on_hf(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from watcherobot.distribution.hf_publish import HuggingFacePublishHubClient

    local_cover = _make_image_bytes((64, 64), fmt="PNG")
    _write_app(
        tmp_path,
        images=["assets/cover.png"],
        create_images={"assets/icon.png": local_cover, "assets/cover.png": local_cover},
        extra={"icon": "assets/icon.png"},
    )
    remote_manifest = (tmp_path / "app.json").read_bytes()
    remote_manifest_file = tmp_path / "remote_app.json"
    remote_manifest_file.write_bytes(remote_manifest)
    remote_icon_file = tmp_path / "remote_icon.png"
    remote_icon_file.write_bytes(local_cover)
    remote_huge_cover = tmp_path / "remote_huge.png"
    remote_huge_cover.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * MAX_APPLICATION_IMAGE_BYTES)

    class OversizedHfApi:
        def hf_hub_download(self, *, filename, **kwargs):
            if filename == "app.json":
                return str(remote_manifest_file)
            if filename == "assets/icon.png":
                return str(remote_icon_file)
            return str(remote_huge_cover)

        def repo_info(self, **kwargs):
            return SimpleNamespace(sha=SPACE_COMMIT)

    hf_pub = HuggingFacePublishHubClient(api_factory=lambda _token: OversizedHfApi())
    with pytest.raises(SubmitError) as caught:
        submit_application(
            tmp_path,
            provider="huggingface",
            commit=SPACE_COMMIT,
            credentials=FakeCredentialStore(AccessToken("tok")),
            identity_hub=FakeIdentityHub(),
            publish_hub=hf_pub,
            events=RecordingEvents(),
            watcherobot_version="0.1.5",
        )
    assert caught.value.code is ErrorCode.APP_MANIFEST_INVALID
    assert "5 MiB" in str(caught.value)
