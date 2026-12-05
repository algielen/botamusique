"""Tests for MumbleBot helpers in mumbleBot.py."""
from unittest.mock import MagicMock

import pytest

from botamusique.mumbleBot import MumbleBot


def test_myself_property_reads_pymumble_users_myself():
    bot = MagicMock()
    bot.mumble.users.myself = {"name": "botamusique"}
    assert MumbleBot.myself.fget(bot) == {"name": "botamusique"}


def test_myself_property_raises_when_not_connected():
    bot = MagicMock()
    bot.mumble.users.myself = None
    with pytest.raises(RuntimeError, match="not connected"):
        MumbleBot.myself.fget(bot)
