"""Official Application marketplace reads independent from Hub transport."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from packaging.specifiers import SpecifierSet

from watcherobot import __version__
from watcherobot.runtime.daemon.application.manifest import (
    ApplicationManifestError,
    ApplicationManifestMetadata,
    parse_application_manifest,
)

from .catalog_submission import (
    CATALOG_DIR,
    CatalogDocumentError,
    parse_catalog_directory_entries,
)
from .events import ErrorCode, EventSink, ProgressEvent
from .providers import get_provider
from .marketplace_icons import (
    MAX_CATALOG_COVER_BYTES,
    MAX_CATALOG_ICON_BYTES,
    read_marketplace_cover,
    read_marketplace_icon,
)
from .ports import HubError, HubInvalidResponse, HubRateLimitError, MarketplaceHubClient
from .visual_templates import (
    default_app_cover_data_url,
    default_app_icon_data_url,
    resolve_category,
)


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
    visual_template_category: str | None = None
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
            compatible=(SpecifierSet(metadata.application_protocol).contains('1') if metadata.schema_version == 3 else metadata.supports_watcherobot(watcherobot_version)),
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
        if self.visual_template_category is not None:
            result["visual_template_category"] = self.visual_template_category
        return result


@dataclass(frozen=True)
class OfficialMarketplace:
    """One successfully loaded immutable view of the official catalog."""

    catalog_commit: str
    applications: tuple[MarketplaceApplication, ...]
    visual_templates: dict[str, dict[str, str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "catalog_commit": self.catalog_commit,
            "applications": [app.to_dict() for app in self.applications],
        }
        if self.visual_templates:
            result["visual_templates"] = {
                category: dict(assets)
                for category, assets in self.visual_templates.items()
            }
        return result


class _NullEvents:
    def emit(self, event: object) -> None:
        del event


def load_official_marketplace(
    *,
    provider: str,
    hub: MarketplaceHubClient,
    events: EventSink | None = None,
    watcherobot_version: str | None = None,
) -> OfficialMarketplace:
    """Read the official list and each app.json at its reviewed commit."""

    get_provider(provider)
    sink: EventSink = events or _NullEvents()
    sink.emit(
        ProgressEvent(
            stage="fetching_catalog",
            message="Loading official Application marketplace",
        )
    )
    try:
        document = hub.read_public_catalog_directory(
            repo_id=get_provider(provider).catalog,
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

    installed_version = watcherobot_version or __version__
    applications: list[MarketplaceApplication] = []
    visual_templates: dict[str, dict[str, str]] = {}
    seen_app_ids: set[str] = set()
    icon_budget = MAX_CATALOG_ICON_BYTES
    cover_budget = MAX_CATALOG_COVER_BYTES
    for entry in entries:
        source_details: dict[str, object] = {
            "repo_id": entry.repo_id,
            "commit": entry.commit,
        }
        sink.emit(
            ProgressEvent(
                stage="reading_manifest",
                message="Reading immutable Application metadata",
                data=source_details,
            )
        )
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
        if metadata.icon and icon_budget > 0:
            icon = read_marketplace_icon(
                hub, repo_id=entry.repo_id, commit=entry.commit, path=metadata.icon,
            )
            if icon is not None and len(icon) <= icon_budget:
                application = replace(application, icon_data_url=icon)
                icon_budget -= len(icon)
        if metadata.images and cover_budget >= 256:
            cover = read_marketplace_cover(
                hub,
                repo_id=entry.repo_id,
                commit=entry.commit,
                path=metadata.images[0],
            )
            if cover is not None and len(cover) <= cover_budget:
                application = replace(application, cover_data_url=cover)
                cover_budget -= len(cover)
        if application.icon_data_url is None or application.cover_data_url is None:
            category = resolve_category(
                None, metadata.app_id, metadata.name, metadata.description,
            )
            application = replace(application, visual_template_category=category)
            bucket = visual_templates.setdefault(category, {})
            if application.icon_data_url is None:
                bucket.setdefault("app_icon_data_url", default_app_icon_data_url(category))
            if application.cover_data_url is None:
                bucket.setdefault("app_cover_data_url", default_app_cover_data_url(category))
        applications.append(application)

    return OfficialMarketplace(
        catalog_commit=document.commit,
        applications=tuple(applications),
        visual_templates=visual_templates,
    )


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
