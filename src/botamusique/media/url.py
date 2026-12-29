import base64
import contextlib
import glob
import logging
import os
import threading
import traceback
from configparser import ConfigParser
from html import escape
from io import BytesIO
from typing import Any

import requests
import yt_dlp as youtube_dl
from PIL import Image

from botamusique import util
from botamusique.constants import tr_cli as tr
from botamusique.database import SettingsDatabase
from botamusique.image_policy import ArtworkRejected, open_image, read_response_limited
from botamusique.localfiles import cache_location
from botamusique.media.item import (
    BaseItem,
    PreparationFailedError,
    ValidationFailedError,
)
from botamusique.mumble_html import format_title_html
from botamusique.url_policy import (
    URLPolicyError,
    canonicalize_url,
    check_url,
    generate_url_id,
    is_url_whitelisted,
    request_with_policy,
)
from botamusique.util import format_time

log = logging.getLogger("bot")


def _normalize_cached_path(path: str | None, tmp_folder: str, item_id: str) -> str:
    """Cache path for an item restored from the database.

    A stored path outside tmp_folder -- left by an older configuration or by
    another deployment sharing this database -- can never be opened: launch
    refuses it with UnsafePath. Fall back to the canonical cache location so
    validate()/prepare() see a missing file and re-download or re-stream
    instead of failing at playback.
    """
    if path:
        try:
            cache_location(tmp_folder, path)
            return path
        except (ValueError, OSError):
            pass  # UnsafePath (a ValueError): outside the cache or invalid
    return os.path.join(tmp_folder, item_id)


