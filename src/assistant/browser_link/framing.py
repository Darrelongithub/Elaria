"""Length-prefixed JSON framing shared by the native host channels.

Wire format (same length-prefix shape Chrome native messaging uses):
4-byte little-endian unsigned length followed by a UTF-8 JSON object.
Message size is capped; oversized or malformed frames fail closed.
"""

from __future__ import annotations

import json
import struct

MAX_FRAME_BYTES = 8 * 1024 * 1024
_HEADER = struct.Struct("<I")


def encode_frame(message: dict) -> bytes:
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(payload) > MAX_FRAME_BYTES:
        raise ValueError("frame exceeds maximum size")
    return _HEADER.pack(len(payload)) + payload


def write_frame(stream, message: dict) -> None:
    stream.write(encode_frame(message))
    flush = getattr(stream, "flush", None)
    if callable(flush):
        flush()


def _read_exact(stream, count: int) -> bytes | None:
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(stream) -> dict | None:
    """One framed object, or None on clean EOF. Raises ValueError on
    oversized/malformed frames (callers treat that as channel death)."""
    header = _read_exact(stream, _HEADER.size)
    if header is None:
        return None
    (length,) = _HEADER.unpack(header)
    if length > MAX_FRAME_BYTES:
        raise ValueError("frame exceeds maximum size")
    payload = _read_exact(stream, length)
    if payload is None:
        raise ValueError("truncated frame")
    message = json.loads(payload.decode("utf-8"))
    if type(message) is not dict:
        raise ValueError("frame payload must be a JSON object")
    return message
