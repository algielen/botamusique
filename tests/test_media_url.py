"""Tests for URLItem error reporting, incl. DRM-protected content."""

import os
from configparser import ConfigParser
from unittest.mock import MagicMock, patch

import pytest
import requests
import yt_dlp

from botamusique.constants import load_lang
from botamusique.media.item import PreparationFailedError, ValidationFailedError
from botamusique.media.url import URLItem
from botamusique.media.url_from_playlist import PlaylistURLItem

load_lang("en_US")

# Captured at import time, before the conftest autouse fixture replaces the
# probe with a no-network stub; probe tests restore it via monkeypatch.
_REAL_PROBE = URLItem._probe_stream_url


def make_item(url="https://soundcloud.com/artist/track", extra_config=None):
    config = ConfigParser()
    config.add_section("bot")
    config.set("bot", "tmp_folder", "/tmp/botamusique_test/")
    config.set("bot", "tmp_folder_max_size", "10")
    config.set("bot", "max_track_duration", "60")
    config.set("bot", "download_attempts", "1")
    if extra_config:
        for key, value in extra_config.items():
            config.set("bot", key, value)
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
    with mock_ydl(err), pytest.raises(ValidationFailedError) as exc_info:
        item.validate()
    msg = exc_info.value.msg
    assert msg is not None and "DRM-protected" in msg
    assert item.ready == "failed"


def test_validate_generic_error_message():
    item = make_item()
    err = yt_dlp.utils.DownloadError("HTTP Error 404: Not Found")
    with mock_ydl(err), pytest.raises(ValidationFailedError) as exc_info:
        item.validate()
    msg = exc_info.value.msg
    assert msg is not None and "Unable to download" in msg
    assert item.ready == "failed"


def test_prepare_drm_error_message():
    item = make_item()
    item.ready = "validated"
    err = yt_dlp.utils.DownloadError("[youtube] abc: This video is DRM protected")
    with mock_ydl(err), pytest.raises(PreparationFailedError) as exc_info:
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


