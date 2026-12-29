import json
import logging
import threading
from collections.abc import Callable
from functools import wraps
from typing import Any
from urllib.parse import urlparse

from flask import Response, abort, g, has_app_context, render_template, request, session
from markupsafe import escape

from botamusique import util
from botamusique.accounts import (
    account_display_name,
    account_identity,
    ensure_account,
    find_login_account,
    get_account_record,
)
from botamusique.identity import UserIdentity, identity_from_record
from botamusique.mumbleBot import MumbleBot

log = logging.getLogger("bot")
DEFAULT_USER = "Remote Control"
_SENSITIVE_KEY_PARTS = (
    "token",
    "password",
    "passwd",
    "secret",
    "authorization",
    "cookie",
)


def current_user() -> str:
    """Display name of the current request, set by the auth decorator."""
    return g.get("user", DEFAULT_USER)


def current_account_key() -> str:
    """Stable account key of the current request (legacy rows may be bare)."""
    return g.get("account_key", current_user())


def current_identity() -> UserIdentity:
    """Security identity for authorization checks in web routes."""
    identity = g.get("identity")
    if isinstance(identity, UserIdentity):
        return identity
    return UserIdentity.from_key(current_account_key(), current_user())


def redact_sensitive_data(value: Any, key: str = "") -> Any:
    """Return a log-safe copy of a payload, recursively redacting secrets."""
    if any(part in key.lower() for part in _SENSITIVE_KEY_PARTS):
        return "<redacted>"
    if isinstance(value, dict) or hasattr(value, "items"):
        try:
            return {
                str(item_key): redact_sensitive_data(item_value, str(item_key))
                for item_key, item_value in value.items()
            }
        except (AttributeError, TypeError):
            pass
    if isinstance(value, (list, tuple)):
        return [redact_sensitive_data(item) for item in value]
    return value


def _port(parsed: Any) -> int | None:
    try:
        if parsed.port is not None:
            return parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() == "https":
        return 443
    if parsed.scheme.lower() == "http":
        return 80
    return None


def _origin_parts(
    value: str, *, is_origin: bool = False
) -> tuple[str, str, int] | None:
    """Return normalized scheme/hostname/effective port, or None if invalid."""
    try:
        parsed = urlparse(value.strip())
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        if scheme not in ("http", "https") or not hostname:
            return None
        if is_origin and (
            parsed.path not in ("", "/") or parsed.query or parsed.fragment
        ):
            return None
        port = _port(parsed)
        if port is None:
            return None
        return scheme, hostname.lower(), port
    except (TypeError, ValueError, AttributeError):
        return None


def _same_origin(candidate: str, *, is_origin: bool) -> bool:
    """Compare scheme/host/effective port with the current request origin."""
    expected = _origin_parts(request.host_url)
    received = _origin_parts(candidate, is_origin=is_origin)
    return expected is not None and received == expected


def _format_origin_parts(parts: tuple[str, str, int] | None) -> str:
    if parts is None:
        return "invalid"
    return f"scheme={parts[0]} port={parts[2]}"


def _log_rejected_origin(candidate: str, *, is_origin: bool) -> None:
    """Log comparison details without recording hostnames or credentials."""
    expected = _origin_parts(request.host_url)
    received = _origin_parts(candidate, is_origin=is_origin) if candidate else None
    host_match = bool(expected and received and expected[1] == received[1])
    log.warning(
        "web: rejected cross-origin %s to %s from %s; "
        "origin details (hostnames redacted): expected %s; received %s; "
        "host_match=%s",
        request.method,
        request.path,
        request.remote_addr,
        _format_origin_parts(expected),
        _format_origin_parts(received),
        host_match,
    )


