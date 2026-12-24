"""Tests for MumbleBot helpers in mumbleBot.py."""
from unittest.mock import MagicMock, patch

import pytest

from botamusique.constants import load_lang
from botamusique.media.cache import ItemNotCachedError
from botamusique.media.item import PreparationFailedError
from botamusique.media.url import URLItem
from botamusique.mumbleBot import (
    LIVE_MAX_CONSECUTIVE_RECONNECTS,
    MumbleBot,
)
from test_media_url import make_item, mock_ydl_info, live_info, vod_info

load_lang("en_US")


def test_myself_property_reads_pymumble_users_myself():
    bot = MagicMock()
    bot.mumble.users.myself = {"name": "botamusique"}
    assert MumbleBot.myself.fget(bot) == {"name": "botamusique"}


def test_myself_property_raises_when_not_connected():
    bot = MagicMock()
    bot.mumble.users.myself = None
    with pytest.raises(RuntimeError, match="not connected"):
        MumbleBot.myself.fget(bot)


# -----------------------
# Stream reconnect (live + VOD streaming)
# -----------------------

def make_live_wrapper():
    """A CachedItemWrapper-like mock around a validated live URLItem."""
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        item.validate()
    item.prepare()
    wrapper = MagicMock()
    wrapper.item.return_value = item
    wrapper.id = item.id
    return wrapper, item


def make_vod_wrapper():
    """A wrapper around a validated VOD-streaming URLItem (stream_urls on)."""
    item = make_item("https://www.youtube.com/watch?v=vod123",
                     extra_config={"stream_urls": "true", "stream_urls_cache": "false"})
    with mock_ydl_info(vod_info()):
        item.validate()
    item.prepare()
    wrapper = MagicMock()
    wrapper.item.return_value = item
    wrapper.id = item.id
    return wrapper, item


def make_bot(**attrs):
    bot = MagicMock()
    bot.read_pcm_size = 0
    bot.stereo = True
    bot.wait_for_ready = False
    bot.live_reconnect_blocked = False
    bot._live_reconnect_attempts = 0
    bot.playhead = 0.0
    for k, v in attrs.items():
        setattr(bot, k, v)
    return bot


def test_is_stream_item():
    wrapper, item = make_live_wrapper()
    assert MumbleBot._is_stream_item(wrapper) is True

    item.is_live = False
    assert MumbleBot._is_stream_item(wrapper) is False

    item.stream_vod = True
    assert MumbleBot._is_stream_item(wrapper) is True

    wrapper.item.side_effect = ItemNotCachedError("gone")
    assert MumbleBot._is_stream_item(wrapper) is False


def test_try_relaunch_stream_live_success():
    wrapper, item = make_live_wrapper()
    bot = make_bot()
    bot.playlist.current_item.return_value = wrapper
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_stream(bot, wrapper) is True
    item.refresh_live_stream.assert_called_once()
    bot.launch_music.assert_called_once_with(wrapper, 0.0, announce=False)
    bot.playlist.remove_by_id.assert_not_called()
    assert bot._live_reconnect_attempts == 1


def test_try_relaunch_stream_resets_counter_after_sustained_playback():
    wrapper, item = make_live_wrapper()
    # 60 s of stereo PCM played since launch: failure counts as "not quick"
    bot = make_bot(read_pcm_size=60 * 48000 * 2 * 2, _live_reconnect_attempts=4)
    bot.playlist.current_item.return_value = wrapper
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_stream(bot, wrapper) is True
    assert bot._live_reconnect_attempts == 1  # reset, then incremented


def test_try_relaunch_stream_gives_up_after_max_consecutive_failures():
    wrapper, item = make_live_wrapper()
    bot = make_bot(_live_reconnect_attempts=LIVE_MAX_CONSECUTIVE_RECONNECTS)
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_stream(bot, wrapper) is False
    item.refresh_live_stream.assert_not_called()
    bot.send_channel_msg.assert_called_once()
    bot.playlist.remove_by_id.assert_called_once_with(wrapper.id)
    bot.cache.free_and_delete.assert_called_once_with(wrapper.id)
    bot.launch_music.assert_not_called()
    assert bot._live_reconnect_attempts == 0


def test_try_relaunch_stream_removes_item_when_broadcast_ended():
    wrapper, item = make_live_wrapper()
    bot = make_bot()
    item.refresh_live_stream = MagicMock(
        side_effect=PreparationFailedError("not live anymore"))

    assert MumbleBot._try_relaunch_stream(bot, wrapper) is False
    bot.send_channel_msg.assert_called_once_with("not live anymore")
    bot.playlist.remove_by_id.assert_called_once_with(wrapper.id)
    bot.launch_music.assert_not_called()


