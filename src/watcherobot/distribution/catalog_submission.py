"""Strict official-catalog updates and idempotent pull-request planning."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .ports import CatalogDirectoryDocument, CatalogDocument, CatalogPullRequest


_FULL_COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_SPACE_ID_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$"
)
_PULL_REQUEST_TITLE_PREFIX = "WatcherRobot catalog: "
CATALOG_REPO_ID = "Orulink/watcherobot-app-store"
CATALOG_DIR = "apps"
CATALOG_PATH = "app-list.json"


class CatalogDocumentError(RuntimeError):
    """The public catalog cannot be safely updated."""

    code = "catalog_invalid"


class CatalogPullRequestConflict(RuntimeError):
    """Another commit for the same Space already has an open request."""

    code = "catalog_pr_conflict"

    def __init__(self, pull_request: CatalogPullRequest) -> None:
        self.pull_request = pull_request
        super().__init__(
            "An open catalog pull request already exists for another commit: "
            f"{pull_request.url}"
        )


@dataclass(frozen=True)
class CatalogEntry:
    """The only two fields accepted in the official V1 catalog."""

    repo_id: str
    commit: str

    def to_dict(self) -> dict[str, str]:
        return {"repo_id": self.repo_id, "commit": self.commit}


def validate_catalog_reference(repo_id: object, commit: object) -> CatalogEntry:
    """Validate one immutable public Space reference from any caller."""

    if (
        not isinstance(repo_id, str)
        or _SPACE_ID_PATTERN.fullmatch(repo_id) is None
    ):
        raise CatalogDocumentError("Catalog entry contains an invalid repo_id")
    if (
        not isinstance(commit, str)
        or _FULL_COMMIT_PATTERN.fullmatch(commit) is None
    ):
        raise CatalogDocumentError(
            "Catalog entry commit must be a full lowercase SHA"
        )
    return CatalogEntry(repo_id=repo_id, commit=commit)


@dataclass(frozen=True)
class CatalogSubmissionPlan:
    """One network-free decision for the catalog submission step."""

    status: str
    parent_commit: str
    path: str = ""
    content: bytes | None = None
    pull_request: CatalogPullRequest | None = None


def catalog_entry_path(app_id: str) -> str:
    """Return the per-application catalog entry path inside the store repository."""
    if not app_id or "/" in app_id or "\\" in app_id or app_id in {".", ".."}:
        raise CatalogDocumentError("Invalid application ID for catalog entry path")
    return f"{CATALOG_DIR}/{app_id}.json"


def catalog_pull_request_title(repo_id: str, commit: str) -> str:
    """Return the stable title used to identify one pending commit."""

    return f"{_PULL_REQUEST_TITLE_PREFIX}{repo_id}@{commit}"


def parse_catalog_entry(content: bytes, *, expected_app_id: str | None = None) -> CatalogEntry:
    """Decode one per-application JSON file from ``apps/<app_id>.json``."""
    try:
        item = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogDocumentError(
            "Official Application catalog entry is not valid UTF-8 JSON"
        ) from exc
    if not isinstance(item, dict) or set(item) != {"repo_id", "commit"}:
        raise CatalogDocumentError(
            "Each catalog entry must contain only repo_id and commit"
        )
    entry = validate_catalog_reference(item["repo_id"], item["commit"])
    if expected_app_id is not None:
        expected_repo_name = f"WatcherRobot-{expected_app_id}"
        if entry.repo_id.split("/", 1)[1] != expected_repo_name:
            raise CatalogDocumentError(
                f"Catalog entry path does not match repo_id: {entry.repo_id}"
            )
    return entry


def parse_catalog_directory_entries(
    files: tuple[tuple[str, bytes], ...],
) -> tuple[CatalogEntry, ...]:
    """Decode all ``apps/<app_id>.json`` entries from an immutable catalog directory."""
    prefix = f"{CATALOG_DIR}/"
    entries: list[CatalogEntry] = []
    seen_repo_ids: set[str] = set()
    seen_app_ids: set[str] = set()
    for rel_path, content in sorted(files, key=lambda pair: pair[0]):
        if not rel_path.startswith(prefix) or not rel_path.endswith(".json"):
            raise CatalogDocumentError(f"Unexpected catalog entry path: {rel_path}")
        stem = rel_path[len(prefix) : -len(".json")]
        if not stem or "/" in stem:
            raise CatalogDocumentError(f"Invalid application catalog entry path: {rel_path}")
        if stem.casefold() in seen_app_ids:
            raise CatalogDocumentError(f"Catalog contains duplicate application entry: {stem}")
        entry = parse_catalog_entry(content, expected_app_id=stem)
        if entry.repo_id in seen_repo_ids:
            raise CatalogDocumentError(
                f"Catalog contains duplicate repo_id: {entry.repo_id}"
            )
        seen_app_ids.add(stem.casefold())
        seen_repo_ids.add(entry.repo_id)
        entries.append(entry)
    return tuple(entries)


def plan_catalog_entry_submission(
    document: CatalogDirectoryDocument,
    *,
    open_pull_requests: tuple[CatalogPullRequest, ...],
    app_id: str,
    repo_id: str,
    commit: str,
) -> CatalogSubmissionPlan:
    """Plan an idempotent conflict-free per-application file update."""
    entry_path = catalog_entry_path(app_id)
    validate_catalog_reference(repo_id, commit)
    entries = parse_catalog_directory_entries(document.files)
    current = next(
        (entry for entry in entries if entry.repo_id == repo_id),
        None,
    )
    if current is not None and current.commit == commit:
        return CatalogSubmissionPlan(
            status="already_listed",
            parent_commit=document.commit,
            path=entry_path,
        )

    matching_pull_requests = tuple(
        pull_request
        for pull_request in open_pull_requests
        if pull_request.title.startswith(
            f"{_PULL_REQUEST_TITLE_PREFIX}{repo_id}@"
        )
    )
    if len(matching_pull_requests) > 1:
        raise CatalogPullRequestConflict(matching_pull_requests[0])
    if matching_pull_requests:
        existing = matching_pull_requests[0]
        if existing.title == catalog_pull_request_title(repo_id, commit):
            return CatalogSubmissionPlan(
                status="pending",
                parent_commit=document.commit,
                path=entry_path,
                pull_request=existing,
            )
        raise CatalogPullRequestConflict(existing)

    encoded = (
        json.dumps(
            CatalogEntry(repo_id=repo_id, commit=commit).to_dict(),
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    return CatalogSubmissionPlan(
        status="create",
        parent_commit=document.commit,
        path=entry_path,
        content=encoded,
    )


def plan_catalog_submission(
    document: CatalogDocument,
    *,
    open_pull_requests: tuple[CatalogPullRequest, ...],
    repo_id: str,
    commit: str,
) -> CatalogSubmissionPlan:
    """Plan an idempotent main-list update without mutating remote state."""

    entries = parse_catalog_entries(document.content)
    current = next(
        (entry for entry in entries if entry.repo_id == repo_id),
        None,
    )
    if current is not None and current.commit == commit:
        return CatalogSubmissionPlan(
            status="already_listed",
            parent_commit=document.commit,
        )

    matching_pull_requests = tuple(
        pull_request
        for pull_request in open_pull_requests
        if pull_request.title.startswith(
            f"{_PULL_REQUEST_TITLE_PREFIX}{repo_id}@"
        )
    )
    if len(matching_pull_requests) > 1:
        raise CatalogPullRequestConflict(matching_pull_requests[0])
    if matching_pull_requests:
        existing = matching_pull_requests[0]
        if existing.title == catalog_pull_request_title(repo_id, commit):
            return CatalogSubmissionPlan(
                status="pending",
                parent_commit=document.commit,
                pull_request=existing,
            )
        raise CatalogPullRequestConflict(existing)

    updated = list(entries)
    if current is None:
        updated.append(CatalogEntry(repo_id=repo_id, commit=commit))
    else:
        current_index = updated.index(current)
        updated[current_index] = CatalogEntry(
            repo_id=repo_id,
            commit=commit,
        )
    encoded = (
        json.dumps(
            [entry.to_dict() for entry in updated],
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    return CatalogSubmissionPlan(
        status="create",
        parent_commit=document.commit,
        content=encoded,
    )


def parse_catalog_entries(content: bytes) -> tuple[CatalogEntry, ...]:
    """Decode the strict public V1 catalog without performing network I/O."""

    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogDocumentError(
            "Official Application catalog is not valid UTF-8 JSON"
        ) from exc
    if not isinstance(payload, list):
        raise CatalogDocumentError(
            "Official Application catalog must be a JSON array"
        )

    entries: list[CatalogEntry] = []
    seen_repo_ids: set[str] = set()
    for item in payload:
        if not isinstance(item, dict) or set(item) != {"repo_id", "commit"}:
            raise CatalogDocumentError(
                "Each catalog entry must contain only repo_id and commit"
            )
        entry = validate_catalog_reference(item["repo_id"], item["commit"])
        if entry.repo_id in seen_repo_ids:
            raise CatalogDocumentError(
                f"Catalog contains duplicate repo_id: {entry.repo_id}"
            )
        seen_repo_ids.add(entry.repo_id)
        entries.append(entry)
    return tuple(entries)
