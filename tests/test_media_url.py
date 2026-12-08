"""Tests for URLItem error reporting, incl. DRM-protected content."""

from configparser import ConfigParser
from unittest.mock import MagicMock, patch

import pytest
import yt_dlp

from botamusique.constants import load_lang
from botamusique.media.item import PreparationFailedError, ValidationFailedError
from botamusique.media.url import URLItem

load_lang("en_US")


def make_item(url="https://soundcloud.com/artist/track"):
    config = ConfigParser()
    config.add_section("bot")
    config.set("bot", "tmp_folder", "/tmp/botamusique_test/")
    config.set("bot", "tmp_folder_max_size", "10")
    config.set("bot", "max_track_duration", "60")
    config.set("bot", "download_attempts", "1")
    config.add_section("debug")
    config.set("debug", "youtube_dl", "False")
    config.add_section("youtube_dl")
    config.set("youtube_dl", "cookie_file", "")
    config.set("youtube_dl", "user_agent", "")
    settings_db = MagicMock()
    settings_db.has_option.return_value = False
    return URLItem(url, "/tmp/botamusique_test/", config, settings_db)


def mock_ydl(extract_side_effect):
    """Patch YoutubeDL so extract_info raises the given error."""
    ydl = MagicMock()
    ydl.extract_info.side_effect = extract_side_effect
    cm = MagicMock()
    cm.__enter__.return_value = ydl
    cm.__exit__.return_value = False
    return patch("botamusique.media.url.youtube_dl.YoutubeDL", return_value=cm)


def test_is_drm_error():
    assert URLItem._is_drm_error(Exception("This video is DRM protected"))
    assert URLItem._is_drm_error(Exception("ERROR: [youtube] abc: Video is drm protected"))
    assert not URLItem._is_drm_error(Exception("HTTP Error 404: Not Found"))
    assert not URLItem._is_drm_error(Exception("Sign in to confirm you're not a bot"))


def test_validate_drm_error_message():
    item = make_item()
    err = yt_dlp.utils.DownloadError("[soundcloud] 123: This video is DRM protected")
    with mock_ydl(err):
        with pytest.raises(ValidationFailedError) as exc_info:
            item.validate()
    assert "DRM-protected" in exc_info.value.msg
    assert item.ready == "failed"


def test_validate_generic_error_message():
    item = make_item()
    err = yt_dlp.utils.DownloadError("HTTP Error 404: Not Found")
    with mock_ydl(err):
        with pytest.raises(ValidationFailedError) as exc_info:
            item.validate()
    assert "Unable to download" in exc_info.value.msg
    assert item.ready == "failed"


def test_prepare_drm_error_message():
    item = make_item()
    item.ready = "validated"
    err = yt_dlp.utils.DownloadError("[youtube] abc: This video is DRM protected")
    with mock_ydl(err):
        with pytest.raises(PreparationFailedError) as exc_info:
            item.prepare()
    assert "DRM-protected" in exc_info.value.msg
    assert item.ready == "failed"
