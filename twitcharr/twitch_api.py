"""No-login Twitch metadata client for the Twitcharr plugin.

Uses the public Twitch web GraphQL endpoint (the same one Streamlink's Twitch
plugin uses for anonymous metadata lookups). No own Client ID, no OAuth.

  * `TwitchClient` - channel metadata for the EPG builder, and the channels
    that discovery rules such as `game:Just Chatting:10` or `top:de:25` find.
  * `parse_login_list(text)` - names, addresses and rules mixed in one textarea.
  * `resolve_logins(client, items)` - the parsed items as one list of logins.

Twitch reports most of its errors with HTTP 200. What it did not answer is
listed in `failed_logins` and `failed_rules`; it never looks like "offline",
"does not exist" or "nothing found", because channels are deleted for that.
"""

from __future__ import annotations

import logging
import random
import re
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import requests

from . import web
from .text_clean import clean_text

logger = logging.getLogger(__name__)

GQL_URL = "https://gql.twitch.tv/gql"
PUBLIC_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
# Twitch's anonymous GraphQL endpoint can silently truncate larger batched
# channel lookups. Ten keeps configured lineups complete without extra auth.
GQL_BATCH = 10
# Seconds for one attempt. An answer usually takes 0.5 to 1 s, 4.5 s at worst.
DEFAULT_TIMEOUT = 8
# Seconds for all requests of one call together, with retries: the live check waits for them.
TOTAL_SECONDS = 20
ATTEMPTS = 3
PARALLEL = 4
MAX_ANSWER_BYTES = 4_000_000
BOX_ART_SIZE_RE = re.compile(r"-\d+x\d+(?=\.[a-zA-Z0-9]+(?:\?|$))")

CHANNEL_QUERY = """
query Twitcharr($login: String!) {
  user(login: $login) {
    id
    login
    displayName
    description
    profileImageURL(width: 300)
    offlineImageURL
    stream {
      id
      title
      createdAt
      viewersCount
      game {
        id
        name
        boxArtURL(width: 272, height: 380)
      }
    }
  }
}
"""

GAME_STREAMS_QUERY = """
query TwitcharrGameStreams($name: String!, $limit: Int!) {
  game(name: $name) {
    streams(first: $limit, options: {sort: VIEWER_COUNT}) {
      edges {
        node {
          broadcaster { login }
          viewersCount
          title
        }
      }
    }
  }
}
"""

TOP_STREAMS_QUERY = """
query TwitcharrTopStreams($limit: Int!, $languages: [Language!]) {
  streams(first: $limit, options: {sort: VIEWER_COUNT, languages: $languages}) {
    edges {
      node {
        broadcaster { login }
        viewersCount
        title
      }
    }
  }
}
"""

SEARCH_CHANNELS_QUERY = """
query TwitcharrSearchChannels($query: String!, $limit: Int!) {
  searchUsers(userQuery: $query, first: $limit) {
    edges {
      node { login }
    }
  }
}
"""


@dataclass
class TwitchUser:
    id: str
    login: str
    display_name: str
    description: str = ""
    profile_image_url: str = ""
    # The streamer's own 16:9 "channel is offline" picture, if they set one.
    offline_image_url: str = ""


@dataclass
class TwitchStream:
    user_id: str
    title: str = ""
    game_id: str = ""
    game_name: str = ""
    started_at: str = ""
    viewer_count: int = 0


@dataclass
class TwitchGame:
    id: str
    name: str
    box_art_url: str = ""


class _NoAnswer(Exception):
    """Twitch answered the request, but not this question."""


class _Throttled(RuntimeError):
    """Twitch asks for fewer requests."""


