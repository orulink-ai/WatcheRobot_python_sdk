"""Unauthenticated Hugging Face adapter for official marketplace reads."""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn

import httpx
from huggingface_hub import HfApi
from huggingface_hub.errors import HfHubHTTPError

from watcherobot import __version__
from watcherobot.application.images import MAX_APPLICATION_IMAGE_BYTES

from .byte_progress import snapshot_progress_bar

from .ports import (
    CatalogDirectoryDocument,
    CatalogDocument,
    SnapshotProgress,
    HubFileNotFound,
    HubInvalidResponse,
    HubNetworkError,
    HubRepositoryNotFound,
    RepositoryRevision,
    HubRevisionNotFound,
)


# Git ETags are 40 hex digits. LFS and Xet use 64-digit digests.
_BLOB_NAME = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _catalog_blob(entry: Path, root: Path, commit: str) -> Path | None:
    if root.name != commit or root.parent.name != "snapshots":
        raise HubInvalidResponse("Unexpected catalog snapshot layout")
    repo = root.parent.parent
    first = Path(os.path.abspath(entry.parent / entry.readlink()))
    if first.parent != repo / "blobs" or not _BLOB_NAME.fullmatch(first.name):
        return None
    target = first.resolve(strict=True)
    if target == first:
        return target
    if first.parent.is_symlink() or not first.is_symlink():
        return None
    # Shared Xet objects live one level above the repository, sharded by digest.
    if len(target.name) == 64 and _BLOB_NAME.fullmatch(target.name):
        expected = repo.parent / "blobs" / target.name[:2] / target.name
        if target == expected and entry.resolve(strict=True) == target:
            return target
    return None


def read_catalog_snapshot_directory(
    downloaded_root: object,
    *,
    normalized_prefix: str,
    commit: str,
) -> tuple[tuple[str, bytes], ...]:
    """Read bounded JSON entries from a Hugging Face snapshot cache directory."""
    if not isinstance(downloaded_root, str) or not downloaded_root:
        raise HubInvalidResponse(
            "Hugging Face catalog snapshot returned an invalid local path"
        )
    if not Path(downloaded_root).is_dir():
        raise HubInvalidResponse("Missing catalog snapshot directory")
    root_path = Path(downloaded_root).resolve(strict=True)
    prefix_dir = root_path / Path(*normalized_prefix.strip("/").split("/"))
    entries: list[tuple[str, bytes]] = []
    if prefix_dir.is_dir() and prefix_dir.resolve() == prefix_dir:
        for file_path in sorted(prefix_dir.rglob("*.json")):
            if not file_path.is_file():
                continue
            content_path = file_path
            if file_path.is_symlink():
                blob = _catalog_blob(file_path, root_path, commit)
                if blob is None:
                    continue
                content_path = blob
            rel_path = file_path.relative_to(root_path).as_posix()
            entries.append((rel_path, _read_downloaded_file(str(content_path))))
    entries.sort(key=lambda item: item[0])
    return tuple(entries)


def read_catalog_snapshot_assets(
    downloaded_root: object,
    *,
    normalized_prefix: str,
    commit: str,
) -> dict[str, bytes]:
    """Read bounded image assets under ``<prefix>**/assets/*`` from an HF snapshot."""
    if not isinstance(downloaded_root, str) or not downloaded_root:
        return {}
    if not Path(downloaded_root).is_dir():
        return {}
    root_path = Path(downloaded_root).resolve(strict=True)
    prefix_dir = root_path / Path(*normalized_prefix.strip("/").split("/"))
    assets: dict[str, bytes] = {}
    image_suffixes = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
    if prefix_dir.is_dir() and prefix_dir.resolve() == prefix_dir:
        for file_path in sorted(prefix_dir.rglob("*")):
            if not file_path.is_file():
                continue
            if file_path.suffix.lower() not in image_suffixes:
                continue
            rel_path = file_path.relative_to(root_path).as_posix()
            if "/assets/" not in rel_path:
                continue
            content_path = file_path
            if file_path.is_symlink():
                blob = _catalog_blob(file_path, root_path, commit)
                if blob is None:
                    continue
                content_path = blob
            try:
                assets[rel_path] = _read_downloaded_file(str(content_path))
            except HubInvalidResponse:
                continue
    return assets


