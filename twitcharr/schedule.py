"""Public Twitch stream schedules for the guide.

Twitch publishes every channel's stream schedule as an iCalendar file at
`https://api.twitch.tv/helix/schedule/icalendar?broadcaster_id=<id>`. That
endpoint is documented as needing no Client-ID and no authorization, so it
fits Twitcharr's anonymous-only rule.

The calendar holds single events and weekly series (RRULE) with cancelled
dates (EXDATE) and moved occurrences (RECURRENCE-ID). `parse_icalendar`
expands them into concrete occurrences inside a time window.

Schedules change rarely, so the raw calendar of each channel is cached on
disk and fetched again only after SCHEDULE_CACHE_SECONDS. The occurrences are
expanded from the cached text on every guide build, so the guide stays right
as time passes without asking Twitch again.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

import requests

logger = logging.getLogger(__name__)

ICALENDAR_URL = "https://api.twitch.tv/helix/schedule/icalendar"
SCHEDULE_CACHE_SECONDS = 60 * 60
SCHEDULE_RETRY_SECONDS = 10 * 60
SCHEDULE_HORIZON_DAYS = 7
REQUEST_TIMEOUT_SECONDS = 5
# Guide builds also run inside synchronous plugin actions: never spend more
# than this on schedule downloads in one build. Channels left over keep their
# cached calendar and are fetched in the next build.
FETCH_BUDGET_SECONDS = 8
MAX_CALENDAR_BYTES = 256 * 1024
MAX_RRULE_STEPS = 5000
CACHE_FILE_NAME = "schedule_cache.json"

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
    except Exception:
        logger.debug("Unknown schedule time zone %r, using UTC", tzid)
        return timezone.utc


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
        return parsed, timezone.utc
    return parsed, _zone(tzid) or timezone.utc


def _to_utc(naive: datetime, zone) -> datetime:
    return naive.replace(tzinfo=zone).astimezone(timezone.utc)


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
            if until_zone is timezone.utc and rule["UNTIL"].endswith("Z"):
                # UNTIL in UTC: compare in the event's own zone.
                naive = naive.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)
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
            current["title"] = _unescape(value)
        elif name == "CATEGORIES":
            current["category"] = _unescape(value.split(",")[0]) if value else ""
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
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".schedule_cache.", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        logger.warning("Could not write the Twitch schedule cache %s", path, exc_info=True)


def download_icalendar(broadcaster_id: str, *, session: requests.Session | None = None) -> str:
    """Raw iCalendar of one channel. A channel without schedule gives ""."""
    http = session or requests
    resp = http.get(
        ICALENDAR_URL,
        params={"broadcaster_id": broadcaster_id},
        headers={"User-Agent": "Mozilla/5.0 Twitcharr", "Accept": "text/calendar"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if resp.status_code == 404:
        return ""
    if resp.status_code != 200:
        raise RuntimeError(f"Twitch schedule request failed ({resp.status_code})")
    # Twitch sends "text/calendar" without a charset, so requests would
    # decode as ISO-8859-1 and garble emoji titles. iCalendar is UTF-8.
    resp.encoding = "utf-8"
    text = resp.text or ""
    if len(text) > MAX_CALENDAR_BYTES:
        raise RuntimeError("Twitch schedule too large")
    if text.strip() and "BEGIN:VCALENDAR" not in text[:200].upper():
        raise RuntimeError("Twitch schedule is not an iCalendar")
    return text


def cached_schedules(channels: dict[str, str], data_dir: str, *, now: datetime | None = None) -> dict:
    """Upcoming schedule occurrences per login from the disk cache, without any request."""
    now = now or datetime.now(timezone.utc)
    window_end = now + timedelta(days=SCHEDULE_HORIZON_DAYS)
    cache = _load_cache(cache_path(data_dir))
    out: dict[str, list[ScheduleSegment]] = {}
    for login, user_id in channels.items():
        item = cache.get(login)
        if not isinstance(item, dict) or item.get("user_id") != user_id or not item.get("ical"):
            continue
        try:
            segments = parse_icalendar(item["ical"], window_start=now, window_end=window_end)
        except Exception:
            logger.warning("Could not read the Twitch schedule of %s", login, exc_info=True)
            continue
        if segments:
            out[login] = segments
    return out


def refresh_schedules(channels: dict[str, str], data_dir: str, *, budget: float = 8.0, limit: int = 40) -> bool:
    """Download the plans that are due. True if one of them changed."""
    before = cached_schedules(channels, data_dir)
    load_schedules(channels, data_dir)
    return cached_schedules(channels, data_dir) != before


def load_schedules(
    channels: dict[str, str],
    data_dir: str,
    *,
    now: datetime | None = None,
    session: requests.Session | None = None,
    downloader: Callable[[str], str] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, list[ScheduleSegment]]:
    """Upcoming schedule occurrences per login.

    `channels` maps login -> Twitch user id. Calendars older than
    SCHEDULE_CACHE_SECONDS are downloaded again within FETCH_BUDGET_SECONDS;
    a failed download keeps the cached calendar and waits
    SCHEDULE_RETRY_SECONDS before the next try.
    """
    now = now or datetime.now(timezone.utc)
    window_end = now + timedelta(days=SCHEDULE_HORIZON_DAYS)
    path = cache_path(data_dir)
    cache = _load_cache(path)
    stamp = now.timestamp()
    download = downloader or (lambda uid: download_icalendar(uid, session=session))

    changed = False
    deadline = clock() + FETCH_BUDGET_SECONDS
    for login, user_id in channels.items():
        if not user_id:
            continue
        item = cache.get(login) if isinstance(cache.get(login), dict) else {}
        fresh = (
            item.get("user_id") == user_id
            and stamp - float(item.get("fetched_at") or 0) < SCHEDULE_CACHE_SECONDS
        )
        retry_wait = stamp - float(item.get("failed_at") or 0) < SCHEDULE_RETRY_SECONDS
        if fresh or retry_wait or clock() >= deadline:
            continue
        try:
            text = download(user_id)
        except Exception as exc:
            logger.info("Twitch schedule for %s not loaded (%s); keeping the cached one", login, exc)
            item = dict(item)
            item["failed_at"] = int(stamp)
            cache[login] = item
            changed = True
            continue
        cache[login] = {"user_id": user_id, "fetched_at": int(stamp), "ical": text}
        changed = True

    if changed:
        _save_cache(path, cache)

    out: dict[str, list[ScheduleSegment]] = {}
    for login, user_id in channels.items():
        item = cache.get(login)
        if not isinstance(item, dict) or item.get("user_id") != user_id or not item.get("ical"):
            continue
        try:
            segments = parse_icalendar(item["ical"], window_start=now, window_end=window_end)
        except Exception:
            logger.warning("Could not read the Twitch schedule of %s", login, exc_info=True)
            continue
        if segments:
            out[login] = segments
    return out