class URLItem(BaseItem):
    def __init__(self, url: str, temp_folder: str, config: ConfigParser, settings_db: SettingsDatabase):
        super().__init__()
        self.validating_lock = threading.Lock()
        self.temp_folder = temp_folder
        self.config = config
        self.settings_db = settings_db
        self.url = canonicalize_url(url) or url.rstrip("/")
        self.title = ""
        self.duration = 0
        self.id = self.generate_id(self.url)
        self.path = os.path.join(temp_folder, self.id)
        self.thumbnail = ""
        self.keywords = ""
        self.downloading = False
        self.type = "url"
        # Live broadcast mode (YouTube/Twitch/... live streams): detected
        # automatically in validate(). Live items are streamed directly by
        # ffmpeg from the resolved stream URL instead of being downloaded
        # first (a live broadcast never finishes downloading).
        self.is_live = False
        self.stream_url = ""
        self.stream_headers: dict[str, str] = {}
        # VOD streaming mode (config stream_urls): play the resolved direct
        # stream URL instead of downloading the media first.
        self.stream_vod = False
        # Pipe mode (fallback): yt-dlp fetches the media and writes it to
        # stdout, ffmpeg reads it from a pipe. Used when direct-URL streaming
        # is not possible (e.g. YouTube PO-token protected URLs): yt-dlp owns
        # the source-specific behavior, per project rule.
        self.pipe_mode = False
        # Format chosen by bitrate matching (None = let yt-dlp pick, legacy)
        self.audio_format_id: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any], tmp_folder: str, config: ConfigParser, settings_db: SettingsDatabase) -> URLItem:
        instance = cls.__new__(cls)
        BaseItem.__init__(instance)
        instance._load_base_from_dict(d)
        instance.path = _normalize_cached_path(instance.path, tmp_folder, instance.id)
        instance.validating_lock = threading.Lock()
        instance.temp_folder = tmp_folder
        instance.config = config
        instance.settings_db = settings_db
        instance.url = canonicalize_url(d['url']) or d['url']
        instance.thumbnail = d['thumbnail']
        instance.downloading = False
        instance.type = "url"
        instance.is_live = d.get('is_live', False)
        instance.stream_vod = d.get('stream_vod', False)
        instance.pipe_mode = False
        instance.audio_format_id = None
        # The stream URL is never persisted: it expires and is re-resolved
        # on the next validate()/prepare() cycle.
        instance.stream_url = ""
        instance.stream_headers = {}
        return instance

    @staticmethod
    def generate_id(url: str) -> str:
        return generate_url_id(url)

    def uri(self) -> str:
        if self.pipe_mode:
            # Pipe mode feeds ffmpeg from yt-dlp's stdout; the page URL is
            # only meaningful for logs.
            return self.url
        if self.prefers_stream():
            return self.stream_url
        return self.path

    def prefers_stream(self) -> bool:
        """True when ffmpeg should read a remote stream instead of a local
        file: live broadcasts always, VOD streams (direct URL or yt-dlp pipe)
        until their background cache download (hybrid mode) has finished."""
        if self.is_live:
            return True
        return (self.stream_vod or self.pipe_mode) and not os.path.exists(self.path)

    def is_ready(self) -> bool:
        if self.is_live:
            # Live streams are played from the resolved stream URL directly
            # (or through yt-dlp pipe mode), there is no local file to check.
            return self.ready == 'yes' and (bool(self.stream_url) or self.pipe_mode)
        if self.stream_vod or self.pipe_mode:
            return self.ready == 'yes' and (
                bool(self.stream_url) or self.pipe_mode or os.path.exists(self.path))
        if self.downloading or self.ready != 'yes':
            return False
        if self.ready == 'yes' and not os.path.exists(self.path):
            self.log.info(
                f"url: music file missed for {self.format_debug_string()}")
            self.ready = 'validated'
            return False

        return True

    def _stream_urls_enabled(self) -> bool:
        return self.config.getboolean('bot', 'stream_urls', fallback=False)

    def _cache_enabled(self) -> bool:
        # Live broadcasts are never cached: downloading a live edge is
        # meaningless and would grow a file without bound. The cache option
        # applies to regular (VOD) streaming only.
        if self.is_live:
            return False
        return self.config.getboolean('bot', 'stream_urls_cache', fallback=True)

    def _target_bitrate_kbps(self) -> float:
        """Target audio bitrate in kbps (0 = unknown: legacy format pick)."""
        return self.config.getint('bot', 'audio_bitrate', fallback=0) / 1000.0

    def _policy_message(self, error: URLPolicyError) -> str:
        if error.reason == "banned":
            return tr("url_ban", url=escape(self.url))
        return tr("bad_url")

    def _check_policy(self) -> None:
        try:
            check_url(self.url, self.config, self.settings_db)
        except URLPolicyError as error:
            self.ready = "failed"
            raise ValidationFailedError(self._policy_message(error)) from error

    def _check_policy_for_preparation(self) -> None:
        try:
            self._check_policy()
        except ValidationFailedError as error:
            raise PreparationFailedError(error.msg) from error

    def validate(self) -> bool:
        try:
            self.validating_lock.acquire()
            # This must precede every ready/cache early return: bans and the
            # optional destination policy apply to existing items too.
            self._check_policy()
            if self.ready in ['yes', 'validated'] and not self.is_live and not self.stream_vod \
                    and not self.pipe_mode:
                return True
            # Live and streaming items are always re-validated: whether the
            # broadcast is still live (and its stream URL still valid) can
            # change at any time.

            if os.path.exists(self.path):
                self.ready = "yes"
                return True

            # avoid multiple process validating in the meantime
            info = self._get_info_from_url()

            if not info:
                return False

            # Check if the song is too long and is not whitelisted.
            # Live broadcasts have no duration: this check does not apply.
            max_duration = self.config.getint('bot', 'max_track_duration') * 60
            if max_duration and \
                    not self.is_live and \
                    not is_url_whitelisted(self.settings_db, self.url) and \
                    self.duration > max_duration:
                log.info(
                    "url: " + self.url + " has a duration of " + str(self.duration / 60) + " min -- too long")
                raise ValidationFailedError(tr('too_long', song=escape(self.format_title()),
                                               duration=format_time(self.duration),
                                               max_duration=format_time(max_duration)))
            else:
                self.ready = "validated"
                self.version += 1  # notify wrapper to save me
                return True
        finally:
            self.validating_lock.release()

    # Run in a other thread
    def prepare(self) -> bool:
        self._check_policy_for_preparation()
        if self.is_live:
            # Nothing to download: the stream URL was resolved during
            # validate() (or yt-dlp pipe mode was selected as fallback).
            # A live broadcast is played while it is happening.
            if not self.stream_url and not self.pipe_mode:
                self.ready = 'failed'
                raise PreparationFailedError(tr('live_ended', item=format_title_html(self)))
            self.ready = 'yes'
            self.version += 1  # notify wrapper to save me
            return True
        if self.stream_vod or self.pipe_mode:
            # Stream the resolved URL (direct, or through yt-dlp pipe mode);
            # optionally cache the media in the background (hybrid mode) so
            # future plays use the local file.
            if not self.stream_url and not self.pipe_mode and not os.path.exists(self.path):
                self.ready = 'failed'
                raise PreparationFailedError(tr('unable_download', item=format_title_html(self)))
            self.ready = 'yes'
            self.version += 1  # notify wrapper to save me
            if self._cache_enabled() and not os.path.exists(self.path):
                threading.Thread(
                    target=self._download_to_cache,
                    name="Cache-" + self.id[:7],
                    daemon=True,
                ).start()
            return True
        if not self.downloading:
            assert self.ready == 'validated'
            return self._download()
        else:
            assert self.ready == 'yes'
            return True

    def _get_info_from_url(self) -> bool | None:
        self.log.info(f"url: fetching metadata of url {self.url} ")
        try:
            info = self._extract_info()
        except youtube_dl.utils.DownloadError as e:
            self.ready = 'failed'
            self.log.error("url: error while fetching info from the URL")
            if self._is_drm_error(e):
                raise ValidationFailedError(tr('drm_protected', item=escape(self.format_title()))) from e
            raise ValidationFailedError(tr('unable_download', item=escape(self.format_title()))) from e

        if not info:
            return False

        title = info.get('title')
        if title:
            self.title = title.strip()
            self.keywords = self.title

        # Bitrate-based format choice (used by streaming and by _download).
        self.audio_format_id = self._select_audio_format(info)

        # Live detection comes first: yt-dlp omits the 'duration' key entirely
        # for live streams (it is absent, not None), so the duration must only
        # be required for non-live items.
        live_status = info.get('live_status')
        currently_live = bool(info.get('is_live')) or live_status == 'is_live'
        if currently_live:
            # Live broadcast (YouTube/Twitch/...): switch to streaming mode.
            self.is_live = True
            self.stream_vod = False
            self.pipe_mode = False
            self.duration = 0
            self.stream_url, self.stream_headers = self._select_stream(info)
            if not self.stream_url:
                # No directly streamable URL (e.g. YouTube now PO-token
                # protects every client): fall back to yt-dlp pipe mode,
                # where yt-dlp handles the source behavior itself.
                self.pipe_mode = True
                self.log.info("url: no direct stream URL for live %s, "
                              "falling back to yt-dlp pipe mode", self.url)
            self._read_thumbnail_from_url(info.get('thumbnail'))
            return True
        if live_status == 'is_upcoming':
            self.ready = 'failed'
            raise ValidationFailedError(tr('live_not_started', item=escape(self.format_title())))

        # Not live (anymore). With stream_urls enabled, resolve a direct
        # stream URL that ffmpeg can fetch and play it as a stream; when no
        # format is directly streamable (e.g. YouTube PO-token protected
        # URLs), fall back to yt-dlp pipe mode, which keeps streaming while
        # yt-dlp handles the source behavior. An item that was a live
        # broadcast before transitions back to a normal item (e.g. the URL
        # now points to the recording).
        self.is_live = False
        self.stream_vod = False
        self.pipe_mode = False
        self.stream_url = ""
        self.stream_headers = {}
        if self._stream_urls_enabled():
            stream_url, stream_headers = self._select_stream(info)
            if stream_url:
                self.stream_vod = True
                self.stream_url = stream_url
                self.stream_headers = stream_headers
            else:
                self.pipe_mode = True
                self.log.info("url: no directly streamable format for %s, "
                              "falling back to yt-dlp pipe mode", self.url)
        try:
            raw_duration = info['duration']
        except KeyError:
            # info has no 'duration'
            self.ready = 'failed'
            self.log.error("url: no duration in the metadata of %s", self.url)
            raise ValidationFailedError(tr('unable_download', item=escape(self.format_title()))) from None
        if raw_duration is None:
            # Duration unknown and not a live stream.
            self.ready = 'failed'
            raise ValidationFailedError(tr('unable_download', item=escape(self.format_title())))
        self.duration = raw_duration
        return True

    def _extract_info(self) -> dict[str, Any] | None:
        """Extract the metadata of the URL with yt-dlp.

        Returns the info dict, or None if the URL returned no info.
        Raises youtube_dl.utils.DownloadError after all attempts failed.
        """
        ydl_opts: dict[str, Any] = {'noplaylist': True}
        if not self._target_bitrate_kbps():
            # No bitrate target: let yt-dlp pick the format itself (legacy
            # 'bestaudio/best'); the selected format's direct URL is then
            # available in info['url'] for streaming.
            ydl_opts['format'] = 'bestaudio/best'

        cookie = self.config.get('youtube_dl', 'cookie_file')
        if cookie:
            ydl_opts['cookiefile'] = self.config.get('youtube_dl', 'cookie_file')

        user_agent = self.config.get('youtube_dl', 'user_agent')
        if user_agent:
            # yt-dlp's type stubs don't declare std_headers, but it exists at runtime
            youtube_dl.utils.std_headers['User-Agent'] = self.config.get('youtube_dl', 'user_agent')  # ty: ignore[missing-attribute]

        last_error: Exception | None = None
        with youtube_dl.YoutubeDL(ydl_opts) as ydl:
            attempts = self.config.getint('bot', 'download_attempts')
            for _ in range(attempts):
                try:
                    return ydl.extract_info(self.url, download=False)
                except youtube_dl.utils.DownloadError as e:
                    last_error = e

        if last_error is not None:
            raise last_error
        return None

    def _probe_stream_url(self, url: str, headers: dict[str, str]) -> bool:
        """Check that ffmpeg could actually fetch this stream URL.

        YouTube requires PO tokens for some clients (e.g. TVHTML5): yt-dlp
        handles them internally when downloading, but a raw URL handed to
        ffmpeg gets HTTP 403. Probe with a range request using the same
        headers ffmpeg would get; only 2xx/3xx responses are usable.
        See the NOTE in _select_stream: this probing exists because raw
        URLs bypass yt-dlp; YouTube behavior itself is yt-dlp's domain.
        """
        try:
            probe_headers = dict(headers or {})
            probe_headers["Range"] = "bytes=0-1023"
            response = request_with_policy(
                "get", url, self.config, self.settings_db,
                headers=probe_headers, timeout=8, stream=True,
                request_get=requests.get,
            )
            status = response.status_code
            response.close()
            return 200 <= status < 400
        except Exception:
            return False

    def _stream_candidates(self, info: dict[str, Any]) -> list[tuple[str, dict[str, str]]]:
        """Candidate (url, headers) pairs for direct streaming, in preference
        order: bitrate-selected format first, then formats closest to the
        target bitrate, then yt-dlp's own selection as a fallback.

        Original-language audio tracks rank before other languages
        (YouTube auto-dub exposes each dub as a separate track; see
        _audio_lang_rank), then bitrate order applies within each group.
        """
        formats = [f for f in info.get('formats') or []
                   if f.get('url') and f.get('acodec') != 'none']
        audio_only = [f for f in formats if f.get('vcodec') in (None, 'none')]
        pool = audio_only or formats

        def abr(f: dict[str, Any]) -> float:
            return f.get('abr') or f.get('tbr') or 0

        def rank(f: dict[str, Any]) -> int:
            return URLItem._audio_lang_rank(info, f)

        ordered: list[dict[str, Any]] = []
        chosen = None
        if self.audio_format_id:
            chosen = next((f for f in pool if f.get('format_id') == self.audio_format_id), None)
            if chosen is not None:
                ordered.append(chosen)
        rest = [f for f in pool if f is not chosen]
        target = self._target_bitrate_kbps()

        def sort_key(f: dict[str, Any]) -> tuple:
            a = abr(f)
            if target:
                # Language rank first, then above-target ascending /
                # below-target descending (closest to the target first).
                return (rank(f), 0 if a >= target else 1,
                        a if a >= target else -a)
            return (rank(f), -a)

        ordered += sorted(rest, key=sort_key)

        candidates = [(f['url'], f.get('http_headers') or {}) for f in ordered]
        url = info.get('url')
        if url and all(url != c[0] for c in candidates):
            pair = (url, info.get('http_headers') or {})
            if self.audio_format_id or target:
                candidates.append(pair)
            else:
                # No bitrate target: prefer yt-dlp's own selection (legacy).
                candidates.insert(0, pair)
        return candidates

    def _select_stream(self, info: dict[str, Any]) -> tuple[str, dict[str, str]]:
        """Pick a direct stream URL that ffmpeg can actually fetch.

        Candidates are probed in preference order (YouTube 403s URLs that
        require PO tokens, which yt-dlp handles but ffmpeg cannot); the first
        working one wins. googlevideo edge nodes also answer 403
        intermittently, so a second pass runs when the first found nothing.
        Returns ("", {}) when nothing is streamable.

        NOTE (project rule): direct-URL streaming hands raw media URLs to
        ffmpeg, bypassing yt-dlp's handling of source-specific behavior
        (YouTube PO tokens, JS challenges, client rotation). YouTube changes
        this behavior constantly and this project deliberately does not
        track it. If direct URLs break for YouTube, do NOT add
        YouTube-specific workarounds here: update yt-dlp, or let the item
        fall back to yt-dlp pipe mode (self.pipe_mode) / download mode,
        where yt-dlp owns the source behavior.
        """
        candidates = self._stream_candidates(info)
        for attempt in range(2):
            for url, headers in candidates:
                try:
                    check_url(url, self.config, self.settings_db)
                except URLPolicyError:
                    self.log.warning("url: rejecting secondary stream URL %s", url)
                    continue
                if self._probe_stream_url(url, headers):
                    return url, headers
            if attempt == 0 and candidates:
                self.log.debug("url: no streamable format on first probe pass, retrying")
        return "", {}

    @staticmethod
    def _audio_lang_rank(info: dict[str, Any], fmt: dict[str, Any]) -> int:
        """Language rank of an audio format: 0 = the video's original
        language, 1 = unknown language, 2 = another language.

        YouTube auto-dub exposes every dubbed language as a separate audio
        track (format_ids like '139-0'), and picking purely by bitrate can
        land on a dub in a wrong language. yt-dlp's own selectors prefer the
        original track; mirror that preference here using the structured
        'language' fields (video-level info['language'] vs per-format
        'language'). When the original language is unknown, all formats
        rank equally (no ranking possible).
        """
        original = (info.get('language') or '').lower()
        if not original:
            return 0
        lang = (fmt.get('language') or '').lower()
        if not lang:
            return 1
        if lang == original or lang.split('-')[0] == original.split('-')[0]:
            return 0
        return 2

    def _select_audio_format(self, info: dict[str, Any]) -> str | None:
        """Pick the format_id of the lowest-bitrate audio format at or above
        the target bitrate (the connected Mumble server's audio bitrate).

        The video's original-language tracks are preferred over other
        languages (YouTube auto-dub), then bitrate decides within that
        group. Returns None when no target bitrate is known: callers then
        keep the legacy 'bestaudio/best' behavior (which itself prefers the
        original track). Falls back to the best available audio format when
        nothing reaches the target.
        """
        target = self._target_bitrate_kbps()
        if not target:
            return None
        formats = [f for f in info.get('formats') or []
                   if f.get('url') and f.get('acodec') != 'none']
        if not formats:
            return None
        # Prefer audio-only formats (no video track), like 'bestaudio' does.
        audio_only = [f for f in formats if f.get('vcodec') in (None, 'none')]
        candidates = audio_only or formats

        def abr(f: dict[str, Any]) -> float:
            return f.get('abr') or f.get('tbr') or 0

        def rank(f: dict[str, Any]) -> int:
            return URLItem._audio_lang_rank(info, f)

        # Language dominates bitrate: restrict to the best language group
        # first, then apply the bitrate logic within it.
        best_rank = min(rank(f) for f in candidates)
        pool = [f for f in candidates if rank(f) == best_rank]
        above = [f for f in pool if abr(f) >= target]
        if above:
            return min(above, key=abr)['format_id']
        return max(pool, key=abr)['format_id']

    def refresh_live_stream(self) -> bool:
        """Re-resolve the direct stream URL of a live broadcast.

        Stream URLs expire (e.g. YouTube's after ~6 hours), so the bot calls
        this when ffmpeg dies mid-broadcast to keep playing. Raises
        PreparationFailedError if the broadcast has ended or is unreachable.
        """
        self.log.info("url: re-resolving live stream %s", self.url)
        self._check_policy_for_preparation()
        try:
            info = self._extract_info()
        except youtube_dl.utils.DownloadError as e:
            self.log.error("url: error while re-resolving live stream: %s", e)
            raise PreparationFailedError(tr('unable_download', item=format_title_html(self))) from e

        currently_live = bool(info) and (
            bool(info.get('is_live')) or info.get('live_status') == 'is_live'
        )
        if not currently_live:
            self.stream_url = ""
            self.stream_headers = {}
            self.pipe_mode = False
            raise PreparationFailedError(tr('live_ended', item=format_title_html(self)))

        self.audio_format_id = self._select_audio_format(info)
        self.stream_url, self.stream_headers = self._select_stream(info)
        if not self.stream_url:
            # Still live but nothing directly streamable: fall back to
            # yt-dlp pipe mode (yt-dlp handles the source behavior).
            self.pipe_mode = True
            self.log.info("url: no direct stream URL for live %s, "
                          "using yt-dlp pipe mode", self.url)
        else:
            self.pipe_mode = False
        if info.get('title'):
            # Live stream titles change over time: refresh them.
            self.title = info['title'].strip()
            self.keywords = self.title
        self._read_thumbnail_from_url(info.get('thumbnail'))
        self.ready = 'yes'
        self.version += 1  # notify wrapper to save me
        return True

    def refresh_stream_url(self) -> bool:
        """Re-resolve the direct stream URL of a streamed (non-live) item.

        Stream URLs expire (e.g. YouTube's after ~6 hours), so the bot calls
        this when ffmpeg dies mid-playback to resume from the current
        position. Raises PreparationFailedError if the media is unreachable.
        """
        self.log.info("url: re-resolving stream URL %s", self.url)
        self._check_policy_for_preparation()
        try:
            info = self._extract_info()
        except youtube_dl.utils.DownloadError as e:
            self.log.error("url: error while re-resolving stream URL: %s", e)
            raise PreparationFailedError(tr('unable_download', item=format_title_html(self))) from e
        if not info:
            raise PreparationFailedError(tr('unable_download', item=format_title_html(self)))
        self.audio_format_id = self._select_audio_format(info)
        self.stream_url, self.stream_headers = self._select_stream(info)
        if not self.stream_url:
            # No directly streamable URL: fall back to yt-dlp pipe mode
            # (yt-dlp handles source-specific behavior such as YouTube
            # PO tokens) instead of failing the item.
            self.pipe_mode = True
            self.stream_vod = False
            self.log.info("url: no direct stream URL for %s, "
                          "using yt-dlp pipe mode", self.url)
        else:
            self.pipe_mode = False
            self.stream_vod = True
        self.ready = 'yes'
        self.version += 1  # notify wrapper to save me
        return True

    def _read_thumbnail_from_url(self, url: str | None) -> None:
        """Fetch a thumbnail within URL and image decoding budgets."""
        if not url:
            return
        response = None
        try:
            response = request_with_policy(
                "get", url, self.config, self.settings_db, timeout=10,
                stream=True, request_get=requests.get,
            )
            im = open_image(read_response_limited(response))
            self.thumbnail = self._prepare_thumbnail(im)
            im.close()
        except ArtworkRejected as error:
            self.log.warning("url: artwork rejected for %s: %s", url, error)
        except Exception:
            # The thumbnail is nice-to-have: never break playback for it.
            self.log.debug("url: could not fetch thumbnail %s", url)
        finally:
            if response is not None:
                response.close()

    @staticmethod
    def _is_drm_error(error: Exception) -> bool:
        # yt-dlp reports DRM-protected content (e.g. some SoundCloud tracks,
        # YouTube rentals) with a "DRM protected" DownloadError
        return 'drm' in str(error).lower()

    def _download_ydl_opts(self, base_path: str) -> dict[str, Any]:
        """yt-dlp options for downloading the media to base_path."""
        ydl_opts = {
            'format': self.audio_format_id or 'bestaudio/best',
            'outtmpl': base_path,
            'noplaylist': True,
            'writethumbnail': True,
            'updatetime': False,
            'verbose': self.config.getboolean('debug', 'youtube_dl'),
            'postprocessors': [{
                'key': 'FFmpegThumbnailsConvertor',
                'format': 'jpg',
                'when': 'before_dl'
            }]
        }

        cookie = self.config.get('youtube_dl', 'cookie_file')
        if cookie:
            ydl_opts['cookiefile'] = self.config.get('youtube_dl', 'cookie_file')

        user_agent = self.config.get('youtube_dl', 'user_agent')
        if user_agent:
            # yt-dlp's type stubs don't declare std_headers, but it exists at runtime
            youtube_dl.utils.std_headers['User-Agent'] = self.config.get('youtube_dl', 'user_agent')  # ty: ignore[missing-attribute]
        return ydl_opts

    def _download(self) -> bool:
        self._check_policy_for_preparation()
        util.clear_tmp_folder(self.temp_folder, self.config.getint('bot', 'tmp_folder_max_size'))

        self.downloading = True
        base_path = os.path.join(self.temp_folder, self.id)
        save_path = base_path

        # Download only if music is not existed
        self.ready = "preparing"

        self.log.info(f"bot: downloading url ({self.title}) {self.url} ")
        ydl_opts = self._download_ydl_opts(base_path)

        with youtube_dl.YoutubeDL(ydl_opts) as ydl:
            attempts = self.config.getint('bot', 'download_attempts')
            download_succeed = False
            last_error: Exception | None = None
            for i in range(attempts):
                self.log.info(f"bot: download attempts {i + 1} / {attempts}")
                try:
                    ydl.extract_info(self.url)
                    download_succeed = True
                    break
                except Exception as e:
                    last_error = e
                    error_traceback = traceback.format_exc().split("During")[0]
                    error = error_traceback.rstrip().split("\n")[-1]
                    self.log.error(f"bot: download failed with error:\n {error}")

            if download_succeed:
                self.path = save_path
                self.ready = "yes"
                self.log.info(
                    f"bot: finished downloading url ({self.title}) {self.url}, saved to {self.path}.")
                self.downloading = False
                self._read_thumbnail_from_file(base_path + ".jpg")
                self.version += 1  # notify wrapper to save me
                return True
            else:
                for f in glob.glob(base_path + "*"):
                    os.remove(f)
                self.ready = "failed"
                self.downloading = False
                if last_error and self._is_drm_error(last_error):
                    raise PreparationFailedError(tr('drm_protected', item=format_title_html(self)))
                raise PreparationFailedError(tr('unable_download', item=format_title_html(self)))

    def _download_to_cache(self) -> None:
        """Hybrid mode (stream_urls_cache): download the media to the cache in
        the background while it is being streamed. Playback state is left
        untouched; once the file exists at self.path, future plays use it
        (see prefers_stream() and validate())."""
        if os.path.exists(self.path):
            return
        self._check_policy_for_preparation()
        util.clear_tmp_folder(self.temp_folder, self.config.getint('bot', 'tmp_folder_max_size'))
        base_path = os.path.join(self.temp_folder, self.id)
        self.log.info("url: background cache download of %s", self.url)
        try:
            with youtube_dl.YoutubeDL(self._download_ydl_opts(base_path)) as ydl:
                ydl.extract_info(self.url)
            self._read_thumbnail_from_file(base_path + ".jpg")
            self.version += 1  # notify wrapper to save me
            self.log.info("url: background cache download finished for %s", self.url)
        except Exception as e:
            self.log.info("url: background cache download failed for %s: %s", self.url, e)
            for f in glob.glob(base_path + "*"):
                with contextlib.suppress(OSError):
                    os.remove(f)

    def _read_thumbnail_from_file(self, path_thumbnail: str) -> None:
        if os.path.isfile(path_thumbnail):
            try:
                with open(path_thumbnail, "rb") as source:
                    im = open_image(source)
                self.thumbnail = self._prepare_thumbnail(im)
                im.close()
            except ArtworkRejected as error:
                self.log.warning("url: artwork rejected for %s: %s", path_thumbnail, error)
            except Exception:
                self.log.debug("url: could not read thumbnail %s", path_thumbnail)

    def _prepare_thumbnail(self, im: Image.Image) -> str:
        im.thumbnail((100, 100), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        im = im.convert('RGB')
        im.save(buffer, format="JPEG")
        return base64.b64encode(buffer.getvalue()).decode('utf-8')

    def to_dict(self) -> dict[str, Any]:
        dict = super().to_dict()
        dict['type'] = 'url'
        dict['url'] = self.url
        dict['duration'] = self.duration
        dict['path'] = self.path
        dict['title'] = self.title
        dict['thumbnail'] = self.thumbnail
        dict['is_live'] = self.is_live
        dict['stream_vod'] = self.stream_vod

        return dict

    def format_debug_string(self) -> str:
        return f"[url] {self.title} ({self.url})"

    def format_song_string(self, user: str) -> str:
        if self.ready in ['validated', 'yes']:
            title = escape(self.title) if self.title else "??"
            if self.is_live:
                title = tr("live_badge") + title
            return tr("url_item",
                      title=title,
                      url=escape(self.url, quote=True),
                      user=escape(user))
        return escape(self.url)

    def format_current_playing(self, user: str) -> str:
        display = tr("now_playing", item=self.format_song_string(user))

        if self.thumbnail:
            thumbnail_html = '<img width="80" src="data:image/jpge;base64,' + \
                             self.thumbnail + '"/>'
            display += "<br />" + thumbnail_html

        return display

    def format_title(self) -> str:
        return self.title if self.title else self.url

    def display_type(self) -> str:
        return tr("live") if self.is_live else tr("url")
