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
    msg = exc_info.value.msg
    assert msg is not None and "DRM-protected" in msg
    assert item.ready == "failed"


def test_validate_generic_error_message():
    item = make_item()
    err = yt_dlp.utils.DownloadError("HTTP Error 404: Not Found")
    with mock_ydl(err):
        with pytest.raises(ValidationFailedError) as exc_info:
            item.validate()
    msg = exc_info.value.msg
    assert msg is not None and "Unable to download" in msg
    assert item.ready == "failed"


def test_prepare_drm_error_message():
    item = make_item()
    item.ready = "validated"
    err = yt_dlp.utils.DownloadError("[youtube] abc: This video is DRM protected")
    with mock_ydl(err):
        with pytest.raises(PreparationFailedError) as exc_info:
            item.prepare()
    msg = exc_info.value.msg
    assert msg is not None and "DRM-protected" in msg
    assert item.ready == "failed"


# -----------------------
# Live broadcast support
# -----------------------

def mock_ydl_info(info_dict):
    """Patch YoutubeDL so extract_info returns the given info dict."""
    ydl = MagicMock()
    ydl.extract_info.return_value = info_dict
    cm = MagicMock()
    cm.__enter__.return_value = ydl
    cm.__exit__.return_value = False
    return patch("botamusique.media.url.youtube_dl.YoutubeDL", return_value=cm)


def live_info(**overrides):
    """Info dict as yt-dlp returns it for a currently-live broadcast.

    Note: yt-dlp omits the 'duration' key entirely for live streams
    (verified against real YouTube and Twitch broadcasts).
    """
    info = {
        "title": "My Live Stream",
        "is_live": True,
        "live_status": "is_live",
        "url": "https://example.com/live/playlist.m3u8",
        "http_headers": {"User-Agent": "test-agent"},
    }
    info.update(overrides)
    return info


def test_validate_live_stream_detected_automatically():
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        assert item.validate() is True
    assert item.is_live is True
    assert item.duration == 0  # None duration must not crash nor be stored
    assert item.stream_url == "https://example.com/live/playlist.m3u8"
    assert item.stream_headers == {"User-Agent": "test-agent"}
    assert item.ready == "validated"
    assert item.title == "My Live Stream"


def test_prepare_live_streams_instead_of_downloading():
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        item.validate()
    # prepare() must not download anything for a live item
    item._download = MagicMock(side_effect=AssertionError("must not download"))
    assert item.prepare() is True
    assert item.ready == "yes"
    assert item.is_ready() is True
    assert item.uri() == "https://example.com/live/playlist.m3u8"
    item._download.assert_not_called()


def test_validate_live_stream_skips_max_duration_check():
    # A live stream has no duration: the max_track_duration check must not
    # apply (and must not crash on the None duration).
    item = make_item("https://www.twitch.tv/somechannel")
    with mock_ydl_info(live_info()):
        assert item.validate() is True
    assert item.is_live is True


def test_validate_live_stream_without_duration_key():
    # Real YouTube/Twitch live shape: no 'duration' key at all.
    item = make_item("https://www.youtube.com/watch?v=live123")
    info = live_info()
    assert "duration" not in info
    with mock_ydl_info(info):
        assert item.validate() is True
    assert item.is_live is True
    assert item.duration == 0


def test_validate_live_stream_with_none_duration():
    # Defensive: some extractors may include 'duration': None instead.
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info(duration=None)):
        assert item.validate() is True
    assert item.is_live is True
    assert item.duration == 0


def test_validate_upcoming_stream_fails_cleanly():
    item = make_item("https://www.youtube.com/watch?v=premiere123")
    info = live_info(is_live=False, live_status="is_upcoming")
    with mock_ydl_info(info):
        with pytest.raises(ValidationFailedError) as exc_info:
            item.validate()
    msg = exc_info.value.msg
    assert msg is not None and "not started yet" in msg
    assert item.ready == "failed"
    assert item.is_live is False


