"""Bounded Desktop operations with durable receipts; no business-frame routing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from watcherobot import __version__
from watcherobot.distribution.credentials import SystemCredentialStore
from watcherobot.distribution.providers import get_provider

from .catalog import (
    FirmwareRelease,
    parse_catalog,
    resolve_release,
)
from .contract import FirmwareError, FirmwareRequirement, version_key
from .paths import filesystem_path
from .platforms import FirmwarePlatform
from .transfer import Progress, acquire_package, release_record

_REAL_FIRMWARE_PLATFORM = FirmwarePlatform
_FIRMWARE_MARKETPLACE_SNAPSHOT_SCHEMA = 2
_MAX_IMAGE_WORKERS = 6

ACTIONS = {
    "inspect",
    "project_inspect",
    "cache_status",
    "remove_download",
    "withdraw",
    "marketplace",
    "download",
    "publish",
    "submit",
    "requirements",
    "history",
    "configure",
    "status",
}


def _write(path: Path, value: Any, *, expected: bytes | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not None and path.read_bytes() != expected:
            raise FirmwareError("Application manifest changed while preparing the dependency")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


# Last-resort protection if neither the user marker nor cache can be changed.
# This fallback cannot survive restart; the raised error makes that explicit.
_UNSAFE_CATALOGS: set[str] = set()


def _catalog_state(root: Path, provider: str) -> Path:
    path = (root / provider / "catalog.json").resolve()
    # Extended Windows paths are I/O aliases, not a new catalog identity.
    # Preserve locks and durable invalidation markers created by older clients.
    canonical = os.path.normcase(str(path))
    if os.name == "nt" and canonical.startswith("\\\\?\\"):
        canonical = (
            "\\\\" + canonical[8:] if canonical[4:8] == "unc\\" else canonical[4:]
        )
    identity = hashlib.sha256(canonical.encode()).hexdigest()
    return Path.home() / ".watcherobot" / "catalog-locks" / identity


@contextmanager
def _catalog_lock(root: Path, provider: str) -> Iterator[None]:
    state = _catalog_state(root, provider)
    state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with FileLock(str(state.with_suffix(".lock")), timeout=10):
            yield
    except Timeout:
        raise FirmwareError("Another operation is using the firmware catalog; retry") from None


def _releases(root: Path, provider: str) -> tuple[FirmwareRelease, ...]:
    with _catalog_lock(root, provider):
        return _read_releases(root, provider)


def _read_releases(root: Path, provider: str) -> tuple[FirmwareRelease, ...]:
    try:
        state = _catalog_state(root, provider)
        if str(state) in _UNSAFE_CATALOGS or state.with_suffix(".invalid").exists():
            raise FirmwareError("Refresh the firmware catalog before selecting a release")
        return parse_catalog(
            (root / provider / "catalog.json").read_bytes(), provider=provider
        )
    except OSError:
        raise FirmwareError(
            "Refresh the firmware catalog before selecting a release"
        ) from None


def _cache_catalog(
    root: Path,
    provider: str,
    releases: tuple[FirmwareRelease, ...],
    *,
    catalog_commit: str | None = None,
) -> None:
    state = _catalog_state(root, provider)
    marker = state.with_suffix(".invalid")
    try:
        state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Write-ahead veto lives outside a potentially read-only cache. A failed
        # save (or interrupted process) must not leave an old approval usable.
        with marker.open("w", encoding="utf-8") as stream:
            stream.write("Refresh the firmware catalog before offline reuse\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        try:
            (root / provider / "catalog.json").unlink(missing_ok=True)
        except OSError:
            # Only the double-unwritable case needs a process-local veto.
            # Durable markers/cache deletion can be recovered by another process.
            _UNSAFE_CATALOGS.add(str(state))
            raise FirmwareError(
                "Unable to invalidate firmware catalog; offline safety cannot persist across restart"
            ) from None
        raise FirmwareError("Unable to persist the current firmware catalog; retry") from None
    try:
        _write(root / provider / "catalog.json", {
            "schema_version": 1,
            "firmwares": [release_record(item) for item in releases],
        })
        if catalog_commit:
            try:
                (root / provider / "catalog_commit.txt").write_text(
                    catalog_commit, encoding="utf-8"
                )
            except OSError:
                pass
        marker.unlink()
        _UNSAFE_CATALOGS.discard(str(state))
    except OSError:
        raise FirmwareError("Unable to persist the current firmware catalog; retry") from None


def _image_cache_key(
    *,
    provider: str,
    target_repo_id: str,
    target_commit: str,
    rel_path: str,
    is_cover: bool,
) -> str:
    slot = "cover" if is_cover else "icon"
    if rel_path.startswith("firmwares/"):
        # Catalog-hosted firmware assets live under versioned immutable paths
        # (`firmwares/<id>/assets/<version>/<file>`), so unrelated catalog commits
        # must not invalidate already-cached firmware images.
        identity = f"{provider}:{slot}:{target_repo_id}:{rel_path}"
    else:
        identity = f"{provider}:{slot}:{target_repo_id}:{target_commit}:{rel_path}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _resolve_external_firmware_image(
    *,
    provider: str,
    repo_id: str,
    commit: str,
    rel_path: str,
    cache_root: Path,
    is_cover: bool,
    catalog_repo_id: str | None = None,
    catalog_commit: str | None = None,
    preloaded_raw: bytes | None = None,
    gitee_repo: Any | None = None,
    hf_api: Any | None = None,
) -> str:
    """Fetch and permanently cache one immutable firmware icon/cover image."""
    if not rel_path:
        return ""
    if rel_path.startswith("firmwares/") and catalog_repo_id and catalog_commit:
        target_repo_id = catalog_repo_id
        target_commit = catalog_commit
    else:
        target_repo_id = repo_id
        target_commit = commit
    cache_key = _image_cache_key(
        provider=provider,
        target_repo_id=target_repo_id,
        target_commit=target_commit,
        rel_path=rel_path,
        is_cover=is_cover,
    )
    image_cache = cache_root / provider / "images" / f"{cache_key}.txt"
    try:
        if image_cache.is_file():
            cached = image_cache.read_text(encoding="utf-8").strip()
            if cached.startswith("data:image/"):
                return cached
    except OSError:
        pass

    raw: bytes | None = preloaded_raw
    if raw is None:
        try:
            if provider == "gitee":
                if gitee_repo is None:
                    from watcherobot.distribution.gitee_git import GiteeGitRepository

                    gitee_repo = GiteeGitRepository()
                raw = gitee_repo.read_repository_file(
                    repo_id=target_repo_id, commit=target_commit, path=rel_path
                )
            else:
                from watcherobot.distribution.hf_marketplace import read_bounded_hf_file

                if hf_api is None:
                    from huggingface_hub import HfApi

                    hf_api = HfApi(token=False)
                downloaded = hf_api.hf_hub_download(
                    repo_id=target_repo_id,
                    repo_type="dataset",
                    filename=rel_path,
                    revision=target_commit,
                )
                raw = read_bounded_hf_file(downloaded)
        except Exception:
            return ""

    if not raw:
        return ""
    from watcherobot.distribution.marketplace_icons import cover_data_url, image_data_url

    encoded = cover_data_url(raw) if is_cover else (image_data_url(raw) or cover_data_url(raw))
    if not encoded:
        return ""
    try:
        image_cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(prefix=".img-", dir=image_cache.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(encoded)
                stream.flush()
            os.replace(tmp_name, image_cache)
        finally:
            Path(tmp_name).unlink(missing_ok=True)
    except OSError:
        pass
    return encoded


def _read_marketplace_snapshot(
    root: Path, provider: str, expected_commit: str
) -> dict[str, Any] | None:
    path = root / provider / "marketplace_snapshot.json"
    catalog_path = root / provider / "catalog.json"
    try:
        if (
            not path.is_file()
            or not catalog_path.is_file()
            or path.stat().st_size > 8 * 1024 * 1024
        ):
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (
            isinstance(payload, dict)
            and payload.get("schema_version") == _FIRMWARE_MARKETPLACE_SNAPSHOT_SCHEMA
            and payload.get("watcherobot_version") == __version__
            and payload.get("catalog_commit") == expected_commit
            and isinstance(payload.get("firmwares"), list)
        ):
            return {
                "catalog_commit": expected_commit,
                "firmwares": payload["firmwares"],
                "warnings": [],
                "stale": False,
            }
    except (OSError, ValueError):
        return None
    return None


def _write_marketplace_snapshot(
    root: Path, provider: str, commit: str, firmwares: list[dict[str, Any]]
) -> None:
    try:
        _write(
            root / provider / "marketplace_snapshot.json",
            {
                "schema_version": _FIRMWARE_MARKETPLACE_SNAPSHOT_SCHEMA,
                "watcherobot_version": __version__,
                "catalog_commit": commit,
                "firmwares": firmwares,
            },
        )
    except (FirmwareError, OSError):
        pass


def _selected(
    request: dict[str, Any], releases: tuple[FirmwareRelease, ...]
) -> FirmwareRelease:
    matches = [
        release
        for release in releases
        if release.firmware_id == request.get("firmware_id")
        and version_key(release.version) == version_key(request.get("version"))
        and not release.withdrawn
    ]
    if len(matches) != 1:
        raise FirmwareError("Selected firmware is missing, withdrawn or ambiguous")
    return matches[0]


def _app_requirement(root: Path, app_id: Any) -> dict[str, object] | None:
    if (
        not isinstance(app_id, str)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", app_id) is None
    ):
        raise FirmwareError("Invalid Application ID")
    source = (root / "apps" / app_id / "source").resolve()
    if not source.is_relative_to(root.resolve()):
        raise FirmwareError("Application path is outside store")
    from watcherobot.runtime.daemon.application.manifest import (
        parse_application_manifest,
    )

    metadata = parse_application_manifest((source / "app.json").read_bytes())
    return metadata.requires_firmware.to_dict() if metadata.requires_firmware else None


def _configure(path: Path, request: dict[str, Any], root: Path, provider: str) -> dict[str, Any]:
    from watcherobot.runtime.daemon.application.manifest import (
        parse_application_manifest,
    )

    original = path.read_bytes()
    parse_application_manifest(original)
    requirement = FirmwareRequirement.parse(request.get("requires_firmware"))
    if requirement is None:
        raise FirmwareError("Choose an explicit firmware requirement")
    if requirement.mode == "required":
        resolve_release(requirement, _releases(root, provider), provider=provider)
    value = json.loads(original)
    value.update(requires_firmware=requirement.to_dict())
    parse_application_manifest(json.dumps(value).encode())
    preview_key = hashlib.sha256(
        original + json.dumps(value, sort_keys=True).encode()
    ).hexdigest()
    if request.get("confirmed") is not True:
        return {"preview": value, "preview_key": preview_key}
    if request.get("preview_key") != preview_key or path.read_bytes() != original:
        raise FirmwareError(
            "Application manifest changed while preparing the dependency"
        )
    _write(path, value, expected=original)
    return {"configured": True, "requires_firmware": requirement.to_dict()}


def _installation_status(path: Path) -> dict[str, Any]:
    from .installation import inspect_installation
    try:
        info = inspect_installation(path, require_layout=True)
        return {"layout_verified": True, "installation_mode": info.mode}
    except FirmwareError as exc:
        return {"layout_verified": False, "layout_error": str(exc)}


def execute(
    action: str,
    request: dict[str, Any],
    *,
    provider: str,
    cache_root: Path,
    store_root: Path,
    progress: Progress,
) -> dict[str, Any]:
    if action not in ACTIONS:
        raise FirmwareError("Unsupported firmware operation")
    if action == "project_inspect":
        directory = request.get("project_directory")
        if not isinstance(directory, str) or not directory.strip():
            raise FirmwareError("project_directory must be a nonempty path string")
        from watcherobot.project import inspect_project

        return inspect_project(Path(directory))
    root = filesystem_path(cache_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if action == "inspect":
        from .preparation import prepare_package
        return prepare_package(
            Path(request["package_path"]), root / "prepared",
            metadata=request.get("metadata"), mode=request.get("mode"),
            application=request.get("application"),
        )
    get_provider(provider)
    if action in {"cache_status", "remove_download"}:
        digest = request.get("sha256")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise FirmwareError("Invalid cache digest")
        target = root / "packages" / (digest + ".zip")
        if target.parent.is_symlink():
            raise FirmwareError("Cache directory must not be a symbolic link")
        target.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(target.parent / (digest + ".lock")), timeout=10):
            if target.is_symlink():
                raise FirmwareError("Cache file must not be a symbolic link")
            if action == "remove_download":
                exists = target.exists()
                target.unlink(missing_ok=True)
                return {"removed": exists}
            cached = False
            if target.is_file():
                from .package import inspect_package
                try:
                    cached = inspect_package(target).sha256 == digest
                except FirmwareError:
                    pass
            return {"cached": cached, **(_installation_status(target) if cached else {})}
    backend = FirmwarePlatform(provider)
    if action == "withdraw":
        token = SystemCredentialStore(provider=provider).load()
        if token is None:
            raise FirmwareError("Sign in before requesting firmware withdrawal")
        return backend.request_withdrawal(request["firmware_id"], request["version"], token)
    if action == "configure":
        path = Path(request["application_dir"]).resolve() / "app.json"
        # Keep the namespace shared across this user's SDK processes, not across
        # OS accounts: a global temp directory can be owned by another user.
        locks = Path.home() / ".watcherobot" / "manifest-locks"
        locks.mkdir(parents=True, exist_ok=True, mode=0o700)
        identity = hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
        try:
            with FileLock(str(locks / (identity + ".lock")), timeout=10):
                return _configure(path, request, root, provider)
        except Timeout:
            raise FirmwareError("Another operation is configuring this Application; retry") from None
    if action == "marketplace":
        with _catalog_lock(root, provider):
            progress(stage="fetching_catalog")
            warnings = []
            commit = None
            catalog_assets: dict[str, bytes] = {}
            state = _catalog_state(root, provider)
            catalog_invalidated = (
                str(state) in _UNSAFE_CATALOGS or state.with_suffix(".invalid").exists()
            )
            using_default_catalog = (
                isinstance(backend, _REAL_FIRMWARE_PLATFORM)
                and type(backend).catalog is _REAL_FIRMWARE_PLATFORM.catalog
                and "catalog" not in backend.__dict__
            )
            if using_default_catalog and not catalog_invalidated:
                try:
                    latest_commit = backend.latest_catalog_commit()
                except Exception:
                    latest_commit = None
                if isinstance(latest_commit, str) and latest_commit:
                    cached_snapshot = _read_marketplace_snapshot(
                        root, provider, latest_commit
                    )
                    if cached_snapshot is not None:
                        return cached_snapshot
            try:
                commit, releases = backend.catalog()
                raw_assets = getattr(backend, "_last_catalog_assets", None)
                if isinstance(raw_assets, dict):
                    catalog_assets = raw_assets
            except Exception:
                warnings.append("firmware_catalog_unavailable")
                try:
                    releases = _read_releases(root, provider)
                    commit_file = root / provider / "catalog_commit.txt"
                    if commit_file.is_file():
                        saved_commit = commit_file.read_text(encoding="utf-8").strip()
                        if saved_commit:
                            commit = saved_commit
                except (FirmwareError, OSError):
                    releases = ()
            else:
                _cache_catalog(root, provider, releases, catalog_commit=commit)

            active_releases = [item for item in releases if not item.withdrawn]
            catalog_repo_id = get_provider(provider).catalog

            shared_gitee: Any | None = None
            shared_hf: Any | None = None
            needs_remote_image = any(
                (not item.icon_data_url and item.icon_path and item.icon_path not in catalog_assets)
                or (not item.cover_data_url and item.cover_path and item.cover_path not in catalog_assets)
                for item in active_releases
            )
            if needs_remote_image:
                if provider == "gitee":
                    from watcherobot.distribution.gitee_git import GiteeGitRepository

                    shared_gitee = GiteeGitRepository()
                else:
                    from huggingface_hub import HfApi

                    shared_hf = HfApi(token=False)

            def _enrich(item: FirmwareRelease) -> dict[str, Any]:
                record = asdict(item)
                if not record.get("icon_data_url") and item.icon_path:
                    record["icon_data_url"] = _resolve_external_firmware_image(
                        provider=provider,
                        repo_id=item.repo_id,
                        commit=item.commit,
                        rel_path=item.icon_path,
                        cache_root=root,
                        is_cover=False,
                        catalog_repo_id=catalog_repo_id,
                        catalog_commit=commit,
                        preloaded_raw=catalog_assets.get(item.icon_path),
                        gitee_repo=shared_gitee,
                        hf_api=shared_hf,
                    )
                if not record.get("cover_data_url") and item.cover_path:
                    record["cover_data_url"] = _resolve_external_firmware_image(
                        provider=provider,
                        repo_id=item.repo_id,
                        commit=item.commit,
                        rel_path=item.cover_path,
                        cache_root=root,
                        is_cover=True,
                        catalog_repo_id=catalog_repo_id,
                        catalog_commit=commit,
                        preloaded_raw=catalog_assets.get(item.cover_path),
                        gitee_repo=shared_gitee,
                        hf_api=shared_hf,
                    )
                return record

            if len(active_releases) > 1:
                workers = min(_MAX_IMAGE_WORKERS, len(active_releases))
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    enriched_firmwares = list(executor.map(_enrich, active_releases))
            else:
                enriched_firmwares = [_enrich(item) for item in active_releases]

            if commit and not warnings:
                _write_marketplace_snapshot(root, provider, commit, enriched_firmwares)

            return {
                "catalog_commit": commit,
                "firmwares": enriched_firmwares,
                "warnings": warnings,
                "stale": bool(warnings),
            }
    if action == "requirements":
        return {
            "requires_firmware": _app_requirement(store_root, request.get("app_id"))
        }
    if action == "status":
        import time
        from .status import firmware_status

        try:
            releases = _releases(root, provider)
        except FirmwareError:
            releases = ()
        receipt = None
        robot_key = request.get("device_key")
        if isinstance(robot_key, str) and robot_key:
            jobs = execute(
                "history",
                {},
                provider=provider,
                cache_root=root,
                store_root=store_root,
                progress=progress,
            )["jobs"]
            receipt = next(
                (item for item in jobs if item.get("robot_key") == robot_key), None
            )
        result = firmware_status(
            request.get("observation"), releases, now=time.time(), last_write=receipt
        )
        raw = (
            _app_requirement(store_root, request["app_id"])
            if request.get("app_id")
            else request.get("requires_firmware")
        )
        requirement = FirmwareRequirement.parse(raw)
        result["compatibility"] = "unknown"
        if requirement and requirement.mode == "not_required":
            result["compatibility"] = "not_required"
        elif requirement and result["evidence"] == "wifi" and result["firmware_id"]:
            result["compatibility"] = (
                "compatible"
                if requirement.accepts(result["firmware_id"], result["version"])
                else "incompatible"
            )
        return result
    if action == "history":
        records = []
        for path in sorted(
            (root / "jobs").glob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:30]:
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(item, dict):
                records.append(item)
        return {"jobs": records}
    if action == "publish":
        from .preparation import prepare_package
        from .publication import inspect_publication

        with tempfile.TemporaryDirectory(
            prefix="publish-prepare-", dir=root
        ) as temporary:
            prepared = prepare_package(Path(request["package_path"]), Path(temporary))
            inspect_publication(Path(prepared["package_path"]))
            token = SystemCredentialStore(provider=provider).load()
            if token is None:
                raise FirmwareError("Sign in to the selected provider before publishing")
            release = backend.publish(
                Path(prepared["package_path"]), token, progress=progress
            )
        # Verify public accessibility and exact bytes, not only authenticated upload success.
        with tempfile.TemporaryDirectory(prefix="firmware-public-check-") as temporary:
            acquire_package(release, Path(temporary), progress=progress)
        key = release.sha256
        _write(
            root / provider / "publications" / (key + ".json"),
            {"schema_version": 1, "firmwares": [release_record(release)]},
        )
        return {"publication_key": key, "release": asdict(release)}
    if action == "submit":
        key = request.get("publication_key", "")
        if not isinstance(key, str) or re.fullmatch(r"[0-9a-f]{64}", key) is None:
            raise FirmwareError("Invalid publication receipt")
        release = parse_catalog(
            (root / provider / "publications" / (key + ".json")).read_bytes(),
            provider=provider,
        )[0]
        token = SystemCredentialStore(provider=provider).load()
        if token is None:
            raise FirmwareError("Sign in before submitting firmware")
        return backend.submit(
            release, token, cache_root=root / "packages", progress=progress
        )
    requirement = None
    if request.get("app_id"):
        raw = _app_requirement(store_root, request["app_id"])
        requirement = FirmwareRequirement.parse(raw)
        if requirement is None or requirement.mode == "not_required":
            return {
                "required": False,
                "evidence": "legacy_unknown" if requirement is None else "not_required",
            }
    # Keep remote fetch, save, offline selection and package handoff coordinated.
    with _catalog_lock(root, provider):
        progress(stage="fetching_catalog")
        offline = False
        try:
            _, releases = backend.catalog()
        except Exception:
            releases = _read_releases(root, provider)
            offline = True
        else:
            _cache_catalog(root, provider, releases)
        if requirement is not None:
            release = resolve_release(requirement, releases, provider=provider)
        else:
            release = _selected(request, releases)
        if action == "download":
            path = acquire_package(release, root / "packages", progress=progress, offline=offline)
            return {"release": asdict(release), "package_path": str(path), **_installation_status(path),
                    "catalog_stale": offline, "warnings": ["firmware_catalog_unavailable"] if offline else []}
        raise FirmwareError("USB device operations belong to Watcher Desktop")
