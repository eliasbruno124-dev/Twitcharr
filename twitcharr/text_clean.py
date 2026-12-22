"""Make text from Twitch safe for the guide, XMLTV files and the database.

A single character XML does not allow (a control character or half of an emoji
in a stream title) makes the whole guide unreadable, for every channel in it.
"""
from __future__ import annotations

import re

# Everything outside the character range of XML 1.0, lone surrogates included.
_FORBIDDEN = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def clean_text(value: object, limit: int = 0) -> str:
    """`value` as text without forbidden characters, trimmed to `limit` characters (0 = no limit)."""
    text = _FORBIDDEN.sub("", "" if value is None else str(value)).strip()
    if limit and len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text
