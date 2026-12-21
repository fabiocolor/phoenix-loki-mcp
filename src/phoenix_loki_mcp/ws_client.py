"""Minimal pure-stdlib RFC 6455 WebSocket client for Filmworkz Loki (port 9092).

Requires zero third-party packages (no websocket-client, no aiohttp). Supports
ws:// and wss://, client masking, extended payload lengths (16-bit and 64-bit),
fragmented text frames, ping/pong, and clean close handshakes.
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
from urllib.parse import urlparse

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketError(RuntimeError):
    """Raised on WebSocket connection, handshake, or framing errors."""


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise WebSocketError("WebSocket connection closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _encode_client_frame(opcode: int, payload: bytes) -> bytes:
    """Encode one masked RFC 6455 client frame."""
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))  # FIN=1
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))

    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return bytes(header) + masked


def _read_frame(sock: socket.socket) -> tuple[bool, int, bytes]:
    """Read one RFC 6455 frame and return (fin, opcode, payload)."""
    b0, b1 = _recv_exact(sock, 2)
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _recv_exact(sock, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _recv_exact(sock, 8))

    mask = _recv_exact(sock, 4) if masked else None
    payload = _recv_exact(sock, length) if length else b""
    if mask is not None:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload


def websocket_request(url: str, message: str, timeout: float = 10.0) -> str:
    """Open a WebSocket connection, send one UTF-8 text frame, and read one text response."""
    parsed = urlparse(url)
    if parsed.scheme not in {"ws", "wss"}:
        raise WebSocketError(f"Unsupported WebSocket scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise WebSocketError(f"WebSocket URL has no hostname: {url}")
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    raw_sock = socket.create_connection((host, port), timeout=timeout)
    sock: socket.socket = raw_sock
    try:
        sock.settimeout(timeout)
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=host)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"{host}:{port}" if parsed.port else host
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        sock.sendall(handshake)

        response_buf = bytearray()
        while b"\r\n\r\n" not in response_buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise WebSocketError("WebSocket server closed connection during handshake")
            response_buf.extend(chunk)
            if len(response_buf) > 65536:
                raise WebSocketError("WebSocket handshake headers exceeded 64 KiB")

        header_bytes, leftover = bytes(response_buf).split(b"\r\n\r\n", 1)
        header_lines = header_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
        if not header_lines or " 101 " not in header_lines[0]:
            status = header_lines[0] if header_lines else "<empty>"
            raise WebSocketError(f"WebSocket handshake rejected: {status}")

        headers: dict[str, str] = {}
        for line in header_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        actual_accept = headers.get("sec-websocket-accept", "")
        if actual_accept != expected_accept:
            raise WebSocketError("Invalid Sec-WebSocket-Accept in WebSocket handshake")

        # Wrap socket if leftover bytes arrived right after handshake headers.
        reader: Any = _BufferedSocket(sock, leftover) if leftover else sock

        sock.sendall(_encode_client_frame(0x1, message.encode("utf-8")))

        fragments: list[bytes] = []
        while True:
            fin, opcode, payload = _read_frame(reader)
            if opcode == 0x9:  # Ping -> Pong
                sock.sendall(_encode_client_frame(0xA, payload))
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                try:
                    sock.sendall(_encode_client_frame(0x8, b""))
                except OSError:
                    pass
                if fragments:
                    break
                raise WebSocketError("WebSocket server closed connection before replying")
            if opcode in {0x1, 0x2, 0x0}:
                fragments.append(payload)
                if fin:
                    break
            else:
                raise WebSocketError(f"Unsupported WebSocket opcode: 0x{opcode:x}")

        try:
            sock.sendall(_encode_client_frame(0x8, b""))
        except OSError:
            pass
        return b"".join(fragments).decode("utf-8")
    except OSError as exc:
        raise WebSocketError(f"WebSocket transport error for {url}: {exc}") from exc
    finally:
        try:
            sock.close()
        except OSError:
            pass


class _BufferedSocket:
    """Presents leftover handshake bytes ahead of live socket recv()."""

    def __init__(self, sock: socket.socket, initial: bytes):
        self._sock = sock
        self._buf = bytearray(initial)

    def recv(self, size: int) -> bytes:
        if self._buf:
            out = bytes(self._buf[:size])
            del self._buf[:size]
            return out
        return self._sock.recv(size)