class WebAuthenticator:
    """Owns web-interface authentication state and the per-request guard."""

    def __init__(self, bot: MumbleBot) -> None:
        self.bot = bot
        self.bad_access_count: dict[str, int] = {}
        self.banned_ip: list[str] = []
        # Serializes the bad-attempt accounting below: without it, concurrent
        # failed logins read the same counter and write back the same value,
        # losing increments and delaying (or doubling) the IP ban.
        self._auth_lock = threading.Lock()

    def _set_identity(self, key: str, record: dict[str, Any] | None = None) -> None:
        if not has_app_context():
            return
        identity = (
            identity_from_record(key, record)
            if record is not None
            else account_identity(self.bot.db, key)
        )
        g.account_key = key
        g.identity = identity
        g.user = identity.name or account_display_name(self.bot.db, key)

    def _set_config_identity(self, username: str) -> None:
        if not has_app_context():
            return
        g.account_key = f"config:{username}"
        g.identity = UserIdentity(name=username, source="config")
        g.user = username

    def check_auth(self, username: str, password: str) -> bool:
        """Check a username/password combination and bind its stable account."""
        bot = self.bot
        conf_user = bot.config.get("webinterface", "user")
        conf_password = bot.config.get("webinterface", "password")
        if (
            conf_user
            and conf_password
            and username == conf_user
            and password == conf_password
        ):
            self._set_config_identity(username)
            return True

        try:
            web_users = json.loads(bot.db.get("privilege", "web_access", fallback="[]"))
        except (TypeError, ValueError):
            web_users = []
        if not isinstance(web_users, list):
            web_users = []
        key, user_dict = find_login_account(bot.db, username)
        if key is None or user_dict is None:
            return False
        # Legacy allow-lists contain names; migrated lists contain stable keys.
        if key not in web_users and username not in web_users:
            return False
        if not (
            "password" in user_dict
            and "salt" in user_dict
            and util.verify_password(
                password, user_dict["password"], user_dict["salt"]
            )
        ):
            return False

        if util.is_legacy_password_hash(
            password, user_dict["password"], user_dict["salt"]
        ):
            user_dict["password"], user_dict["salt"] = (
                util.get_salted_password_hash(password)
            )
            bot.db.set("user", key, json.dumps(user_dict))

        # Migrate a legacy row only after its password has been verified.
        identity = identity_from_record(key, user_dict)
        if identity.key and (identity.registered or identity.certificate_hash):
            try:
                key, user_dict = ensure_account(
                    bot.db,
                    identity,
                    allow_legacy_name_migration=True,
                )
            except ValueError:
                log.warning("web: ambiguous legacy account for %s", username)
                return False
        self._set_identity(key, user_dict)
        return True

    def authenticate(self) -> Response:
        """Sends a 401 response that enables basic auth."""
        return Response(
            "Could not verify your access level for that URL.\n"
            "You have to login with proper credentials",
            401,
            {"WWW-Authenticate": 'Basic realm="Login Required"'},
        )

    def _bad_password_attempt(self, remote_addr: str, username: str) -> None:
        bot = self.bot
        with self._auth_lock:
            if remote_addr in self.bad_access_count:
                self.bad_access_count[remote_addr] += 1
                log.info(
                    "web: failed login attempt, user: %s, from ip %s. %s attempts.",
                    username,
                    remote_addr,
                    self.bad_access_count[remote_addr],
                )
                if self.bad_access_count[remote_addr] > bot.config.getint(
                    "webinterface", "max_attempts", fallback=10
                ) and remote_addr not in self.banned_ip:
                    self.banned_ip.append(remote_addr)
                    log.info("web: access banned for %s", remote_addr)
            else:
                self.bad_access_count[remote_addr] = 1
                log.info(
                    "web: failed login attempt, user: %s, from ip %s.",
                    username,
                    remote_addr,
                )

    def _need_token(self) -> str:
        bot = self.bot
        return render_template(
            "need_token.template.html",
            name=escape(bot.config.get("bot", "username")),
            command=escape(
                f"{bot.config.get('commands', 'command_symbol')[0]}"
                f"{bot.config.get('commands', 'requests_webinterface_access')}"
            ),
        )

    def check_request(self) -> Response | str | None:
        """Authenticate the request and set its display/stable identities."""
        bot = self.bot
        remote_addr = request.remote_addr or ""
        if remote_addr in self.banned_ip:
            abort(403)

        auth_method = bot.config.get("webinterface", "auth_method")
        if auth_method not in ("none", "password", "token"):
            log.error(
                "web: unknown webinterface auth_method %r; rejecting request.",
                auth_method,
            )
            abort(403)

        if auth_method == "password":
            auth = request.authorization
            if not auth:
                return self.authenticate()
            username = auth.username or ""
            if not self.check_auth(username, auth.password or ""):
                self._bad_password_attempt(remote_addr, username)
                return self.authenticate()
            return None

        if auth_method == "none":
            g.user = DEFAULT_USER
            g.account_key = DEFAULT_USER
            g.identity = UserIdentity(name=DEFAULT_USER, source="none")
            return None

        # Token authentication must never consume credentials from a URL.  In
        # particular, do not mint a session from a cross-site top-level GET.
        if "token" in request.args:
            log.warning("web: rejected token supplied in query string from %s", remote_addr)
            abort(403)

        ttl = bot.config.getint("webinterface", "token_ttl", fallback=604800)
        auth = request.authorization
        bearer_token = (
            auth.token
            if auth and auth.type and auth.type.lower() == "bearer"
            else None
        )
        supplied_token = request.form.get("token") or bearer_token

        if "user" in session and not supplied_token:
            # Resume only a session whose account still exists, has a stable
            # identity, and matches the current unexpired token hash.
            key = session["user"]
            user_dict = get_account_record(bot.db, key)
            identity = account_identity(bot.db, key)
            if (
                user_dict
                and identity.key
                and key == identity.key
                and session.get("token") == user_dict.get("token")
                and not util.is_token_expired(user_dict, ttl)
            ):
                self._set_identity(key, user_dict)
                return None
            session.pop("user", None)
            session.pop("token", None)
            session.pop("user_name", None)

        if supplied_token:
            token_hash = util.hash_token(supplied_token)
            token_user = bot.db.get("web_token", token_hash, fallback=None)
            if token_user is not None:
                user_dict = get_account_record(bot.db, token_user)
                identity = (
                    identity_from_record(token_user, user_dict)
                    if user_dict is not None
                    else UserIdentity.from_key(token_user)
                )
                if not identity.key or token_user != identity.key:
                    # Orphaned display-name tokens are revoked during migration.
                    bot.db.remove_option("web_token", token_hash)
                    token_user = None
                elif user_dict and not util.is_token_expired(user_dict, ttl):
                    self._set_identity(token_user, user_dict)
                    user_dict["IP"] = remote_addr
                    bot.db.set("user", token_user, json.dumps(user_dict))
                    log.debug(
                        "web: new user access, token validated for account %s from ip %s.",
                        token_user,
                        remote_addr,
                    )
                    session["token"] = token_hash
                    session["user"] = token_user
                    session["user_name"] = g.user
                    return None
                elif user_dict:
                    bot.db.remove_option("web_token", token_hash)
                    log.info(
                        "web: expired token for account %s from ip %s.",
                        token_user,
                        remote_addr,
                    )

            with self._auth_lock:
                if remote_addr in self.bad_access_count:
                    self.bad_access_count[remote_addr] += 1
                    log.info(
                        "web: bad token from ip %s, %s attempts",
                        remote_addr,
                        self.bad_access_count[remote_addr],
                    )
                    if self.bad_access_count[remote_addr] > bot.config.getint(
                        "webinterface", "max_attempts"
                    ) and remote_addr not in self.banned_ip:
                        self.banned_ip.append(remote_addr)
                        log.info("web: access banned for %s", remote_addr)
                else:
                    self.bad_access_count[remote_addr] = 1
                    log.info("web: bad token from ip %s.", remote_addr)

        return self._need_token()

    def requires_auth(self, f: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(f)
        def decorated(*args: Any, **kwargs: Any) -> Any:
            # Browser credentials (cookies and cached Basic auth) are attached
            # automatically cross-site.  Require a valid same-origin header for
            # every state-changing request using them.  Only a cookie-less
            # Bearer API client is exempt; auth_method=none has no credential
            # to protect and retains its existing behavior.
            auth_method = self.bot.config.get("webinterface", "auth_method")
            if request.method in ("POST", "PUT", "PATCH", "DELETE") and auth_method != "none":
                auth = request.authorization
                bearer_only = bool(
                    auth_method == "token"
                    and auth
                    and auth.type
                    and auth.type.lower() == "bearer"
                    and not request.cookies
                )
                if not bearer_only:
                    origin = request.headers.get("Origin")
                    referer = request.headers.get("Referer")
                    candidate = origin or referer
                    if (
                        not candidate
                        or (origin and origin.strip().lower() == "null")
                        or not _same_origin(candidate, is_origin=bool(origin))
                    ):
                        _log_rejected_origin(
                            candidate or "", is_origin=bool(origin)
                        )
                        abort(403)

            # Authenticate only after the CSRF gate.  Otherwise a rejected
            # cross-site form login could still mutate the session and emit a
            # session cookie with the 403 response.
            rejected = self.check_request()
            if rejected is not None:
                return rejected
            return f(*args, **kwargs)

        return decorated
