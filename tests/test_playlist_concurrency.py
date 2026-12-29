"""Concurrency regression tests for playlist mode switches and validation.

Covers the race fixes from the issue #143 follow-up: mode rebinds copy the
old playlist under its own lock and retire it, so an in-flight validation
thread of the replaced object cannot free shared cache/library state, and
concurrent mode switches are serialized by set_playlist_mode.
"""

import threading
from types import SimpleNamespace

import pytest

from botamusique.media.item import ValidationFailedError
from botamusique.media.playlist import (
    BasePlaylist,
    get_playlist,
    set_playlist_mode,
)


@pytest.fixture(autouse=True)
def no_async_validate(monkeypatch):
    """Keep validation threads out of these tests; _check_valid is driven
    synchronously where needed."""
    monkeypatch.setattr(BasePlaylist, "async_validate", lambda self: None)


def make_bot(mock_cache, mock_settings_db, mock_music_db, mock_config, playlist):
    return SimpleNamespace(
        cache=mock_cache,
        db=mock_settings_db,
        music_db=mock_music_db,
        config=mock_config,
        send_channel_msg=lambda msg: None,
        playlist=playlist,
    )


def test_get_playlist_rebind_retires_old_and_copies_items(
    mock_cache, mock_settings_db, mock_music_db, mock_config,
    make_playlist, make_wrapper, make_radio_item,
):
    old = make_playlist()
    wrapper = make_wrapper(make_radio_item())
    old.append(wrapper)

    new = get_playlist(
        "repeat", mock_cache, mock_settings_db, mock_music_db, mock_config, None, old
    )

    assert old.retired is True
    assert new.retired is False
    assert new.mode == "repeat"
    assert list(new) == [wrapper]


def test_get_playlist_copy_waits_for_old_playlist_lock(
    mock_cache, mock_settings_db, mock_music_db, mock_config,
    make_playlist, make_wrapper, make_radio_item,
):
    """The rebind copy must hold the OLD playlist's lock: while the test
    holds it, a rebind in another thread cannot proceed."""
    old = make_playlist()
    old.append(make_wrapper(make_radio_item()))

    started = threading.Event()
    done = threading.Event()
    result = {}

    def swap():
        started.set()
        result["new"] = get_playlist(
            "repeat", mock_cache, mock_settings_db, mock_music_db, mock_config, None, old
        )
        done.set()

    old.playlist_lock.acquire()
    try:
        thread = threading.Thread(target=swap, daemon=True)
        thread.start()
        assert started.wait(5)
        assert not done.wait(0.3), "rebind copy did not wait for the old playlist lock"
    finally:
        old.playlist_lock.release()

    assert done.wait(5)
    thread.join(timeout=5)
    assert result["new"].mode == "repeat"
    assert old.retired is True


def test_retired_validator_stops_before_touching_shared_state(
    mock_cache, mock_settings_db, mock_music_db, mock_config,
    make_playlist, make_wrapper, make_radio_item, monkeypatch,
):
    pl = make_playlist()
    wrapper = make_wrapper(make_radio_item())
    pl.append(wrapper)
    pl.retired = True

    pl._check_valid()

    assert list(pl) == [wrapper]
    assert wrapper.id in pl.cache
    assert pl.pending_items == [wrapper]
    pl.music_db.delete_music.assert_not_called()


def test_retirement_during_validation_skips_free(
    mock_cache, mock_settings_db, mock_music_db, mock_config,
    make_playlist, make_wrapper, make_radio_item, monkeypatch,
):
    """Retirement landing while validate() is in flight must still prevent
    the failure path from freeing shared state (the except-branch re-check)."""
    pl = make_playlist()
    wrapper = make_wrapper(make_radio_item())
    pl.append(wrapper)

    def fail_and_retire():
        pl.retired = True
        raise ValidationFailedError("boom")

    monkeypatch.setattr(wrapper, "validate", fail_and_retire)

    pl._check_valid()

    assert list(pl) == [wrapper]
    assert wrapper.id in pl.cache
    pl.music_db.delete_music.assert_not_called()


def test_active_validator_still_removes_failed_item(
    mock_cache, mock_settings_db, mock_music_db, mock_config,
    make_playlist, make_wrapper, make_radio_item, monkeypatch,
):
    """Control: without retirement the failure path keeps its old behavior."""
    pl = make_playlist()
    wrapper = make_wrapper(make_radio_item())
    pl.append(wrapper)

    def fail():
        raise ValidationFailedError("boom")

    monkeypatch.setattr(wrapper, "validate", fail)

    pl._check_valid()

    assert list(pl) == []
    assert wrapper.id not in pl.cache


def test_set_playlist_mode_swaps_and_retires(
    mock_cache, mock_settings_db, mock_music_db, mock_config,
    make_playlist, make_wrapper, make_radio_item,
):
    old = make_playlist()
    wrapper = make_wrapper(make_radio_item())
    old.append(wrapper)
    bot = make_bot(mock_cache, mock_settings_db, mock_music_db, mock_config, old)

    set_playlist_mode(bot, "repeat")

    assert bot.playlist is not old
    assert bot.playlist.mode == "repeat"
    assert old.retired is True
    assert list(bot.playlist) == [wrapper]


def test_concurrent_mode_switches_keep_items_consistent(
    mock_cache, mock_settings_db, mock_music_db, mock_config,
    make_playlist, make_wrapper, make_radio_item,
):
    old = make_playlist()
    wrappers = [make_wrapper(make_radio_item(url=f"http://example.com/{i}")) for i in range(3)]
    for wrapper in wrappers:
        old.append(wrapper)
    bot = make_bot(mock_cache, mock_settings_db, mock_music_db, mock_config, old)

    barrier = threading.Barrier(2)
    errors = []

    def swap(mode):
        try:
            barrier.wait()
            set_playlist_mode(bot, mode)
        except Exception as error:  # surfaced via the assert below
            errors.append(error)

    threads = [
        threading.Thread(target=swap, args=(mode,)) for mode in ("repeat", "random")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors
    final = bot.playlist
    assert final.mode in ("repeat", "random")
    assert final.retired is False
    assert old.retired is True
    assert len(final) == 3
    assert len({wrapper.id for wrapper in final}) == 3
