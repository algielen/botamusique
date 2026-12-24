"""Regression tests for stable Mumble identity and account ownership."""

import json
import logging
from configparser import ConfigParser
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

from botamusique import command
from botamusique.accounts import ensure_account
from botamusique.constants import load_lang
from botamusique.identity import UserIdentity
from botamusique.mumbleBot import MumbleBot


class MemoryDB:
    def __init__(self):
        self.data = {}

    def get(self, section, key, fallback=None):
        return self.data.get((section, key), fallback)

    def set(self, section, key, value):
        self.data[(section, key)] = value

    def items(self, section):
        return [(key, value) for (sec, key), value in self.data.items() if sec == section]

    def has_option(self, section, key):
        return (section, key) in self.data

    def remove_option(self, section, key):
        self.data.pop((section, key), None)


def make_bot(admin="id:7", users=None):
    config = ConfigParser()
    config.read_dict({
        "bot": {"admin": admin, "delete_allowed": "true"},
        "commands": {"split_username_at_space": "false"},
        "webinterface": {
            "auth_method": "token",
            "access_address": "https://bot.example/",
            "web_access_requires_registration": "false",
        },
    })
    bot = MumbleBot.__new__(MumbleBot)
    bot.config = config
    bot_any = cast(Any, bot)
    bot_any.db = MemoryDB()
    bot_any.mumble = SimpleNamespace(users=users or {})
    bot.log = logging.getLogger("bot-test")
    bot.send_msg = MagicMock()
    bot.send_channel_msg = MagicMock()
    return bot


def actor(session=1):
    return SimpleNamespace(actor=session, session=session, message="")


def test_registered_id_not_display_name_authorizes_admin():
    bot = make_bot(users={
        1: {"name": "Alice", "user_id": 7},
        2: {"name": "Alice", "user_id": None, "hash": "AAAA"},
        3: {"name": "Alice", "user_id": 8},
    })
    assert bot.is_admin("Alice", bot.identity_from_text(actor(1)))
    assert not bot.is_admin("Alice", bot.identity_from_text(actor(2)))
    assert not bot.is_admin("Alice", bot.identity_from_text(actor(3)))
    # A bare name without an identity is never sufficient.
    assert not bot.is_admin("Alice")


def test_legacy_admin_name_requires_an_explicit_stable_mapping():
    """A registered user claiming an old display name must not inherit admin."""
    bot = make_bot(admin="Alice", users={
        1: {"name": "Alice", "user_id": 7},
        2: {"name": "Alice", "user_id": None, "hash": "AAAA"},
    })
    identity = bot.identity_from_text(actor(1))
    assert not bot.is_admin("Alice", identity)
    assert bot.db.get("admin_identity", "Alice", fallback="") == ""

    # Only an already-established explicit mapping retains compatibility.
    bot.db.set("admin_identity", "Alice", "id:7")
    assert bot.is_admin("Alice", identity)
    assert not bot.is_admin("Alice", bot.identity_from_text(actor(2)))
    assert bot.is_admin("Alice", UserIdentity(name="Renamed", user_id=7))
    assert not bot.is_admin("Alice", UserIdentity(name="Renamed", user_id=8))

    ambiguous = make_bot(admin="Alice", users={
        1: {"name": "Alice", "user_id": 7},
        2: {"name": "Alice", "user_id": 8},
    })
    assert not ambiguous.is_admin("Alice", ambiguous.identity_from_text(actor(1)))
    assert ambiguous.db.get("admin_identity", "Alice", fallback="") == ""


def test_stable_ban_survives_rename_and_legacy_case_is_migrated():
    bot = make_bot(users={1: {"name": "Alice", "user_id": 7}})
    bot.db.set("user_ban", "id:7", None)
    renamed = UserIdentity(name="NewName", user_id=7)
    assert bot.is_user_banned(renamed)

    legacy = make_bot(users={1: {"name": "Alice", "user_id": 7}})
    legacy.db.set("user_ban", "aLiCe", None)
    identity = legacy.identity_from_text(actor(1))
    assert legacy.is_user_banned(identity)
    assert legacy.db.has_option("user_ban", "id:7")
    assert not legacy.db.has_option("user_ban", "aLiCe")
    assert legacy.is_user_banned(UserIdentity(name="Renamed", user_id=7))