class TwitchClient:
    """What Twitch says right now. One client per check: everything is asked once and then remembered."""

    def __init__(self):
        self._sessions = web.SessionPool()
        self._users: dict[str, TwitchUser] = {}
        self._streams: dict[str, TwitchStream] = {}
        self._games: dict[str, TwitchGame] = {}
        self._asked: set[str] = set()
        self._unreached: set[str] = set()
        self._outage: Exception | None = None
        # Logins without a valid answer. Their last known state is still the best there is.
        self.failed_logins: set[str] = set()
        # Logins Twitch explicitly says do not exist (also while a channel is suspended).
        self.missing_logins: set[str] = set()
        # login -> fields of its TwitchUser and TwitchStream that Twitch could not look up this time.
        self.gaps: dict[str, set[str]] = {}
        # Discovery rules by `rule_key`: no valid answer; the category does not exist; what the rule found.
        self.failed_rules: set[str] = set()
        self.missing_rules: set[str] = set()
        self.rule_logins: dict[str, list[str]] = {}

    def _headers(self) -> dict:
        return {
            "Client-ID": PUBLIC_CLIENT_ID,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 Twitcharr",
        }

    # ------------------------------------------------------------------ requests
    def _post_gql(self, payload: dict | list[dict], *, session: requests.Session | None = None,
                  deadline: float | None = None) -> list:
        """The answers to one request. Raises RuntimeError if Twitch gives none."""
        if deadline is None:
            deadline = time.monotonic() + TOTAL_SECONDS
        problem = RuntimeError("Twitch request failed: no time left")
        for attempt in range(ATTEMPTS):
            seconds = min(DEFAULT_TIMEOUT, deadline - time.monotonic())
            if seconds <= 0:
                break
            # Timeouts, DNS hiccups and server errors are usually gone a second later.
            wait = 1.0 * (attempt + 1)
            try:
                resp = web.request("POST", GQL_URL, seconds=seconds, max_bytes=MAX_ANSWER_BYTES, session=session,
                                   headers=self._headers(), json=[payload] if isinstance(payload, dict) else payload)
            except requests.RequestException as exc:
                problem = RuntimeError(f"Twitch request failed: {web.reason(exc)}")
            else:
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError:
                        data = None
                    if isinstance(data, dict):
                        data = [data]
                    if isinstance(data, list):
                        return data
                    problem = RuntimeError("Twitch request failed: unreadable answer")
                elif resp.status_code == 429:
                    problem = _Throttled("Twitch request failed: too many requests (429)")
                    asked = resp.headers.get("Retry-After", "")
                    wait = float(asked[:6]) if asked.isdecimal() else 2 * wait
                elif resp.status_code < 500:
                    raise RuntimeError(f"Twitch request failed ({resp.status_code}): {clean_text(resp.text, 200)}")
                else:
                    problem = RuntimeError(f"Twitch request failed ({resp.status_code})")
            if attempt == ATTEMPTS - 1 or time.monotonic() + wait >= deadline:
                break
            logger.info("%s, trying again", problem)
            time.sleep(wait)
        raise problem

    def _ask(self, payloads: list[list[dict]], deadline: float) -> list[list | Exception]:
        """Send several requests, a few at a time. For each one its answers, or why there are none."""
        results: list[Any] = [None] * len(payloads)
        answered: list[int] = []
        failed: list[int] = []
        stop: list[Exception] = []

        def send(index: int) -> None:
            if stop:
                results[index] = stop[0]
                return
            try:
                with self._sessions.session() as session:
                    results[index] = self._post_gql(payloads[index], session=session, deadline=deadline)
                answered.append(index)
            except Exception as exc:  # noqa: BLE001 - handed to the caller, the other requests go on
                results[index] = exc
                failed.append(index)
                if isinstance(exc, _Throttled) or (len(failed) >= PARALLEL and not answered):
                    stop.append(exc)

        # Start anywhere: when time or Twitch's patience runs out, it must not hit the same channels in every check.
        first = random.randrange(len(payloads))
        order = [*range(first, len(payloads)), *range(first)]
        if len(payloads) == 1:
            send(0)
        else:
            with ThreadPoolExecutor(max_workers=min(PARALLEL, len(payloads))) as pool:
                list(pool.map(send, order))
        return results

    # ------------------------------------------------------------------ users
    def _fetch_channels(self, logins: Sequence[str]) -> None:
        wanted = list(dict.fromkeys(login.strip().lower() for login in logins if login and login.strip()))
        todo = [login for login in wanted if login not in self._asked]
        self._asked.update(todo)
        deadline = time.monotonic() + TOTAL_SECONDS
        unclear = self._ask_channels(todo, deadline)
        if unclear and not self._unreached:
            # Skipped by Twitch, or an error for this one channel: most of these are gone a moment later.
            unclear = self._ask_channels(list(unclear), deadline, details=False)
        for login, why in unclear.items():
            self.failed_logins.add(login)
            warn_rarely(f"failed:{login}", 3600, "No valid Twitch answer for %s: %s", login, why)
        self.failed_logins |= self._unreached
        if self._outage and wanted and self._unreached.issuperset(wanted):
            raise self._outage

    def _ask_channels(self, logins: list[str], deadline: float, *, details: bool = True) -> dict[str, str]:
        """Look up `logins`. Returns those Twitch answered, but not validly, with the reason.

        Without `details` an answer also counts when Twitch could not look up the category or a picture.
        """
        if not logins:
            return {}
        batches = list(_chunks(logins, GQL_BATCH))
        answers = self._ask([
            [{"operationName": "Twitcharr", "variables": {"login": login}, "query": CHANNEL_QUERY} for login in batch]
            for batch in batches
        ], deadline)
        unclear: dict[str, str] = {}
        for batch, answer in zip(batches, answers, strict=True):
            if isinstance(answer, Exception):
                self._unreached.update(batch)
                self._outage = answer
                continue
            for index, login in enumerate(batch):
                try:
                    self._read_channel(login, answer[index] if index < len(answer) else None, details)
                except _NoAnswer as exc:
                    unclear[login] = str(exc)
        return unclear

    def _read_channel(self, login: str, item: Any, details: bool) -> None:
        lost: set[str] = set()
        if not details:
            item, lost = _without_detail_errors(item)
        data = _answer_data(item)
        user = data.get("user")
        if user is None and "user" in data:
            self.missing_logins.add(login)
            warn_rarely(f"missing:{login}", 24 * 3600, "Twitch channel not found: %s", login)
            return
        if not isinstance(user, dict) or not isinstance(user.get("stream"), (dict, type(None))) or "stream" not in user:
            raise _NoAnswer("incomplete answer")

        twitch_user = TwitchUser(
            id=_text(user.get("id")),
            login=login,
            display_name=_text(user.get("displayName"), 255) or login,
            description=_text(user.get("description"), 1000),
            profile_image_url=_text(user.get("profileImageURL")),
            offline_image_url=_text(user.get("offlineImageURL")),
        )
        self._users[login] = twitch_user

        stream = user["stream"]
        if stream:
            game = stream.get("game")
            if not isinstance(game, dict):
                game = {}
            game_id = _text(game.get("id"))
            game_name = _text(game.get("name"), 255)
            if game_id:
                self._games[game_id] = TwitchGame(id=game_id, name=game_name, box_art_url=_text(game.get("boxArtURL")))
            viewers = stream.get("viewersCount")
            self._streams[login] = TwitchStream(
                user_id=twitch_user.id,
                title=_text(stream.get("title"), 255),
                game_id=game_id,
                game_name=game_name,
                started_at=_text(stream.get("createdAt")),
                viewer_count=viewers if isinstance(viewers, int) else 0,
            )
            if game_id and game_name:
                lost.discard("game")
        if lost:
            self.gaps[login] = {name for detail in lost for name in _DETAILS[detail]}

    def get_users(self, logins: Sequence[str]) -> dict[str, TwitchUser]:
        """The channels Twitch knows. Raises only if Twitch answered for none of `logins`."""
        self._fetch_channels(logins)
        return {login: self._users[login] for login in _lower_existing(logins, self._users)}

    def get_streams(self, user_logins: Sequence[str]) -> dict[str, TwitchStream]:
        """The running streams. Raises only if Twitch answered for none of `user_logins`."""
        self._fetch_channels(user_logins)
        return {login: self._streams[login] for login in _lower_existing(user_logins, self._streams)}

    def get_games(self, ids: Iterable[str]) -> dict[str, TwitchGame]:
        return {str(gid): self._games[str(gid)] for gid in ids if str(gid) in self._games}

    # ------------------------------------------------------------------ discovery
    def find_channels(self, items: Iterable[dict]) -> None:
        """Ask all discovery rules in `items` at once. Fills `rule_logins`, `failed_rules` and `missing_rules`."""
        rules = {rule_key(item): item for item in items if item["type"] != "login"}
        rules = {key: item for key, item in rules.items() if key not in self.failed_rules | self.rule_logins.keys()}
        deadline, most = time.monotonic() + TOTAL_SECONDS, dict(_HIGHEST)
        while rules:
            requests = [_rule_request(item, most[item["type"]]) for item in rules.values()]
            answers = self._ask([[request] for request in requests], deadline)
            once_more = {}
            for (key, item), request, answer in zip(rules.items(), requests, answers, strict=True):
                try:
                    if isinstance(answer, Exception):
                        raise _NoAnswer(answer)
                    self.rule_logins[key] = self._read_rule(item, _answer_data(answer[0] if answer else None))
                except _NoAnswer as exc:
                    fewer = _TOO_MANY.search(str(exc))
                    if fewer and 0 < int(fewer[1]) < request["variables"]["limit"]:
                        most[item["type"]] = min(int(fewer[1]), most[item["type"]])
                        once_more[key] = item
                        warn_rarely(f"fewer:{item['type']}", 24 * 3600, "Twitch names at most %s channels for a %s: rule now",
                                    fewer[1], item["type"])
                        continue
                    self.failed_rules.add(key)
                    warn_rarely(f"failed:{key}", 3600, "No valid Twitch answer for %s: %s", key, exc)
            rules = once_more

    def _read_rule(self, item: dict, data: dict) -> list[str]:
        if item["type"] == "game" and "game" in data and data["game"] is None:
            self._note_missing(item, "category")
            return []
        found: Any = data
        path = {"game": ("game", "streams"), "top": ("streams",), "search": ("searchUsers",)}
        for name in path[item["type"]]:
            found = found.get(name) if isinstance(found, dict) else None
        edges = found.get("edges") if isinstance(found, dict) else None
        if not isinstance(edges, list):
            raise _NoAnswer("incomplete answer")
        logins: list[str] = []
        for edge in edges:
            channel = edge.get("node") if isinstance(edge, dict) else None
            if item["type"] != "search":
                channel = channel.get("broadcaster") if isinstance(channel, dict) else None
            login = _login(_text(channel.get("login"))) if isinstance(channel, dict) else ""
            if login and login not in logins:
                logins.append(login)
        if edges and not logins:
            raise _NoAnswer("no channel in the answer")
        if item["type"] == "search" and not logins:
            self._note_missing(item, "channel")
        return logins

    def _note_missing(self, item: dict, what: str) -> None:
        """Twitch knows nothing by this name, so it is probably mistyped."""
        self.missing_rules.add(rule_key(item))
        warn_rarely(f"missing:{rule_key(item)}", 24 * 3600, "Twitch %s not found: %s", what, item["value"])

    def top_streams(self, limit: int) -> list[str]:
        """The channels with the most viewers on Twitch."""
        item = {"type": "top", "languages": [], "limit": limit}
        self.find_channels([item])
        return list(self.rule_logins.get(rule_key(item), []))


