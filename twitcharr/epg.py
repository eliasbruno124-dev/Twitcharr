"""EPG generation: produces both an XMLTV file (twitch2tuner-compatible) and
direct rows in apps.epg.models.{EPGData,ProgramData} so Dispatcharr can match
guide data without a separate parsing step.

Channel id convention (used as tvg_id everywhere): "twitch.<login>".

The DB writer also links any pre-existing `apps.channels.models.Channel` rows
(matched by tvg_id) to the freshly-created `EPGData`, so the guide is visible
on the very first refresh — no second cycle required.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.db import transaction
from django.utils import timezone as djtz

from . import twitch_api as tw

logger = logging.getLogger(__name__)

EPG_SOURCE_NAME = "Twitch (managed by Twitcharr)"
TVG_ID_PREFIX = "twitch."
LIVE_PROGRAMME_HOURS = 24
OFFLINE_PROGRAMME_HOURS = 24
LIVE_PROGRAMME_START_BACKDATE_MINUTES = 1
OFFLINE_PROGRAMME_START_BACKDATE_MINUTES = 5
DESCRIPTION_SEPARATOR = "\n"
MAX_DB_URL_LENGTH = 500

# Twitch's CDN preview URL for any live channel. The CDN refreshes the JPEG
# every ~30s, but downstream caches (Dispatcharr → Emby → browser) hold the URL
# longer than that, so we cache-bust by appending a per-cycle timestamp.
LIVE_PREVIEW_URL = "https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-{w}x{h}.jpg"

# Times in guide texts ("Coming up at 19:00") use the server's local time zone
# (the container's TZ), like the rest of Twitcharr's local-time features.
# Tests set this to a fixed zone.
LOCAL_TZ = None
DEFAULT_UPCOMING_LEAD_MINUTES = 30
# XMLTV flag that marks planned streams and "Coming up" programmes, so TV
# clients show a badge next to them like the LIVE badge of live programmes.
# Emby/Jellyfin draw these badges themselves; text and colour are theirs.
SCHEDULED_BADGE = "new"
# A live stream that started up to this long before a planned stream counts
# as that planned stream; its live programme then ends at the planned end.
LIVE_MATCHES_PLAN_MINUTES = 60
# The live programme always reaches at least this far into the future.
LIVE_MIN_REMAINING_MINUTES = 30
# A planned stream that started without the channel going live keeps the
# channel in the lineup ("Scheduled since ...") only this long. After that the
# streamer is either not coming or already ended early, and a hidden offline
# channel must not linger until the planned end.
UPCOMING_LATE_GRACE_MINUTES = 60
_WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def resolve_time_zone(name: str | None):
    """ZoneInfo for an IANA name like 'Europe/Berlin'; None for empty or unknown."""
    name = (name or "").strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return None


def set_local_time_zone(name: str | None) -> None:
    """Use this zone for times in guide texts; empty means the server's zone."""
    global LOCAL_TZ
    LOCAL_TZ = resolve_time_zone(name)


_UTC_NAMES = {"UTC", "GMT", "Z", "Etc/UTC", "Etc/GMT", "Universal", "Zulu"}


def _dispatcharr_zone_name() -> str:
    """Dispatcharr's own time zone setting, if this version has one."""
    try:
        from core.models import CoreSettings

        getter = getattr(CoreSettings, "get_system_time_zone", None)
        if callable(getter):
            return str(getter() or "")
    except Exception:
        pass
    return ""


# Guide texts ask for the zone many times per build; Dispatcharr's setting is
# read at most once a minute per process.
_SERVER_ZONE_TTL_SECONDS = 60
_server_zone_cache: tuple[float, object] | None = None


def _server_zone():
    """The configured zone of Dispatcharr/the container, None when it is UTC."""
    global _server_zone_cache
    now = time.monotonic()
    if _server_zone_cache is not None and now - _server_zone_cache[0] < _SERVER_ZONE_TTL_SECONDS:
        return _server_zone_cache[1]
    zone = _lookup_server_zone()
    _server_zone_cache = (now, zone)
    return zone


def _lookup_server_zone():
    name = _dispatcharr_zone_name()
    if name and name not in _UTC_NAMES:
        zone = resolve_time_zone(name)
        if zone is not None:
            return zone
    try:
        from django.conf import settings as django_settings

        name = getattr(django_settings, "TIME_ZONE", "") or ""
        if name and name not in _UTC_NAMES:
            zone = resolve_time_zone(name)
            if zone is not None:
                return zone
    except Exception:
        pass
    zone = datetime.now().astimezone().tzinfo
    offset = zone.utcoffset(None) if zone else None
    if zone is None or (offset == timedelta(0) and str(zone.tzname(None)) in _UTC_NAMES):
        return None
    return zone


