"""Bounded, optional icons and covers read through the selected marketplace provider."""

from __future__ import annotations

import base64
from io import BytesIO
import xml.etree.ElementTree as ET

from watcherobot.application.images import (
    MAX_APPLICATION_IMAGE_BYTES,
    is_safe_relative_posix_path,
    validate_application_image_bytes,
)

from .ports import HubError, MarketplaceHubClient

MAX_ICON_BYTES = 256 * 1024
MAX_CATALOG_ICON_BYTES = 2 * 1024 * 1024
MAX_CATALOG_COVER_BYTES = 8 * 1024 * 1024
MAX_COVER_THUMBNAIL_BYTES = 160 * 1024
COVER_THUMBNAIL_MAX_EDGE = 640


def _read_safe_repo_file(
    hub: MarketplaceHubClient, *, repo_id: str, commit: str, path: str,
) -> bytes | None:
    if not is_safe_relative_posix_path(path):
        return None
    try:
        return hub.read_repository_file(repo_id=repo_id, commit=commit, path=path)
    except HubError:
        return None


def _is_valid_gif_bytes(data: bytes) -> bool:
    if not data.startswith((b"GIF87a", b"GIF89a")):
        return False
    try:
        from PIL import Image
    except ImportError:
        return False
    try:
        with Image.open(BytesIO(data)) as img:
            if (img.format or "").upper() != "GIF":
                return False
            width, height = img.size
            if width <= 0 or height <= 0 or width * height > 25_000_000:
                return False
            img.load()
        return True
    except Exception:
        return False


def validate_application_icon_bytes(data: bytes) -> bool:
    """Return whether bytes are a bounded, decodable icon (PNG/JPEG/WebP/GIF/SVG up to 5 MiB)."""
    if not data or len(data) > MAX_APPLICATION_IMAGE_BYTES:
        return False
    if data.startswith((b"GIF87a", b"GIF89a")):
        return _is_valid_gif_bytes(data)
    if image_data_url(data) is not None:
        return True
    try:
        validate_application_image_bytes(data, label="icon")
        return True
    except ValueError:
        return False


def read_marketplace_icon(
    hub: MarketplaceHubClient, *, repo_id: str, commit: str, path: str,
) -> str | None:
    """Return image data, never a provider URL or a read outside the pinned tree."""
    data = _read_safe_repo_file(hub, repo_id=repo_id, commit=commit, path=path)
    if data is None:
        return None
    direct = image_data_url(data)
    if direct is not None:
        return direct
    return cover_data_url(data)


def read_marketplace_cover(
    hub: MarketplaceHubClient, *, repo_id: str, commit: str, path: str,
) -> str | None:
    """Return a bounded WebP cover thumbnail from the pinned reviewed revision."""
    data = _read_safe_repo_file(hub, repo_id=repo_id, commit=commit, path=path)
    return cover_data_url(data) if data is not None else None


def cover_data_url(data: bytes) -> str | None:
    """Decode and resize a validated cover image into a bounded WebP data URL."""
    try:
        validate_application_image_bytes(data, label="cover")
    except ValueError:
        return None
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source)
            has_alpha = image.mode in {"RGBA", "LA", "PA", "RGBa"} or (
                image.mode == "P" and "transparency" in image.info
            )
            normalized = image.convert("RGBA" if has_alpha else "RGB")
    except (
        OSError,
        UnidentifiedImageError,
        ValueError,
        Image.DecompressionBombError,
    ):
        return None

    for max_edge, qualities in (
        (COVER_THUMBNAIL_MAX_EDGE, (80, 65, 50)),
        (480, (60, 45)),
    ):
        candidate = normalized.copy()
        if max(candidate.size) > max_edge:
            candidate.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        for quality in qualities:
            output = BytesIO()
            try:
                candidate.save(output, format="WEBP", quality=quality, method=4)
            except (OSError, ValueError):
                return None
            encoded = output.getvalue()
            if encoded and len(encoded) <= MAX_COVER_THUMBNAIL_BYTES:
                return (
                    "data:image/webp;base64,"
                    + base64.b64encode(encoded).decode("ascii")
                )
    return None


def image_data_url(data: bytes) -> str | None:
    if not data or len(data) > MAX_ICON_BYTES:
        return None
    mime = None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        # Decode before inspecting XML: UTF-16/32 can hide DTD tokens in bytes.
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
        if "\x00" in text or "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            return None
        try:
            root = ET.fromstring(text)
            if root.tag in {"svg", "{http://www.w3.org/2000/svg}svg"}:
                mime = "image/svg+xml"
        except ET.ParseError:
            pass
    if mime is None:
        return None
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
