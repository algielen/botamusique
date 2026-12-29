"""Harness for the local end-to-end tests in ``tests/e2e/``.

The harness starts real infrastructure around the working-tree code:

- a murmur (Mumble server) container via the ``wslc`` CLI,
- the bot itself as a subprocess (``python -m botamusique.main`` with
  ``PYTHONPATH`` pointing at ``src/``, so the tests always exercise the
  working tree, not a possibly stale installed wheel),
- a pymumble client acting as a Mumble user (certificate + self-registration).

Nothing here runs at import time; the fixtures in ``conftest.py`` drive it and
the test module skips unless ``BAM_E2E=1`` is set.
"""

import datetime
import http.cookiejar
import json
import math
import os
import queue
import secrets
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from array import array
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
MUMBLE_IMAGE = "mumblevoip/mumble-server:latest"
BOT_USERNAME = "bota-e2e"
USER_USERNAME = "e2e-tester"


def _from_bot_predicate(name, message):
    return name == BOT_USERNAME


def free_port() -> int:
    """An ephemeral loopback port (small bind race, acceptable locally)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _portable(path: Path) -> str:
    """Forward-slash path string, safe for ini files and subprocess args."""
    return str(path).replace(chr(92), "/")


def write_sine_wav(path: Path, seconds: float = 10.0, freq: float = 440.0, rate: int = 44100) -> None:
    """A loud, easily detectable test tone (amplitude 12000 of 32767)."""
    amplitude = 12000
    samples = array(
        "h",
        (int(amplitude * math.sin(2 * math.pi * freq * i / rate)) for i in range(int(rate * seconds))),
    )
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples.tobytes())


def generate_client_certificate(directory: Path) -> tuple[Path, Path]:
    """Self-signed PEM cert+key for the test user.

    murmur only accepts self-registration from clients that present a
    certificate, and the bot's ``!web`` flow requires a registered identity.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, USER_USERNAME)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    key_path = directory / "client-key.pem"
    cert_path = directory / "client-cert.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