def _display_zone(zone_hint: str | None = None):
    """Zone for clock times in guide texts.

    1. the plugin setting, 2. Dispatcharr's time zone setting, Django's
    TIME_ZONE or the container's TZ, unless it is plain UTC, 3. the zone the streamer planned the stream in (the schedule
    calendar's TZID), 4. UTC.
    """
    if LOCAL_TZ is not None:
        return LOCAL_TZ
    server = _server_zone()
    if server is not None:
        return server
    return resolve_time_zone(zone_hint) or timezone.utc


def _local(dt: datetime, zone_hint: str | None = None) -> datetime:
    return dt.astimezone(_display_zone(zone_hint))


def _clock(dt: datetime, zone_hint: str | None = None) -> str:
    return _local(dt, zone_hint).strftime("%H:%M")


def _day_and_clock(dt: datetime, now: datetime, zone_hint: str | None = None) -> str:
    local = _local(dt, zone_hint)
    today = _local(now, zone_hint).date()
    if local.date() == today:
        return f"today {local:%H:%M}"
    if local.date() == today + timedelta(days=1):
        return f"tomorrow {local:%H:%M}"
    return f"{_WEEKDAY_NAMES[local.weekday()]} {local:%d.%m.} {local:%H:%M}"


def _segment_label(segment: dict) -> str:
    return (segment.get("title") or "").strip() or (segment.get("category") or "").strip() or "Stream"


def _segment_times(segment: dict) -> tuple[datetime, datetime] | None:
    start = _parse_iso(segment.get("start") or "")
    end = _parse_iso(segment.get("end") or "")
    if start is None or end is None or end <= start:
        return None
    return start, end


def upcoming_segment(segments: list[dict], now: datetime, lead_minutes: int) -> dict | None:
    """The scheduled stream that is about to start (or should be running).

    A segment counts from `lead_minutes` before its start until
    UPCOMING_LATE_GRACE_MINUTES after it (at most its planned end), so a
    late streamer still shows as expected, but a channel that streamed and
    ended before the planned end does not stay in the lineup.
    """
    lead = timedelta(minutes=max(0, int(lead_minutes or 0)))
    grace = timedelta(minutes=UPCOMING_LATE_GRACE_MINUTES)
    for segment in segments or []:
        times = _segment_times(segment)
        if times is None:
            continue
        start, end = times
        if start - lead <= now < min(end, start + grace):
            return segment
    return None


def live_preview_url(login: str, *, width: int = 640, height: int = 360, cache_bust: int = 0) -> str:
    url = LIVE_PREVIEW_URL.format(login=login.lower(), w=width, h=height)
    if cache_bust:
        url = f"{url}?ts={cache_bust}"
    return url


def _cache_bust_image_url(url: str, cache_bust: int = 0) -> str:
    if not url or not cache_bust or url.startswith("data:"):
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "twarr_ts"]
    query.append(("twarr_ts", str(int(cache_bust))))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _db_safe_url(url: str | None) -> str | None:
    url = (url or "").strip()
    if not url:
        return None
    if len(url) > MAX_DB_URL_LENGTH:
        logger.warning("Skipping overlong image URL (%d chars, max %d)", len(url), MAX_DB_URL_LENGTH)
        return None
    return url


def _viewer_label(viewer_count: int) -> str:
    if not viewer_count:
        return ""
    return f"{viewer_count:,} viewers"