# What an answer about a channel is still good without, and the fields it fills.
_DETAILS = {
    "description": ("description",),
    "profileImageURL": ("profile_image_url",),
    "offlineImageURL": ("offline_image_url",),
    "viewersCount": ("viewer_count",),
    "game": ("game_id", "game_name"),
}


def _without_detail_errors(item: Any) -> tuple[Any, set[str]]:
    """The answer about a channel without the errors that only leave a gap in its details, and those details."""
    if not isinstance(item, dict) or not isinstance(item.get("errors"), list):
        return item, set()
    errors, lost = [], set()
    for error in item["errors"]:
        detail = _lost_detail(error, item.get("data"))
        if detail:
            lost.add(detail)
        else:
            errors.append(error)
    return {**item, "errors": errors}, lost


def _lost_detail(error: Any, data: Any) -> str:
    """The detail that is missing because of this error. "" = there is more missing.

    GraphQL may leave out everything around a field it could not look up: then "stream" is null, but not offline.
    """
    path = error.get("path") if isinstance(error, dict) else None
    if not isinstance(path, list) or path[:1] != ["user"]:
        return ""
    for step in map(str, path):
        if not isinstance(data, dict):
            return ""
        if step in _DETAILS:
            return step
        data = data.get(step)
    return ""


def _answer_data(item: Any) -> dict:
    """The `data` of one GraphQL answer."""
    if not isinstance(item, dict):
        raise _NoAnswer("no answer")
    errors = item.get("errors")
    if errors:
        first = errors[0] if isinstance(errors, list) else errors
        raise _NoAnswer(clean_text(first.get("message") if isinstance(first, dict) else first, 200))
    if not isinstance(item.get("data"), dict):
        raise _NoAnswer("answer without data")
    return item["data"]