_FULL_COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_METADATA_REMOVE_ATTEMPTS = 5
_METADATA_REMOVE_DELAY_SECONDS = 0.1
_MAX_SINGLE_FILE_BYTES = MAX_APPLICATION_IMAGE_BYTES
PublicApiFactory = Callable[[], Any]


class HuggingFaceMarketplaceHubClient:
    """Read public catalog and Space files without any user credential."""

    supports_marketplace_cache: bool = True

    def __init__(self, *, api_factory: PublicApiFactory | None = None) -> None:
        self._api_factory = api_factory or _default_api_factory
        self._verified_space_commits: set[tuple[str, str]] = set()
        self._verify_lock = threading.Lock()

    def latest_catalog_commit(self, *, repo_id: str) -> str:
        api = self._api_factory()
        try:
            info = api.repo_info(
                repo_id=repo_id,
                repo_type="dataset",
                revision="main",
            )
        except Exception as exc:
            _raise_public_error(exc, not_found="repository")
        return _full_commit(getattr(info, "sha", None))

    def read_public_catalog(
        self,
        *,
        repo_id: str,
        path: str,
    ) -> CatalogDocument:
        _validate_repo_path(path)
        api = self._api_factory()
        try:
            info = api.repo_info(
                repo_id=repo_id,
                repo_type="dataset",
                revision="main",
            )
        except Exception as exc:
            _raise_public_error(exc, not_found="repository")
        commit = _full_commit(getattr(info, "sha", None))
        try:
            downloaded = api.hf_hub_download(
                repo_id=repo_id,
                repo_type="dataset",
                filename=path,
                revision=commit,
            )
            content = _read_downloaded_file(downloaded)
        except HubInvalidResponse:
            raise
        except Exception as exc:
            _raise_public_error(exc, not_found="file")
        return CatalogDocument(content=content, commit=commit)

    def read_public_catalog_directory(
        self,
        *,
        repo_id: str,
        prefix: str,
    ) -> CatalogDirectoryDocument:
        normalized_prefix = prefix.strip("/") + "/"
        _validate_repo_path(f"{normalized_prefix}entry.json")
        api = self._api_factory()
        try:
            info = api.repo_info(
                repo_id=repo_id,
                repo_type="dataset",
                revision="main",
            )
            commit = _full_commit(getattr(info, "sha", None))
            downloaded_root = api.snapshot_download(
                repo_id=repo_id,
                repo_type="dataset",
                revision=commit,
                allow_patterns=[
                    f"{normalized_prefix}*.json",
                    f"{normalized_prefix}**/*.json",
                ],
            )
            files = read_catalog_snapshot_directory(
                downloaded_root,
                normalized_prefix=normalized_prefix,
                commit=commit,
            )
        except HubInvalidResponse:
            raise
        except Exception as exc:
            _raise_public_error(exc, not_found="file")
        return CatalogDirectoryDocument(commit=commit, files=files)

    def read_public_catalog_directory_with_assets(
        self,
        *,
        repo_id: str,
        prefix: str,
    ) -> tuple[CatalogDirectoryDocument, dict[str, bytes]]:
        normalized_prefix = prefix.strip("/") + "/"
        _validate_repo_path(f"{normalized_prefix}entry.json")
        api = self._api_factory()
        try:
            info = api.repo_info(
                repo_id=repo_id,
                repo_type="dataset",
                revision="main",
            )
            commit = _full_commit(getattr(info, "sha", None))
            downloaded_root = api.snapshot_download(
                repo_id=repo_id,
                repo_type="dataset",
                revision=commit,
                allow_patterns=[
                    f"{normalized_prefix}*.json",
                    f"{normalized_prefix}**/*.json",
                    f"{normalized_prefix}**/assets/*",
                ],
            )
            files = read_catalog_snapshot_directory(
                downloaded_root,
                normalized_prefix=normalized_prefix,
                commit=commit,
            )
            assets = read_catalog_snapshot_assets(
                downloaded_root,
                normalized_prefix=normalized_prefix,
                commit=commit,
            )
        except HubInvalidResponse:
            raise
        except Exception as exc:
            _raise_public_error(exc, not_found="file")
        return CatalogDirectoryDocument(commit=commit, files=files), assets

    def read_repository_file(
        self,
        *,
        repo_id: str,
        commit: str,
        path: str,
    ) -> bytes:
        expected_commit = _full_commit(commit)
        _validate_repo_path(path)
        api = self._api_factory()
        key = (repo_id, expected_commit)
        with self._verify_lock:
            verified = key in self._verified_space_commits
        if not verified:
            _require_exact_space_commit(
                api,
                repo_id=repo_id,
                commit=expected_commit,
            )
            with self._verify_lock:
                self._verified_space_commits.add(key)
        try:
            downloaded = api.hf_hub_download(
                repo_id=repo_id,
                repo_type="space",
                filename=path,
                revision=expected_commit,
            )
            return _read_downloaded_file(downloaded)
        except HubInvalidResponse:
            raise
        except Exception as exc:
            _raise_public_error(exc, not_found="file")

    def download_repository_snapshot_with_progress(
        self, *, repo_id: str, commit: str, target: Path,
        on_progress: SnapshotProgress,
    ) -> RepositoryRevision:
        return self.download_repository_snapshot(
            repo_id=repo_id, commit=commit, target=target, on_progress=on_progress,
        )

    def download_repository_snapshot(
        self,
        *,
        repo_id: str,
        commit: str,
        target: Path,
        on_progress: SnapshotProgress | None = None,
    ) -> RepositoryRevision:
        expected_commit = _full_commit(commit)
        destination = Path(target)
        if destination.is_symlink() or not destination.is_dir():
            raise HubInvalidResponse(
                "Hugging Face snapshot target must be an existing directory"
            )
        try:
            if any(destination.iterdir()):
                raise HubInvalidResponse(
                    "Hugging Face snapshot target must be empty"
                )
        except OSError as exc:
            raise HubInvalidResponse(
                "Hugging Face snapshot target cannot be inspected"
            ) from exc
        destination = destination.resolve()

        api = self._api_factory()
        _require_exact_space_commit(
            api,
            repo_id=repo_id,
            commit=expected_commit,
        )
        try:
            progress_options: dict[str, Any] = {}
            if on_progress is not None:
                # HF's live aggregate total grows as concurrent files start.
                # Pin the denominator before any bytes are transferred instead.
                planned = api.snapshot_download(
                    repo_id=repo_id, repo_type="space", revision=expected_commit,
                    local_dir=destination, dry_run=True,
                    tqdm_class=snapshot_progress_bar(None, lambda *_: None),
                )
                sizes = [item.file_size for item in planned if item.will_download]
                known_sizes = [size for size in sizes if type(size) is int and size >= 0]
                total = sum(known_sizes) if len(known_sizes) == len(sizes) else None
                on_progress(0, total, 0)
                progress_options["tqdm_class"] = snapshot_progress_bar(total, on_progress)
            downloaded = api.snapshot_download(
                repo_id=repo_id,
                repo_type="space",
                revision=expected_commit,
                local_dir=destination,
                **progress_options,
            )
        except Exception as exc:
            _raise_public_error(exc, not_found="revision")
        if not isinstance(downloaded, str):
            raise HubInvalidResponse(
                "Hugging Face snapshot download returned an invalid path"
            )
        if Path(downloaded).resolve() != destination:
            raise HubInvalidResponse(
                "Hugging Face snapshot download did not use the target directory"
            )
        _remove_hub_local_metadata(destination)
        return RepositoryRevision(
            commit=expected_commit,
            url=(
                f"https://huggingface.co/spaces/{repo_id}/tree/"
                f"{expected_commit}"
            ),
        )


