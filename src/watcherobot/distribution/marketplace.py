"""Official Application marketplace reads independent from Hub transport."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any
from packaging.specifiers import SpecifierSet

from watcherobot import __version__
from watcherobot.application.images import is_safe_relative_posix_path
from watcherobot.runtime.daemon.application.manifest import (
    ApplicationManifestError,
    ApplicationManifestMetadata,
    current_host_platform,
    parse_application_manifest,
)
from watcherobot.runtime.windows_paths import filesystem_path

from .catalog_submission import (
    CATALOG_DIR,
    CatalogDocumentError,
    CatalogEntry,
    parse_catalog_directory_entries,
)
from .events import ErrorCode, EventSink, ProgressEvent
from .providers import get_provider
from .marketplace_icons import (
    MAX_CATALOG_COVER_BYTES,
    MAX_CATALOG_ICON_BYTES,
    cover_data_url,
    image_data_url,
    read_marketplace_cover,
    read_marketplace_icon,
)
from .ports import HubError, HubInvalidResponse, HubRateLimitError, MarketplaceHubClient

_MARKETPLACE_CACHE_SCHEMA_VERSION = 2
_MAX_CONCURRENT_ENTRIES = 8
_MAX_CACHE_FILE_BYTES = 8 * 1024 * 1024
_MAX_CACHED_ENTRIES = 128
_MIN_COVER_BUDGET_BYTES = 256


def default_marketplace_cache_root() -> Path:
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return (
            Path(os.environ["LOCALAPPDATA"])
            / "WatcheRobot"
            / "distribution"
            / "marketplace-cache"
        )
    return Path.home() / ".cache" / "watcherobot" / "marketplace-cache"


class MarketplaceError(RuntimeError):
    """Sanitized official-marketplace failure with a stable error code."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: dict[str, object] | None = None,
    ) -> None:
        self.code = code
        self.details = dict(details or {})
        super().__init__(message)


@dataclass(frozen=True)
class MarketplaceApplication:
    """One reviewed fixed Application version for Desktop presentation."""

    repo_id: str
    commit: str
    source_url: str
    schema_version: int
    app_id: str
    name: str
    version: str
    requires_watcherobot: str
    dependencies: tuple[str, ...]
    description: str
    author: str
    icon: str
    compatible: bool
    supported_host_platforms: tuple[str, ...] = ()
    host_compatible: bool = False
    icon_data_url: str | None = None
    images: tuple[str, ...] = ()
    cover_data_url: str | None = None
    requires_firmware: dict[str, object] | None = None

    @classmethod
    def from_metadata(
        cls,
        *,
        repo_id: str,
        commit: str,
        metadata: ApplicationManifestMetadata,
        provider: str,
        watcherobot_version: str,
    ) -> MarketplaceApplication:
        return cls(
            repo_id=repo_id,
            commit=commit,
            source_url=(
                get_provider(provider).source_url(repo_id, commit)
            ),
            schema_version=metadata.schema_version,
            requires_firmware=(metadata.requires_firmware.to_dict() if metadata.requires_firmware else None),
            app_id=metadata.app_id,
            name=metadata.name,
            version=metadata.version,
            requires_watcherobot=metadata.requires_watcherobot,
            dependencies=metadata.dependencies,
            supported_host_platforms=metadata.supported_host_platforms,
            description=metadata.description,
            author=metadata.author,
            icon=metadata.icon,
            images=metadata.images,
            compatible=(SpecifierSet(metadata.application_protocol).contains("1") if metadata.schema_version == 3 else metadata.supports_watcherobot(watcherobot_version)),
            host_compatible=metadata.supports_current_host_platform(),
        )

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "repo_id": self.repo_id,
            "commit": self.commit,
            "source_url": self.source_url,
            "schema_version": self.schema_version,
            "id": self.app_id,
            "name": self.name,
            "version": self.version,
            "requires_watcherobot": self.requires_watcherobot,
            "dependencies": list(self.dependencies),
            "supported_host_platforms": list(self.supported_host_platforms),
            "description": self.description,
            "author": self.author,
            "icon": self.icon,
            "images": list(self.images),
            "compatible": self.compatible,
            "host_compatible": self.host_compatible,
        }
        if self.requires_firmware is not None:
            result["requires_firmware"] = self.requires_firmware
        if self.icon_data_url is not None:
            result["icon_data_url"] = self.icon_data_url
        if self.cover_data_url is not None:
            result["cover_data_url"] = self.cover_data_url
        return result


