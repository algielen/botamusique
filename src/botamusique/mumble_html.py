"""Small, explicit helpers for text interpolated into Mumble HTML messages."""

from html import escape
from typing import Any


def escape_html(value: Any) -> str:
    """Escape an untrusted value used as HTML text or an attribute value."""
    if value is None:
        return ""
    return escape(str(value), quote=True)


def format_title_html(item: Any) -> str:
    """Escape a media item's raw display title for a Mumble HTML message."""
    return escape_html(item.format_title())