def _text(value: Any, limit: int = 0) -> str:
    return clean_text(value, limit) if isinstance(value, (str, int)) else ""


_warned: dict[str, float] = {}


def warn_rarely(key: str, every: float, text: str, *args: Any, exc_info: bool = False) -> None:
    """Log once per `every` seconds: the same wrong name comes back with every check, 2880 times a day."""
    now = time.time()
    if 0 <= now - _warned.get(key, 0) < every:
        return
    if len(_warned) > 2000:
        _warned.clear()
    _warned[key] = now
    logger.warning(text, *args, exc_info=exc_info)


# ---------------------------------------------------------------------------
# Free-text input parsing
# ---------------------------------------------------------------------------

class Ignored(str):
    """What is wrong with an entry that was left out: what the user meant by it is missing from the lineup."""


_LOGIN = re.compile(r"[a-z0-9_]{1,25}")
_RULE = re.compile(r"(game|search)\s*:\s*", re.IGNORECASE)
_TOP = re.compile(r"top(?=[\s:]|$)[\s:]*", re.IGNORECASE)
_LIST_LANGUAGE = re.compile(r"([a-z]{2}(?:[-_][a-z]{2})?)|([a-z_-]+)\s*:\s*\d+", re.IGNORECASE)
# The highest number of channels for each kind of rule. When Twitch allows fewer, as for `top` since December 2026 (30, it was
# 100), its answer names no channel but says how many it allows. Then find_channels asks once more.
_HIGHEST = {"game": 100, "top": 30, "search": 50}
_TOO_MANY = re.compile(r"value must be between 1 and (\d{1,4})\b")
# One step through a line: a closed (group), a "quoted text" at the start of an entry or after a colon, or a character.
_PIECE = re.compile(r'\([^()]*\)|(?<![^\s,;:])"[^"]*"|.', re.DOTALL)
# Trailing "(profile1, profile2)" assigns the channels of an entry to those Dispatcharr channel profiles.
_PROFILES = re.compile(r"(?P<base>.*?\S)\((?P<profiles>[^()]*)\)", re.DOTALL)
# Characters that come along when text is copied from a web page or a chat; nobody can see them.
_INVISIBLE = dict.fromkeys([0xAD, *range(0x200B, 0x2010), *range(0x202A, 0x202F), *range(0x2060, 0x2065), 0xFEFF])
_BULLET = re.compile(r"(?:[-*\u2022\u00b7\u2013]|\d{1,3}[.)])\s+")
_QUOTES = "\"'`\u201c\u201d\u201e\u201a\u2018\u2019\u00ab\u00bb"
_REMARK = re.compile(r"\s+[-\u2013\u2014]\s+")
# "user:password@" in front of a host, and words that announce a secret.
_ADDRESS_LOGIN = re.compile(r"(?<=//)[^/\s]*@|(?<!\S)[^\s/@:(]+:[^\s/]+@(?=[\w-]+[.:]\w)")
_SECRET = re.compile(
    r"\b(\w*?(?:oauth|bearer|client[\s_-]?(?:id|secret)|api[\s_-]?key|passwor[dt]|token))\b\W*\S+", re.IGNORECASE)

