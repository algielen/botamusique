import contextlib
import logging
import threading
import time
from configparser import ConfigParser
from typing import Any

import filetype

from botamusique.database import Condition, MusicDatabase, SettingsDatabase
from botamusique.localfiles import LocalFiles, UnsafePath, cache_location
from botamusique.media.file import FileItem
from botamusique.media.item import BaseItem
from botamusique.media.radio import RadioItem
from botamusique.media.url import URLItem
from botamusique.media.url_from_playlist import PlaylistURLItem
from botamusique.url_policy import canonicalize_url, legacy_url_id
from botamusique.util import solve_filepath


class ItemNotCachedError(Exception):
    pass


AUTO_RESCAN_INTERVAL_SECONDS = 30.0


class MusicCache(dict):
    def __init__(self, music_db: MusicDatabase, settings_db: SettingsDatabase, config: ConfigParser, music_folder: str) -> None:
        super().__init__()
        self.music_db = music_db
        self.settings_db = settings_db
        self.config = config
        self.music_folder = music_folder
        self.tmp_folder = solve_filepath(config.get('bot', 'tmp_folder'))
        self.log = logging.getLogger("bot")
        self.dir_lock = threading.Lock()
        self._auto_rescan_lock = threading.Lock()
        self._last_auto_rescan: float | None = None

    def get_item_by_id(self, id: str) -> BaseItem | None:
        if id in self:
            return self[id]

        # if not cached, query the database
        item = self.fetch(id)
        if item is not None:
            self[id] = item
            self.log.debug(f"library: music found in database: {item.format_debug_string()}")
            return item
        else:
            return None

    def get_item(self, **kwargs: Any) -> BaseItem:
        # kwargs should provide type and other parameters to build the item if not in the library.
        item_type = kwargs['type']
        raw_url = kwargs.get('url')
        legacy_id = None
        if item_type in ('url', 'url_from_playlist', 'radio') and isinstance(raw_url, str):
            legacy_id = legacy_url_id(raw_url)
            canonical = canonicalize_url(raw_url)
            if canonical is not None:
                kwargs['url'] = canonical

        if 'id' in kwargs:
            id = kwargs['id']
        else:
            match item_type:
                case 'file':
                    id = FileItem.generate_id(kwargs['path'])
                case 'url':
                    id = URLItem.generate_id(kwargs['url'])
                case 'url_from_playlist':
                    id = PlaylistURLItem.generate_id(kwargs['url'])
                case 'radio':
                    id = RadioItem.generate_id(kwargs['url'])
                case _:
                    raise ValueError(f"Unknown item type: {item_type}")

        if id in self:
            return self[id]
        if legacy_id is not None and legacy_id != id and legacy_id in self:
            return self[legacy_id]

        # if not cached, query the database
        item = self.fetch(id)
        if item is None and legacy_id is not None and legacy_id != id:
            item = self.fetch(legacy_id)
        if item is not None:
            self[item.id] = item
            self.log.debug(f"library: music found in database: {item.format_debug_string()}")
            return item

        # if not in the database, build one
        match item_type:
            case 'file':
                self[id] = FileItem(kwargs['path'], self.music_folder)
            case 'url':
                self[id] = URLItem(kwargs['url'], self.tmp_folder, self.config, self.settings_db)
            case 'url_from_playlist':
                self[id] = PlaylistURLItem(
                    kwargs['url'],
                    kwargs.get('title', ''),
                    kwargs['playlist_url'],
                    kwargs['playlist_title'],
                    self.tmp_folder,
                    self.config,
                    self.settings_db,
                )
            case 'radio':
                self[id] = RadioItem(
                    kwargs['url'], kwargs.get('name', ''), self.config, self.settings_db
                )
            case _:
                raise ValueError(f"Unknown item type: {item_type}")

        return self[id]

    def get_items_by_tags(self, tags: list[str]) -> list[BaseItem]:
        music_dicts = self.music_db.query_music_by_tags(tags)
        items = []
        if music_dicts:
            for music_dict in music_dicts:
                id = music_dict['id']
                self[id] = self.dict_to_item(music_dict)
                items.append(self[id])

        return items

    def fetch(self, id: str) -> BaseItem | None:
        music_dict = self.music_db.query_music_by_id(id)
        if music_dict:
            item = self.dict_to_item(music_dict)
            self[item.id] = item
            return item
        else:
            return None

    def dict_to_item(self, d: dict[str, Any]) -> BaseItem:
        match d['type']:
            case 'file':
                return FileItem.from_dict(d, self.music_folder)
            case 'url':
                return URLItem.from_dict(d, self.tmp_folder, self.config, self.settings_db)
            case 'url_from_playlist':
                return PlaylistURLItem.from_dict(d, self.tmp_folder, self.config, self.settings_db)
            case 'radio':
                return RadioItem.from_dict(d, self.config, self.settings_db)
            case _:
                raise ValueError(f"Unknown item type: {d['type']}")

    def dicts_to_items(self, dicts: list[dict[str, Any]]) -> list[BaseItem]:
        return [self.dict_to_item(d) for d in dicts]

    def save(self, id: str) -> None:
        self.log.debug(f"library: music save into database: {self[id].format_debug_string()}")
        self.music_db.insert_music(self[id].to_dict())
        self.music_db.manage_special_tags()

    def free_and_delete(self, id: str) -> None:
        item = self.get_item_by_id(id)
        if item:
            self.log.debug(f"library: DELETE item from the database: {item.format_debug_string()}")

            if item.type == 'url':
                store, name = cache_location(self.tmp_folder, item.path)
                with contextlib.suppress(FileNotFoundError):
                    store.delete(name)

            # pop with a default is a single atomic dict operation; the previous
            # check-then-del could raise KeyError when two playlist objects
            # (which hold different locks) freed the same id concurrently.
            self.pop(item.id, None)
            self.music_db.delete_music(Condition().and_equal("id", item.id))

    def free(self, id: str) -> None:
        item = self.pop(id, None)
        if item is not None:
            self.log.debug(f"library: cache freed for item: {item.format_debug_string()}")

    def free_all(self) -> None:
        self.log.debug("library: all cache freed")
        self.clear()

    def refresh_dir_cache(self) -> bool:
        """Run a user-triggered rescan at most once per interval.

        Lookup misses and the web rescan button use this coalescing path;
        startup and the explicit admin command call build_dir_cache() directly.
        The timestamp is reserved before scanning so concurrent requests cannot
        start a stack of full-library walks.
        """
        with self._auto_rescan_lock:
            now = time.monotonic()
            if (
                self._last_auto_rescan is not None
                and now - self._last_auto_rescan < AUTO_RESCAN_INTERVAL_SECONDS
            ):
                return False
            self._last_auto_rescan = now
        self.build_dir_cache()
        return True

    def build_dir_cache(self) -> None:
        with self.dir_lock:
            self.log.info("library: rebuild directory cache")
            files = self.get_recursive_file_list_sorted(self.music_folder)

            # remove deleted files
            results = self.music_db.query_music(Condition().or_equal('type', 'file'))
            for result in results:
                if result['path'] not in files:
                    self.log.debug("library: music file missed: {}, delete from library.".format(result['path']))
                    self.music_db.delete_music(Condition().and_equal('id', result['id']))
                else:
                    files.remove(result['path'])

            for file in files:
                results = self.music_db.query_music(Condition().and_equal('path', file))
                if not results:
                    item = FileItem(file, self.music_folder)
                    self.log.debug(f"library: music save into database: {item.format_debug_string()}")
                    self.music_db.insert_music(item.to_dict())

            self.music_db.manage_special_tags()

    def get_recursive_file_list_sorted(self, path: str) -> list[str]:
        filelist = []
        store = LocalFiles(path)
        try:
            # Anchored walk: every directory is enumerated while its chain is pinned.
            for folder, entries in store.walk():
                if folder != '.' and folder in self.config.get('bot', 'ignored_folders'):
                    continue
                for entry, _info in entries:
                    if entry in self.config.get('bot', 'ignored_files'):
                        continue
                    relative = entry if folder == '.' else folder + '/' + entry
                    try:
                        with store.open(relative) as source:
                            mime = filetype.guess_mime(source)
                            if mime and ('audio' in mime or 'video' in mime):
                                filelist.append(relative)
                    except (OSError, UnsafePath):
                        continue
        except (OSError, UnsafePath):
            self.log.exception('Unable to scan local music folder safely')
            raise
        return sorted(filelist)

    # -------------------------
    # Cached wrapper helpers
    # -------------------------

    def get_cached_wrapper(self, item: BaseItem | None, user: str) -> CachedItemWrapper | None:
        if item:
            self[item.id] = item
            return CachedItemWrapper(self, item.id, item.type, user)
        return None

    def get_cached_wrappers(self, items: list[BaseItem], user: str) -> list[CachedItemWrapper]:
        wrappers = []
        for item in items:
            if item:
                # get_cached_wrapper's annotation includes None for falsy
                # items; the guard above makes that unreachable here, but
                # keep the check so the declared return type holds.
                wrapper = self.get_cached_wrapper(item, user)
                if wrapper is not None:
                    wrappers.append(wrapper)
        return wrappers

    def get_cached_wrapper_from_scrap(self, **kwargs: Any) -> CachedItemWrapper:
        item = self.get_item(**kwargs)
        if 'user' not in kwargs:
            raise KeyError("Which user added this song?")
        return CachedItemWrapper(self, item.id, kwargs['type'], kwargs['user'])

    def get_cached_wrapper_from_dict(self, dict_from_db: dict[str, Any] | None, user: str) -> CachedItemWrapper | None:
        if dict_from_db:
            item = self.dict_to_item(dict_from_db)
            return self.get_cached_wrapper(item, user)
        return None

    def get_cached_wrappers_from_dicts(self, dicts_from_db: list[dict[str, Any]], user: str) -> list[CachedItemWrapper]:
        items = []
        for dict_from_db in dicts_from_db:
            if dict_from_db:
                # dict_to_item raises on unknown types rather than returning
                # None, so this is defensive; keeps the declared type honest.
                wrapper = self.get_cached_wrapper_from_dict(dict_from_db, user)
                if wrapper is not None:
                    items.append(wrapper)
        return items

    def get_cached_wrapper_by_id(self, id: str, user: str) -> CachedItemWrapper | None:
        item = self.get_item_by_id(id)
        if item:
            return CachedItemWrapper(self, item.id, item.type, user)

    def get_cached_wrappers_by_tags(self, tags: list[str], user: str) -> list[CachedItemWrapper]:
        items = self.get_items_by_tags(tags)
        ret = []
        for item in items:
            ret.append(CachedItemWrapper(self, item.id, item.type, user))
        return ret


