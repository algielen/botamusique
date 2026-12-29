"""Embedded Waitress server and access logging for the web interface.

The Flask/Werkzeug development server is replaced by an embedded Waitress
server running inside the existing WebThread (issue #143). Waitress does not
log web traffic, so WebAccessLogMiddleware reproduces the Werkzeug access-log
line on the same 'werkzeug' logger, keeping web_logfile, web_access_log_level
and the query-credential redaction filter working unchanged.
"""

import logging
import time
from collections.abc import Callable, Iterable, MutableMapping
from typing import Any

from waitress.server import create_server

# Concurrency decision (issue #143): a bounded pool of worker threads.
# Flask's app.run() sets threaded=True, so the previous server already served
# requests concurrently (with unbounded threads); this pool preserves that
# overlapping-request behavior while bounding it. A single worker would
# serialize requests and let one slow upload or ZIP download block the whole
# interface, including status polling. The known shared-state races that come
# with concurrent web workers are listed in AGENTS.md ("Security notes").
WEB_SERVER_THREADS = 4

# Request-body headroom above max_upload_file_size for multipart framing, so
# a legitimate maximum-size upload never hits the server limit before the
# application's own cap applies. Waitress rejects Content-Length >= its
# max_request_body_size, hence the strict headroom.
MULTIPART_HEADROOM_BYTES = 1024 * 1024

# Same control-character escaping Werkzeug applies to access-log request
# lines, so a crafted path cannot inject fake log entries.
_CONTROL_CHAR_TABLE = str.maketrans(
    {c: rf"\x{c:02x}" for c in (*range(0x20), *range(0x7F, 0xA0))}
)
_CONTROL_CHAR_TABLE[ord("\\")] = r"\\"

_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _log_date_time_string() -> str:
    """Access-log timestamp in Werkzeug's format, in local time so it lines
    up with the rest of the bot log (month names stay locale-independent)."""
    year, month, day, hh, mm, ss, *_ = time.localtime()
    return f"{day:02d}/{_MONTHS[month - 1]}/{year:04d} {hh:02d}:{mm:02d}:{ss:02d}"


class _AccessLogIterable:
    """Wrap the application iterable to count response bytes and log once.

    The log line is emitted when the iterable is exhausted, when iteration
    raises, or when the server closes it (Waitress always calls close(), e.g.
    when a streaming download's client disconnects) -- whichever comes first.
    """

    def __init__(
        self, iterable: Iterable[bytes], write_log: Callable[[Any], None]
    ) -> None:
        self._iterator = iter(iterable)
        self._close = getattr(iterable, "close", None)
        self._write_log = write_log
        self._size = 0
        self._done = False

    def __iter__(self) -> _AccessLogIterable:
        return self

    def __next__(self) -> bytes:
        if self._done:
            raise StopIteration
        try:
            chunk = next(self._iterator)
        except BaseException:
            self._finish()
            raise
        self._size += len(chunk)
        return chunk

    def close(self) -> None:
        try:
            if self._close is not None:
                self._close()
        finally:
            self._finish()

    def _finish(self) -> None:
        if not self._done:
            self._done = True
            self._write_log(self._size)


class WebAccessLogMiddleware:
    """WSGI middleware emitting Werkzeug-style access log lines.

    Waitress does not log requests; this middleware logs the line shape the
    Werkzeug dev server used -- 'IP - - [date] "METHOD URI PROTOCOL" status
    size' -- to the same 'werkzeug' logger, so the existing web_logfile
    handler, web_access_log_level and WebAccessRedactionFilter keep working
    unchanged.

    It must wrap the application OUTSIDE ReverseProxied:
    - the request URI is snapshotted on entry, before ReverseProxied strips
      a trusted X-Script-Name prefix, so logs keep the original prefixed
      path and query string;
    - the client address is read from environ when the response finishes,
      after ReverseProxied has applied a trusted X-Real-IP rewrite (the same
      post-app REMOTE_ADDR semantics Werkzeug's address_string() has).
      Client-supplied X-Forwarded-For is never consulted, so it cannot spoof
      the log identity.
    """

    def __init__(self, app: Callable[..., Iterable[bytes]]) -> None:
        self.app = app
        self.logger = logging.getLogger("werkzeug")

    def __call__(
        self, environ: MutableMapping[str, Any], start_response: Callable[..., Any]
    ) -> Iterable[bytes]:
        method = environ.get("REQUEST_METHOD", "-")
        uri = environ.get("SCRIPT_NAME", "") + environ.get("PATH_INFO", "")
        query = environ.get("QUERY_STRING", "")
        if query:
            uri = f"{uri}?{query}"
        uri = uri.translate(_CONTROL_CHAR_TABLE)
        protocol = environ.get("SERVER_PROTOCOL", "")
        state: dict[str, str] = {}

        def logging_start_response(status, headers, exc_info=None):
            state["status"] = status
            return start_response(status, headers, exc_info)

        def write_log(size: Any) -> None:
            # Read REMOTE_ADDR now, not on entry: a trusted X-Real-IP rewrite
            # by ReverseProxied must be reflected in the log line.
            client = environ.get("REMOTE_ADDR", "-")
            status = state.get("status", "")
            code = status.split(" ", 1)[0] if status else "-"
            self.logger.info(
                '%s - - [%s] "%s %s %s" %s %s',
                client,
                _log_date_time_string(),
                method,
                uri,
                protocol,
                code,
                size,
            )

        try:
            app_iter = self.app(environ, logging_start_response)
        except BaseException:
            write_log("-")
            raise
        return _AccessLogIterable(app_iter, write_log)


def create_web_server(
    app: Callable[..., Iterable[bytes]],
    host: str,
    port: int,
    max_request_body_size: int,
) -> Any:
    """Build (but do not start) the embedded Waitress server.

    Security-relevant adjustments are explicit; keep them explicit and re-run
    tests/test_web_server.py when upgrading Waitress, whose defaults are
    security-significant (issue #143):

    - clear_untrusted_proxy_headers=False. Waitress defaults to True, which
      strips X-Forwarded-Proto and other forwarding headers even when no
      trusted_proxy is configured -- breaking trusted-proxy deployments
      (PR #142) and hiding conflicting-header attacks. ReverseProxied must
      remain the only component interpreting forwarding headers, so
      trusted_proxy, trusted_proxy_headers, url_scheme and url_prefix are
      deliberately NOT set here.
    - threads=WEB_SERVER_THREADS: bounded worker pool, see the constant.
    - max_request_body_size: derived from max_upload_file_size by the caller,
      backstopping the application-level upload cap instead of Waitress's
      1 GiB default. Waitress answers 413 when Content-Length >= this value
      and aborts chunked bodies that reach it.

    Reviewed and intentionally left at Waitress defaults: channel_timeout
    (120 s of connection inactivity; not an application execution timeout --
    hung application threads are never killed), connection_limit (100),
    max_request_header_size (256 KiB), expose_tracebacks (False).
    """
    return create_server(
        app,
        host=host,
        port=port,
        threads=WEB_SERVER_THREADS,
        clear_untrusted_proxy_headers=False,
        max_request_body_size=max_request_body_size,
    )
