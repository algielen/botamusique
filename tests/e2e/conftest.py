"""Fixtures for the local end-to-end tests (see ``e2e_harness.py``).

Scope notes: the murmur container is session-scoped so several E2E modules
could share it; the bot subprocess and the pymumble user are module-scoped and
shared by the ordered scenarios of ``test_bot_e2e.py``.
"""

import os
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from e2e_harness import (
    USER_USERNAME,
    BotProcess,
    E2EUser,
    free_port,
    generate_client_certificate,
    start_murmur_container,
    stop_murmur_container,
    wait_tcp,
)


@pytest.fixture(scope="session")
def murmur():
    """A murmur server in a wslc container on an ephemeral loopback port."""
    wslc = shutil.which("wslc")
    if wslc is None:
        pytest.skip("wslc not found on PATH; the E2E suite needs the WSL container CLI")
    name = f"bota-e2e-mumble-{os.getpid()}"
    port = free_port()
    try:
        start_murmur_container(wslc, name, port)
    except (RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        pytest.fail(f"could not start the murmur container: {error}")
    if not wait_tcp(port):
        stop_murmur_container(wslc, name)
        pytest.fail("murmur container did not open its port in time")
    time.sleep(1.5)  # grace period for the Mumble handshake
    yield SimpleNamespace(host="127.0.0.1", port=port, name=name)
    stop_murmur_container(wslc, name)


@pytest.fixture(scope="module")
def bot(murmur, tmp_path_factory):
    """The real bot as a subprocess, running the working-tree code."""
    root = tmp_path_factory.mktemp("bot-e2e")
    process = BotProcess(root, murmur.port)
    process.start()
    try:
        process.wait_ready()
    except RuntimeError as error:
        process.stop()
        pytest.fail(str(error))
    yield process
    process.stop()


@pytest.fixture(scope="module")
def user(bot, murmur):
    """A pymumble client that registers itself on the murmur server."""
    from pymumble_py3 import pymumble_constants as constants
    from pymumble_py3.mumble import Mumble

    cert_path, key_path = generate_client_certificate(bot.root)
    mumble = Mumble(
        murmur.host,
        user=USER_USERNAME,
        port=murmur.port,
        certfile=str(cert_path),
        keyfile=str(key_path),
    )
    # Before start(): pymumble builds each user's sound queue at construction
    # time, and only when receive_sound is already enabled.
    mumble.set_receive_sound(True)
    client = E2EUser(mumble)
    mumble.callbacks.set_callback(constants.PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, client.on_text)
    mumble.callbacks.set_callback(constants.PYMUMBLE_CLBK_SOUNDRECEIVED, client.on_sound)
    mumble.start()
    mumble.is_ready()
    if mumble.connected < 2:
        mumble.stop()
        pytest.fail("pymumble client failed to connect to the murmur container")
    # murmur only registers clients that present a certificate; the bot's
    # !web flow requires this registered identity.
    me = mumble.users[mumble.users.myself_session]
    me.register()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if dict(mumble.users[mumble.users.myself_session]).get("user_id"):
            break
        time.sleep(0.3)
    else:
        mumble.stop()
        pytest.fail("murmur rejected the test user's self-registration")
    # Absorb the post-startup window in which a young bot can lose the
    # response to its first commands (see E2EUser.warm_up).
    client.warm_up()
    yield client
    client.stop()
