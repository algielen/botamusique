"""Real-socket characterization tests for the embedded Waitress server.

test_client() cannot detect a server swap (issue #143); these tests run the
actual production server wiring (WebInterface.create_server) on an ephemeral
port and talk HTTP over real sockets, covering proxy-header handling,
authentication, access logging, concurrency, upload limits and lifecycle.
Re-run this file when upgrading Waitress: its defaults are security-significant.
"""

import http.client
import logging
import socket
import threading
import time

import pytest
from test_web_security import grant_token, make_bot, make_web

from botamusique import util
from botamusique.constants import load_lang
from botamusique.localfiles import LocalFiles
from botamusique.web_server import MULTIPART_HEADROOM_BYTES

TOKEN = "secrettoken"
BOUNDARY = "TESTBOUNDARY"


@pytest.fixture(autouse=True)
def load_english():
    load_lang("en_US")


@pytest.fixture
def web(tmp_path):
    """Proxied web interface with a granted token, backed by a real bot."""
    bot, settings = make_bot(tmp_path, access_address="https://music.example.com")
    grant_token(bot, settings, token=TOKEN)
    return make_web(bot, with_proxy=True)


class ServerHarness:
    """Run the real embedded server on an ephemeral port for one test."""

    def __init__(self, web, host="127.0.0.1"):
        self.host = host
        self.server = web.create_server(host, 0)
        self.port = self.server.effective_port
        self._stopping = False
        self.thread = threading.Thread(
            target=self._run, name="test-web-server", daemon=True
        )

    def _run(self):
        try:
            self.server.run()
        except OSError:
            # __exit__ closes the listening socket while the asyncore loop is
            # blocked in select() on it; on Windows that raises WinError 10038
            # inside server.run(). Production never closes the server mid-run,
            # so only swallow the error when we are the ones tearing down.
            if not self._stopping:
                raise

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stopping = True
        self.server.close()
        self.server.task_dispatcher.shutdown()
        self.thread.join(timeout=10)
        assert not self.thread.is_alive(), "server thread did not stop"

    def request(self, method, path, *, headers=None, body=None, conn=None):
        own_conn = conn is None
        if own_conn:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        status, resp_headers = resp.status, dict(resp.getheaders())
        if own_conn:
            conn.close()
        return status, resp_headers, data


def bearer_headers(**extra):
    headers = {"Authorization": f"Bearer {TOKEN}", "Connection": "close"}
    headers.update(extra)
    return headers


def multipart_body(file_bytes: bytes, filename="a.wav") -> bytes:
    return b"".join(
        [
            (
                f"--{BOUNDARY}\r\n"
                'Content-Disposition: form-data; name="targetdir"\r\n\r\n'
                "X\r\n"
            ).encode(),
            (
                f"--{BOUNDARY}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                "Content-Type: audio/wav\r\n\r\n"
            ).encode(),
            file_bytes,
            b"\r\n",
            f"--{BOUNDARY}--\r\n".encode(),
        ]
    )


def raw_chunked_post(port, path, body, headers, chunk_size=1024):
    """POST a body with Transfer-Encoding: chunked over a raw socket."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        head = [
            f"POST {path} HTTP/1.1",
            f"Host: 127.0.0.1:{port}",
            "Transfer-Encoding: chunked",
            "Connection: close",
        ]
        head += [f"{k}: {v}" for k, v in headers.items()]
        sock.sendall("\r\n".join(head).encode() + b"\r\n\r\n")
        for i in range(0, len(body), chunk_size):
            chunk = body[i : i + chunk_size]
            sock.sendall(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
        sock.sendall(b"0\r\n\r\n")
        response = b""
        while True:
            data = sock.recv(65536)
            if not data:
                break
            response += data
    status = int(response.split(b" ", 2)[1])
    return status, response


def music_files(bot):
    return [
        f
        for f in LocalFiles(bot.music_folder).root.rglob("*")
        if f.is_file()
    ]


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def messages(self):
        return [r.getMessage() for r in self.records]


@pytest.fixture
def access_log():
    """Capture 'werkzeug' logger records, mirroring main.py's handler setup."""
    logger = logging.getLogger("werkzeug")
    handler = _ListHandler()
    handler.addFilter(util.WebAccessRedactionFilter())
    old_level, old_propagate = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(old_level)
    logger.propagate = old_propagate


# ---------------------------------------------------------------------------
# Proxy-header handling over real sockets (the Waitress interaction surface)
# ---------------------------------------------------------------------------


