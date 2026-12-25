"""Tests for bounded artwork decoding and Docker secret exclusion."""

import base64
import io
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

from botamusique import image_policy
from botamusique.image_policy import ArtworkRejected
from botamusique.media.file import FileItem


def png_with_dimensions(width, height):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def test_small_image_still_decodes():
    source = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(source, format="PNG")
    image = image_policy.open_image(source.getvalue())
    assert image.size == (2, 2)
    image.close()


def test_huge_dimensions_are_rejected_before_full_decode():
    with pytest.raises(ArtworkRejected):
        image_policy.open_image(png_with_dimensions(100000, 100000))


def test_compressed_and_base64_byte_budgets_are_enforced(monkeypatch):
    monkeypatch.setattr(image_policy, "MAX_ARTWORK_BYTES", 16)
    with pytest.raises(ArtworkRejected):
        image_policy.open_image(b"x" * 17)
    monkeypatch.setattr(image_policy, "MAX_BASE64_ARTWORK_CHARS", 8)
    with pytest.raises(ArtworkRejected):
        image_policy.decode_base64_limited(base64.b64encode(b"too large"))


def test_response_read_is_bounded(monkeypatch):
    monkeypatch.setattr(image_policy, "MAX_ARTWORK_BYTES", 16)
    response = SimpleNamespace(raw=io.BytesIO(b"x" * 17))
    with pytest.raises(ArtworkRejected):
        image_policy.read_response_limited(response)


@pytest.mark.parametrize("extension", [".mp3", ".m4a", ".opus", ".flac"])
def test_every_embedded_artwork_branch_uses_bounded_decoder(tmp_path, monkeypatch, extension):
    media = tmp_path / f"song{extension}"
    media.write_bytes(b"media")
    item = FileItem.__new__(FileItem)
    item.music_folder = str(tmp_path)
    item.path = media.name
    item.title = ""
    item.artist = ""
    item.thumbnail = None
    item.log = MagicMock()
    item.uri = lambda: str(media)
    artwork = b"artwork"
    tags = {
        ".mp3": {"APIC:": SimpleNamespace(data=artwork)},
        ".m4a": {"covr": [artwork]},
        ".opus": {"metadata_block_picture": [base64.b64encode(artwork).decode()]},
        ".flac": {"pictures": [SimpleNamespace(type=3, data=artwork)]},
    }[extension]
    if extension == ".flac":
        flac_tags = MagicMock()
        flac_tags.pictures = tags["pictures"]
        flac_tags.__contains__.return_value = False
        tags = flac_tags
    monkeypatch.setattr("botamusique.media.file.mutagen.File", lambda source: tags)
    monkeypatch.setattr(
        "botamusique.media.file.mutagen.flac.Picture",
        lambda data: SimpleNamespace(data=artwork),
    )
    decoder = MagicMock(side_effect=ArtworkRejected("test rejection"))
    monkeypatch.setattr("botamusique.media.file.open_image", decoder)

    item._get_info_from_tag()

    decoder.assert_called_once()
    assert item.thumbnail is None
    item.log.warning.assert_called_once()


def test_cover_sidecar_uses_bounded_decoder(tmp_path, monkeypatch):
    media = tmp_path / "song.mp3"
    media.write_bytes(b"media")
    (tmp_path / "cover.jpg").write_bytes(b"artwork")
    item = FileItem.__new__(FileItem)
    item.music_folder = str(tmp_path)
    item.path = media.name
    item.title = ""
    item.artist = ""
    item.thumbnail = None
    item.log = MagicMock()
    item.uri = lambda: str(media)
    decoder = MagicMock(side_effect=ArtworkRejected("test rejection"))
    monkeypatch.setattr("botamusique.media.file.open_image", decoder)

    item._get_info_from_tag()

    decoder.assert_called_once()
    assert item.thumbnail is None
    item.log.warning.assert_called_once()


def test_docker_context_excludes_secrets_and_broad_copy():
    root = Path(__file__).parents[1]
    ignore = (root / ".dockerignore").read_text()
    dockerfile = (root / "Dockerfile").read_text()
    for pattern in (".env", ".env.*", "*.pem", "*.key", "*.crt", "configuration.ini"):
        assert pattern in ignore
    assert "COPY . /botamusique" not in dockerfile
    assert "COPY src /botamusique/src" in dockerfile
    assert "COPY scripts /botamusique/scripts" in dockerfile
