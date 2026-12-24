"""Tests for MumbleBot helpers in mumbleBot.py."""
from unittest.mock import MagicMock

import pytest

from botamusique.constants import load_lang
from botamusique.media.cache import ItemNotCachedError
from botamusique.media.item import PreparationFailedError
from botamusique.media.url import URLItem
from botamusique.mumbleBot import (
    LIVE_MAX_CONSECUTIVE_RECONNECTS,
    MumbleBot,
)
from test_media_url import make_item, mock_ydl_info, live_info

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
# Live stream reconnect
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


def make_bot(**attrs):
    bot = MagicMock()
    bot.read_pcm_size = 0
    bot.stereo = True
    bot.wait_for_ready = False
    bot.live_reconnect_blocked = False
    bot._live_reconnect_attempts = 0
    for k, v in attrs.items():
        setattr(bot, k, v)
    return bot


def test_is_live_item():
    wrapper, item = make_live_wrapper()
    assert MumbleBot._is_live_item(wrapper) is True

    item.is_live = False
    assert MumbleBot._is_live_item(wrapper) is False

    wrapper.item.side_effect = ItemNotCachedError("gone")
    assert MumbleBot._is_live_item(wrapper) is False


def test_try_relaunch_live_success():
    wrapper, item = make_live_wrapper()
    bot = make_bot()
    bot.playlist.current_item.return_value = wrapper
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_live(bot, wrapper) is True
    item.refresh_live_stream.assert_called_once()
    bot.launch_music.assert_called_once_with(wrapper, 0)
    bot.playlist.remove_by_id.assert_not_called()
    assert bot._live_reconnect_attempts == 1


def test_try_relaunch_live_resets_counter_after_sustained_playback():
    wrapper, item = make_live_wrapper()
    # 60 s of stereo PCM played since launch: failure counts as "not quick"
    bot = make_bot(read_pcm_size=60 * 48000 * 2 * 2, _live_reconnect_attempts=4)
    bot.playlist.current_item.return_value = wrapper
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_live(bot, wrapper) is True
    assert bot._live_reconnect_attempts == 1  # reset, then incremented


def test_try_relaunch_live_gives_up_after_max_consecutive_failures():
    wrapper, item = make_live_wrapper()
    bot = make_bot(_live_reconnect_attempts=LIVE_MAX_CONSECUTIVE_RECONNECTS)
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_live(bot, wrapper) is False
    item.refresh_live_stream.assert_not_called()
    bot.send_channel_msg.assert_called_once()
    bot.playlist.remove_by_id.assert_called_once_with(wrapper.id)
    bot.cache.free_and_delete.assert_called_once_with(wrapper.id)
    bot.launch_music.assert_not_called()
    assert bot._live_reconnect_attempts == 0


def test_try_relaunch_live_removes_item_when_broadcast_ended():
    wrapper, item = make_live_wrapper()
    bot = make_bot()
    item.refresh_live_stream = MagicMock(
        side_effect=PreparationFailedError("not live anymore"))

    assert MumbleBot._try_relaunch_live(bot, wrapper) is False
    bot.send_channel_msg.assert_called_once_with("not live anymore")
    bot.playlist.remove_by_id.assert_called_once_with(wrapper.id)
    bot.launch_music.assert_not_called()


def test_try_relaunch_live_does_not_override_user_intent():
    wrapper, item = make_live_wrapper()
    bot = make_bot(live_reconnect_blocked=True)  # user skipped/stopped meanwhile
    bot.playlist.current_item.return_value = wrapper
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_live(bot, wrapper) is False
    bot.launch_music.assert_not_called()
    bot.playlist.remove_by_id.assert_not_called()


def test_try_relaunch_live_aborts_if_item_no_longer_current():
    wrapper, item = make_live_wrapper()
    bot = make_bot()
    bot.playlist.current_item.return_value = MagicMock()  # user pointed elsewhere
    item.refresh_live_stream = MagicMock(return_value=True)

    assert MumbleBot._try_relaunch_live(bot, wrapper) is False
    bot.launch_music.assert_not_called()
    bot.playlist.remove_by_id.assert_not_called()
