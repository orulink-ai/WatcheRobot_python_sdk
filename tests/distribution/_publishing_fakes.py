from __future__ import annotations

import json
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from PIL import Image

from watcherobot.distribution.events import ProgressEvent
from watcherobot.distribution.ports import (
    AccessToken,
    CatalogDirectoryDocument,
    CatalogDocument,
    CatalogPullRequest,
    HubCatalogConflict,
    HubIdentity,
    HubInvalidResponse,
    HubNetworkError,
    HubRepositoryConflict,
    RepositoryRevision,
    SourceRepository,
    UploadFile,
)


SPACE_ID = "developer/WatcherRobot-com.orulink.demo"
SPACE_COMMIT = "a" * 40
CATALOG_COMMIT = "b" * 40
CATALOG_REPO = "Orulink/watcherobot-app-store"


def _sample_cover_png() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 64), (30, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


SAMPLE_COVER_BYTES = _sample_cover_png()


def manifest_document(**overrides: object) -> bytes:
    payload: dict[str, object] = {
        "schema_version": 2,
        "id": "com.orulink.demo",
        "name": "Demo",
        "version": "1.2.3",
        "requires_watcherobot": ">=0.1,<0.2",
        "dependencies": [],
        "supported_host_platforms": ["windows", "macos"],
        "description": "A demo",
        "author": "Developer",
        "icon": "icon.png",
        "images": ["cover.png"],
    }
    payload.update(overrides)
    return json.dumps(payload).encode("utf-8")


def write_application(root: Path, **manifest_overrides: object) -> None:
    root.mkdir(parents=True, exist_ok=True)
    root.joinpath("app.json").write_bytes(
        manifest_document(**manifest_overrides)
    )
    root.joinpath("app.py").write_text("print('demo')\n", encoding="utf-8")
    icon = manifest_overrides.get("icon", "icon.png")
    if isinstance(icon, str) and icon:
        icon_path = root.joinpath(icon)
        icon_path.parent.mkdir(parents=True, exist_ok=True)
        icon_path.write_bytes(SAMPLE_COVER_BYTES)
    images = manifest_overrides.get("images", ["cover.png"])
    if isinstance(images, list):
        for image in images:
            if isinstance(image, str) and image:
                image_path = root.joinpath(image)
                image_path.parent.mkdir(parents=True, exist_ok=True)
                image_path.write_bytes(SAMPLE_COVER_BYTES)
    root.joinpath(".env").write_text("TOKEN=secret\n", encoding="utf-8")


class FakeCredentialStore:
    def __init__(self, token: AccessToken | None = None) -> None:
        self.token = token
        self.load_count = 0

    def load(self) -> AccessToken | None:
        self.load_count += 1
        return self.token

    def save(self, token: AccessToken) -> None:
        self.token = token

    def delete(self) -> None:
        self.token = None


@dataclass
class FakeIdentityHub:
    identity: HubIdentity = HubIdentity(username="developer")
    calls: list[AccessToken] = field(default_factory=list)

    def whoami(self, token: AccessToken) -> HubIdentity:
        self.calls.append(token)
        return self.identity


@dataclass
class FakePublishHub:
    space_created: bool = True
    catalog: CatalogDocument = CatalogDocument(
        content=b"[]\n",
        commit=CATALOG_COMMIT,
    )
    open_pull_requests: tuple[CatalogPullRequest, ...] = ()
    remote_manifest: bytes = field(default_factory=manifest_document)
    failure: str = ""
    calls: list[tuple[str, object]] = field(default_factory=list)
    uploaded_files: tuple[UploadFile, ...] = ()

    def ensure_public_repository(
        self,
        token: AccessToken,
        *,
        repo_id: str,
        sdk: str,
    ) -> SourceRepository:
        self.calls.append(("ensure", (repo_id, sdk)))
        if self.failure == "ensure":
            raise HubNetworkError("unavailable")
        if self.failure == "ownership":
            raise HubRepositoryConflict("not owned by this OAuth app")
        return SourceRepository(repo_id=repo_id, created=self.space_created)

    def replace_repository_files(
        self,
        token: AccessToken,
        *,
        repo_id: str,
        files: tuple[UploadFile, ...],
        commit_message: str,
    ) -> None:
        self.calls.append(("upload", (repo_id, commit_message)))
        self.uploaded_files = files
        if self.failure == "upload":
            raise HubNetworkError("upload failed")

    def get_repository_head(
        self,
        token: AccessToken,
        *,
        repo_id: str,
    ) -> RepositoryRevision:
        self.calls.append(("head", repo_id))
        if self.failure == "commit":
            raise HubInvalidResponse("missing commit")
        return RepositoryRevision(
            commit=SPACE_COMMIT,
            url=(
                f"https://huggingface.co/spaces/{repo_id}/tree/"
                f"{SPACE_COMMIT}"
            ),
        )

    def read_repository_file(
        self,
        token: AccessToken,
        *,
        repo_id: str,
        commit: str,
        path: str,
    ) -> bytes:
        self.calls.append(("read_repository_file", (repo_id, commit, path)))
        if self.failure == "source":
            raise HubNetworkError("source unavailable")
        if path == "app.json":
            return self.remote_manifest
        if path == "icon.png":
            return SAMPLE_COVER_BYTES
        if path == "cover.png":
            return SAMPLE_COVER_BYTES
        raise HubNetworkError("file unavailable")

    def read_catalog(
        self,
        token: AccessToken,
        *,
        repo_id: str,
        path: str,
    ) -> CatalogDocument:
        self.calls.append(("read_catalog", (repo_id, path)))
        if self.failure == "catalog":
            raise HubNetworkError("catalog unavailable")
        return self.catalog

    def read_catalog_directory(
        self,
        token: AccessToken,
        *,
        repo_id: str,
        prefix: str,
    ) -> CatalogDirectoryDocument:
        self.calls.append(("read_catalog_directory", (repo_id, prefix)))
        if self.failure == "catalog":
            raise HubNetworkError("catalog unavailable")
        raw = self.catalog.content
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return CatalogDirectoryDocument(
                commit=self.catalog.commit,
                files=((f"{prefix.strip('/')}/invalid.json", raw),),
            )
        if isinstance(parsed, dict) and isinstance(parsed.get("firmwares"), list):
            fw_entries: list[tuple[str, bytes]] = []
            for idx, item in enumerate(parsed["firmwares"]):
                if isinstance(item, dict) and isinstance(item.get("firmware_id"), str) and isinstance(item.get("version"), str):
                    from watcherobot.firmware.catalog import firmware_catalog_entry_path

                    rel = firmware_catalog_entry_path(item["firmware_id"], item["version"])
                else:
                    rel = f"{prefix.strip('/')}/entry-{idx}.json"
                fw_entries.append(
                    (
                        rel,
                        (json.dumps({"schema_version": 2, "firmware": item}, ensure_ascii=True, indent=2) + "\n").encode("utf-8"),
                    )
                )
            return CatalogDirectoryDocument(commit=self.catalog.commit, files=tuple(fw_entries))
        if not isinstance(parsed, list):
            return CatalogDirectoryDocument(
                commit=self.catalog.commit,
                files=((f"{prefix.strip('/')}/invalid.json", raw),),
            )
        entries: list[tuple[str, bytes]] = []
        for idx, item in enumerate(parsed):
            if isinstance(item, dict) and isinstance(item.get("repo_id"), str) and "/WatcherRobot-" in item["repo_id"]:
                stem = item["repo_id"].split("/WatcherRobot-", 1)[1]
            else:
                stem = f"entry-{idx}"
            entries.append(
                (
                    f"{prefix.strip('/')}/{stem}.json",
                    (json.dumps(item, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                )
            )
        return CatalogDirectoryDocument(commit=self.catalog.commit, files=tuple(entries))

    def list_open_catalog_pull_requests(
        self,
        token: AccessToken,
        *,
        repo_id: str,
        author: str,
    ) -> tuple[CatalogPullRequest, ...]:
        self.calls.append(("list_prs", (repo_id, author)))
        return self.open_pull_requests

    def create_catalog_pull_request(
        self,
        token: AccessToken,
        *,
        repo_id: str,
        path: str,
        content: bytes,
        parent_commit: str,
        title: str,
        description: str,
    ) -> CatalogPullRequest:
        self.calls.append(
            (
                "create_pr",
                (repo_id, path, content, parent_commit, title, description),
            )
        )
        if self.failure == "pr":
            raise HubNetworkError("pull request failed")
        if self.failure == "pr_conflict":
            raise HubCatalogConflict("catalog head changed")
        return CatalogPullRequest(
            number=7,
            title=title,
            url=(
                "https://huggingface.co/datasets/Orulink/"
                "watcherobot-app-store/discussions/7"
            ),
            status="open",
        )


@dataclass
class RecordingEvents:
    events: list[ProgressEvent] = field(default_factory=list)

    def emit(self, event: object) -> None:
        assert isinstance(event, ProgressEvent)
        self.events.append(event)