def vod_info(**overrides):
    """Info dict as yt-dlp returns it for a regular (non-live) video,
    without a 'format' option (no top-level 'url', formats list present)."""
    info = {
        "duration": 635,
        "title": "Regular Video",
        "is_live": False,
        "live_status": "not_live",
        "formats": [
            {"format_id": "139", "url": "https://example.com/139.m4a", "abr": 48.8,
             "acodec": "mp4a.40.5", "vcodec": "none", "protocol": "https",
             "http_headers": {"User-Agent": "test-agent"}},
            {"format_id": "250", "url": "https://example.com/250.webm", "abr": 65.4,
             "acodec": "opus", "vcodec": "none", "protocol": "https"},
            {"format_id": "140", "url": "https://example.com/140.m4a", "abr": 129.5,
             "acodec": "mp4a.40.2", "vcodec": "none", "protocol": "https"},
            {"format_id": "251", "url": "https://example.com/251.webm", "abr": 128.7,
             "acodec": "opus", "vcodec": "none", "protocol": "https"},
            # video+audio combined format: must not be picked for audio
            {"format_id": "18", "url": "https://example.com/18.mp4", "abr": None,
             "acodec": "mp4a.40.2", "vcodec": "avc1.42001E", "protocol": "https"},
        ],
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
    with mock_ydl_info(info), pytest.raises(ValidationFailedError) as exc_info:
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
    with mock_ydl_info(info), pytest.raises(ValidationFailedError) as exc_info:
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
    with mock_ydl_info(info), pytest.raises(ValidationFailedError) as exc_info:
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
    with (
        mock_ydl_info(ended_info),
        pytest.raises(PreparationFailedError) as exc_info,
    ):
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
    with mock_ydl(err), pytest.raises(PreparationFailedError):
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


# -----------------------
# VOD streaming (option B)
# -----------------------

def test_vod_stream_mode_when_enabled():
    item = make_item("https://www.youtube.com/watch?v=vod123",
                     extra_config={"stream_urls": "true", "stream_urls_cache": "false"})
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.is_live is False
    assert item.stream_vod is True
    assert item.duration == 635  # real duration kept (max_track_duration applies)
    # no bitrate target: manual best-audio pick (highest abr = 140)
    assert item.stream_url == "https://example.com/140.m4a"
    assert item.prefers_stream() is True

    assert item.prepare() is True
    assert item.ready == "yes"
    assert item.is_ready() is True
    assert item.uri() == "https://example.com/140.m4a"


def test_vod_stream_mode_off_by_default():
    item = make_item("https://www.youtube.com/watch?v=vod123")
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.stream_vod is False
    assert item.stream_url == ""
    assert item.prefers_stream() is False
    assert item.uri() == item.path


def test_vod_stream_prefers_cache_file_once_downloaded():
    item = make_item("https://www.youtube.com/watch?v=vod123",
                     extra_config={"stream_urls": "true", "stream_urls_cache": "false"})
    with mock_ydl_info(vod_info()):
        item.validate()
    item.prepare()
    assert item.prefers_stream() is True
    with patch("botamusique.media.url.os.path.exists", return_value=True):
        assert item.prefers_stream() is False
        assert item.uri() == item.path
        assert item.is_ready() is True


def test_vod_stream_dict_roundtrip_persists_mode():
    item = make_item("https://www.youtube.com/watch?v=vod123",
                     extra_config={"stream_urls": "true", "stream_urls_cache": "false"})
    with mock_ydl_info(vod_info()):
        item.validate()
    item.prepare()
    d = item.to_dict()
    assert d["stream_vod"] is True
    assert "stream_url" not in d
    restored = URLItem.from_dict(d, "/tmp/botamusique_test/", item.config, item.settings_db)
    assert restored.stream_vod is True
    assert restored.stream_url == ""


def test_vod_stream_refresh_stream_url():
    item = make_item("https://www.youtube.com/watch?v=vod123",
                     extra_config={"stream_urls": "true", "stream_urls_cache": "false"})
    with mock_ydl_info(vod_info()):
        item.validate()
    item.prepare()
    old_url = item.stream_url

    new_info = vod_info(formats=[
        {"format_id": "140", "url": "https://example.com/renewed.m4a", "abr": 129.5,
         "acodec": "mp4a.40.2", "vcodec": "none", "protocol": "https"},
    ])
    with mock_ydl_info(new_info):
        assert item.refresh_stream_url() is True
    assert item.stream_url == "https://example.com/renewed.m4a"
    assert item.stream_url != old_url
    assert item.ready == "yes"


def test_vod_stream_refresh_fails_cleanly_on_error():
    item = make_item("https://www.youtube.com/watch?v=vod123",
                     extra_config={"stream_urls": "true", "stream_urls_cache": "false"})
    with mock_ydl_info(vod_info()):
        item.validate()
    item.prepare()
    err = yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden")
    with mock_ydl(err), pytest.raises(PreparationFailedError):
        item.refresh_stream_url()


def test_vod_stream_cache_starts_background_download():
    item = make_item("https://www.youtube.com/watch?v=vod123",
                     extra_config={"stream_urls": "true", "stream_urls_cache": "true"})
    with mock_ydl_info(vod_info()):
        item.validate()
    with patch("botamusique.media.url.threading.Thread") as mock_thread:
        assert item.prepare() is True
    mock_thread.assert_called_once()
    assert mock_thread.call_args.kwargs["target"] == item._download_to_cache
    assert mock_thread.call_args.kwargs["daemon"] is True
    mock_thread.return_value.start.assert_called_once()


def test_vod_stream_cache_enabled_by_default():
    # stream_urls_cache defaults to True: matches the classic
    # download-then-cache behavior for regular videos.
    item = make_item("https://www.youtube.com/watch?v=vod123",
                     extra_config={"stream_urls": "true"})
    with mock_ydl_info(vod_info()):
        item.validate()
    with patch("botamusique.media.url.threading.Thread") as mock_thread:
        assert item.prepare() is True
    mock_thread.assert_called_once()
    assert mock_thread.call_args.kwargs["target"] == item._download_to_cache


def test_vod_stream_no_cache_no_background_download():
    item = make_item("https://www.youtube.com/watch?v=vod123",
                     extra_config={"stream_urls": "true", "stream_urls_cache": "false"})
    with mock_ydl_info(vod_info()):
        item.validate()
    with patch("botamusique.media.url.threading.Thread") as mock_thread:
        assert item.prepare() is True
    mock_thread.assert_not_called()


def test_live_broadcast_never_cached():
    # Even with stream_urls_cache enabled, live broadcasts (YouTube live,
    # Twitch, ...) must not be downloaded to the cache.
    item = make_item("https://www.youtube.com/watch?v=live123",
                     extra_config={"stream_urls_cache": "true"})
    with mock_ydl_info(live_info()):
        item.validate()
    assert item.is_live is True
    assert item._cache_enabled() is False
    with patch("botamusique.media.url.threading.Thread") as mock_thread:
        assert item.prepare() is True
    mock_thread.assert_not_called()


# -----------------------
# Bitrate-based format selection
# -----------------------

def test_bitrate_selection_picks_lowest_format_above_target():
    # target 50 kbps: formats above are 250 (65.4), 140 (129.5), 251 (128.7)
    # -> lowest above target = 250
    item = make_item(extra_config={"audio_bitrate": "50000"})
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.audio_format_id == "250"


def test_bitrate_selection_falls_back_to_best_when_nothing_reaches_target():
    # target 200 kbps: no format reaches it -> best available (140, 129.5)
    item = make_item(extra_config={"audio_bitrate": "200000"})
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.audio_format_id == "140"


def test_bitrate_selection_ignores_video_formats():
    # format 18 has audio+video and no abr: never selected
    item = make_item(extra_config={"audio_bitrate": "1000"})
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.audio_format_id == "139"  # lowest abr above 1 kbps, audio-only


def test_no_bitrate_target_keeps_legacy_behavior():
    item = make_item()  # no audio_bitrate config -> 0 -> unknown
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.audio_format_id is None


def test_bitrate_selection_drives_stream_url():
    item = make_item(extra_config={"stream_urls": "true", "audio_bitrate": "50000"})
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.audio_format_id == "250"
    assert item.stream_url == "https://example.com/250.webm"


def test_download_uses_bitrate_selected_format():
    item = make_item(extra_config={"audio_bitrate": "50000"})
    with mock_ydl_info(vod_info()):
        item.validate()
    assert item.audio_format_id == "250"
    item.ready = "validated"
    err = yt_dlp.utils.DownloadError("boom")
    with mock_ydl(err) as mocked, pytest.raises(PreparationFailedError):
        item.prepare()
    ydl_opts = mocked.call_args[0][0]
    assert ydl_opts["format"] == "250"


def test_download_legacy_format_without_bitrate_target():
    item = make_item()
    with mock_ydl_info(vod_info()):
        item.validate()
    assert item.audio_format_id is None
    item.ready = "validated"
    err = yt_dlp.utils.DownloadError("boom")
    with mock_ydl(err) as mocked, pytest.raises(PreparationFailedError):
        item.prepare()
    ydl_opts = mocked.call_args[0][0]
    assert ydl_opts["format"] == "bestaudio/best"


# -----------------------
# Stream URL probing (PO-token 403s)
# -----------------------

def test_probe_stream_url_accepts_2xx_and_rejects_403(monkeypatch):
    monkeypatch.setattr(URLItem, "_probe_stream_url", _REAL_PROBE)
    item = make_item()
    seen_headers = []

    class FakeResponse:
        def __init__(self, status):
            self.status_code = status
        def close(self):
            pass

    def fake_get(url, headers=None, timeout=None, stream=None):
        seen_headers.append(dict(headers or {}))
        return FakeResponse(206 if "good" in url else 403)

    monkeypatch.setattr("botamusique.media.url.requests.get", fake_get)
    assert item._probe_stream_url("https://x/good", {"User-Agent": "ua"}) is True
    assert item._probe_stream_url("https://x/bad", {}) is False
    # the probe sends the ffmpeg headers plus a Range header
    assert seen_headers[0]["User-Agent"] == "ua"
    assert seen_headers[0]["Range"] == "bytes=0-1023"


def test_probe_stream_url_returns_false_on_network_error(monkeypatch):
    monkeypatch.setattr(URLItem, "_probe_stream_url", _REAL_PROBE)
    item = make_item()

    def fake_get(*args, **kwargs):
        raise requests.ConnectionError("down")

    monkeypatch.setattr("botamusique.media.url.requests.get", fake_get)
    assert item._probe_stream_url("https://x/any", {}) is False


def test_select_stream_skips_403_formats(monkeypatch):
    """TVHTML5-style formats 403 for ffmpeg: the next working candidate wins."""
    item = make_item(extra_config={"stream_urls": "true", "audio_bitrate": "50000"})

    def fake_probe(self, url, headers):
        # 250/251/140 are the TVHTML5-style formats in vod_info()
        return not any(tag in url for tag in ("250.webm", "251.webm", "140.m4a"))

    monkeypatch.setattr(URLItem, "_probe_stream_url", fake_probe)
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    # bitrate pick was 250 (65.4 kbps) but it 403s -> next working: 139
    assert item.audio_format_id == "250"
    assert item.stream_url == "https://example.com/139.m4a"
    assert item.stream_vod is True


def test_vod_falls_back_to_pipe_mode_when_nothing_streamable(monkeypatch):
    """No format probes OK (all PO-token protected): yt-dlp pipe mode fallback.

    Pipe mode keeps streaming (yt-dlp fetches the media and owns the
    source-specific behavior) instead of downloading the whole file first.
    """
    monkeypatch.setattr(URLItem, "_probe_stream_url", lambda self, url, headers: False)
    item = make_item(extra_config={"stream_urls": "true", "audio_bitrate": "50000",
                                   "stream_urls_cache": "false"})
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.stream_vod is False
    assert item.pipe_mode is True
    assert item.stream_url == ""
    assert item.duration == 635
    assert item.ready == "validated"
    assert item.prefers_stream() is True
    assert item.is_ready() is False  # not prepared yet
    assert item.prepare() is True
    assert item.is_ready() is True


def test_live_falls_back_to_pipe_mode_when_nothing_streamable(monkeypatch):
    """Live broadcast with no probeable direct URL: pipe mode, not an error."""
    monkeypatch.setattr(URLItem, "_probe_stream_url", lambda self, url, headers: False)
    item = make_item()
    with mock_ydl_info(live_info()):
        assert item.validate() is True
    assert item.is_live is True
    assert item.pipe_mode is True
    assert item.stream_url == ""
    assert item.prepare() is True  # no live_ended error
    assert item.is_ready() is True
    assert item.prefers_stream() is True
    assert item.uri() == item.url  # page URL, only meaningful for logs


def test_refresh_stream_url_falls_back_to_pipe_mode(monkeypatch):
    """VOD direct stream whose URLs stop probing OK: refresh switches to pipe."""
    item = make_item(extra_config={"stream_urls": "true", "stream_urls_cache": "false",
                                   "audio_bitrate": "50000"})
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.stream_vod is True and item.pipe_mode is False

    monkeypatch.setattr(URLItem, "_probe_stream_url", lambda self, url, headers: False)
    with mock_ydl_info(vod_info()):
        assert item.refresh_stream_url() is True  # no PreparationFailedError
    assert item.pipe_mode is True
    assert item.stream_vod is False
    assert item.stream_url == ""
    assert item.is_ready() is True


def test_refresh_live_stream_falls_back_to_pipe_mode(monkeypatch):
    """Live refresh: still live but nothing probeable -> pipe mode; ended -> error."""
    item = make_item()
    with mock_ydl_info(live_info()):
        assert item.validate() is True
    assert item.is_live is True and item.pipe_mode is False

    monkeypatch.setattr(URLItem, "_probe_stream_url", lambda self, url, headers: False)
    with mock_ydl_info(live_info()):
        assert item.refresh_live_stream() is True
    assert item.pipe_mode is True
    assert item.stream_url == ""

    # A broadcast that actually ended still raises live_ended.
    with (
        mock_ydl_info(live_info(is_live=False, live_status="not_live")),
        pytest.raises(PreparationFailedError),
    ):
        item.refresh_live_stream()


def test_validate_recovers_from_pipe_mode_to_direct_stream(monkeypatch):
    """Re-validation re-probes: pipe mode is a fallback, not a permanent state."""
    item = make_item(extra_config={"stream_urls": "true", "stream_urls_cache": "false",
                                   "audio_bitrate": "50000"})
    monkeypatch.setattr(URLItem, "_probe_stream_url", lambda self, url, headers: False)
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.pipe_mode is True

    monkeypatch.setattr(URLItem, "_probe_stream_url", lambda self, url, headers: True)
    with mock_ydl_info(vod_info()):
        assert item.validate() is True
    assert item.pipe_mode is False
    assert item.stream_vod is True
    assert item.stream_url != ""


def test_pipe_mode_not_persisted_in_from_dict():
    """Pipe mode is runtime state, re-derived on the next validate()."""
    item = make_item(extra_config={"stream_urls": "true", "stream_urls_cache": "false"})
    item.pipe_mode = True
    restored = URLItem.from_dict(
        {"id": item.id, "url": item.url, "title": "t", "duration": 1, "thumbnail": "",
         "keywords": "", "path": item.path, "ready": "yes", "version": 1, "tags": [],
         "type": "url", "is_live": False, "stream_vod": False},
        "/tmp/botamusique_test/", item.config, item.settings_db)
    assert restored.pipe_mode is False


def multi_dub_info(**overrides):
    """Info dict for a video with YouTube auto-dub audio tracks.

    Mirrors the real structure observed on auto-dubbed videos: every dubbed
    language is a separate format (format_id suffix per track), the original
    track carries the video's language, and dubs can have lower OR higher
    bitrates than the original.
    """
    info = {
        "duration": 635,
        "title": "Multi-track Video",
        "is_live": False,
        "live_status": "not_live",
        "language": "en-US",
        "formats": [
            # dub above target with LOWER abr than the original above target
            {"format_id": "140-0", "url": "https://example.com/140-0.m4a", "abr": 80.0,
             "language": "fr-FR", "acodec": "mp4a.40.2", "vcodec": "none", "protocol": "https"},
            # original above target
            {"format_id": "251-18", "url": "https://example.com/251-18.webm", "abr": 107.5,
             "language": "en-US", "acodec": "opus", "vcodec": "none", "protocol": "https"},
            # original below target
            {"format_id": "139-18", "url": "https://example.com/139-18.m4a", "abr": 48.8,
             "language": "en-US", "acodec": "mp4a.40.5", "vcodec": "none", "protocol": "https"},
            # dub below target, early in list order (the bitrate-only trap)
            {"format_id": "139-0", "url": "https://example.com/139-0.m4a", "abr": 48.8,
             "language": "ar", "acodec": "mp4a.40.5", "vcodec": "none", "protocol": "https"},
            # dub above target with the highest abr
            {"format_id": "251-0", "url": "https://example.com/251-0.webm", "abr": 130.0,
             "language": "de-DE", "acodec": "opus", "vcodec": "none", "protocol": "https"},
        ],
    }
    info.update(overrides)
    return info


def test_audio_lang_rank():
    info = {"language": "en-US"}
    assert URLItem._audio_lang_rank(info, {"language": "en-US"}) == 0
    assert URLItem._audio_lang_rank(info, {"language": "en"}) == 0       # base match
    assert URLItem._audio_lang_rank(info, {"language": "en-GB"}) == 0    # base match
    assert URLItem._audio_lang_rank(info, {"language": "fr-FR"}) == 2
    assert URLItem._audio_lang_rank(info, {}) == 1                        # unknown language
    # No original language known -> no ranking possible, all equal
    assert URLItem._audio_lang_rank({}, {"language": "fr-FR"}) == 0
    assert URLItem._audio_lang_rank({"language": None}, {"language": "x"}) == 0


def test_select_audio_format_prefers_original_language_over_bitrate():
    """A dub with a better bitrate match must not beat the original track."""
    # Target 76.4k: the French dub (80k) is the closest above target, but the
    # original English track (107.5k) must win on language.
    item = make_item(extra_config={"audio_bitrate": "76400"})
    assert item._select_audio_format(multi_dub_info()) == "251-18"

    # Target 115k: nothing original reaches it; the original below target
    # (107.5k) must still beat the German dub above target (130k).
    item = make_item(extra_config={"audio_bitrate": "115000"})
    assert item._select_audio_format(multi_dub_info()) == "251-18"


def test_stream_candidates_prefer_original_language():
    """Candidate order: chosen original first, then originals, then dubs."""
    item = make_item(extra_config={"stream_urls": "true", "stream_urls_cache": "false",
                                   "audio_bitrate": "76400"})
    info = multi_dub_info()
    item.audio_format_id = item._select_audio_format(info)
    assert item.audio_format_id == "251-18"

    candidates = item._stream_candidates(info)
    urls = [url for url, _headers in candidates]
    assert urls == [
        "https://example.com/251-18.webm",  # chosen (original, above target)
        "https://example.com/139-18.m4a",   # original below target, before any dub
        "https://example.com/140-0.m4a",    # dubs after all originals
        "https://example.com/251-0.webm",
        "https://example.com/139-0.m4a",
    ]


def test_validate_on_multi_dub_video_selects_original_track():
    """End to end at item level: validate picks the original-language track."""
    item = make_item(extra_config={"stream_urls": "true", "stream_urls_cache": "false",
                                   "audio_bitrate": "76400"})
    with mock_ydl_info(multi_dub_info()):
        assert item.validate() is True
    assert item.audio_format_id == "251-18"
    assert item.stream_vod is True
    assert item.stream_url == "https://example.com/251-18.webm"


def test_cache_path_uses_join_without_trailing_separator():
    """Regression: cache paths were built by string concatenation, so a
    tmp_folder without a trailing separator produced mangled paths outside
    the cache directory."""
    item = make_item()
    no_sep = URLItem(item.url, "/tmp/botamusique_test", item.config, item.settings_db)
    assert no_sep.path == os.path.join("/tmp/botamusique_test", no_sep.id)
    with_sep = URLItem(item.url, "/tmp/botamusique_test/", item.config, item.settings_db)
    assert with_sep.path == "/tmp/botamusique_test/" + with_sep.id


def test_from_dict_preserves_cache_path_inside_tmp_folder():
    item = make_item()
    d = item.to_dict()
    d["path"] = os.path.join("/tmp/botamusique_test/", item.id)
    restored = URLItem.from_dict(d, "/tmp/botamusique_test/", item.config, item.settings_db)
    assert restored.path == d["path"]


def test_from_dict_normalizes_foreign_cache_path():
    """A stored path outside tmp_folder (old config, or another deployment
    sharing the database) is unusable; restore falls back to the canonical
    cache path so the item is treated as not downloaded."""
    item = make_item()
    d = item.to_dict()
    d["path"] = os.path.join("/tmp/somewhere_else/", item.id)
    restored = URLItem.from_dict(d, "/tmp/botamusique_test/", item.config, item.settings_db)
    assert restored.path == os.path.join("/tmp/botamusique_test/", item.id)


def test_from_dict_normalizes_missing_cache_path():
    item = make_item()
    d = item.to_dict()
    d["path"] = None
    restored = URLItem.from_dict(d, "/tmp/botamusique_test/", item.config, item.settings_db)
    assert restored.path == os.path.join("/tmp/botamusique_test/", item.id)


def test_foreign_cache_path_self_heals_via_is_ready(tmp_path):
    """End to end at item level: a restored item whose stored path is foreign
    is treated as not cached, so the bot re-downloads instead of failing at
    launch with UnsafePath."""
    folder = str(tmp_path) + os.sep
    item = make_item()
    fresh = URLItem("https://soundcloud.com/artist/other-track", folder, item.config, item.settings_db)
    d = fresh.to_dict()
    d["ready"] = "yes"
    d["path"] = os.path.join(str(tmp_path.parent), "outside", fresh.id)
    restored = URLItem.from_dict(d, folder, item.config, item.settings_db)
    assert restored.path == os.path.join(folder, fresh.id)
    assert not os.path.exists(restored.path)
    assert restored.is_ready() is False
    assert restored.ready == "validated"


def test_playlist_item_from_dict_initializes_pipe_mode():
    """Regression: PlaylistURLItem.from_dict never set pipe_mode, so a
    playlist item restored from the database crashed with AttributeError as
    soon as validate()/prefers_stream() touched the missing attribute."""
    item = make_item()
    pl = PlaylistURLItem(
        "https://soundcloud.com/artist/track", "Title",
        "https://soundcloud.com/artist/sets/1", "Set",
        "/tmp/botamusique_test/", item.config, item.settings_db,
    )
    restored = PlaylistURLItem.from_dict(
        pl.to_dict(), "/tmp/botamusique_test/", item.config, item.settings_db
    )
    assert restored.pipe_mode is False
    assert restored.prefers_stream() is False