# Category names with a comma or semicolon that nobody should have to put in quotes.
_TITLES = ("papers, please", "pools, hot tubs, and beaches", "yes, your grace", "cook, serve, delicious!",
           "lights, camera, party!", "steins;gate")

# First parts of twitch.tv addresses that lead to a page, never to a channel, and those followed by the channel.
_TWITCH_PAGES = frozenset((
    "bits", "directory", "downloads", "drops", "friends", "inventory", "jobs", "login", "messages", "payments",
    "prime", "products", "redeem", "search", "settings", "signup", "store", "subscriptions", "team", "turbo",
    "videos", "wallet",
))
_BEFORE_LOGIN = frozenset(("embed", "moderator", "popout", "u", "user"))
_CHANNEL_PAGES = frozenset((
    "about", "chat", "clip", "clips", "collections", "events", "followers", "following", "home", "schedule", "squad",
    "video", "videos",
))

# The languages Twitch sorts streams by (each asked in December 2026). An unknown one makes Twitch reject the whole
# question, also pt-br, en-gb, es-mx and zh-tw: such streams are listed under pt, en, es and zh.
_LANGUAGES = frozenset((
    "ar", "asl", "bg", "ca", "cs", "da", "de", "el", "en", "es", "fi", "fr", "hi", "hu", "id", "it", "ja", "ko", "ms",
    "nl", "no", "other", "pl", "pt", "ro", "ru", "sk", "sv", "th", "tl", "tr", "uk", "vi", "zh", "zh-hk",
))
_LANGUAGE_NAMES = {
    "br": "pt", "chinese": "zh", "cn": "zh", "cz": "cs", "deutsch": "de", "dk": "da", "dutch": "nl", "english": "en",
    "french": "fr", "gb": "en", "german": "de", "gr": "el", "italian": "it", "japanese": "ja", "jp": "ja",
    "korean": "ko", "kr": "ko", "polish": "pl", "portuguese": "pt", "russian": "ru", "se": "sv", "spanish": "es",
    "turkish": "tr", "ua": "uk", "us": "en",
}


def _chunks(seq: Sequence[str], size: int):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _lower_existing(logins: Iterable[str], values: dict) -> list[str]:
    return [login.strip().lower() for login in logins if login and login.strip().lower() in values]


def rule_key(item: dict) -> str:
    """One text per discovery rule, for example "top:de:25" or "game:just chatting:10"."""
    if item["type"] == "login":
        return item["value"]
    if item["type"] == "top":
        subject = ",".join(sorted(item.get("languages") or ()))
    else:
        subject = str(item["value"]).lower()
    return ":".join(part for part in (item["type"], subject, str(item["limit"])) if part)


def _rule_request(item: dict, most: int) -> dict:
    limit = max(1, min(most, int(item["limit"])))
    if item["type"] == "game":
        return {"operationName": "TwitcharrGameStreams", "query": GAME_STREAMS_QUERY,
                "variables": {"name": item["value"], "limit": limit}}
    if item["type"] == "search":
        return {"operationName": "TwitcharrSearchChannels", "query": SEARCH_CHANNELS_QUERY,
                "variables": {"query": item["value"], "limit": limit}}
    # Twitch writes zh-hk as ZH_HK.
    languages = [code.replace("-", "_").upper() for code in item.get("languages") or ()]
    return {"operationName": "TwitcharrTopStreams", "query": TOP_STREAMS_QUERY,
            "variables": {"limit": limit, "languages": languages or None}}