def start_murmur_container(wslc: str, name: str, port: int) -> None:
    """Pull the image if needed and start murmur published on loopback.

    The per-user rate limits are raised far above murmur's defaults
    (messageburst=5, messagelimit=1 msg/s, bandwidth=558000): murmur silently
    ignores a user's packets for some time once the limits are hit, which
    drops the bot's command responses whenever they come in a burst or right
    after its startup handshake. The defaults make message delivery flaky in
    exactly the situations these tests exercise. (The defaults also apply to
    real deployments — worth knowing when users report "swallowed" replies.)
    """
    subprocess.run([wslc, "pull", MUMBLE_IMAGE], capture_output=True, text=True, timeout=600, check=True)
    result = subprocess.run(
        [
            wslc,
            "run",
            "-d",
            "--name",
            name,
            "-p",
            f"{port}:64738",
            "-p",
            f"{port}:64738/udp",
            "-e",
            "MUMBLE_SUPERUSER_PASSWORD=e2e",
            "-e",
            "MUMBLE_CONFIG_SERVERPASSWORD=",
            "-e",
            "MUMBLE_CONFIG_AUTOBANATTEMPTS=0",
            "-e",
            "MUMBLE_CONFIG_AUTOBANTIME=0",
            "-e",
            "MUMBLE_CONFIG_ALLOWHTML=true",
            "-e",
            "MUMBLE_CONFIG_BANDWIDTH=1000000",
            "-e",
            "MUMBLE_CONFIG_MESSAGEBURST=100",
            "-e",
            "MUMBLE_CONFIG_MESSAGELIMIT=100",
            "-e",
            "MUMBLE_CONFIG_WELCOMETEXT=botamusique e2e server",
            MUMBLE_IMAGE,
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode != 0:
        raise RuntimeError(f"wslc run failed:\n{result.stdout}\n{result.stderr}")


def stop_murmur_container(wslc: str, name: str) -> None:
    subprocess.run([wslc, "remove", "-f", name], capture_output=True, text=True, timeout=60)


def wait_tcp(port: int, timeout: float = 90.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(2)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.5)
    return False


class BotProcess:
    """The actual bot, run as a subprocess against the working-tree code."""

    def __init__(self, root: Path, murmur_port: int) -> None:
        self.root = root
        self.music_dir = root / "music"
        self.tmp_dir = root / "tmp"
        self.music_dir.mkdir(parents=True)
        self.tmp_dir.mkdir(parents=True)
        self.web_port = free_port()
        self.config_path = root / "configuration.ini"
        self.log_path = root / "bot.log"
        self.proc: subprocess.Popen | None = None
        self._log_file = None
        write_sine_wav(self.music_dir / "sine440.wav")
        self._write_config(murmur_port)

    def _write_config(self, murmur_port: int) -> None:
        self.config_path.write_text(
            "[server]\n"
            "host = 127.0.0.1\n"
            f"port = {murmur_port}\n"
            "password =\n"
            "channel = Root\n"
            "\n"
            "[bot]\n"
            f"username = {BOT_USERNAME}\n"
            # The test user self-registers on a fresh murmur and deterministically
            # receives user_id 1, so id:1 is its stable admin identity.
            "admin = id:1\n"
            f"music_folder = {_portable(self.music_dir)}\n"
            f"tmp_folder = {_portable(self.tmp_dir)}/\n"
            f"database_path = {_portable(self.root / 'settings.db')}\n"
            f"music_database_path = {_portable(self.root / 'music.db')}\n"
            "\n"
            "[webinterface]\n"
            "enabled = True\n"
            "listening_addr = 127.0.0.1\n"
            f"listening_port = {self.web_port}\n"
            "is_web_proxified = False\n"
            f"access_address = http://127.0.0.1:{self.web_port}\n"
            f"flask_secret = {secrets.token_hex(16)}\n"
            "auth_method = token\n",
            encoding="utf-8",
        )

    def start(self) -> None:
        env = {key: value for key, value in os.environ.items() if not key.startswith("BAM_")}
        env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        # The handle intentionally outlives this call: Popen writes to it until
        # stop() closes it.
        self._log_file = open(self.log_path, "ab")  # noqa: SIM115
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "botamusique.main", "--config", str(self.config_path)],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            # Own process group so stop() can deliver CTRL_C_EVENT to the bot
            # alone; the bot's SIGINT handler then runs its clean exit path
            # (which is what persists the playlist to the settings database).
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            # Graceful first: SIGINT lets the bot save the playlist on exit.
            # terminate() is a hard kill on Windows and would skip that save.
            ctrl_event = getattr(signal, "CTRL_C_EVENT", signal.SIGINT)
            self.proc.send_signal(ctrl_event)
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=10)
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None

    def log_tail(self, max_bytes: int = 4000) -> str:
        if not self.log_path.exists():
            return "<no log>"
        return self.log_path.read_bytes()[-max_bytes:].decode("utf-8", "replace")

    def wait_ready(self, timeout: float = 90.0) -> None:
        """Wait until the web interface answers HTTP (implies Mumble connected)."""
        deadline = time.monotonic() + timeout
        url = f"http://127.0.0.1:{self.web_port}/"
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"bot exited early (code {self.proc.returncode}):\n{self.log_tail()}")
            try:
                with urllib.request.urlopen(url, timeout=2):
                    return
            except urllib.error.HTTPError:
                return  # any HTTP status means the server is up
            except urllib.error.URLError:
                time.sleep(0.5)
        raise RuntimeError(f"bot web interface did not come up within {timeout}s:\n{self.log_tail()}")