def _default_api_factory() -> HfApi:
    return HfApi(
        token=False,
        library_name="watcherobot",
        library_version=__version__,
    )


def _full_commit(value: object) -> str:
    if not isinstance(value, str) or _FULL_COMMIT_PATTERN.fullmatch(value) is None:
        raise HubInvalidResponse(
            "Hugging Face repository response requires a full commit SHA"
        )
    return value


def _validate_repo_path(path: str) -> None:
    normalized = PurePosixPath(path)
    if (
        not path
        or "\\" in path
        or normalized.is_absolute()
        or ".." in normalized.parts
        or normalized.as_posix() != path
    ):
        raise HubInvalidResponse(
            "Hugging Face repository file path is invalid"
        )


def read_bounded_hf_file(
    value: object,
    *,
    max_bytes: int = _MAX_SINGLE_FILE_BYTES,
    allow_oversize_sentinel: bool = False,
) -> bytes:
    """Read one downloaded Hugging Face file with an upper memory bound."""
    if not isinstance(value, str) or not value:
        raise HubInvalidResponse(
            "Hugging Face download returned an invalid local path"
        )
    try:
        with Path(value).open("rb") as stream:
            data = stream.read(max_bytes + 1)
    except OSError as exc:
        raise HubInvalidResponse(
            "Hugging Face downloaded file cannot be read"
        ) from exc
    if not allow_oversize_sentinel and len(data) > max_bytes:
        raise HubInvalidResponse(
            "Hugging Face downloaded file exceeds size limit"
        )
    return data