def parse_login_list(raw: str, problems: list[str] | None = None) -> list[dict]:
    """Parse the textarea content into a list of resolution items.

    Returns a list of dicts. Each dict is one of:
        {"type": "login", "value": "<login>"}
        {"type": "game",  "value": "<category name>", "limit": int}
        {"type": "top",   "languages": ["de"], "limit": int}
        {"type": "search","value": "<free text>", "limit": int}

    Any item may additionally carry {"profiles": ["profile1", ...]} when the
    entry ends in a parenthesized profile list.

    `problems` gets one sentence for everything that was ignored (as `Ignored`)
    or changed.

    Entries are separated by new lines, commas or semicolons. "#" starts a
    comment, up to the end of the line:
        gronkh, papaplatte(family), knossi   # favourites

    A channel can be a name, @name or the address of any of its pages. Several
    names may also be separated by spaces.

    Rules (case-insensitive on the prefix):
        game:Just Chatting           -> top 10 streams in that category
        game:Just Chatting:25        -> top 25
        game:"Papers, Please":25     -> quotes keep a comma in the name
        top                          -> 10 globally
        top:25                       -> 25 globally
        top:de:25                    -> top 25 German
        search:gronkh                -> first 10 channels with a name like that
        search:gronkh:5              -> first 5

    Channel-profile suffix (after `game:` and `search:` names without a space
    before the parenthesis, so "game:Tomb Raider (2013)" survives):
        gronkh(family)               -> add channel to profile "family"
        top:de:25(Livestreams, TV)   -> add all 25 to both profiles
    """
    found: list[str] = []
    items: list[dict] = []
    for line in str(raw or "").translate(_INVISIBLE).splitlines():
        for entry, after_title in _join_entries(_split_line(line)):
            items.extend(_parse_entry(entry, after_title, found.append))
    if problems is not None:
        problems.extend(dict.fromkeys(found))
    return _dedup_items(items)


def _split_line(line: str) -> list[tuple[str, str]]:
    """The entries of a line, each with the separator in front of it."""
    line = line.strip()
    if line.startswith("//") and "twitch.tv" not in line.lower():
        return []  # a comment too
    parts = [("", "")]
    for piece in _PIECE.finditer(line):
        separator, text = parts[-1]
        rule = _RULE.match(text.lstrip())
        char = piece.group()
        if char == "#" and not (rule and (rule.end() == len(text.lstrip()) or not text[-1].isspace())):
            break  # but not in game:#Breakforcist or game:C#
        # 40,000 is a number, not the end of a name.
        in_number = rule and text[-1:].isdigit() and re.match(r",\d{3}(?!\d)", line[piece.start():])
        if char in {",", ";"} and not in_number:
            parts.append((char, ""))
        else:
            parts[-1] = (separator, text + char)
    return [(separator, text.strip()) for separator, text in parts if text.strip()]


def _join_entries(parts: list[tuple[str, str]]) -> list[tuple[str, bool]]:
    """Put back together what belongs to one rule although it contains a separator.

    The second value is true for entries behind a category name that may not have ended there."""
    entries: list[tuple[str, bool]] = []
    index = 0
    after_title = False
    while index < len(parts):
        entry = parts[index][1]
        rule = _RULE.match(entry)
        count = _parts_of_title(parts[index:]) if rule else _parts_of_top(parts[index:])
        for separator, text in parts[index + 1:index + count]:
            entry += f"{separator} {text}" if separator == "," else separator + text
        entries.append((entry, after_title and not rule))
        if rule:
            after_title = rule.group(1).lower() == "game" and count == 1 and not _title_is_complete(entry)
        index += count
    return entries


def _title_is_complete(entry: str) -> bool:
    """The name is in quotes or has its number: nothing behind it can belong to it."""
    return entry[_RULE.match(entry).end():][:1] == '"' or bool(re.search(r":\s*\d+$", _split_profiles(entry)[0]))


def _parts_of_title(parts: list[tuple[str, str]]) -> int:
    """How many parts `game:` or `search:` takes: "game:Papers, Please" and "game:Name, with comma:5" are one rule."""
    entry = parts[0][1]
    if _title_is_complete(entry):
        return 1
    joined = entry[_RULE.match(entry).end():].lower()
    for count, (separator, text) in enumerate(parts[1:], start=2):
        joined += f"{separator} {text.lower()}" if separator == "," else separator + text.lower()
        if any(joined.startswith(title) and not joined[len(title):][:1].isalnum() for title in _TITLES):
            return count
    for count, (separator, text) in enumerate(parts[1:], start=2):
        if separator != "," or _RULE.match(text) or _TOP.match(text):
            break
        if re.search(r"[^\s:]\s*:\s*\d+$", _split_profiles(text)[0]):
            return count
    return 1


def _parts_of_top(parts: list[tuple[str, str]]) -> int:
    """How many parts `top:` takes: "top:de, en, fr:25" is one rule, "top:de, xqc" is a rule and a channel."""
    count = 1
    if not re.match(r"top\s*:", parts[0][1], re.IGNORECASE):
        return count
    while not re.search(r":\s*\d+\s*$|\)$", parts[count - 1][1]) and count < len(parts):
        separator, text = parts[count]
        # With a number, it can only belong to the rule. Without one, a longer word is a channel ("asl", "other").
        code = _LIST_LANGUAGE.fullmatch(_split_profiles(text)[0])
        if separator != "," or not code or (code.group(1) and not _language(code.group(1))):
            break
        count += 1
    return count