def test_proxied_https_login_over_real_socket(web):
    with ServerHarness(web) as srv:
        status, headers, body = srv.request(
            "POST",
            "/ping",
            headers={
                "Host": "music.example.com",
                "Origin": "https://music.example.com",
                "X-Forwarded-Proto": "https",
                "Content-Type": "application/x-www-form-urlencoded",
                "Connection": "close",
            },
            body=f"token={TOKEN}",
        )
    assert status == 200
    assert body == b"pong"
    assert "Secure" in headers.get("Set-Cookie", "")
    # Canary: the response really came from Waitress, not the Werkzeug server.
    assert headers.get("Server") == "waitress"


def test_conflicting_scheme_headers_rejected_over_real_socket(web):
    with ServerHarness(web) as srv:
        status, headers, body = srv.request(
            "POST",
            "/ping",
            headers={
                "Host": "music.example.com",
                "Origin": "https://music.example.com",
                "X-Scheme": "https",
                "X-Forwarded-Proto": "http",
                "Content-Type": "application/x-www-form-urlencoded",
                "Connection": "close",
            },
            body=f"token={TOKEN}",
        )
    assert status == 400
    assert b"Invalid or conflicting forwarded scheme headers" in body
    assert headers.get("Set-Cookie") is None


def test_duplicate_wire_scheme_headers_rejected(web):
    """Duplicate X-Forwarded-Proto lines are combined by Waitress into a
    comma-joined value, which ReverseProxied must reject (fail closed)."""
    body = f"token={TOKEN}".encode()
    with ServerHarness(web) as srv:
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
        conn.putrequest("POST", "/ping", skip_accept_encoding=True)
        conn.putheader("Host", "music.example.com")
        conn.putheader("Origin", "https://music.example.com")
        conn.putheader("X-Forwarded-Proto", "https")
        conn.putheader("X-Forwarded-Proto", "https")
        conn.putheader("Content-Type", "application/x-www-form-urlencoded")
        conn.putheader("Content-Length", str(len(body)))
        conn.putheader("Connection", "close")
        conn.endheaders(body)
        resp = conn.getresponse()
        resp.read()
        status, headers = resp.status, dict(resp.getheaders())
        conn.close()
    assert status == 400
    assert headers.get("Set-Cookie") is None


def test_malformed_scheme_header_rejected_before_routing(web):
    """A bad scheme header is rejected in middleware: GET /ping is POST-only,
    so a 400 (not 405) proves rejection happened before routing."""
    with ServerHarness(web) as srv:
        status, headers, body = srv.request(
            "GET",
            "/ping",
            headers={
                "Host": "music.example.com",
                "X-Forwarded-Proto": "ftp",
                "Connection": "close",
            },
        )
    assert status == 400
    assert b"Invalid or conflicting forwarded scheme headers" in body
    assert headers.get("Set-Cookie") is None


def test_untrusted_peer_scheme_headers_ignored_over_real_socket(tmp_path, caplog):
    """With trusted_proxies excluding loopback, the peer's forwarding headers
    must be ignored: an https Origin then fails, a direct http Origin works."""
    bot, settings = make_bot(
        tmp_path,
        access_address="https://music.example.com",
        trusted_proxies="192.0.2.0/24",
    )
    grant_token(bot, settings, token=TOKEN)
    web = make_web(bot, with_proxy=True)

    with (
        ServerHarness(web) as srv,
        caplog.at_level(logging.WARNING, logger="bot"),
    ):
        status, _, _ = srv.request(
            "POST",
            "/ping",
            headers={
                "Host": "music.example.com",
                "Origin": "https://music.example.com",
                "X-Forwarded-Proto": "https",
                "Content-Type": "application/x-www-form-urlencoded",
                "Connection": "close",
            },
            body=f"token={TOKEN}",
        )
        assert status == 403
        status, _, _ = srv.request(
            "POST",
            "/ping",
            headers={
                "Host": "music.example.com",
                "Origin": "http://music.example.com",
                "X-Forwarded-Proto": "https",
                "Content-Type": "application/x-www-form-urlencoded",
                "Connection": "close",
            },
            body=f"token={TOKEN}",
        )
        assert status == 200
    warnings = [r for r in caplog.records if "untrusted peer" in r.getMessage()]
    assert len(warnings) == 1  # warned once per peer, not per request


# ---------------------------------------------------------------------------
# Access logging
# ---------------------------------------------------------------------------


def test_access_log_preserves_prefix_redaction_and_trusted_ip(web, access_log):
    with ServerHarness(web) as srv:
        status, _, _ = srv.request(
            "GET",
            "/xana/?token=secrettoken&safe=value",
            headers={
                "Host": "music.example.com",
                "X-Script-Name": "/xana",
                "X-Real-IP": "198.51.100.24",
                "X-Forwarded-Proto": "https",
                "Authorization": f"Bearer {TOKEN}",
                "Connection": "close",
            },
        )
    assert status == 403  # a token in the query string is always rejected
    line = next(m for m in access_log.messages() if "GET /xana/" in m)
    # Trusted client IP (X-Real-IP from a trusted peer), not the socket peer.
    assert line.startswith("198.51.100.24 - - [")
    # Original prefixed URI with the query string, credentials redacted.
    assert '"GET /xana/?token=<redacted>&safe=value HTTP/1.1" 403' in line
    assert "secrettoken" not in line