def test_password_and_token_accounts_use_registered_id():
    load_lang("en_US")
    bot = make_bot(users={1: {"name": "Alice", "user_id": 7}})
    command.cmd_user_password(bot, "Alice", actor(1), "password", "new-password")
    assert bot.db.has_option("user", "id:7")
    assert not bot.db.has_option("user", "Alice")
    record = json.loads(bot.db.get("user", "id:7"))
    assert record["user_id"] == 7
    assert record["name"] == "Alice"

    command.cmd_web_access(bot, "Alice", actor(1), "web", "")
    assert bot.db.has_option("user", "id:7")
    token_rows = bot.db.items("web_token")
    assert len(token_rows) == 1
    assert token_rows[0][1] == "id:7"
    sent = " ".join(str(call.args[0]) for call in bot.send_msg.call_args_list)
    assert "?token=" not in sent
    assert "web interface token" in sent


def test_guest_cannot_overwrite_or_request_an_account_even_with_legacy_option():
    load_lang("en_US")
    bot = make_bot(users={
        1: {"name": "Alice", "user_id": 7},
        2: {"name": "Alice", "user_id": None, "hash": "BBBB"},
    })
    command.cmd_user_password(bot, "Alice", actor(1), "password", "owner-password")
    before = bot.db.get("user", "id:7")
    command.cmd_user_password(bot, "Alice", actor(2), "password", "attacker-password")
    assert bot.db.get("user", "id:7") == before
    assert not bot.db.has_option("user", "cert:bbbb")

    command.cmd_web_access(bot, "Alice", actor(2), "web", "")
    assert bot.db.items("web_token") == []


def test_ambiguous_legacy_accounts_fail_closed_without_creating_a_new_account():
    load_lang("en_US")
    bot = make_bot(users={1: {"name": "Alice", "user_id": 7}})
    bot.db.set("user", "Alice", json.dumps({"name": "Alice", "password": "one"}))
    bot.db.set("user", "Alice2", json.dumps({"name": "Alice", "password": "two"}))
    command.cmd_user_password(bot, "Alice", actor(1), "password", "new-password")
    assert not bot.db.has_option("user", "id:7")
    assert json.loads(bot.db.get("user", "Alice"))["password"] == "one"
    assert json.loads(bot.db.get("user", "Alice2"))["password"] == "two"


def test_mumble_commands_cannot_claim_a_legacy_name_account():
    """A registered name match is not proof of legacy account ownership."""
    load_lang("en_US")
    for operation in ("password", "token"):
        bot = make_bot(users={1: {"name": "Alice", "user_id": 7}})
        legacy_record = json.dumps({"name": "Alice", "password": "victim-hash"})
        bot.db.set("user", "Alice", legacy_record)
        bot.db.set("privilege", "web_access", json.dumps(["Alice"]))
        bot.db.set("web_token", "victim-token-hash", "Alice")

        if operation == "password":
            command.cmd_user_password(bot, "Alice", actor(1), "password", "attacker-password")
        else:
            command.cmd_web_access(bot, "Alice", actor(1), "web", "")

        assert bot.db.get("user", "Alice") == legacy_record
        assert not bot.db.has_option("user", "id:7")
        assert json.loads(bot.db.get("privilege", "web_access")) == ["Alice"]
        assert bot.db.items("web_token") == [("victim-token-hash", "Alice")]


def test_verified_caller_can_explicitly_migrate_one_legacy_account():
    """The opt-in is for the password-verified web flow, not name equality."""
    bot = make_bot()
    bot.db.set("user", "Alice", json.dumps({"name": "Alice", "password": "hash"}))
    bot.db.set("privilege", "web_access", json.dumps(["Alice"]))
    bot.db.set("web_token", "token-hash", "Alice")

    key, _ = ensure_account(
        bot.db,
        UserIdentity(name="Alice", user_id=7),
        allow_legacy_name_migration=True,
    )

    assert key == "id:7"
    assert not bot.db.has_option("user", "Alice")
    assert bot.db.has_option("user", "id:7")
    assert json.loads(bot.db.get("privilege", "web_access")) == ["id:7"]
    assert bot.db.items("web_token") == [("token-hash", "id:7")]


def test_user_ban_command_rejects_ambiguous_or_guest_names():
    load_lang("en_US")
    bot = make_bot(users={
        1: {"name": "Alice", "user_id": 7},
        2: {"name": "Alice", "user_id": 8},
    })
    command.cmd_user_ban(bot, "admin", actor(1), "userban", "Alice")
    assert bot.db.items("user_ban") == []

    guest_bot = make_bot(users={2: {"name": "Guest", "user_id": None}})
    command.cmd_user_ban(guest_bot, "admin", actor(2), "userban", "Guest")
    assert guest_bot.db.items("user_ban") == []
