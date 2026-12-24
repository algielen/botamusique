"""Canonical URL, ban, and optional destination-policy enforcement.

The private-network check is opt-in because self-hosted streams are a supported
botamusique use case.  Even when it is disabled, URL bans are canonicalized and
all bot-owned HTTP redirects are checked.  yt-dlp and ffmpeg perform their own
network stacks; deployments requiring a hard egress boundary must also use a
filtering proxy, as documented in the configuration example.
"""

from __future__ import annotations

import contextlib
import hashlib
import html
import inspect
import ipaddress
import posixpath
import re
import socket
from configparser import ConfigParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests


class URLPolicyError(Exception):
    """A URL failed canonicalization, ban, or destination validation."""

    def __init__(self, reason: str, url: str) -> None:
        super().__init__(f"{reason}: {url}")
        self.reason = reason
        self.url = url


def _normalize_percent(value: str) -> str:
    """Normalize escapes without decoding reserved URL delimiters."""
    unreserved = frozenset(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    )

    def replace(match: re.Match[str]) -> str:
        octet = match.group(1)
        character = chr(int(octet, 16))
        return character if character in unreserved else "%" + octet.upper()

    return re.sub(r"%([0-9A-Fa-f]{2})", replace, value)


def _normalize_host(host: str) -> str:
    """Normalize IP literals without resolving ordinary hostnames."""
    value = host.rstrip(".").lower()
    try:
        return ipaddress.ip_address(value).compressed
    except ValueError:
        pass
    try:
        # inet_aton accepts the legacy decimal/octal/hex and shorthand IPv4
        # forms that URL fetchers may interpret as the same destination.
        return socket.inet_ntoa(socket.inet_aton(value))
    except (OSError, ValueError):
        return value.encode("idna").decode("ascii")


def canonicalize_url(raw: str) -> str | None:
    """Return a stable HTTP(S) URL form, or None for an invalid/unsupported URL."""
    if not isinstance(raw, str):
        return None
    value = html.unescape(raw.strip())
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            return None
        # Userinfo is never needed by the bot and makes ban comparisons ambiguous.
        if parsed.username is not None or parsed.password is not None:
            return None
        host = _normalize_host(parsed.hostname)
        port = parsed.port
    except (ValueError, UnicodeError, TypeError):
        return None

    # urlsplit removes IPv6 brackets; restore them for urlunsplit.
    host_for_url = f"[{host}]" if ":" in host else host
    default_port = 80 if scheme == "http" else 443
    netloc = host_for_url if port in (None, default_port) else f"{host_for_url}:{port}"

    path = _normalize_percent(parsed.path or "/")
    # Resolve literal and percent-encoded dot segments before comparing bans.
    path = posixpath.normpath(path)
    if not path.startswith("/"):
        path = "/" + path
    if path == "//":
        path = "/"
    # The historic URLItem treated a trailing slash as insignificant.  Keep
    # that behavior consistently for cache IDs and ban comparisons.
    if path != "/":
        path = path.rstrip("/")
    query = _normalize_percent(parsed.query)
    return urlunsplit((scheme, netloc, path, query, ""))


def generate_url_id(raw: str) -> str:
    """Generate IDs from the canonical form while retaining a legacy fallback."""
    canonical = canonicalize_url(raw)
    return hashlib.md5((canonical or raw).encode()).hexdigest()


def legacy_url_id(raw: str) -> str:
    return hashlib.md5(raw.encode()).hexdigest()


def _rows(db: Any, section: str) -> list[tuple[str, Any]]:
    try:
        rows = db.items(section)
    except (AttributeError, TypeError, KeyError):
        return []
    if not isinstance(rows, (list, tuple)):
        return []
    return [row for row in rows if isinstance(row, (list, tuple)) and len(row) >= 1]


def _effective_port(parsed: Any) -> int | None:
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


