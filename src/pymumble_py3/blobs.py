import logging
import struct
from typing import Any

from pymumble_py3.mumble_pb2 import RequestBlob
from pymumble_py3.pymumble_constants import PYMUMBLE_MSG_TYPES_REQUESTBLOB

log = logging.getLogger("PyMumble")

BLOB_HASH_BYTES = 20
MAX_BLOB_ENTRIES = 32
MAX_BLOB_BYTES = 4 * 1024 * 1024


class Blobs(dict):
    """Manage a bounded blob library.

    Mumble hashes are SHA-1-sized (20 bytes).  Inline comments, textures and
    channel descriptions are untrusted protocol data, so both malformed hashes
    and indefinite retention are handled at this boundary.
    """

    def __init__(self, mumble_object: Any) -> None:
        super().__init__()
        self.mumble_object = mumble_object
        self._blob_sizes: dict[bytes, int] = {}
        self._blob_bytes = 0

    def _hash_bytes(self, value: Any) -> bytes | None:
        try:
            normalized = bytes(value)
        except (TypeError, ValueError):
            normalized = b""
        if len(normalized) != BLOB_HASH_BYTES:
            log.warning("ignoring malformed Mumble blob hash")
            return None
        return normalized

    def _discard(self, key: bytes) -> None:
        size = self._blob_sizes.pop(key, 0)
        self._blob_bytes = max(0, self._blob_bytes - size)
        dict.__delitem__(self, key)

    def __setitem__(self, key: Any, value: Any) -> None:
        normalized = self._hash_bytes(key)
        if normalized is None:
            return
        try:
            size = len(value)
        except (TypeError, AttributeError):
            size = 0
        if size > MAX_BLOB_BYTES:
            log.warning("ignoring oversized Mumble blob")
            return

        if normalized in self:
            self._discard(normalized)
        while self and (
            len(self) >= MAX_BLOB_ENTRIES
            or self._blob_bytes + size > MAX_BLOB_BYTES
        ):
            self._discard(next(iter(self)))

        dict.__setitem__(self, normalized, value)
        self._blob_sizes[normalized] = size
        self._blob_bytes += size

    def __delitem__(self, key: Any) -> None:
        normalized = self._hash_bytes(key)
        if normalized is None:
            raise KeyError(key)
        self._discard(normalized)

    def clear(self) -> None:
        dict.clear(self)
        self._blob_sizes.clear()
        self._blob_bytes = 0

    def get_user_comment(self, hash: bytes) -> None:
        """Request the comment of a user."""
        normalized = self._hash_bytes(hash)
        if normalized is None or normalized in self:
            return
        request = RequestBlob()
        request.session_comment.extend(struct.unpack("!5I", normalized))
        self.mumble_object.send_message(PYMUMBLE_MSG_TYPES_REQUESTBLOB, request)

    def get_user_texture(self, hash: bytes) -> None:
        """Request the image of a user."""
        normalized = self._hash_bytes(hash)
        if normalized is None or normalized in self:
            return
        request = RequestBlob()
        request.session_texture.extend(struct.unpack("!5I", normalized))
        self.mumble_object.send_message(PYMUMBLE_MSG_TYPES_REQUESTBLOB, request)

    def get_channel_description(self, hash: bytes) -> None:
        """Request the description/comment of a channel."""
        normalized = self._hash_bytes(hash)
        if normalized is None or normalized in self:
            return
        request = RequestBlob()
        request.channel_description.extend(struct.unpack("!5I", normalized))
        self.mumble_object.send_message(PYMUMBLE_MSG_TYPES_REQUESTBLOB, request)
