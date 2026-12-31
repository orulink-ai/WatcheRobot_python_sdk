"""Validate that a GitHub Release tag matches the Python package version."""

from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path

from packaging.version import InvalidVersion, Version


_VERSION_PATTERN = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_DEFAULT_VERSION_FILE = Path(__file__).resolve().parents[1] / "src" / "watcherobot" / "__init__.py"


def read_package_version(path: Path = _DEFAULT_VERSION_FILE) -> str:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    # Check both the runtime assignment and the literal read by the build backend.
    writes = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "__version__" and isinstance(node.ctx, ast.Store)
    ]
    versions = _VERSION_PATTERN.findall(source)
    if len(writes) == len(versions) == 1:
        for statement in tree.body:
            if (
                isinstance(statement, ast.Assign)
                and statement.targets == writes
                and isinstance(statement.value, ast.Constant)
                and statement.value.value == versions[0]
            ):
                return versions[0]
    raise ValueError(f"expected exactly one literal package version in {path}")


def validate_release_tag(tag: str, version: str) -> str:
    validate_package_version(version)
    expected_tag = f"v{version}"
    if tag != expected_tag:
        raise ValueError(
            f"release tag {tag!r} must match package version {version!r} as {expected_tag!r}"
        )
    return version


def validate_package_version(value: str) -> Version:
    """Return a canonical PEP 440 version or reject ambiguous spellings."""

    try:
        version = Version(value)
    except InvalidVersion as error:
        raise ValueError(f"version {value!r} is not valid PEP 440") from error
    if str(version) != value:
        raise ValueError(f"version {value!r} must use canonical PEP 440 spelling {str(version)!r}")
    return version


def next_release_version(current: str, release_type: str) -> str:
    """Calculate the next supported release without guessing user intent."""

    version = validate_package_version(current)
    if release_type == "prerelease":
        if version.pre and version.pre[0] == "a":
            target = f"{version.major}.{version.minor}.{version.micro}a{version.pre[1] + 1}"
        elif version.is_prerelease:
            raise ValueError("prerelease increment only supports the current alpha series")
        else:
            target = f"{version.major}.{version.minor}.{version.micro + 1}a1"
    elif release_type == "stable":
        if not version.is_prerelease:
            raise ValueError("stable release requires a pre-release version")
        target = f"{version.major}.{version.minor}.{version.micro}"
    elif release_type == "minor":
        target = f"{version.major}.{version.minor + 1}.0a1"
    elif release_type == "major":
        target = f"{version.major + 1}.0.0a1"
    else:
        raise ValueError(f"unsupported release type {release_type!r}")
    return validate_version_increment(current, target)


def validate_version_increment(current: str, target: str) -> str:
    current_version = validate_package_version(current)
    target_version = validate_package_version(target)
    if target_version <= current_version:
        raise ValueError(f"target version {target!r} must be newer than {current!r}")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", nargs="?", help="Git tag, for example v0.1.0a2")
    parser.add_argument("--version-file", type=Path, default=_DEFAULT_VERSION_FILE)
    parser.add_argument("--current")
    parser.add_argument("--release-type", choices=("prerelease", "stable", "minor", "major"))
    parser.add_argument("--target")
    args = parser.parse_args()

    if args.release_type:
        if not args.current:
            parser.error("--release-type requires --current")
        print(next_release_version(args.current, args.release_type))
        return 0
    if args.target:
        if not args.current:
            parser.error("--target requires --current")
        print(validate_version_increment(args.current, args.target))
        return 0
    if not args.tag:
        parser.error("tag is required unless calculating a version")
    version = validate_release_tag(args.tag, read_package_version(args.version_file))
    print(f"release tag matches watcherobot {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