def _read_downloaded_file(value: object) -> bytes:
    return read_bounded_hf_file(value)


def _require_exact_space_commit(
    api: Any,
    *,
    repo_id: str,
    commit: str,
) -> None:
    try:
        exists = api.repo_exists(repo_id=repo_id, repo_type="space")
    except Exception as exc:
        _raise_public_error(exc, not_found="repository")
    if not exists:
        raise HubRepositoryNotFound("Hugging Face Space does not exist")
    try:
        info = api.repo_info(
            repo_id=repo_id,
            repo_type="space",
            revision=commit,
        )
    except Exception as exc:
        _raise_public_error(exc, not_found="revision")
    resolved_commit = _full_commit(getattr(info, "sha", None))
    if resolved_commit != commit:
        raise HubInvalidResponse(
            "Hugging Face Space did not resolve the requested commit"
        )


def _remove_hub_local_metadata(destination: Path) -> None:
    metadata = destination / ".cache" / "huggingface"
    if not metadata.exists():
        return
    if metadata.is_symlink() or not metadata.is_dir():
        raise HubInvalidResponse(
            "Hugging Face local download metadata path is unsafe"
        )
    for attempt in range(_METADATA_REMOVE_ATTEMPTS):
        try:
            shutil.rmtree(metadata)
            break
        except OSError:
            if not metadata.exists():
                break
            if attempt == _METADATA_REMOVE_ATTEMPTS - 1:
                break
            time.sleep(_METADATA_REMOVE_DELAY_SECONDS * (attempt + 1))
    try:
        metadata.parent.rmdir()
    except OSError:
        pass


def _raise_public_error(
    error: Exception,
    *,
    not_found: str,
) -> NoReturn:
    status = _http_status(error)
    if status == 404:
        if not_found == "repository":
            raise HubRepositoryNotFound(
                "Hugging Face public repository does not exist"
            ) from error
        if not_found == "revision":
            raise HubRevisionNotFound(
                "Hugging Face fixed commit does not exist"
            ) from error
        raise HubFileNotFound(
            "Hugging Face required repository file does not exist"
        ) from error
    if isinstance(error, (HfHubHTTPError, httpx.HTTPError, OSError)):
        raise HubNetworkError(
            "Hugging Face public repository request failed"
        ) from error
    if isinstance(error, ValueError):
        raise HubInvalidResponse(
            "Hugging Face public repository returned invalid data"
        ) from error
    raise HubNetworkError(
        "Hugging Face public repository request failed"
    ) from error


def _http_status(error: Exception) -> int | None:
    if not isinstance(error, HfHubHTTPError):
        return None
    response = error.response
    return response.status_code if response is not None else None
