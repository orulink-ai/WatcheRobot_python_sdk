"""Submit an already-published Application revision to the official catalog."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from watcherobot.application.images import validate_application_image_bytes
from watcherobot.runtime.daemon.application.manifest import (
    ApplicationManifestError,
    ApplicationManifestMetadata,
    parse_application_manifest,
)

from .catalog_submission import (
    CATALOG_DIR,
    CatalogDocumentError,
    CatalogPullRequestConflict,
    catalog_pull_request_title,
    plan_catalog_entry_submission,
)
from .check import ApplicationCheckResult, check_application
from .events import ErrorCode, EventSink, ProgressEvent
from .marketplace_icons import validate_application_icon_bytes
from .providers import get_provider
from .ports import (
    CredentialStore,
    HubAuthenticationError,
    HubCatalogConflict,
    HubClient,
    HubError,
    HubForkOutOfDate,
    HubNetworkError,
    HubRateLimitError,
    HubRevisionNotFound,
    PublishHubClient,
    RepositoryRevision,
)
from .publish import PublishError, _load_verified_identity


_SUBMIT_REQUIRED_METADATA = (
    "description",
    "author",
    "supported_host_platforms",
    "icon",
    "images",
)


class SubmitError(RuntimeError):
    """Sanitized catalog-submission failure with a stable machine contract."""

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
class SubmitResult:
    """Catalog state for one immutable published Application revision."""

    repo_id: str
    commit: str
    source_url: str
    pr_url: str
    pr_status: str
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "repo_id": self.repo_id,
            "commit": self.commit,
            "source_url": self.source_url,
            "pr_url": self.pr_url,
            "pr_status": self.pr_status,
        }
        if self.warnings:
            result["warnings"] = list(self.warnings)
        return result


def submit_application(
    application_dir: Path,
    *,
    provider: str,
    commit: str | None,
    credentials: CredentialStore,
    identity_hub: HubClient,
    publish_hub: PublishHubClient,
    events: EventSink,
    watcherobot_version: str | None = None,
) -> SubmitResult:
    """Validate a published snapshot and submit only its catalog reference."""

    get_provider(provider)
    events.emit(
        ProgressEvent(stage="checking", message="Validating Application")
    )
    local_application = check_application(
        application_dir,
        watcherobot_version=watcherobot_version,
    )
    _validate_submission_metadata(local_application)
    firmware_review_status: str | None = None
    warnings: list[str] = []
    if local_application.requires_firmware and local_application.requires_firmware.mode == "required":
        firmware_review_status, firmware_warning = _check_required_firmware_status(
            local_application.requires_firmware,
            provider=provider,
        )
        if firmware_warning is not None:
            warnings.append(firmware_warning)
            events.emit(
                ProgressEvent(
                    stage="checking_firmware",
                    message=firmware_warning,
                    data={
                        "firmware_id": local_application.requires_firmware.firmware_id,
                        "status": firmware_review_status,
                    },
                )
            )

    events.emit(
        ProgressEvent(
            stage="authenticating",
            message="Verifying selected provider login",
        )
    )
    try:
        identity, token = _load_verified_identity(
            credentials=credentials,
            identity_hub=identity_hub,
        )
    except PublishError as exc:
        raise SubmitError(exc.code, str(exc), details=exc.details) from exc

    repo_id = f"{identity.username}/WatcherRobot-{local_application.app_id}"
    if commit is None:
        events.emit(
            ProgressEvent(
                stage="resolving_commit",
                message="Resolving the immutable source commit",
                data={"repo_id": repo_id},
            )
        )
        try:
            revision = publish_hub.get_repository_head(token, repo_id=repo_id)
        except HubError as exc:
            raise _remote_error(
                "Unable to resolve the published Space commit",
                exc,
                details={"repo_id": repo_id},
            )
    else:
        try:
            revision = RepositoryRevision(
                commit=commit,
                url=get_provider(provider).source_url(repo_id, commit),
            )
        except ValueError as exc:
            raise SubmitError(
                ErrorCode.APP_MANIFEST_INVALID,
                "Catalog submission commit must be a full lowercase 40-character SHA",
                details={"repo_id": repo_id},
            ) from exc

    source_details: dict[str, object] = {
        "repo_id": repo_id,
        "commit": revision.commit,
        "source_url": revision.url,
    }
    events.emit(
        ProgressEvent(
            stage="verifying_source",
            message="Verifying the published Application snapshot",
            data=source_details,
        )
    )
    try:
        manifest_document = publish_hub.read_repository_file(
            token,
            repo_id=repo_id,
            commit=revision.commit,
            path="app.json",
        )
    except HubError as exc:
        raise _remote_error(
            "Unable to read app.json from the published commit",
            exc,
            details=source_details,
        )
    try:
        remote_application = parse_application_manifest(
            manifest_document,
            watcherobot_version=watcherobot_version,
        )
    except ApplicationManifestError as exc:
        raise SubmitError(
            ErrorCode.APP_MANIFEST_INVALID,
            "The published commit contains an invalid app.json",
            details=source_details,
        ) from exc
    _validate_submission_metadata(remote_application)
    if local_application.to_dict() != remote_application.to_dict():
        raise SubmitError(
            ErrorCode.APP_MANIFEST_INVALID,
            "Local app.json does not match the published commit; publish the "
            "current project or check out the matching source before submitting",
            details=source_details,
        )
    try:
        icon_data = publish_hub.read_repository_file(
            token,
            repo_id=repo_id,
            commit=revision.commit,
            path=remote_application.icon,
        )
    except HubError as exc:
        raise _remote_error(
            "Unable to read the Application icon from the published commit",
            exc,
            details=source_details,
        )
    if not validate_application_icon_bytes(icon_data):
        raise SubmitError(
            ErrorCode.APP_MANIFEST_INVALID,
            f"Published icon '{remote_application.icon}' must be a valid supported image up to 5 MiB",
            details=source_details,
        )
    for image_path in remote_application.images:
        try:
            image_data = publish_hub.read_repository_file(
                token,
                repo_id=repo_id,
                commit=revision.commit,
                path=image_path,
            )
        except HubError as exc:
            raise _remote_error(
                f"Unable to read Application image '{image_path}' from the published commit",
                exc,
                details=source_details,
            )
        try:
            validate_application_image_bytes(
                image_data,
                label=f"Published image '{image_path}'",
                expected_path=image_path,
                error_type=ApplicationManifestError,
            )
        except ApplicationManifestError as exc:
            raise SubmitError(
                ErrorCode.APP_MANIFEST_INVALID,
                str(exc),
                details=source_details,
            ) from exc

    events.emit(
        ProgressEvent(
            stage="updating_catalog",
            message="Preparing the official marketplace submission",
            data={"repo_id": repo_id, "commit": revision.commit},
        )
    )
    try:
        catalog = publish_hub.read_catalog_directory(
            token,
            repo_id=get_provider(provider).catalog,
            prefix=f"{CATALOG_DIR}/",
        )
        open_pull_requests = publish_hub.list_open_catalog_pull_requests(
            token,
            repo_id=get_provider(provider).catalog,
            author=identity.username,
        )
        plan = plan_catalog_entry_submission(
            catalog,
            open_pull_requests=open_pull_requests,
            app_id=local_application.app_id,
            repo_id=repo_id,
            commit=revision.commit,
        )
    except CatalogDocumentError as exc:
        raise SubmitError(
            ErrorCode.CATALOG_INVALID,
            "The official Application marketplace is invalid; submission stopped",
            details=source_details,
        ) from exc
    except CatalogPullRequestConflict as exc:
        raise SubmitError(
            ErrorCode.CATALOG_PR_CONFLICT,
            "This Application already has a pending marketplace PR for "
            "another commit",
            details={**source_details, "pr_url": exc.pull_request.url},
        ) from exc
    except HubError as exc:
        raise _remote_error(
            "Unable to read the official marketplace or pull request status",
            exc,
            details=source_details,
        )

    if plan.status == "already_listed":
        return SubmitResult(
            repo_id=repo_id,
            commit=revision.commit,
            source_url=revision.url,
            pr_url="",
            pr_status="already_listed",
        )
    if plan.status == "pending":
        assert plan.pull_request is not None
        return SubmitResult(
            repo_id=repo_id,
            commit=revision.commit,
            source_url=revision.url,
            pr_url=plan.pull_request.url,
            pr_status="pending",
            warnings=tuple(warnings),
        )

    assert plan.content is not None
    try:
        pull_request = publish_hub.create_catalog_pull_request(
            token,
            repo_id=get_provider(provider).catalog,
            path=plan.path,
            content=plan.content,
            parent_commit=plan.parent_commit,
            title=catalog_pull_request_title(repo_id, revision.commit),
            description=_catalog_pull_request_description(
                remote_application,
                provider=provider,
                repo_id=repo_id,
                commit=revision.commit,
                source_url=revision.url,
                firmware_review_status=firmware_review_status,
            ),
        )
    except HubForkOutOfDate as exc:
        fork_url = get_provider(provider).repository_url(exc.fork_id)
        raise SubmitError(
            ErrorCode.REMOTE_ERROR,
            f"你的 Fork 缺少本次投稿所需的官方目录提交。请打开 {fork_url}，"
            "先同步上游目录，再重新执行投稿。尚未创建投稿分支、文件提交或 PR。",
            details={
                **source_details,
                "reason": "fork_sync_required",
                "fork_repo_id": exc.fork_id,
                "fork_url": fork_url,
                "upstream_repo_id": exc.upstream_repo_id,
                "required_commit": exc.required_commit,
            },
        ) from exc
    except HubCatalogConflict as exc:
        raise SubmitError(
            ErrorCode.CATALOG_PR_CONFLICT,
            "The official marketplace changed; submit again to create a new PR",
            details=source_details,
        ) from exc
    except HubNetworkError as exc:
        raise _remote_error(
            "Unable to confirm the official marketplace pull request; a remote write "
            "may have succeeded. Check your fork branches and pending pull requests "
            "before retrying",
            exc,
            details=source_details,
        ) from exc
    except HubError as exc:
        raise _remote_error(
            "Unable to create the official marketplace pull request",
            exc,
            details=source_details,
        )
    return SubmitResult(
        repo_id=repo_id,
        commit=revision.commit,
        source_url=revision.url,
        pr_url=pull_request.url,
        pr_status="pending",
        warnings=tuple(warnings),
    )


def _check_required_firmware_status(
    requirement: object,
    *,
    provider: str,
) -> tuple[str, str | None]:
    """Check whether a required firmware is already in the reviewed catalog without blocking submission."""
    from watcherobot.firmware.catalog import resolve_release
    from watcherobot.firmware.contract import FirmwareError, FirmwareRequirement
    from watcherobot.firmware.platforms import FirmwarePlatform

    assert isinstance(requirement, FirmwareRequirement)
    try:
        _, releases = FirmwarePlatform(provider).catalog()
        resolve_release(requirement, releases, provider=provider)
    except FirmwareError:
        return (
            "pending_review",
            f"Required firmware '{requirement.firmware_id}' ({requirement.version_spec}) "
            f"is not yet in the reviewed {provider} firmware catalog; "
            "reviewers must merge the firmware submission before merging this Application PR",
        )
    except Exception:
        return (
            "unavailable",
            f"Unable to verify required firmware '{requirement.firmware_id}' "
            f"in the {provider} firmware catalog; reviewers must confirm it is approved before merging",
        )
    return "reviewed", None


def _validate_submission_metadata(
    application: ApplicationCheckResult | ApplicationManifestMetadata,
) -> None:
    if application.schema_version not in (2, 3):
        raise ApplicationManifestError(
            "Catalog submission requires app.json schema_version 2 or 3"
        )
    missing = [
        field
        for field in _SUBMIT_REQUIRED_METADATA
        if not getattr(application, field)
    ]
    if missing:
        raise ApplicationManifestError(
            "Catalog submission requires non-empty app.json fields: "
            + ", ".join(missing)
        )


def _catalog_pull_request_description(
    application: ApplicationManifestMetadata,
    *,
    provider: str,
    repo_id: str,
    commit: str,
    source_url: str,
    firmware_review_status: str | None = None,
) -> str:
    raw_segment = "resolve" if provider == "huggingface" else "raw"
    repo_base = get_provider(provider).repository_url(repo_id)
    icon_url = f"{repo_base}/{raw_segment}/{commit}/{quote(application.icon, safe='/')}"
    icon_preview = f"![Application icon]({icon_url})\n\n"
    icon_value = f"`{_markdown_table_text(application.icon)}`"
    images_value = (
        ", ".join(f"`{_markdown_table_text(path)}`" for path in application.images)
        or "None"
    )
    image_previews = "\n\n".join(
        f"![{'Application cover' if index == 0 else f'Application image {index + 1}'}]"
        f"({repo_base}/{raw_segment}/{commit}/{quote(path, safe='/')})"
        for index, path in enumerate(application.images)
    )
    gallery_section = f"\n\n## Preview images\n\n{image_previews}" if image_previews else ""
    dependencies = (
        ", ".join(f"`{dependency}`" for dependency in application.dependencies)
        or "None"
    )
    rows_list: list[tuple[str, str]] = [
        ("Name", _markdown_table_text(application.name)),
        ("Application ID", f"`{application.app_id}`"),
        ("Version", f"`{application.version}`"),
        ("Author", _markdown_table_text(application.author)),
        ("Description", _markdown_table_text(application.description)),
        ("SDK requirement", f"`{application.requires_watcherobot}`"),
        (
            "Host platforms",
            _markdown_table_text(
                ", ".join(
                    {"windows": "Windows", "macos": "macOS"}.get(
                        platform,
                        platform,
                    )
                    for platform in application.supported_host_platforms
                )
            ),
        ),
        ("Dependencies", dependencies),
        ("Icon", icon_value),
        ("Images", images_value),
    ]
    firmware_notice = ""
    if application.requires_firmware is not None:
        req = application.requires_firmware
        if req.mode == "required":
            status_label = {
                "reviewed": "Reviewed",
                "pending_review": "Pending firmware review",
                "unavailable": "Catalog lookup unavailable (verify before merge)",
            }.get(firmware_review_status or "", "Pending firmware review")
            rows_list.append(
                (
                    "Required firmware",
                    f"`{_markdown_table_text(req.firmware_id)}` "
                    f"(`{_markdown_table_text(req.version_spec)}`, "
                    f"recommended `{_markdown_table_text(req.recommended_version)}`) — {status_label}",
                )
            )
            if firmware_review_status != "reviewed":
                firmware_notice = (
                    "\n\n> **Firmware dependency notice**: "
                    f"Required firmware `{_markdown_table_text(req.firmware_id)}` "
                    f"(`{_markdown_table_text(req.version_spec)}`, "
                    f"recommended `{_markdown_table_text(req.recommended_version)}`) "
                    f"is not confirmed in the reviewed `{provider}` firmware catalog yet. "
                    "Please review and merge the matching firmware submission **before** "
                    "merging this Application pull request."
                )
        else:
            rows_list.append(("Required firmware", "Not required"))
    table = "\n".join(
        ["| Field | Value |", "| --- | --- |"]
        + [f"| {label} | {value} |" for label, value in rows_list]
    )
    return (
        "# Application review\n\n"
        f"{icon_preview}"
        f"{table}"
        f"{firmware_notice}"
        f"{gallery_section}\n\n"
        f"[View fixed source]({source_url})\n\n"
        f"Space: `{repo_id}`  \n"
        f"Commit: `{commit}`"
    )


def _markdown_table_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r\n", "<br>")
        .replace("\r", "<br>")
        .replace("\n", "<br>")
    )


def _remote_error(
    message: str,
    error: Exception,
    *,
    details: dict[str, object] | None = None,
) -> SubmitError:
    if isinstance(error, HubRateLimitError):
        message = "Remote request rate limit exceeded; wait before retrying"
    elif isinstance(error, HubRevisionNotFound):
        message = "找不到指定的源码提交，请使用 publish 返回的完整提交 SHA，不能使用目录树 SHA。"
    code = (
        ErrorCode.AUTH_REQUIRED
        if isinstance(error, HubAuthenticationError)
        else ErrorCode.REMOTE_ERROR
    )
    return SubmitError(code, message, details=details)