class E2EUser:
    """A pymumble client acting as a registered Mumble user.

    Collects text messages into a queue and counts received audio frames with
    a signal-strength accumulator, both safe to read from the test thread.
    """

    def __init__(self, mumble, bot_username: str = BOT_USERNAME) -> None:
        self.m = mumble
        self.bot_username = bot_username
        self.messages: queue.Queue = queue.Queue()
        self.history: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self._frames = 0
        self._sample_sum = 0
        self._sample_count = 0

    def on_text(self, text) -> None:
        try:
            name = self.m.users[text.actor]["name"]
        except (KeyError, TypeError):
            name = str(text.actor)
        self.messages.put((name, text.message.strip()))

    def on_sound(self, user, chunk) -> None:
        with self._lock:
            self._frames += 1
            for (sample,) in struct.iter_unpack("<h", chunk.pcm[:4096]):
                self._sample_sum += abs(sample)
                self._sample_count += 1

    def user_names(self) -> list[str]:
        return sorted(user["name"] for user in self.m.users.values())

    def channel_of(self, name: str):
        for user in self.m.users.values():
            if user.get("name") == name:
                return user.get("channel_id")
        return None

    def my_channel_id(self):
        return self.m.my_channel()["channel_id"]

    def send_channel(self, text: str) -> None:
        self.m.channels[self.my_channel_id()].send_text_message(text)

    def send_private_to_bot(self, text: str) -> None:
        session = next(s for s, u in self.m.users.items() if u.get("name") == self.bot_username)
        self.m.users[session].send_text_message(text)

    def drain(self) -> None:
        while True:
            try:
                self.history.append(self.messages.get_nowait())
            except queue.Empty:
                return

    def wait_message(self, predicate, timeout: float = 20.0, desc: str = ""):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                name, message = self.messages.get(timeout=0.5)
            except queue.Empty:
                continue
            self.history.append((name, message))
            if predicate(name, message):
                return name, message
        raise AssertionError(f"no message matching {desc!r} within {timeout}s; recent: {self.history[-6:]}")

    def wait_for_user(self, name: str, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if name in self.user_names():
                return
            time.sleep(0.5)
        raise AssertionError(f"user {name!r} never appeared; users: {self.user_names()}")

    def warm_up(self, timeout: float = 60.0) -> None:
        """Probe with !version until the bot answers, leaving a clean queue.

        Safety net for residual delivery hiccups right after (re)start (see
        start_murmur_container for the murmur rate limits that cause them):
        lost probes are retried, and a final confirmation probe guarantees no
        stale response is left in the queue for the tests to trip over.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.drain()
            self.send_channel("!version")
            try:
                self.wait_message(_from_bot_predicate, timeout=3.0, desc="warm-up probe")
            except AssertionError:
                continue
            # Confirmation probe: absorb any straggler responses, then verify
            # the queue stays clean so tests see exactly their own responses.
            time.sleep(0.5)
            self.drain()
            self.send_channel("!version")
            try:
                self.wait_message(_from_bot_predicate, timeout=5.0, desc="warm-up confirmation")
            except AssertionError:
                continue
            time.sleep(0.3)
            self.drain()
            return
        raise AssertionError(f"bot did not answer any warm-up probe within {timeout}s")

    def sound_frames(self) -> int:
        with self._lock:
            return self._frames

    def sound_avg_abs(self) -> float:
        with self._lock:
            return self._sample_sum / self._sample_count if self._sample_count else 0.0

    def stop(self) -> None:
        self.m.stop()


class WebClient:
    """Minimal cookie-aware HTTP client for the bot's web interface."""

    def __init__(self, port: int) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def request(self, method: str, path: str, data=None, headers=None):
        request_headers = {"Origin": self.base}
        if headers:
            request_headers.update(headers)
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data).encode()
            request_headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(self.base + path, data=body, headers=request_headers, method=method)
        try:
            with self.opener.open(req, timeout=15) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def login(self, token: str):
        return self.request("POST", "/", {"token": token})

    def get_json(self, path: str, headers=None):
        status, body = self.request("GET", path, headers=headers)
        return status, json.loads(body)