def _resolved_addresses(parsed: Any) -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve only for explicit-ban alias comparison, never as a fetch."""
    host = parsed.hostname
    port = _effective_port(parsed)
    if not host or port is None:
        return set()
    try:
        return {ipaddress.ip_address(host)}
    except ValueError:
        pass
    try:
        info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return {
            ipaddress.ip_address(entry[4][0])
            for entry in info
        }
    except (socket.gaierror, OSError, ValueError):
        return set()


def _same_explicit_destination(left: str, right: str) -> bool:
    """Compare URL destinations while retaining path/scheme/port meaning."""
    try:
        left_parsed = urlsplit(left)
        right_parsed = urlsplit(right)
        if (
            left_parsed.scheme.lower(),
            _effective_port(left_parsed),
            left_parsed.path,
            left_parsed.query,
        ) != (
            right_parsed.scheme.lower(),
            _effective_port(right_parsed),
            right_parsed.path,
            right_parsed.query,
        ):
            return False
        if (left_parsed.hostname or "").lower() == (right_parsed.hostname or "").lower():
            return True
        left_addresses = _resolved_addresses(left_parsed)
        right_addresses = _resolved_addresses(right_parsed)
        return bool(left_addresses and right_addresses and left_addresses & right_addresses)
    except (TypeError, ValueError, AttributeError):
        return False


def _matches_stored_url(db: Any, section: str, url: str) -> bool:
    canonical = canonicalize_url(url)
    # SettingsDatabase implementations and simple test doubles may expose only
    # has_option().  Accept only a literal True, never a truthy mock object.
    for candidate in {url, canonical}:
        if not isinstance(candidate, str):
            continue
        with contextlib.suppress(AttributeError, TypeError, KeyError):
            if db.has_option(section, candidate) is True:
                return True
    for row in _rows(db, section):
        stored = row[0]
        if not isinstance(stored, str):
            continue
        if stored == url:
            return True
        stored_canonical = canonicalize_url(stored)
        if canonical is not None and stored_canonical == canonical:
            return True
        if (
            canonical is not None
            and stored_canonical is not None
            and _same_explicit_destination(canonical, stored_canonical)
        ):
            return True
    return False


def is_url_banned(db: Any, url: str) -> bool:
    return _matches_stored_url(db, "url_ban", url)


def is_url_whitelisted(db: Any, url: str) -> bool:
    return _matches_stored_url(db, "url_whitelist", url)


def private_network_blocking_enabled(config: ConfigParser) -> bool:
    try:
        value = config.getboolean(
            "bot", "url_block_private_networks", fallback=False
        )
    except (AttributeError, TypeError, ValueError):
        return False
    # MagicMock/test doubles must not accidentally enable network resolution.
    return value is True


def _allowed_networks(config: ConfigParser) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network] | None:
    try:
        raw = config.get("bot", "url_allowed_networks", fallback="")
    except (AttributeError, TypeError, ValueError):
        return []
    if not isinstance(raw, str):
        return []
    networks = []
    for value in raw.split(","):
        value = value.strip()
        if not value:
            continue
        try:
            networks.append(ipaddress.ip_network(value, strict=False))
        except ValueError:
            # Invalid allowlist entries fail closed when blocking is enabled.
            return None
    return networks


def validate_destination(url: str, config: ConfigParser) -> str:
    """Validate resolved destinations when the opt-in private block is enabled."""
    canonical = canonicalize_url(url)
    if canonical is None:
        raise URLPolicyError("invalid", url)
    if not private_network_blocking_enabled(config):
        return canonical
    parsed = urlsplit(canonical)
    host = parsed.hostname
    if not host:
        raise URLPolicyError("invalid", url)
    allowed = _allowed_networks(config)
    if allowed is None:
        raise URLPolicyError("allowlist", url)
    try:
        literal = ipaddress.ip_address(host)
        addresses = [literal]
    except ValueError:
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(entry[4][0]) for entry in info]
        except (socket.gaierror, OSError, ValueError) as error:
            raise URLPolicyError("resolution", url) from error
    if not addresses:
        raise URLPolicyError("resolution", url)

    for address in addresses:
        if any(address in network for network in allowed if address.version == network.version):
            continue
        if not address.is_global:
            raise URLPolicyError("private", url)
    return canonical


def check_url(url: str, config: ConfigParser, db: Any) -> str:
    """Return the canonical URL or raise URLPolicyError before any fetch."""
    canonical = canonicalize_url(url)
    if canonical is None:
        raise URLPolicyError("invalid", url)
    if is_url_banned(db, canonical):
        raise URLPolicyError("banned", url)
    return validate_destination(canonical, config)


def request_with_policy(
    method: str,
    url: str,
    config: ConfigParser,
    db: Any,
    **kwargs: Any,
) -> requests.Response:
    """Perform a bot-owned HTTP request, checking every redirect destination."""
    max_redirects = int(kwargs.pop("max_redirects", 5))
    request_get = kwargs.pop("request_get", requests.get)
    request_head = kwargs.pop("request_head", requests.head)
    current = url
    request_function = request_get if method.lower() == "get" else request_head
    for _ in range(max_redirects + 1):
        check_url(current, config, db)
        # requests supports this keyword.  Small legacy test transports may
        # not expose it; they are called with their original signature.
        try:
            parameters = inspect.signature(request_function).parameters
            accepts_redirect_option = (
                "allow_redirects" in parameters
                or any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )
            )
        except (TypeError, ValueError):
            accepts_redirect_option = True
        if accepts_redirect_option:
            kwargs["allow_redirects"] = False
        response = request_function(current, **kwargs)
        location = response.headers.get("Location") if hasattr(response, "headers") else None
        if response.status_code in (301, 302, 303, 307, 308) and location:
            response.close()
            current = urljoin(current, location)
            continue
        return response
    raise URLPolicyError("redirect", url)
