import json
import logging
from functools import wraps
from typing import Any, Callable

from flask import Response, abort, g, render_template, request, session

from botamusique import util
from botamusique.mumbleBot import MumbleBot

log = logging.getLogger("bot")
DEFAULT_USER = 'Remote Control'


def current_user() -> str:
    """Username of the current request, set by the auth decorator."""
    return g.get('user', DEFAULT_USER)


class WebAuthenticator:
    """Owns web-interface authentication state and the per-request guard."""

    def __init__(self, bot: MumbleBot) -> None:
        self.bot = bot
        self.bad_access_count: dict[str, int] = {}
        self.banned_ip: list[str] = []

    def check_auth(self, username: str, password: str) -> bool:
        """This function is called to check if a username /
        password combination is valid.
        """
        bot = self.bot

        conf_user = bot.config.get("webinterface", "user")
        conf_password = bot.config.get("webinterface", "password")
        # Require both to be configured: otherwise an empty configured password
        # would let a client authenticate with empty Basic-auth credentials.
        if conf_user and conf_password and username == conf_user and password == conf_password:
            return True

        web_users = json.loads(bot.db.get("privilege", "web_access", fallback='[]'))
        if username in web_users:
            user_dict = json.loads(bot.db.get("user", username, fallback='{}'))
            if 'password' in user_dict and 'salt' in user_dict and \
                    util.verify_password(password, user_dict['password'], user_dict['salt']):
                return True

        return False

    def authenticate(self) -> Response:
        """Sends a 401 response that enables basic auth"""
        return Response('Could not verify your access level for that URL.\n'
                        'You have to login with proper credentials', 401,
                        {'WWW-Authenticate': 'Basic realm="Login Required"'})

    def check_request(self) -> Response | str | None:
        """Returns a rejection response if the request is not authenticated
        (setting g.user when it is), or None if the request may proceed."""
        bot = self.bot
        remote_addr = request.remote_addr or ""

        if remote_addr in self.banned_ip:
            abort(403)

        auth_method = bot.config.get("webinterface", "auth_method")

        if auth_method == 'password':

            auth = request.authorization
            if auth:
                g.user = auth.username or ""
                if not self.check_auth(auth.username or "", auth.password or ""):
                    if remote_addr in self.bad_access_count:
                        self.bad_access_count[remote_addr] += 1
                        log.info(f"web: failed login attempt, user: {auth.username}, from ip {remote_addr}."
                                 f"{self.bad_access_count[remote_addr]} attempts.")
                        if self.bad_access_count[remote_addr] > bot.config.getint("webinterface", "max_attempts",
                                                                                         fallback=10):
                            self.banned_ip.append(remote_addr)
                            log.info(f"web: access banned for {remote_addr}")
                    else:
                        self.bad_access_count[remote_addr] = 1
                        log.info(f"web: failed login attempt, user: {auth.username}, from ip {remote_addr}.")
                    return self.authenticate()
            else:
                return self.authenticate()
        if auth_method == 'token':

            ttl = bot.config.getint("webinterface", "token_ttl", fallback=604800)

            if 'user' in session and 'token' not in request.args:
                # Resume an existing browser session, but only while it still
                # matches the user's current token hash and that token is
                # within its TTL. Matching the hash ensures a regenerated or
                # revoked token (which overwrites the stored hash) kills any
                # session minted from the old one, instead of the signed
                # cookie outliving the token it was minted from.
                sess_info = bot.db.get("user", session['user'], fallback=None)
                user_dict = json.loads(sess_info) if sess_info else {}
                if user_dict and session.get('token') == user_dict.get('token') \
                        and not util.is_token_expired(user_dict, ttl):
                    g.user = session['user']
                    return None
                session.pop('user', None)
                session.pop('token', None)

            elif 'token' in request.args:
                token = request.args['token']
                token_hash = util.hash_token(token)
                token_user = bot.db.get("web_token", token_hash, fallback=None)
                if token_user is not None:
                    user_info = bot.db.get("user", token_user, fallback=None)
                    user_dict = json.loads(user_info) if user_info else {}
                    if not util.is_token_expired(user_dict, ttl):
                        g.user = token_user
                        user_dict['IP'] = remote_addr
                        bot.db.set("user", token_user, json.dumps(user_dict))

                        log.debug(
                            f"web: new user access, token validated for the user: {token_user}, from ip {remote_addr}.")
                        session['token'] = token_hash
                        session['user'] = token_user
                        return None

                    # Expired token: revoke it so the stale link stops working.
                    bot.db.remove_option("web_token", token_hash)
                    log.info(f"web: expired token for user {token_user} from ip {remote_addr}.")

                # A token was supplied but is invalid or expired: count it as a
                # bad attempt and ban the IP after too many. Requests that carry
                # no token at all simply get the "need token" page below.
                if remote_addr in self.bad_access_count:
                    self.bad_access_count[remote_addr] += 1
                    log.info(f"web: bad token from ip {remote_addr}, "
                             f"{self.bad_access_count[remote_addr]} attempts.")
                    if self.bad_access_count[remote_addr] > bot.config.getint("webinterface", "max_attempts"):
                        self.banned_ip.append(remote_addr)
                        log.info(f"web: access banned for {remote_addr}")
                else:
                    self.bad_access_count[remote_addr] = 1
                    log.info(f"web: bad token from ip {remote_addr}.")

            return render_template(f'need_token.{bot.config.get('bot', 'language')}.html',
                                   name=bot.config.get('bot', 'username'),
                                   command=f"{bot.config.get('commands', 'command_symbol')[0]}"
                                           f"{bot.config.get('commands', 'requests_webinterface_access')}")

        return None

    def requires_auth(self, f: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(f)
        def decorated(*args: Any, **kwargs: Any) -> Any:
            rejected = self.check_request()
            if rejected is not None:
                return rejected
            return f(*args, **kwargs)

        return decorated


_authenticator: WebAuthenticator | None = None


def set_authenticator(auth: WebAuthenticator) -> None:
    global _authenticator
    _authenticator = auth


def get_authenticator() -> WebAuthenticator:
    if _authenticator is None:
        raise RuntimeError("web interface used before set_bot() was called")
    return _authenticator


def requires_auth(f: Callable[..., Any]) -> Callable[..., Any]:
    """Module-level decorator for views defined at import time, before the bot
    exists; resolves the authenticator per request."""
    @wraps(f)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        rejected = get_authenticator().check_request()
        if rejected is not None:
            return rejected
        return f(*args, **kwargs)

    return decorated
