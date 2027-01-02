"""Minimal REST control plane for the Daemon-owned Application lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import uuid
from collections.abc import Callable
from contextlib import suppress
from ipaddress import IPv4Address
from typing import Any, Literal, Protocol, TypedDict

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from watcherobot import __version__
from watcherobot.runtime.daemon.application.runtime import ApplicationStartError
from watcherobot.runtime.daemon.application.launcher import ApplicationLaunchError
from watcherobot.runtime.daemon.application.manifest import (
    ApplicationManifestError,
)
from watcherobot.runtime.daemon.application.session import (
    ApplicationNotSelectedError,
    ApplicationSelectionChangedError,
    SessionOccupiedError,
)
from watcherobot.runtime.daemon.pairing.protocol import ACCOUNT_DEVICE_ID_PATTERN, is_account_link_key
from watcherobot.runtime.daemon.pairing.session import PairingSessionError
from watcherobot.runtime.daemon.pairing.udp import is_account_peer_ip
from watcherobot.runtime.daemon.port_diagnostics import (
    RuntimePortConflictError,
    classify_port_bind_error,
    diagnose_port_conflict,
)
from watcherobot.runtime.daemon.maintenance import MaintenanceError


RuntimeInstanceGroup = Literal["default", "isolated"]


class RuntimeDiscoveryMetadata(TypedDict):
    instance_group: RuntimeInstanceGroup
    instance_id: str
    external_url: str
    pid: int
    started_at: float


class PairDeviceRequest(BaseModel):
    pairing_code: str
    target_mode: str
    device_ip: IPv4Address | None = None


class DiscoverDevicesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_ip: IPv4Address | None = None
    timeout_ms: int | None = Field(default=None, ge=100, le=5000)


class ConfirmDeviceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    device_ip: IPv4Address
    host_name: str | None = None
    target_mode: str = "desktop_link"


class LocalDeviceConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    device_ip: IPv4Address | None = None
    host_name: str | None = None
    reconfirm_on_stale: bool = True


class LocalDeviceDisconnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str | None = None


class LocalDeviceForgetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str


class ApplicationLauncherRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    executable: str


class SelectApplicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    application_dir: str
    launcher: ApplicationLauncherRequest
    local_registration: str | None = None


class UnselectApplicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    application_id: str = Field(min_length=1)


class StartSelectedApplicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    selection_id: str = Field(min_length=1)


class CancelUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    update_token: str


def _is_native_loopback(request: Request, purpose: str) -> bool:
    return (
        request.client is not None
        and request.client.host == "127.0.0.1"
        and re.fullmatch(r"127\.0\.0\.1(?::[0-9]+)?", request.headers.get("host", "")) is not None
        and "origin" not in request.headers
        and "sec-fetch-site" not in request.headers
        and request.headers.get("x-watcher-native") == purpose
    )


async def _account_device_payload(request: Request, fields: set[str]) -> dict[str, Any]:
    # FastAPI's default validation response can echo input values, including credentials.
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise PairingSessionError("invalid_account_device") from None
    allowed = (fields, fields | ({"link_key"} if fields == {"device_id"} else {"peer_ip"}))
    if not isinstance(payload, dict) or payload.keys() not in allowed:
        raise PairingSessionError("invalid_account_device")
    device_id = payload["device_id"]
    if not isinstance(device_id, str) or ACCOUNT_DEVICE_ID_PATTERN.fullmatch(device_id) is None:
        raise PairingSessionError("invalid_account_device")
    return payload


class MaintenanceInstallRequest(BaseModel):
    package_path: str = ""
    port: str = ""
    transport: str = "serial"
    release_version: str = ""
    release_asset: str = ""


class MaintenanceDeviceInfoRequest(BaseModel):
    port: str


class MaintenancePackageValidationRequest(BaseModel):
    kind: str
    package_path: str


class MaintenanceWorkRequest(BaseModel):
    composition: dict[str, Any] | None = None
    package_path: str = ""
    port: str = ""
    transport: str = "serial"


class MaintenanceWorkPackageRequest(BaseModel):
    package_path: str


class MaintenanceWorkExportRequest(BaseModel):
    composition: dict[str, Any]


class MaintenanceWorkDeleteRequest(BaseModel):
    transport: str = "serial"
    work_id: str
    port: str = ""


class MaintenanceWorksQuery(BaseModel):
    transport: str = "serial"
    port: str = ""


class MaintenanceWorkReadRequest(MaintenanceWorksQuery):
    work_id: str


class ApplicationController(Protocol):
    def application_status(self) -> dict[str, Any]:
        """Return a serializable snapshot of the current Application."""

    async def start_application(self, *, expected_selection_id: str | None = None) -> Any:
        """Start the selected Application."""

    async def stop_application(self) -> None:
        """Stop the current Application if one exists."""

    async def restart_application(self) -> Any:
        """Restart the current Application as one lifecycle operation."""

    def device_status(self) -> dict[str, Any]:
        """Return the Daemon-owned single device slot."""

    def desktop_mcp_bridge_key(self) -> str | None:
        """Derive the Desktop MCP credential from the remembered device binding."""

    async def pair_device(
        self,
        pairing_code: str,
        target_mode: str,
        device_ip: str | None = None,
    ) -> dict[str, Any]:
        """Start pairing the only device slot."""

    async def cancel_device_pairing(self) -> dict[str, Any]:
        """Cancel the current discovery or connection attempt."""

    async def disconnect_device(self) -> bool:
        """Explicitly release the Daemon-owned device session."""

    async def connect_account_device(
        self, device_id: str, link_key: str, *, peer_ip: str | None = None,
    ) -> dict[str, Any]:
        """Discover the one device identified by the account credential."""

    async def disconnect_account_device(self, device_id: str, link_key: str | None = None) -> bool:
        """Release a session only if it belongs to the given account device."""

    async def discover_devices(
        self,
        *,
        device_ip: str | None = None,
        timeout_seconds: float = 1.8,
    ) -> dict[str, Any]:
        """Discover nearby LAN Watcher devices without occupying the session slot."""

    async def confirm_device(
        self,
        *,
        device_id: str,
        device_ip: str,
        host_name: str | None = None,
        target_mode: str = "desktop_link",
    ) -> dict[str, Any]:
        """Initiate ECDH wheel-confirm pairing with one discovered device."""

    async def cancel_confirm_device(self) -> dict[str, Any]:
        """Cancel a pending confirmation request and dismiss the robot popup."""

    async def connect_local_device(
        self,
        device_id: str,
        *,
        device_ip: str | None = None,
        host_name: str | None = None,
        reconfirm_on_stale: bool = True,
    ) -> dict[str, Any]:
        """Reconnect a remembered local device without re-confirmation."""

    async def disconnect_local_device(self, device_id: str | None = None) -> bool:
        """Disconnect the active local session while retaining remembered credentials."""

    async def forget_local_device(self, device_id: str) -> bool:
        """Forget a remembered local device and disconnect it if active."""

    def select_application(
        self,
        application_dir: str,
        launcher_kind: str,
        launcher_executable: str,
    ) -> dict[str, Any]:
        """Select a validated Application without restarting the Runtime."""

    def prepare_application_selection(
        self,
        application_dir: str,
        launcher_kind: str,
        launcher_executable: str,
    ) -> tuple[Any, Any]:
        """Validate and register a selection without mutating controller state."""

    def commit_application_selection(self, prepared: tuple[Any, Any]) -> None:
        """Commit a prepared selection on the control event loop."""

    def unselect_application(self, application_id: str) -> None:
        """Clear only this idle selection, preserving the Daemon and peers."""

    def request_shutdown(self) -> None:
        """Ask the owning Runtime process to stop cleanly."""

    def daemon_logs(self, after_id: int = 0) -> list[dict[str, Any]]:
        """Return current-session Daemon logs newer than ``after_id``."""

    def maintenance_ports(self) -> list[dict[str, Any]]:
        """List local serial ports available for maintenance."""

    def maintenance_releases(self, kind: str) -> list[dict[str, Any]]:
        """List compatible official firmware Release packages."""

    def validate_maintenance_package(self, kind: str, package_path: str) -> dict[str, Any]:
        """Validate a local firmware package."""

    def maintenance_device_info(self, port: str) -> dict[str, Any]:
        """Read firmware and SD resource versions from one serial device."""

    def maintenance_works(
        self,
        *,
        transport: str,
        port: str = "",
    ) -> list[dict[str, Any]]:
        """Read user works from a serial device."""

    def read_maintenance_work(
        self,
        *,
        transport: str,
        work_id: str,
        port: str = "",
    ) -> dict[str, Any]:
        """Read one work together with its editable source media."""

    def start_maintenance_job(
        self,
        kind: str,
        package_path: str,
        port: str,
        *,
        transport: str = "serial",
        release_version: str = "",
        release_asset: str = "",
    ) -> dict[str, Any]:
        """Start a non-blocking serial firmware maintenance job."""

    def maintenance_job(self, job_id: str) -> dict[str, Any]:
        """Return a maintenance job snapshot."""

    def active_maintenance_job(self) -> dict[str, Any] | None:
        """Return the currently running maintenance job, if any."""

    def start_maintenance_work(
        self,
        composition: dict[str, Any] | None,
        package_path: str,
        port: str,
        *,
        transport: str = "serial",
    ) -> dict[str, Any]:
        """Build and install a serial work package."""

    def export_maintenance_work(self, composition: dict[str, Any]) -> dict[str, Any]:
        """Build a portable work ZIP in the local daemon cache."""

    def import_maintenance_work(self, package_path: str) -> dict[str, Any]:
        """Validate and read a local portable work ZIP."""

    def delete_maintenance_work(
        self,
        *,
        transport: str,
        work_id: str,
        port: str = "",
    ) -> None:
        """Delete one user work over serial without touching official resources."""

class DaemonControlAPI:
    """Expose lifecycle management without carrying business traffic."""

    def __init__(
        self,
        *,
        controller: ApplicationController,
        runtime_metadata: Callable[[], RuntimeDiscoveryMetadata] | None = None,
    ) -> None:
        self._controller = controller
        self._runtime_metadata = runtime_metadata
        from watcherobot.runtime.identity import runtime_identity

        self._build_identity = runtime_identity()
        self._draining = False
        self._shutting_down = False
        self._update_token: str | None = None
        self._starting_requests = 0

    def create_app(self) -> FastAPI:
        app = FastAPI(title="Watcher Daemon Control API")
        app.add_middleware(
            CORSMiddleware,
            allow_origin_regex=(
                r"^(?:https?://(?:(?:tauri\.)?localhost|127\.0\.0\.1)"
                r"(?::\d+)?|tauri://localhost|null)$"
            ),
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Content-Type"],
            allow_private_network=True,
        )

        @app.get("/daemon/status")
        async def get_status() -> dict[str, Any]:
            return self._status_response()

        @app.get("/daemon/logs")
        async def get_logs(after_id: int = 0) -> dict[str, Any]:
            return {"logs": self._controller.daemon_logs(after_id)}

        async def start_application_impl(expected_selection_id: str | None = None) -> Any:
            if self._draining:
                return JSONResponse(status_code=409, content={"error": "runtime_draining"})
            self._starting_requests += 1
            try:
                if expected_selection_id is None:
                    await self._controller.start_application()
                else:
                    await self._controller.start_application(expected_selection_id=expected_selection_id)
            except ApplicationSelectionChangedError as exc:
                return JSONResponse(status_code=409, content={
                    "error": "application_selection_changed", "message": str(exc),
                })
            except ApplicationNotSelectedError as exc:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "application_not_selected",
                        "message": str(exc),
                    },
                )
            except SessionOccupiedError as exc:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "application_occupied",
                        "message": str(exc),
                    },
                )
            except ApplicationStartError as exc:
                return JSONResponse(
                    status_code=500,
                    content={
                        "error": "application_start_failed",
                        "message": str(exc),
                    },
                )
            finally:
                self._starting_requests -= 1
            return self._status_response()

        @app.post("/daemon/application/start")
        async def start_application() -> Any:
            return await start_application_impl()

        @app.post("/daemon/application/start-selected")
        async def start_selected_application(request: StartSelectedApplicationRequest) -> Any:
            return await start_application_impl(request.selection_id)

        @app.post("/daemon/application/stop")
        async def stop_application() -> dict[str, Any]:
            await self._controller.stop_application()
            return self._status_response()

        @app.post("/daemon/application/restart")
        async def restart_application() -> Any:
            if self._draining:
                return JSONResponse(status_code=409, content={"error": "runtime_draining"})
            self._starting_requests += 1
            try:
                await self._controller.restart_application()
            except ApplicationNotSelectedError as exc:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "application_not_selected",
                        "message": str(exc),
                    },
                )
            except SessionOccupiedError as exc:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "application_occupied",
                        "message": str(exc),
                    },
                )
            except ApplicationStartError as exc:
                return JSONResponse(
                    status_code=500,
                    content={
                        "error": "application_start_failed",
                        "message": str(exc),
                    },
                )
            finally:
                self._starting_requests -= 1
            return self._status_response()

        @app.post("/daemon/application/select")
        async def select_application(
            request: SelectApplicationRequest,
        ) -> Any:
            from watcherobot.runtime.registration import authorized_launch, consume_launch

            grant = None
            if request.local_registration is not None:
                try:
                    grant = consume_launch(request.local_registration, {
                        "application_dir": request.application_dir,
                        "launcher": request.launcher.model_dump(),
                    })
                except (OSError, ValueError):
                    return JSONResponse(status_code=403, content={"error": "invalid_local_registration"})
            token = authorized_launch.set(grant)
            try:
                prepared = await asyncio.to_thread(
                    self._controller.prepare_application_selection,
                    request.application_dir,
                    request.launcher.kind,
                    request.launcher.executable,
                )
                self._controller.commit_application_selection(prepared)
            except SessionOccupiedError as exc:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "application_occupied",
                        "message": str(exc),
                    },
                )
            except ApplicationManifestError as exc:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_application",
                        "message": str(exc),
                    },
                )
            except ApplicationLaunchError as exc:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": exc.code,
                        "message": str(exc),
                    },
                )
            finally:
                authorized_launch.reset(token)
            return self._status_response()

        @app.post("/daemon/application/unselect")
        async def unselect_application(request: UnselectApplicationRequest) -> Any:
            if self._draining:
                return JSONResponse(status_code=409, content={"error": "runtime_draining"})
            if self._starting_requests:
                return JSONResponse(status_code=409, content={"error": "application_occupied"})
            try:
                # No await between the idle check and mutation. Start/stop and
                # selection commits also execute on this control event loop.
                self._controller.unselect_application(request.application_id)
            except SessionOccupiedError as exc:
                return JSONResponse(status_code=409, content={
                    "error": "application_occupied", "message": str(exc),
                })
            except ApplicationSelectionChangedError as exc:
                return JSONResponse(status_code=409, content={
                    "error": "application_selection_changed", "message": str(exc),
                })
            return self._status_response()

        @app.post("/daemon/stop", status_code=202)
        async def stop_daemon() -> dict[str, bool]:
            self._shutting_down = True
            self._draining = True
            self._update_token = None
            self._controller.request_shutdown()
            return {"stopping": True}

        @app.post("/daemon/prepare-update")
        async def prepare_update() -> Any:
            # No await between admission closure and the state check: application
            # starts cannot interleave on the control event loop.
            if self._shutting_down:
                return JSONResponse(
                    status_code=409, content={"error": "runtime_draining"}
                )
            if self._update_token is not None:
                return JSONResponse(
                    status_code=409, content={"error": "update_in_progress"}
                )
            if self._draining:
                return JSONResponse(
                    status_code=409, content={"error": "runtime_draining"}
                )
            update_token = uuid.uuid4().hex
            self._draining = True
            application_state = self._controller.application_status().get("state")
            if self._starting_requests or application_state in (
                "starting",
                "running",
                "stopping",
            ):
                self._draining = False
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "application_occupied",
                        "message": "Stop the Application before updating Runtime",
                    },
                )
            self._update_token = update_token
            return {"prepared": True, "update_token": update_token}

        @app.post("/daemon/cancel-update")
        async def cancel_update(request: CancelUpdateRequest) -> Any:
            if self._shutting_down:
                return JSONResponse(
                    status_code=409, content={"error": "runtime_draining"}
                )
            if request.update_token != self._update_token:
                return JSONResponse(
                    status_code=409, content={"error": "update_token_mismatch"}
                )
            self._draining = False
            self._update_token = None
            return {"prepared": False}

        @app.get("/daemon/devices")
        async def get_devices() -> dict[str, Any]:
            return self._controller.device_status()

        @app.post("/daemon/devices/discover")
        async def discover_devices(
            request: DiscoverDevicesRequest | None = None,
        ) -> Any:
            try:
                device_ip = (
                    str(request.device_ip)
                    if request is not None and request.device_ip is not None
                    else None
                )
                timeout_seconds = (
                    request.timeout_ms / 1000.0
                    if request is not None and request.timeout_ms is not None
                    else 1.8
                )
                return await self._controller.discover_devices(
                    device_ip=device_ip,
                    timeout_seconds=timeout_seconds,
                )
            except PairingSessionError as exc:
                status_code = 503 if exc.code == "pairing_udp_unavailable" else 400
                return JSONResponse(
                    status_code=status_code,
                    content={"error": exc.code, "message": str(exc)},
                )

        @app.post("/daemon/devices/confirm", status_code=202)
        async def confirm_device(request: ConfirmDeviceRequest) -> Any:
            try:
                return await self._controller.confirm_device(
                    device_id=request.device_id,
                    device_ip=str(request.device_ip),
                    host_name=request.host_name,
                    target_mode=request.target_mode,
                )
            except PairingSessionError as exc:
                status_code = 409 if exc.code == "device_slot_occupied" else 400
                return JSONResponse(
                    status_code=status_code,
                    content={"error": exc.code, "message": str(exc)},
                )

        @app.post("/daemon/devices/confirm/cancel")
        async def cancel_confirm_device() -> Any:
            try:
                return await self._controller.cancel_confirm_device()
            except PairingSessionError as exc:
                return JSONResponse(
                    status_code=409,
                    content={"error": exc.code, "message": str(exc)},
                )

        @app.post("/daemon/devices/local-connect", status_code=202)
        async def connect_local_device(request: LocalDeviceConnectRequest) -> Any:
            try:
                return await self._controller.connect_local_device(
                    request.device_id,
                    device_ip=(
                        str(request.device_ip)
                        if request.device_ip is not None
                        else None
                    ),
                    host_name=request.host_name,
                    reconfirm_on_stale=request.reconfirm_on_stale,
                )
            except PairingSessionError as exc:
                status_code = (
                    404
                    if exc.code == "local_device_not_found"
                    else 409
                    if exc.code == "device_slot_occupied"
                    else 400
                )
                return JSONResponse(
                    status_code=status_code,
                    content={"error": exc.code, "message": str(exc)},
                )

        @app.post("/daemon/devices/local-disconnect")
        async def disconnect_local_device(
            request: LocalDeviceDisconnectRequest | None = None,
        ) -> Any:
            device_id = request.device_id if request is not None else None
            disconnected = await self._controller.disconnect_local_device(device_id)
            return {"disconnected": disconnected, **self._controller.device_status()}

        @app.post("/daemon/devices/local-forget")
        async def forget_local_device(request: LocalDeviceForgetRequest) -> Any:
            try:
                forgotten = await self._controller.forget_local_device(request.device_id)
            except PairingSessionError as exc:
                return JSONResponse(
                    status_code=400,
                    content={"error": exc.code, "message": str(exc)},
                )
            return {"forgotten": forgotten, **self._controller.device_status()}

        @app.post("/daemon/devices/pair", status_code=202)
        async def pair_device(
            request: PairDeviceRequest,
        ) -> Any:
            try:
                return await self._controller.pair_device(
                    request.pairing_code,
                    request.target_mode,
                    str(request.device_ip) if request.device_ip is not None else None,
                )
            except PairingSessionError as exc:
                status_code = (
                    409
                    if exc.code in {
                        "device_slot_occupied",
                        "invalid_state_transition",
                    }
                    else 400
                )
                return JSONResponse(
                    status_code=status_code,
                    content={
                        "error": exc.code,
                        "message": str(exc),
                    },
                )

        @app.post("/daemon/devices/pair/cancel")
        async def cancel_device_pairing() -> Any:
            try:
                return await self._controller.cancel_device_pairing()
            except PairingSessionError as exc:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": exc.code,
                        "message": str(exc),
                    },
                )

        @app.post("/daemon/devices/account-connect", status_code=202)
        async def connect_account_device(request: Request) -> JSONResponse:
            no_store = {"Cache-Control": "no-store"}
            if not _is_native_loopback(request, "account-device-link"):
                return JSONResponse(
                    status_code=403, content={"error": "native_loopback_required"}, headers=no_store,
                )
            try:
                payload = await _account_device_payload(request, {"device_id", "link_key"})
                link_key = payload["link_key"]
                if not is_account_link_key(link_key):
                    raise PairingSessionError("invalid_account_device")
                if "peer_ip" in payload:
                    if not is_account_peer_ip(payload["peer_ip"]):
                        raise PairingSessionError("invalid_account_device")
                    status = await self._controller.connect_account_device(
                        payload["device_id"], link_key, peer_ip=payload["peer_ip"],
                    )
                else:
                    status = await self._controller.connect_account_device(payload["device_id"], link_key)
            except PairingSessionError as exc:
                status_code = 409 if exc.code == "device_slot_occupied" else 400
                return JSONResponse(status_code=status_code, content={"error": exc.code}, headers=no_store)
            return JSONResponse(status_code=202, content=status, headers=no_store)

        @app.post("/daemon/devices/account-disconnect")
        async def disconnect_account_device(request: Request) -> JSONResponse:
            no_store = {"Cache-Control": "no-store"}
            if not _is_native_loopback(request, "account-device-link"):
                return JSONResponse(
                    status_code=403, content={"error": "native_loopback_required"}, headers=no_store,
                )
            try:
                payload = await _account_device_payload(request, {"device_id"})
                if "link_key" in payload:
                    if not is_account_link_key(payload["link_key"]):
                        raise PairingSessionError("invalid_account_device")
                    disconnected = await self._controller.disconnect_account_device(payload["device_id"], payload["link_key"])
                else:
                    disconnected = await self._controller.disconnect_account_device(payload["device_id"])
            except PairingSessionError as exc:
                return JSONResponse(status_code=400, content={"error": exc.code}, headers=no_store)
            return JSONResponse(
                content={"disconnected": disconnected, **self._controller.device_status()},
                headers=no_store,
            )

        @app.post("/daemon/devices/desktop-mcp-key", include_in_schema=False)
        async def desktop_mcp_key(request: Request) -> JSONResponse:
            no_store = {"Cache-Control": "no-store"}
            if not _is_native_loopback(request, "desktop-mcp"):
                return JSONResponse(
                    status_code=403, content={"error": "native_loopback_required"}, headers=no_store
                )
            key = self._controller.desktop_mcp_bridge_key()
            if key is None:
                return JSONResponse(
                    status_code=404, content={"error": "device_not_paired"}, headers=no_store
                )
            return JSONResponse(content={"key": key}, headers=no_store)

        @app.post("/daemon/devices/disconnect")
        async def disconnect_device() -> Any:
            disconnected = await self._controller.disconnect_device()
            if not disconnected:
                return JSONResponse(
                    status_code=404,
                    content={
                        "error": "device_not_connected",
                        "message": "璁惧杩炴帴涓嶅瓨鍦ㄦ垨宸叉柇寮€",
                    },
                )
            return {
                "disconnected": True,
                **self._controller.device_status(),
            }

        @app.get("/daemon/maintenance/ports")
        async def maintenance_ports() -> dict[str, Any]:
            ports = await asyncio.to_thread(self._controller.maintenance_ports)
            return {"ports": ports}

        @app.get("/daemon/maintenance/releases/{kind}")
        async def maintenance_releases(kind: str) -> Any:
            try:
                releases = await asyncio.to_thread(self._controller.maintenance_releases, kind)
                return {"releases": releases}
            except MaintenanceError as exc:
                return JSONResponse(status_code=400, content={"error": "release_unavailable", "message": str(exc)})

        @app.post("/daemon/maintenance/packages/validate")
        async def validate_maintenance_package(request: MaintenancePackageValidationRequest) -> Any:
            try:
                package = await asyncio.to_thread(
                    self._controller.validate_maintenance_package,
                    request.kind,
                    request.package_path,
                )
                return {"package": package}
            except MaintenanceError as exc:
                return JSONResponse(status_code=400, content={"error": "invalid_package", "message": str(exc)})

        @app.post("/daemon/maintenance/device-info")
        async def maintenance_device_info(request: MaintenanceDeviceInfoRequest) -> Any:
            try:
                device = await asyncio.to_thread(
                    self._controller.maintenance_device_info,
                    request.port,
                )
                return {"device": device}
            except MaintenanceError as exc:
                return JSONResponse(status_code=409, content={"error": "device_info_unavailable", "message": str(exc)})

        @app.post("/daemon/maintenance/firmware", status_code=202)
        async def install_firmware(request: MaintenanceInstallRequest) -> Any:
            return self._start_maintenance("firmware", request)

        @app.post("/daemon/maintenance/work", status_code=202)
        async def install_work(request: MaintenanceWorkRequest) -> Any:
            try:
                job = self._controller.start_maintenance_work(
                    request.composition,
                    request.package_path,
                    request.port,
                    transport=request.transport,
                )
            except MaintenanceError as exc:
                return JSONResponse(status_code=409, content={"error": "maintenance_unavailable", "message": str(exc)})
            return {"job": job}

        @app.post("/daemon/maintenance/works/list")
        async def maintenance_works(request: MaintenanceWorksQuery) -> Any:
            try:
                works = await asyncio.to_thread(
                    self._controller.maintenance_works,
                    transport=request.transport,
                    port=request.port,
                )
            except MaintenanceError as exc:
                return JSONResponse(status_code=409, content={"error": "work_library_unavailable", "message": str(exc)})
            return {"works": works}

        @app.post("/daemon/maintenance/works/read")
        async def read_maintenance_work(request: MaintenanceWorkReadRequest) -> Any:
            try:
                work = await asyncio.to_thread(
                    self._controller.read_maintenance_work,
                    transport=request.transport,
                    work_id=request.work_id,
                    port=request.port,
                )
            except MaintenanceError as exc:
                return JSONResponse(status_code=409, content={"error": "work_read_failed", "message": str(exc)})
            return {"work": work}

        @app.post("/daemon/maintenance/works/export")
        async def export_work(request: MaintenanceWorkExportRequest) -> Any:
            try:
                package = await asyncio.to_thread(
                    self._controller.export_maintenance_work,
                    request.composition,
                )
            except MaintenanceError as exc:
                return JSONResponse(status_code=400, content={"error": "invalid_work", "message": str(exc)})
            return {"package": package}

        @app.post("/daemon/maintenance/works/import")
        async def import_work(request: MaintenanceWorkPackageRequest) -> Any:
            try:
                work = await asyncio.to_thread(
                    self._controller.import_maintenance_work,
                    request.package_path,
                )
            except MaintenanceError as exc:
                return JSONResponse(status_code=400, content={"error": "invalid_work_package", "message": str(exc)})
            return {"work": work}

        @app.post("/daemon/maintenance/works/delete")
        async def delete_work(request: MaintenanceWorkDeleteRequest) -> Any:
            try:
                await asyncio.to_thread(
                    self._controller.delete_maintenance_work,
                    transport=request.transport,
                    work_id=request.work_id,
                    port=request.port,
                )
            except MaintenanceError as exc:
                return JSONResponse(status_code=409, content={"error": "work_delete_failed", "message": str(exc)})
            return {"deleted": True}

        @app.get("/daemon/maintenance/jobs/active")
        async def active_maintenance_job() -> dict[str, Any]:
            return {"job": self._controller.active_maintenance_job()}

        @app.get("/daemon/maintenance/jobs/{job_id}")
        async def maintenance_job(job_id: str) -> Any:
            try:
                return {"job": self._controller.maintenance_job(job_id)}
            except MaintenanceError as exc:
                return JSONResponse(status_code=404, content={"error": "maintenance_job_not_found", "message": str(exc)})

        return app

    def _start_maintenance(self, kind: str, request: MaintenanceInstallRequest) -> Any:
        try:
            job = self._controller.start_maintenance_job(
                kind,
                request.package_path,
                request.port,
                transport=request.transport,
                release_version=request.release_version,
                release_asset=request.release_asset,
            )
        except MaintenanceError as exc:
            return JSONResponse(status_code=409, content={"error": "maintenance_unavailable", "message": str(exc)})
        return {"job": job}

    def _status_response(self) -> dict[str, Any]:
        response: dict[str, Any] = {
            "application": self._controller.application_status(),
        }
        if self._runtime_metadata is not None:
            metadata = self._runtime_metadata()
            response["runtime"] = {
                **self._build_identity,
                "sdk_version": __version__,
                "draining": self._draining,
                "launch_id": os.environ.get("WATCHER_RUNTIME_LAUNCH_ID", ""),
                "application_protocol": 1,
                "management_protocol": 1,
                "executable": sys.executable,
                "source": "bundle" if getattr(sys, "frozen", False) else "python",
                "instance_group": metadata["instance_group"],
                "instance_id": metadata["instance_id"],
                "external_url": metadata["external_url"],
                "pid": metadata["pid"],
                "started_at": metadata["started_at"],
            }
        return response


class DaemonControlServer:
    """Host the Daemon control API on its own local HTTP endpoint."""

    STARTUP_TIMEOUT_SECONDS = 5.0

    def __init__(
        self,
        *,
        controller: ApplicationController,
        host: str = "127.0.0.1",
        port: int = 8767,
        runtime_metadata: Callable[[], RuntimeDiscoveryMetadata] | None = None,
    ) -> None:
        self._host = host
        self._requested_port = port
        self._bound_port: int | None = None
        self._api = DaemonControlAPI(
            controller=controller,
            runtime_metadata=runtime_metadata,
        )
        self._server: uvicorn.Server | None = None
        self._server_task: asyncio.Task[None] | None = None

    @property
    def base_url(self) -> str:
        if self._bound_port is None:
            raise RuntimeError("Daemon control server is not running")
        return f"http://{self._host}:{self._bound_port}"

    async def start(self) -> None:
        if self._server_task is not None:
            return
        config = uvicorn.Config(
            app=self._api.create_app(),
            host=self._host,
            port=self._requested_port,
            loop="asyncio",
            http="h11",
            ws="none",
            lifespan="off",
            access_log=False,
            log_level="warning",
            log_config=None,
        )
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None  # type: ignore[attr-defined]
        self._server = server
        self._server_task = asyncio.create_task(
            self._run_server(server),
            name="daemon-control-rest",
        )
        try:
            await self._wait_until_started()
        except BaseException:
            await self.stop()
            raise

    async def _run_server(self, server: uvicorn.Server) -> None:
        try:
            await server.serve()
        except SystemExit as exc:
            if self._requested_port > 0 and not server.started:
                conflict = diagnose_port_conflict(
                    self._requested_port,
                    protocol="tcp",
                    service="control_rest",
                )
                raise RuntimePortConflictError(conflict) from exc
            raise RuntimeError(f"Daemon control server exited ({exc})") from exc

    async def stop(self) -> None:
        server = self._server
        server_task = self._server_task
        self._server = None
        self._server_task = None
        self._bound_port = None
        if server is not None:
            server.should_exit = True
        if server_task is not None:
            with suppress(asyncio.CancelledError):
                if server_task.done():
                    with suppress(BaseException):
                        server_task.exception()
                else:
                    await server_task

    async def _wait_until_started(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.STARTUP_TIMEOUT_SECONDS
        while loop.time() < deadline:
            server = self._server
            server_task = self._server_task
            if server is None or server_task is None:
                raise RuntimeError("Daemon control server stopped during startup")
            if server.started:
                sockets = [
                    sock
                    for listener in server.servers
                    for sock in (listener.sockets or [])
                ]
                if not sockets:
                    raise RuntimeError("Daemon control server has no listening socket")
                self._bound_port = int(sockets[0].getsockname()[1])
                return
            if server_task.done():
                exception = server_task.exception()
                if exception is not None:
                    if isinstance(exception, SystemExit) and self._requested_port > 0:
                        conflict = diagnose_port_conflict(
                            self._requested_port,
                            protocol="tcp",
                            service="control_rest",
                        )
                        raise RuntimePortConflictError(conflict) from exception
                    if classify_port_bind_error(exception) is not None and self._requested_port > 0:
                        conflict = diagnose_port_conflict(
                            self._requested_port,
                            protocol="tcp",
                            service="control_rest",
                            exc=exception,
                        )
                        raise RuntimePortConflictError(conflict) from exception
                    raise exception
                raise RuntimeError("Daemon control server stopped during startup")
            await asyncio.sleep(0.01)
        raise TimeoutError("Daemon control server startup timed out")