def test_access_log_ignores_client_supplied_xff(web, access_log):
    with ServerHarness(web) as srv:
        status, _, _ = srv.request(
            "POST",
            "/ping",
            headers=bearer_headers(
                Host="music.example.com",
                **{"X-Forwarded-For": "1.2.3.4", "X-Forwarded-Proto": "https"},
            ),
        )
    assert status == 200
    line = next(m for m in access_log.messages() if "POST /ping" in m)
    assert "1.2.3.4" not in line  # raw XFF must never become the log identity
    assert line.startswith("127.0.0.1 - - [")
    assert '"POST /ping HTTP/1.1" 200' in line


def test_streaming_response_is_fully_sent_and_logged_once(web, access_log):
    from flask import Response


    def stream():
        def generate():
            for i in range(5):
                yield f"chunk-{i}\n".encode()

        return Response(generate(), mimetype="text/plain")

    web.app.add_url_rule(
        "/stream", view_func=web.auth.requires_auth(stream), methods=["GET"]
    )

    with ServerHarness(web) as srv:
        status, _, body = srv.request(
            "GET", "/stream", headers=bearer_headers()
        )
    assert status == 200
    assert body == b"chunk-0\nchunk-1\nchunk-2\nchunk-3\nchunk-4\n"
    lines = [m for m in access_log.messages() if "GET /stream " in m]
    assert len(lines) == 1
    assert f'" 200 {len(body)}' in lines[0]


def test_client_disconnect_mid_stream_still_logs_once(web, access_log):
    from flask import Response

    chunks = [f"chunk-{i}\n".encode() * 400 for i in range(400)]
    planned_total = sum(len(c) for c in chunks)

    def stream():
        def generate():
            for chunk in chunks:
                time.sleep(0.005)
                yield chunk

        return Response(generate(), mimetype="text/plain")

    web.app.add_url_rule(
        "/stream", view_func=web.auth.requires_auth(stream), methods=["GET"]
    )

    with ServerHarness(web) as srv:
        with socket.create_connection(("127.0.0.1", srv.port), timeout=10) as sock:
            sock.sendall(
                (
                    f"GET /stream HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\n"
                    f"Authorization: Bearer {TOKEN}\r\nConnection: close\r\n\r\n"
                ).encode()
            )
            sock.recv(4096)
            # Abrupt disconnect while the response is still streaming.
        deadline = time.time() + 10
        lines = []
        while time.time() < deadline:
            lines = [m for m in access_log.messages() if "GET /stream " in m]
            if lines:
                break
            time.sleep(0.05)
    assert len(lines) == 1
    logged_size = int(lines[0].rsplit(" ", 1)[1])
    assert 0 < logged_size < planned_total


# ---------------------------------------------------------------------------
# Concurrency: the bounded pool must preserve overlapping requests
# ---------------------------------------------------------------------------