def _parse_entry(entry: str, after_title: bool, report: Callable[[str], None]) -> list[dict]:
    text = _BULLET.sub("", entry, count=1) if _BULLET.match(entry) else entry
    if text[:1] in _QUOTES and text[-1:] in _QUOTES:
        text = text.strip(_QUOTES).strip()
    if ")" not in text[max(0, text.rfind("(")):] and "(" in text:
        report(f'"{_shown(text)}": the closing parenthesis is missing.')
        text += ")"
    if _RULE.match(text):
        return _parse_title_rule(text, report)
    rule = _parse_top_rule(text, report)
    if rule is not None:
        return rule
    words = _split_profiles(re.sub(r"\s+\(", "(", text))[0].split()
    if after_title and len(words) > 1 and not re.search(r"[@/]|twitch\.tv", text, re.IGNORECASE):
        # "game:Zero Escape: Nine Hours, Nine Persons" is hardly meant to add the channels "nine" and "persons".
        report(Ignored(
            f'"{_shown(text)}" was ignored. A category name with a comma needs quotes: game:"Papers, Please".'))
        return []
    return _parse_channels(text, report)


def _split_profiles(text: str) -> tuple[str, list[str]]:
    """Split `name(profile1, profile2)` into ("name", ["profile1", "profile2"])."""
    match = _PROFILES.fullmatch(text.strip())
    if not match:
        return text.strip(), []
    return match.group("base").strip(), [p.strip() for p in match.group("profiles").split(",") if p.strip()]


def _with_profiles(item: dict, profiles: list[str]) -> dict:
    if profiles:
        item["profiles"] = profiles
    return item


def _limit(text: str, kind: str, entry: str, report: Callable[[str], None]) -> int:
    limit = max(1, min(_HIGHEST[kind], int(text[:9])))
    if limit != int(text[:9]):
        report(f'"{_shown(entry)}": the number must be between 1 and {_HIGHEST[kind]}, {limit} is used.')
    return limit


def _parse_title_rule(text: str, report: Callable[[str], None]) -> list[dict]:
    prefix = _RULE.match(text)
    kind = prefix.group(1).lower()
    # After the number, a space before the parenthesis cannot belong to the name.
    base, profiles = _split_profiles(re.sub(r"(:\s*\d+)\s+\(", r"\1(", text[prefix.end():]))
    name, limit = base, 10
    number = re.fullmatch(r"(.*?)\s*:\s*(\d+)", base, re.DOTALL)
    if number:
        name, limit = number.group(1), _limit(number.group(2), kind, text, report)
    if len(name) > 1 and name[0] == name[-1] == '"':
        name = name[1:-1].strip()
    if not name:
        report(Ignored(f'"{_shown(text)}": the {"category name" if kind == "game" else "search text"} is missing.'))
        return []
    return [_with_profiles({"type": kind, "value": name, "limit": limit}, profiles)]


def _language(code: str) -> str:
    """Twitch's own code for `code` ("pt-BR" -> "pt", "german" -> "de"), "" if it has none."""
    code = code.lower().replace("_", "-")
    known = (code, _LANGUAGE_NAMES.get(code, ""), code.split("-")[0])
    return next((language for language in known if language in _LANGUAGES), "")


def _parse_top_rule(text: str, report: Callable[[str], None]) -> list[dict] | None:
    """The rule, [] if nothing of it can be used, None if `text` is something else."""
    base, profiles = _split_profiles(re.sub(r"\s+\(", "(", text))
    prefix = _TOP.match(base)
    if not prefix:
        return None
    languages: list[str] = []
    unknown: list[str] = []
    limit = 10
    for part in re.split(r"[:,\s]+", base[prefix.end():]):
        if part.isdecimal():
            limit = _limit(part, "top", text, report)
        elif language := _language(part):
            languages.append(language)
        elif part:
            unknown.append(part)
    if unknown and ":" not in prefix.group():
        return None
    if unknown:
        names = _shown(", ".join(unknown))
        report(Ignored(f'"{_shown(text)}": Twitch has no language "{names}". Use codes such as de, en or fr.'))
        if not languages:
            return []
    return [_with_profiles({"type": "top", "languages": list(dict.fromkeys(languages)), "limit": limit}, profiles)]


def _login(text: str) -> str:
    """`text` as a Twitch login, "" if it cannot be one."""
    login = text.strip().lstrip("@").lower()
    return login if _LOGIN.fullmatch(login) and login.strip("_") and login not in _TWITCH_PAGES else ""


