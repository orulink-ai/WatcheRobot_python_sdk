"""Strict watcher-lan-pairing wire contract.

This module intentionally has no socket or lifecycle dependencies.  UDP and
WebSocket owners validate untrusted payloads here before changing runtime
state.

Version matrix (see workspace docs/lan-fast-reconnect-protocol-design.md):

- The four legacy ``pair.*`` datagrams are frozen at ``version="1.0"``.
- ``link.reunite.request``/``link.reunite.accept`` (fast reconnect) always use
  ``version="1.1"``.
- Hardware hello accepts ``pairing_version`` of either generation because the
  reported value mirrors whichever exchange established the current session.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from typing import Any, Literal, Mapping, TypeGuard


LAN_PAIRING_PROTOCOL = "watcher-lan-pairing"
LAN_PAIRING_VERSION = "1.0"
LAN_PAIRING_REUNITE_VERSION = "1.1"
LAN_PAIRING_CONFIRM_VERSION = "1.2"
LAN_PAIRING_HELLO_VERSIONS = frozenset(
    {LAN_PAIRING_VERSION, LAN_PAIRING_REUNITE_VERSION, LAN_PAIRING_CONFIRM_VERSION}
)
LAN_PAIRING_TARGET_MODE_DESKTOP_LINK = "desktop_link"
LAN_PAIRING_TARGET_MODE_PYTHON_SDK = "python_sdk"
LAN_PAIRING_TARGET_MODES = frozenset(
    {
        LAN_PAIRING_TARGET_MODE_DESKTOP_LINK,
        LAN_PAIRING_TARGET_MODE_PYTHON_SDK,
    }
)
MAX_UDP_PAYLOAD_BYTES = 2048
MAX_HELLO_PAYLOAD_BYTES = 4096
_BINDING_SECRET_KDF_INFO = b"watcher-link-binding-v1"
_REUNITE_MAC_PREFIX = "watcher-link-reunite-v1"
_CONFIRM_TRANSCRIPT_PREFIX = "watcher-confirm-v1"
_DESKTOP_MCP_KEY_LABEL = b"watcher-desktop-mcp-key-v1"
_CONFIRM_REJECT_REASONS = frozenset(
    {"user_rejected", "confirm_timeout", "device_busy", "modal_blocked"}
)
_DISCOVER_AVAILABILITIES = frozenset({"ready", "busy"})
MAX_HOST_NAME_CHARS = 32
DEFAULT_HOST_NAME = "Watcher Desktop"

_LOWER_HEX_32 = re.compile(r"^[0-9a-f]{32}$")
_LOWER_HEX_64 = re.compile(r"^[0-9a-f]{64}$")
ACCOUNT_DEVICE_ID_PATTERN = re.compile(r"WR(?:-[0-9A-F]{4}){4}")
_ACCOUNT_REUNITE_FIELDS = frozenset({"device_id", "daemon_ip", "request_mac"})
_PAIRING_CODE = re.compile(r"^[0-9]{6}$")
_COMMON_UDP_FIELDS = frozenset(
    {
        "type",
        "protocol",
        "version",
        "request_id",
        "daemon_instance_id",
    }
)
_LEGACY_UDP_TYPES = ("pair.request", "pair.accept", "pair.busy", "pair.cancel")
_UDP_FIELDS = {
    "pair.request": _COMMON_UDP_FIELDS
    | {"pairing_code", "target_mode", "websocket_port"},
    "pair.accept": _COMMON_UDP_FIELDS | {"target_mode", "session_token"},
    "pair.busy": _COMMON_UDP_FIELDS | {"reason"},
    "pair.cancel": _COMMON_UDP_FIELDS | {"session_token"},
    "link.reunite.request": _COMMON_UDP_FIELDS
    | {"nonce", "target_mode", "websocket_port"},
    "link.reunite.accept": _COMMON_UDP_FIELDS
    | {"nonce", "target_mode", "response_mac", "session_token"},
    "pair.confirm.request": _COMMON_UDP_FIELDS
    | {"device_id", "target_mode", "websocket_port", "host_name", "client_public_key"},
    "pair.confirm.pending": _COMMON_UDP_FIELDS | {"device_id", "expires_in_ms"},
    "pair.confirm.accept": _COMMON_UDP_FIELDS
    | {"device_id", "target_mode", "device_public_key", "confirm_mac"},
    "pair.confirm.reject": _COMMON_UDP_FIELDS | {"device_id", "reason"},
    "pair.confirm.cancel": _COMMON_UDP_FIELDS | {"device_id"},
}
# Legacy datagrams stay frozen on 1.0; reunite datagrams always speak 1.1;
# discovery and ECDH on-device confirmation speak 1.2.
_UDP_TYPE_VERSIONS: dict[str, str] = {
    message_type: LAN_PAIRING_VERSION for message_type in _LEGACY_UDP_TYPES
}
_UDP_TYPE_VERSIONS.update(
    {
        "link.reunite.request": LAN_PAIRING_REUNITE_VERSION,
        "link.reunite.accept": LAN_PAIRING_REUNITE_VERSION,
        "pair.confirm.request": LAN_PAIRING_CONFIRM_VERSION,
        "pair.confirm.pending": LAN_PAIRING_CONFIRM_VERSION,
        "pair.confirm.accept": LAN_PAIRING_CONFIRM_VERSION,
        "pair.confirm.reject": LAN_PAIRING_CONFIRM_VERSION,
        "pair.confirm.cancel": LAN_PAIRING_CONFIRM_VERSION,
    }
)
_HELLO_FIELDS = frozenset({"type", "code", "data"})
_HELLO_DATA_FIELDS = frozenset(
    {
        "role",
        "pairing_protocol",
        "pairing_version",
        "pair_request_id",
        "daemon_instance_id",
        "session_token",
        "mode",
    }
)
_SESSION_END_FIELDS = frozenset({"type", "code", "data"})
_SESSION_END_DATA_FIELDS = frozenset({"pair_request_id", "reason"})
_DEVICE_MODE_FIELDS = frozenset({"type", "code", "data"})
_DEVICE_MODE_DATA_FIELDS = frozenset({"firmware_mode"})
SUPPORTED_FIRMWARE_MODES = frozenset({"ai-chat", "desktop-link"})
_SENSITIVE_FIELDS = frozenset({"pairing_code", "session_token"})


@dataclass(frozen=True)
class LinkReuniteAvailable:
    daemon_instance_id: str
    target_mode: str


class PairingProtocolError(ValueError):
    """Raised when an untrusted pairing payload violates the fixed contract."""


@dataclass(frozen=True)
class PairRequest:
    request_id: str
    daemon_instance_id: str
    pairing_code: str
    target_mode: str
    websocket_port: int


@dataclass(frozen=True)
class PairAccept:
    request_id: str
    daemon_instance_id: str
    target_mode: str
    session_token: str


@dataclass(frozen=True)
class PairBusy:
    request_id: str
    daemon_instance_id: str
    reason: str


@dataclass(frozen=True)
class PairCancel:
    request_id: str
    daemon_instance_id: str
    session_token: str


@dataclass(frozen=True)
class LinkReuniteRequest:
    """Daemon broadcast asking a remembered device to reconnect without a code."""

    request_id: str
    daemon_instance_id: str
    nonce: str
    target_mode: str
    websocket_port: int
    device_id: str | None = None
    daemon_ip: str | None = None
    request_mac: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class LinkReuniteAccept:
    """Device reply proving knowledge of the long-term binding secret."""

    request_id: str
    daemon_instance_id: str
    nonce: str
    target_mode: str
    response_mac: str
    session_token: str


@dataclass(frozen=True)
class DiscoverRequest:
    """Stateless LAN probe requesting public Watcher identities."""

    scan_id: str
    daemon_instance_id: str


@dataclass(frozen=True)
class DiscoverResponse:
    """Unauthenticated public presence reply from a LAN Watcher device."""

    scan_id: str
    device_id: str
    firmware_mode: str
    availability: str
    confirm_supported: bool


@dataclass(frozen=True)
class PairConfirmRequest:
    """Directed request asking the robot to display an on-screen wheel confirm."""

    request_id: str
    daemon_instance_id: str
    device_id: str
    target_mode: str
    websocket_port: int
    host_name: str
    client_public_key: str


@dataclass(frozen=True)
class PairConfirmPending:
    """Device acknowledgement that the on-screen confirmation modal is open."""

    request_id: str
    daemon_instance_id: str
    device_id: str
    expires_in_ms: int


@dataclass(frozen=True)
class PairConfirmAccept:
    """Device approval carrying its ephemeral X25519 key and transcript MAC."""

    request_id: str
    daemon_instance_id: str
    device_id: str
    target_mode: str
    device_public_key: str
    confirm_mac: str


@dataclass(frozen=True)
class PairConfirmReject:
    """Device refusal or timeout while handling an on-screen confirmation."""

    request_id: str
    daemon_instance_id: str
    device_id: str
    reason: str


@dataclass(frozen=True)
class PairConfirmCancel:
    """Daemon notice dismissing an open confirmation modal on the robot."""

    request_id: str
    daemon_instance_id: str
    device_id: str


@dataclass(frozen=True)
class HardwareHello:
    pair_request_id: str
    daemon_instance_id: str
    session_token: str
    mode: str


@dataclass(frozen=True)
class DeviceSessionEnd:
    pair_request_id: str
    reason: str


UdpMessage = (
    PairRequest
    | PairAccept
    | PairBusy
    | PairCancel
    | LinkReuniteRequest
    | LinkReuniteAccept
    | DiscoverRequest
    | DiscoverResponse
    | PairConfirmRequest
    | PairConfirmPending
    | PairConfirmAccept
    | PairConfirmReject
    | PairConfirmCancel
)
RawPayload = Mapping[str, object] | str | bytes


def _decode_object(payload: RawPayload, *, max_bytes: int) -> dict[str, object]:
    if isinstance(payload, bytes):
        if len(payload) > max_bytes:
            raise PairingProtocolError("payload exceeds maximum length")
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PairingProtocolError("payload must be UTF-8") from exc
    if isinstance(payload, str):
        if len(payload.encode("utf-8")) > max_bytes:
            raise PairingProtocolError("payload exceeds maximum length")
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise PairingProtocolError("payload must be valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise PairingProtocolError("payload must be a JSON object")
    return dict(payload)


def _require_exact_fields(
    payload: Mapping[str, object],
    expected: frozenset[str] | set[str],
) -> None:
    actual = set(payload)
    unknown = sorted(actual - expected)
    missing = sorted(expected - actual)
    if unknown:
        raise PairingProtocolError(f"unknown fields: {', '.join(unknown)}")
    if missing:
        raise PairingProtocolError(f"missing fields: {', '.join(missing)}")


def _require_string(payload: Mapping[str, object], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str):
        raise PairingProtocolError(f"{field} must be a string")
    return value


def _require_literal(
    payload: Mapping[str, object],
    field: str,
    expected: str,
) -> str:
    value = _require_string(payload, field)
    if value != expected:
        raise PairingProtocolError(f"{field} must be {expected}")
    return value


def _require_target_mode(payload: Mapping[str, object], field: str) -> str:
    value = _require_string(payload, field)
    if value not in LAN_PAIRING_TARGET_MODES:
        raise PairingProtocolError(f"{field} is unsupported: {value}")
    return value


def _require_lower_hex(
    payload: Mapping[str, object],
    field: str,
    pattern: re.Pattern[str],
) -> str:
    value = _require_string(payload, field)
    if pattern.fullmatch(value) is None:
        raise PairingProtocolError(f"{field} has invalid format")
    return value


def _validate_udp_common(
    payload: Mapping[str, object],
    *,
    version: str,
) -> tuple[str, str]:
    _require_literal(payload, "protocol", LAN_PAIRING_PROTOCOL)
    _require_literal(payload, "version", version)
    request_id = _require_lower_hex(payload, "request_id", _LOWER_HEX_32)
    daemon_instance_id = _require_lower_hex(
        payload,
        "daemon_instance_id",
        _LOWER_HEX_32,
    )
    return request_id, daemon_instance_id


def _require_websocket_port(payload: Mapping[str, object]) -> int:
    websocket_port = payload.get("websocket_port")
    if type(websocket_port) is not int or not 1 <= websocket_port <= 65535:
        raise PairingProtocolError("websocket_port must be within 1..65535")
    return websocket_port


def _require_device_id(payload: Mapping[str, object]) -> str:
    device_id = _require_string(payload, "device_id")
    if ACCOUNT_DEVICE_ID_PATTERN.fullmatch(device_id) is None:
        raise PairingProtocolError("device_id has invalid format")
    return device_id


def sanitize_host_name(value: str | None) -> str:
    """Clean a computer name for safe display on the robot circular screen."""

    if not isinstance(value, str):
        return DEFAULT_HOST_NAME
    cleaned = "".join(ch for ch in value if ch.isprintable() and ch not in "\r\n\t").strip()
    if not cleaned:
        return DEFAULT_HOST_NAME
    return cleaned[:MAX_HOST_NAME_CHARS]


def parse_udp_message(payload: RawPayload) -> UdpMessage | LinkReuniteAvailable:
    """Parse one strict UDP pairing message without changing runtime state."""

    message = _decode_object(payload, max_bytes=MAX_UDP_PAYLOAD_BYTES)
    message_type = _require_string(message, "type")
    if message_type == "link.reunite.available":
        _require_exact_fields(message, frozenset({
            "type", "protocol", "version", "daemon_instance_id", "target_mode",
        }))
        _require_literal(message, "protocol", LAN_PAIRING_PROTOCOL)
        _require_literal(message, "version", LAN_PAIRING_REUNITE_VERSION)
        return LinkReuniteAvailable(
            daemon_instance_id=_require_lower_hex(message, "daemon_instance_id", _LOWER_HEX_32),
            target_mode=_require_target_mode(message, "target_mode"),
        )
    if message_type == "discover.request":
        _require_exact_fields(message, frozenset({
            "type", "protocol", "version", "scan_id", "daemon_instance_id",
        }))
        _require_literal(message, "protocol", LAN_PAIRING_PROTOCOL)
        _require_literal(message, "version", LAN_PAIRING_CONFIRM_VERSION)
        return DiscoverRequest(
            scan_id=_require_lower_hex(message, "scan_id", _LOWER_HEX_32),
            daemon_instance_id=_require_lower_hex(message, "daemon_instance_id", _LOWER_HEX_32),
        )
    if message_type == "discover.response":
        _require_exact_fields(message, frozenset({
            "type", "protocol", "version", "scan_id", "device_id",
            "firmware_mode", "availability", "confirm_supported",
        }))
        _require_literal(message, "protocol", LAN_PAIRING_PROTOCOL)
        _require_literal(message, "version", LAN_PAIRING_CONFIRM_VERSION)
        firmware_mode = _require_string(message, "firmware_mode")
        if firmware_mode not in SUPPORTED_FIRMWARE_MODES:
            raise PairingProtocolError(f"firmware_mode is unsupported: {firmware_mode}")
        availability = _require_string(message, "availability")
        if availability not in _DISCOVER_AVAILABILITIES:
            raise PairingProtocolError(f"availability is unsupported: {availability}")
        confirm_supported = message.get("confirm_supported")
        if type(confirm_supported) is not bool:
            raise PairingProtocolError("confirm_supported must be a boolean")
        return DiscoverResponse(
            scan_id=_require_lower_hex(message, "scan_id", _LOWER_HEX_32),
            device_id=_require_device_id(message),
            firmware_mode=firmware_mode,
            availability=availability,
            confirm_supported=confirm_supported,
        )
    expected_fields = _UDP_FIELDS.get(message_type)
    if expected_fields is None:
        raise PairingProtocolError(f"type is unsupported: {message_type}")
    account_reunite = message_type == "link.reunite.request" and bool(
        _ACCOUNT_REUNITE_FIELDS.intersection(message)
    )
    if account_reunite:
        expected_fields |= _ACCOUNT_REUNITE_FIELDS
    _require_exact_fields(message, expected_fields)
    request_id, daemon_instance_id = _validate_udp_common(
        message,
        version=_UDP_TYPE_VERSIONS[message_type],
    )

    if message_type == "pair.request":
        pairing_code = _require_string(message, "pairing_code")
        if _PAIRING_CODE.fullmatch(pairing_code) is None:
            raise PairingProtocolError("pairing_code must contain six digits")
        target_mode = _require_target_mode(message, "target_mode")
        return PairRequest(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            pairing_code=pairing_code,
            target_mode=target_mode,
            websocket_port=_require_websocket_port(message),
        )

    if message_type == "pair.accept":
        return PairAccept(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            target_mode=_require_target_mode(message, "target_mode"),
            session_token=_require_lower_hex(
                message,
                "session_token",
                _LOWER_HEX_64,
            ),
        )

    if message_type == "pair.busy":
        return PairBusy(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            reason=_require_literal(
                message,
                "reason",
                "device_session_active",
            ),
        )

    if message_type == "pair.cancel":
        return PairCancel(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            session_token=_require_lower_hex(
                message,
                "session_token",
                _LOWER_HEX_64,
            ),
        )

    if message_type == "link.reunite.request":
        target_mode = _require_target_mode(message, "target_mode")
        device_id = None
        daemon_ip = None
        request_mac = None
        if account_reunite:
            device_id = _require_string(message, "device_id")
            if ACCOUNT_DEVICE_ID_PATTERN.fullmatch(device_id) is None:
                raise PairingProtocolError("device_id has invalid format")
            if target_mode != LAN_PAIRING_TARGET_MODE_DESKTOP_LINK:
                raise PairingProtocolError("account reunite requires desktop_link")
            daemon_ip = _require_string(message, "daemon_ip")
            try:
                if str(IPv4Address(daemon_ip)) != daemon_ip:
                    raise ValueError
            except ValueError:
                raise PairingProtocolError("daemon_ip must be a canonical IPv4 address") from None
            request_mac = _require_lower_hex(message, "request_mac", _LOWER_HEX_64)
        return LinkReuniteRequest(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            nonce=_require_lower_hex(message, "nonce", _LOWER_HEX_32),
            target_mode=target_mode,
            websocket_port=_require_websocket_port(message),
            device_id=device_id,
            daemon_ip=daemon_ip,
            request_mac=request_mac,
        )

    if message_type == "link.reunite.accept":
        return LinkReuniteAccept(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            nonce=_require_lower_hex(message, "nonce", _LOWER_HEX_32),
            target_mode=_require_target_mode(message, "target_mode"),
            response_mac=_require_lower_hex(message, "response_mac", _LOWER_HEX_64),
            session_token=_require_lower_hex(
                message,
                "session_token",
                _LOWER_HEX_64,
            ),
        )

    if message_type == "pair.confirm.request":
        host_name = _require_string(message, "host_name")
        if (
            not host_name
            or len(host_name) > MAX_HOST_NAME_CHARS
            or any(not ch.isprintable() or ch in "\r\n\t" for ch in host_name)
        ):
            raise PairingProtocolError("host_name has invalid format")
        return PairConfirmRequest(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            device_id=_require_device_id(message),
            target_mode=_require_target_mode(message, "target_mode"),
            websocket_port=_require_websocket_port(message),
            host_name=host_name,
            client_public_key=_require_lower_hex(message, "client_public_key", _LOWER_HEX_64),
        )

    if message_type == "pair.confirm.pending":
        expires_in_ms = message.get("expires_in_ms")
        if type(expires_in_ms) is not int or not 1000 <= expires_in_ms <= 60000:
            raise PairingProtocolError("expires_in_ms must be within 1000..60000")
        return PairConfirmPending(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            device_id=_require_device_id(message),
            expires_in_ms=expires_in_ms,
        )

    if message_type == "pair.confirm.accept":
        return PairConfirmAccept(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            device_id=_require_device_id(message),
            target_mode=_require_target_mode(message, "target_mode"),
            device_public_key=_require_lower_hex(message, "device_public_key", _LOWER_HEX_64),
            confirm_mac=_require_lower_hex(message, "confirm_mac", _LOWER_HEX_64),
        )

    if message_type == "pair.confirm.reject":
        reason = _require_string(message, "reason")
        if reason not in _CONFIRM_REJECT_REASONS:
            raise PairingProtocolError(f"reason is unsupported: {reason}")
        return PairConfirmReject(
            request_id=request_id,
            daemon_instance_id=daemon_instance_id,
            device_id=_require_device_id(message),
            reason=reason,
        )

    return PairConfirmCancel(
        request_id=request_id,
        daemon_instance_id=daemon_instance_id,
        device_id=_require_device_id(message),
    )


def parse_hardware_hello(payload: RawPayload) -> HardwareHello:
    """Parse a hardware hello carrying only the in-memory pairing session."""

    message = _decode_object(payload, max_bytes=MAX_HELLO_PAYLOAD_BYTES)
    _require_exact_fields(message, _HELLO_FIELDS)
    _require_literal(message, "type", "sys.client.hello")
    if type(message.get("code")) is not int or message["code"] != 0:
        raise PairingProtocolError("code must be integer zero")

    data = message.get("data")
    if not isinstance(data, Mapping):
        raise PairingProtocolError("data must be a JSON object")
    data = dict(data)
    _require_exact_fields(data, _HELLO_DATA_FIELDS)
    _require_literal(data, "role", "hardware")
    _require_literal(data, "pairing_protocol", LAN_PAIRING_PROTOCOL)
    pairing_version = _require_string(data, "pairing_version")
    if pairing_version not in LAN_PAIRING_HELLO_VERSIONS:
        raise PairingProtocolError(
            f"pairing_version is unsupported: {pairing_version}"
        )

    return HardwareHello(
        pair_request_id=_require_lower_hex(
            data,
            "pair_request_id",
            _LOWER_HEX_32,
        ),
        daemon_instance_id=_require_lower_hex(
            data,
            "daemon_instance_id",
            _LOWER_HEX_32,
        ),
        session_token=_require_lower_hex(
            data,
            "session_token",
            _LOWER_HEX_64,
        ),
        mode=_require_target_mode(data, "mode"),
    )


def parse_device_session_end(payload: RawPayload) -> DeviceSessionEnd:
    """Parse the hardware's explicit normal session termination."""

    message = _decode_object(payload, max_bytes=MAX_HELLO_PAYLOAD_BYTES)
    _require_exact_fields(message, _SESSION_END_FIELDS)
    _require_literal(message, "type", "sys.device.session.end")
    if type(message.get("code")) is not int or message["code"] != 0:
        raise PairingProtocolError("code must be integer zero")

    data = message.get("data")
    if not isinstance(data, Mapping):
        raise PairingProtocolError("data must be a JSON object")
    data = dict(data)
    _require_exact_fields(data, _SESSION_END_DATA_FIELDS)
    return DeviceSessionEnd(
        pair_request_id=_require_lower_hex(
            data,
            "pair_request_id",
            _LOWER_HEX_32,
        ),
        reason=_require_literal(data, "reason", "mode_exit"),
    )


