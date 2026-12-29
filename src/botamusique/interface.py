#!/usr/bin/python3

import contextlib
import ipaddress
import json
import logging
import math
import shutil
import sqlite3
import tempfile
import time
import uuid
import zipfile
from collections.abc import Callable, Iterable, MutableMapping
from pathlib import Path
from typing import Any, cast

from flask import (
    Blueprint,
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
)
from markupsafe import Markup
from werkzeug.utils import secure_filename
from werkzeug.wrappers import Response as WerkzeugResponse

from botamusique import util
from botamusique.constants import tr_web
from botamusique.database import Condition
from botamusique.localfiles import (
    LocalFiles,
    UnsafePath,
    cache_location,
    relative_parts,
)
from botamusique.media.file import FileItem
from botamusique.media.item import BaseItem
from botamusique.media.playlist import PlaylistFullError, get_playlist
from botamusique.media.radio import RadioItem
from botamusique.media.url import URLItem
from botamusique.media.url_from_playlist import PlaylistURLItem
from botamusique.mumbleBot import MumbleBot
from botamusique.url_policy import URLPolicyError, check_url
from botamusique.web_auth import (
    WebAuthenticator,
    current_identity,
    current_user,
    redact_sensitive_data,
)
from botamusique.web_server import (
    MULTIPART_HEADROOM_BYTES,
    WebAccessLogMiddleware,
    create_web_server,
)


class _UploadTooLarge(Exception):
    """Raised when a streamed upload exceeds max_upload_file_size."""


class _CappedStream:
    """Read wrapper that raises _UploadTooLarge past the byte cap."""

    def __init__(self, stream, max_bytes):
        self._stream = stream
        self._max = max_bytes
        self.written = 0

    def read(self, n=-1):
        chunk = self._stream.read(n)
        self.written += len(chunk)
        if self.written > self._max:
            raise _UploadTooLarge()
        return chunk


_FORWARDED_HEADERS = (
    "HTTP_X_SCRIPT_NAME",
    "HTTP_X_SCHEME",
    "HTTP_X_FORWARDED_SCHEME",
    "HTTP_X_FORWARDED_PROTO",
    "HTTP_X_REAL_IP",
)
_SCHEME_HEADERS = (
    "HTTP_X_SCHEME",
    "HTTP_X_FORWARDED_SCHEME",
    "HTTP_X_FORWARDED_PROTO",
)


class ReverseProxied:
    """Wrap the application in this middleware and configure the
    front-end server to add these headers, to let you quietly bind
    this to a URL other than / and to an HTTP scheme that is
    different than what is used locally.

    The external scheme can be supplied through X-Forwarded-Proto,
    X-Forwarded-Scheme, or the legacy X-Scheme header. If more than one is
    present, every value must be a single HTTP/HTTPS token and they must agree.

    In nginx:
    location /myprefix {
        proxy_pass http://192.168.0.1:5001;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Script-Name /myprefix;
        }

    :param app: the WSGI application
    :param trusted_proxies: networks (CIDR strings) whose X-Script-Name /
        X-Scheme / X-Forwarded-Scheme / X-Forwarded-Proto / X-Real-IP headers
        are honored. Defaults to loopback only; add the reverse proxy's address
        when it runs on another host. The proxy must overwrite or strip these
        headers from client requests.
    """

    def __init__(
        self,
        app: Callable[..., Iterable[bytes]],
        trusted_proxies: Iterable[str] = ("127.0.0.0/8", "::1"),
    ) -> None:
        self.app = app
        self.trusted_networks = [
            ipaddress.ip_network(net.strip(), strict=False)
            for net in trusted_proxies
            if net.strip()
        ]
        self._warned_peers: set[str] = set()

    def _peer_is_trusted(self, environ: MutableMapping[str, Any]) -> bool:
        remote = environ.get("REMOTE_ADDR", "")
        try:
            addr = ipaddress.ip_address(remote)
        except ValueError:
            return False
        return any(addr in net for net in self.trusted_networks)

    @staticmethod
    def _forwarded_scheme(environ: MutableMapping[str, Any]) -> str | None:
        values: list[str] = []
        for header in _SCHEME_HEADERS:
            if header not in environ:
                continue
            value = environ.get(header)
            if not isinstance(value, str):
                raise ValueError
            scheme = value.strip().lower()
            if scheme not in ("http", "https"):
                raise ValueError
            values.append(scheme)

        if not values:
            return None
        if any(scheme != values[0] for scheme in values[1:]):
            raise ValueError
        return values[0]

    @staticmethod
    def _bad_scheme_response(
        start_response: Callable[..., Any],
    ) -> Iterable[bytes]:
        body = b"Invalid or conflicting forwarded scheme headers\n"
        start_response(
            "400 Bad Request",
            [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Content-Length", str(len(body))),
            ],
        )
        return [body]

    def __call__(
        self, environ: MutableMapping[str, Any], start_response: Callable[..., Any]
    ) -> Iterable[bytes]:
        if self._peer_is_trusted(environ):
            # Validate before changing any WSGI state so a rejected request
            # cannot partially apply a prefix, scheme, or client address.
            try:
                scheme = self._forwarded_scheme(environ)
            except ValueError:
                remote = environ.get("REMOTE_ADDR", "")
                if remote not in self._warned_peers:
                    self._warned_peers.add(remote)
                    log.warning(
                        "web: rejecting invalid or conflicting forwarded scheme "
                        "headers from trusted peer %s",
                        remote,
                    )
                return self._bad_scheme_response(start_response)

            script_name = environ.get("HTTP_X_SCRIPT_NAME", "")
            if script_name:
                environ["SCRIPT_NAME"] = script_name
                path_info = environ["PATH_INFO"]
                if path_info.startswith(script_name):
                    environ["PATH_INFO"] = path_info[len(script_name) :]

            if scheme is not None:
                environ["wsgi.url_scheme"] = scheme
            real_ip = environ.get("HTTP_X_REAL_IP", "")
            if real_ip:
                environ["REMOTE_ADDR"] = real_ip
        elif any(h in environ for h in _FORWARDED_HEADERS):
            # Warn once per peer so existing reverse-proxy users see why their
            # prefix/scheme/client-IP stopped applying after the upgrade.
            remote = environ.get("REMOTE_ADDR", "")
            if remote not in self._warned_peers:
                self._warned_peers.add(remote)
                log.warning(
                    "web: ignoring X-Script-Name/X-Scheme/X-Forwarded-Scheme/"
                    "X-Forwarded-Proto/X-Real-IP from untrusted peer %s. "
                    "If this is your reverse proxy, add its address/CIDR to "
                    "'trusted_proxies' in the [webinterface] section of configuration.ini.",
                    remote,
                )
        return self.app(environ, start_response)


