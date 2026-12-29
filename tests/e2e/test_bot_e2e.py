"""End-to-end scenarios against real infrastructure (local only, not in CI).

Run with::

    BAM_E2E=1 uv run pytest tests/e2e -v

The scenarios share one module-scoped world (murmur container, bot subprocess,
registered pymumble user) and run in file order: each scenario builds on the
state left by the previous one.
"""

import os
import re
import time

import pytest
from e2e_harness import BOT_USERNAME, USER_USERNAME, WebClient

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("BAM_E2E") != "1",
        reason="local-only E2E suite: set BAM_E2E=1 to run (starts a murmur container and a bot subprocess)",
    ),
]

# State shared between the ordered scenarios below.
world = {}


def _from_bot(name, message):
    return name == BOT_USERNAME


def test_01_bot_connects_and_joins_the_channel(bot, user):
    user.wait_for_user(BOT_USERNAME, timeout=30)
    assert USER_USERNAME in user.user_names()
    assert user.channel_of(BOT_USERNAME) == user.my_channel_id()


def test_02_chat_commands_get_responses(bot, user):
    # Short-response commands only: large responses (e.g. !help, ~4 KB) are
    # delivered with a multi-second delay by the server, which would make
    # this test slow and flaky.
    for command in ("!volume", "!np", "!version"):
        user.drain()
        user.send_channel(command)
        _, message = user.wait_message(_from_bot, timeout=20, desc=f"response to {command}")
        assert message


def test_03_audio_is_received_and_stop_silences_it(bot, user):
    user.drain()
    user.send_channel("!clear")
    user.wait_message(lambda n, m: _from_bot(n, m) and "emptied" in m.lower(), desc="playlist cleared")

    user.send_channel("!file sine440")
    user.wait_message(lambda n, m: _from_bot(n, m) and "added" in m.lower(), desc="file added")

    user.send_channel("!play 1")
    user.wait_message(lambda n, m: _from_bot(n, m) and "playing" in m.lower(), desc="playback started")

    time.sleep(6)  # the test tone is 10 s long
    assert user.sound_frames() > 50, "no audio frames received while the bot was playing"
    assert user.sound_avg_abs() > 500, "received audio carries no signal"

    user.send_channel("!stop")
    user.wait_message(lambda n, m: _from_bot(n, m) and "stopped" in m.lower(), desc="playback stopped")
    time.sleep(0.5)  # let in-flight packets land
    frames_at_stop = user.sound_frames()
    time.sleep(3)
    assert user.sound_frames() - frames_at_stop <= 5, "audio kept flowing after !stop"


def test_04_web_token_login_and_rest_reads(bot, user):
    user.drain()
    user.send_private_to_bot("!web")
    _, message = user.wait_message(
        lambda n, m: _from_bot(n, m) and "token is" in m, timeout=20, desc="!web token"
    )
    match = re.search(r"token is <b>([^<]+)</b>", message)
    assert match is not None, f"no token found in !web response: {message!r}"
    token = match.group(1)
    world["token"] = token

    web = WebClient(bot.web_port)
    status, _ = web.login(token)
    assert status == 200

    status, playlist = web.get_json("/playlist")
    assert status == 200
    assert playlist["length"] == len(playlist["items"])
    before = playlist["length"]

    status, info = web.get_json("/library/info")
    assert status == 200
    assert "." in info["dirs"]

    # Bearer token auth works for API clients too.
    status, _ = web.get_json("/playlist", headers={"Authorization": f"Bearer {token}"})
    assert status == 200

    # Cross-surface consistency: a Mumble-side add shows up in the web state.
    user.drain()
    user.send_channel("!file sine440")
    user.wait_message(lambda n, m: _from_bot(n, m) and "added" in m.lower(), desc="file added")
    status, playlist = web.get_json("/playlist")
    assert status == 200
    assert playlist["length"] == before + 1
    assert any("sine440" in item.get("title", "") for item in playlist["items"])
    world["playlist_length"] = playlist["length"]


def test_05_restart_restores_the_playlist(bot, user):
    # Stop the bot through its own admin command: cmd_kill sets bot.exit,
    # which runs the clean exit path that persists the playlist (a hard
    # process kill would skip the save).
    user.drain()
    user.send_channel("!kill")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and bot.proc.poll() is None:
        time.sleep(0.5)
    assert bot.proc.poll() is not None, "bot did not exit after !kill"
    bot.stop()  # closes the log handle; no-op for the already-exited process

    bot.start()
    try:
        bot.wait_ready()
    except RuntimeError as error:
        pytest.fail(str(error))

    user.wait_for_user(BOT_USERNAME, timeout=30)
    # The restarted bot is young again: absorb the window in which it can
    # lose command responses before asserting on command output.
    user.warm_up()

    web = WebClient(bot.web_port)
    headers = {"Authorization": f"Bearer {world['token']}"}
    status, playlist = web.get_json("/playlist", headers=headers)
    assert status == 200
    assert playlist["length"] >= 1
    assert any("sine440" in item.get("title", "") for item in playlist["items"])

    user.drain()
    user.send_channel("!queue")
    user.wait_message(lambda n, m: _from_bot(n, m) and "sine440" in m, timeout=20, desc="queue listing")


def test_06_web_rest_mutation_clears_the_playlist(bot, user):
    web = WebClient(bot.web_port)
    headers = {"Authorization": f"Bearer {world['token']}"}
    status, _ = web.request("POST", "/post", {"action": "clear"}, headers=headers)
    assert status == 200
    status, playlist = web.get_json("/playlist", headers=headers)
    assert status == 200
    assert playlist["length"] == 0