class CachedItemWrapper:
    def __init__(self, lib: MusicCache, id: str, type: str, user: str) -> None:
        self.lib = lib
        self.id = id
        self.user = user
        self.type = type
        self.log = logging.getLogger("bot")
        self.version = 0

    def item(self) -> BaseItem:
        if self.id in self.lib:
            return self.lib[self.id]
        else:
            raise ItemNotCachedError(f"Uncached item of id {self.id}, type {self.type}.")

    def to_dict(self) -> dict[str, Any]:
        dict = self.item().to_dict()
        dict['user'] = self.user
        return dict

    def validate(self) -> bool:
        ret = self.item().validate()
        if ret and self.item().version > self.version:
            self.version = self.item().version
            self.lib.save(self.id)
        return ret

    def prepare(self) -> bool:
        ret = self.item().prepare()
        if ret and self.item().version > self.version:
            self.version = self.item().version
            self.lib.save(self.id)
        return ret

    def uri(self) -> str:
        return self.item().uri()

    def add_tags(self, tags: list[str]) -> None:
        self.item().add_tags(tags)
        if self.item().version > self.version:
            self.version = self.item().version
            self.lib.save(self.id)

    def remove_tags(self, tags: list[str]) -> None:
        self.item().remove_tags(tags)
        if self.item().version > self.version:
            self.version = self.item().version
            self.lib.save(self.id)

    def clear_tags(self) -> None:
        self.item().clear_tags()
        if self.item().version > self.version:
            self.version = self.item().version
            self.lib.save(self.id)

    def is_ready(self) -> bool:
        return self.item().is_ready()

    def is_failed(self) -> bool:
        return self.item().is_failed()

    def format_current_playing(self) -> str:
        return self.item().format_current_playing(self.user)

    def format_song_string(self) -> str:
        return self.item().format_song_string(self.user)

    def format_title(self) -> str:
        return self.item().format_title()

    def format_debug_string(self) -> str:
        return self.item().format_debug_string()

    def display_type(self) -> str:
        return self.item().display_type()
