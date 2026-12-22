"""Minimal RFC 6455 WebSocket framing, standard library only.

This module is deliberately transport-agnostic: it knows how to validate
the opening handshake and how to encode/decode frames, but it never touches
a socket. The coordinator owns the connection and decides policy (for
example, whether to reject unmasked client frames -- ``decode_frame``
reports ``masked`` but does not reject unmasked frames).

Typical server flow::

    key = parse_handshake(headers)          # dict, any key casing
    if key is None:
        ...  # reject with HTTP 400
    sock.sendall(handshake_response(key))
    reader = FrameReader()
    for event in reader.feed(sock.recv(65536)):
        if event["type"] == "message":
            handle(event["opcode"], event["payload"])
        elif event["type"] == "ping":
            sock.sendall(encode_pong(event["payload"]))
        elif event["type"] == "close":
            sock.sendall(encode_close(event["code"] or 1000))
            break
    sock.sendall(encode_frame("hello"))     # server frames are unmasked
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import struct

__all__ = [
    "WS_GUID",
    "OP_CONTINUATION",
    "OP_TEXT",
    "OP_BINARY",
    "OP_CLOSE",
    "OP_PING",
    "OP_PONG",
    "accept_key",
    "parse_handshake",
    "handshake_response",
    "encode_frame",
    "decode_frame",
    "encode_close",
    "encode_ping",
    "encode_pong",
    "FrameReader",
]

# Magic GUID from RFC 6455 section 1.3, concatenated with the client key
# before hashing to produce Sec-WebSocket-Accept.
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

_KNOWN_OPCODES = frozenset(
    (OP_CONTINUATION, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG)
)
_CONTROL_OPCODES = frozenset((OP_CLOSE, OP_PING, OP_PONG))


# ---------------------------------------------------------------------------
# Opening handshake
# ---------------------------------------------------------------------------

def accept_key(client_key) -> str:
    """Return the Sec-WebSocket-Accept value for a client key.

    ``client_key`` is the base64 ``Sec-WebSocket-Key`` string from the
    client's handshake (bytes are also accepted). Per RFC 6455 4.2.2 this
    is base64(SHA-1(key + WS_GUID)).
    """
    if isinstance(client_key, (bytes, bytearray)):
        client_key = bytes(client_key).decode("ascii")
    digest = hashlib.sha1((client_key.strip() + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _header_value(headers, name):
    """Case-insensitive lookup in a headers dict; returns str or None.

    Values may be str, bytes, or a list/tuple of them (repeated headers),
    which are joined with ", " as HTTP prescribes.
    """
    if not headers:
        return None
    wanted = name.lower()
    for key, value in headers.items():
        if isinstance(key, (bytes, bytearray)):
            key = bytes(key).decode("latin-1")
        if str(key).strip().lower() != wanted:
            continue
        if isinstance(value, (list, tuple)):
            parts = []
            for item in value:
                if isinstance(item, (bytes, bytearray)):
                    item = bytes(item).decode("latin-1")
                parts.append(str(item))
            return ", ".join(parts)
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).decode("latin-1")
        return str(value)
    return None


def _has_token(value, token) -> bool:
    """True if a comma-separated header value contains ``token``."""
    if value is None:
        return False
    return token in (part.strip().lower() for part in value.split(","))


def parse_handshake(headers):
    """Validate a client opening handshake; return the client key or None.

    ``headers`` is a dict with case-insensitive keys. Checks per RFC 6455
    4.2.1: ``Upgrade`` contains the ``websocket`` token, ``Connection``
    contains the ``upgrade`` token, ``Sec-WebSocket-Version`` is 13, and
    ``Sec-WebSocket-Key`` is base64 that decodes to exactly 16 bytes.
    Returns the (stripped) key string on success, ``None`` on any failure.
    """
    if not _has_token(_header_value(headers, "Upgrade"), "websocket"):
        return None
    if not _has_token(_header_value(headers, "Connection"), "upgrade"):
        return None
    version = _header_value(headers, "Sec-WebSocket-Version")
    if version is None or version.strip() != "13":
        return None
    key = _header_value(headers, "Sec-WebSocket-Key")
    if key is None:
        return None
    key = key.strip()
    try:
        decoded = base64.b64decode(key, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(decoded) != 16:
        return None
    return key


def handshake_response(client_key, protocol=None) -> bytes:
    """Build the HTTP 101 Switching Protocols response for ``client_key``."""
    lines = [
        "HTTP/1.1 101 Switching Protocols",
        "Upgrade: websocket",
        "Connection: Upgrade",
        "Sec-WebSocket-Accept: " + accept_key(client_key),
    ]
    if protocol:
        lines.append("Sec-WebSocket-Protocol: " + str(protocol))
    lines += ["", ""]
    return "\r\n".join(lines).encode("ascii")


# ---------------------------------------------------------------------------
# Frame encode / decode
# ---------------------------------------------------------------------------

def _to_bytes(payload) -> bytes:
    if isinstance(payload, str):
        return payload.encode("utf-8")
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return bytes(payload)
    raise TypeError("payload must be bytes or str, got %r" % type(payload).__name__)


def _apply_mask(data: bytes, mask_key: bytes) -> bytes:
    if not data:
        return data
    repeated = (mask_key * (len(data) // 4 + 1))[: len(data)]
    masked = int.from_bytes(data, "big") ^ int.from_bytes(repeated, "big")
    return masked.to_bytes(len(data), "big")


def encode_frame(payload, opcode=OP_TEXT, fin=True, mask_key=None) -> bytes:
    """Encode one WebSocket frame.

    ``payload`` may be bytes or str (encoded UTF-8). Server frames are
    unmasked by default; pass a 4-byte ``mask_key`` to mask (as clients
    must). Payload lengths use the 7-bit, 16-bit (126), or 64-bit (127)
    forms as needed. Raises ``ValueError`` for a reserved opcode, a bad
    mask key, or a control frame that is fragmented or over 125 bytes.
    """
    if opcode not in _KNOWN_OPCODES:
        raise ValueError("reserved/invalid opcode: %r" % (opcode,))
    payload = _to_bytes(payload)
    if opcode in _CONTROL_OPCODES:
        if not fin:
            raise ValueError("control frames must not be fragmented")
        if len(payload) > 125:
            raise ValueError("control frame payload exceeds 125 bytes")
    if mask_key is not None:
        mask_key = _to_bytes(mask_key)
        if len(mask_key) != 4:
            raise ValueError("mask_key must be exactly 4 bytes")

    first = (0x80 if fin else 0x00) | opcode
    mask_bit = 0x80 if mask_key is not None else 0x00
    length = len(payload)
    if length < 126:
        header = struct.pack("!BB", first, mask_bit | length)
    elif length <= 0xFFFF:
        header = struct.pack("!BBH", first, mask_bit | 126, length)
    else:
        header = struct.pack("!BBQ", first, mask_bit | 127, length)

    if mask_key is None:
        return header + payload
    return header + mask_key + _apply_mask(payload, mask_key)


def decode_frame(data):
    """Decode one frame from the front of ``data``.

    Returns ``{"fin", "opcode", "payload", "masked", "consumed"}`` where
    ``payload`` is bytes (already unmasked) and ``consumed`` is how many
    bytes of ``data`` the frame occupied, so callers can slice off any
    trailing bytes belonging to the next frame.

    Returns ``None`` if ``data`` does not yet hold a complete frame.
    Raises ``ValueError`` on protocol errors: reserved bits set, reserved
    opcode, fragmented or oversized control frame, or a non-minimal /
    invalid payload length encoding. Unmasked frames are *not* rejected
    here; ``masked`` is reported and the coordinator decides policy.
    """
    data = bytes(data)
    if len(data) < 2:
        return None
    first, second = data[0], data[1]
    fin = bool(first & 0x80)
    if first & 0x70:
        raise ValueError("reserved bits (RSV1-3) must be zero")
    opcode = first & 0x0F
    if opcode not in _KNOWN_OPCODES:
        raise ValueError("reserved/invalid opcode: %r" % (opcode,))
    masked = bool(second & 0x80)
    length = second & 0x7F

    if opcode in _CONTROL_OPCODES:
        if not fin:
            raise ValueError("control frames must not be fragmented")
        if length > 125:
            raise ValueError("control frame payload exceeds 125 bytes")

    offset = 2
    if length == 126:
        if len(data) < offset + 2:
            return None
        (length,) = struct.unpack_from("!H", data, offset)
        offset += 2
        if length < 126:
            raise ValueError("non-minimal payload length encoding")
    elif length == 127:
        if len(data) < offset + 8:
            return None
        (length,) = struct.unpack_from("!Q", data, offset)
        offset += 8
        if length >> 63:
            raise ValueError("64-bit payload length has MSB set")
        if length <= 0xFFFF:
            raise ValueError("non-minimal payload length encoding")

    mask_key = None
    if masked:
        if len(data) < offset + 4:
            return None
        mask_key = data[offset:offset + 4]
        offset += 4

    if len(data) < offset + length:
        return None
    payload = data[offset:offset + length]
    if mask_key is not None:
        payload = _apply_mask(payload, mask_key)

    return {
        "fin": fin,
        "opcode": opcode,
        "payload": payload,
        "masked": masked,
        "consumed": offset + length,
    }


# ---------------------------------------------------------------------------
# Control-frame helpers
# ---------------------------------------------------------------------------

def encode_close(code=1000, reason="") -> bytes:
    """Encode a close frame. ``code=None`` sends an empty close payload."""
    if code is None:
        if reason:
            raise ValueError("close reason requires a status code")
        return encode_frame(b"", opcode=OP_CLOSE)
    if not isinstance(code, int) or isinstance(code, bool):
        raise ValueError("close code must be an int, got %r" % (code,))
    # RFC 6455 7.4: 1000-1014 are defined (1004 reserved, 1005/1006 must
    # not be sent on the wire); 3000-4999 are for applications/libraries.
    if code in (1004, 1005, 1006) or not (1000 <= code <= 1014 or 3000 <= code <= 4999):
        raise ValueError("invalid close code for the wire: %r" % (code,))
    payload = struct.pack("!H", code) + _to_bytes(reason)
    return encode_frame(payload, opcode=OP_CLOSE)


def encode_ping(payload=b"") -> bytes:
    """Encode a ping frame (payload at most 125 bytes)."""
    return encode_frame(payload, opcode=OP_PING)


def encode_pong(payload=b"") -> bytes:
    """Encode a pong frame (payload at most 125 bytes)."""
    return encode_frame(payload, opcode=OP_PONG)


# ---------------------------------------------------------------------------
# Streaming reader with fragmentation reassembly
# ---------------------------------------------------------------------------

class FrameReader:
    """Feed raw bytes in, get whole-message / control events out.

    ``feed(data)`` buffers partial frames across calls and returns a list
    of event dicts:

    - ``{"type": "message", "opcode": 1|2, "payload": bytes}`` for a
      complete text/binary message, with fragmented messages reassembled
      (the opcode is that of the first fragment).
    - ``{"type": "ping"|"pong", "opcode": 9|10, "payload": bytes}``.
    - ``{"type": "close", "opcode": 8, "payload": bytes, "code": int|None,
      "reason": str}``; ``code`` is None for an empty close payload.

    Control frames may arrive interleaved inside a fragmented message.
    Raises ``ValueError`` on protocol errors (see ``decode_frame``, plus
    a continuation frame with no message in progress, a new data frame
    before a fragmented message completes, or a 1-byte close payload).
    After an error the connection should be dropped; the reader's state
    is not guaranteed usable.
    """

    def __init__(self):
        self._buffer = bytearray()
        self._frag_opcode = None
        self._frag_payload = None

    def feed(self, data) -> list:
        if isinstance(data, str):
            raise TypeError("feed() expects bytes, not str")
        self._buffer += bytes(data)
        events = []
        while True:
            frame = decode_frame(bytes(self._buffer))
            if frame is None:
                break
            del self._buffer[: frame["consumed"]]
            event = self._handle(frame)
            if event is not None:
                events.append(event)
        return events

    def _handle(self, frame):
        opcode = frame["opcode"]
        payload = frame["payload"]

        if opcode == OP_PING:
            return {"type": "ping", "opcode": opcode, "payload": payload}
        if opcode == OP_PONG:
            return {"type": "pong", "opcode": opcode, "payload": payload}
        if opcode == OP_CLOSE:
            if len(payload) == 1:
                raise ValueError("close frame payload of 1 byte is invalid")
            if payload:
                (code,) = struct.unpack_from("!H", payload, 0)
                reason = payload[2:].decode("utf-8", errors="replace")
            else:
                code, reason = None, ""
            return {
                "type": "close",
                "opcode": opcode,
                "payload": payload,
                "code": code,
                "reason": reason,
            }

        if opcode in (OP_TEXT, OP_BINARY):
            if self._frag_opcode is not None:
                raise ValueError(
                    "new data frame before fragmented message completed"
                )
            if frame["fin"]:
                return {"type": "message", "opcode": opcode, "payload": payload}
            self._frag_opcode = opcode
            self._frag_payload = bytearray(payload)
            return None

        # Continuation frame.
        if self._frag_opcode is None:
            raise ValueError("continuation frame with no message in progress")
        self._frag_payload += payload
        if not frame["fin"]:
            return None
        event = {
            "type": "message",
            "opcode": self._frag_opcode,
            "payload": bytes(self._frag_payload),
        }
        self._frag_opcode = None
        self._frag_payload = None
        return event