def test_validate_missing_duration_key_not_live_fails_cleanly():
    # Non-live info without a 'duration' key (old behavior: validation fails).
    item = make_item()
    info = live_info(is_live=False, live_status="not_live")
    del info["url"]
    assert "duration" not in info
    with mock_ydl_info(info):
        with pytest.raises(ValidationFailedError) as exc_info:
            item.validate()
    msg = exc_info.value.msg
    assert msg is not None and "Unable to download" in msg
    assert item.ready == "failed"


def test_validate_none_duration_not_live_fails_without_typeerror():
    # Regression test: a None duration on a non-live item must fail cleanly
    # instead of crashing with a TypeError in the duration comparison.
    item = make_item()
    info = live_info(is_live=False, live_status="not_live", duration=None)
    del info["url"]
    with mock_ydl_info(info):
        with pytest.raises(ValidationFailedError) as exc_info:
            item.validate()
    msg = exc_info.value.msg
    assert msg is not None and "Unable to download" in msg
    assert item.ready == "failed"


def test_live_item_transitions_back_to_normal_when_broadcast_ends():
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        item.validate()
    assert item.is_live is True

    # The broadcast ended: the URL now points to the recording (post_live).
    ended_info = live_info(is_live=False, live_status="post_live", duration=3600)
    del ended_info["url"]
    with mock_ydl_info(ended_info):
        assert item.validate() is True
    assert item.is_live is False
    assert item.duration == 3600
    assert item.stream_url == ""
    assert item.ready == "validated"

    # ... and prepare() follows the normal download path again.
    item._download = MagicMock(return_value=True)
    item.prepare()
    item._download.assert_called_once()


def test_refresh_live_stream_resolves_new_url():
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        item.validate()
    item.prepare()
    old_url = item.stream_url

    new_info = live_info(url="https://example.com/live/renewed.m3u8",
                         title="My Live Stream (updated title)")
    with mock_ydl_info(new_info):
        assert item.refresh_live_stream() is True
    assert item.stream_url == "https://example.com/live/renewed.m3u8"
    assert item.stream_url != old_url
    assert item.title == "My Live Stream (updated title)"
    assert item.ready == "yes"
    assert item.is_ready() is True


def test_refresh_live_stream_raises_when_broadcast_ended():
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        item.validate()
    item.prepare()

    ended_info = live_info(is_live=False, live_status="post_live", duration=3600)
    del ended_info["url"]
    with mock_ydl_info(ended_info):
        with pytest.raises(PreparationFailedError) as exc_info:
            item.refresh_live_stream()
    msg = exc_info.value.msg
    assert msg is not None and "not live anymore" in msg
    assert item.stream_url == ""


def test_refresh_live_stream_raises_on_extraction_error():
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        item.validate()
    item.prepare()

    err = yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden")
    with mock_ydl(err):
        with pytest.raises(PreparationFailedError):
            item.refresh_live_stream()


def test_live_item_dict_roundtrip_persists_flag_not_stream_url():
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        item.validate()
    item.prepare()

    d = item.to_dict()
    assert d["is_live"] is True
    assert "stream_url" not in d  # expiring URL must never be persisted

    restored = URLItem.from_dict(d, "/tmp/botamusique_test/", item.config, item.settings_db)
    assert restored.is_live is True
    assert restored.stream_url == ""  # re-resolved on next validate/prepare
    assert restored.duration == 0


def test_live_format_song_string_has_badge():
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        item.validate()
    item.prepare()
    assert "[LIVE]" in item.format_song_string("alice")
    assert item.display_type() == "Live"


def test_non_live_item_unaffected():
    item = make_item()
    info = {
        "duration": 212,
        "title": "Regular Track",
        "is_live": False,
        "live_status": "not_live",
    }
    with mock_ydl_info(info):
        assert item.validate() is True
    assert item.is_live is False
    assert item.duration == 212
    assert item.stream_url == ""
    assert item.display_type() == "URL"
    assert "[LIVE]" not in item.format_song_string("alice")
