"""Public Twitch stream schedules for the guide.

Twitch publishes every channel's stream schedule as an iCalendar file at
`https://api.twitch.tv/helix/schedule/icalendar?broadcaster_id=<id>`. That
endpoint is documented as needing no Client-ID and no authorization, so it
fits Twitcharr's anonymous-only rule.

The calendar holds single events and weekly series (RRULE) with cancelled
dates (EXDATE) and moved occurrences (RECURRENCE-ID). `parse_icalendar`
expands them into concrete occurrences inside a time window.

Schedules change rarely, so the raw calendar of each channel is cached on
disk and fetched again about once an hour. The occurrences are expanded from
the cached text on every guide build (`cached_schedules`), so the guide stays
right as time passes without asking Twitch again, and never waits for it:
`refresh_schedules` runs on its own, after the live check.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
import zlib
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import requests

from . import web
from .text_clean import clean_text

logger = logging.getLogger(__name__)

ICALENDAR_URL = "https://api.twitch.tv/helix/schedule/icalendar"
# A calendar is fetched again after 45 to 75 minutes. Every channel has its own
# time in that range: loaded together once, they do not expire together.
SCHEDULE_CACHE_SECONDS = 45 * 60
SCHEDULE_SPREAD_SECONDS = 30 * 60
SCHEDULE_RETRY_SECONDS = 10 * 60
# Channels of a discovery rule come and go; their calendars stay this long after the last download.
UNUSED_SECONDS = 3 * 60 * 60
SCHEDULE_HORIZON_DAYS = 7
REQUEST_TIMEOUT_SECONDS = 5
PARALLEL = 4
# For all downloads of one call together. Channels left over keep their cached
# calendar and are fetched by the next call.
FETCH_BUDGET_SECONDS = 8
FETCH_LIMIT = 40
MAX_CALENDAR_BYTES = 256 * 1024
MAX_RRULE_STEPS = 5000
CACHE_FILE_NAME = "schedule_cache.json"
# Entry of the cache file for the service as a whole; no channel can have this name.
SERVICE = "."

_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_DATETIME_RE = re.compile(r"^(\d{8})(?:T(\d{6}))?(Z)?$")


@dataclass(frozen=True)
class ScheduleSegment:
    start: datetime  # aware, UTC
    end: datetime  # aware, UTC
    title: str = ""
    category: str = ""
    # IANA zone the streamer planned in (the calendar's TZID), "" for UTC.
    time_zone: str = ""

    def as_dict(self) -> dict:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "title": self.title,
            "category": self.category,
            "time_zone": self.time_zone,
        }


# ---------------------------------------------------------------------------
# iCalendar parsing
# ---------------------------------------------------------------------------

def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in {" ", "\t"} and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def _split_property(line: str) -> tuple[str, dict[str, str], str]:
    in_quotes = False
    for index, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            head, value = line[:index], line[index + 1:]
            break
    else:
        return line.upper(), {}, ""
    parts = head.split(";")
    params: dict[str, str] = {}
    for part in parts[1:]:
        if "=" in part:
            key, val = part.split("=", 1)
            params[key.strip().upper()] = val.strip().strip('"')
    return parts[0].strip().upper(), params, value


def _unescape(value: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(value):
        ch = value[index]
        if ch == "\\" and index + 1 < len(value):
            nxt = value[index + 1]
            out.append("\n" if nxt in {"n", "N"} else nxt)
            index += 2
            continue
        out.append(ch)
        index += 1
    return "".join(out).strip()


def _zone(tzid: str | None):
    """Twitch writes TZIDs as '/Europe/Berlin'; unknown zones fall back to UTC."""
    if not tzid:
        return None
    name = tzid.strip().lstrip("/")
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        logger.debug("Unknown schedule time zone %r, using UTC", tzid)
        return UTC


def _parse_dt(value: str, tzid: str | None) -> tuple[datetime, object] | None:
    """Return (naive wall-clock time, zone). Zone None means UTC."""
    match = _DATETIME_RE.match((value or "").strip())
    if not match:
        return None
    day, clock, utc = match.groups()
    try:
        parsed = datetime.strptime(day + (clock or "000000"), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    if utc:
        return parsed, UTC
    return parsed, _zone(tzid) or UTC


def _to_utc(naive: datetime, zone) -> datetime:
    return naive.replace(tzinfo=zone).astimezone(UTC)


def _parse_rrule(value: str) -> dict:
    rule: dict[str, str] = {}
    for part in value.split(";"):
        if "=" in part:
            key, val = part.split("=", 1)
            rule[key.strip().upper()] = val.strip()
    return rule


def _rrule_occurrences(start: datetime, rule: dict, zone, limit: datetime) -> Iterable[datetime]:
    """Wall-clock starts of a DAILY/WEEKLY series, in order, up to `limit`.

    Other frequencies are not used by Twitch schedules; such an event counts
    as a single occurrence.
    """
    freq = rule.get("FREQ", "").upper()
    try:
        interval = max(1, int(rule.get("INTERVAL") or 1))
    except ValueError:
        interval = 1
    try:
        count = int(rule["COUNT"]) if rule.get("COUNT") else None
    except ValueError:
        count = None
    until = None
    if rule.get("UNTIL"):
        parsed = _parse_dt(rule["UNTIL"], None)
        if parsed:
            naive, until_zone = parsed
            if until_zone is UTC and rule["UNTIL"].endswith("Z"):
                # UNTIL in UTC: compare in the event's own zone.
                naive = naive.replace(tzinfo=UTC).astimezone(zone).replace(tzinfo=None)
            if len(rule["UNTIL"].strip()) == 8:
                naive = naive.replace(hour=23, minute=59, second=59)
            until = naive

    if freq == "WEEKLY":
        days = sorted({_WEEKDAYS[d.strip()[-2:].upper()] for d in (rule.get("BYDAY") or "").split(",")
                       if d.strip()[-2:].upper() in _WEEKDAYS}) or [start.weekday()]
        week_start = start - timedelta(days=start.weekday())
        step = timedelta(weeks=interval)
    elif freq == "DAILY":
        days = None
        week_start = start
        step = timedelta(days=interval)
    else:
        yield start
        return

    emitted = 0
    cursor = week_start
    for _ in range(MAX_RRULE_STEPS):
        candidates = [cursor + timedelta(days=d) for d in days] if days is not None else [cursor]
        for candidate in candidates:
            candidate = candidate.replace(hour=start.hour, minute=start.minute, second=start.second)
            if candidate < start:
                continue
            if until is not None and candidate > until:
                return
            if candidate > limit:
                return
            emitted += 1
            if count is not None and emitted > count:
                return
            yield candidate
        cursor += step


def parse_icalendar(text: str, *, window_start: datetime, window_end: datetime) -> list[ScheduleSegment]:
    """Concrete schedule occurrences overlapping [window_start, window_end)."""
    events: list[dict] = []
    current: dict | None = None
    for line in _unfold(text or ""):
        name, params, value = _split_property(line)
        if name == "BEGIN" and value.strip().upper() == "VEVENT":
            current = {"exdates": []}
            continue
        if name == "END" and value.strip().upper() == "VEVENT":
            if current is not None:
                events.append(current)
            current = None
            continue
        if current is None:
            continue
        if name in {"DTSTART", "DTEND", "RECURRENCE-ID"}:
            if params.get("VALUE", "").upper() == "DATE":
                current["all_day"] = True
                continue
            parsed = _parse_dt(value, params.get("TZID"))
            if parsed:
                current[name] = parsed
        elif name == "EXDATE":
            for item in value.split(","):
                parsed = _parse_dt(item, params.get("TZID"))
                if parsed:
                    current["exdates"].append(_to_utc(*parsed))
        elif name == "RRULE":
            current["RRULE"] = _parse_rrule(value)
        elif name == "SUMMARY":
            current["title"] = clean_text(_unescape(value), 255)
        elif name == "CATEGORIES":
            current["category"] = clean_text(_unescape(value.split(",")[0]), 255)
        elif name == "UID":
            current["uid"] = value.strip()
        elif name == "STATUS":
            current["status"] = value.strip().upper()

    # Moved or cancelled single occurrences of a series replace the original.
    overridden: set[tuple[str, datetime]] = set()
    for event in events:
        if event.get("RECURRENCE-ID") and event.get("uid"):
            overridden.add((event["uid"], _to_utc(*event["RECURRENCE-ID"])))

    segments: list[ScheduleSegment] = []
    for event in events:
        if event.get("all_day") or "DTSTART" not in event:
            continue
        if event.get("status") == "CANCELLED":
            continue
        start_naive, zone = event["DTSTART"]
        wall_duration = None
        if "DTEND" in event:
            end_naive, end_zone = event["DTEND"]
            duration = _to_utc(end_naive, end_zone) - _to_utc(start_naive, zone)
            if str(end_zone) == str(zone):
                wall_duration = end_naive - start_naive
        else:
            duration = timedelta(hours=1)
        if duration <= timedelta(0):
            continue
        exdates = set(event["exdates"])
        limit = window_end.astimezone(zone).replace(tzinfo=None) if zone else window_end.replace(tzinfo=None)
        if event.get("RRULE") and not event.get("RECURRENCE-ID"):
            starts = _rrule_occurrences(start_naive, event["RRULE"], zone, limit)
        else:
            starts = [start_naive]
        for occurrence in starts:
            start = _to_utc(occurrence, zone)
            if start in exdates or (event.get("uid"), start) in overridden and not event.get("RECURRENCE-ID"):
                continue
            # Wall-clock length stays the same across a DST change.
            end = _to_utc(occurrence + wall_duration, zone) if wall_duration else start + duration
            if end <= window_start or start >= window_end:
                continue
            segments.append(ScheduleSegment(
                start=start,
                end=end,
                title=event.get("title", ""),
                category=event.get("category", ""),
                time_zone=getattr(zone, "key", "") or "",
            ))
    segments.sort(key=lambda seg: (seg.start, seg.end))
    return segments


# ---------------------------------------------------------------------------
# Download + cache
# ---------------------------------------------------------------------------

def cache_path(data_dir: str) -> str:
    return os.path.join(data_dir, CACHE_FILE_NAME)


def _load_cache(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(path: str, data: dict) -> None:
    directory = os.path.dirname(path) or "."
    tmp = ""
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".schedule_cache.", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            # Dispatcharr's containers may read it as another user; mkstemp makes it private.
            os.fchmod(handle.fileno(), 0o644)
            json.dump(data, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        logger.warning("Could not write the Twitch schedule cache %s", path, exc_info=True)
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _entry(cache: dict, login: str) -> dict:
    item = cache.get(login)
    return item if isinstance(item, dict) else {}


def _stamp(item: dict, key: str) -> float:
    value = item.get(key)
    return float(value) if isinstance(value, (int, float)) else 0.0


def download_icalendar(broadcaster_id: str, *, session: requests.Session | None = None,
                       seconds: float = REQUEST_TIMEOUT_SECONDS) -> str:
    """Raw iCalendar of one channel. A channel without schedule gives ""."""
    resp = web.request(
        "GET",
        ICALENDAR_URL,
        seconds=seconds,
        max_bytes=MAX_CALENDAR_BYTES,
        session=session,
        params={"broadcaster_id": broadcaster_id},
        headers={"User-Agent": "Mozilla/5.0 Twitcharr", "Accept": "text/calendar"},
    )
    if resp.status_code == 404:
        return ""
    if resp.status_code != 200:
        raise RuntimeError(f"Twitch schedule request failed ({resp.status_code})")
    # Twitch sends "text/calendar" without a charset, so requests would
    # decode as ISO-8859-1 and garble emoji titles. iCalendar is UTF-8.
    text = resp.content.decode("utf-8", errors="replace")
    if text.strip() and "BEGIN:VCALENDAR" not in text[:200].upper():
        raise RuntimeError("Twitch schedule is not an iCalendar")
    return text


def _within(seconds: float, since: float, now: float) -> bool:
    """A time in the future does not count: the clock was set back since."""
    return 0 <= now - since < seconds


def _due(login: str, user_id: str, item: dict, now: float) -> bool:
    if _within(SCHEDULE_RETRY_SECONDS, _stamp(item, "failed_at"), now):
        return False
    lifetime = SCHEDULE_CACHE_SECONDS + zlib.crc32(login.encode()) % SCHEDULE_SPREAD_SECONDS
    return item.get("user_id") != user_id or not _within(lifetime, _stamp(item, "fetched_at"), now)


def _segments(text: str, now: datetime) -> list[ScheduleSegment]:
    return parse_icalendar(text, window_start=now, window_end=now + timedelta(days=SCHEDULE_HORIZON_DAYS))


def cached_schedules(
    channels: dict[str, str],
    data_dir: str,
    *,
    now: datetime | None = None,
) -> dict[str, list[ScheduleSegment]]:
    """Upcoming schedule occurrences per login, from the last downloads only.

    `channels` maps login -> Twitch user id.
    """
    now = now or datetime.now(UTC)
    cache = _load_cache(cache_path(data_dir))
    out: dict[str, list[ScheduleSegment]] = {}
    for login, user_id in channels.items():
        item = _entry(cache, login)
        if item.get("user_id") != user_id or not item.get("ical"):
            continue
        try:
            segments = _segments(item["ical"], now)
        except Exception:
            logger.warning("Could not read the Twitch schedule of %s", login, exc_info=True)
            continue
        if segments:
            out[login] = segments
    return out


def refresh_schedules(
    channels: dict[str, str],
    data_dir: str,
    *,
    budget: float = FETCH_BUDGET_SECONDS,
    limit: int = FETCH_LIMIT,
    now: datetime | None = None,
    session: requests.Session | None = None,
    downloader: Callable[[str], str] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Download the calendars that are due. True if a plan in the guide's window changed.

    Takes at most `budget` seconds and `limit` calendars, the oldest first. A
    failed download keeps the cached calendar and waits SCHEDULE_RETRY_SECONDS
    before the next try; if all of them fail, everything waits that long.
    """
    now = now or datetime.now(UTC)
    stamp = now.timestamp()
    path = cache_path(data_dir)
    cache = _load_cache(path)
    if _within(SCHEDULE_RETRY_SECONDS, _stamp(_entry(cache, SERVICE), "failed_at"), stamp):
        return False
    due = [login for login, user_id in channels.items()
           if user_id and _due(login, user_id, _entry(cache, login), stamp)]
    due.sort(key=lambda login: _stamp(_entry(cache, login), "fetched_at"))
    loaded, failed = _download(due[:limit], channels, clock() + budget, clock, session, downloader)

    changed = False
    for login, text in loaded.items():
        before = _entry(cache, login)
        old = before.get("ical") if before.get("user_id") == channels[login] else ""
        changed = changed or _differs(old or "", text, now)
        cache[login] = {"user_id": channels[login], "fetched_at": int(stamp), "ical": text}
    for login in failed:
        cache[login] = {**_entry(cache, login), "failed_at": int(stamp)}
    if loaded or failed:
        cache.pop(SERVICE, None)
    if _is_down(loaded, failed):
        cache[SERVICE] = {"failed_at": int(stamp)}

    unused = [login for login in cache if login not in channels and not any(
        _within(UNUSED_SECONDS, _stamp(_entry(cache, login), key), stamp) for key in ("fetched_at", "failed_at"))]
    for login in unused:
        del cache[login]
    if loaded or failed or unused:
        _save_cache(path, cache)
    return changed