def _login_from_address(address: str) -> tuple[str, str]:
    """(login, "") for the address of any page of a channel, else ("", what is wrong with it)."""
    try:
        parts = urlsplit(address if "//" in address else f"//{address}")
        host = (parts.hostname or "").lower()
    except ValueError:
        return "", "is not a valid address"
    steps = [unquote(step).strip() for step in parts.path.split("/") if step.strip()]
    if "." not in host:  # an address without twitch.tv, such as "gronkh/videos" or "/gronkh"
        steps = [host, *steps] if host else steps
        if len(steps) > 1 and steps[1].lower() not in _CHANNEL_PAGES:
            return "", "is not a channel name"
    elif host != "twitch.tv" and not host.endswith(".twitch.tv"):
        return "", "is not a Twitch address"
    elif host == "clips.twitch.tv":
        return "", "is a clip, not a channel"
    elif parse_qs(parts.query).get("channel"):  # the embedded player
        steps = parse_qs(parts.query)["channel"]
    while steps and steps[0].lower() in _BEFORE_LOGIN:
        steps.pop(0)
    if steps and steps[0].lower() == "directory":
        return "", "is a category page; use game: and the name of the category"
    if not steps or steps[0].lower() in _TWITCH_PAGES:
        return "", "is a Twitch page, not a channel"
    return (_login(steps[0]), "") if _login(steps[0]) else ("", "is not a channel address")


def _shown(text: str) -> str:
    """User input for a message: short, and without what can be secret, such as address parameters or a token."""
    text = re.sub(r"(?<!\S)([^\s/]*/[^\s?#]*)[?#]\S*", r"\1", " ".join(text.split()))
    text = _SECRET.sub(r"\1 ...", _ADDRESS_LOGIN.sub("", text))
    # No name at Twitch is that long, but tokens are.
    return clean_text(re.sub(r"\w{26,}", lambda word: f"{word[0][:4]}...", text), 60)


def _parse_channels(text: str, report: Callable[[str], None]) -> list[dict]:
    """One or several channels, separated by spaces."""
    remark = _REMARK.split(text, maxsplit=1)
    if len(remark) > 1 and _parse_channels(remark[0], lambda _problem: None):
        report(f'"{_shown(text)}": everything after "{_shown(remark[0])}" was ignored.')
        text = remark[0]
    words = [""]
    for piece in _PIECE.finditer(re.sub(r"\s+\(", "(", text)):
        if piece.group().isspace() or piece.group() == "|":
            words.append("")
        else:
            words[-1] += piece.group()
    words = [word for word in words if word]

    found: list[tuple[dict, bool]] = []
    unclear = False
    for word in words:
        base, profiles = _split_profiles(word)
        base = base.strip(_QUOTES)
        is_address = "/" in base or "twitch.tv" in base.lower()
        login, problem = _login_from_address(base) if is_address else (_login(base), "")
        if problem:
            report(Ignored(f'"{_shown(base)}" {problem}.'))
        elif login and (is_address or len(words) == 1 or len(login) > 2):
            found.append((_with_profiles({"type": "login", "value": login}, profiles), is_address or base[:1] == "@"))
        else:
            unclear = True  # words of a sentence or a display name; none of them is meant as a channel
    items = [item for item, certain in found if certain or not unclear]
    if unclear and items:
        report(Ignored(f'"{_shown(text)}": only {", ".join(item["value"] for item in items)} was used.'))
    elif unclear:
        report(Ignored(f'"{_shown(text)}" is ' + (
            "a Twitch page, not a channel." if text.lower() in _TWITCH_PAGES else
            "not a channel name. Use the name from the address of the channel (a-z, 0-9 and _).")))
    return items


def _dedup_items(items: list[dict]) -> list[dict]:
    seen: dict[tuple[str, str], dict] = {}
    for item in items:
        existing = seen.setdefault((item["type"], rule_key(item)), item)
        if existing is item:
            continue
        # Same entry listed twice: keep one, union the profiles.
        for profile in item.get("profiles") or []:
            merged = existing.setdefault("profiles", [])
            if profile not in merged:
                merged.append(profile)
    return list(seen.values())


def resolve_logins(client: TwitchClient, items: list[dict]) -> tuple[list[str], dict[str, list[str]]]:
    """Turn parsed items (logins + discovery rules) into a flat unique login
    list plus a per-login channel-profile mapping from `(...)` suffixes.

    A rule Twitch gave no valid answer to adds nothing here and is listed in
    `client.failed_rules`."""
    client.find_channels(items)
    out: dict[str, None] = {}
    profiles_by_login: dict[str, list[str]] = {}
    for item in items:
        for login in [item["value"]] if item["type"] == "login" else client.rule_logins.get(rule_key(item), []):
            out.setdefault(login)
            for profile in item.get("profiles") or []:
                merged = profiles_by_login.setdefault(login, [])
                if profile not in merged:
                    merged.append(profile)
    return list(out), profiles_by_login


def render_box_art(url: str, width: int = 272, height: int = 380) -> str:
    if not url:
        return ""
    rendered = url.replace("{width}", str(width)).replace("{height}", str(height))
    return BOX_ART_SIZE_RE.sub(f"-{width}x{height}", rendered, count=1)