@dataclass(frozen=True)
class OfficialMarketplace:
    """One successfully loaded immutable view of the official catalog."""

    catalog_commit: str
    applications: tuple[MarketplaceApplication, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "catalog_commit": self.catalog_commit,
            "applications": [app.to_dict() for app in self.applications],
        }


class _NullEvents:
    def emit(self, event: object) -> None:
        del event


@dataclass(frozen=True)
class _ResolvedEntry:
    entry: CatalogEntry
    metadata: ApplicationManifestMetadata
    icon_data_url: str | None
    cover_data_url: str | None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".cache-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=True)
                stream.flush()
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
    except OSError:
        pass


def _entry_cache_path(cache_root: Path, provider: str, repo_id: str, commit: str) -> Path:
    digest = hashlib.sha256(
        f"{_MARKETPLACE_CACHE_SCHEMA_VERSION}:{provider}:{repo_id}:{commit}".encode("utf-8")
    ).hexdigest()
    return filesystem_path(cache_root) / provider / "entries" / f"{digest}.json"


def _read_cached_entry(
    cache_root: Path | None,
    *,
    provider: str,
    entry: CatalogEntry,
) -> _ResolvedEntry | None:
    if cache_root is None:
        return None
    path = _entry_cache_path(cache_root, provider, entry.repo_id, entry.commit)
    try:
        if not path.is_file() or path.stat().st_size > _MAX_CACHE_FILE_BYTES:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != _MARKETPLACE_CACHE_SCHEMA_VERSION
            or payload.get("repo_id") != entry.repo_id
            or payload.get("commit") != entry.commit
        ):
            return None
        manifest_text = payload.get("manifest_json")
        if not isinstance(manifest_text, str):
            return None
        metadata = parse_application_manifest(manifest_text.encode("utf-8"))
        icon_val = payload.get("icon_data_url")
        cover_val = payload.get("cover_data_url")
        if icon_val is not None and not isinstance(icon_val, str):
            return None
        if cover_val is not None and not isinstance(cover_val, str):
            return None
        return _ResolvedEntry(
            entry=entry,
            metadata=metadata,
            icon_data_url=icon_val,
            cover_data_url=cover_val,
        )
    except (OSError, ValueError, ApplicationManifestError):
        return None


def _write_cached_entry(
    cache_root: Path | None,
    *,
    provider: str,
    entry: CatalogEntry,
    manifest_document: bytes,
    icon_data_url_value: str | None,
    cover_data_url_value: str | None,
) -> None:
    if cache_root is None:
        return
    try:
        manifest_text = manifest_document.decode("utf-8")
    except UnicodeDecodeError:
        return
    path = _entry_cache_path(cache_root, provider, entry.repo_id, entry.commit)
    _atomic_write_json(
        path,
        {
            "schema_version": _MARKETPLACE_CACHE_SCHEMA_VERSION,
            "repo_id": entry.repo_id,
            "commit": entry.commit,
            "manifest_json": manifest_text,
            "icon_data_url": icon_data_url_value,
            "cover_data_url": cover_data_url_value,
        },
    )
    _prune_cached_entries(path.parent)


