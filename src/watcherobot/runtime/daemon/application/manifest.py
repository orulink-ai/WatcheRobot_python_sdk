"""Application directory manifest loading and Runtime compatibility checks."""

from __future__ import annotations

import json
import platform
import re
from dataclasses import dataclass
from pathlib import Path

from watcherobot.application.images import (
    MAX_APPLICATION_IMAGE_BYTES,
    MAX_APPLICATION_IMAGE_PIXELS,
    MAX_APPLICATION_IMAGES,
    parse_application_images,
    validate_application_image_bytes as _validate_image_bytes,
    validate_local_application_image,
)
from watcherobot.firmware.contract import FirmwareError, FirmwareRequirement

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version


_VERSION_PATTERN = re.compile(
    r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$"
)
_APPLICATION_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_V1_REQUIRED_FIELDS = frozenset(
    {
        "schema_version",
        "id",
        "name",
        "version",
        "requires_watcherobot",
        "dependencies",
    }
)
_V2_REQUIRED_FIELDS = _V1_REQUIRED_FIELDS | frozenset(
    {"supported_host_platforms"}
)
_OPTIONAL_FIELDS = frozenset({"description", "author", "icon", "images", "requires_firmware"})
_ALLOWED_FIELDS = _V2_REQUIRED_FIELDS | _OPTIONAL_FIELDS
_V3_REQUIRED_FIELDS = (_V2_REQUIRED_FIELDS - {"requires_watcherobot"}) | {"requires_sdk", "requires_daemon"}
_SUPPORTED_HOST_PLATFORMS = frozenset({"windows", "macos"})
_UNSET = object()


class ApplicationManifestError(ValueError):
    """Raised when an Application directory doesn't satisfy app.json rules."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "app_manifest_invalid",
    ) -> None:
        self.code = code
        super().__init__(message)


class ApplicationCompatibilityError(ApplicationManifestError):
    """Raised when an Application cannot run on the installed watcherobot."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="app_sdk_incompatible")


def current_host_platform() -> str | None:
    """Return the supported Marketplace host-platform identifier, if any."""

    return {
        "windows": "windows",
        "darwin": "macos",
    }.get(platform.system().strip().lower())


@dataclass(frozen=True)
class ApplicationManifestMetadata:
    """Validated fields shared by local and remote Application manifests."""

    schema_version: int
    app_id: str
    name: str
    version: str
    requires_watcherobot: str
    dependencies: tuple[str, ...]
    application_protocol: str = ""
    supported_host_platforms: tuple[str, ...] = ()
    description: str = ""
    author: str = ""
    icon: str = ""
    images: tuple[str, ...] = ()
    requires_firmware: FirmwareRequirement | None = None

    def supports_watcherobot(self, version: str) -> bool:
        """Return whether one installed SDK version satisfies this manifest."""

        return _watcherobot_requirement_contains(
            self.requires_watcherobot,
            version,
        )

    def supports_current_host_platform(self) -> bool:
        """Return whether this Application declares support for this host."""

        host_platform = current_host_platform()
        return host_platform is not None and host_platform in self.supported_host_platforms

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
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
        }
        if self.schema_version == 3:
            result["requires_sdk"] = result.pop("requires_watcherobot")
            result["requires_daemon"] = {"application_protocol": self.application_protocol}
        if self.requires_firmware is not None:
            result["requires_firmware"] = self.requires_firmware.to_dict()
        return result