def test_try_relaunch_stream_does_not_override_user_intent():
    wrapper, item = make_live_wrapper()
    bot = make_bot(live_reconnect_blocked=True)  # user skipped/stopped meanwhile
    bot.playlist.current_item.return_value = wrapper
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_stream(bot, wrapper) is False
    bot.launch_music.assert_not_called()
    bot.playlist.remove_by_id.assert_not_called()


def test_try_relaunch_stream_aborts_if_item_no_longer_current():
    wrapper, item = make_live_wrapper()
    bot = make_bot()
    bot.playlist.current_item.return_value = MagicMock()  # user pointed elsewhere
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_stream(bot, wrapper) is False
    bot.launch_music.assert_not_called()
    bot.playlist.remove_by_id.assert_not_called()


def test_try_relaunch_stream_vod_resumes_from_playhead():
    wrapper, item = make_vod_wrapper()
    bot = make_bot(playhead=123.0)
    bot.playlist.current_item.return_value = wrapper
    item.refresh_stream_url = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_stream(bot, wrapper) is True
    item.refresh_stream_url.assert_called_once()
    bot.launch_music.assert_called_once_with(wrapper, 123.0, announce=False)
    assert bot.playhead == 123.0


def test_try_relaunch_stream_vod_natural_end_returns_false():
    wrapper, item = make_vod_wrapper()
    # playhead reached the end of the media: natural track end, no reconnect
    bot = make_bot(playhead=item.duration - 1.0)
    item.refresh_stream_url = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_stream(bot, wrapper) is False
    item.refresh_stream_url.assert_not_called()
    bot.launch_music.assert_not_called()
    bot.playlist.remove_by_id.assert_not_called()


def test_try_relaunch_stream_vod_uses_cache_file_when_present():
    wrapper, item = make_vod_wrapper()
    bot = make_bot(playhead=50.0)
    bot.playlist.current_item.return_value = wrapper
    item.refresh_stream_url = MagicMock(return_value=True)
    with patch("botamusique.mumbleBot.os.path.exists", return_value=True):
        assert MumbleBot._try_relaunch_stream(bot, wrapper) is True
    # no re-resolution needed: resume from the local cache file
    item.refresh_stream_url.assert_not_called()
    bot.launch_music.assert_called_once_with(wrapper, 50.0, announce=False)


# -----------------------
# Regression: one-shot deletion bug
# -----------------------

def test_current_stream_item_no_side_effect_on_fresh_append(make_playlist, make_wrapper, mock_cache):
    """Regression test: the loop's death block must not call
    playlist.current_item() while current_index == -1. OneshotPlaylist.
    current_item() sets current_index = 0 as a side effect, and the loop's
    next() then deletes the freshly added item in one-shot mode and frees it
    from the cache -> ItemNotCachedError in the command thread."""
    pl = make_playlist()
    item = make_item("https://www.youtube.com/watch?v=live123")
    with mock_ydl_info(live_info()):
        item.validate()
    item.prepare()
    wrapper = make_wrapper(item)
    pl.append(wrapper)
    assert pl.current_index == -1

    bot = make_bot()
    bot.playlist = pl
    bot._is_stream_item = MumbleBot._is_stream_item

    # nothing has started: no reconnect candidate, and no side effect
    assert MumbleBot._current_stream_item(bot) is None
    assert pl.current_index == -1
    assert len(pl) == 1
    assert item.id in mock_cache

    # original behavior preserved: next() starts the item without deleting it
    assert pl.next() is wrapper
    assert len(pl) == 1
    assert pl.current_index == 0

    # now that it is "playing", a live item is a reconnect candidate
    assert MumbleBot._current_stream_item(bot) is wrapper


def test_oneshot_current_item_side_effect_documents_the_bug(make_playlist, make_wrapper, mock_cache):
    """Documents the side effect the guard in _current_stream_item protects
    against: current_item() mutates current_index, and next() then deletes
    the item (one-shot semantics) and frees it from the cache."""
    from test_media_playlist import _radio_item

    pl = make_playlist()
    item = _radio_item(0)
    wrapper = make_wrapper(item)
    pl.append(wrapper)
    assert pl.current_index == -1

    pl.current_item()  # side effect: current_index becomes 0
    assert pl.current_index == 0

    assert pl.next() is None  # next() deleted the item...
    assert len(pl) == 0
    assert item.id not in mock_cache  # ...and freed it from the cache
