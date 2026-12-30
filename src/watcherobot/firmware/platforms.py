"""HF Dataset and Gitee Release adapters. Publication never starts a device job."""

from __future__ import annotations

import base64
import io
import json
import re
import tempfile
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable

import httpx
from huggingface_hub import CommitOperationAdd, HfApi

from watcherobot.distribution.gitee_git import GiteeGitRepository
from watcherobot.distribution.gitee_repository import GiteeRepository
from watcherobot.distribution.hf_marketplace import HuggingFaceMarketplaceHubClient
from watcherobot.distribution.hf_publish import HuggingFacePublishHubClient
from watcherobot.distribution.ports import AccessToken
from watcherobot.distribution.providers import get_provider

from .catalog import (
    CATALOG_DIR,
    FirmwareRelease,
    firmware_catalog_entry_path,
    parse_catalog_directory,
)
from .contract import FirmwareError, normalize_version, version_key
from .package import inspect_package
from .transfer import (
    Progress,
    acquire_package,
    encode_catalog_entry,
    release_record,
    validate_release,
)


_DATA_URL_MIME_TO_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
}


def _decode_inline_image(data_url: str, *, stem: str) -> tuple[str, bytes] | None:
    if not data_url:
        return None
    header, separator, encoded = data_url.partition(",")
    if not separator or not header.startswith("data:") or not header.endswith(";base64"):
        raise FirmwareError(f"Invalid firmware {stem} image encoding")
    mime = header[len("data:") : -len(";base64")]
    ext = _DATA_URL_MIME_TO_EXT.get(mime)
    if ext is None:
        raise FirmwareError(f"Unsupported firmware {stem} image type")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise FirmwareError(f"Invalid firmware {stem} image payload") from exc
    return f"{stem}.{ext}", raw


def _commit(value: Any) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise FirmwareError("Platform returned an invalid immutable revision")
    return value


class _UploadReader(io.BufferedReader):
    def __init__(self, raw: Any, emit: Progress, size: int):
        super().__init__(raw)
        self.emit, self.size = emit, size

    def read(self, size: int | None = -1) -> bytes:
        value = super().read(size)
        self.emit(stage="uploading", processed_bytes=self.tell(), total_bytes=self.size)
        return value


def _same_publication_metadata(saved: bytes, current: bytes) -> bool:
    previous = json.loads(saved)
    expected = json.loads(current)
    # SDK 0.1.13 omitted this later-added default. Only a missing field for
    # a package with no explicit table is equivalent; null/nonempty values,
    # required table paths, hashes and every other field remain exact.
    if (
        isinstance(previous, dict)
        and expected.get("partition_table") == ""
        and "partition_table" not in previous
    ):
        previous["partition_table"] = ""
    if isinstance(previous, dict):
        for field in ("inference_model", "icon_data_url", "cover_data_url", "brand"):
            if expected.get(field) == "":
                previous.setdefault(field, "")
    return previous == expected


