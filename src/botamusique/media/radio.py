import contextlib
import json
import logging
import re
import struct
import traceback
from configparser import ConfigParser
from html import escape
from typing import Any

import requests

from botamusique.constants import tr_cli as tr
from botamusique.database import SettingsDatabase
from botamusique.media.item import BaseItem, ValidationFailedError
from botamusique.url_policy import (
    URLPolicyError,
    canonicalize_url,
    check_url,
    generate_url_id,
    is_url_banned,
    request_with_policy,
)

log = logging.getLogger("bot")

MAX_RADIO_DESCRIPTION_BYTES = 64 * 1024
MAX_RADIO_ICY_INTERVAL = 1024 * 1024
MAX_RADIO_ICY_METADATA = 64 * 1024


def _read_bounded(stream: Any, max_bytes: int) -> bytes:
    """Read a response body without ever issuing an unbounded read."""
    chunks: list[bytes] = []
    total = 0
    while total <= max_bytes:
        chunk = stream.read(min(64 * 1024, max_bytes + 1 - total))
        if not isinstance(chunk, (bytes, bytearray)):
            raise ValueError("radio stream returned a non-byte chunk")
        if not chunk:
            break
        chunks.append(bytes(chunk))
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("radio response exceeds its size budget")
    return b"".join(chunks)


def _response_json(response: Any) -> Any:
    """Decode a small JSON response and always release the network stream."""
    try:
        raw = getattr(response, "raw", None)
        if raw is not None and hasattr(raw, "read"):
            return json.loads(_read_bounded(raw, MAX_RADIO_DESCRIPTION_BYTES))
        content = getattr(response, "content", None)
        if isinstance(content, (bytes, bytearray, str)):
            if len(content) > MAX_RADIO_DESCRIPTION_BYTES:
                raise ValueError("radio response exceeds its size budget")
            return json.loads(content)
        # Small legacy test transports sometimes expose only json().  Real
        # requests responses use stream=True and therefore take the bounded
        # raw/content branches above.
        return response.json()
    finally:
        with contextlib.suppress(Exception):
            close = getattr(response, "close", None)
            if callable(close):
                close()


def _radio_request(
    method: str,
    url: str,
    config: ConfigParser | None,
    settings_db: SettingsDatabase | None,
    **kwargs: Any,
) -> requests.Response:
    # Even standalone callers get canonical URL and redirect checks.  Private
    # destination filtering remains controlled by the optional config, as it
    # is for bot-owned requests; omitting config must not bypass URL parsing.
    return request_with_policy(
        method,
        url,
        config if config is not None else ConfigParser(),
        settings_db,
        request_get=requests.get,
        request_head=requests.head,
        **kwargs,
    )


def _close_response(response: Any) -> None:
    with contextlib.suppress(Exception):
        close = getattr(response, "close", None)
        if callable(close):
            close()


def get_radio_server_description(
    url: str,
    config: ConfigParser | None = None,
    settings_db: SettingsDatabase | None = None,
) -> str:
    """Fetch a station description within the URL and response-size policy."""
    log.debug("radio: fetching radio server description")
    canonical = canonicalize_url(url) or url
    match = re.search(r"(https?://[^/]*)", canonical, re.IGNORECASE)
    if match is None:
        return url
    base_url = match.group(1)
    url_icecast = base_url + "/status-json.xsl"
    url_shoutcast = base_url + "/stats?json=1"
    try:
        response = _radio_request(
            "head", url_shoutcast, config, settings_db, timeout=3
        )
        try:
            audio = response.headers.get("content-type", "").startswith(
                ("audio/", "video/")
            )
        finally:
            _close_response(response)
        if not audio:
            response = _radio_request(
                "get", url_shoutcast, config, settings_db,
                timeout=10, stream=True,
            )
            data = _response_json(response)
            return data["servertitle"]
    except (
        requests.exceptions.RequestException,
        URLPolicyError,
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
        ValueError,
        RecursionError,
    ):
        error_traceback = traceback.format_exc()
        error = error_traceback.rstrip().split("\n")[-1]
        log.debug(
            "radio: unsuccessful attempts on fetching radio description (shoutcast): "
            + error
        )

    try:
        response = _radio_request(
            "head", url_icecast, config, settings_db, timeout=3
        )
        try:
            audio = response.headers.get("content-type", "").startswith(
                ("audio/", "video/")
            )
        finally:
            _close_response(response)
        if not audio:
            response = _radio_request(
                "get", url_icecast, config, settings_db,
                timeout=10, stream=True,
            )
            data = _response_json(response)
            source = data["icestats"]["source"]
            if type(source) is list:
                source = source[0]
            title_server = source["server_name"]
            if "server_description" in source:
                title_server += " - " + source["server_description"]
            return title_server
    except (
        requests.exceptions.RequestException,
        URLPolicyError,
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
        ValueError,
        RecursionError,
    ):
        error_traceback = traceback.format_exc()
        error = error_traceback.rstrip().split("\n")[-1]
        log.debug(
            "radio: unsuccessful attempts on fetching radio description (icecast): "
            + error
        )

    return url


