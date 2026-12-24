"""Bounded image decoding for untrusted local and remote artwork."""

from __future__ import annotations

import base64
import binascii
import io
import os
import warnings
from typing import Any, BinaryIO

from PIL import Image

MAX_ARTWORK_BYTES = 16 * 1024 * 1024
MAX_ARTWORK_PIXELS = 16_000_000
MAX_DECODED_ARTWORK_BYTES = 64 * 1024 * 1024
MAX_BASE64_ARTWORK_CHARS = (MAX_ARTWORK_BYTES + 2) // 3 * 4 + 4

# Set an application-specific Pillow threshold in addition to the explicit
# checks below.  The local warning filter turns the warning band into an error.
Image.MAX_IMAGE_PIXELS = MAX_ARTWORK_PIXELS


class ArtworkRejected(Exception):
    """Artwork exceeded a byte, dimension, or decoding safety budget."""


def _check_dimensions(image: Image.Image) -> None:
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ArtworkRejected("invalid image dimensions")
    pixels = width * height
    if pixels > MAX_ARTWORK_PIXELS or pixels * 4 > MAX_DECODED_ARTWORK_BYTES:
        raise ArtworkRejected(f"image dimensions {width}x{height} exceed the decoding budget")


def _read_limited(stream: BinaryIO, max_bytes: int | None = None) -> bytes:
    if max_bytes is None:
        max_bytes = MAX_ARTWORK_BYTES
    chunks = []
    total = 0
    while total <= max_bytes:
        chunk = stream.read(min(64 * 1024, max_bytes + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise ArtworkRejected("artwork exceeds the compressed-byte budget")
    return b"".join(chunks)


def read_response_limited(response: Any) -> bytes:
    """Read at most the artwork cap from a requests-like response."""
    raw = getattr(response, "raw", None)
    if raw is not None and hasattr(raw, "read"):
        return _read_limited(raw)
    content = getattr(response, "content", b"")
    if len(content) > MAX_ARTWORK_BYTES:
        raise ArtworkRejected("artwork exceeds the compressed-byte budget")
    return content


def decode_base64_limited(value: str | bytes) -> bytes:
    """Decode embedded artwork without first allocating an unbounded string."""
    if len(value) > MAX_BASE64_ARTWORK_CHARS:
        raise ArtworkRejected("base64 artwork exceeds the encoded-byte budget")
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, TypeError, binascii.Error) as error:
        raise ArtworkRejected("invalid base64 artwork") from error
    if len(decoded) > MAX_ARTWORK_BYTES:
        raise ArtworkRejected("artwork exceeds the compressed-byte budget")
    return decoded


def open_image(source: bytes | bytearray | BinaryIO) -> Image.Image:
    """Open and fully decode an image only within explicit safety budgets."""
    if isinstance(source, (bytes, bytearray)):
        if len(source) > MAX_ARTWORK_BYTES:
            raise ArtworkRejected("artwork exceeds the compressed-byte budget")
        stream: BinaryIO = io.BytesIO(source)
    else:
        stream = source
        # Check seekable files before Pillow reads them.  Non-seekable streams
        # are bounded by reading at most cap+1 bytes into memory.
        try:
            position = stream.tell()
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(position)
            if size > MAX_ARTWORK_BYTES:
                raise ArtworkRejected("artwork exceeds the compressed-byte budget")
        except (AttributeError, OSError, io.UnsupportedOperation):
            stream = io.BytesIO(_read_limited(stream))

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(stream)
            _check_dimensions(image)
            image.load()
            _check_dimensions(image)
            return image
    except ArtworkRejected:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise ArtworkRejected("image decompression bomb rejected") from error
    except Exception as error:
        # Preserve format errors for callers' existing fail-soft behavior, but
        # do not disguise them as a successful decode.
        raise ArtworkRejected("invalid or unsupported artwork") from error
