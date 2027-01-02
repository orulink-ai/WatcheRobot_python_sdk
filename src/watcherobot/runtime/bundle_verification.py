"""Content-bound receipts for previously verified immutable bundles.

Receipts cache bundle identity, not file reads or authenticity/signatures. Every
lookup fingerprints contents: even change timestamps can collide after a rewrite.
Unsupported metadata always falls back to the full bundle identity calculation.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import stat
import sys
import uuid
from collections.abc import Callable, Iterator
from functools import lru_cache
from pathlib import Path
from typing import Any

from .cancellation import check_cancelled

_BUNDLE_DIGEST_PREFIX = b"watcher-runtime-bundle-v2\0"
_TREE_STAMP_PREFIX = b"watcher-bundle-content-stamp-v2\0"
_HASH_CHUNK_BYTES = 1024 * 1024
_PARALLEL_PREFETCH_MAX_FILE_BYTES = 512 * 1024
_PARALLEL_PREFETCH_BATCH_BYTES = 8 * 1024 * 1024
_PARALLEL_PREFETCH_BATCH_FILES = 32
_PARALLEL_FILE_THRESHOLD = 4


def _hash_workers() -> int:
    return min(8, max(2, os.cpu_count() or 4))


@lru_cache(maxsize=1)
def _windows_api() -> tuple[Any, Any, Any]:
    if sys.platform != "win32":
        raise OSError("Windows file metadata APIs are unavailable on this platform")
    import ctypes
    from ctypes import wintypes

    class BasicInfo(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_longlong)
            for name in ("creation", "access", "write", "change")
        ] + [("attributes", wintypes.DWORD)]

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    api.CreateFileW.restype = wintypes.HANDLE
    api.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
    ]
    api.GetFileInformationByHandleEx.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    return ctypes, api, BasicInfo


def _change_time(path: Path, metadata: os.stat_result) -> int:
    if os.name != "nt":
        return metadata.st_ctime_ns
    # Python's Windows st_ctime is creation time, not the NTFS change timestamp.
    # Get the latter so restoring mtime after a same-size edit cannot hit cache.
    ctypes, api, basic_info = _windows_api()
    # READ_ATTRIBUTES; share read/write/delete; OPEN_EXISTING;
    # BACKUP_SEMANTICS | OPEN_REPARSE_POINT (inspect the link, not its target).
    handle = api.CreateFileW(str(path), 0x80, 0x7, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = basic_info()
        if not api.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.change <= 0:
            raise OSError("Filesystem has no reliable change timestamp")
        return info.change
    finally:
        api.CloseHandle(handle)


def _is_link_metadata(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def bundle_paths(root: Path) -> Iterator[Path]:
    """Enumerate every entry, propagating errors instead of skipping subtrees."""
    with os.scandir(root) as entries:
        children = sorted(entries, key=lambda entry: entry.name)
    for entry in children:
        check_cancelled()
        path = Path(entry.path)
        yield path
        metadata = entry.stat(follow_symlinks=False)
        if stat.S_ISDIR(metadata.st_mode) and not _is_link_metadata(metadata):
            yield from bundle_paths(path)


def _collect_entries(root: Path) -> list[tuple[Path, os.stat_result, bool]]:
    entries: list[tuple[Path, os.stat_result, bool]] = []
    for path in sorted(bundle_paths(root)):
        check_cancelled()
        metadata = path.lstat()
        is_link = _is_link_metadata(metadata)
        if not is_link and stat.S_ISDIR(metadata.st_mode):
            continue
        if not is_link and path.suffix.lower() in {".pyc", ".pyo"}:
            continue
        entries.append((path, metadata, is_link))
    return entries


def _stamp_record_bytes(
    root: Path,
    path: Path,
    metadata: os.stat_result,
    is_link: bool,
    content_hex: str | None,
    link_target: str | None,
) -> bytes:
    record = [
        path.relative_to(root).as_posix(),
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        _change_time(path, metadata),
        metadata.st_mode,
        link_target if is_link else None,
        content_hex,
    ]
    return json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode() + b"\0"


def _hash_single_file_for_stamp(
    root: Path, item: tuple[Path, os.stat_result, bool]
) -> bytes:
    path, metadata, is_link = item
    check_cancelled()
    content: str | None = None
    link_target: str | None = None
    if is_link:
        link_target = os.readlink(path)
    elif stat.S_ISREG(metadata.st_mode):
        # No portable metadata field is a reliable content generation.
        # Stream rather than loading potentially large runtimes in RAM.
        fingerprint = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(_HASH_CHUNK_BYTES), b""):
                check_cancelled()
                fingerprint.update(block)
        content = fingerprint.hexdigest()
    return _stamp_record_bytes(root, path, metadata, is_link, content, link_target)


def tree_stamp(root: Path) -> str | None:
    """Cover metadata, link targets and bytes, including colliding timestamps."""
    digest = hashlib.sha256(_TREE_STAMP_PREFIX)
    try:
        entries = _collect_entries(root)
        if len(entries) >= _PARALLEL_FILE_THRESHOLD:
            pool = ThreadPoolExecutor(max_workers=_hash_workers())
            try:
                for encoded in pool.map(
                    lambda item: _hash_single_file_for_stamp(root, item), entries
                ):
                    check_cancelled()
                    digest.update(encoded)
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
        else:
            for item in entries:
                digest.update(_hash_single_file_for_stamp(root, item))
        return digest.hexdigest()
    except (OSError, NotImplementedError):
        return None


_DEFAULT_TREE_STAMP = tree_stamp


def _metadata_only_stamp(root: Path) -> str | None:
    """Fast metadata-only snapshot for pre/post mutation detection around a single-pass hash."""
    digest = hashlib.sha256(b"watcher-bundle-meta-guard-v1\0")
    try:
        for path, metadata, is_link in _collect_entries(root):
            check_cancelled()
            link_target = os.readlink(path) if is_link else None
            digest.update(
                _stamp_record_bytes(root, path, metadata, is_link, None, link_target)
            )
        return digest.hexdigest()
    except (OSError, NotImplementedError):
        return None


def _read_small_file_with_hash(
    path: Path, metadata: os.stat_result, *, include_stamp: bool
) -> tuple[bytes, str | None, bool, int]:
    check_cancelled()
    with path.open("rb") as stream:
        fd_meta = os.fstat(stream.fileno())
        if fd_meta.st_ino != metadata.st_ino or fd_meta.st_dev != metadata.st_dev:
            raise ValueError("Runtime bundle changed during verification")
        data = stream.read()
        check_cancelled()
        if len(data) != metadata.st_size:
            raise ValueError("Runtime bundle changed during verification")
    if not include_stamp:
        return data, None, False, 0
    content_hex = hashlib.sha256(data).hexdigest()
    try:
        change = _change_time(path, metadata)
        return data, content_hex, True, change
    except (OSError, NotImplementedError):
        return data, content_hex, False, 0


def _compute_bundle_digest_and_stamp(
    root: Path, *, include_stamp: bool, running_on_windows: bool
) -> tuple[str, str | None]:
    """Compute canonical bundle_digest and (optionally) tree_stamp in a single parallel pass."""
    entries = _collect_entries(root)
    root_resolved = root.resolve()
    bundle_hash = hashlib.sha256(_BUNDLE_DIGEST_PREFIX)
    stamp_hash = hashlib.sha256(_TREE_STAMP_PREFIX) if include_stamp else None
    stamp_ok = include_stamp

    def update_stamp(
        path: Path,
        metadata: os.stat_result,
        is_link: bool,
        content_hex: str | None,
        link_target: str | None,
        change_override: int | None = None,
    ) -> None:
        nonlocal stamp_ok
        if not stamp_ok or stamp_hash is None:
            return
        try:
            change = (
                change_override
                if change_override is not None
                else _change_time(path, metadata)
            )
            record = [
                path.relative_to(root).as_posix(),
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_size,
                metadata.st_mtime_ns,
                change,
                metadata.st_mode,
                link_target if is_link else None,
                content_hex,
            ]
            stamp_hash.update(
                json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode()
                + b"\0"
            )
        except (OSError, NotImplementedError):
            stamp_ok = False

    def flush_small_batch(
        batch: list[tuple[Path, os.stat_result]],
        pool: ThreadPoolExecutor | None,
    ) -> None:
        nonlocal stamp_ok
        if not batch:
            return
        need_stamp = stamp_ok
        if pool is not None and len(batch) >= _PARALLEL_FILE_THRESHOLD:
            results = list(
                pool.map(
                    lambda item: _read_small_file_with_hash(
                        item[0], item[1], include_stamp=need_stamp
                    ),
                    batch,
                )
            )
        else:
            results = [
                _read_small_file_with_hash(p, m, include_stamp=need_stamp)
                for p, m in batch
            ]
        for (path, metadata), (data, content_hex, change_ok, change) in zip(batch, results):
            check_cancelled()
            name = path.relative_to(root).as_posix().encode("utf-8")
            bundle_hash.update(len(name).to_bytes(8, "big"))
            bundle_hash.update(name)
            executable = metadata.st_mode & 0o111 if not running_on_windows else 0
            bundle_hash.update(executable.to_bytes(2, "big"))
            bundle_hash.update(metadata.st_size.to_bytes(8, "big"))
            bundle_hash.update(data)
            if stamp_ok:
                if not change_ok:
                    stamp_ok = False
                else:
                    update_stamp(path, metadata, False, content_hex, None, change_override=change)
        batch.clear()

    small_batch: list[tuple[Path, os.stat_result]] = []
    small_batch_bytes = 0
    use_pool = len(entries) >= _PARALLEL_FILE_THRESHOLD
    pool = ThreadPoolExecutor(max_workers=_hash_workers()) if use_pool else None
    try:
        for path, metadata, is_link in entries:
            check_cancelled()
            if path.is_symlink():
                flush_small_batch(small_batch, pool)
                small_batch_bytes = 0
                target = os.readlink(path)
                if Path(target).is_absolute() or not path.resolve(
                    strict=True
                ).is_relative_to(root_resolved):
                    raise ValueError("Runtime bundle links must stay inside the bundle")
                name = path.relative_to(root).as_posix().encode("utf-8")
                value = target.encode("utf-8")
                bundle_hash.update(
                    b"link"
                    + len(name).to_bytes(8, "big")
                    + name
                    + len(value).to_bytes(8, "big")
                    + value
                )
                update_stamp(path, metadata, True, None, target)
                continue
            if is_link:
                flush_small_batch(small_batch, pool)
                small_batch_bytes = 0
                if stamp_ok:
                    try:
                        target = os.readlink(path)
                    except (OSError, NotImplementedError):
                        stamp_ok = False
                    else:
                        update_stamp(path, metadata, True, None, target)
                continue
            if not stat.S_ISREG(metadata.st_mode):
                continue
            if metadata.st_size <= _PARALLEL_PREFETCH_MAX_FILE_BYTES:
                if (
                    len(small_batch) >= _PARALLEL_PREFETCH_BATCH_FILES
                    or small_batch_bytes + metadata.st_size > _PARALLEL_PREFETCH_BATCH_BYTES
                ):
                    flush_small_batch(small_batch, pool)
                    small_batch_bytes = 0
                small_batch.append((path, metadata))
                small_batch_bytes += metadata.st_size
                continue

            flush_small_batch(small_batch, pool)
            small_batch_bytes = 0
            name = path.relative_to(root).as_posix().encode("utf-8")
            bundle_hash.update(len(name).to_bytes(8, "big"))
            bundle_hash.update(name)
            executable = metadata.st_mode & 0o111 if not running_on_windows else 0
            bundle_hash.update(executable.to_bytes(2, "big"))
            bundle_hash.update(metadata.st_size.to_bytes(8, "big"))
            file_hash = hashlib.sha256() if stamp_ok else None
            total_read = 0
            with path.open("rb") as stream:
                fd_meta = os.fstat(stream.fileno())
                if fd_meta.st_ino != metadata.st_ino or fd_meta.st_dev != metadata.st_dev:
                    raise ValueError("Runtime bundle changed during verification")
                for block in iter(lambda: stream.read(_HASH_CHUNK_BYTES), b""):
                    check_cancelled()
                    bundle_hash.update(block)
                    if file_hash is not None:
                        file_hash.update(block)
                    total_read += len(block)
            if total_read != metadata.st_size:
                raise ValueError("Runtime bundle changed during verification")
            update_stamp(
                path,
                metadata,
                False,
                file_hash.hexdigest() if file_hash is not None else None,
                None,
            )
        flush_small_batch(small_batch, pool)
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)

    return (
        bundle_hash.hexdigest(),
        stamp_hash.hexdigest() if stamp_ok and stamp_hash is not None else None,
    )


def compute_bundle_digest(root: Path, *, running_on_windows: bool | None = None) -> str:
    """Compute canonical bundle_digest using bounded parallel file reads."""
    on_windows = (os.name == "nt") if running_on_windows is None else running_on_windows
    identity, _ = _compute_bundle_digest_and_stamp(
        root, include_stamp=False, running_on_windows=on_windows
    )
    return identity


def compute_bundle_digest_and_stamp(
    root: Path, *, running_on_windows: bool | None = None
) -> tuple[str, str | None]:
    """Compute canonical bundle_digest and tree_stamp together in a single parallel pass."""
    on_windows = (os.name == "nt") if running_on_windows is None else running_on_windows
    return _compute_bundle_digest_and_stamp(
        root, include_stamp=True, running_on_windows=on_windows
    )


def digest_and_stamp(
    root: Path,
    compute: Callable[[Path], str] | None = None,
    *,
    single_pass: Callable[[Path], tuple[str, str | None]] | None = None,
) -> tuple[str, str | None]:
    """Compute bundle identity and content stamp in a single pass when possible.

    When single_pass is provided (or compute is omitted) and tree_stamp has not
    been overridden, bundle digest and content stamp are computed from the exact
    same open file-descriptor byte stream (guarded by fstat dev/ino, exact byte
    length, and pre/post metadata snapshots). Any post-read edit with colliding
    metadata still fails the next tree_stamp content lookup, preserving the
    content-bound receipt guarantee.
    """
    active_single_pass = (
        compute_bundle_digest_and_stamp if compute is None else single_pass
    )
    if active_single_pass is not None and tree_stamp is _DEFAULT_TREE_STAMP:
        meta_before = _metadata_only_stamp(root)
        identity, stamp = active_single_pass(root)
        meta_after = _metadata_only_stamp(root) if meta_before is not None else None
        if meta_before is not None and meta_after != meta_before:
            raise ValueError("Runtime bundle changed during verification")
        return identity, stamp

    assert compute is not None
    before = tree_stamp(root)
    identity = compute(root)
    after = tree_stamp(root) if before is not None else None
    if before is not None and after != before:
        raise ValueError("Runtime bundle changed during verification")
    return identity, after


def verify_staged_bundle(
    root: Path,
    compute: Callable[[Path], str],
    *,
    single_pass: Callable[[Path], tuple[str, str | None]] | None = None,
) -> tuple[str, str | None]:
    """Verify a newly staged bundle once without reading or writing staging receipts."""
    return digest_and_stamp(root, compute, single_pass=single_pass)


def _receipt_path(root: Path, cache: Path) -> Path:
    key = hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf-8")).hexdigest()
    return cache / (key + ".json")


def _read_receipt(root: Path, cache: Path) -> tuple[str, str] | None:
    try:
        receipt = json.loads(_receipt_path(root, cache).read_text(encoding="utf-8"))
        if (
            isinstance(receipt, dict)
            and receipt.get("schema") == 1
            and isinstance(receipt.get("stamp"), str)
            and isinstance(receipt.get("digest"), str)
            and re.fullmatch(r"[0-9a-f]{64}", receipt["digest"])
        ):
            return receipt["stamp"], receipt["digest"]
    except (OSError, ValueError):
        pass
    return None


def remember(root: Path, cache: Path, identity: str, stamp: str | None) -> None:
    if stamp is None:
        return
    try:
        cache.mkdir(parents=True, exist_ok=True)
        target = _receipt_path(root, cache)
        # Manager and service may verify the same immutable tree concurrently.
        temporary = target.with_suffix("." + uuid.uuid4().hex + ".tmp")
        temporary.write_text(
            json.dumps({"schema": 1, "stamp": stamp, "digest": identity}),
            encoding="utf-8",
        )
        try:
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError:
        # A cache write failure must not invalidate a successfully verified bundle.
        pass


def verified_digest(
    root: Path,
    cache: Path,
    compute: Callable[[Path], str],
    *,
    single_pass: Callable[[Path], tuple[str, str | None]] | None = None,
) -> tuple[str, str | None]:
    cached = _read_receipt(root, cache)
    if cached is not None:
        expected_stamp, expected_digest = cached
        before = tree_stamp(root)
        if before is not None and before == expected_stamp:
            return expected_digest, before
        identity, after = digest_and_stamp(root, compute, single_pass=single_pass)
        if before is not None and after != before:
            raise ValueError("Runtime bundle changed during verification")
        remember(root, cache, identity, after)
        return identity, after

    identity, stamp = digest_and_stamp(root, compute, single_pass=single_pass)
    remember(root, cache, identity, stamp)
    return identity, stamp