def parse_device_mode(payload: RawPayload) -> str:
    """Parse a post-hello hardware firmware_mode identity notification."""

    message = _decode_object(payload, max_bytes=MAX_HELLO_PAYLOAD_BYTES)
    _require_exact_fields(message, _DEVICE_MODE_FIELDS)
    _require_literal(message, "type", "sys.device.mode")
    if type(message.get("code")) is not int or message["code"] != 0:
        raise PairingProtocolError("code must be integer zero")

    data = message.get("data")
    if not isinstance(data, Mapping):
        raise PairingProtocolError("data must be a JSON object")
    data = dict(data)
    _require_exact_fields(data, _DEVICE_MODE_DATA_FIELDS)
    firmware_mode = _require_string(data, "firmware_mode")
    if firmware_mode not in SUPPORTED_FIRMWARE_MODES:
        raise PairingProtocolError(f"firmware_mode is unsupported: {firmware_mode}")
    return firmware_mode


def redact_sensitive_fields(value: Any) -> Any:
    """Return a detached copy safe for diagnostics and structured logs."""

    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        for field, child in value.items():
            if field == "pairing_code":
                redacted[field] = "[redacted]"
            elif field == "session_token" and isinstance(child, str):
                redacted[field] = f"[redacted:{child[-4:]}]"
            else:
                redacted[field] = redact_sensitive_fields(child)
        return redacted
    if isinstance(value, list):
        return [redact_sensitive_fields(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_sensitive_fields(item) for item in value)
    return value


def encode_udp_message(message: UdpMessage) -> bytes:
    """Serialize an already validated UDP message into one compact datagram."""

    if isinstance(message, DiscoverRequest):
        payload: dict[str, object] = {
            "type": "discover.request",
            "protocol": LAN_PAIRING_PROTOCOL,
            "version": LAN_PAIRING_CONFIRM_VERSION,
            "scan_id": message.scan_id,
            "daemon_instance_id": message.daemon_instance_id,
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if isinstance(message, DiscoverResponse):
        payload = {
            "type": "discover.response",
            "protocol": LAN_PAIRING_PROTOCOL,
            "version": LAN_PAIRING_CONFIRM_VERSION,
            "scan_id": message.scan_id,
            "device_id": message.device_id,
            "firmware_mode": message.firmware_mode,
            "availability": message.availability,
            "confirm_supported": message.confirm_supported,
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    common = {
        "protocol": LAN_PAIRING_PROTOCOL,
        "version": LAN_PAIRING_VERSION,
        "request_id": message.request_id,
        "daemon_instance_id": message.daemon_instance_id,
    }
    if isinstance(message, PairRequest):
        payload = {
            "type": "pair.request",
            **common,
            "pairing_code": message.pairing_code,
            "target_mode": message.target_mode,
            "websocket_port": message.websocket_port,
        }
    elif isinstance(message, PairAccept):
        payload = {
            "type": "pair.accept",
            **common,
            "target_mode": message.target_mode,
            "session_token": message.session_token,
        }
    elif isinstance(message, PairBusy):
        payload = {
            "type": "pair.busy",
            **common,
            "reason": message.reason,
        }
    elif isinstance(message, PairCancel):
        payload = {
            "type": "pair.cancel",
            **common,
            "session_token": message.session_token,
        }
    elif isinstance(message, LinkReuniteRequest):
        payload = {
            "type": "link.reunite.request",
            **common,
            "version": LAN_PAIRING_REUNITE_VERSION,
            "nonce": message.nonce,
            "target_mode": message.target_mode,
            "websocket_port": message.websocket_port,
        }
        if any(value is not None for value in (message.device_id, message.daemon_ip, message.request_mac)):
            payload.update(
                device_id=message.device_id,
                daemon_ip=message.daemon_ip,
                request_mac=message.request_mac,
            )
    elif isinstance(message, LinkReuniteAccept):
        payload = {
            "type": "link.reunite.accept",
            **common,
            "version": LAN_PAIRING_REUNITE_VERSION,
            "nonce": message.nonce,
            "target_mode": message.target_mode,
            "response_mac": message.response_mac,
            "session_token": message.session_token,
        }
    elif isinstance(message, PairConfirmRequest):
        payload = {
            "type": "pair.confirm.request",
            **common,
            "version": LAN_PAIRING_CONFIRM_VERSION,
            "device_id": message.device_id,
            "target_mode": message.target_mode,
            "websocket_port": message.websocket_port,
            "host_name": message.host_name,
            "client_public_key": message.client_public_key,
        }
    elif isinstance(message, PairConfirmPending):
        payload = {
            "type": "pair.confirm.pending",
            **common,
            "version": LAN_PAIRING_CONFIRM_VERSION,
            "device_id": message.device_id,
            "expires_in_ms": message.expires_in_ms,
        }
    elif isinstance(message, PairConfirmAccept):
        payload = {
            "type": "pair.confirm.accept",
            **common,
            "version": LAN_PAIRING_CONFIRM_VERSION,
            "device_id": message.device_id,
            "target_mode": message.target_mode,
            "device_public_key": message.device_public_key,
            "confirm_mac": message.confirm_mac,
        }
    elif isinstance(message, PairConfirmReject):
        payload = {
            "type": "pair.confirm.reject",
            **common,
            "version": LAN_PAIRING_CONFIRM_VERSION,
            "device_id": message.device_id,
            "reason": message.reason,
        }
    elif isinstance(message, PairConfirmCancel):
        payload = {
            "type": "pair.confirm.cancel",
            **common,
            "version": LAN_PAIRING_CONFIRM_VERSION,
            "device_id": message.device_id,
        }
    else:
        raise TypeError(f"unsupported UDP pairing message: {type(message)!r}")
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def derive_binding_secret(session_token: str) -> str:
    """Derive the long-term reconnect secret from a manual pairing token.

    Mirrors ``binding_secret`` in the watcher-lan-pairing/1.1 fast reconnect
    design; both ends must compute the identical value from the session token
    that was established by manual pairing (never by a reunite exchange).
    """

    return hmac.new(
        session_token.encode("ascii"),
        _BINDING_SECRET_KDF_INFO,
        hashlib.sha256,
    ).hexdigest()


def reunite_response_mac(
    binding_secret: str,
    *,
    request_id: str,
    nonce: str,
    daemon_instance_id: str,
    target_mode: str,
) -> str:
    """Compute the constant/link-agnostic MAC answering one reunite challenge."""

    message = "|".join(
        (
            _REUNITE_MAC_PREFIX,
            request_id,
            nonce,
            daemon_instance_id,
            target_mode,
        )
    )
    return hmac.new(
        binding_secret.encode("ascii"),
        message.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def account_reunite_mac(
    link_key: str,
    request: LinkReuniteRequest,
    *,
    purpose: Literal["account-request", "account-accept", "account-session"],
) -> str:
    """Sign the account discovery fields with a distinct domain for each handshake step."""

    assert request.device_id is not None and request.daemon_ip is not None
    message = "|".join((
        purpose,
        request.request_id,
        request.nonce,
        request.daemon_instance_id,
        request.target_mode,
        str(request.websocket_port),
        request.device_id,
        request.daemon_ip,
    ))
    return hmac.digest(bytes.fromhex(link_key), message.encode("ascii"), "sha256").hex()


def is_account_link_key(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _LOWER_HEX_64.fullmatch(value) is not None


def derive_confirm_secrets(
    *,
    shared_secret: bytes,
    request_id: str,
    daemon_instance_id: str,
    device_id: str,
    target_mode: str,
    websocket_port: int,
    client_public_key: str,
    device_public_key: str,
) -> tuple[str, str, str]:
    """Derive ``(session_token, binding_secret, confirm_mac)`` from X25519 ECDH."""

    if len(shared_secret) != 32:
        raise PairingProtocolError("shared_secret must be 32 bytes")
    transcript = "|".join(
        (
            _CONFIRM_TRANSCRIPT_PREFIX,
            request_id,
            daemon_instance_id,
            device_id,
            target_mode,
            str(websocket_port),
            client_public_key,
            device_public_key,
        )
    )
    session_token = hmac.digest(
        shared_secret, f"session|{transcript}".encode("ascii"), "sha256"
    ).hex()
    binding_secret = hmac.digest(
        shared_secret, f"binding|{transcript}".encode("ascii"), "sha256"
    ).hex()
    confirm_mac = hmac.digest(
        shared_secret, f"accept|{transcript}".encode("ascii"), "sha256"
    ).hex()
    return session_token, binding_secret, confirm_mac


def derive_desktop_mcp_key(binding_secret: str) -> str:
    """Derive the LAN Desktop MCP TLS/auth key from a local binding secret."""

    return hmac.digest(
        bytes.fromhex(binding_secret), _DESKTOP_MCP_KEY_LABEL, "sha256"
    ).hex()


def build_hardware_hello_ack() -> dict[str, object]:
    return {
        "type": "sys.ack",
        "code": 0,
        "data": {
            "type": "sys.client.hello",
            "role": "hardware",
            "session_state": "connected",
            "negotiated": {
                "audio_uplink": {
                    "codec": "opus",
                    "sample_rate": 16000,
                    "channels": 1,
                    "frame_duration_ms": 60,
                    "packetization": "one_opus_packet_per_wspk",
                    "version": 1,
                }
            },
        },
    }

def build_hardware_hello_nack(
    *,
    code: int,
    error: str,
) -> dict[str, object]:
    return {
        "type": "sys.nack",
        "code": code,
        "data": {
            "type": "sys.client.hello",
            "error": error,
        },
    }


def build_device_state_event(
    snapshot: Mapping[str, object],
) -> dict[str, object]:
    required_fields = {
        "state",
        "online",
        "mode",
        "request_id",
        "last_error",
    }
    allowed_fields = required_fields | {"firmware_mode"}
    missing = sorted(required_fields - set(snapshot.keys()))
    unknown = sorted(set(snapshot.keys()) - allowed_fields)
    if missing:
        raise PairingProtocolError(f"missing required fields: {', '.join(missing)}")
    if unknown:
        raise PairingProtocolError(f"unknown fields: {', '.join(unknown)}")
    return {
        "type": "daemon.device.state",
        "code": 0,
        "data": dict(snapshot),
    }