class FirmwarePlatform:
    def __init__(
        self,
        provider: str,
        *,
        hf_factory: Callable[[Any], Any] | None = None,
        client: httpx.Client | None = None,
    ):
        get_provider(provider)
        self.provider = provider
        self.hf_factory = hf_factory or (lambda token: HfApi(token=token))
        self.client = client
        self._last_catalog_assets: dict[str, bytes] = {}

    def latest_catalog_commit(self) -> str:
        reader = (
            HuggingFaceMarketplaceHubClient()
            if self.provider == "huggingface"
            else GiteeGitRepository()
        )
        return reader.latest_catalog_commit(repo_id=get_provider(self.provider).catalog)

    def catalog(self) -> tuple[str, tuple[FirmwareRelease, ...]]:
        commit, releases, assets = self.catalog_with_assets(include_assets=True)
        self._last_catalog_assets = assets
        return commit, releases

    def catalog_with_assets(
        self, *, include_assets: bool = True
    ) -> tuple[str, tuple[FirmwareRelease, ...], dict[str, bytes]]:
        reader = (
            HuggingFaceMarketplaceHubClient()
            if self.provider == "huggingface"
            else GiteeGitRepository()
        )
        catalog_repo = get_provider(self.provider).catalog
        if include_assets:
            document, assets = reader.read_public_catalog_directory_with_assets(
                repo_id=catalog_repo, prefix=f"{CATALOG_DIR}/"
            )
        else:
            document = reader.read_public_catalog_directory(
                repo_id=catalog_repo, prefix=f"{CATALOG_DIR}/"
            )
            assets = {}
        return (
            document.commit,
            parse_catalog_directory(document.files, provider=self.provider),
            assets,
        )

    def _gitee(
        self,
        method: str,
        path: str,
        token: AccessToken,
        *,
        allow_missing: bool = False,
        **kwargs: Any,
    ) -> Any:
        own = self.client is None
        client = self.client or httpx.Client(timeout=120, follow_redirects=False)
        try:
            response = client.request(
                method,
                "https://gitee.com/api/v5/" + path,
                headers={"Authorization": "Bearer " + token.value},
                **kwargs,
            )
            if allow_missing and response.status_code == 404:
                return None
            if response.status_code not in (200, 201):
                raise FirmwareError(
                    f"Gitee operation failed (HTTP {response.status_code}); check permissions and retry"
                )
            if len(response.content) > 1024 * 1024:
                raise FirmwareError("Gitee metadata exceeds limit")
            return response.json()
        except (httpx.HTTPError, json.JSONDecodeError):
            raise FirmwareError(
                "Gitee operation failed; retry after checking connectivity"
            ) from None
        finally:
            if own:
                client.close()

    def publish(
        self, path: Path, token: AccessToken, *, progress: Progress | None = None
    ) -> FirmwareRelease:
        from .package import MAX_PACKAGE_BYTES
        from .paths import filesystem_path
        from .preparation import prepare_package

        path = filesystem_path(path)
        with tempfile.TemporaryDirectory(prefix="firmware-publication-") as temporary:
            root = Path(temporary)
            selected = path
            if not path.is_dir():
                # Freeze archive input before inspecting it: builds/editors may
                # replace the source ZIP while preparation or upload runs.
                selected = root / "source.zip"
                with path.open("rb") as source, selected.open("wb") as target:
                    total = 0
                    while chunk := source.read(64 * 1024):
                        total += len(chunk)
                        if total > MAX_PACKAGE_BYTES:
                            raise FirmwareError("Firmware package exceeds size limit")
                        target.write(chunk)
            prepared = prepare_package(selected, root / "prepared")
            return self._publish(
                Path(prepared["package_path"]), token, progress=progress
            )

    def _publish(
        self, path: Path, token: AccessToken, *, progress: Progress | None = None
    ) -> FirmwareRelease:
        emit = progress or (lambda **_: None)
        from .publication import inspect_publication

        package = inspect_publication(path).package
        release_version = normalize_version(package.version)
        metadata = json.dumps(asdict(package), ensure_ascii=True).encode()
        decoded_icon = _decode_inline_image(package.icon_data_url, stem="icon")
        decoded_cover = _decode_inline_image(package.cover_data_url, stem="cover")
        prefix = f"versions/{release_version}/"
        icon_path = prefix + decoded_icon[0] if decoded_icon is not None else ""
        cover_path = prefix + decoded_cover[0] if decoded_cover is not None else ""
        emit(stage="preparing_upload", total_bytes=package.size)
        if self.provider == "huggingface":
            api = self.hf_factory(token.value)
            user = api.whoami()["name"]
            if (
                not isinstance(user, str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", user) is None
            ):
                raise FirmwareError("Invalid publishing identity")
            repo = f"{user}/WatcherRobot-Firmware-{package.firmware_id}"
            api.create_repo(
                repo_id=repo, repo_type="dataset", private=False, exist_ok=True
            )
            info = api.repo_info(repo_id=repo, repo_type="dataset")
            if getattr(info, "private", False):
                raise FirmwareError("Firmware repository must be public")
            if getattr(info, "sha", None) is None:
                api.create_commit(
                    repo_id=repo,
                    repo_type="dataset",
                    commit_message="Initialize firmware repository",
                    operations=[
                        CommitOperationAdd(
                            path_in_repo="README.md",
                            path_or_fileobj=b"# WatcheRobot firmware\n",
                        )
                    ],
                )
                info = api.repo_info(repo_id=repo, repo_type="dataset")
            head = _commit(info.sha)
            existing_paths = api.get_paths_info(
                repo_id=repo,
                repo_type="dataset",
                paths=[prefix + "firmware.zip"],
                revision=head,
                expand=True,
            )
            if existing_paths:
                version_commit = _commit(
                    getattr(
                        getattr(existing_paths[0], "last_commit", None), "oid", None
                    )
                )
                try:
                    saved = Path(
                        api.hf_hub_download(
                            repo_id=repo,
                            repo_type="dataset",
                            filename=prefix + "release.json",
                            revision=version_commit,
                        )
                    ).read_bytes()
                    if not _same_publication_metadata(saved, metadata):
                        raise FirmwareError(
                            "Firmware version belongs to different content"
                        )
                except (AttributeError, OSError, ValueError):
                    raise FirmwareError(
                        "Firmware version already exists with different or invalid metadata"
                    ) from None
                return validate_release(
                    FirmwareRelease(
                        "huggingface",
                        package.firmware_id,
                        package.version,
                        repo,
                        version_commit,
                        package.size,
                        package.sha256,
                        False,
                        prefix + "firmware.zip",
                        name=package.name,
                        description=package.description,
                        inference_model=package.inference_model,
                        icon_path=icon_path,
                        cover_path=cover_path,
                        author=package.author,
                        notes=package.notes,
                        skus=package.skus,
                        hardware_revisions=package.hardware_revisions,
                    )
                )
            # HF handles LFS/Xet; report stages rather than fabricate wire bytes from file reads.
            operations_list: list[CommitOperationAdd] = [
                CommitOperationAdd(
                    path_in_repo=prefix + "firmware.zip", path_or_fileobj=Path(path)
                ),
                CommitOperationAdd(
                    path_in_repo=prefix + "release.json", path_or_fileobj=metadata
                ),
            ]
            if decoded_icon is not None:
                operations_list.append(
                    CommitOperationAdd(
                        path_in_repo=icon_path, path_or_fileobj=decoded_icon[1]
                    )
                )
            if decoded_cover is not None:
                operations_list.append(
                    CommitOperationAdd(
                        path_in_repo=cover_path, path_or_fileobj=decoded_cover[1]
                    )
                )
            result = api.create_commit(
                repo_id=repo,
                repo_type="dataset",
                parent_commit=head,
                commit_message=f"Publish firmware {package.version}",
                operations=operations_list,
            )
            release = FirmwareRelease(
                "huggingface",
                package.firmware_id,
                package.version,
                repo,
                _commit(result.oid),
                package.size,
                package.sha256,
                False,
                prefix + "firmware.zip",
            )
        else:
            user = self._gitee("GET", "user", token).get("login")
            if (
                not isinstance(user, str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", user) is None
            ):
                raise FirmwareError("Invalid publishing identity")
            repo = f"{user}/WatcherRobot-Firmware-{package.firmware_id}"
            information = self._gitee("GET", f"repos/{repo}", token, allow_missing=True)
            if information is None:
                information = self._gitee(
                    "POST",
                    "user/repos",
                    token,
                    json={
                        "name": repo.split("/")[1],
                        "private": False,
                        "auto_init": True,
                    },
                )
            if (
                information.get("private") is not False
                or information.get("full_name", "").lower() != repo.lower()
            ):
                raise FirmwareError(
                    "Firmware repository must be public and owned by the publishing account"
                )
            tag = "v" + package.version.removeprefix("v")
            existing = self._gitee(
                "GET", f"repos/{repo}/releases/tags/{tag}", token, allow_missing=True
            )
            binding = "WatcherRobot firmware SHA256: " + package.sha256
            if existing is not None:
                if existing.get("body") != binding:
                    raise FirmwareError(
                        "Firmware version already belongs to different content"
                    )
                commit = _commit(existing.get("target_commitish"))
                remote_release = existing
            else:
                for asset_rel_path, asset_bytes in (
                    (icon_path, decoded_icon[1]) if decoded_icon is not None else ("", b""),
                    (cover_path, decoded_cover[1]) if decoded_cover is not None else ("", b""),
                ):
                    if not asset_rel_path:
                        continue
                    existing_asset = self._gitee(
                        "GET",
                        f"repos/{repo}/contents/{asset_rel_path}",
                        token,
                        allow_missing=True,
                    )
                    if existing_asset is None or existing_asset == []:
                        self._gitee(
                            "POST",
                            f"repos/{repo}/contents/{asset_rel_path}",
                            token,
                            json={
                                "branch": information["default_branch"],
                                "content": base64.b64encode(asset_bytes).decode(),
                                "message": f"Publish firmware asset {asset_rel_path}",
                            },
                        )
                meta_path = f"versions/{release_version}/manifest.json"
                existing_meta = self._gitee(
                    "GET",
                    f"repos/{repo}/contents/{meta_path}",
                    token,
                    allow_missing=True,
                )
                # Gitee also returns HTTP 200 + [] for a missing contents path.
                if existing_meta is None or existing_meta == []:
                    meta = self._gitee(
                        "POST",
                        f"repos/{repo}/contents/{meta_path}",
                        token,
                        json={
                            "branch": information["default_branch"],
                            "content": base64.b64encode(metadata).decode(),
                            "message": f"Publish firmware metadata {package.version}",
                        },
                    )
                    commit = _commit(meta["commit"]["sha"])
                else:
                    if not isinstance(existing_meta, dict):
                        raise FirmwareError("Existing firmware metadata is not a file")
                    try:
                        saved = base64.b64decode(existing_meta["content"])
                        if not _same_publication_metadata(saved, metadata):
                            raise FirmwareError(
                                "Firmware version metadata belongs to different content"
                            )
                    except (KeyError, ValueError):
                        raise FirmwareError(
                            "Existing firmware metadata is invalid"
                        ) from None
                    history = self._gitee(
                        "GET",
                        f"repos/{repo}/commits?path={meta_path}&per_page=1",
                        token,
                    )
                    if not isinstance(history, list) or not history:
                        raise FirmwareError(
                            "Cannot resolve the existing firmware metadata commit"
                        )
                    commit = _commit(history[0].get("sha"))
                remote_release = self._gitee(
                    "POST",
                    f"repos/{repo}/releases",
                    token,
                    json={
                        "tag_name": tag,
                        "name": package.name + " " + package.version,
                        "body": binding,
                        "target_commitish": commit,
                        "prerelease": False,
                    },
                )
            release_id = remote_release.get("id")
            if type(release_id) is not int or release_id <= 0:
                raise FirmwareError("Invalid Gitee Release ID")
            asset_path = f"repos/{repo}/releases/{release_id}/attach_files"
            assets = self._gitee("GET", asset_path + "?per_page=100", token)
            if not isinstance(assets, list):
                raise FirmwareError("Invalid Gitee attachment list")
            matching = [item for item in assets if item.get("name") == "firmware.zip"]
            if len(matching) > 1:
                raise FirmwareError("Ambiguous firmware attachment")
            if matching:
                asset = matching[0]
            else:
                with _UploadReader(
                    Path(path).open("rb", buffering=0), emit, package.size
                ) as stream:
                    asset = self._gitee(
                        "POST",
                        asset_path,
                        token,
                        files={"file": ("firmware.zip", stream, "application/zip")},
                    )
            asset_id = asset.get("id")
            if (
                type(asset_id) is not int
                or asset_id <= 0
                or asset.get("size") != package.size
            ):
                raise FirmwareError("Invalid Gitee firmware attachment")
            release = FirmwareRelease(
                "gitee",
                package.firmware_id,
                package.version,
                repo,
                commit,
                package.size,
                package.sha256,
                False,
                asset_id=asset_id,
                download_url=f"https://gitee.com/api/v5/{asset_path}/{asset_id}/download",
            )
        emit(stage="uploaded", total_bytes=package.size)
        return validate_release(
            replace(
                release,
                name=package.name,
                description=package.description,
                inference_model=package.inference_model,
                icon_path=icon_path,
                cover_path=cover_path,
                author=package.author,
                notes=package.notes,
                skus=package.skus,
                hardware_revisions=package.hardware_revisions,
            )
        )

    def request_withdrawal(
        self, identity: str, selected_version: str, token: AccessToken
    ) -> dict[str, object]:
        """Request a reviewed catalog change; never delete artifacts or device data."""
        from .contract import firmware_id

        firmware_id(identity)
        version_key(selected_version)
        username = (
            self.hf_factory(token.value).whoami()["name"]
            if self.provider == "huggingface"
            else self._gitee("GET", "user", token)["login"]
        )
        repository = (
            HuggingFacePublishHubClient()
            if self.provider == "huggingface"
            else GiteeRepository()
        )
        catalog_repo = get_provider(self.provider).catalog
        document = repository.read_catalog_directory(
            token, repo_id=catalog_repo, prefix=f"{CATALOG_DIR}/"
        )
        releases = list(
            parse_catalog_directory(document.files, provider=self.provider)
        )
        selected = next(
            (
                item
                for item in releases
                if item.firmware_id == identity
                and version_key(item.version) == version_key(selected_version)
            ),
            None,
        )
        if selected is None:
            raise FirmwareError("Selected firmware version is not listed")
        if selected.repo_id.split("/")[0].casefold() != str(username).casefold():
            raise FirmwareError(
                "Only the firmware repository owner may request withdrawal"
            )
        if selected.withdrawn:
            return {"status": "already_withdrawn"}
        updated = replace(selected, withdrawn=True)
        entry_path = firmware_catalog_entry_path(updated.firmware_id, updated.version)
        content = encode_catalog_entry(updated)
        title = f"Withdraw firmware: {identity}@{selected.version}"
        for existing in repository.list_open_catalog_pull_requests(
            token, repo_id=catalog_repo, author=str(username)
        ):
            if existing.title == title:
                return {"status": "pending", "pr_url": existing.url}
        result = repository.create_catalog_pull_request(
            token,
            repo_id=catalog_repo,
            path=entry_path,
            content=content,
            parent_commit=document.commit,
            title=title,
            description="Author requests withdrawal. Preserve historical artifacts and metadata; review before merging.",
        )
        return {"status": "pending", "pr_url": result.url}

    def submit(
        self,
        release: FirmwareRelease,
        token: AccessToken,
        *,
        cache_root: Path,
        progress: Progress | None = None,
    ) -> dict[str, object]:
        if release.provider != self.provider:
            raise FirmwareError("Selected provider does not match firmware publication")
        # Always anonymously re-download and inspect before offering the version to users.
        with tempfile.TemporaryDirectory(prefix="firmware-public-check-") as temporary:
            verified = acquire_package(release, Path(temporary), progress=progress)
            from .publication import inspect_publication

            inspect_publication(verified)
        if not release.icon_path or not release.cover_path:
            raise FirmwareError(
                "Submitting firmware requires both icon_path and cover_path"
            )
        repository = (
            HuggingFacePublishHubClient()
            if self.provider == "huggingface"
            else GiteeRepository()
        )
        catalog_repo = get_provider(self.provider).catalog
        document = repository.read_catalog_directory(
            token, repo_id=catalog_repo, prefix=f"{CATALOG_DIR}/"
        )
        releases = list(
            parse_catalog_directory(document.files, provider=self.provider)
        )
        for item in releases:
            if item.firmware_id == release.firmware_id and version_key(
                item.version
            ) == version_key(release.version):
                artifact_fields = (
                    "provider",
                    "repo_id",
                    "commit",
                    "path",
                    "asset_id",
                    "download_url",
                    "size",
                    "sha256",
                )
                if any(
                    getattr(item, field) != getattr(release, field)
                    for field in artifact_fields
                ):
                    raise FirmwareError(
                        "Catalog version already has a different immutable reference"
                    )
                if item.withdrawn:
                    raise FirmwareError(
                        "Firmware version has been withdrawn; maintainer review is required"
                    )
                return {"status": "already_listed"}
        entry_path = firmware_catalog_entry_path(release.firmware_id, release.version)
        content = encode_catalog_entry(release)
        # Validate the per-version candidate entry before opening a PR.
        validate_release(release)
        title = f"WatcherRobot firmware: {release.firmware_id}@{release.version} {release.sha256[:12]}"
        identity = (
            self.hf_factory(token.value).whoami()["name"]
            if self.provider == "huggingface"
            else self._gitee("GET", "user", token)["login"]
        )
        for pr in repository.list_open_catalog_pull_requests(
            token, repo_id=catalog_repo, author=identity
        ):
            if pr.title == title:
                return {"status": "pending", "pr_url": pr.url}
        result = repository.create_catalog_pull_request(
            token,
            repo_id=catalog_repo,
            path=entry_path,
            parent_commit=document.commit,
            title=title,
            description="Review ESP32 firmware metadata, compatibility and package digest.",
            content=content,
        )
        return {"status": "pending", "pr_url": result.url}
