"""Tests for the private !me/!id identity command."""

import logging
from configparser import ConfigParser
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

from botamusique import command
from botamusique.constants import load_lang, tr_cli
from botamusique.identity import UserIdentity
from botamusique.mumbleBot import MumbleBot

load_lang("en_US")


def make_command_bot(identity: UserIdentity, admin: bool = False) -> MagicMock:
    bot = MagicMock()
    bot.identity_from_text.return_value = identity
    bot.is_admin.return_value = admin
    return bot


def get_response(identity: UserIdentity, admin: bool = False) -> tuple[MagicMock, str]:
    bot = make_command_bot(identity, admin)
    command.cmd_identity(
        bot, identity.name, SimpleNamespace(actor=7), "me", ""
    )
    return bot, bot.send_msg.call_args.args[0]


def test_registered_identity_includes_stable_id_and_admin_status():
    identity = UserIdentity(
        name="<Alice>", user_id=42, certificate_hash="A1:B2"
    )

    bot, message = get_response(identity, admin=True)

    assert "Name: &lt;Alice&gt;" in message
    assert "<Alice>" not in message
    assert "Stable ID: id:42" in message
    assert "Registered: yes" in message
    assert "Registered user ID: 42" in message
    assert "Certificate hash: a1b2" in message
    assert "Account type: registered" in message
    assert "Admin: yes" in message
    bot.is_admin.assert_called_once_with(identity.name, identity)
    bot.send_channel_msg.assert_not_called()


def test_certificate_identity_uses_certificate_stable_id():
    identity = UserIdentity(name="CertUser", certificate_hash="A1:B2")

    _, message = get_response(identity)

    assert "Stable ID: cert:a1b2" in message
    assert "Registered: no" in message
    assert "Registered user ID: not provided" in message
    assert "Certificate hash: a1b2" in message
    assert "Account type: certificate" in message
    assert "Admin: no" in message


def test_guest_identity_explains_how_to_get_a_stable_id():
    _, message = get_response(UserIdentity(name="Guest"))

    assert "Stable ID: unavailable" in message
    assert "Registered: no" in message
    assert "Certificate hash: not provided" in message
    assert "Account type: guest" in message
    assert "Register on the Mumble server" in message


def test_identity_command_rejects_a_target_argument():
    bot = make_command_bot(UserIdentity(name="Alice", user_id=42))

    command.cmd_identity(
        bot, "Alice", SimpleNamespace(actor=7), "id", "SomeoneElse"
    )

    assert "invalid parameter" in bot.send_msg.call_args.args[0]
    bot.identity_from_text.assert_not_called()
    bot.is_admin.assert_not_called()


def test_identity_aliases_are_registered_without_partial_matching():
    config = ConfigParser()
    config.read(
        Path(__file__).parents[1] / "src/botamusique/configuration.default.ini",
        encoding="utf-8",
    )
    bot = MumbleBot.__new__(MumbleBot)
    bot.cmd_handle = {}
    bot.config = config
    bot.log = logging.getLogger("test-identity-command")

    command.register_all_commands(bot)

    for alias in ("me", "id"):
        registered = bot.cmd_handle[alias]
        assert registered["handle"] is command.cmd_identity
        assert registered["partial_match"] is False
        assert registered["access_outside_channel"] is True
        assert registered["admin"] is False
    assert "!me" in tr_cli("help")
    assert "!id" in tr_cli("help")


def test_me_chat_message_reaches_handler_and_replies_privately():
    class FakeUser(dict[str, Any]):
        def __init__(self) -> None:
            super().__init__(
                name="Alice", user_id=42, hash="A1:B2", session=7, channel_id=1
            )
            self.send_text_message = MagicMock()

    config = ConfigParser()
    config.read(
        Path(__file__).parents[1] / "src/botamusique/configuration.default.ini",
        encoding="utf-8",
    )
    config.set("bot", "admin", "id:42")
    config.set("bot", "allow_private_message", "True")
    bot = MumbleBot.__new__(MumbleBot)
    bot.cmd_handle = {}
    bot.config = config
    bot.log = logging.getLogger("test-identity-command")
    db = MagicMock()
    db.items.return_value = []
    cast(Any, bot).db = db
    recipient = FakeUser()
    cast(Any, bot).mumble = SimpleNamespace(users={7: recipient})
    command.register_all_commands(bot)

    bot.message_received(SimpleNamespace(actor=7, session=7, message="!me"))

    recipient.send_text_message.assert_called_once()
    message = recipient.send_text_message.call_args.args[0]
    assert "Stable ID: id:42" in message
    assert "Admin: yes" in message
