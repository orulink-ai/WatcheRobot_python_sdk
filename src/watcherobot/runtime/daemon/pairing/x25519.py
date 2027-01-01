"""Pure-stdlib RFC 7748 X25519 Diffie-Hellman key agreement.

Kept dependency-free so frozen Daemon bundles across Windows/macOS/Linux
never break on native crypto wheel mismatches, while remaining 100%
bit-compatible with RFC 7748 and ESP32 C99 X25519.

Security note: Python big-integer arithmetic is not constant-time; this module
must ONLY be used for single-use ephemeral keypairs (as in watcher-lan-pairing/1.2
`pair.confirm.*` handshakes) and never for long-term static private keys.
"""

from __future__ import annotations

import secrets

_P = (1 << 255) - 19
_A24 = 121665
_BASEPOINT = bytes([9]) + bytes(31)
_KEY_BYTES = 32


class X25519Error(ValueError):
    """Raised when an X25519 key has invalid length or produces a weak point."""


def _clamp_scalar(scalar: bytes) -> int:
    buf = bytearray(scalar)
    buf[0] &= 248
    buf[31] &= 127
    buf[31] |= 64
    return int.from_bytes(buf, "little")


def _decode_u_coordinate(u: bytes) -> int:
    buf = bytearray(u)
    buf[31] &= 127
    return int.from_bytes(buf, "little") % _P


def _cswap(swap: int, x_2: int, x_3: int) -> tuple[int, int]:
    if swap:
        return x_3, x_2
    return x_2, x_3


def x25519(private_key: bytes, peer_public_key: bytes) -> bytes:
    """Compute a 32-byte RFC 7748 shared secret and reject all-zero outputs."""

    if len(private_key) != _KEY_BYTES:
        raise X25519Error("private_key must be exactly 32 bytes")
    if len(peer_public_key) != _KEY_BYTES:
        raise X25519Error("peer_public_key must be exactly 32 bytes")

    k = _clamp_scalar(private_key)
    u = _decode_u_coordinate(peer_public_key)

    x_1 = u
    x_2 = 1
    z_2 = 0
    x_3 = u
    z_3 = 1
    swap = 0

    for bit in range(254, -1, -1):
        k_t = (k >> bit) & 1
        swap ^= k_t
        x_2, x_3 = _cswap(swap, x_2, x_3)
        z_2, z_3 = _cswap(swap, z_2, z_3)
        swap = k_t

        a = (x_2 + z_2) % _P
        aa = (a * a) % _P
        b = (x_2 - z_2) % _P
        bb = (b * b) % _P
        e = (aa - bb) % _P
        c = (x_3 + z_3) % _P
        d = (x_3 - z_3) % _P
        da = (d * a) % _P
        cb = (c * b) % _P
        x_3 = pow(da + cb, 2, _P)
        z_3 = (x_1 * pow(da - cb, 2, _P)) % _P
        x_2 = (aa * bb) % _P
        z_2 = (e * (aa + _A24 * e)) % _P

    x_2, x_3 = _cswap(swap, x_2, x_3)
    z_2, z_3 = _cswap(swap, z_2, z_3)

    result = (x_2 * pow(z_2, _P - 2, _P)) % _P
    shared = result.to_bytes(_KEY_BYTES, "little")
    if shared == b"\x00" * _KEY_BYTES:
        raise X25519Error("X25519 shared secret is all-zero (low-order peer key)")
    return shared


def public_key_from_private(private_key: bytes) -> bytes:
    """Derive the 32-byte X25519 public key from a 32-byte private key."""

    return x25519(private_key, _BASEPOINT)


def generate_keypair() -> tuple[bytes, bytes]:
    """Generate a fresh ephemeral ``(private_key, public_key)`` pair."""

    private_key = secrets.token_bytes(_KEY_BYTES)
    return private_key, public_key_from_private(private_key)