def _is_down(loaded: dict[str, str], failed: list[str]) -> bool:
    """Several failures and not one success: it is Twitch's schedule service, not these channels."""
    return len(failed) >= PARALLEL and not loaded


def _download(
    logins: list[str],
    channels: dict[str, str],
    deadline: float,
    clock: Callable[[], float],
    session: requests.Session | None,
    downloader: Callable[[str], str] | None,
) -> tuple[dict[str, str], list[str]]:
    """The calendars that arrived before `deadline`, and the channels whose download failed."""
    loaded: dict[str, str] = {}
    failed: list[str] = []
    sessions = web.SessionPool()

    def fetch(login: str) -> None:
        seconds = min(REQUEST_TIMEOUT_SECONDS, deadline - clock())
        if seconds <= 0 or _is_down(loaded, failed):
            return
        try:
            if downloader:
                loaded[login] = downloader(channels[login])
                return
            with nullcontext(session) if session else sessions.session() as http:
                loaded[login] = download_icalendar(channels[login], session=http, seconds=seconds)
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, the cached calendar stays
            why = web.reason(exc) if isinstance(exc, requests.RequestException) else exc
            logger.info("Twitch schedule for %s not loaded (%s); keeping the cached one", login, why)
            failed.append(login)

    if logins:
        with ThreadPoolExecutor(max_workers=1 if session else PARALLEL) as pool:
            list(pool.map(fetch, logins))
    return loaded, failed


def _differs(old: str, new: str, now: datetime) -> bool:
    """Whether the guide would look different. Twitch writes the time of the request into every calendar."""
    if old == new:
        return False
    try:
        return _segments(old, now) != _segments(new, now)
    except Exception:  # noqa: BLE001 - unreadable: `cached_schedules` reports it
        return True


def load_schedules(
    channels: dict[str, str],
    data_dir: str,
    *,
    now: datetime | None = None,
    session: requests.Session | None = None,
    downloader: Callable[[str], str] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, list[ScheduleSegment]]:
    """`refresh_schedules` and then `cached_schedules`, for actions that may take a few seconds."""
    refresh_schedules(channels, data_dir, now=now, session=session, downloader=downloader, clock=clock)
    return cached_schedules(channels, data_dir, now=now)
