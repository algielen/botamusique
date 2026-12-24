"""Stable identities for Mumble users and web accounts.

Display names are useful labels, but they are not credentials: Mumble servers
may allow guests to choose a name already used by somebody else.  Authorization
and account ownership therefore use the registered user ID, or the certificate
hash when a registered ID is unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def normalize_certificate_hash(value: Any) -> str | None:
    """Return a comparable certificate hash, or None for an empty value."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace(":", "")
    return normalized or None


def _positive_user_id(value: Any) -> int | None:
    # bool is an int subclass, but is never a valid Mumble user ID here.
    if isinstance(value, bool):
        return None
    try:
        user_id = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return user_id if user_id > 0 else None


@dataclass(frozen=True)
class UserIdentity:
    """The security-relevant parts of a Mumble/web user.

    ``key`` is empty for an unregistered user without a certificate hash.  Such
    an identity can be displayed, but must not be used for authorization or
    account ownership.
    """

    name: str = ""
    user_id: int | None = None
    certificate_hash: str | None = None
    session_id: int | None = None
    source: str = "mumble"

    @property
    def registered(self) -> bool:
        return self.user_id is not None and self.user_id > 0

    @property
    def key(self) -> str:
        if self.registered:
            return f"id:{self.user_id}"
        certificate_hash = normalize_certificate_hash(self.certificate_hash)
        if certificate_hash:
            return f"cert:{certificate_hash}"
        if self.source == "config" and self.name:
            return f"config:{self.name}"
        return ""

    @classmethod
    def from_mumble(cls, user: Any, session_id: int | None = None) -> UserIdentity:
        """Build an identity from a pymumble User/dict without trusting its name."""
        if user is None:
            return cls(session_id=session_id)

        def value(field: str) -> Any:
            if isinstance(user, dict):
                return user.get(field)
            getter = getattr(user, "get_property", None)
            if callable(getter):
                return getter(field)
            return getattr(user, field, None)

        raw_name = value("name")
        name = raw_name if isinstance(raw_name, str) else ""
        raw_session = value("session")
        try:
            parsed_session = int(raw_session) if raw_session is not None else session_id
        except (TypeError, ValueError, OverflowError):
            parsed_session = session_id
        return cls(
            name=name,
            user_id=_positive_user_id(value("user_id")),
            certificate_hash=normalize_certificate_hash(
                value("hash") or value("certificate_hash")
            ),
            session_id=parsed_session,
        )

    @classmethod
    def from_key(cls, key: str, name: str = "") -> UserIdentity:
        """Parse the stable keys stored in configuration and the settings DB."""
        if not isinstance(key, str):
            return cls(name=name, source="legacy")
        value = key.strip()
        if value.startswith("id:"):
            return cls(
                name=name,
                user_id=_positive_user_id(value[3:]),
                source="web",
            )
        if value.startswith("cert:"):
            return cls(
                name=name,
                certificate_hash=normalize_certificate_hash(value[5:]),
                source="web",
            )
        if value.startswith("config:"):
            return cls(name=value[7:] or name, source="config")
        # Bare names are legacy data, never a stable credential by themselves.
        return cls(name=name or value, source="legacy")

    @classmethod
    def coerce(cls, value: Any) -> UserIdentity | None:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls.from_key(value)
        if isinstance(value, dict) or hasattr(value, "get_property"):
            return cls.from_mumble(value)
        return None


def identity_from_record(key: str, record: dict[str, Any]) -> UserIdentity:
    """Restore an identity from a web-account record and its storage key."""
    identity = UserIdentity.from_key(key)
    raw_name = record.get("name")
    name = raw_name if isinstance(raw_name, str) and raw_name else identity.name
    user_id = _positive_user_id(record.get("user_id")) or identity.user_id
    certificate_hash = normalize_certificate_hash(
        record.get("certificate_hash") or record.get("hash")
    ) or identity.certificate_hash
    return UserIdentity(
        name=name,
        user_id=user_id,
        certificate_hash=certificate_hash,
        source="web" if identity.source != "config" else identity.source,
    )