root_dir = Path(__file__).parent
log = logging.getLogger("bot")


_TAG_COLORS = (
    "primary",
    "secondary",
    "success",
    "danger",
    "warning",
    "info",
    "light",
    "dark",
)


def tag_color(tag: str) -> str:
    return _TAG_COLORS[hash(tag) % 8]


class WebInterface:
    """Flask web remote control, owning its bot reference and auth state."""

    def __init__(self, bot: MumbleBot) -> None:
        self.bot = bot
        self.auth = WebAuthenticator(bot)
        self.bp = Blueprint("main", __name__)
        self.app: Flask = Flask(
            __name__,
            template_folder=root_dir.joinpath("web", "templates"),
            static_folder=root_dir.joinpath("static"),
        )
        access_address = self.bot.config.get(
            "webinterface", "access_address", fallback=""
        )
        self.app.config.update(
            SESSION_COOKIE_HTTPONLY=True,
            SESSION_COOKIE_SAMESITE="Lax",
            # Secure is enabled for HTTPS deployments, including HTTPS
            # terminated at a trusted reverse proxy.
            SESSION_COOKIE_SECURE=access_address.lower().startswith("https://"),
        )
        self.app.register_error_handler(PlaylistFullError, self._playlist_full)
        # Translations may contain intentional markup (e.g. <br />); like the
        # templates themselves, the shipped lang files are trusted input.
        # Annotated as dict[str, Any]: ty infers jinja_env.globals' value type
        # from Jinja's built-in globals, which would reject our own entries.
        jinja_globals: dict[str, Any] = self.app.jinja_env.globals
        jinja_globals["tr"] = lambda key, *a, **kw: Markup(
            tr_web(key, *a, **kw)
        )
        self._register_routes()
        self.app.register_blueprint(self.bp)

    def _register_routes(self) -> None:
        # Read-only pages also accept POST: the token login form posts back to
        # the page it is rendered on (action="."), and requires_auth's CSRF
        # gate guards every POST uniformly, so this adds no unguarded surface.
        self.bp.add_url_rule(
            "/", "index", self.auth.requires_auth(self.index), methods=["GET", "POST"]
        )
        self.bp.add_url_rule(
            "/playlist",
            "playlist",
            self.auth.requires_auth(self.playlist),
            methods=["GET", "POST"],
        )
        self.bp.add_url_rule(
            "/post", "post", self.auth.requires_auth(self.post), methods=["POST"]
        )
        self.bp.add_url_rule(
            "/library/info",
            "library_info",
            self.auth.requires_auth(self.library_info),
            methods=["GET", "POST"],
        )
        self.bp.add_url_rule(
            "/library",
            "library",
            self.auth.requires_auth(self.library),
            methods=["POST"],
        )
        self.bp.add_url_rule(
            "/upload", "upload", self.auth.requires_auth(self.upload), methods=["POST"]
        )
        self.bp.add_url_rule(
            "/download",
            "download",
            self.auth.requires_auth(self.download),
            methods=["GET", "POST"],
        )

    def init_proxy(self) -> None:
        if self.bot.is_proxied:
            trusted = self.bot.config.get(
                "webinterface", "trusted_proxies", fallback="127.0.0.0/8, ::1"
            )
            self.app.wsgi_app = ReverseProxied(
                self.app.wsgi_app, trusted.split(",")
            )

    def _playlist_full(self, error: PlaylistFullError) -> tuple[Response, int]:
        return jsonify({"error": tr_web("playlist_full", max=error.limit)}), 403

    def _validate_remote_url(self, url: str) -> None:
        try:
            check_url(url, self.bot.config, self.bot.db)
        except URLPolicyError as error:
            abort(403 if error.reason == "banned" else 400)

    def create_server(self, host: str, port: int) -> Any:
        """Build (but do not start) the embedded Waitress web server.

        The access-log middleware wraps the (possibly ReverseProxied-wrapped)
        WSGI app and is handed to the server directly rather than assigned to
        app.wsgi_app, so test_client() requests stay silent.
        """
        try:
            max_upload = util.parse_file_size(
                self.bot.config.get(
                    "webinterface", "max_upload_file_size", fallback="30M"
                )
            )
        except ValueError:
            # A garbage value already breaks the upload endpoint itself; keep
            # the interface up and backstop with the documented default.
            log.error(
                "web: invalid max_upload_file_size %r; using 30M as the "
                "server request-body limit",
                self.bot.config.get("webinterface", "max_upload_file_size", fallback=""),
            )
            max_upload = util.parse_file_size("30M")
        return create_web_server(
            WebAccessLogMiddleware(self.app.wsgi_app),
            host=host,
            port=port,
            max_request_body_size=max_upload + MULTIPART_HEADROOM_BYTES,
        )

    def run(self, port: int, host: str) -> None:
        self.create_server(host, port).run()

    def build_tags_color_lookup(self) -> dict[str, str]:
        color_lookup = {}
        for tag in self.bot.music_db.query_all_tags():
            color_lookup[tag] = tag_color(tag)

        return color_lookup

    def get_all_dirs(self) -> list[str]:
        return list(self.local_folders())

    def local_folders(self) -> dict[str, str]:
        """Resolve public folder labels through server-owned storage metadata."""
        paths = set(LocalFiles(self.bot.music_folder).folders().values())
        registry = json.loads(self.bot.db.get("library", "folders", fallback="{}"))
        aliases = {path: label for label, path in registry.items()}
        return {aliases.get(path, path): path for path in sorted(paths)}

    def delete_local_item(self, item) -> None:
        if item.type == "file":
            try:
                LocalFiles(self.bot.music_folder).delete(item.path)
            except FileNotFoundError:
                pass
            except OSError, UnsafePath:
                abort(403)

    def validate_item_storage(self, item) -> None:
        try:
            if item.type == "file":
                store, name = LocalFiles(self.bot.music_folder), item.path
            elif item.type == "url":
                store, name = cache_location(self.bot.cache.tmp_folder, item.path)
            else:
                return
            with store.open(name):
                pass
        except FileNotFoundError:
            # A stale library record can still be removed without touching storage.
            pass
        except OSError, UnsafePath:
            abort(403)

    def media_source(self, item):
        if item["type"] == "file":
            return LocalFiles(self.bot.music_folder).open(item["path"])
        if item["type"] == "url":
            store, name = cache_location(self.bot.cache.tmp_folder, item["path"])
            return store.open(name)
        abort(404)

    def index(self) -> str:
        return render_template("index.template.html")

    def playlist(self) -> Response:
        if len(self.bot.playlist) == 0:
            return jsonify(
                {"items": [], "current_index": -1, "length": 0, "start_from": 0}
            )

        DEFAULT_DISPLAY_COUNT = 11
        _from = 0
        _to = 10

        if "range_from" in request.args and "range_to" in request.args:
            try:
                _from = int(request.args["range_from"])
                _to = int(request.args["range_to"])
            except ValueError:
                abort(400)
            _from = max(0, _from)
            _to = max(_from, _to)
        else:
            if self.bot.playlist.current_index - int(DEFAULT_DISPLAY_COUNT / 2) > 0:
                _from = self.bot.playlist.current_index - int(DEFAULT_DISPLAY_COUNT / 2)
                _to = _from - 1 + DEFAULT_DISPLAY_COUNT

        tags_color_lookup = self.build_tags_color_lookup()  # TODO: cached this?
        items = []

        for index, item_wrapper in enumerate(self.bot.playlist[_from : _to + 1]):
            tag_tuples = []
            for tag in item_wrapper.item().tags:
                tag_tuples.append([tag, tags_color_lookup[tag]])

            item: BaseItem = item_wrapper.item()

            title = item.format_title()
            artist = "??"
            path = ""
            duration = 0
            if isinstance(item, FileItem):
                path = item.path
                if item.artist:
                    artist = item.artist
                duration = item.duration
            elif isinstance(item, PlaylistURLItem):
                # Must be checked before URLItem: PlaylistURLItem subclasses
                # URLItem, so the URLItem branch would otherwise swallow it
                # (and the playlist title would never be shown as artist).
                path = item.url
                artist = item.playlist_title
                duration = item.duration
            elif isinstance(item, URLItem):
                path = item.url
                duration = item.duration
            elif isinstance(item, RadioItem):
                path = item.url

            thumb = ""
            if item.type != "radio" and item.thumbnail:
                thumb = f"data:image/PNG;base64,{item.thumbnail}"
            else:
                thumb = "static/image/unknown-album.png"

            items.append(
                {
                    "index": _from + index,
                    "id": item.id,
                    "type": item.display_type(),
                    "path": path,
                    "title": title,
                    "artist": artist,
                    "thumbnail": thumb,
                    "tags": tag_tuples,
                    "duration": duration,
                }
            )

        return jsonify(
            {
                "items": items,
                "current_index": self.bot.playlist.current_index,
                "length": len(self.bot.playlist),
                "start_from": _from,
            }
        )

    def status(self) -> Response:
        bot_version = self.bot.get_version()
        if len(self.bot.playlist) > 0:
            return jsonify(
                {
                    "ver": self.bot.playlist.version,
                    "current_index": self.bot.playlist.current_index,
                    "empty": False,
                    "play": not self.bot.is_pause,
                    "mode": self.bot.playlist.mode,
                    "volume": self.bot.volume_helper.plain_volume_set,
                    "playhead": self.bot.playhead,
                    "bot_version": bot_version,
                }
            )

        else:
            return jsonify(
                {
                    "ver": self.bot.playlist.version,
                    "current_index": self.bot.playlist.current_index,
                    "empty": True,
                    "play": not self.bot.is_pause,
                    "mode": self.bot.playlist.mode,
                    "volume": self.bot.volume_helper.plain_volume_set,
                    "playhead": 0,
                    "bot_version": bot_version,
                }
            )

    def post(self) -> Response:

        payload = cast(
            dict[str, Any], request.get_json() if request.is_json else request.form
        )
        if payload:
            log.debug(
                f"web: Post request from {request.remote_addr} (user: {current_user()}): {redact_sensitive_data(payload)!s}"
            )

            if "add_item_at_once" in payload:
                music_wrapper = self.bot.cache.get_cached_wrapper_by_id(
                    payload["add_item_at_once"], current_user()
                )
                if music_wrapper:
                    self.bot.playlist.insert(
                        self.bot.playlist.current_index + 1, music_wrapper
                    )
                    log.info(
                        "web: add to playlist(next): "
                        + music_wrapper.format_debug_string()
                    )
                    if not self.bot.is_pause:
                        self.bot.interrupt()
                    else:
                        self.bot.is_pause = False
                else:
                    abort(404)

            if "add_item_bottom" in payload:
                music_wrapper = self.bot.cache.get_cached_wrapper_by_id(
                    payload["add_item_bottom"], current_user()
                )

                if music_wrapper:
                    self.bot.playlist.append(music_wrapper)
                    log.info(
                        "web: add to playlist(bottom): "
                        + music_wrapper.format_debug_string()
                    )
                else:
                    abort(404)

            elif "add_item_next" in payload:
                music_wrapper = self.bot.cache.get_cached_wrapper_by_id(
                    payload["add_item_next"], current_user()
                )
                if music_wrapper:
                    self.bot.playlist.insert(
                        self.bot.playlist.current_index + 1, music_wrapper
                    )
                    log.info(
                        "web: add to playlist(next): "
                        + music_wrapper.format_debug_string()
                    )
                else:
                    abort(404)

            elif "add_url" in payload:
                url = util.get_url_from_input(str(payload["add_url"]))
                if not url:
                    abort(400)
                self._validate_remote_url(url)
                music_wrapper = self.bot.cache.get_cached_wrapper_from_scrap(
                    type="url", url=url, user=current_user()
                )
                self.bot.playlist.append(music_wrapper)

                log.info("web: add to playlist: " + music_wrapper.format_debug_string())
                if len(self.bot.playlist) == 2:
                    # If I am the second item on the playlist. (I am the next one!)
                    self.bot.async_download_next()

            elif "add_radio" in payload:
                url = util.get_url_from_input(str(payload["add_radio"]))
                if not url:
                    abort(400)
                self._validate_remote_url(url)
                music_wrapper = self.bot.cache.get_cached_wrapper_from_scrap(
                    type="radio", url=url, user=current_user()
                )
                self.bot.playlist.append(music_wrapper)

                log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())

            elif "delete_music" in payload:
                try:
                    index = int(payload["delete_music"])
                except ValueError, TypeError:
                    abort(400)
                if not 0 <= index < len(self.bot.playlist):
                    abort(400)
                music_wrapper = self.bot.playlist[index]
                log.info(
                    "web: delete from playlist: " + music_wrapper.format_debug_string()
                )

                if len(self.bot.playlist) >= int(payload["delete_music"]):
                    index = int(payload["delete_music"])

                    if index == self.bot.playlist.current_index:
                        # remove() steps current_index back itself; interrupt
                        # so the bot advances to the displaced item.
                        self.bot.playlist.remove(index)
                        if not self.bot.is_pause:
                            self.bot.interrupt()
                    else:
                        self.bot.playlist.remove(index)

            elif "play_music" in payload:
                try:
                    index = int(payload["play_music"])
                except ValueError, TypeError:
                    abort(400)
                if not 0 <= index < len(self.bot.playlist):
                    abort(400)
                music_wrapper = self.bot.playlist[index]
                log.info("web: jump to: " + music_wrapper.format_debug_string())

                if len(self.bot.playlist) >= int(payload["play_music"]):
                    self.bot.play(int(payload["play_music"]))
                    time.sleep(0.1)
            elif "move_playhead" in payload:
                current = self.bot.playlist.current_item()
                try:
                    position = float(payload["move_playhead"])
                except ValueError, TypeError:
                    abort(400)
                if current is not None and 0 <= position < current.item().duration:
                    log.info(
                        f"web: move playhead to {float(payload['move_playhead'])} s."
                    )
                    self.bot.play(self.bot.playlist.current_index, position)

            elif "delete_item_from_library" in payload:
                _id = payload["delete_item_from_library"]
                if not self.bot.is_admin(current_user(), current_identity()):
                    abort(403)
                item = self.bot.cache.get_item_by_id(_id)
                if item is None:
                    abort(404)
                self.validate_item_storage(item)
                self.delete_local_item(item)
                self.bot.playlist.remove_by_id(_id)

                self.bot.cache.free_and_delete(_id)
                time.sleep(0.1)

            elif "add_tag" in payload:
                music_wrappers = self.bot.cache.get_cached_wrappers_by_tags(
                    [payload["add_tag"]], current_user()
                )
                for music_wrapper in music_wrappers:
                    log.info(
                        "cmd: add to playlist: " + music_wrapper.format_debug_string()
                    )
                self.bot.playlist.extend(music_wrappers)

            elif "action" in payload:
                action = payload["action"]
                if action == "random":
                    if self.bot.playlist.mode != "random":
                        self.bot.playlist = get_playlist(
                            "random",
                            self.bot.cache,
                            self.bot.db,
                            self.bot.music_db,
                            self.bot.config,
                            self.bot.send_channel_msg,
                            self.bot.playlist,
                        )
                    else:
                        self.bot.playlist.randomize()
                    self.bot.interrupt()
                    self.bot.db.set("playlist", "playback_mode", "random")
                    log.info("web: playback mode changed to random.")
                if action == "one-shot":
                    self.bot.playlist = get_playlist(
                        "one-shot",
                        self.bot.cache,
                        self.bot.db,
                        self.bot.music_db,
                        self.bot.config,
                        self.bot.send_channel_msg,
                        self.bot.playlist,
                    )
                    self.bot.db.set("playlist", "playback_mode", "one-shot")
                    log.info("web: playback mode changed to one-shot.")
                if action == "repeat":
                    self.bot.playlist = get_playlist(
                        "repeat",
                        self.bot.cache,
                        self.bot.db,
                        self.bot.music_db,
                        self.bot.config,
                        self.bot.send_channel_msg,
                        self.bot.playlist,
                    )
                    self.bot.db.set("playlist", "playback_mode", "repeat")
                    log.info("web: playback mode changed to repeat.")
                if action == "autoplay":
                    self.bot.playlist = get_playlist(
                        "autoplay",
                        self.bot.cache,
                        self.bot.db,
                        self.bot.music_db,
                        self.bot.config,
                        self.bot.send_channel_msg,
                        self.bot.playlist,
                    )
                    self.bot.db.set("playlist", "playback_mode", "autoplay")
                    log.info("web: playback mode changed to autoplay.")
                if action == "rescan":
                    self.bot.cache.refresh_dir_cache()
                    self.bot.music_db.manage_special_tags()
                    log.info("web: Local file cache refreshed.")
                elif action == "stop":
                    if (
                        self.bot.config.getboolean("bot", "clear_when_stop_in_oneshot")
                        and self.bot.playlist.mode == "one-shot"
                    ):
                        self.bot.clear()
                    else:
                        self.bot.stop()
                elif action == "next":
                    if not self.bot.is_pause:
                        self.bot.interrupt()
                    else:
                        self.bot.playlist.next()
                        self.bot.wait_for_ready = True
                elif action == "pause":
                    self.bot.pause()
                elif action == "resume":
                    self.bot.resume()
                elif action == "clear":
                    self.bot.clear()
                elif action == "volume_up":
                    if self.bot.volume_helper.plain_volume_set + 0.03 < 1.0:
                        self.bot.volume_helper.set_volume(
                            self.bot.volume_helper.plain_volume_set + 0.03
                        )
                    else:
                        self.bot.volume_helper.set_volume(1.0)
                    self.bot.db.set(
                        "bot", "volume", str(self.bot.volume_helper.plain_volume_set)
                    )
                    log.info(
                        f"web: volume up to {int(self.bot.volume_helper.plain_volume_set * 100)}"
                    )
                elif action == "volume_down":
                    if self.bot.volume_helper.plain_volume_set - 0.03 > 0:
                        self.bot.volume_helper.set_volume(
                            self.bot.volume_helper.plain_volume_set - 0.03
                        )
                    else:
                        self.bot.volume_helper.set_volume(1.0)
                    self.bot.db.set(
                        "bot", "volume", str(self.bot.volume_helper.plain_volume_set)
                    )
                    log.info(
                        f"web: volume down to {int(self.bot.volume_helper.plain_volume_set * 100)}"
                    )
                elif action == "volume_set_value" and "new_volume" in payload:
                    try:
                        new_volume = float(payload["new_volume"])
                    except ValueError, TypeError:
                        abort(400)
                    if new_volume > 1:
                        self.bot.volume_helper.set_volume(1.0)
                    elif new_volume < 0:
                        self.bot.volume_helper.set_volume(0)
                    else:
                        # value for new volume is between 0 and 1, round to two decimal digits
                        self.bot.volume_helper.set_volume(round(new_volume, 2))

                    self.bot.db.set(
                        "bot",
                        "volume",
                        str(self.bot.volume_helper.plain_volume_set),
                    )
                    log.info(
                        f"web: volume set to {int(self.bot.volume_helper.plain_volume_set * 100)}"
                    )

        return self.status()

    def build_library_query_condition(self, form: dict[str, Any]) -> Condition:
        try:
            condition = Condition()

            types = form["type"].split(",")
            sub_cond = Condition()
            for type in types:
                sub_cond.or_equal("type", type)
            condition.and_sub_condition(sub_cond)

            if form["type"] == "file":
                folder = self.local_folders().get(form["dir"])
                if folder is None:
                    abort(403)
                if folder == ".":
                    folder = ""
                if not folder.endswith("/") and folder:
                    folder += "/"
                condition.and_like("path", folder + "%")

            tags = form["tags"].split(",")
            for tag in tags:
                if tag:
                    condition.and_like("tags", f"%{tag},%", case_sensitive=False)

            _keywords = form["keywords"].split(" ")
            keywords = []
            for kw in _keywords:
                if kw:
                    keywords.append(kw)

            for keyword in keywords:
                condition.and_like("keywords", f"%{keyword}%", case_sensitive=False)

            condition.order_by("create_at", desc=True)

            return condition
        except KeyError:
            abort(400)

    def library_info(self) -> Response:

        while self.bot.cache.dir_lock.locked():
            time.sleep(0.1)

        tags = self.bot.music_db.query_all_tags()
        max_upload_file_size = util.parse_file_size(
            self.bot.config.get("webinterface", "max_upload_file_size")
        )

        return jsonify(
            {
                "dirs": self.get_all_dirs(),
                "upload_enabled": self.bot.config.getboolean(
                    "webinterface", "upload_enabled"
                )
                or self.bot.is_admin(current_user(), current_identity()),
                "delete_allowed": self.bot.is_admin(
                    current_user(), current_identity()
                ),
                "tags": tags,
                "max_upload_file_size": max_upload_file_size,
            }
        )

    def library(self) -> WerkzeugResponse:
        ITEM_PER_PAGE = 10

        payload = cast(dict[str, Any], request.form if request.form else request.json)
        if payload:
            log.debug(
                f"web: Post request from {request.remote_addr} (user: {current_user()}): {redact_sensitive_data(payload)!s}"
            )

            if payload.get("action") not in ["add", "query", "delete"]:
                abort(400)
            if "action" in payload:
                condition = self.build_library_query_condition(payload)

                total_count = 0
                with contextlib.suppress(sqlite3.OperationalError):
                    total_count = self.bot.music_db.query_music_count(condition)

                if not total_count:
                    return jsonify({"items": [], "total_pages": 0, "active_page": 0})

                if payload["action"] == "add":
                    items = self.bot.cache.dicts_to_items(
                        self.bot.music_db.query_music(condition)
                    )
                    music_wrappers = []
                    for item in items:
                        music_wrapper = self.bot.cache.get_cached_wrapper(
                            item, current_user()
                        )
                        if music_wrapper is None:
                            continue
                        music_wrappers.append(music_wrapper)

                        log.info(
                            "cmd: add to playlist: "
                            + music_wrapper.format_debug_string()
                        )

                    self.bot.playlist.extend(music_wrappers)

                    return redirect("./", code=302)
                elif payload["action"] == "delete":
                    if self.bot.is_admin(current_user(), current_identity()):
                        items = self.bot.cache.dicts_to_items(
                            self.bot.music_db.query_music(condition)
                        )
                        # Validate the entire batch before changing files or library state.
                        for item in items:
                            self.validate_item_storage(item)
                        for item in items:
                            self.delete_local_item(item)
                            self.bot.playlist.remove_by_id(item.id)
                            self.bot.cache.free_and_delete(item.id)

                        time.sleep(0.1)
                        return redirect("./", code=302)
                    else:
                        abort(403)
                else:
                    page_count = math.ceil(total_count / ITEM_PER_PAGE)

                    try:
                        current_page = int(payload["page"]) if "page" in payload else 1
                    except ValueError, TypeError:
                        current_page = 1
                    if current_page <= page_count:
                        condition.offset((current_page - 1) * ITEM_PER_PAGE)
                    else:
                        current_page = 1

                    condition.limit(ITEM_PER_PAGE)
                    items = self.bot.cache.dicts_to_items(
                        self.bot.music_db.query_music(condition)
                    )

                    results = []
                    for item in items:
                        result = {
                            "id": item.id,
                            "title": item.title,
                            "type": item.display_type(),
                            "tags": [(tag, tag_color(tag)) for tag in item.tags],
                        }
                        if item.type != "radio" and item.thumbnail:
                            result["thumb"] = f"data:image/PNG;base64,{item.thumbnail}"
                        else:
                            result["thumb"] = "static/image/unknown-album.png"

                        if item.type == "file":
                            result["path"] = item.path
                            result["artist"] = item.artist
                        else:
                            result["path"] = item.url
                            result["artist"] = "??"

                        results.append(result)

                    return jsonify(
                        {
                            "items": results,
                            "total_pages": page_count,
                            "active_page": current_page,
                        }
                    )
            elif payload["action"] == "edit_tags":
                tags = list(
                    dict.fromkeys(payload["tags"].split(","))
                )  # remove duplicated items
                if payload["id"] in self.bot.cache:
                    music_wrapper = self.bot.cache.get_cached_wrapper_by_id(
                        payload["id"], current_user()
                    )
                    if music_wrapper is None:
                        abort(404)
                    music_wrapper.clear_tags()
                    music_wrapper.add_tags(tags)
                    self.bot.playlist.version += 1
                else:
                    item = self.bot.music_db.query_music_by_id(payload["id"])
                    if item is None:
                        abort(404)
                    item["tags"] = tags
                    self.bot.music_db.insert_music(item)
                return redirect("./", code=302)
            else:
                abort(400)

        else:
            abort(400)

    def upload(self) -> tuple[str, int]:

        if not self.bot.config.getboolean("webinterface", "upload_enabled"):
            abort(403)

        file = request.files["file"]
        if not file:
            abort(400)

        # The original name is display metadata; storage uses a generated name.
        original_name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        if not original_name.strip():
            abort(400)

        if not ("audio" in file.mimetype or "video" in file.mimetype):
            return "Unsupported media type!", 415

        label = request.form.get("targetdir", "").strip() or "Uploads"
        store = LocalFiles(self.bot.music_folder)
        try:
            # Serialize with rescans and other uploads: partially written files must
            # not be indexed, and folder-label registrations must not overwrite peers.
            with self.bot.cache.dir_lock:
                choices = self.local_folders()
                directory = choices.get(label)
                if directory is None:
                    # A new folder label is data, never a path. Nested user paths are forbidden.
                    if len(relative_parts(label)) != 1 or len(label) > 128:
                        abort(400)
                    directory = "uploads/" + uuid.uuid4().hex
                extension = Path(original_name).suffix.lower()
                if extension not in {
                    ".mp3",
                    ".mp4",
                    ".m4a",
                    ".m4b",
                    ".m4p",
                    ".ogg",
                    ".opus",
                    ".flac",
                    ".wav",
                    ".webm",
                    ".aac",
                }:
                    extension = ".media"
                relative = (
                    directory + "/" + uuid.uuid4().hex + extension
                    if directory != "."
                    else uuid.uuid4().hex + extension
                )
                max_bytes = util.parse_file_size(
                    self.bot.config.get(
                        "webinterface", "max_upload_file_size", fallback="30M"
                    )
                )
                if request.content_length and request.content_length > max_bytes:
                    abort(413)
                with store.open(relative, create=True) as output:
                    try:
                        # Hard cap on the streamed bytes: Content-Length may lie.
                        # _CappedStream duck-types the read() that
                        # FileStorage.save() uses (shutil.copyfileobj); the cast
                        # documents that for the type checker.
                        file.stream = cast(Any, _CappedStream(file.stream, max_bytes))
                        file.save(output)
                    except BaseException:
                        output.close()
                        store.delete(relative)
                        raise
                registry = json.loads(
                    self.bot.db.get("library", "folders", fallback="{}")
                )
                registered = label not in registry
                try:
                    if registered:
                        registry[label] = directory
                    self.bot.db.set("library", "folders", json.dumps(registry))
                    item = FileItem(relative, self.bot.music_folder)
                    item.title = (
                        request.form.get("name", "").strip()[:256]
                        or Path(original_name).stem
                    )
                    item.keywords = item.title + " " + item.artist
                    self.bot.music_db.insert_music(item.to_dict())
                except BaseException:
                    # Post-save failure: remove the stored file so it is not
                    # orphaned (and picked up by the next rescan), and roll
                    # back a folder-label registration made above.
                    with contextlib.suppress(OSError, UnsafePath):
                        store.delete(relative)
                    if registered:
                        registry.pop(label, None)
                        self.bot.db.set("library", "folders", json.dumps(registry))
                    raise
        except FileExistsError:
            return "File existed!", 409
        except _UploadTooLarge:
            return "File too large!", 413
        except UnsafePath:
            abort(403)
        except OSError:
            log.exception("web: local file upload failed")
            abort(403)

        return "", 200

    def download(self) -> Response:

        try:
            if request.args.get("id"):
                rows = self.bot.music_db.query_music(
                    Condition().and_equal("id", request.args["id"])
                )
                if not rows:
                    abort(404)
                item = rows[0]
                source = self.media_source(item)
                name = secure_filename(item["title"]) or "music"
                name += Path(item["path"]).suffix
                try:
                    response = send_file(source, as_attachment=True, download_name=name)
                except BaseException:
                    source.close()
                    raise
            else:
                rows = self.bot.music_db.query_music(
                    self.build_library_query_condition(request.args)
                )
                source = tempfile.TemporaryFile()  # noqa: SIM115 -- lifetime tied to the response (call_on_close)
                try:
                    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
                        for item in rows:
                            if item["type"] not in ("file", "url"):
                                continue
                            name = (
                                (secure_filename(item["title"]) or "music")
                                + "-"
                                + item["id"][:8]
                                + Path(item["path"]).suffix
                            )
                            with (
                                self.media_source(item) as media_input,
                                archive.open(name, "w") as output,
                            ):
                                shutil.copyfileobj(media_input, output)
                    source.seek(0)
                    response = send_file(
                        source, as_attachment=True, download_name="music.zip"
                    )
                except BaseException:
                    source.close()
                    raise
            response.call_on_close(source.close)
            return response
        except OSError, UnsafePath:
            abort(403)
