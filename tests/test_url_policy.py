"""Regression tests for canonical URL bans and opt-in destination policy."""

import socket
from configparser import ConfigParser
from typing import cast
from unittest.mock import MagicMock

import pytest

from botamusique.constants import load_lang
from botamusique.database import SettingsDatabase
from botamusique.media.item import ValidationFailedError
from botamusique.media.radio import RadioItem
from botamusique.media.url import URLItem
from botamusique.url_policy import (
    URLPolicyError,
    canonicalize_url,
    check_url,
    request_with_policy,
    validate_destination,
)

_REAL_PROBE = URLItem._probe_stream_url
load_lang("en_US")


class MemoryDB:
    def __init__(self, **sections):
        self.sections = sections

    def items(self, section):
        return [(key, None) for key in self.sections.get(section, [])]

    def has_option(self, section, key):
        return key in self.sections.get(section, [])


def config(private=False, allowed=""):
    result = ConfigParser()
    result.read_dict({
        "bot": {
            "tmp_folder": "/tmp/botamusique-test/",
            "tmp_folder_max_size": "10",
            "max_track_duration": "60",
            "download_attempts": "1",
            "audio_bitrate": "0",
            "url_block_private_networks": str(private),
            "url_allowed_networks": allowed,
        },
        "debug": {"youtube_dl": "false"},
        "youtube_dl": {"cookie_file": "", "user_agent": ""},
    })
    return result


def test_canonicalization_normalizes_variants_and_rejects_unsafe_forms():
    assert canonicalize_url("HTTP://Example.COM:80") == "http://example.com/"
    assert canonicalize_url("http://example.com") == "http://example.com/"
    assert canonicalize_url("https://example.com:443/a/../b/") == "https://example.com/b"
    assert canonicalize_url("https://example.com/%7euser") == "https://example.com/~user"
    assert canonicalize_url("https://user@example.com/x") is None
    assert canonicalize_url("file:///etc/passwd") is None


def test_ban_matching_uses_canonical_form_not_exact_strings():
    db = MemoryDB(url_ban=["HTTP://Example.COM:80/"])
    with pytest.raises(URLPolicyError) as error:
        check_url("http://example.com", config(), db)
    assert error.value.reason == "banned"
    with pytest.raises(URLPolicyError):
        check_url("http://example.com/", config(), db)
    # Scheme and path case remain meaningful.
    assert check_url("https://example.com/", config(), db) == "https://example.com/"
    assert check_url("http://example.com/A", config(), db) == "http://example.com/A"


def test_explicit_bans_cover_numeric_ip_forms_and_hostname_aliases(monkeypatch):
    db = MemoryDB(url_ban=["http://127.0.0.1/x"])
    for variant in (
        "http://2130706433/x",
        "http://0177.0.0.1/x",
        "http://0x7f000001/x",
        "http://127.1/x",
    ):
        with pytest.raises(URLPolicyError) as error:
            check_url(variant, config(), db)
        assert error.value.reason == "banned"

    def fake_getaddrinfo(host, port, type=0):
        assert host == "localhost"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr("botamusique.url_policy.socket.getaddrinfo", fake_getaddrinfo)
    with pytest.raises(URLPolicyError) as error:
        check_url("http://localhost/x", config(), db)
    assert error.value.reason == "banned"
    assert check_url("http://localhost/other", config(), db) == "http://localhost/other"

    # Alias matching for an explicit ban does not enable the opt-in private
    # destination filter or change its default-off behavior.
    assert validate_destination("http://2130706433/x", config(private=False)) == "http://127.0.0.1/x"
    with pytest.raises(URLPolicyError) as error:
        validate_destination("http://2130706433/x", config(private=True))
    assert error.value.reason == "private"


def test_url_item_ban_precedes_ready_and_file_early_returns(monkeypatch):
    db = MemoryDB(url_ban=["https://example.com/watch"])
    item = URLItem("https://example.com/watch", "/tmp/", config(), cast(SettingsDatabase, db))
    item.ready = "yes"
    with pytest.raises(ValidationFailedError):
        item.validate()

    item = URLItem("https://example.com/watch", "/tmp/", config(), cast(SettingsDatabase, db))
    item.ready = "validated"
    monkeypatch.setattr("botamusique.media.url.os.path.exists", lambda path: True)
    with pytest.raises(ValidationFailedError):
        item.validate()


def test_radio_constructor_is_network_free_and_validate_checks_ban(monkeypatch):
    description = MagicMock(return_value="Station")
    monkeypatch.setattr("botamusique.media.radio.get_radio_server_description", description)
    db = MemoryDB(url_ban=["HTTP://EXAMPLE.COM:80/stream"])
    item = RadioItem("http://example.com/stream", config=config(), settings_db=cast(SettingsDatabase, db))
    description.assert_not_called()
    with pytest.raises(ValidationFailedError):
        item.validate()
    description.assert_not_called()

    allowed = RadioItem("http://example.com/stream", config=config(), settings_db=cast(SettingsDatabase, MemoryDB()))
    assert allowed.validate() is True
    description.assert_called_once()


def test_secondary_stream_and_thumbnail_urls_are_checked(monkeypatch):
    db = MemoryDB(url_ban=["http://example.com/banned"])
    item = URLItem("https://example.com/watch", "/tmp/", config(), cast(SettingsDatabase, db))
    request = MagicMock(side_effect=AssertionError("network must not be called"))
    monkeypatch.setattr("botamusique.media.url.requests.get", request)
    assert _REAL_PROBE(item, "http://example.com/banned", {}) is False
    item._read_thumbnail_from_url("http://example.com/banned")
    request.assert_not_called()

    monkeypatch.setattr(item, "_probe_stream_url", lambda url, headers: True)
    info = {
        "formats": [
            {"url": "http://example.com/banned", "acodec": "aac", "vcodec": "none"},
            {"url": "https://cdn.example.com/good", "acodec": "aac", "vcodec": "none"},
        ]
    }
    assert item._select_stream(info)[0] == "https://cdn.example.com/good"


def test_private_network_blocking_is_opt_in_and_allowlist_works():
    assert validate_destination("http://127.0.0.1/x", config(private=False)) == "http://127.0.0.1/x"
    with pytest.raises(URLPolicyError) as error:
        validate_destination("http://127.0.0.1/x", config(private=True))
    assert error.value.reason == "private"
    assert validate_destination(
        "http://127.0.0.1/x", config(private=True, allowed="127.0.0.0/8")
    ) == "http://127.0.0.1/x"


def test_redirect_destination_is_checked_before_second_request():
    class Response:
        status_code = 302

        def __init__(self):
            self.headers = {"Location": "http://127.0.0.1/admin"}

        def close(self):
            pass

    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return Response()

    with pytest.raises(URLPolicyError) as error:
        request_with_policy(
            "get", "http://8.8.8.8/start", config(private=True), MemoryDB(),
            request_get=fake_get,
        )
    assert error.value.reason == "private"
    assert calls == ["http://8.8.8.8/start"]
