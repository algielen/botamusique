import json
import logging
import random
import threading
import time
from collections.abc import Callable
from configparser import ConfigParser
from typing import Self

from botamusique.database import Condition, MusicDatabase, SettingsDatabase
from botamusique.media.cache import CachedItemWrapper, ItemNotCachedError, MusicCache
from botamusique.media.item import ValidationFailedError

SendMsgCallback = Callable[[str], None]
DEFAULT_MAX_TRACK_PLAYLIST = 20


class PlaylistFullError(Exception):
    """Raised before a user-driven addition exceeds the configured queue cap."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"playlist limit is {limit}")
        self.limit = limit


def max_playlist_items(config: ConfigParser) -> int:
    """Return a safe queue ceiling, including for minimal test configs."""
    try:
        value = config.getint(
            "bot", "max_track_playlist", fallback=DEFAULT_MAX_TRACK_PLAYLIST
        )
    except (AttributeError, TypeError, ValueError):
        value = DEFAULT_MAX_TRACK_PLAYLIST
    return value if isinstance(value, int) and value > 0 else DEFAULT_MAX_TRACK_PLAYLIST


def get_playlist(mode: str, cache: MusicCache, settings_db: SettingsDatabase, music_db: MusicDatabase, config: ConfigParser, send_channel_msg: SendMsgCallback | None, _list: BasePlaylist | None = None, _index: int | None = None) -> BasePlaylist:
    if _list is None:
        if mode == "one-shot":
            return OneshotPlaylist(cache, settings_db, music_db, config, send_channel_msg)
        elif mode == "repeat":
            return RepeatPlaylist(cache, settings_db, music_db, config, send_channel_msg)
        elif mode == "random":
            return RandomPlaylist(cache, settings_db, music_db, config, send_channel_msg)
        elif mode == "autoplay":
            return AutoPlaylist(cache, settings_db, music_db, config, send_channel_msg)
        raise

    # Rebind path. Copy the old playlist while holding ITS lock so a
    # concurrent audio-loop operation cannot interleave with the copy
    # (OneshotPlaylist.from_list pops items off the old list and
    # RandomPlaylist.from_list shuffles it in place). Then retire the old
    # object so its in-flight validation thread stops before touching shared
    # cache/library state (_check_valid re-checks `retired` under this same
    # lock). The new object re-validates all copied items itself, so no
    # validation work is lost.
    with _list.playlist_lock:
        index = -1
        if _list and _index is None:
            index = _list.current_index
        if mode == "one-shot":
            new_list = OneshotPlaylist(cache, settings_db, music_db, config, send_channel_msg).from_list(_list, index)
        elif mode == "repeat":
            new_list = RepeatPlaylist(cache, settings_db, music_db, config, send_channel_msg).from_list(_list, index)
        elif mode == "random":
            new_list = RandomPlaylist(cache, settings_db, music_db, config, send_channel_msg).from_list(_list, index)
        elif mode == "autoplay":
            new_list = AutoPlaylist(cache, settings_db, music_db, config, send_channel_msg).from_list(_list, index)
        else:
            raise
        _list.retired = True
    return new_list


# Serializes mode switches across all callers (web workers and the Mumble
# command thread) so two concurrent rebinds cannot orphan each other's
# validation threads or interleave their copies of the old playlist.
_swap_lock = threading.Lock()


def set_playlist_mode(bot, mode: str) -> None:
    """Atomically replace bot.playlist with a playlist of the given mode.

    The swap mutex spans the whole read-copy-assign sequence; get_playlist
    additionally holds the old playlist's lock while copying and retires it.
    """
    with _swap_lock:
        bot.playlist = get_playlist(
            mode,
            bot.cache,
            bot.db,
            bot.music_db,
            bot.config,
            bot.send_channel_msg,
            bot.playlist,
        )


class BasePlaylist(list):
    """Playlist with a current_index pointer.

    Several methods intentionally deviate from the list API (narrower
    parameter types, return values, index-based remove() instead of
    value-based): callers rely on those deviations, so the overrides carry
    ty: ignore markers instead of being "fixed" to match list's signatures.
    """
    def __init__(self, cache: MusicCache, settings_db: SettingsDatabase, music_db: MusicDatabase, config: ConfigParser, send_channel_msg: SendMsgCallback | None = None) -> None:
        super().__init__()
        self.cache = cache
        self.settings_db = settings_db
        self.music_db = music_db
        self.config = config
        self.send_channel_msg = send_channel_msg or (lambda msg: None)
        self.current_index = -1
        self.version = 0  # increase by one after each change
        self.mode = "base"  # "repeat", "random"
        self.pending_items = []
        self.log = logging.getLogger("bot")
        self.validating_thread_lock = threading.Lock()
        self.playlist_lock = threading.RLock()
        self._restoring = False
        # Set when a mode switch replaces this object (see get_playlist).
        # The in-flight validation thread must then stop before touching
        # shared cache/library state: the replacement playlist holds the same
        # item wrappers and re-validates them itself.
        self.retired = False

    def _check_capacity(self, additional: int) -> None:
        if self._restoring:
            return
        limit = max_playlist_items(self.config)
        if len(self) + additional > limit:
            raise PlaylistFullError(limit)

    def is_empty(self) -> bool:
        return len(self) == 0

    def from_list(self, _list: list[CachedItemWrapper], current_index: int) -> Self:
        self.version += 1
        super().clear()
        self._restoring = True
        try:
            self.extend(_list)
        finally:
            self._restoring = False
        self.current_index = current_index

        return self

    def append(self, item: CachedItemWrapper) -> CachedItemWrapper:  # ty: ignore[incompatible-method-override]
        with self.playlist_lock:
            self._check_capacity(1)
            self.version += 1
            super().append(item)
            self.pending_items.append(item)

        self.async_validate()

        return item

    def insert(self, index: int, item: CachedItemWrapper) -> CachedItemWrapper:  # ty: ignore[incompatible-method-override]
        with self.playlist_lock:
            self._check_capacity(1)
            self.version += 1
            if index == -1:
                index = self.current_index

            super().insert(index, item)

            if index <= self.current_index:
                self.current_index += 1

            self.pending_items.append(item)

        self.async_validate()

        return item

    def extend(self, items: list[CachedItemWrapper]) -> list[CachedItemWrapper]:  # ty: ignore[incompatible-method-override]
        with self.playlist_lock:
            self._check_capacity(len(items))
            self.version += 1
            super().extend(items)
            self.pending_items.extend(items)

        self.async_validate()
        return items

    def next(self) -> CachedItemWrapper | None:
        with self.playlist_lock:
            if len(self) == 0:
                return None

            if self.current_index < len(self) - 1:
                self.current_index += 1
                return self[self.current_index]
            else:
                return None

    def point_to(self, index: int) -> None:
        with self.playlist_lock:
            if -1 <= index < len(self):
                self.current_index = index

    def find(self, id: str) -> int | None:
        with self.playlist_lock:
            for index, wrapper in enumerate(self):
                if wrapper.item().id == id:
                    return index
        return None

    def __delitem__(self, key: int) -> CachedItemWrapper | None:  # ty: ignore[incompatible-method-override]
        return self.remove(key)

    def remove(self, index: int) -> CachedItemWrapper | None:  # ty: ignore[incompatible-method-override] -- index-based, not list's value-based remove
        with self.playlist_lock:
            self.version += 1
            if index > len(self) - 1:
                return None

            removed = self[index]
            super().__delitem__(index)

            if self.current_index >= index:
                # Step back when the removed item was the current one (or
                # before it): the item that took the removed one's place now
                # sits at `index`, and stepping back makes the next next()
                # call land on it instead of skipping it. current_index may
                # become -1 ("before start"), which every next() handles.
                self.current_index -= 1

            # Reference counter, inside the lock: a concurrent append of the
            # same wrapper must not be missed, or the item would be freed
            # from the shared cache while another playlist still references it.
            counter = 0
            for wrapper in self:
                if wrapper.id == removed.id:
                    counter += 1

            if counter == 0:
                self.cache.free(removed.id)
            return removed

    def remove_by_id(self, id: str) -> None:
        # Remove from the end so earlier removals cannot invalidate the
        # indices of duplicates still waiting to be removed.  The RLock also
        # makes the scan and all index adjustments one atomic operation.
        with self.playlist_lock:
            to_be_removed = [
                index for index, wrapper in enumerate(self) if wrapper.id == id
            ]
            for index in sorted(to_be_removed, reverse=True):
                self.remove(index)

    def current_item(self) -> CachedItemWrapper | None:
        with self.playlist_lock:
            if len(self) == 0:
                return None

            return self[self.current_index]

    def next_index(self) -> int | None:
        with self.playlist_lock:
            if self.current_index < len(self) - 1:
                return self.current_index + 1

        return None

    def next_item(self) -> CachedItemWrapper | None:
        with self.playlist_lock:
            if self.current_index < len(self) - 1:
                return self[self.current_index + 1]
            return None


    def randomize(self) -> None:
        with self.playlist_lock:
            random.shuffle(self)
            self.current_index = -1
            self.version += 1

    def clear(self) -> None:
        with self.playlist_lock:
            self.version += 1
            self.current_index = -1
            super().clear()

        self.cache.free_all()

    def save(self) -> None:
        with self.playlist_lock:
            self.settings_db.remove_section("playlist_item")
            assert self.current_index is not None
            self.settings_db.set("playlist", "current_index", self.current_index)

            for index, music in enumerate(self):
                self.settings_db.set("playlist_item", str(index), json.dumps({'id': music.id, 'user': music.user}))

    def load(self) -> None:
        current_index = self.settings_db.getint("playlist", "current_index", fallback=-1)
        if current_index == -1:
            return

        items = self.settings_db.items("playlist_item")
        if items:
            music_wrappers = []
            items.sort(key=lambda v: int(v[0]))
            for item in items:
                item = json.loads(item[1])
                music_wrapper = self.cache.get_cached_wrapper_by_id(item['id'], item['user'])
                if music_wrapper:
                    music_wrappers.append(music_wrapper)
            self.from_list(music_wrappers, current_index)

    def _debug_print(self) -> None:
        print(f"===== Playlist({self.current_index}) =====")
        for index, item_wrapper in enumerate(self):
            if index == self.current_index:
                print(f"-> {index} {item_wrapper.format_debug_string()}")
            else:
                print(f"{index} {item_wrapper.format_debug_string()}")
        print("=====     End     =====")

    def async_validate(self) -> None:
        if not self.validating_thread_lock.locked():
            time.sleep(0.1)  # Just avoid validation finishes too fast and delete songs while something is reading it.
            th = threading.Thread(target=self._check_valid, name="Validating")
            th.daemon = True
            th.start()

    def _check_valid(self) -> None:
        self.log.debug("playlist: start validating...")
        self.validating_thread_lock.acquire()
        try:
            while len(self.pending_items) > 0:
                if self.retired:
                    # Replaced by a mode switch; the new playlist re-validates
                    # the copied items itself. Stop before touching shared state.
                    break
                item = self.pending_items.pop()
                try:
                    item.item()
                except ItemNotCachedError:
                    # In some very subtle case, items are removed and freed from
                    # the playlist and the cache, before validation even starts,
                    # causes, freed items remain in pending_items.
                    # Simply ignore these items here.
                    continue

                self.log.debug(f"playlist: validating {item.format_debug_string()}")
                ver = item.version

                try:
                    item.validate()
                except ValidationFailedError as e:
                    # The retired re-check happens under playlist_lock, the same
                    # lock get_playlist holds while retiring this object, so a
                    # retiring rebind and this failure handling cannot interleave.
                    with self.playlist_lock:
                        if self.retired:
                            break
                        self.log.debug("playlist: validating failed.")
                        self.remove_by_id(item.id)
                        self.cache.free_and_delete(item.id)
                    if e.msg:
                        self.send_channel_msg(e.msg)
                    continue
                except Exception:
                    # Remote metadata parsers must not permanently kill the
                    # validation worker or leave its lock held.  Drop the bad
                    # item and keep serving subsequent playlist additions.
                    self.log.exception("playlist: unexpected validation failure")
                    with self.playlist_lock:
                        if self.retired:
                            break
                        self.remove_by_id(item.id)
                        self.cache.free_and_delete(item.id)
                    continue

                if item.version > ver:
                    self.version += 1

            self.log.debug("playlist: validating finished.")
        finally:
            self.validating_thread_lock.release()


class OneshotPlaylist(BasePlaylist):
    def __init__(self, cache: MusicCache, settings_db: SettingsDatabase, music_db: MusicDatabase, config: ConfigParser, send_channel_msg: SendMsgCallback | None = None) -> None:
        super().__init__(cache, settings_db, music_db, config, send_channel_msg)
        self.mode = "one-shot"
        self.current_index = -1

    def current_item(self) -> CachedItemWrapper | None:
        with self.playlist_lock:
            if len(self) == 0:
                self.current_index = -1
                return None

            if self.current_index == -1:
                self.current_index = 0

            return self[self.current_index]

    def from_list(self, _list: list[CachedItemWrapper], current_index: int) -> Self:
        with self.playlist_lock:
            if len(_list) > 0:
                if current_index > -1:
                    for _ in range(current_index):
                        _list.pop(0)
                    return super().from_list(_list, 0)
                return super().from_list(_list, -1)
            return self

    def next(self) -> CachedItemWrapper | None:
        with self.playlist_lock:
            if len(self) > 0:
                self.version += 1

                if self.current_index != -1:
                    # Consume the finished item. This routes through
                    # BasePlaylist.remove(), which steps current_index back
                    # (the finished item was the current one); the new head
                    # becomes current again below.
                    super().__delitem__(self.current_index)
                    if len(self) == 0:
                        self.current_index = -1
                        return None
                    self.current_index = 0
                else:
                    self.current_index = 0

                return self[0]
            else:
                self.current_index = -1
                return None

    def next_index(self) -> int | None:
        if len(self) > 1:
            return 1
        else:
            return None

    def next_item(self) -> CachedItemWrapper | None:
        if len(self) > 1:
            return self[1]
        else:
            return None

    def point_to(self, index: int) -> None:
        with self.playlist_lock:
            self.version += 1
            self.current_index = -1
            for _ in range(index):
                super().__delitem__(0)


class RepeatPlaylist(BasePlaylist):
    def __init__(self, cache: MusicCache, settings_db: SettingsDatabase, music_db: MusicDatabase, config: ConfigParser, send_channel_msg: SendMsgCallback | None = None) -> None:
        super().__init__(cache, settings_db, music_db, config, send_channel_msg)
        self.mode = "repeat"

    def next(self) -> CachedItemWrapper | None:
        with self.playlist_lock:
            if len(self) == 0:
                return None

            if self.current_index < len(self) - 1:
                self.current_index += 1
                return self[self.current_index]
            else:
                self.current_index = 0
                return self[0]

    def next_index(self) -> int:
        with self.playlist_lock:
            if self.current_index < len(self) - 1:
                return self.current_index + 1
            else:
                return 0

    def next_item(self) -> CachedItemWrapper | None:
        if len(self) == 0:
            return None
        return self[self.next_index()]


class RandomPlaylist(BasePlaylist):
    def __init__(self, cache: MusicCache, settings_db: SettingsDatabase, music_db: MusicDatabase, config: ConfigParser, send_channel_msg: SendMsgCallback | None = None) -> None:
        super().__init__(cache, settings_db, music_db, config, send_channel_msg)
        self.mode = "random"

    def from_list(self, _list: list[CachedItemWrapper], current_index: int) -> Self:
        self.version += 1
        random.shuffle(_list)
        return super().from_list(_list, -1)

    def next(self) -> CachedItemWrapper | None:
        with self.playlist_lock:
            if len(self) == 0:
                return None

            if self.current_index < len(self) - 1:
                self.current_index += 1
                return self[self.current_index]
            else:
                self.version += 1
                self.randomize()
                self.current_index = 0
                return self[0]


class AutoPlaylist(OneshotPlaylist):
    def __init__(self, cache: MusicCache, settings_db: SettingsDatabase, music_db: MusicDatabase, config: ConfigParser, send_channel_msg: SendMsgCallback | None = None) -> None:
        super().__init__(cache, settings_db, music_db, config, send_channel_msg)
        self.mode = "autoplay"

    def refresh(self) -> None:
        dicts = self.music_db.query_random_music(self.config.getint("bot", "autoplay_length"),
                                                 Condition().and_not_sub_condition(
                                                     Condition().and_like('tags', "%don't autoplay,%")))

        if dicts:
            _list = []
            for _dict in dicts:
                wrapper = self.cache.get_cached_wrapper_from_dict(_dict, "AutoPlay")
                if wrapper is not None:
                    _list.append(wrapper)
            self.from_list(_list, -1)

    def clear(self) -> None:
        super().clear()
        self.refresh()

    def next(self) -> CachedItemWrapper | None:
        if len(self) == 0:
            self.refresh()
        return super().next()