def _prune_cached_entries(entries_dir: Path) -> None:
    try:
        files = [p for p in entries_dir.glob("*.json") if p.is_file()]
        if len(files) <= _MAX_CACHED_ENTRIES:
            return
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in files[_MAX_CACHED_ENTRIES:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


def _snapshot_cache_path(cache_root: Path, provider: str) -> Path:
    return filesystem_path(cache_root) / provider / "snapshot.json"


def _read_cached_snapshot(
    cache_root: Path | None,
    *,
    provider: str,
    expected_commit: str,
    installed_version: str,
) -> OfficialMarketplace | None:
    if cache_root is None:
        return None
    path = _snapshot_cache_path(cache_root, provider)
    try:
        if not path.is_file() or path.stat().st_size > _MAX_CACHE_FILE_BYTES:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != _MARKETPLACE_CACHE_SCHEMA_VERSION
            or payload.get("provider") != provider
            or payload.get("catalog_commit") != expected_commit
            or payload.get("watcherobot_version") != installed_version
            or payload.get("host_platform") != current_host_platform()
        ):
            return None
        raw_apps = payload.get("applications")
        if not isinstance(raw_apps, list):
            return None
        apps: list[MarketplaceApplication] = []
        for item in raw_apps:
            if not isinstance(item, dict):
                return None
            apps.append(
                MarketplaceApplication(
                    repo_id=str(item["repo_id"]),
                    commit=str(item["commit"]),
                    source_url=str(item["source_url"]),
                    schema_version=int(item["schema_version"]),
                    app_id=str(item["id"]),
                    name=str(item["name"]),
                    version=str(item["version"]),
                    requires_watcherobot=str(item["requires_watcherobot"]),
                    dependencies=tuple(item.get("dependencies", ())),
                    supported_host_platforms=tuple(item.get("supported_host_platforms", ())),
                    description=str(item.get("description", "")),
                    author=str(item.get("author", "")),
                    icon=str(item.get("icon", "")),
                    images=tuple(item.get("images", ())),
                    compatible=bool(item["compatible"]),
                    host_compatible=bool(item["host_compatible"]),
                    icon_data_url=item.get("icon_data_url"),
                    cover_data_url=item.get("cover_data_url"),
                    requires_firmware=item.get("requires_firmware"),
                )
            )
        return OfficialMarketplace(
            catalog_commit=expected_commit,
            applications=tuple(apps),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_cached_snapshot(
    cache_root: Path | None,
    *,
    provider: str,
    marketplace: OfficialMarketplace,
    installed_version: str,
) -> None:
    if cache_root is None:
        return
    path = _snapshot_cache_path(cache_root, provider)
    _atomic_write_json(
        path,
        {
            "schema_version": _MARKETPLACE_CACHE_SCHEMA_VERSION,
            "provider": provider,
            "catalog_commit": marketplace.catalog_commit,
            "watcherobot_version": installed_version,
            "host_platform": current_host_platform(),
            "applications": [app.to_dict() for app in marketplace.applications],
        },
    )


def _fetch_entry(
    entry: CatalogEntry,
    *,
    provider: str,
    hub: MarketplaceHubClient,
    cache_root: Path | None,
    read_icon: bool = True,
    read_cover: bool = True,
) -> _ResolvedEntry:
    cached = _read_cached_entry(cache_root, provider=provider, entry=entry)
    if cached is not None:
        return cached

    source_details: dict[str, object] = {
        "repo_id": entry.repo_id,
        "commit": entry.commit,
    }
    try:
        manifest_document = hub.read_repository_file(
            repo_id=entry.repo_id,
            commit=entry.commit,
            path="app.json",
        )
    except HubError as exc:
        raise MarketplaceError(
            _hub_error_code(exc),
            "Unable to load the latest Application marketplace",
            details={**source_details, **_http_details(exc, "reading_manifest")},
        ) from exc
    try:
        metadata = parse_application_manifest(manifest_document)
    except ApplicationManifestError as exc:
        raise MarketplaceError(
            ErrorCode.CATALOG_INVALID,
            "An Application manifest in the official marketplace is invalid",
            details=source_details,
        ) from exc
    if metadata.schema_version not in (2, 3):
        raise MarketplaceError(
            ErrorCode.CATALOG_INVALID,
            "An Application manifest in the official marketplace must use schema_version 2 or 3",
            details=source_details,
        )
    expected_repo_id = f"WatcherRobot-{metadata.app_id}"
    if entry.repo_id.split("/", 1)[1] != expected_repo_id:
        raise MarketplaceError(
            ErrorCode.CATALOG_INVALID,
            "A marketplace Space does not match its Application ID",
            details={**source_details, "id": metadata.app_id},
        )

    icon_val: str | None = None
    cover_val: str | None = None
    wanted_icon = (
        metadata.icon
        if (read_icon and metadata.icon and is_safe_relative_posix_path(metadata.icon))
        else None
    )
    wanted_cover = (
        metadata.images[0]
        if (read_cover and metadata.images and is_safe_relative_posix_path(metadata.images[0]))
        else None
    )

    batch_reader = getattr(hub, "read_repository_files", None)
    batch_failed = False
    if callable(batch_reader) and (wanted_icon or wanted_cover):
        paths_to_read = [p for p in (wanted_icon, wanted_cover) if p]
        try:
            blobs = batch_reader(
                repo_id=entry.repo_id,
                commit=entry.commit,
                paths=paths_to_read,
            )
        except HubError:
            blobs = {}
            batch_failed = True
        if not batch_failed:
            if wanted_icon and wanted_icon in blobs:
                icon_val = image_data_url(blobs[wanted_icon]) or cover_data_url(blobs[wanted_icon])
            if wanted_cover and wanted_cover in blobs:
                cover_val = cover_data_url(blobs[wanted_cover])
    if (not callable(batch_reader) or batch_failed) and (wanted_icon or wanted_cover):
        if wanted_icon:
            icon_val = read_marketplace_icon(
                hub,
                repo_id=entry.repo_id,
                commit=entry.commit,
                path=wanted_icon,
            )
        if wanted_cover:
            cover_val = read_marketplace_cover(
                hub,
                repo_id=entry.repo_id,
                commit=entry.commit,
                path=wanted_cover,
            )

    if read_icon and read_cover:
        _write_cached_entry(
            cache_root,
            provider=provider,
            entry=entry,
            manifest_document=manifest_document,
            icon_data_url_value=icon_val,
            cover_data_url_value=cover_val,
        )

    return _ResolvedEntry(
        entry=entry,
        metadata=metadata,
        icon_data_url=icon_val,
        cover_data_url=cover_val,
    )


def load_official_marketplace(
    *,
    provider: str,
    hub: MarketplaceHubClient,
    events: EventSink | None = None,
    watcherobot_version: str | None = None,
    cache_root: Path | None = None,
) -> OfficialMarketplace:
    """Read the official list and each app.json at its reviewed commit."""

    catalog_repo = get_provider(provider).catalog
    installed_version = watcherobot_version or __version__
    effective_cache_root = cache_root
    if effective_cache_root is None and getattr(hub, "supports_marketplace_cache", False):
        effective_cache_root = default_marketplace_cache_root()
    sink: EventSink = events or _NullEvents()
    sink.emit(
        ProgressEvent(
            stage="fetching_catalog",
            message="Loading official Application marketplace",
        )
    )

    if effective_cache_root is not None:
        latest_commit_fn = getattr(hub, "latest_catalog_commit", None)
        if callable(latest_commit_fn):
            try:
                latest_commit = latest_commit_fn(repo_id=catalog_repo)
            except HubError as exc:
                raise MarketplaceError(
                    _hub_error_code(exc),
                    "Unable to load the latest Application marketplace",
                    details=_http_details(exc, "fetching_catalog"),
                ) from exc
            if isinstance(latest_commit, str):
                cached_snapshot = _read_cached_snapshot(
                    effective_cache_root,
                    provider=provider,
                    expected_commit=latest_commit,
                    installed_version=installed_version,
                )
                if cached_snapshot is not None:
                    return cached_snapshot

    try:
        document = hub.read_public_catalog_directory(
            repo_id=catalog_repo,
            prefix=f"{CATALOG_DIR}/",
        )
    except HubError as exc:
        raise MarketplaceError(
            _hub_error_code(exc),
            "Unable to load the latest Application marketplace",
            details=_http_details(exc, "fetching_catalog"),
        ) from exc

    try:
        entries = parse_catalog_directory_entries(document.files)
    except CatalogDocumentError as exc:
        raise MarketplaceError(
            ErrorCode.CATALOG_INVALID,
            "The official Application marketplace is invalid",
        ) from exc

    for entry in entries:
        sink.emit(
            ProgressEvent(
                stage="reading_manifest",
                message="Reading immutable Application metadata",
                data={"repo_id": entry.repo_id, "commit": entry.commit},
            )
        )

    # Use bounded concurrency only when a real thread-safe hub or cache is active and > 1 entry.
    # For single entries or tiny budgets, keep execution direct and deterministic.
    use_parallel = len(entries) > 1 and (
        effective_cache_root is not None or callable(getattr(hub, "latest_catalog_commit", None))
    )
    resolved_entries: list[_ResolvedEntry]
    if use_parallel:
        workers = min(_MAX_CONCURRENT_ENTRIES, len(entries))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(
                    _fetch_entry,
                    entry,
                    provider=provider,
                    hub=hub,
                    cache_root=effective_cache_root,
                )
                for entry in entries
            ]
            resolved_entries = [future.result() for future in futures]
    else:
        resolved_entries = []
        icon_budget_probe = MAX_CATALOG_ICON_BYTES
        cover_budget_probe = MAX_CATALOG_COVER_BYTES
        for entry in entries:
            resolved = _fetch_entry(
                entry,
                provider=provider,
                hub=hub,
                cache_root=effective_cache_root,
                read_icon=icon_budget_probe > 0,
                read_cover=cover_budget_probe >= _MIN_COVER_BUDGET_BYTES,
            )
            if resolved.icon_data_url is not None and len(resolved.icon_data_url) <= icon_budget_probe:
                icon_budget_probe -= len(resolved.icon_data_url)
            if resolved.cover_data_url is not None and len(resolved.cover_data_url) <= cover_budget_probe:
                cover_budget_probe -= len(resolved.cover_data_url)
            resolved_entries.append(resolved)

    applications: list[MarketplaceApplication] = []
    seen_app_ids: set[str] = set()
    icon_budget = MAX_CATALOG_ICON_BYTES
    cover_budget = MAX_CATALOG_COVER_BYTES
    for resolved in resolved_entries:
        entry = resolved.entry
        metadata = resolved.metadata
        source_details: dict[str, object] = {
            "repo_id": entry.repo_id,
            "commit": entry.commit,
        }
        if metadata.app_id in seen_app_ids:
            raise MarketplaceError(
                ErrorCode.CATALOG_INVALID,
                "The official marketplace contains a duplicate Application ID",
                details={**source_details, "id": metadata.app_id},
            )
        seen_app_ids.add(metadata.app_id)
        application = MarketplaceApplication.from_metadata(
            repo_id=entry.repo_id,
            commit=entry.commit,
            metadata=metadata,
            provider=provider,
            watcherobot_version=installed_version,
        )
        if resolved.icon_data_url is not None and len(resolved.icon_data_url) <= icon_budget:
            application = replace(application, icon_data_url=resolved.icon_data_url)
            icon_budget -= len(resolved.icon_data_url)
        if resolved.cover_data_url is not None and len(resolved.cover_data_url) <= cover_budget:
            application = replace(application, cover_data_url=resolved.cover_data_url)
            cover_budget -= len(resolved.cover_data_url)
        applications.append(application)

    marketplace = OfficialMarketplace(
        catalog_commit=document.commit,
        applications=tuple(applications),
    )
    _write_cached_snapshot(
        effective_cache_root,
        provider=provider,
        marketplace=marketplace,
        installed_version=installed_version,
    )
    return marketplace


def _hub_error_code(error: HubError) -> ErrorCode:
    if isinstance(error, HubRateLimitError):
        return ErrorCode.RATE_LIMITED
    if isinstance(error, HubInvalidResponse):
        return ErrorCode.CATALOG_INVALID
    return ErrorCode.REMOTE_ERROR


def _http_details(error: HubError, stage: str) -> dict[str, object]:
    status = error.http_status
    if type(status) is int and 100 <= status <= 599:
        return {"http_status": status, "stage": stage}
    return {}