def test_worker_pool_allows_overlapping_requests(web):
    state = {"current": 0, "max": 0}
    lock = threading.Lock()

    def slow():
        with lock:
            state["current"] += 1
            state["max"] = max(state["max"], state["current"])
        time.sleep(0.5)
        with lock:
            state["current"] -= 1
        return "slow", 200

    web.app.add_url_rule(
        "/slow", view_func=web.auth.requires_auth(slow), methods=["GET"]
    )

    with ServerHarness(web) as srv:
        barrier = threading.Barrier(2)
        results = []

        def hit():
            barrier.wait()
            results.append(srv.request("GET", "/slow", headers=bearer_headers()))

        threads = [threading.Thread(target=hit) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
    assert len(results) == 2
    assert all(status == 200 for status, _, _ in results)
    assert state["max"] >= 2, "requests were serialized; pool concurrency regressed"


def test_keep_alive_connection_serves_multiple_requests(web):
    with ServerHarness(web) as srv:
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
        try:
            for _ in range(2):
                status, _, body = srv.request(
                    "POST",
                    "/ping",
                    headers={"Authorization": f"Bearer {TOKEN}"},
                    conn=conn,
                )
                assert status == 200
                assert body == b"pong"
        finally:
            conn.close()


def test_ipv6_loopback_listener(web):
    """A bare IPv6 listening_addr (e.g. ::1) must keep working after the server
    swap; Waitress splits host:port on the last colon, so ::1 survives."""
    try:
        harness = ServerHarness(web, host="::1")
    except (OSError, ValueError) as error:
        pytest.skip(f"IPv6 loopback unavailable: {error}")
    with harness as srv:
        status, _, body = srv.request("POST", "/ping", headers=bearer_headers())
    assert status == 200
    assert body == b"pong"


# ---------------------------------------------------------------------------
# Upload limits: application cap and server backstop over real sockets
# ---------------------------------------------------------------------------


def test_upload_over_max_size_returns_413_and_removes_file(web, access_log):
    # max_upload_file_size = 1K
    body = multipart_body(b"x" * 5000)
    with ServerHarness(web) as srv:
        status, _, _ = srv.request(
            "POST",
            "/upload",
            headers=bearer_headers(
                **{"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"}
            ),
            body=body,
        )
    assert status == 413
    assert not music_files(web.bot)
    # The request reached the application (below the server backstop).
    assert any("POST /upload " in m and '" 413' in m for m in access_log.messages())


def test_server_body_limit_backstops_upload_cap(web, access_log):
    """A Content-Length at or above max_upload_file_size + multipart headroom
    is rejected by Waitress itself (413) before the application ever sees it.

    Only the headers are sent: Waitress decides from Content-Length alone, which
    keeps the test deterministic (sending the full body would race the server's
    early close and can surface as a TCP reset instead of the 413 response).
    """
    # server cap = 1K + 1 MiB headroom
    server_cap = 1024 + MULTIPART_HEADROOM_BYTES
    with (
        ServerHarness(web) as srv,
        socket.create_connection(("127.0.0.1", srv.port), timeout=10) as sock,
    ):
        sock.sendall(
            (
                f"POST /upload HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\n"
                f"Authorization: Bearer {TOKEN}\r\n"
                f"Content-Type: multipart/form-data; boundary={BOUNDARY}\r\n"
                f"Content-Length: {server_cap}\r\nConnection: close\r\n\r\n"
            ).encode()
        )
        response = b""
        while True:
            data = sock.recv(65536)
            if not data:
                break
            response += data
    status = int(response.split(b" ", 2)[1])
    assert status == 413
    assert not music_files(web.bot)
    # Rejected at the server: no access-log line, the app never ran.
    assert not any("POST /upload " in m for m in access_log.messages())


def test_chunked_upload_over_cap_is_413_and_cleans_up(web):
    """A chunked upload (no Content-Length) past the streamed cap must still
    be stopped by the application, with the partial file removed."""
    # max_upload_file_size = 1K
    body = multipart_body(b"x" * 5000)
    with ServerHarness(web) as srv:
        status, _ = raw_chunked_post(
            srv.port,
            "/upload",
            body,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
            },
        )
    assert status == 413
    assert not music_files(web.bot)


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def test_repeated_start_stop(web):
    for _ in range(3):
        with ServerHarness(web) as srv:
            status, _, body = srv.request(
                "POST", "/ping", headers=bearer_headers()
            )
            assert status == 200
            assert body == b"pong"
        # ServerHarness.__exit__ asserts the server thread stopped.


def test_waitress_worker_threads_are_daemon(web):
    """Process exit relies on daemon threads (no graceful draining yet,
    matching the previous behavior; see issue #143)."""
    with ServerHarness(web) as srv:
        status, _, _ = srv.request("POST", "/ping", headers=bearer_headers())
        assert status == 200
        waitress_threads = [
            t for t in threading.enumerate() if t.name.startswith("waitress-")
        ]
        assert waitress_threads
        assert all(t.daemon for t in waitress_threads)


def test_token_form_login_flow_over_real_socket(web):
    """End-to-end regression for the login-form 405: GET the page, post the
    token back to the same URL (form action="."), land on the full UI with a
    session cookie. Routing used to answer 405 before auth ran."""
    with ServerHarness(web) as srv:
        host = f"127.0.0.1:{srv.port}"
        status, _, body = srv.request(
            "GET", "/", headers={"Host": host, "Connection": "close"}
        )
        assert status == 200
        assert b"token_input" in body  # the login form

        status, headers, body = srv.request(
            "POST",
            "/",
            headers={
                "Host": host,
                "Origin": f"http://{host}",
                "Content-Type": "application/x-www-form-urlencoded",
                "Connection": "close",
            },
            body=f"token={TOKEN}",
        )
    assert status == 200
    assert "Set-Cookie" in headers
    assert b"token_input" not in body  # full UI, not the login form


def test_access_log_timestamp_uses_local_time():
    """Regression: the access log formatted timestamps with time.gmtime(),
    running one hour behind the rest of the bot log (which uses local time)."""
    from botamusique.web_server import _MONTHS, _log_date_time_string

    def fmt(t):
        return (
            f"{t.tm_mday:02d}/{_MONTHS[t.tm_mon - 1]}/{t.tm_year:04d} "
            f"{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d}"
        )

    before = time.localtime()
    stamp = _log_date_time_string()
    after = time.localtime()
    assert stamp in (fmt(before), fmt(after))
