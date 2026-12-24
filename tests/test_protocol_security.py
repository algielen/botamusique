"""Network-free regression tests for untrusted Mumble protocol data."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

from pymumble_py3.blobs import (
    MAX_BLOB_BYTES,
    MAX_BLOB_ENTRIES,
    Blobs,
)
from pymumble_py3.mumble import Mumble
from pymumble_py3.mumble_pb2 import ACL
from pymumble_py3.pymumble_constants import (
    PYMUMBLE_MSG_TYPES_ACL,
    PYMUMBLE_MSG_TYPES_UDPTUNNEL,
)
from pymumble_py3.soundoutput import SoundOutput


def test_malformed_blob_hashes_are_ignored():
    mumble = SimpleNamespace(send_message=MagicMock())
    blobs = Blobs(mumble)

    blobs.get_user_comment(b"short")
    blobs.get_user_texture(b"short")
    blobs.get_channel_description(b"short")

    mumble.send_message.assert_not_called()


def test_blob_retention_is_bounded_and_evicts_old_entries():
    blobs = Blobs(SimpleNamespace(send_message=MagicMock()))

    for index in range(MAX_BLOB_ENTRIES + 8):
        blobs[bytes([index]) * 20] = b"x" * 1024

    assert len(blobs) <= MAX_BLOB_ENTRIES
    assert blobs._blob_bytes <= MAX_BLOB_BYTES
    assert bytes([0]) * 20 not in blobs

    blobs[bytes([255]) * 20] = b"x" * (MAX_BLOB_BYTES + 1)
    assert bytes([255]) * 20 not in blobs


def test_malformed_audio_packets_do_not_escape_dispatch():
    for payload in (b"", b"\x00"):
        mumble = Mumble.__new__(Mumble)
        mumble.Log = MagicMock()
        mumble.sound_output = MagicMock()

        mumble.dispatch_control_message(PYMUMBLE_MSG_TYPES_UDPTUNNEL, payload)


def test_unsupported_server_codec_disables_output_without_raising():
    output = SoundOutput.__new__(SoundOutput)
    output.Log = MagicMock()
    output.codec = None
    output.encoder = None
    output.encoder_framesize = None
    output.codec_type = None

    output.set_default_codec(SimpleNamespace(opus=False))
    output.add_sound(b"\x00\x00")

    assert output.encoder is None
    assert output.codec is None


def test_acl_for_unknown_channel_is_ignored():
    mumble = Mumble.__new__(Mumble)
    mumble.Log = MagicMock()
    cast(Any, mumble).channels = {}
    mumble.callbacks = MagicMock()
    message = ACL()
    message.channel_id = 999

    mumble.dispatch_control_message(PYMUMBLE_MSG_TYPES_ACL, message.SerializeToString())

    mumble.callbacks.assert_not_called()
