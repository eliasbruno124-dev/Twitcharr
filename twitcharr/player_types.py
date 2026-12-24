"""Which player a session at Twitch claims to be.

Twitch puts ads into the sessions of some players and not into those of others, and that changes from time to time. So
the list can be renewed without a new version of the plugin: Twitcharr reads `player-types.json` from its repository,
once a day or with "Sync now". It holds nothing but names and its date. The list below applies until then, and again
when a new version of the plugin brings a newer one. Whoever changes one of them changes the other, and the date.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

URL = "https://raw.githubusercontent.com/eliasbruno124-dev/Twitcharr/main/player-types.json"
FILENAME = "player-types.json"
MAX_BYTES = 10_000
MAX_ENTRIES = 10
REQUEST_SECONDS = 10
MAX_AGE_SECONDS = 24 * 3600
RETRY_SECONDS = 3600
_DATE = re.compile(r"\d{4}-\d\d-\d\d")
_ENTRY = re.compile(r"([A-Za-z0-9_-]{1,40})(?:/([A-Za-z0-9_-]{1,40}))?")

Kind = tuple[str, str]  # player type, platform


@dataclass(frozen=True)
class PlayerTypes:
    # How a stream is opened. The next one follows when Twitch refuses.
    stream: tuple[Kind, ...] = (("embed", "web"), ("popout", "web"), ("site", "web"))
    # Further sessions during an ad break, up to three of them.
    against_ads: tuple[Kind, ...] = (("popout", "web"), ("site", "ps4"), ("embed", "web"))
    # The session over a public proxy.
    proxy: Kind = ("embed", "web")
    date: str = "2026-12-23"


def parse(text: str) -> PlayerTypes:
    """Reads the file, or raises ValueError. "embed" is short for "embed/web"."""
    try:
        stored = json.loads(text)
    except RecursionError:
        raise ValueError("not a list of player types") from None
    if not isinstance(stored, dict) or stored.get("version") != 1:
        raise ValueError("not a list of player types")
    date = stored.get("date")
    if not isinstance(date, str) or not _DATE.fullmatch(date):
        raise ValueError("the date is missing")
    return PlayerTypes(_kinds(stored.get("stream")), _kinds(stored.get("against_ads")), _kinds([stored.get("proxy")])[0],
                       date)


def _kinds(entries: object) -> tuple[Kind, ...]:
    if not isinstance(entries, list) or not 0 < len(entries) <= MAX_ENTRIES:
        raise ValueError("a list of player types is missing")
    found = [_ENTRY.fullmatch(entry) if isinstance(entry, str) else None for entry in entries]
    if None in found:
        raise ValueError("this is no player type")
    return tuple((match[1], match[2] or "web") for match in found)


def read(data_dir: str) -> PlayerTypes:
    """The newest list there is. Never raises."""
    built_in = PlayerTypes()
    try:
        with open(os.path.join(data_dir, FILENAME), encoding="utf-8") as file:
            downloaded = parse(file.read(MAX_BYTES))
    except (OSError, ValueError):
        return built_in
    return downloaded if downloaded.date >= built_in.date else built_in


def refresh(data_dir: str, now: float | None = None, *, force: bool = False) -> bool | None:
    """Download the list when a day has passed, or at once with `force`. True = it has changed, None = that failed."""
    import requests

    from . import web
    from .files import write_text

    path, now = os.path.join(data_dir, FILENAME), time.time() if now is None else now
    try:
        if not force and 0 <= now - os.path.getmtime(path) < MAX_AGE_SECONDS:
            return False
    except OSError:
        pass
    before = read(data_dir)
    # The date of the file says when to ask again: in an hour, until a download has worked and was saved. It is written
    # anew, because only its owner can set the date, and with separate containers that may be another user.
    try:
        with open(path, encoding="utf-8") as file:
            kept = file.read(MAX_BYTES)
    except (OSError, ValueError):
        kept = ""
    write_text(path, kept)
    os.utime(path, (now, now - MAX_AGE_SECONDS + RETRY_SECONDS))
    try:
        answer = web.request("GET", URL, seconds=REQUEST_SECONDS, max_bytes=MAX_BYTES,
                             headers={"User-Agent": "Twitcharr"}, allow_redirects=True)
        if answer.status_code == 404:  # none is published, which is no failure
            return False
        if answer.status_code != 200:
            raise ValueError(f"HTTP {answer.status_code}")
        text = answer.content.decode("utf-8")
        parse(text)
    except (requests.RequestException, ValueError) as exc:
        logger.info("Could not download the list of player types: %s", exc)
        return None
    write_text(path, text)
    os.utime(path, (now, now))
    return read(data_dir) != before
