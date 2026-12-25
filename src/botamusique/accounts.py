"""Persistence helpers for stable, Mumble-backed web accounts."""

from __future__ import annotations

import json
from typing import Any

from botamusique.identity import UserIdentity, identity_from_record


class AccountConflictError(ValueError):
    """Multiple legacy records map to the same identity; fail closed."""


def get_account_record(db: Any, key: str) -> dict[str, Any] | None:
    try:
        raw = db.get("user", key, fallback=None)
    except (TypeError, KeyError):
        return None
    if raw is None:
        return None
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str):
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return dict(record) if isinstance(record, dict) else None


def iter_account_records(db: Any) -> list[tuple[str, dict[str, Any]]]:
    try:
        rows = db.items("user")
    except (TypeError, KeyError, AttributeError):
        return []
    if not isinstance(rows, (list, tuple)):
        return []
    records = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            continue
        key, raw = row
        if not isinstance(key, str):
            continue
        if isinstance(raw, dict):
            record = dict(raw)
        else:
            try:
                record = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
        records.append((key, dict(record)))
    return records


def _unique(keys: list[str]) -> str | None:
    unique_keys = list(dict.fromkeys(keys))
    if len(unique_keys) > 1:
        raise AccountConflictError("ambiguous legacy web account records")
    return unique_keys[0] if unique_keys else None


def find_account_key(
    db: Any,
    identity: UserIdentity,
    *,
    allow_legacy_name_migration: bool = False,
) -> str | None:
    """Find one unambiguous account for an identity.

    A bare display-name row is not proof of ownership.  Callers may opt in to
    migrating such a row only after they have verified its existing credential;
    the default fails closed and leaves the legacy row untouched.
    """
    if identity.key and get_account_record(db, identity.key) is not None:
        return identity.key
    if not identity.registered and not identity.certificate_hash:
        return None

    id_matches: list[str] = []
    certificate_matches: list[str] = []
    legacy_name_matches: list[str] = []
    records = iter_account_records(db)
    # Some SettingsDatabase-compatible callers only implement get(); retain a
    # direct legacy lookup as a fallback and avoid duplicate rows below.
    if identity.name:
        direct = get_account_record(db, identity.name)
        if direct is not None and all(key != identity.name for key, _ in records):
            records.append((identity.name, direct))
    for key, record in records:
        record_identity = identity_from_record(key, record)
        if identity.registered and record_identity.user_id == identity.user_id:
            id_matches.append(key)
        if (
            identity.certificate_hash
            and record_identity.certificate_hash
            and record_identity.certificate_hash == identity.certificate_hash
        ):
            certificate_matches.append(key)
        # A name can only be considered for an explicitly authorized migration
        # of a legacy row with no conflicting stable ID.  It is never sufficient
        # to select an account for a guest or to migrate by default.
        if (
            identity.registered
            and identity.name
            and not record_identity.user_id
            and not record_identity.certificate_hash
            and (key == identity.name or record_identity.name == identity.name)
        ):
            legacy_name_matches.append(key)

    stable_matches = id_matches + certificate_matches
    if stable_matches:
        return _unique(stable_matches)
    if legacy_name_matches:
        if not allow_legacy_name_migration:
            raise AccountConflictError(
                "legacy web account requires verified ownership before migration"
            )
        return _unique(legacy_name_matches)
    return None


def _replace_account_references(db: Any, old_key: str, new_key: str) -> None:
    try:
        token_rows = db.items("web_token")
    except (TypeError, KeyError, AttributeError):
        token_rows = []
    if isinstance(token_rows, (list, tuple)):
        for row in token_rows:
            if isinstance(row, (list, tuple)) and len(row) == 2 and row[1] == old_key:
                db.set("web_token", row[0], new_key)

    try:
        raw_users = db.get("privilege", "web_access", fallback="[]")
        web_users = json.loads(raw_users) if isinstance(raw_users, str) else raw_users
    except (TypeError, ValueError):
        web_users = []
    if isinstance(web_users, list) and old_key in web_users:
        db.set(
            "privilege",
            "web_access",
            json.dumps([new_key if user == old_key else user for user in web_users]),
        )


def ensure_account(
    db: Any,
    identity: UserIdentity,
    *,
    allow_legacy_name_migration: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Return the stable account key/record, migrating only proven ownership.

    Mumble commands use the default fail-closed mode: a matching bare name is
    not a credential and must never transfer tokens, privileges, or password
    material to a newly registered identity.  The web password flow opts in
    only after verifying the legacy row's password.
    """
    key = identity.key
    if not key or not (identity.registered or identity.certificate_hash):
        raise ValueError("web accounts require a registered ID or certificate hash")

    old_key = find_account_key(
        db,
        identity,
        allow_legacy_name_migration=allow_legacy_name_migration,
    )
    record = get_account_record(db, old_key or key) or {}
    if old_key and old_key != key:
        _replace_account_references(db, old_key, key)
        db.remove_option("user", old_key)

    record["name"] = identity.name
    if identity.registered:
        record["user_id"] = identity.user_id
    else:
        record.pop("user_id", None)
    if identity.certificate_hash:
        record["certificate_hash"] = identity.certificate_hash
    db.set("user", key, json.dumps(record))
    return key, record


def revoke_account_tokens(db: Any, key: str) -> None:
    """Revoke all token mappings and the record hash for an account."""
    try:
        rows = db.items("web_token")
    except (TypeError, KeyError, AttributeError):
        rows = []
    if isinstance(rows, (list, tuple)):
        for row in rows:
            if isinstance(row, (list, tuple)) and len(row) == 2 and row[1] == key:
                db.remove_option("web_token", row[0])
    record = get_account_record(db, key)
    if record is not None:
        record.pop("token", None)
        record.pop("token_created", None)
        db.set("user", key, json.dumps(record))


def find_login_account(db: Any, username: str) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve a login name to one account; ambiguous names fail closed."""
    matches: list[tuple[str, dict[str, Any]]] = []
    records = iter_account_records(db)
    direct = get_account_record(db, username)
    if direct is not None and all(key != username for key, _ in records):
        records.append((username, direct))
    for key, record in records:
        name = record.get("name")
        if key == username or (isinstance(name, str) and name == username):
            matches.append((key, record))
    if len(matches) != 1:
        return None, None
    return matches[0]


def account_identity(db: Any, key: str) -> UserIdentity:
    record = get_account_record(db, key)
    if record is None:
        return UserIdentity.from_key(key)
    return identity_from_record(key, record)


def account_display_name(db: Any, key: str) -> str:
    record = get_account_record(db, key)
    if record and isinstance(record.get("name"), str) and record["name"]:
        return record["name"]
    identity = UserIdentity.from_key(key)
    return identity.name or key
