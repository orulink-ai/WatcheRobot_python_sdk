#!/usr/bin/env python3
"""One-time migration tool: convert single-file store catalogs to directory layout.

Converts legacy ``app-list.json`` and ``firmware-list.json`` in a local checkout of
``watcherobot-app-store`` (Gitee or Hugging Face) into:
  - ``apps/<app_id>.json``
  - ``firmwares/<firmware_id>/<normalized_version>.json``

Any legacy inline ``icon_data_url`` / ``cover_data_url`` in ``firmware-list.json``
are decoded into standalone image files under ``--export-images-dir`` (keyed by
``<repo_id>/versions/<version>/<icon|cover>.<ext>``) and replaced by ``icon_path``
/ ``cover_path`` in the migrated per-version firmware catalog entries.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from typing import Any

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from watcherobot.distribution.catalog_submission import (
    CATALOG_DIR as APP_CATALOG_DIR,
    CatalogEntry,
    catalog_entry_path,
    parse_catalog_directory_entries,
    parse_catalog_entries,
)
from watcherobot.firmware.catalog import (
    CATALOG_DIR as FIRMWARE_CATALOG_DIR,
    firmware_catalog_entry_path,
    parse_catalog_directory,
)
from watcherobot.firmware.contract import normalize_version


_MIME_TO_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
}


def _decode_data_url(data_url: str) -> tuple[str, bytes] | None:
    if not data_url:
        return None
    header, sep, encoded = data_url.partition(",")
    if not sep or not header.startswith("data:") or not header.endswith(";base64"):
        raise ValueError(f"Unsupported inline image data URL header: {header}")
    mime = header[len("data:") : -len(";base64")]
    ext = _MIME_TO_EXT.get(mime)
    if ext is None:
        raise ValueError(f"Unsupported inline image MIME type: {mime}")
    return ext, base64.b64decode(encoded, validate=True)


def migrate_store_checkout(
    store_root: Path,
    *,
    provider: str,
    export_images_dir: Path | None = None,
    dry_run: bool = False,
    remove_legacy: bool = True,
) -> dict[str, Any]:
    if provider not in {"gitee", "huggingface"}:
        raise ValueError("provider must be 'gitee' or 'huggingface'")
    store_root = store_root.resolve()
    app_files: list[tuple[str, bytes]] = []
    fw_files: list[tuple[str, bytes]] = []
    exported_images: list[dict[str, str]] = []

    legacy_app_list = store_root / "app-list.json"
    if legacy_app_list.is_file():
        entries = parse_catalog_entries(legacy_app_list.read_bytes())
        for entry in entries:
            repo_name = entry.repo_id.split("/", 1)[1]
            if not repo_name.startswith("WatcherRobot-"):
                raise ValueError(f"Unexpected app repository name: {entry.repo_id}")
            app_id = repo_name[len("WatcherRobot-") :]
            rel_path = catalog_entry_path(app_id)
            content = (
                json.dumps(
                    CatalogEntry(repo_id=entry.repo_id, commit=entry.commit).to_dict(),
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            ).encode("utf-8")
            app_files.append((rel_path, content))

    legacy_fw_list = store_root / "firmware-list.json"
    if legacy_fw_list.is_file():
        raw_doc = json.loads(legacy_fw_list.read_text(encoding="utf-8"))
        if not isinstance(raw_doc, dict) or not isinstance(raw_doc.get("firmwares"), list):
            raise ValueError("Invalid legacy firmware-list.json")
        for raw_entry in raw_doc["firmwares"]:
            if not isinstance(raw_entry, dict):
                raise ValueError("Invalid firmware entry in firmware-list.json")
            entry = dict(raw_entry)
            fw_id = str(entry["firmware_id"])
            norm_ver = normalize_version(entry["version"])
            repo_id = str(entry["repo_id"])
            icon_data_url = str(entry.pop("icon_data_url", "") or "")
            cover_data_url = str(entry.pop("cover_data_url", "") or "")

            for stem, data_url, path_key in (
                ("icon", icon_data_url, "icon_path"),
                ("cover", cover_data_url, "cover_path"),
            ):
                if data_url and not entry.get(path_key):
                    decoded = _decode_data_url(data_url)
                    if decoded is not None:
                        ext, img_bytes = decoded
                        if export_images_dir is not None:
                            rel_img_path = f"versions/{norm_ver}/{stem}.{ext}"
                            if not dry_run:
                                out_path = export_images_dir / repo_id / Path(*rel_img_path.split("/"))
                                out_path.parent.mkdir(parents=True, exist_ok=True)
                                out_path.write_bytes(img_bytes)
                        else:
                            rel_img_path = f"{FIRMWARE_CATALOG_DIR}/{fw_id}/assets/{norm_ver}/{stem}.{ext}"
                            if not dry_run:
                                out_path = store_root / Path(*rel_img_path.split("/"))
                                out_path.parent.mkdir(parents=True, exist_ok=True)
                                out_path.write_bytes(img_bytes)
                        entry[path_key] = rel_img_path
                        exported_images.append(
                            {
                                "repo_id": repo_id,
                                "firmware_id": fw_id,
                                "version": norm_ver,
                                "path_in_repo": rel_img_path,
                                "bytes": str(len(img_bytes)),
                            }
                        )

            rel_path = firmware_catalog_entry_path(fw_id, entry["version"])
            content = (
                json.dumps(
                    {"schema_version": 2, "firmware": entry},
                    ensure_ascii=True,
                    indent=2,
                )
                + "\n"
            ).encode("utf-8")
            fw_files.append((rel_path, content))

    # Validate generated directory trees with the strict SDK parsers before writing.
    if app_files:
        parse_catalog_directory_entries(tuple(app_files))
    if fw_files:
        parse_catalog_directory(tuple(fw_files), provider=provider)

    if not dry_run:
        for rel_path, content in app_files + fw_files:
            dest = store_root / Path(*rel_path.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        if remove_legacy:
            if legacy_app_list.is_file():
                legacy_app_list.unlink()
            if legacy_fw_list.is_file():
                legacy_fw_list.unlink()

    return {
        "store_root": str(store_root),
        "provider": provider,
        "dry_run": dry_run,
        "apps_migrated": len(app_files),
        "firmwares_migrated": len(fw_files),
        "exported_images": exported_images,
        "app_paths": [path for path, _ in app_files],
        "firmware_paths": [path for path, _ in fw_files],
        "app_dir": APP_CATALOG_DIR,
        "firmware_dir": FIRMWARE_CATALOG_DIR,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate watcherobot-app-store from single-file JSON lists to directory layout."
    )
    parser.add_argument("store_root", type=Path, help="Local checkout of watcherobot-app-store")
    parser.add_argument("--provider", choices=("gitee", "huggingface"), required=True)
    parser.add_argument(
        "--export-images-dir",
        type=Path,
        default=None,
        help="Optional directory to export decoded legacy inline firmware images",
    )
    parser.add_argument("--dry-run", action="store_true", help="Validate and report without writing files")
    parser.add_argument(
        "--keep-legacy",
        action="store_true",
        help="Keep app-list.json / firmware-list.json instead of deleting them",
    )
    args = parser.parse_args(argv)
    summary = migrate_store_checkout(
        args.store_root,
        provider=args.provider,
        export_images_dir=args.export_images_dir,
        dry_run=args.dry_run,
        remove_legacy=not args.keep_legacy,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
