"""Integration tests for the web UI and REST surface over real HTTP.

tests/test_web_server.py pins server/protocol behavior (proxy headers,
limits, lifecycle) and tests/test_web_security.py pins auth/CSRF logic via
the Flask test client. This module drives the real embedded server with
real cache/playlist collaborators and asserts end-to-end state changes
through the REST surface — automating the flows that were verified
manually during the Waitress development session (issue #143): login,
playlist state machine, download, CSRF edges.
"""

import io
import json
import urllib.parse
import zipfile

import pytest
from test_web_security import (
    add_radio_wrapper,
    grant_token,
    make_bot,
    make_web,
    stub_bot_for_post,
)
from test_web_server import TOKEN, ServerHarness, bearer_headers

from botamusique.constants import load_lang
from botamusique.media.playlist import OneshotPlaylist


@pytest.fixture(autouse=True)
def load_english():
    load_lang("en_US")


class WebClient:
    """Cookie-aware form client on top of ServerHarness.request."""

    def __init__(self, harness):
        self.harness = harness
        self.host = f"{harness.host}:{harness.port}"
        self.cookie = None

    def request(self, method, path, data=None, headers=None):
        hdrs = {
            "Host": self.host,
            "Origin": f"http://{self.host}",
            "Connection": "close",
        }
        if self.cookie:
            hdrs["Cookie"] = self.cookie
        if headers:
            hdrs.update(headers)
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data)
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        status, resp_headers, payload = self.harness.request(
            method, path, headers=hdrs, body=body
        )
        set_cookie = resp_headers.get("Set-Cookie")
        if set_cookie:
            self.cookie = set_cookie.split(";", 1)[0]
        return status, resp_headers, payload

    def get(self, path, headers=None):
        return self.request("GET", path, headers=headers)

    def post(self, path, data=None, headers=None):
        return self.request("POST", path, data=data or {}, headers=headers)

    def login(self, token=TOKEN):
        return self.post("/", {"token": token})


@pytest.fixture
def env(tmp_path, monkeypatch):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    cache = stub_bot_for_post(bot, tmp_path, monkeypatch)
    bot.interrupt = lambda: None  # post() handlers call this on play/delete
    bot.clear = lambda: bot.playlist.clear()  # real MumbleBot.clear() stops + clears
    bot.playlist = OneshotPlaylist(cache, bot.db, bot.music_db, bot.config, None)
    web = make_web(bot)
    return bot, settings, cache, web


def playlist_state(client):
    status, _, body = client.get("/playlist")
    assert status == 200
    return json.loads(body)


def test_auth_session_flow_over_http(env):
    """The manual login flow from the session, automated: form, bad token,
    good token, session persistence — over a real socket, never a 405."""
    _, _, _, web = env
    with ServerHarness(web) as srv:
        client = WebClient(srv)
        # Anonymous: the login form on both read-only pages.
        status, _, body = client.get("/")
        assert status == 200 and b"token_input" in body
        status, _, body = client.get("/playlist")
        assert status == 200 and b"token_input" in body
        # Bad token: rejected by auth, form re-rendered — never a 405.
        status, headers, body = client.login("wrong-token")
        assert status == 200 and b"token_input" in body
        assert "Set-Cookie" not in headers
        # Good token: session minted, full UI rendered.
        status, headers, body = client.login()
        assert status == 200
        assert "Set-Cookie" in headers
        assert b"token_input" not in body
        # The session cookie authenticates subsequent requests.
        status, _, body = client.get("/")
        assert status == 200 and b"token_input" not in body
        assert playlist_state(client)["length"] == 0


def test_bearer_token_auth_over_http(env):
    """REST reads authenticate with the bearer token alone, no cookie."""
    _, _, _, web = env
    with ServerHarness(web) as srv:
        host = f"{srv.host}:{srv.port}"
        status, _, body = srv.request(
            "GET",
            "/playlist",
            headers=bearer_headers(Host=host, Origin=f"http://{host}"),
        )
        assert status == 200
        assert json.loads(body)["length"] == 0


