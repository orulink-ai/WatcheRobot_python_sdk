"""Local firmware inspection; never opens a serial port or starts a Daemon."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .contract import FirmwareError
from .package import inspect_package


def add_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    firmware = commands.add_parser(
        "firmware", help="Inspect compiled ESP32 firmware packages"
    )
    actions = firmware.add_subparsers(dest="firmware_command", required=True)
    check = actions.add_parser(
        "check", help="Validate a firmware ZIP without writing hardware"
    )
    check.add_argument("package", type=Path)
    check.add_argument("--jsonl", action="store_true")
    prepare = actions.add_parser(
        "prepare", help="Prepare an immutable firmware package offline"
    )
    prepare.add_argument("source", type=Path)
    prepare.add_argument("--cache-root", type=Path, required=True)
    for field in ("name", "version", "description", "id"):
        prepare.add_argument("--" + field)
    prepare.add_argument("--icon", type=Path, help="Path to firmware icon image (up to 16 KiB)")
    prepare.add_argument("--cover", type=Path, help="Path to firmware cover image")
    prepare.add_argument("--mode", choices=("full", "application"))
    prepare.add_argument("--application")
    prepare.add_argument("--jsonl", action="store_true")
    capabilities = actions.add_parser(
        "capabilities", help="Report implemented firmware capabilities"
    )
    capabilities.add_argument("--jsonl", action="store_true")
    execute = actions.add_parser(
        "execute", help="Execute one controlled Desktop firmware operation"
    )
    execute.add_argument(
        "--action",
        required=True,
        choices=(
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
        ),
    )
    execute.add_argument("--provider", required=True, choices=("huggingface", "gitee"))
    execute.add_argument("--request-json", default="{}")
    execute.add_argument("--cache-root", type=Path, required=True)
    execute.add_argument("--store-root", type=Path, required=True)
    execute.add_argument("--jsonl", action="store_true")


def run(args: argparse.Namespace) -> int:
    if args.firmware_command == "execute":
        from .operations import execute

        def progress(**fields: object) -> None:
            stage = str(fields.pop("stage", "working"))
            if "processed_bytes" in fields:
                fields["stage_completed"] = fields.pop("processed_bytes")
                fields["stage_total"] = fields.pop("total_bytes", None)
            if args.jsonl:
                print(
                    json.dumps(
                        {
                            "type": "progress",
                            "stage": stage,
                            "message": stage,
                            "data": fields,
                        },
                        ensure_ascii=True,
                    ),
                    flush=True,
                )
            else:
                print(stage, file=sys.stderr, flush=True)

        try:
            if len(args.request_json) > 64 * 1024:
                raise FirmwareError("Request exceeds limit")
            request = json.loads(args.request_json)
            if not isinstance(request, dict):
                raise FirmwareError("Request must be an object")
            data = execute(
                args.action,
                request,
                provider=args.provider,
                cache_root=args.cache_root,
                store_root=args.store_root,
                progress=progress,
            )
        except Exception as exc:
            # Network/library exceptions may contain credentials; only our fixed validation messages are public.
            message = (
                str(exc)
                if isinstance(exc, FirmwareError)
                else "Firmware operation failed; check the selected source, permissions or device and retry"
            )
            print(
                json.dumps(
                    {
                        "type": "error",
                        "ok": False,
                        "code": "firmware_operation_failed",
                        "message": message,
                    },
                    ensure_ascii=True,
                ),
                flush=True,
            )
            return 2
        print(
            json.dumps({"type": "result", "ok": True, "data": data}, ensure_ascii=True),
            flush=True,
        )
        return 0
    if args.firmware_command == "capabilities":
        data = {
            "capabilities": [
                "firmware_package_check",
                "firmware_requirement_contract",
                "firmware_operations_v1",
                "firmware_installation_v2",
                "firmware_preparation_v3",
                "development_projects_v1",
            ]
        }
    else:
        try:
            if args.firmware_command == "prepare":
                from .preparation import prepare_package

                metadata = {
                    field: getattr(args, field)
                    for field in ("id", "name", "version", "description")
                    if getattr(args, field) is not None
                }
                if args.icon is not None:
                    from watcherobot.distribution.marketplace_icons import image_data_url
                    from .contract import MAX_FIRMWARE_ICON_BYTES

                    icon_path = Path(args.icon)
                    if not icon_path.is_file():
                        raise FirmwareError("Firmware icon file does not exist")
                    with icon_path.open("rb") as stream:
                        raw_icon = stream.read(MAX_FIRMWARE_ICON_BYTES + 1)
                    encoded_icon = (
                        image_data_url(raw_icon)
                        if len(raw_icon) <= MAX_FIRMWARE_ICON_BYTES
                        else None
                    )
                    if not encoded_icon:
                        raise FirmwareError("Firmware icon must be a supported image up to 16 KiB")
                    metadata["icon_data_url"] = encoded_icon
                if args.cover is not None:
                    from watcherobot.application.images import MAX_APPLICATION_IMAGE_BYTES
                    from watcherobot.distribution.marketplace_icons import (
                        cover_data_url,
                        image_data_url,
                    )
                    from .contract import MAX_FIRMWARE_COVER_BYTES

                    cover_path = Path(args.cover)
                    if not cover_path.is_file():
                        raise FirmwareError("Firmware cover file does not exist")
                    with cover_path.open("rb") as stream:
                        raw_cover = stream.read(MAX_APPLICATION_IMAGE_BYTES + 1)
                    if len(raw_cover) > MAX_APPLICATION_IMAGE_BYTES:
                        raise FirmwareError("Firmware cover exceeds 5 MiB")
                    encoded_cover = (
                        image_data_url(raw_cover)
                        if len(raw_cover) <= MAX_FIRMWARE_COVER_BYTES
                        else None
                    ) or cover_data_url(raw_cover)
                    if not encoded_cover:
                        raise FirmwareError("Firmware cover must be a supported image up to 160 KiB")
                    metadata["cover_data_url"] = encoded_cover
                data = prepare_package(
                    args.source,
                    args.cache_root,
                    metadata=metadata,
                    mode=args.mode,
                    application=args.application,
                )
            else:
                data = asdict(inspect_package(args.package))
        except FirmwareError:
            message = "Firmware package is missing, corrupt, or does not satisfy the supported format"
            if args.jsonl:
                print(
                    json.dumps(
                        {
                            "type": "error",
                            "ok": False,
                            "code": "firmware_package_invalid",
                            "message": message,
                        }
                    )
                )
            else:
                print(message)
            return 2
    if args.jsonl:
        print(
            json.dumps({"type": "result", "ok": True, "data": data}, ensure_ascii=True)
        )
    else:
        print(json.dumps(data, ensure_ascii=True, indent=2))
    return 0
