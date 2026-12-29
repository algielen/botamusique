import logging
import threading
from configparser import ConfigParser
from html import escape
from typing import Any

import yt_dlp as youtube_dl

from botamusique.constants import tr_cli as tr
from botamusique.database import SettingsDatabase
from botamusique.media.item import BaseItem
from botamusique.media.url import URLItem, _normalize_cached_path
from botamusique.url_policy import (
    URLPolicyError,
    canonicalize_url,
    check_url,
    generate_url_id,
)

log = logging.getLogger("bot")


def get_playlist_info(
    url: str,
    config: ConfigParser,
    start_index: int = 0,
    user: str = "",
    settings_db: SettingsDatabase | None = None,
) -> list[dict[str, Any]] | None:
    try:
        check_url(url, config, settings_db)
    except URLPolicyError as error:
        log.warning("playlist: rejecting URL %s: %s", url, error.reason)
        return None
    url = canonicalize_url(url) or url

    ydl_opts = {
        'extract_flat': 'in_playlist',
        'verbose': config.getboolean('debug', 'youtube_dl')
    }

    cookie = config.get('youtube_dl', 'cookie_file')
    if cookie:
        ydl_opts['cookiefile'] = config.get('youtube_dl', 'cookie_file')

    user_agent = config.get('youtube_dl', 'user_agent')
    if user_agent:
        # yt-dlp's type stubs don't declare std_headers, but it exists at runtime
        youtube_dl.utils.std_headers['User-Agent'] = config.get('youtube_dl', 'user_agent')  # ty: ignore[missing-attribute]

    with youtube_dl.YoutubeDL(ydl_opts) as ydl:
        attempts = config.getint('bot', 'download_attempts')
        for _ in range(attempts):
            items = []
            try:
                info = ydl.extract_info(url, download=False)

                playlist_title = info['title']
                for j in range(start_index, min(len(info['entries']),
                                                start_index + config.getint('bot', 'max_track_playlist'))):
                    # Unknow String if No title into the json
                    title = info['entries'][j].get('title', "Unknown Title")
                    # Add youtube url if the url in the json isn't a full url
                    item_url = info['entries'][j]['url'] if info['entries'][j]['url'][0:4] == 'http' \
                        else "https://www.youtube.com/watch?v=" + info['entries'][j]['url']
                    try:
                        check_url(item_url, config, settings_db)
                    except URLPolicyError:
                        log.warning("playlist: skipping disallowed entry URL %s", item_url)
                        continue
                    item_url = canonicalize_url(item_url) or item_url

                    music = {
                        "type": "url_from_playlist",
                        "url": item_url,
                        "title": title,
                        "playlist_url": url,
                        "playlist_title": playlist_title,
                        "user": user
                    }

                    items.append(music)

            except Exception as ex:
                log.exception(ex, exc_info=True)
                continue

            return items


class PlaylistURLItem(URLItem):
    def __init__(self, url: str, title: str, playlist_url: str, playlist_title: str, temp_folder: str, config: ConfigParser, settings_db: SettingsDatabase):
        super().__init__(url, temp_folder, config, settings_db)
        self.title = title
        self.playlist_url = canonicalize_url(playlist_url) or playlist_url
        self.playlist_title = playlist_title
        self.type = "url_from_playlist"

    @classmethod
    def from_dict(cls, d: dict[str, Any], tmp_folder: str, config: ConfigParser, settings_db: SettingsDatabase) -> PlaylistURLItem:
        instance = cls.__new__(cls)
        BaseItem.__init__(instance)
        instance._load_base_from_dict(d)
        instance.path = _normalize_cached_path(instance.path, tmp_folder, instance.id)
        # URLItem fields
        instance.validating_lock = threading.Lock()
        instance.temp_folder = tmp_folder
        instance.config = config
        instance.settings_db = settings_db
        instance.url = canonicalize_url(d['url']) or d['url']
        instance.thumbnail = d['thumbnail']
        instance.downloading = False
        instance.is_live = d.get('is_live', False)
        instance.stream_vod = d.get('stream_vod', False)
        instance.pipe_mode = False
        instance.audio_format_id = None
        instance.stream_url = ""
        instance.stream_headers = {}
        # PlaylistURLItem fields
        instance.type = "url_from_playlist"
        instance.playlist_url = canonicalize_url(d['playlist_url']) or d['playlist_url']
        instance.playlist_title = d['playlist_title']
        return instance

    @staticmethod
    def generate_id(url: str) -> str:
        return generate_url_id(url)

    def to_dict(self) -> dict[str, Any]:
        tmp_dict = super().to_dict()
        tmp_dict['playlist_url'] = self.playlist_url
        tmp_dict['playlist_title'] = self.playlist_title

        return tmp_dict

    def format_debug_string(self) -> str:
        return f"[url] {self.title} ({self.url}) from playlist {self.playlist_title}"

    def format_song_string(self, user: str) -> str:
        return tr("url_from_playlist_item",
                  title=escape(self.title) if self.title else "??",
                  url=escape(self.url, quote=True),
                  playlist_url=escape(self.playlist_url, quote=True),
                  playlist=escape(self.playlist_title),
                  user=escape(user))

    def format_current_playing(self, user: str) -> str:
        display = tr("now_playing", item=self.format_song_string(user))

        if self.thumbnail:
            thumbnail_html = '<img width="80" src="data:image/jpge;base64,' + \
                             self.thumbnail + '"/>'
            display += "<br />" + thumbnail_html

        return display

    def display_type(self) -> str:
        return tr("url_from_playlist")