@dataclass(frozen=True)
class ApplicationManifest:
    schema_version: int
    app_id: str
    name: str
    version: str
    requires_watcherobot: str
    dependencies: tuple[str, ...]
    entrypoint: Path
    application_protocol: str = ""
    supported_host_platforms: tuple[str, ...] = ()
    description: str = ""
    author: str = ""
    icon: str = ""
    images: tuple[str, ...] = ()
    requires_firmware: FirmwareRequirement | None = None

    @classmethod
    def load(
        cls,
        application_dir: Path,
        *,
        watcherobot_version: str | None = None,
        daemon: bool = False,
    ) -> "ApplicationManifest":
        application_root = Path(application_dir).resolve()
        manifest_path = application_root / "app.json"
        entrypoint_path = application_root / "app.py"
        if not manifest_path.is_file():
            raise ApplicationManifestError(
                f"missing Application manifest: {manifest_path}",
                code="app_manifest_missing",
            )
        if not entrypoint_path.is_file():
            raise ApplicationManifestError(
                f"missing Application entrypoint: {entrypoint_path}",
                code="app_entrypoint_missing",
            )

        try:
            document = manifest_path.read_bytes()
        except OSError as exc:
            raise ApplicationManifestError(
                f"invalid Application manifest: {manifest_path}"
            ) from exc
        metadata = parse_application_manifest(document)
        if daemon and metadata.schema_version == 3:
            if not SpecifierSet(metadata.application_protocol).contains("1"):
                raise ApplicationCompatibilityError("Application protocol requires a different Daemon")
        else:
            metadata = parse_application_manifest(
                document, watcherobot_version=watcherobot_version or _installed_watcherobot_version(),
            )

        icon = metadata.icon
        if icon:
            icon_path = (application_root / icon).resolve()
            try:
                icon_path.relative_to(application_root)
            except ValueError as exc:
                raise ApplicationManifestError(
                    "icon path must stay inside the Application directory"
                ) from exc
            if not icon_path.is_file():
                raise ApplicationManifestError(f"icon does not exist: {icon}")

        if not daemon:
            for image in metadata.images:
                validate_local_application_image(
                    application_root,
                    image,
                    error_type=ApplicationManifestError,
                )

        return cls(
            schema_version=metadata.schema_version,
            app_id=metadata.app_id,
            name=metadata.name,
            version=metadata.version,
            requires_watcherobot=metadata.requires_watcherobot,
            dependencies=metadata.dependencies,
            entrypoint=entrypoint_path,
            application_protocol=metadata.application_protocol,
            supported_host_platforms=metadata.supported_host_platforms,
            description=metadata.description,
            author=metadata.author,
            icon=icon,
            images=metadata.images,
            requires_firmware=metadata.requires_firmware,
        )


