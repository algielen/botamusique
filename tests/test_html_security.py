"""Regression tests for untrusted text in Mumble HTML messages."""

from configparser import ConfigParser
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from botamusique import command
from botamusique.constants import load_lang
from botamusique.media.item import PreparationFailedError
from botamusique.media.url import URLItem

load_lang("en_US")


def test_queue_escapes_titles_tags_and_type():
    item = SimpleNamespace(
        tags=["<u>tag</u>"],
        format_title=lambda: "<img src=x onerror=alert(1)>",
    )
    wrapper = MagicMock()
    wrapper.item.return_value = item
    wrapper.display_type.return_value = "<b>type</b>"
    bot = MagicMock()
    bot.playlist = MagicMock()
    bot.playlist.__iter__.return_value = iter([wrapper])
    bot.playlist.__len__.return_value = 1
    bot.playlist.current_index = 0
    bot.mumble.get_max_message_length.return_value = 5000

    command.cmd_queue(bot, "user", None, "queue", "")

    message = bot.send_msg.call_args.args[0]
    assert "<img src=x" not in message
    assert "<u>tag</u>" not in message
    assert "<b>type</b>" not in message
    assert "&lt;img src=x" in message
    assert "&lt;u&gt;tag&lt;/u&gt;" in message
    assert "<sup>" in message  # intended queue markup remains


def test_radio_browser_metadata_is_escaped(monkeypatch):
    station = {
        "name": "<u>station</u>",
        "countrycode": "<b>country</b>",
        "codec": "<i>codec</i>",
        "bitrate": "1<2",
        "tags": "<u>genre</u>",
        "homepage": "https://example.com/?a=1&b=2",
        "url": "http://example.com/stream",
    }

    class FakeRadioBrowser:
        def station_by_uuid(self, parameter):
            return [station]

    monkeypatch.setattr(command, "RadioBrowser", FakeRadioBrowser)
    wrapper = MagicMock()
    wrapper.format_debug_string.return_value = "radio"
    bot = MagicMock()
    bot.cache.get_cached_wrapper_from_scrap.return_value = wrapper

    command.cmd_rb_play(bot, "user", None, "rbplay", "<u>id</u>")

    message = bot.send_msg.call_args.args[0]
    assert "<u>station</u>" not in message
    assert "<b>country</b>" not in message
    assert "<i>codec</i>" not in message
    assert "&lt;u&gt;station&lt;/u&gt;" in message
    assert "&lt;u&gt;id&lt;/u&gt;" in message
    assert "a=1&amp;b=2" in message


def test_preparation_error_escapes_media_title():
    config = ConfigParser()
    config.read_dict({"bot": {"stream_urls": "false", "stream_urls_cache": "false"}})
    item = URLItem("https://example.com/watch", "/tmp/", config, MagicMock())
    item.is_live = True
    item.title = "<u>title</u>"
    item.stream_url = ""
    item.pipe_mode = False

    with pytest.raises(PreparationFailedError) as error:
        item.prepare()

    assert error.value.msg is not None
    assert "<u>title</u>" not in error.value.msg
    assert "&lt;u&gt;title&lt;/u&gt;" in error.value.msg