def test_playlist_rest_state_machine_over_http(env, make_radio_item):
    """The playlist state machine driven purely through REST calls."""
    _, _, cache, web = env
    with ServerHarness(web) as srv:
        client = WebClient(srv)
        assert client.login()[0] == 200
        assert playlist_state(client) == {
            "items": [],
            "current_index": -1,
            "length": 0,
            "start_from": 0,
        }

        w1 = add_radio_wrapper(cache, make_radio_item, "http://example.com/a")
        assert client.post("/post", {"add_item_at_once": w1.id})[0] == 200
        state = playlist_state(client)
        assert state["length"] == 1
        assert [i["id"] for i in state["items"]] == [w1.id]

        w2 = add_radio_wrapper(cache, make_radio_item, "http://example.com/b")
        assert client.post("/post", {"add_item_bottom": w2.id})[0] == 200
        state = playlist_state(client)
        assert state["length"] == 2
        assert [i["id"] for i in state["items"]] == [w1.id, w2.id]

        # Mode switch through the REST surface (set_playlist_mode path).
        assert client.post("/post", {"action": "repeat"})[0] == 200
        assert playlist_state(client)["length"] == 2

        # Delete by index, then clear.
        assert client.post("/post", {"delete_music": "0"})[0] == 200
        state = playlist_state(client)
        assert state["length"] == 1
        assert [i["id"] for i in state["items"]] == [w2.id]

        assert client.post("/post", {"action": "clear"})[0] == 200
        assert playlist_state(client)["length"] == 0


def test_csrf_and_auth_edges_over_http(env):
    """CSRF and authorization edges over a real socket."""
    _, _, _, web = env
    with ServerHarness(web) as srv:
        host = f"{srv.host}:{srv.port}"
        # Cross-origin token submit: 403, no session minted.
        status, headers, _ = srv.request(
            "POST",
            "/",
            headers={
                "Host": host,
                "Origin": "https://evil.example",
                "Content-Type": "application/x-www-form-urlencoded",
                "Connection": "close",
            },
            body=f"token={TOKEN}",
        )
        assert status == 403
        assert "Set-Cookie" not in headers

        client = WebClient(srv)
        assert client.login()[0] == 200
        # Authenticated cross-origin POST /post: 403 as well.
        status, _, _ = client.post(
            "/post", {"action": "stop"}, headers={"Origin": "https://evil.example"}
        )
        assert status == 403

        # Unauthenticated REST write: the login form comes back and the
        # action is NOT executed (playlist stays empty afterwards).
        anon = WebClient(srv)
        status, _, body = anon.post("/post", {"add_item_at_once": "nonexistent"})
        assert status == 200 and b"token_input" in body
        assert playlist_state(client)["length"] == 0


def test_download_over_http(env, tmp_path):
    """File download and whole-library zip through the REST surface."""
    bot, _, _, web = env
    wav = b"RIFF$\x00\x00\x00WAVEfmt " + b"\x00" * 32  # content is irrelevant here
    (tmp_path / "music" / "tone.wav").write_bytes(wav)
    row = {
        "type": "file",
        "id": "file0001",
        "title": "Tone",
        "path": "tone.wav",
        "tags": [],
        "keywords": "",
        "duration": 1,
    }
    bot.music_db.query_music.return_value = [row]

    with ServerHarness(web) as srv:
        client = WebClient(srv)
        assert client.login()[0] == 200

        # Single file by id: exact bytes back as an attachment.
        status, headers, body = client.get("/download?id=file0001")
        assert status == 200
        assert body == wav
        assert "attachment" in headers.get("Content-Disposition", "")

        # Whole-library zip built from the same row. The query condition
        # builder requires type/tags/keywords params (400 without them).
        status, headers, body = client.get("/download?type=url&tags=&keywords=")
        assert status == 200
        assert "zip" in headers.get("Content-Type", "")
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            assert zf.namelist() == ["Tone-file0001.wav"]
            assert zf.read("Tone-file0001.wav") == wav