def parse_application_manifest(
    document: bytes,
    *,
    watcherobot_version: str | None = None,
) -> ApplicationManifestMetadata:
    """Validate one UTF-8 app.json document without requiring source files."""

    try:
        payload = json.loads(document.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApplicationManifestError(
            "invalid Application manifest document"
        ) from exc
    if not isinstance(payload, dict):
        raise ApplicationManifestError("Application manifest must be an object")
    return _metadata_from_payload(
        payload,
        watcherobot_version=watcherobot_version,
    )


def _metadata_from_payload(
    payload: dict[str, object],
    *,
    watcherobot_version: str | None,
) -> ApplicationManifestMetadata:
    schema_version_value = payload.get("schema_version")
    if schema_version_value not in (1, 2, 3):
        raise ApplicationManifestError("schema_version must be 1, 2 or 3")
    assert isinstance(schema_version_value, int)
    schema_version = schema_version_value
    required_fields = (
        _V1_REQUIRED_FIELDS if schema_version == 1 else _V2_REQUIRED_FIELDS
    )
    allowed_fields = _ALLOWED_FIELDS
    if schema_version == 3:
        required_fields = _V3_REQUIRED_FIELDS
        allowed_fields = _V3_REQUIRED_FIELDS | _OPTIONAL_FIELDS
    requires_firmware = None
    if "requires_firmware" in payload:
        if not isinstance(payload["requires_firmware"], dict):
            raise ApplicationManifestError("requires_firmware must be an object")
        try:
            requires_firmware = FirmwareRequirement.parse(payload.get("requires_firmware"))
        except FirmwareError as exc:
            raise ApplicationManifestError(str(exc)) from exc
    unknown_fields = sorted(set(payload) - allowed_fields)
    missing_fields = sorted(required_fields - set(payload))
    if unknown_fields:
        raise ApplicationManifestError(
            f"unknown fields: {', '.join(unknown_fields)}"
        )
    if missing_fields:
        raise ApplicationManifestError(
            f"missing fields: {', '.join(missing_fields)}"
        )

    app_id = str(payload.get("id") or "").strip()
    name = str(payload.get("name") or "").strip()
    version = str(payload.get("version") or "").strip()
    requires_watcherobot = str(
        payload.get("requires_sdk" if schema_version == 3 else "requires_watcherobot") or ""
    ).strip()
    dependencies = payload.get("dependencies")
    application_protocol = ""
    if schema_version == 3:
        daemon_requirement = payload.get("requires_daemon")
        if not isinstance(daemon_requirement, dict) or set(daemon_requirement) != {"application_protocol"}:
            raise ApplicationManifestError("requires_daemon must declare application_protocol")
        application_protocol = str(daemon_requirement["application_protocol"])
        try:
            if not application_protocol:
                raise InvalidSpecifier("empty protocol")
            SpecifierSet(application_protocol)
        except InvalidSpecifier as exc:
            raise ApplicationManifestError("invalid application_protocol range") from exc

    if _APPLICATION_ID_PATTERN.fullmatch(app_id) is None:
        raise ApplicationManifestError(
            "id must use 1-64 lowercase letters, digits, dot, underscore, or dash"
        )
    if not name:
        raise ApplicationManifestError("name must not be empty")
    if not _VERSION_PATTERN.fullmatch(version):
        raise ApplicationManifestError("version must use semantic version format")
    if not requires_watcherobot:
        raise ApplicationManifestError(
            "requires_watcherobot must not be empty"
        )
    try:
        SpecifierSet(requires_watcherobot)
    except InvalidSpecifier as exc:
        raise ApplicationManifestError(
            "requires_watcherobot must be a valid version range"
        ) from exc
    if not isinstance(dependencies, list) or not all(
        isinstance(item, str) and item.strip() for item in dependencies
    ):
        raise ApplicationManifestError(
            "dependencies must be an array of non-empty strings",
            code="app_dependency_invalid",
        )

    normalized_dependencies: list[str] = []
    for index, dependency in enumerate(dependencies):
        normalized = dependency.strip()
        try:
            dependency_requirement = Requirement(normalized)
        except InvalidRequirement as exc:
            raise ApplicationManifestError(
                f"dependencies[{index}] must be a valid Python requirement",
                code="app_dependency_invalid",
            ) from exc
        if (
            canonicalize_name(dependency_requirement.name) == "watcherobot"
            and dependency_requirement.url is not None
        ):
            raise ApplicationManifestError(
                "watcherobot dependencies must use the bundled watcherobot wheel",
                code="app_dependency_invalid",
            )
        normalized_dependencies.append(normalized)

    supported_host_platforms = _parse_supported_host_platforms(
        payload.get("supported_host_platforms"),
        schema_version=schema_version,
    )
    images = _parse_images(payload.get("images", _UNSET))

    if watcherobot_version is not None and not _watcherobot_requirement_contains(
        requires_watcherobot,
        watcherobot_version,
    ):
        raise ApplicationCompatibilityError(
            f"Application requires watcherobot {requires_watcherobot}, "
            f"installed {watcherobot_version}"
        )

    return ApplicationManifestMetadata(
        schema_version=schema_version,
        requires_firmware=requires_firmware,
        app_id=app_id,
        name=name,
        version=version,
        requires_watcherobot=requires_watcherobot,
        dependencies=tuple(normalized_dependencies),
        application_protocol=application_protocol,
        supported_host_platforms=supported_host_platforms,
        description=str(payload.get("description") or "").strip(),
        author=str(payload.get("author") or "").strip(),
        icon=str(payload.get("icon") or "").strip(),
        images=images,
    )


def _parse_images(value: object) -> tuple[str, ...]:
    if value is _UNSET:
        return ()
    return parse_application_images(value, error_type=ApplicationManifestError)


def validate_application_image_bytes(
    data: bytes,
    *,
    label: str = "image",
    expected_path: str | None = None,
) -> str:
    """Verify bytes represent a bounded, decodable JPG, PNG, or WebP image."""
    return _validate_image_bytes(
        data,
        label=label,
        expected_path=expected_path,
        error_type=ApplicationManifestError,
    )


def _parse_supported_host_platforms(
    value: object,
    *,
    schema_version: int,
) -> tuple[str, ...]:
    if schema_version == 1 and value is None:
        return ()
    if not isinstance(value, list) or not value:
        raise ApplicationManifestError(
            "supported_host_platforms must be a non-empty array"
        )
    if not all(isinstance(item, str) for item in value):
        raise ApplicationManifestError(
            "supported_host_platforms must contain only strings"
        )
    normalized = tuple(item.strip().lower() for item in value)
    if any(item not in _SUPPORTED_HOST_PLATFORMS for item in normalized):
        raise ApplicationManifestError(
            "supported_host_platforms may contain only windows or macos"
        )
    if len(set(normalized)) != len(normalized):
        raise ApplicationManifestError(
            "supported_host_platforms must not contain duplicates"
        )
    return normalized


def _watcherobot_requirement_contains(requirement: str, version: str) -> bool:
    try:
        parsed_version = Version(version)
    except InvalidVersion as exc:
        raise ApplicationCompatibilityError(
            f"installed watcherobot version is invalid: {version}"
        ) from exc
    return SpecifierSet(requirement).contains(parsed_version, prereleases=True)


def _installed_watcherobot_version() -> str:
    from watcherobot import __version__

    return __version__
