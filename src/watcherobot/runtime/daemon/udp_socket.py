"""Cross-platform UDP socket helpers for Daemon asyncio datagram endpoints."""

from __future__ import annotations

import ctypes
import logging
import socket
import sys

_LOGGER = logging.getLogger(__name__)

# Windows Winsock ioctl code: disable reporting ICMP Port Unreachable as WSAECONNRESET (10054)
# on connectionless UDP sockets. Without this, Python's ProactorEventLoop._loop_reading()
# aborts its WSARecvFrom loop on synchronous ConnectionResetError and stops receiving forever.
SIO_UDP_CONNRESET = 0x9800000C
IP_UNICAST_IF = 31  # ws2ipdef.h


def select_windows_ipv4_interface(sock: socket.socket, alias: str) -> None:
    """Keep outbound pairing traffic on the adapter owning this socket's source IP."""
    if sys.platform != "win32":
        return
    # psutil returns the localized friendly alias, whereas socket.if_nametoindex
    # expects the Windows system interface name (e.g. ethernet_0).
    try:
        iphlp = ctypes.WinDLL("iphlpapi", use_last_error=True)
        to_luid = iphlp.ConvertInterfaceAliasToLuid
        to_luid.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint64)]
        to_luid.restype = ctypes.c_uint32
        to_index = iphlp.ConvertInterfaceLuidToIndex
        to_index.argtypes = [ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint32)]
        to_index.restype = ctypes.c_uint32
        luid = ctypes.c_uint64()
        index = ctypes.c_uint32()
        result = to_luid(ctypes.c_wchar_p(alias), ctypes.byref(luid))
        if not result:
            result = to_index(ctypes.byref(luid), ctypes.byref(index))
        if result or not index.value:
            _LOGGER.debug("IPv4 interface index unavailable for %s (%s)", alias, result)
            return
        # IP_UNICAST_IF in ws2ipdef.h takes a DWORD in network byte order.
        sock.setsockopt(socket.IPPROTO_IP, IP_UNICAST_IF, index.value.to_bytes(4, "big"))
    except (OSError, AttributeError, ctypes.ArgumentError, TypeError) as exc:
        _LOGGER.warning("Using source IP binding only on %s: %s", alias, exc)


def disable_windows_udp_connreset(sock: socket.socket) -> bool:
    """Disable WSAECONNRESET (WinError 10054) on a Windows UDP socket; no-op elsewhere."""
    if sys.platform != "win32":
        return True
    try:
        from ctypes import wintypes

        ws2_32 = ctypes.WinDLL("ws2_32", use_last_error=True)
        wsa_ioctl = ws2_32.WSAIoctl
        wsa_ioctl.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        wsa_ioctl.restype = ctypes.c_int

        flag = wintypes.DWORD(0)
        bytes_returned = wintypes.DWORD(0)
        rc = wsa_ioctl(
            wintypes.HANDLE(sock.fileno()),
            wintypes.DWORD(SIO_UDP_CONNRESET),
            ctypes.byref(flag),
            wintypes.DWORD(ctypes.sizeof(flag)),
            None,
            wintypes.DWORD(0),
            ctypes.byref(bytes_returned),
            None,
            None,
        )
        if rc != 0:
            err = ctypes.get_last_error()
            _LOGGER.warning("WSAIoctl(SIO_UDP_CONNRESET) failed winerror=%s", err)
            return False
        return True
    except OSError as exc:
        _LOGGER.warning("Unable to configure SIO_UDP_CONNRESET: %s", exc)
        return False


def create_udp_socket(
    local_addr: tuple[str, int],
    *,
    allow_broadcast: bool = False,
) -> socket.socket:
    """Create, configure, and bind a non-blocking IPv4 UDP socket for asyncio."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        if allow_broadcast:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        disable_windows_udp_connreset(sock)
        sock.bind(local_addr)
    except BaseException:
        sock.close()
        raise
    return sock
