"""Data-driven official SDK visual templates for Applications and Firmwares.

All categories, localized labels, matching keywords, and WebP asset paths are
loaded dynamically from ``assets/templates/templates.json`` rather than
hardcoded in Python enums. Adding or reorganizing categories requires only
updating ``templates.json`` and its asset files; unknown categories smoothly
fall back to ``default_category`` without raising errors.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

_DEFAULT_TEMPLATES_DIR = Path(__file__).resolve().parent / "assets" / "templates"


@dataclass(frozen=True)
class VisualCategoryTemplate:
    category: str
    labels: dict[str, str]
    description_zh: str
    keywords: tuple[str, ...]
    assets: dict[str, str]


@dataclass(frozen=True)
class VisualTemplateRegistry:
    schema_version: int
    default_category: str
    categories: tuple[VisualCategoryTemplate, ...]
    by_id: dict[str, VisualCategoryTemplate]
    root_dir: Path


@lru_cache(maxsize=8)
def load_template_registry(
    templates_dir: Path | None = None,
) -> VisualTemplateRegistry:
    root = (templates_dir or _DEFAULT_TEMPLATES_DIR).resolve()
    payload = json.loads((root / "templates.json").read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("categories"), list):
        raise ValueError("Invalid visual templates.json registry")
    entries: list[VisualCategoryTemplate] = []
    by_id: dict[str, VisualCategoryTemplate] = {}
    for raw in payload["categories"]:
        if not isinstance(raw, dict):
            continue
        cid = str(raw.get("id", "")).strip().lower()
        if not cid or cid in by_id:
            continue
        labels = {
            str(k): str(v)
            for k, v in (raw.get("labels") or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        }
        keywords = tuple(
            str(item).strip().lower()
            for item in (raw.get("keywords") or [])
            if isinstance(item, str) and item.strip()
        )
        assets = {
            str(k): str(v)
            for k, v in (raw.get("assets") or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        }
        entry = VisualCategoryTemplate(
            category=cid,
            labels=labels,
            description_zh=str(raw.get("description_zh", "")),
            keywords=keywords,
            assets=assets,
        )
        entries.append(entry)
        by_id[cid] = entry
    default_cat = str(payload.get("default_category", "general")).strip().lower()
    if default_cat not in by_id and entries:
        default_cat = entries[-1].category
    if default_cat not in by_id:
        raise ValueError("Visual templates.json must define at least one valid category")
    return VisualTemplateRegistry(
        schema_version=int(payload.get("schema_version", 1)),
        default_category=default_cat,
        categories=tuple(entries),
        by_id=by_id,
        root_dir=root,
    )


@lru_cache(maxsize=128)
def _load_asset_data_url(root: Path, rel_path: str) -> str:
    asset_path = (root / rel_path).resolve()
    if not asset_path.is_relative_to(root):
        raise ValueError(f"Template asset path escapes templates root: {rel_path}")
    raw = asset_path.read_bytes()
    suffix = asset_path.suffix.lower()
    mime = "image/webp" if suffix == ".webp" else "image/png" if suffix == ".png" else "image/svg+xml"
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def normalize_category(
    category: str | None,
    *,
    templates_dir: Path | None = None,
) -> str | None:
    if not isinstance(category, str):
        return None
    cleaned = category.strip().casefold()
    if not cleaned:
        return None
    registry = load_template_registry(templates_dir)
    if cleaned in registry.by_id:
        return cleaned
    # Also accept localized category display labels (e.g. "办公效率", "AI アシスタント", "Casual Games")
    for entry in registry.categories:
        if any(label.strip().casefold() == cleaned for label in entry.labels.values()):
            return entry.category
    return None


def _keyword_matches(word: str, haystack: str) -> bool:
    if word.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", haystack) is not None
    return word in haystack


def resolve_category(
    category: str | None = None,
    *hints: str | None,
    templates_dir: Path | None = None,
) -> str:
    """Resolve an explicit category key/label or infer from multilingual metadata via templates.json.

    Hints are scored by position so identity/name fields (first two non-empty hints)
    carry higher weight than longer descriptions, selecting the highest-scoring
    category (with templates.json order as a deterministic tie-breaker).
    """
    registry = load_template_registry(templates_dir)
    explicit = normalize_category(category, templates_dir=templates_dir)
    if explicit is not None:
        return explicit

    primary_parts = [
        part.strip().casefold()
        for part in hints[:2]
        if isinstance(part, str) and part.strip()
    ]
    secondary_parts = [
        part.strip().casefold()
        for part in hints[2:]
        if isinstance(part, str) and part.strip()
    ]
    primary_text = " ".join(primary_parts)
    secondary_text = " ".join(secondary_parts)
    if not primary_text and not secondary_text:
        return registry.default_category

    best_category: str | None = None
    best_score = 0
    for entry in registry.categories:
        if not entry.keywords:
            continue
        score = 0
        for word in entry.keywords:
            folded = word.casefold()
            if primary_text and _keyword_matches(folded, primary_text):
                score += 3
            elif secondary_text and _keyword_matches(folded, secondary_text):
                score += 1
        if score > best_score:
            best_score = score
            best_category = entry.category
    return best_category or registry.default_category


def _resolve_slot(
    slot: str,
    category: str | None,
    hints: tuple[str | None, ...],
    templates_dir: Path | None = None,
) -> str:
    registry = load_template_registry(templates_dir)
    resolved = resolve_category(category, *hints, templates_dir=templates_dir)
    entry = registry.by_id.get(resolved) or registry.by_id[registry.default_category]
    rel_path = entry.assets.get(slot) or registry.by_id[registry.default_category].assets[slot]
    return _load_asset_data_url(registry.root_dir, rel_path)


def default_app_cover_data_url(
    category: str | None = None,
    *hints: str | None,
    templates_dir: Path | None = None,
) -> str:
    return _resolve_slot("app_cover", category, hints, templates_dir=templates_dir)


def default_app_icon_data_url(
    category: str | None = None,
    *hints: str | None,
    templates_dir: Path | None = None,
) -> str:
    return _resolve_slot("app_icon", category, hints, templates_dir=templates_dir)


def default_firmware_icon_data_url(
    category: str | None = None,
    *hints: str | None,
    templates_dir: Path | None = None,
) -> str:
    return _resolve_slot("firmware_icon", category, hints, templates_dir=templates_dir)


def default_firmware_cover_data_url(
    category: str | None = None,
    *hints: str | None,
    templates_dir: Path | None = None,
) -> str:
    return _resolve_slot("firmware_cover", category, hints, templates_dir=templates_dir)


def list_visual_templates(
    *,
    templates_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Return all configured SDK category templates from templates.json."""
    registry = load_template_registry(templates_dir)
    default_assets = registry.by_id[registry.default_category].assets
    result: list[dict[str, Any]] = []
    for entry in registry.categories:
        result.append(
            {
                "category": entry.category,
                "labels": dict(entry.labels),
                "label_zh": entry.labels.get("zh-CN", entry.category),
                "label_en": entry.labels.get("en", entry.category),
                "description_zh": entry.description_zh,
                "app_icon_data_url": _load_asset_data_url(
                    registry.root_dir,
                    entry.assets.get("app_icon") or default_assets["app_icon"],
                ),
                "app_cover_data_url": _load_asset_data_url(
                    registry.root_dir,
                    entry.assets.get("app_cover") or default_assets["app_cover"],
                ),
                "firmware_icon_data_url": _load_asset_data_url(
                    registry.root_dir,
                    entry.assets.get("firmware_icon") or default_assets["firmware_icon"],
                ),
                "firmware_cover_data_url": _load_asset_data_url(
                    registry.root_dir,
                    entry.assets.get("firmware_cover") or default_assets["firmware_cover"],
                ),
            }
        )
    return result