def _format_uptime(started_iso: str, now: datetime) -> str:
    if not started_iso:
        return ""
    parsed = _parse_iso(started_iso)
    if parsed is None:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    delta = now - parsed
    seconds = max(0, int(delta.total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes, _ = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}min"
    return f"{minutes}min"


def channel_tvg_id(login: str) -> str:
    return f"{TVG_ID_PREFIX}{login.lower()}"


def decode_description_separator(value: str | None) -> str:
    """Decode the two useful escapes supported by the single-line setting."""
    raw = DESCRIPTION_SEPARATOR if value is None else str(value)
    return raw.replace(r"\n", "\n").replace(r"\t", "\t")


def _join_description(parts: list[str], separator: str = DESCRIPTION_SEPARATOR) -> str:
    cleaned = [part.strip() for part in parts if (part or "").strip()]
    return separator.join(cleaned)


def xmltv_path(data_dir: str) -> str:
    return os.path.join(data_dir, "twitch.xmltv")


def invalidate_dispatcharr_output_cache() -> dict[str, int | str]:
    """Drop Dispatcharr's streamed `/output/epg` chunk cache.

    Dispatcharr caches each generated XMLTV response in Redis for five
    minutes. Without invalidation, an immediate Emby/Jellyfin Refresh Guide
    can successfully complete while still importing the previous Twitcharr
    title, description, or live marker.
    """
    try:
        from django_redis import get_redis_connection

        redis = get_redis_connection("default")
        keys = list(redis.scan_iter(match="epg_content:*"))
        deleted = int(redis.delete(*keys)) if keys else 0
        return {"status": "ok", "keys_deleted": deleted}
    except Exception as exc:
        logger.exception("Could not invalidate Dispatcharr EPG output cache")
        return {"status": "error", "keys_deleted": 0, "message": str(exc)}


# ---------------------------------------------------------------------------
# EPGSource bookkeeping
# ---------------------------------------------------------------------------

def get_or_create_epg_source(data_dir: str):
    """Always returns an active EPGSource that points at our XMLTV file.

    Writes only when a field actually drifted. An unconditional
    `update_or_create` here re-saved schedule-relevant fields every cycle,
    which fires Dispatcharr's EPGSource post_save scheduling signal and
    rewrites the Celery beat tables every couple of minutes for nothing.
    """
    from apps.epg.models import EPGSource

    desired_path = xmltv_path(data_dir)
    source, created = EPGSource.objects.get_or_create(
        name=EPG_SOURCE_NAME,
        defaults={
            "source_type": "xmltv",
            "url": "",
            "file_path": desired_path,
            "is_active": True,
            "refresh_interval": 0,
            "status": "success",
            "last_message": "Managed by Twitcharr",
        },
    )
    if created:
        return source

    update_fields: list[str] = []
    if source.source_type != "xmltv":
        source.source_type = "xmltv"
        update_fields.append("source_type")
    if source.file_path != desired_path:
        source.file_path = desired_path
        update_fields.append("file_path")
    if not source.is_active:
        source.is_active = True
        update_fields.append("is_active")
    if source.refresh_interval != 0:
        source.refresh_interval = 0
        update_fields.append("refresh_interval")
    if update_fields:
        source.save(update_fields=update_fields)
    return source


# ---------------------------------------------------------------------------
# Data assembly
# ---------------------------------------------------------------------------

def build_entries(
    client: tw.TwitchClient,
    logins: list[str],
    *,
    include_offline: bool = True,
    offline_icon_url: str = "",
    offline_program_icon_url: str = "",
    use_live_thumbnails: bool = False,
    cache_bust: int = 0,
    profiles_by_login: dict[str, list[str]] | None = None,
    channel_name_prefix: str = "",
    channel_name_suffix: str = "",
    channel_name_templates: dict[str, str] | None = None,
    live_indicator_mode: str = "xmltv",
    description_separator: str = DESCRIPTION_SEPARATOR,
    channel_logo_mode: str = "profile",
    schedules: dict | None = None,
    upcoming_lead_minutes: int = DEFAULT_UPCOMING_LEAD_MINUTES,
    upcoming_program_icon_url: str = "",
    offline_programmes: bool = True,
    record_logins: set[str] | frozenset[str] = frozenset(),
    now: datetime | None = None,
) -> list[dict]:
    """Returns a list of dicts, one per channel.

    `icon_url` is the channel/overview logo. `program_icon_url` is the current
    programme artwork, so TV clients can use 16:9 guide art without forcing
    that same image into portrait-style channel grids. `icon_url_stable` is
    the same artwork without the per-cycle cache-bust parameter — Logo and
    Stream rows must use it, otherwise every cycle mints a brand-new unique
    Logo URL and the logos table grows forever.

    `offline_programmes=False` keeps offline channels in the lineup but leaves
    their offline time empty in the guide (see `programmes_for_entry`).

    Channels in `record_logins` are recorded by the media server's DVR. Their
    live programme keeps one start time per stream (the Twitch stream start)
    and a title without the viewer count, see `_programme_window`.
    """
    users = client.get_users(logins)
    streams = client.get_streams(logins)
    now = now or datetime.now(timezone.utc)

    game_ids = {s.game_id for s in streams.values() if s.game_id}
    games = client.get_games(game_ids) if game_ids else {}

    offline_icon = (offline_icon_url or "").strip()
    offline_program_icon = (offline_program_icon_url or offline_icon_url or "").strip()
    separator = decode_description_separator(description_separator)
    indicator_mode = (live_indicator_mode or "xmltv").strip().lower()
    if indicator_mode not in {"xmltv", "emoji", "both", "none"}:
        indicator_mode = "xmltv"
    logo_mode = (channel_logo_mode or "profile").strip().lower()
    if logo_mode not in {"profile", "category"}:
        logo_mode = "profile"
    name_templates = {
        str(login).strip().lower(): str(template)
        for login, template in (channel_name_templates or {}).items()
        if str(login).strip() and "{name}" in str(template)
    }

    def channel_name_for(login: str, display_name: str) -> str:
        template = name_templates.get(login.lower())
        if template:
            return template.replace("{name}", display_name)
        return f"{channel_name_prefix}{display_name}{channel_name_suffix}"

    record = {str(login).strip().lower() for login in record_logins or ()}
    entries: list[dict] = []
    for login in logins:
        u = users.get(login)
        if not u:
            logger.warning("Twitch channel not found: %s", login)
            continue

        s = streams.get(login)
        live = s is not None
        segments = [
            seg.as_dict() if hasattr(seg, "as_dict") else dict(seg)
            for seg in (schedules or {}).get(login, [])
        ]
        upcoming = None if live else upcoming_segment(segments, now, upcoming_lead_minutes)
        upcoming_times = _segment_times(upcoming) if upcoming else None
        if not live and not include_offline and upcoming is None:
            continue

        if live:
            game = games.get(s.game_id) if s.game_id else None
            game_name = (s.game_name or (game.name if game else "")).strip()

            # Programme artwork: stable category box art by default, in its
            # native portrait ratio (~272x380) - forcing it into 640x360 would
            # stretch it, and portrait tiles (Emby "Läuft gerade") would
            # distort it a second time. The optional live preview frame shows
            # what the stream looks like right now.
            if use_live_thumbnails:
                program_icon_url = live_preview_url(login, cache_bust=cache_bust)
            elif game and game.box_art_url:
                program_icon_url = tw.render_box_art(game.box_art_url)
            elif u.profile_image_url:
                program_icon_url = u.profile_image_url
            else:
                program_icon_url = ""

            # Channel logos default to the stable broadcaster avatar. Category
            # mode remains available for users who prefer dynamic artwork;
            # programme artwork always continues to represent the category.
            if logo_mode == "category" and game and game.box_art_url:
                icon_url = tw.render_box_art(game.box_art_url)
            elif u.profile_image_url:
                icon_url = u.profile_image_url
            elif game and game.box_art_url:
                icon_url = tw.render_box_art(game.box_art_url)
            elif program_icon_url:
                icon_url = program_icon_url
            else:
                icon_url = ""

            icon_url_stable = icon_url
            program_icon_url = _cache_bust_image_url(program_icon_url, cache_bust)
            icon_url = _cache_bust_image_url(icon_url, cache_bust)

            stream_title = (s.title or "").strip()
            uptime_str = _format_uptime(s.started_at, now)
            viewer_label = _viewer_label(s.viewer_count)

            # Programme title: the at-a-glance line shown in the channel grid.
            display_title = (
                f"🔴 {u.display_name}"
                if indicator_mode in {"emoji", "both"}
                else u.display_name
            )
            title_parts = [display_title, game_name or "Live"]
            if viewer_label and login.lower() not in record:
                # A recording takes its folder and file name from the title;
                # the viewer count would give every recording its own folder.
                title_parts.append(viewer_label)
            title = " • ".join(title_parts)
            channel_name = channel_name_for(login, u.display_name)

            # Keep each metadata item on its own line so XMLTV/Dispatcharr
            # detail views do not collapse status, link and bio into a blob.
            description_parts: list[str] = [
                "Status: Online",
                f"Link: https://twitch.tv/{login}",
            ]
            if stream_title:
                description_parts.append(f"Title: {stream_title}")
            if game_name:
                description_parts.append(f"Category: {game_name}")
            if viewer_label:
                description_parts.append(f"Viewers: {viewer_label}")
            if uptime_str:
                description_parts.append(f"Live: {uptime_str}")
            if (u.description or "").strip():
                description_parts.append(f"Bio: {(u.description or '').strip()}")
            description = _join_description(description_parts, separator)
            started_at = s.started_at
            viewers = s.viewer_count
        else:
            # Emby/Jellyfin render Twitch profile images reliably in Live TV
            # tiles. Custom offline SVG/PNG placeholders can lag or break in
            # this view, so offline channels use the streamer's profile image
            # while the programme title carries the offline state.
            icon_url_stable = u.profile_image_url or offline_icon
            icon_url = _cache_bust_image_url(icon_url_stable, cache_bust)
            # Programme art: the streamer's own offline picture (16:9, set on
            # Twitch) when there is one, else the avatar. The channel logo
            # above stays the avatar.
            program_icon_stable = u.offline_image_url or u.profile_image_url or offline_program_icon
            program_icon_url = _cache_bust_image_url(program_icon_stable, cache_bust)
            game_name = ""
            title = "⚫ Offline"
            channel_name = channel_name_for(login, u.display_name)
            description_parts = [
                "Status: Offline",
                f"Link: https://twitch.tv/{login}",
            ]
            if upcoming_times and upcoming_program_icon_url:
                # One fixed "UPCOMING" card for every channel about to stream;
                # time and details are in the guide text.
                program_icon_url = upcoming_program_icon_url
            if upcoming_times:
                start_local = _clock(upcoming_times[0], upcoming.get("time_zone"))
                if upcoming_times[0] > now:
                    title = f"⏰ Coming up at {start_local} • {_segment_label(upcoming)}"
                    description_parts[0] = f"Status: Coming up at {start_local}"
                else:
                    title = f"⏰ Scheduled since {start_local} • {_segment_label(upcoming)}"
                    description_parts[0] = f"Status: Scheduled since {start_local}, not live yet"
            next_segment = upcoming or next(
                (seg for seg in segments if (_segment_times(seg) or (now, now))[0] > now), None
            )
            if next_segment and _segment_times(next_segment):
                description_parts.append(
                    f"Next stream: {_day_and_clock(_segment_times(next_segment)[0], now, next_segment.get('time_zone'))} • "
                    f"{_segment_label(next_segment)}"
                )
            if (u.description or "").strip():
                description_parts.append(f"Bio: {(u.description or '').strip()}")
            description = _join_description(description_parts, separator)
            stream_title = ""
            viewer_label = ""
            started_at = ""
            viewers = 0

        entries.append({
            "login": login,
            "display_name": u.display_name,
            "channel_name": channel_name,
            "profile_image_url": u.profile_image_url,
            "offline_image_url": u.offline_image_url,
            "icon_url": icon_url,
            "icon_url_stable": icon_url_stable,
            "profiles": list((profiles_by_login or {}).get(login, [])),
            "program_icon_url": program_icon_url,
            "description": description,
            "live": live,
            "emit_live_tag": live and indicator_mode in {"xmltv", "both"},
            "title": title,
            "stream_title": stream_title,
            "game_name": game_name,
            "started_at": started_at,
            "viewer_count": viewers,
            "viewer_label": viewer_label,
            "twitch_url": f"https://twitch.tv/{login}",
            "schedule": segments,
            "upcoming": upcoming,
            "upcoming_phase": (
                "" if not upcoming_times else ("started" if upcoming_times[0] <= now else "soon")
            ) if not live else "",
            "bio": (u.description or "").strip(),
            "separator": separator,
            "offline_programmes": bool(offline_programmes),
            "record": live and login.lower() in record,
        })
    return entries


# ---------------------------------------------------------------------------
# XMLTV writer (matches twitch2tuner schema closely)
# ---------------------------------------------------------------------------

def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _xmltv_time(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def write_xmltv(entries: list[dict], path: str, *, now: datetime | None = None) -> tuple[int, int]:
    """Write an XMLTV document. Returns (channel_count, programme_count)."""
    now = now or datetime.now(timezone.utc)
    tv = ET.Element("tv", {
        "generator-info-name": "Twitcharr",
        "generator-info-url": "https://github.com/eliasbruno124-dev/Twitcharr",
    })

    for e in entries:
        ch = ET.SubElement(tv, "channel", {"id": channel_tvg_id(e["login"])})
        channel_name = e.get("channel_name") or e["display_name"]
        ET.SubElement(ch, "display-name").text = channel_name
        if channel_name != e["display_name"]:
            ET.SubElement(ch, "display-name").text = e["display_name"]
        ET.SubElement(ch, "display-name").text = e["login"]
        if e["icon_url"]:
            ET.SubElement(ch, "icon", {"src": e["icon_url"]})
        ET.SubElement(ch, "url").text = f"https://twitch.tv/{e['login']}"

    programme_count = 0
    for e in entries:
        for p in programmes_for_entry(e, now):
            prog = ET.SubElement(tv, "programme", {
                "start": _xmltv_time(p["start"]),
                "stop": _xmltv_time(p["end"]),
                "channel": channel_tvg_id(e["login"]),
            })
            ET.SubElement(prog, "title", {"lang": "en"}).text = p["title"]
            if p["description"]:
                ET.SubElement(prog, "desc", {"lang": "en"}).text = p["description"]
            if p["category"]:
                ET.SubElement(prog, "category", {"lang": "en"}).text = p["category"]
            if p["live"]:
                ET.SubElement(prog, "category", {"lang": "en"}).text = "Live"
            if p["emit_live_tag"]:
                ET.SubElement(prog, "live")
            if p.get("badge"):
                ET.SubElement(prog, p["badge"])
            if e.get("twitch_url"):
                ET.SubElement(prog, "url").text = e["twitch_url"]
            if p["icon"]:
                ET.SubElement(prog, "icon", {"src": p["icon"]})
            programme_count += 1

    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="twitch.xmltv.", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(b'<?xml version="1.0" encoding="UTF-8"?>\n')
            tree = ET.ElementTree(tv)
            tree.write(f, encoding="utf-8", xml_declaration=False)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    return len(entries), programme_count


# ---------------------------------------------------------------------------
# Direct DB upserts
# ---------------------------------------------------------------------------

def _programme_window(e: dict, now: datetime) -> tuple[datetime, datetime]:
    if e["live"] and e.get("record") and (stream_start := _parse_iso(e.get("started_at") or "")):
        # A recorded channel keeps the Twitch stream start for the whole
        # stream. Jellyfin and Emby name a programme by channel and start
        # time; with a new start on every guide refresh, Jellyfin drops the
        # recording timer of the "vanished" programme and the recording can
        # no longer be stopped (Jellyfin DefaultLiveTvService.RefreshTimers).
        if stream_start.tzinfo is None:
            stream_start = stream_start.replace(tzinfo=timezone.utc)
        started = min(stream_start, now - timedelta(minutes=LIVE_PROGRAMME_START_BACKDATE_MINUTES))
        end = now + timedelta(hours=LIVE_PROGRAMME_HOURS)
    elif e["live"]:
        # Emby keys current guide items primarily by channel and start time.
        # Reusing Twitch's original stream start for hours makes Emby retain
        # an older title/description when a setting or stream metadata changes.
        # A rolling current-programme window gives every refresh a fresh guide
        # identity while the real Twitch uptime remains in the description.
        started = now - timedelta(minutes=LIVE_PROGRAMME_START_BACKDATE_MINUTES)
        end = now + timedelta(hours=LIVE_PROGRAMME_HOURS)
    else:
        started = now - timedelta(minutes=OFFLINE_PROGRAMME_START_BACKDATE_MINUTES)
        end = now + timedelta(hours=OFFLINE_PROGRAMME_HOURS)
    return started, end


def programmes_for_entry(e: dict, now: datetime) -> list[dict]:
    """Guide programmes of one channel, in time order.

    With the entry's "offline_programmes" off, only the live programme and
    planned streams that start in the future are kept: no "Offline", "Coming
    up" or "Scheduled since" programmes. Jellyfin and Emby list every channel
    with a programme airing now under "On Now", also an offline one.
    """
    programmes = _all_programmes_for_entry(e, now)
    if e.get("offline_programmes", True):
        return programmes
    return [p for p in programmes if p["live"] or (p["scheduled"] and p["start"] > now)]


def _all_programmes_for_entry(e: dict, now: datetime) -> list[dict]:
    """All guide programmes of one channel, in time order, without gaps.

    Channels without a schedule get one programme, as before. With a Twitch
    schedule, every planned stream of the next 7 days becomes a programme,
    with "Offline" programmes in between. The programme running now keeps the
    entry's title, so "Coming up at ..." or the live title shows first.

    A live programme ends at the planned end of the stream it belongs to (a
    plan that started, or starts within LIVE_MATCHES_PLAN_MINUTES), otherwise
    at the next planned start, and lasts at least LIVE_MIN_REMAINING_MINUTES.
    """
    current = {
        "title": e["title"],
        "description": e["description"] or "",
        "category": e.get("game_name") or "",
        "live": bool(e.get("live")),
        "emit_live_tag": bool(e.get("emit_live_tag")),
        "icon": e.get("program_icon_url") or "",
        "scheduled": False,
        "badge": "",
    }
    start, end = _programme_window(e, now)
    window_end = end
    segments = [
        (times, seg) for seg in (e.get("schedule") or []) if (times := _segment_times(seg))
    ]
    if not segments:
        return [{**current, "start": start, "end": end}]
    if e.get("live"):
        floor = now + timedelta(minutes=LIVE_MIN_REMAINING_MINUTES)
        match_until = now + timedelta(minutes=LIVE_MATCHES_PLAN_MINUTES)
        matched = next(
            (times for times, _ in segments if times[0] <= match_until and times[1] > now), None
        )
        if matched:
            live_end = matched[1]
        else:
            later = [times[0] for times, _ in segments if times[0] > now]
            live_end = min(end, later[0]) if later else end
        end = max(live_end, floor)

    separator = e.get("separator", DESCRIPTION_SEPARATOR)
    upcoming = e.get("upcoming")
    offline_description = _join_description(
        ["Status: Offline", f"Link: https://twitch.tv/{e['login']}", f"Bio: {e['bio']}" if e.get("bio") else ""],
        separator,
    )
    # The guide always reaches the usual 24 h ahead, also after a live
    # programme that ends with its planned stream.
    horizon = max(end, window_end, max(times[1] for times, _ in segments))
    programmes: list[dict] = []
    cursor = start
    first = True
    if e.get("live"):
        programmes.append({**current, "start": start, "end": end})
        cursor = end
        first = False

    def gap(until: datetime, next_seg: dict | None) -> None:
        nonlocal cursor, first
        if until <= cursor:
            return
        if first:
            # The current programme before a planned stream: "Coming up" gets
            # the badge, plain "Offline" does not.
            badge = SCHEDULED_BADGE if e.get("upcoming") else ""
            programmes.append({**current, "start": cursor, "end": until, "badge": badge})
        else:
            description = offline_description
            if next_seg is not None:
                description = _join_description(
                    [description, f"Next stream: {_day_and_clock(_segment_times(next_seg)[0], now, next_seg.get('time_zone'))} • "
                                  f"{_segment_label(next_seg)}"],
                    separator,
                )
            programmes.append({
                **current, "title": "⚫ Offline", "description": description,
                "category": "", "start": cursor, "end": until,
                "live": False, "emit_live_tag": False, "badge": "",
                "icon": e.get("offline_image_url") or e.get("profile_image_url") or current["icon"],
            })
        first = False
        cursor = until

    for (seg_start, seg_end), seg in segments:
        if seg_end <= cursor:
            continue
        if not e.get("live") and seg_start <= now and seg != upcoming:
            # Started without the channel being live, and past the late
            # grace (or the stream already ended early): the channel is
            # offline now, not "planned now".
            continue
        if first and upcoming is not None and seg == upcoming and seg_start <= now:
            # Scheduled start already passed but the streamer is not live:
            # the planned stream is the current programme with the entry title.
            programmes.append({
                **current, "start": cursor, "end": seg_end, "scheduled": True, "badge": SCHEDULED_BADGE,
            })
        else:
            gap(seg_start, seg)
            label = _segment_label(seg)
            category = (seg.get("category") or "").strip()
            description_parts = [
                f"Status: Scheduled {_clock(seg_start, seg.get('time_zone'))}–{_clock(seg_end, seg.get('time_zone'))}",
                f"Link: https://twitch.tv/{e['login']}",
            ]
            if (seg.get("title") or "").strip():
                description_parts.append(f"Title: {seg['title'].strip()}")
            if category:
                description_parts.append(f"Category: {category}")
            if e.get("bio"):
                description_parts.append(f"Bio: {e['bio']}")
            programmes.append({
                **current,
                "live": False,
                "emit_live_tag": False,
                "icon": e.get("offline_image_url") or e.get("profile_image_url") or current["icon"],
                "title": f"📅 {e['display_name']} • {label}",
                "description": _join_description(description_parts, separator),
                "category": category,
                "start": max(cursor, seg_start),
                "end": seg_end,
                "scheduled": True,
                "badge": SCHEDULED_BADGE,
            })
        first = False
        cursor = seg_end
    gap(horizon, None)
    return programmes


def _program_rows_for_entry(e: dict, epg, now: datetime) -> list:
    from apps.epg.models import ProgramData

    rows = []
    for p in programmes_for_entry(e, now):
        custom_properties = {
            "twitch_login": e["login"],
            "twitch_live": p["live"],
            "twitch_xmltv_live_tag": p["emit_live_tag"],
            # Dispatcharr's XMLTV output writer emits <live /> from the standard
            # custom-properties key named "live".  Keep the Twitcharr-specific
            # key above for diagnostics, but also populate the key consumed by
            # /output/epg so Emby/Jellyfin receive the flag.
            "live": p["emit_live_tag"],
            "twitch_viewers": e["viewer_count"] if p["live"] else 0,
            "twitch_display_name": e["display_name"],
            "twitch_game_name": p["category"],
            "twitch_stream_title": e.get("stream_title") or "",
            "twitch_scheduled": p["scheduled"],
            "twitch_badge": p.get("badge") or "",
            "twitch_url": e.get("twitch_url") or f"https://twitch.tv/{e['login']}",
        }
        if p.get("badge"):
            # Same convention as "live": Dispatcharr's /output/epg reads the
            # flag from the custom-properties key of the same name.
            custom_properties[p["badge"]] = True
        if p["icon"]:
            custom_properties["icon"] = p["icon"]
        rows.append(ProgramData(
            epg=epg,
            tvg_id=channel_tvg_id(e["login"]),
            start_time=p["start"],
            end_time=p["end"],
            title=p["title"],
            sub_title="",
            description=p["description"],
            custom_properties=custom_properties,
        ))
    return rows


@transaction.atomic
def upsert_db(entries: list[dict], data_dir: str, *, prune: bool = True) -> dict:
    """Write EPGData + ProgramData rows and link any pre-existing Channel.

    The Channel link step is what makes the guide appear instantly on the
    very first refresh: without it, channels created earlier in the same
    cycle have a NULL `epg_data_id` and the UI shows 'No guide'.
    """
    from apps.channels.models import Channel
    from apps.epg.models import EPGData, ProgramData

    source = get_or_create_epg_source(data_dir)
    now = djtz.now()
    seen_tvg_ids: set[str] = set()

    epg_rows: dict[str, EPGData] = {}
    for e in entries:
        tvg = channel_tvg_id(e["login"])
        seen_tvg_ids.add(tvg)
        epg, _ = EPGData.objects.update_or_create(
            tvg_id=tvg,
            epg_source=source,
            defaults={
                "name": e.get("channel_name") or e["display_name"],
                "icon_url": _db_safe_url(e.get("icon_url")),
            },
        )
        epg_rows[tvg] = epg

    # Wipe and rebuild programmes in bulk — guide is small (1 programme per
    # channel) and we always want the freshest title/game/viewer count.
    if epg_rows:
        ProgramData.objects.filter(epg__in=epg_rows.values()).delete()

    new_programs: list[ProgramData] = []
    for e in entries:
        epg = epg_rows.get(channel_tvg_id(e["login"]))
        if not epg:
            continue
        new_programs.extend(_program_rows_for_entry(e, epg, now))

    if new_programs:
        ProgramData.objects.bulk_create(new_programs, batch_size=500)

    # Link existing Channels to their EPGData (idempotent / safe to repeat).
    linked_channels = 0
    for tvg, epg in epg_rows.items():
        updated = (
            Channel.objects.filter(
                tvg_id=tvg,
                streams__custom_properties__owner="twitcharr",
            )
            .exclude(epg_data_id=epg.id)
            .update(epg_data=epg)
        )
        linked_channels += updated

    # Drop guide rows for channels that are no longer in the list
    # Skipped when Twitch did not answer for some logins this cycle: their
    # rows are missing from `entries` but the channels still exist.
    stale = EPGData.objects.filter(epg_source=source).exclude(tvg_id__in=seen_tvg_ids)
    stale_count = stale.count() if prune else 0
    if prune:
        stale.delete()

    source.status = "success"
    source.last_message = (
        f"Refreshed {len(epg_rows)} channels, {len(new_programs)} programmes"
        + (f", linked {linked_channels} channels" if linked_channels else "")
        + (f", removed {stale_count} stale" if stale_count else "")
    )
    source.updated_at = djtz.now()
    source.save(update_fields=["status", "last_message", "updated_at"])

    return {
        "channels": len(epg_rows),
        "programmes": len(new_programs),
        "linked_channels": linked_channels,
        "removed_stale": stale_count,
    }


@transaction.atomic
def link_channels_to_epg(entries: list[dict], data_dir: str) -> dict:
    """Immediately attach freshly-created Channel rows to Twitcharr EPGData."""
    from apps.channels.models import Channel
    from apps.epg.models import EPGData

    source = get_or_create_epg_source(data_dir)
    tvg_ids = [channel_tvg_id(e["login"]) for e in entries]
    if not tvg_ids:
        return {"linked_channels": 0, "checked_channels": 0}

    epg_rows = {
        row.tvg_id: row
        for row in EPGData.objects.filter(epg_source=source, tvg_id__in=tvg_ids)
    }
    linked_channels = 0
    for tvg, epg in epg_rows.items():
        linked_channels += (
            Channel.objects.filter(
                tvg_id=tvg,
                streams__custom_properties__owner="twitcharr",
            )
            .exclude(epg_data_id=epg.id)
            .update(epg_data=epg)
        )

    if linked_channels:
        source.last_message = f"Linked {linked_channels} channels to fresh Twitcharr guide data"
        source.updated_at = djtz.now()
        source.save(update_fields=["last_message", "updated_at"])

    return {
        "linked_channels": linked_channels,
        "checked_channels": len(tvg_ids),
    }


@transaction.atomic
def ensure_programs(entries: list[dict], data_dir: str) -> dict:
    """Self-heal: recreate programme rows that vanished during channel sync.

    Creating a Channel with EPG data makes Dispatcharr dispatch its
    `parse_programs_for_tvg_id` Celery task, which *deletes* every programme
    for that tvg_id before re-parsing the XMLTV file. If that task loses a
    race (file mid-rewrite, lock contention, worker error), the new channel
    sits with an empty guide until the next refresh cycle. This check runs
    after channel sync and instantly rebuilds any emptied guide from the
    entries already in memory.
    """
    from apps.epg.models import EPGData, ProgramData
    from django.db.models import Count

    by_tvg = {channel_tvg_id(e["login"]): e for e in entries}
    if not by_tvg:
        return {"programs_healed": 0}

    source = get_or_create_epg_source(data_dir)
    emptied = (
        EPGData.objects.filter(epg_source=source, tvg_id__in=list(by_tvg))
        .annotate(program_count=Count("programs"))
        .filter(program_count=0)
    )

    now = djtz.now()
    rows = [
        row
        for epg in emptied
        if epg.tvg_id in by_tvg
        for row in _program_rows_for_entry(by_tvg[epg.tvg_id], epg, now)
    ]
    if rows:
        ProgramData.objects.bulk_create(rows)
        logger.info("Healed %d channels whose guide rows were wiped mid-sync", len(rows))
    return {"programs_healed": len(rows)}
