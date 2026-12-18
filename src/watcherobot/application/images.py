"""Shared validation for Application storefront images (format, path, and bounds)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat


MAX_APPLICATION_IMAGES = 5
MAX_APPLICATION_IMAGE_BYTES = 5 * 1024 * 1024
MAX_APPLICATION_IMAGE_PIXELS = 40_000_000
IMAGE_SUFFIX_TO_FORMAT = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
}
ALLOWED_IMAGE_SUFFIXES = frozenset(IMAGE_SUFFIX_TO_FORMAT)
ALLOWED_IMAGE_FORMATS = frozenset(IMAGE_SUFFIX_TO_FORMAT.values())
WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def is_safe_relative_posix_path(
    path: str,
    *,
    reject_windows_reserved: bool = False,
) -> bool:
    """Return whether path is a clean, relative POSIX path without traversal."""
    if not path or path != path.strip():
        return False
    if "\\" in path or any(
        ord(char) < 32 or ord(char) == 127 or char in ':*?"<>|' for char in path
    ):
        return False
    posix = PurePosixPath(path)
    windows = PureWindowsPath(path)
    parts = path.split("/")
    if (
        posix.is_absolute()
        or windows.drive
        or windows.root
        or any(
            part in {"", ".", ".."}
            or part.endswith((" ", "."))
            or (
                reject_windows_reserved
                and part.split(".")[0].casefold() in WINDOWS_RESERVED_NAMES
            )
            for part in parts
        )
    ):
        return False
    return True


def parse_application_images(
    value: object,
    *,
    error_type: type[Exception] = ValueError,
) -> tuple[str, ...]:
    """Validate an app.json ``images`` array without touching the filesystem."""
    if not isinstance(value, list):
        raise error_type("images must be an array of relative image paths")
    if len(value) > MAX_APPLICATION_IMAGES:
        raise error_type(
            f"images must contain at most {MAX_APPLICATION_IMAGES} entries"
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str) or not is_safe_relative_posix_path(
            item, reject_windows_reserved=True
        ):
            raise error_type(
                f"images[{index}] must be a safe relative POSIX path"
            )
        if PurePosixPath(item).suffix.lower() not in ALLOWED_IMAGE_SUFFIXES:
            raise error_type(
                f"images[{index}] must be a JPG, PNG, or WebP file"
            )
        folded = item.casefold()
        if folded in seen:
            raise error_type("images must not contain duplicate paths")
        seen.add(folded)
        normalized.append(item)
    return tuple(normalized)


def validate_application_image_bytes(
    data: bytes,
    *,
    label: str = "image",
    expected_path: str | None = None,
    error_type: type[Exception] = ValueError,
) -> str:
    """Verify bytes represent a bounded, decodable JPG, PNG, or WebP image."""
    if not data:
        raise error_type(f"{label} must not be empty")
    if len(data) > MAX_APPLICATION_IMAGE_BYTES:
        raise error_type(f"{label} must not exceed 5 MiB")
    expected_format: str | None = None
    if expected_path is not None:
        expected_format = IMAGE_SUFFIX_TO_FORMAT.get(
            PurePosixPath(expected_path).suffix.lower()
        )
        if expected_format is None:
            raise error_type(f"{label} must be a JPG, PNG, or WebP file")
    from PIL import Image, UnidentifiedImageError

    invalid_message = f"{label} must be a valid JPG, PNG, or WebP image"
    try:
        image = Image.open(BytesIO(data))
    except (
        OSError,
        UnidentifiedImageError,
        ValueError,
        Image.DecompressionBombError,
    ) as exc:
        raise error_type(invalid_message) from exc

    with image:
        image_format = (image.format or "").upper()
        if image_format not in ALLOWED_IMAGE_FORMATS:
            raise error_type(invalid_message)
        if expected_format is not None and image_format != expected_format:
            raise error_type(
                f"{label} content format ({image_format}) does not match file extension"
            )
        width, height = image.size
        if width <= 0 or height <= 0:
            raise error_type(f"{label} has invalid image dimensions")
        if width * height > MAX_APPLICATION_IMAGE_PIXELS:
            raise error_type(
                f"{label} exceeds maximum resolution ({MAX_APPLICATION_IMAGE_PIXELS} pixels)"
            )
        try:
            image.load()
        except (
            OSError,
            UnidentifiedImageError,
            ValueError,
            Image.DecompressionBombError,
        ) as exc:
            raise error_type(invalid_message) from exc
    return image_format


def _reject_symlink(path: Path, *, error_type: type[Exception]) -> None:
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise error_type(f"image path is invalid: {path.name}") from exc
    if path.is_symlink() or attributes & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
    ):
        raise error_type(
            f"image path must not use symbolic links: {path.name}"
        )


def validate_local_application_image(
    application_root: Path,
    rel_path: str,
    *,
    error_type: type[Exception] = ValueError,
) -> None:
    """Verify one local image file exists with exact case, no symlinks, and valid content."""
    root = Path(application_root).resolve()
    current = root
    for part in rel_path.split("/"):
        candidate = current / part
        _reject_symlink(candidate, error_type=error_type)
        try:
            entries = {entry.name for entry in current.iterdir()}
        except OSError as exc:
            raise error_type(f"image does not exist: {rel_path}") from exc
        if part not in entries:
            if any(name.casefold() == part.casefold() for name in entries):
                raise error_type(
                    f"image path case does not match file on disk: {rel_path}"
                )
            raise error_type(f"image does not exist: {rel_path}")
        current = candidate
    resolved = current.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise error_type(
            "image path must stay inside the Application directory"
        ) from exc
    if not resolved.is_file():
        raise error_type(f"image does not exist: {rel_path}")
    try:
        with resolved.open("rb") as stream:
            raw = stream.read(MAX_APPLICATION_IMAGE_BYTES + 1)
    except OSError as exc:
        raise error_type(f"unable to read image: {rel_path}") from exc
    validate_application_image_bytes(
        raw,
        label=f"image '{rel_path}'",
        expected_path=rel_path,
        error_type=error_type,
    )
