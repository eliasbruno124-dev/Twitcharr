"""Which player a session at Twitch claims to be.

Twitch puts ads into the sessions of some players and not into those of others, and that changes from time to time. So
the list can be renewed without a new version of the plugin: once a day Twitcharr reads `player-types.json` from its
repository. It holds nothing but names. Without a usable file the list below applies.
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


def parse(text: str) -> PlayerTypes:
    """Reads the file, or raises ValueError. "embed" is short for "embed/web"."""
    try:
        stored = json.loads(text)
    except RecursionError:
        raise ValueError("not a list of player types") from None
    if not isinstance(stored, dict) or stored.get("version") != 1:
        raise ValueError("not a list of player types")
    return PlayerTypes(_kinds(stored.get("stream")), _kinds(stored.get("against_ads")), _kinds([stored.get("proxy")])[0])


def _kinds(entries: object) -> tuple[Kind, ...]:
    if not isinstance(entries, list) or not 0 < len(entries) <= MAX_ENTRIES:
        raise ValueError("a list of player types is missing")
    found = [_ENTRY.fullmatch(entry) if isinstance(entry, str) else None for entry in entries]
    if None in found:
        raise ValueError("this is no player type")
    return tuple((match[1], match[2] or "web") for match in found)


def read(data_dir: str) -> PlayerTypes:
    """The newest list there is. Never raises."""
    try:
        with open(os.path.join(data_dir, FILENAME), encoding="utf-8") as file:
            return parse(file.read(MAX_BYTES))
    except (OSError, ValueError):
        return PlayerTypes()


def refresh(data_dir: str, now: float | None = None, *, force: bool = False) -> bool:
    """Download the list when a day has passed, or at once with `force`. True = it has changed."""
    import requests

    from . import web

    path, now = os.path.join(data_dir, FILENAME), time.time() if now is None else now
    try:
        if not force and 0 <= now - os.path.getmtime(path) < MAX_AGE_SECONDS:
            return False
    except OSError:
        pass
    before = read(data_dir)
    try:
        answer = web.request("GET", URL, seconds=REQUEST_SECONDS, max_bytes=MAX_BYTES,
                             headers={"User-Agent": "Twitcharr"}, allow_redirects=True)
        if answer.status_code != 200:
            raise ValueError(f"HTTP {answer.status_code}")
        text = answer.content.decode("utf-8")
        parse(text)
    except (requests.RequestException, ValueError) as exc:
        logger.info("Could not download the list of player types: %s", exc)
        with open(path, "a", encoding="utf-8"):  # its date says when to try again
            pass
        os.utime(path, (now, now - MAX_AGE_SECONDS + RETRY_SECONDS))
        return False
    temporary = f"{path}.{os.getpid()}.tmp"
    with open(temporary, "w", encoding="utf-8") as file:
        file.write(text)
    os.replace(temporary, path)
    os.utime(path, (now, now))
    return read(data_dir) != before