def get_radio_title(
    url: str,
    config: ConfigParser | None = None,
    settings_db: SettingsDatabase | None = None,
) -> str:
    """Read bounded ICY metadata through the same URL policy as playback."""
    log.debug("radio: fetching radio server title")
    response = None
    try:
        response = _radio_request(
            "get", url, config, settings_db,
            headers={"Icy-MetaData": "1"}, stream=True, timeout=10,
        )
        raw = getattr(response, "raw", None)
        if raw is None or not hasattr(raw, "read"):
            raise ValueError("radio response has no readable stream")
        # Clamp both ends: read(-1) means "read everything" on raw streams.
        icy_metaint_header = max(
            0,
            min(int(response.headers["icy-metaint"]), MAX_RADIO_ICY_INTERVAL),
        )
        raw.read(icy_metaint_header)
        metadata_length = struct.unpack("B", raw.read(1))[0] * 16
        metadata = raw.read(
            min(metadata_length, MAX_RADIO_ICY_METADATA)
        ).rstrip(b"\0")
        log.debug("radio: received %d bytes of ICY metadata", len(metadata))
        match = re.search(rb"StreamTitle='([^']*)';", metadata)
        if match:
            title = match.group(1)
            if title:
                return title.decode("utf-8")
    except (
        requests.exceptions.RequestException,
        URLPolicyError,
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
        struct.error,
    ):
        # Metadata is optional and server-controlled; malformed data must not
        # escape into the audio/main thread or a playlist validation worker.
        log.debug("radio: unsuccessful attempts on fetching radio title (icy)")
    finally:
        if response is not None:
            _close_response(response)
    return url


class RadioItem(BaseItem):
    def __init__(
        self,
        url: str,
        name: str = "",
        config: ConfigParser | None = None,
        settings_db: SettingsDatabase | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self.settings_db = settings_db
        self.url = canonicalize_url(url) or url
        # No network in the constructor: validation must happen first.
        self.title = name if name else self.url
        self.id = self.generate_id(self.url)
        self.type = "radio"

    @classmethod
    def from_dict(
        cls,
        d: dict[str, Any],
        config: ConfigParser | None = None,
        settings_db: SettingsDatabase | None = None,
    ) -> RadioItem:
        instance = cls.__new__(cls)
        BaseItem.__init__(instance)
        instance._load_base_from_dict(d)
        instance.config = config
        instance.settings_db = settings_db
        instance.url = canonicalize_url(d["url"]) or d["url"]
        instance.title = d["title"]
        instance.type = "radio"
        return instance

    @staticmethod
    def generate_id(url: str) -> str:
        return generate_url_id(url)

    def _policy_message(self, error: URLPolicyError) -> str:
        if error.reason == "banned":
            return tr("url_ban", url=escape(self.url))
        return tr("bad_url")

    def validate(self) -> bool:
        try:
            if self.config is not None:
                check_url(self.url, self.config, self.settings_db)
            else:
                if canonicalize_url(self.url) is None:
                    raise URLPolicyError("invalid", self.url)
                if self.settings_db is not None and is_url_banned(
                    self.settings_db, self.url
                ):
                    raise URLPolicyError("banned", self.url)
        except URLPolicyError as error:
            self.ready = "failed"
            raise ValidationFailedError(self._policy_message(error)) from error

        if not self.title or self.title == self.url:
            self.title = get_radio_server_description(
                self.url, self.config, self.settings_db
            )
        self.ready = "yes"
        self.version += 1  # notify the wrapper to save me
        return True

    def is_ready(self) -> bool:
        return self.ready != "failed"

    def uri(self) -> str:
        return self.url

    def to_dict(self) -> dict[str, Any]:
        dict = super().to_dict()
        dict["url"] = self.url
        dict["title"] = self.title
        return dict

    def format_debug_string(self) -> str:
        return f"[radio] {self.title} ({self.url})"

    def format_song_string(self, user: str) -> str:
        return tr(
            "radio_item",
            url=escape(self.url, quote=True),
            title=escape(
                get_radio_title(self.url, self.config, self.settings_db)
            ),
            name=escape(self.title),
            user=escape(user),
        )

    def format_current_playing(self, user: str) -> str:
        return tr("now_playing", item=self.format_song_string(user))

    def format_title(self) -> str:
        return self.title if self.title else self.url

    def display_type(self) -> str:
        return tr("radio")
