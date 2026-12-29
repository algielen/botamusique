"""Bounded-resource regression tests using events and mocks only."""

import threading
from configparser import ConfigParser
from unittest.mock import MagicMock

from botamusique import command
from botamusique.constants import load_lang
from botamusique.media.cache import AUTO_RESCAN_INTERVAL_SECONDS, MusicCache
from botamusique.media.playlist import BasePlaylist
from pymumble_py3.callbacks import (
    TEXT_CALLBACK_QUEUE_SIZE,
    TEXT_CALLBACK_WORKERS,
    CallBacks,
)
from pymumble_py3.pymumble_constants import (
    PYMUMBLE_CLBK_CONNECTED,
    PYMUMBLE_CLBK_TEXTMESSAGERECEIVED,
)

load_lang("en_US")


def repeat_bot(parameter_count=1):
    config = ConfigParser()
    config.read_dict({"bot": {"max_track_playlist": "20"}})
    bot = MagicMock()
    bot.config = config
    bot.playlist.__len__.return_value = parameter_count
    music = MagicMock()
    music.format_song_string.return_value = "song"
    music.format_debug_string.return_value = "song"
    bot.playlist.current_item.return_value = music
    bot.playlist.current_index = 0
    return bot, music


def test_repeat_rejects_huge_input_before_inserting():
    bot, _ = repeat_bot()
    command.cmd_repeat(bot, "user", None, "repeat", "9" * 10000)
    bot.playlist.insert.assert_not_called()
    bot.send_msg.assert_called_once()


def test_repeat_enforces_total_playlist_capacity():
    bot, _ = repeat_bot(parameter_count=19)
    command.cmd_repeat(bot, "user", None, "repeat", "2")
    bot.playlist.insert.assert_not_called()
    assert "full" in bot.send_msg.call_args.args[0].lower()


def test_repeat_allows_bounded_insertion():
    bot, _ = repeat_bot(parameter_count=1)
    command.cmd_repeat(bot, "user", None, "repeat", "2")
    assert bot.playlist.insert.call_count == 2


def test_text_callbacks_have_fixed_daemon_workers_and_bounded_queue():
    callbacks = CallBacks()
    both_started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    started = 0
    active = 0
    max_active = 0

    def blocking_callback(_message):
        nonlocal started, active, max_active
        with lock:
            started += 1
            active += 1
            max_active = max(max_active, active)
            if started == TEXT_CALLBACK_WORKERS:
                both_started.set()
        release.wait(2)
        with lock:
            active -= 1

    callbacks.set_callback(PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, blocking_callback)
    try:
        for index in range(TEXT_CALLBACK_WORKERS):
            callbacks.call_callback(PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, index)
        assert both_started.wait(1)
        for index in range(TEXT_CALLBACK_QUEUE_SIZE + 10):
            callbacks.call_callback(PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, index)
        assert len(callbacks._text_workers) == TEXT_CALLBACK_WORKERS
        assert all(worker.daemon for worker in callbacks._text_workers)
        assert callbacks._text_queue.maxsize == TEXT_CALLBACK_QUEUE_SIZE
        assert callbacks._text_queue.qsize() <= TEXT_CALLBACK_QUEUE_SIZE
        assert callbacks._text_drop_logged
        assert max_active <= TEXT_CALLBACK_WORKERS
    finally:
        release.set()
        callbacks.shutdown()


def test_non_text_callbacks_remain_synchronous():
    callbacks = CallBacks()
    called = []
    callbacks.set_callback(PYMUMBLE_CLBK_CONNECTED, lambda: called.append("called"))
    callbacks.call_callback(PYMUMBLE_CLBK_CONNECTED)
    assert called == ["called"]
    assert callbacks._text_workers == []


def test_validation_worker_releases_lock_after_malformed_remote_metadata():
    playlist = BasePlaylist.__new__(BasePlaylist)
    playlist.validating_thread_lock = threading.Lock()
    playlist.playlist_lock = threading.RLock()
    playlist.pending_items = []
    playlist.retired = False  # __init__ is bypassed here; set every attribute _check_valid touches
    playlist.log = MagicMock()
    playlist.cache = MagicMock()
    playlist.send_channel_msg = MagicMock()
    playlist.remove_by_id = MagicMock()
    playlist.version = 0
    item = MagicMock()
    item.id = "bad-item"
    item.version = 0
    item.format_debug_string.return_value = "bad item"
    item.validate.side_effect = KeyError("missing server key")
    playlist.pending_items.append(item)

    playlist._check_valid()

    assert not playlist.validating_thread_lock.locked()
    playlist.remove_by_id.assert_called_once_with("bad-item")
    playlist.cache.free_and_delete.assert_called_once_with("bad-item")


def test_user_triggered_rescans_are_coalesced():
    cache = MusicCache.__new__(MusicCache)
    cache._auto_rescan_lock = threading.Lock()
    cache._last_auto_rescan = None
    cache.build_dir_cache = MagicMock()

    assert cache.refresh_dir_cache() is True
    assert cache.refresh_dir_cache() is False
    assert cache.build_dir_cache.call_count == 1

    cache._last_auto_rescan = -AUTO_RESCAN_INTERVAL_SECONDS
    assert cache.refresh_dir_cache() is True
    assert cache.build_dir_cache.call_count == 2
