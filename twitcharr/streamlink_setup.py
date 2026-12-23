"""Manages the StreamProfile / Channel / Stream / Logo / ChannelGroup rows
used to play Twitch streams via streamlink + the auto-updated streamlink-ttvlol.

Streams carry a custom_properties tag that also names the channel created for
them (`own_channels`): only those channels are ever changed or deleted.
Channels for logins that are no longer live (and 'show offline channels' is
OFF) are pruned each cycle so the lineup tracks the actual live state.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
from urllib.parse import urlencode

from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from . import ttvlol
from .epg import TVG_ID_PREFIX, channel_tvg_id, find_epg_source, lock_for_writing
from .files import write_if_changed

logger = logging.getLogger(__name__)

PROFILE_NAME = "Twitcharr (ad-free, low-latency)"
OUTPUT_PROFILE_NAME = "Twitcharr Emby AAC Video First"
OUTPUT_PROFILE_COMMAND = "ffmpeg"
MEDIA_SERVER_OUTPUT_FORMAT = "mpegts"
# Not with "nobuffer": it throws away what ffmpeg reads while it detects the
# format, so the first 2-4 s of picture were missing and the sound began up to
# 1.7 s before it (measured December 2026 with ffmpeg 6.1).
OUTPUT_PROFILE_PARAMETERS = (
    "-fflags +discardcorrupt+genpts "
    "-probesize 512K -analyzeduration 0 "
    "-i pipe:0 "
    "-map 0:v:0 -map 0:a:0? -sn -dn "
    "-c:v copy -c:a aac -b:a 192k -ac 2 "
    "-max_muxing_queue_size 4096 -flush_packets 1 "
    "-mpegts_flags +pat_pmt_at_frames+resend_headers+initial_discontinuity "
    "-f mpegts pipe:1"
)
OWNER_TAG = "twitcharr"
LEGACY_PLACEHOLDER_TVG_ID = "twitch._placeholder_"
MAX_DB_URL_LENGTH = 500
MAX_STREAM_PROFILE_PARAMETERS = 500
STREAMLINK_CONFIG_FILENAME = "twitcharr.streamlinkrc"
PLAYER_SETTINGS_FILENAME = "player.json"


# ---------------------------------------------------------------------------
# Stream profile
# ---------------------------------------------------------------------------

def streamlink_config_path(data_dir: str) -> str:
    return os.path.join(data_dir, STREAMLINK_CONFIG_FILENAME)


def _streamlink_version() -> tuple[int, ...] | None:
    try:
        from importlib.metadata import version

        return tuple(int(part) for part in re.findall(r"\d+", version("streamlink"))[:3])
    except Exception:
        return None


def _needs_disable_ads_flag(streamlink_version: tuple[int, ...] | None) -> bool:
    # Streamlink 7.5.0 always filters Twitch ads and deprecated the flag; newer
    # releases warn on every start. Keep it for older or unknown versions.
    return streamlink_version is None or streamlink_version < (7, 5)


def build_streamlink_config_lines(
    *,
    plugin_dirs: str,
    proxy_servers: str,
    player_type: str = "site",
) -> list[str]:
    """Return the long-lived Streamlink options written to the config file.

    No low-latency options: measured on 2026-11-24, the first megabyte then
    takes ~6.5 s instead of ~1.7 s, because Streamlink waits for new segments
    instead of starting with finished ones, and short stalls show.

    Without `plugin_dirs` (ttv.lol's Twitch plugin is missing, does not load,
    or the ad blocker is off) Streamlink plays with its own Twitch plugin. It
    does not know the ``twitch-proxy-...`` options and refuses to start with
    them.
    """
    lines: list[str] = [
        "loglevel=warning",
        "stdout",
        *([f"plugin-dir={plugin_dirs}"] if plugin_dirs else []),
        "http-timeout=10",
        "stream-segment-attempts=2",
        "stream-segment-timeout=6",
        "stream-timeout=20",
        # Dispatcharr containers usually do not have a usable browser. With
        # ttv.lol playlist proxies, Streamlink does not need client-integrity.
        "webbrowser=no",
        *(["twitch-disable-ads"] if _needs_disable_ads_flag(_streamlink_version()) else []),
        *(["twitch-proxy-playlist-fallback"] if plugin_dirs else []),
        # Twitch plays far fewer pre-roll ads for embedded players (measured
        # 2026-11-24: 0 of 24 starts with "embed", 3 of 9 with "site", 4 of 24
        # through ttv.lol proxies) while offering the same qualities.
        f"twitch-access-token-param=playerType={player_type}",
        "twitch-access-token-param=platform=web",
        "retry-streams=1",
        "retry-max=2",
        # Start ten finished segments behind live. The media server gets about
        # 20 s of video at once and can fill its start buffer right away instead
        # of waiting for it in real time (measured 2026-12-01 with Emby: cold
        # start 5.5-8 s instead of 14 s). Costs about 14 s extra delay to live.
        "hls-live-edge=10",
    ]
    if plugin_dirs and proxy_servers.strip():
        lines.append(f"twitch-proxy-playlist={proxy_servers.strip()}")
    return lines


def _write_streamlink_config(
    *,
    data_dir: str,
    proxy_servers: str,
    player_type: str = "site",
) -> str:
    path = streamlink_config_path(data_dir)
    lines = build_streamlink_config_lines(
        plugin_dirs=ttvlol.plugin_dir(data_dir) if proxy_servers.strip() and ttvlol.usable(data_dir) else "",
        proxy_servers=proxy_servers,
        player_type=player_type,
    )
    write_if_changed(path, "\n".join(lines) + "\n", secret="@" in proxy_servers)
    return path


def new_viewers_behind() -> float:
    """Dispatcharr's setting for how many seconds behind the newest data a new viewer starts."""
    try:
        from core.models import CoreSettings

        return float(CoreSettings.get_proxy_settings().get("new_client_behind_seconds", 6))
    except Exception as exc:
        logger.debug("Twitcharr could not read Dispatcharr's proxy settings: %s", exc)
        return 6.0


def write_player_settings(data_dir: str, *, adblock: bool, http_proxies: list[str], public_proxies: list[str],
                          behind: float) -> bool:
    """Settings the player reads at every stream start; True when the file changed.

    `public_proxies`: HTTP proxies of ttv.lol for ad breaks.
    `behind`: Dispatcharr lets a new viewer start so many seconds behind the newest data.
    """
    return write_if_changed(
        os.path.join(data_dir, PLAYER_SETTINGS_FILENAME),
        json.dumps({"version": 1, "adblock": bool(adblock), "http_proxies": list(http_proxies),
                    "public_proxies": list(public_proxies), "behind": behind}),
        secret="@" in "".join([*http_proxies, *public_proxies]),
    )


def build_streamlink_parameters(
    *,
    config_path: str,
    quality: str,
) -> str:
    """Return the short StreamProfile.parameters value stored in Dispatcharr."""
    parts: list[str] = [
        os.path.join(os.path.dirname(__file__), "streamlink_runner.py"),
        "--config", config_path,
        # Dispatcharr substitutes this at playback time.
        "{streamUrl}",
        quality or "best",
    ]
    parameters = " ".join(shlex.quote(p) for p in parts)
    if len(parameters) > MAX_STREAM_PROFILE_PARAMETERS:
        raise ValueError(
            "StreamProfile parameters are still too long for Dispatcharr "
            f"({len(parameters)} > {MAX_STREAM_PROFILE_PARAMETERS}). "
            "Use a shorter Twitcharr data directory."
        )
    return parameters


def get_or_create_stream_profile(
    *,
    data_dir: str,
    proxy_servers: str,
    quality: str,
    player_type: str = "site",
    auto_mbps: float | None = None,
):
    """Create or update the Twitcharr StreamProfile.

    `auto_mbps` is the last measured line capacity while Maximum quality is
    Automatic (0 without a measurement); it switches on the runner's
    measurement before each start, through a file next to the Streamlink
    config. None (fixed maximum) removes that file.
    """
    from core.models import StreamProfile

    from . import bandwidth

    config_path = _write_streamlink_config(
        data_dir=data_dir,
        proxy_servers=proxy_servers,
        player_type=player_type,
    )
    parameters = build_streamlink_parameters(config_path=config_path, quality=quality)
    try:
        bandwidth.ensure_auto_quality(os.path.dirname(config_path), auto_mbps)
    except OSError:
        logger.warning("Could not write the automatic quality file", exc_info=True)

    wanted = {"command": "python3", "parameters": parameters, "is_active": True, "locked": False}
    profile = StreamProfile.objects.filter(name=PROFILE_NAME).first()
    if profile is not None and all(getattr(profile, field) == value for field, value in wanted.items()):
        return profile  # unchanged: no database write on every scheduler tick
    profile, _ = StreamProfile.objects.update_or_create(name=PROFILE_NAME, defaults=wanted)
    return profile


def stream_profile_starts(data_dir: str) -> bool:
    """False when the StreamProfile is gone or starts another runner or another config file than ours."""
    from core.models import StreamProfile

    parameters = StreamProfile.objects.filter(name=PROFILE_NAME).values_list("parameters", flat=True).first()
    ours = build_streamlink_parameters(config_path=streamlink_config_path(data_dir), quality="best")
    return bool(parameters) and parameters.startswith(ours.removesuffix("best"))


def get_or_create_media_server_output_profile():
    """Create the Emby/Jellyfin-safe OutputProfile used by Twitcharr M3Us.

    Keep the existing profile ID, tuner URLs and AAC stereo policy. This
    shared profile may also be used by non-Twitch channels, so its audio
    normalization must remain independent of the Twitch input runner.
    """
    from core.models import OutputProfile

    wanted = {
        "command": OUTPUT_PROFILE_COMMAND,
        "parameters": OUTPUT_PROFILE_PARAMETERS,
        "is_active": True,
        "locked": False,
    }
    profile = OutputProfile.objects.filter(name=OUTPUT_PROFILE_NAME).first()
    if profile is not None and all(getattr(profile, field) == value for field, value in wanted.items()):
        return profile
    profile, _ = OutputProfile.objects.update_or_create(name=OUTPUT_PROFILE_NAME, defaults=wanted)
    return profile


def media_server_m3u_path(output_profile_id: int | str) -> str:
    query = urlencode({
        "tvg_id_source": "tvg_id",
        # Emby/Jellyfin Live TV is most reliable with MPEG-TS. Do not inherit
        # a Dispatcharr server/user default of fMP4 for media-server tuners.
        "output_format": MEDIA_SERVER_OUTPUT_FORMAT,
        "output_profile": output_profile_id,
    })
    return f"/output/m3u?{query}"


def media_server_hdhr_discover_path(output_profile_id: int | str) -> str:
    return f"/hdhr/output_profile/{output_profile_id}/discover.json"


def media_server_integration_info(output_profile_id: int | str) -> dict:
    """Return media-server paths plus the HDHR output-format safety status."""
    info = {
        "output_profile_id": output_profile_id,
        "media_server_output_format": MEDIA_SERVER_OUTPUT_FORMAT,
        "media_server_m3u_path": media_server_m3u_path(output_profile_id),
        "media_server_hdhr_discover_path": media_server_hdhr_discover_path(output_profile_id),
        "media_server_hdhr_safe": True,
    }
    try:
        from core.models import CoreSettings

        default_format = (CoreSettings.get_default_output_format() or "").strip().lower()
        info["dispatcharr_default_output_format"] = default_format or None
        info["dispatcharr_hdhr_output_profile_id"] = CoreSettings.get_hdhr_output_profile_id()
        if default_format and default_format != MEDIA_SERVER_OUTPUT_FORMAT:
            info["media_server_hdhr_safe"] = False
            info["media_server_hdhr_warning"] = (
                "Dispatcharr's default output format is not MPEG-TS. "
                "Use media_server_m3u_path for Emby/Jellyfin, or set Dispatcharr's "
                "default output format to mpegts before using the HDHomeRun URL."
            )
    except Exception as exc:
        logger.warning("Could not inspect Dispatcharr media-server defaults: %s", exc)
        info["media_server_hdhr_default_check"] = "unavailable"
    return info


# ---------------------------------------------------------------------------
# Channels & streams
# ---------------------------------------------------------------------------

def own_channels(channel_ids: dict[str, int] | None = None, *, first_run: bool = False) -> list:
    """The channels Twitcharr created, in the order of their ids, with two more attributes:

    `login`, and `recorded`: it has a recording or a recording rule in Dispatcharr's own DVR. Dispatcharr deletes both
    together with the channel, and with them the file of a recording that is running.

    Every stream of Twitcharr notes the id of the channel it was created with (0 = there is none). Both are written in
    one transaction and are part of the same backup, so the note is true after a crash and after a restore as well. A
    channel somebody made of the same stream is not Twitcharr's, whatever tvg_id and StreamProfile it has. Those two
    only decide for a streamer whose streams have no note, because they are from before version 1.5.0: then the oldest
    such channel is Twitcharr's.

    `channel_ids`: login -> id from the lineup memory, for a channel whose stream was deleted by hand.
    `first_run`: there is no such memory. Right after the update from 1.4, when no stream has a note, channels without
    a stream count as well.
    """
    from apps.channels.models import Channel, Recording, RecurringRecordingRule, Stream

    tags = [tag for tag in Stream.objects.filter(custom_properties__owner=OWNER_TAG).values_list(
        "custom_properties", flat=True) if tag.get("twitch_login")]
    with_stream = {tag["twitch_login"] for tag in tags}
    with_note = {tag["twitch_login"] for tag in tags if "channel_id" in tag}
    noted = {tag["channel_id"]: tag["twitch_login"] for tag in tags if tag.get("channel_id")}
    remembered = {
        channel_id: login for login, channel_id in (channel_ids or {}).items() if login not in with_stream
    }
    if first_run and tags and not with_note:
        before_1_5 = Q(tvg_id__startswith=TVG_ID_PREFIX)
    else:
        before_1_5 = Q(tvg_id__in=[channel_tvg_id(login) for login in with_stream - with_note])
    found = (
        Channel.objects.filter(
            Q(id__in=noted)
            | Q(id__in=remembered, tvg_id__startswith=TVG_ID_PREFIX)
            | before_1_5 & Q(stream_profile__name=PROFILE_NAME)
        )
        .annotate(
            recorded=Exists(Recording.objects.filter(channel=OuterRef("pk")))
            | Exists(RecurringRecordingRule.objects.filter(channel=OuterRef("pk")))
        )
        .select_related("logo")
        .order_by("id")
    )
    channels: list = []
    logins: set[str] = set()
    for channel in found:
        login = noted.get(channel.id)
        if login is None:
            login = channel.tvg_id.removeprefix(TVG_ID_PREFIX)
            if login in logins or remembered.get(channel.id, login) != login:
                continue
        logins.add(login)
        channel.login = login
        channels.append(channel)
    return channels


def _leaving(channels: list, stay: set[str], removed: set[str]) -> tuple[list, list]:
    """Channels outside the lineup (`stay`): those to delete, and those that stay for their recordings.

    With the streamers the user took out of the settings (`removed`) everything goes.
    """
    leaving = [c for c in channels if c.login not in stay]
    recorded = [c for c in leaving if c.recorded and c.login not in removed]
    return [c for c in leaving if c not in recorded], recorded


def _logo_for(channel_name: str, icon_url: str | None, known: dict):
    """The Logo row for `icon_url`; `known` (URL -> row) holds the ones read before."""
    from apps.channels.models import Logo

    if not icon_url:
        return None
    managed_name = f"Twitcharr: {channel_name}"
    logo = known.get(icon_url)
    if logo is None:
        logo, _ = Logo.objects.get_or_create(url=icon_url, defaults={"name": managed_name})
        known[icon_url] = logo
    if logo.name != managed_name and logo.name.startswith(("Twitcharr: ", "Twitch: ")):
        logo.name = managed_name
        logo.save(update_fields=["name"])
    return logo


def _db_safe_url(url: str | None) -> str | None:
    url = (url or "").strip()
    if not url:
        return None
    if len(url) > MAX_DB_URL_LENGTH:
        logger.warning("Skipping overlong logo URL for Dispatcharr DB (%d chars)", len(url))
        return None
    return url


def _channel_group(name: str):
    from apps.channels.models import ChannelGroup

    group, _ = ChannelGroup.objects.get_or_create(name=name)
    return group


def _channel_profiles_by_name() -> dict:
    """Lower-cased name -> ChannelProfile for every profile in Dispatcharr."""
    from apps.channels.models import ChannelProfile

    return {p.name.strip().lower(): p for p in ChannelProfile.objects.all()}


def _select_profiles(names: list[str], lookup: dict) -> tuple[list, list[str]]:
    """Resolve profile names (case-insensitive, '*' = all) to ChannelProfile rows.

    Returns (profiles, unknown_names). Unknown names are reported instead of
    auto-created so a typo cannot silently mint a new profile.
    """
    selected: dict[int, object] = {}
    unknown: list[str] = []
    for raw in names:
        name = (raw or "").strip()
        if not name:
            continue
        if name == "*":
            for profile in lookup.values():
                selected[profile.id] = profile
            continue
        profile = lookup.get(name.lower())
        if profile is None:
            if name not in unknown:
                unknown.append(name)
        else:
            selected[profile.id] = profile
    return list(selected.values()), unknown


def _changed_fields(obj, defaults: dict) -> list[str]:
    """Names of fields in `defaults` whose value differs from `obj`.

    Compares FK columns by id (attname) so the check never lazy-loads the
    related row just to compare it.
    """
    changed: list[str] = []
    for key, value in defaults.items():
        field = obj._meta.get_field(key)
        if field.is_relation:
            current = getattr(obj, field.attname)
            new = value.pk if value is not None else None
        else:
            current = getattr(obj, key)
            new = value
        if current != new:
            changed.append(key)
    return changed


def _custom_m3u_account():
    """Dispatcharr ships a built-in 'custom' M3UAccount for user-created streams.
    Channel.get_stream() requires every Stream to be linked to one — without it,
    playback returns 'No active profiles found'. We piggyback on this account.
    It is the user's too: a stream limit set there stays.
    """
    from apps.m3u.models import M3UAccount

    try:
        account = M3UAccount.get_custom_account()
    except M3UAccount.DoesNotExist:
        account, _ = M3UAccount.objects.get_or_create(
            name="custom",
            defaults={"is_active": True, "locked": True, "max_streams": 0},
        )

    if not account.is_active:
        account.is_active = True
        account.save(update_fields=["is_active"])

    _ensure_custom_account_profile(account)
    return account


def _ensure_custom_account_profile(account):
    from apps.m3u.models import M3UAccountProfile

    profile, _ = M3UAccountProfile.objects.get_or_create(
        m3u_account=account,
        is_default=True,
        defaults={
            "name": f"{account.name} Default",
            "max_streams": 0,
            "is_active": True,
            "search_pattern": "^(.*)$",
            "replace_pattern": "$1",
        },
    )
    if not profile.is_active:
        profile.is_active = True
        profile.save(update_fields=["is_active"])


def _next_channel_number(starting_from: float, used: set[float]) -> float:
    n = starting_from
    while n in used:
        n += 1
    return n


def _delete_legacy_placeholder() -> tuple[int, int]:
    """Remove placeholder rows created by older Twitcharr versions."""
    from apps.channels.models import Channel, Stream

    channels = Channel.objects.filter(tvg_id=LEGACY_PLACEHOLDER_TVG_ID)
    channel_count = channels.count()
    channels.delete()

    streams = Stream.objects.filter(
        custom_properties__owner=OWNER_TAG,
        custom_properties__is_placeholder=True,
    )
    stream_count = streams.count()
    streams.delete()

    try:
        from apps.epg.models import EPGData, ProgramData

        placeholder_epg = EPGData.objects.filter(tvg_id=LEGACY_PLACEHOLDER_TVG_ID)
        ProgramData.objects.filter(epg__in=placeholder_epg).delete()
        placeholder_epg.delete()
    except Exception:
        logger.exception("Legacy placeholder EPG cleanup failed (non-fatal)")

    return channel_count, stream_count


def sync_channels(
    entries: list[dict],
    *,
    data_dir: str,
    group_name: str,
    starting_channel_number: int,
    proxy_servers: str,
    quality: str,
    player_type: str = "site",
    profile_names: list[str] | None = None,
    keep: set[str] | frozenset[str] = frozenset(),
    removed: set[str] | frozenset[str] = frozenset(),
    numbers: dict[str, float] | None = None,
    channel_ids: dict[str, int] | None = None,
    auto_mbps: float | None = None,
) -> dict:
    """Create / update Channel + Stream rows for every entry.

    Idempotent: reads everything at once, compares, and writes only what
    differs. Twitcharr's channels for logins outside the current entry list are
    pruned (so toggling 'show offline' OFF actually removes those channels),
    except those in `keep`: Twitch gave no usable answer for them, they stay as
    they are. A channel with recordings in Dispatcharr's own DVR stays as well,
    unless the user took the streamer out of the settings (`removed`).

    `numbers` and `channel_ids` are what the lineup memory knows per login: the
    channel number a streamer had before, and the channel (see own_channels).

    `profile_names` (global setting) plus each entry's `profiles` list control
    Dispatcharr channel-profile membership: channels are added to those
    profiles with enabled=True. Membership is only ever *added* — a user who
    manually removed or disabled a channel in some profile keeps that choice.

    Returns counts plus a list of synced logins (for logging / UI), and for the
    lineup memory `lineup_rows`, login -> (channel id, number), `lineup_deleted`
    and `lineup_recorded`, the logins whose channel stays for its recordings.
    """
    stay = {e["login"] for e in entries} | set(keep)
    # Deleting a channel that is being watched stops its proxy session, which
    # may close the database connection. Inside the transaction below that
    # would abort the whole sync, so stop those sessions first.
    leaving, _ = _leaving(own_channels(channel_ids), stay, set(removed))
    _stop_proxy_sessions(_with_running_session(c.uuid for c in leaving))
    return _sync_channels(
        entries,
        data_dir=data_dir,
        group_name=group_name,
        starting_channel_number=starting_channel_number,
        profile_options={
            "proxy_servers": proxy_servers,
            "quality": quality,
            "player_type": player_type,
            "auto_mbps": auto_mbps,
        },
        profile_names=profile_names or [],
        stay=stay,
        removed=set(removed),
        numbers=numbers or {},
        channel_ids=channel_ids or {},
    )


@transaction.atomic
def _sync_channels(
    entries: list[dict],
    *,
    data_dir: str,
    group_name: str,
    starting_channel_number: int,
    profile_options: dict,
    profile_names: list[str],
    stay: set[str],
    removed: set[str],
    numbers: dict[str, float],
    channel_ids: dict[str, int],
) -> dict:
    from apps.channels.models import Channel, ChannelOverride, ChannelStream, Logo, Stream
    from apps.epg.models import EPGData

    lock_for_writing()
    profile = get_or_create_stream_profile(data_dir=data_dir, **profile_options)
    output_profile = get_or_create_media_server_output_profile()
    group = _channel_group(group_name)
    custom_account = _custom_m3u_account()

    # --- read -------------------------------------------------------------
    owned_streams = list(Stream.objects.filter(custom_properties__owner=OWNER_TAG).order_by("id"))
    placeholder_channels, placeholder_streams = 0, 0
    if any(s.custom_properties.get("is_placeholder") for s in owned_streams):
        placeholder_channels, placeholder_streams = _delete_legacy_placeholder()

    channels = own_channels(channel_ids)
    managed: dict[str, Channel] = {}
    for channel in channels:
        managed.setdefault(channel.login, channel)
    # Asked again: somebody may have pressed "Record" while Twitch was answering.
    stale_channels, recorded_channels = _leaving(channels, stay, removed)
    previous_logo_ids = {
        c.logo_id for c in channels if c.logo_id and c.logo.name.startswith(("Twitcharr: ", "Twitch: "))
    }
    stale_streams = {
        s.id: s.custom_properties.get("twitch_login") for s in owned_streams
        if s.custom_properties.get("twitch_login") not in stay and not s.custom_properties.get("is_placeholder")
    }
    streams_by_url: dict[str, Stream] = {}
    for stream in owned_streams:
        if stream.is_custom:
            streams_by_url.setdefault(stream.url, stream)
    channel_streams = set(
        ChannelStream.objects.filter(channel_id__in=[c.id for c in managed.values()]).values_list(
            "channel_id", "stream_id"
        )
    )
    source = find_epg_source(data_dir)
    epg_by_tvg = {
        row.tvg_id: row
        for row in EPGData.objects.filter(epg_source=source, tvg_id__in=[channel_tvg_id(e["login"]) for e in entries])
    } if source is not None else {}
    logos = {
        logo.url: logo
        for logo in Logo.objects.filter(
            url__in={e.get("icon_url_stable") or e["icon_url"] for e in entries} - {"", None}
        )
    }

    # Keep existing channel numbers stable across syncs. Renumbering caused
    # Emby/Jellyfin to show stale guide data on the channel that took over
    # a freed slot (e.g. with include_offline=False, B moving from 9001 to
    # 9000 inherits A's cached programme for a while). A streamer who comes
    # back online gets the old number again, so numbers of hidden offline
    # channels stay reserved. New entries get the next free number above
    # starting_channel_number, also free of the user's channel overrides.
    used_numbers = {float(n) for n in Channel.objects.values_list("channel_number", flat=True) if n is not None}
    used_numbers.update(
        float(n)
        for n in ChannelOverride.objects.filter(channel_number__isnull=False).values_list("channel_number", flat=True)
    )
    reserved_numbers = set(numbers.values())
    next_free_cursor = float(starting_channel_number)

    # --- delete what left the lineup --------------------------------------
    if stale_channels:
        Channel.objects.filter(id__in=[c.id for c in stale_channels]).delete()
    if stale_streams:
        # A channel that stays may play one of them: one with recordings, or one of the user's own.
        used = ChannelStream.objects.filter(stream_id__in=list(stale_streams)).values_list("stream_id", flat=True)
        for stream_id in used:
            stale_streams.pop(stream_id, None)
        Stream.objects.filter(id__in=list(stale_streams)).delete()

    # --- create and update --------------------------------------------------
    created_channels = 0
    updated_channels = 0
    created_streams = 0
    recounted_streams: list[Stream] = []
    rows: dict[str, tuple[int, float]] = {}
    for e in entries:
        login = e["login"]
        tvg = channel_tvg_id(login)
        channel_name = e.get("channel_name") or e["display_name"]
        channel = managed.get(login)

        # Logos must use the stable URL: cache-busted URLs change every cycle
        # and Logo.url is unique, so each refresh would mint a new Logo row.
        stable_icon_url = _db_safe_url(e.get("icon_url_stable") or e["icon_url"])
        logo = _logo_for(channel_name, stable_icon_url, logos)

        if channel is not None and channel.channel_number:
            number = float(channel.channel_number)
        elif numbers.get(login) and numbers[login] not in used_numbers:
            number = numbers[login]
        else:
            number = _next_channel_number(next_free_cursor, used_numbers | reserved_numbers)
            next_free_cursor = number + 1
        used_numbers.add(number)

        ch_defaults = {
            "name": channel_name,
            "channel_group": group,
            "tvg_id": tvg,
            "stream_profile": profile,
            "logo": logo,
            "channel_number": number,
        }
        if tvg in epg_by_tvg:
            ch_defaults["epg_data"] = epg_by_tvg[tvg]
        if channel is None:
            channel = Channel.objects.create(**ch_defaults)
            created_channels += 1
        else:
            changed = _changed_fields(channel, ch_defaults)
            if changed:
                for k in changed:
                    setattr(channel, k, ch_defaults[k])
                # update_fields keeps Dispatcharr's post_save signals accurate:
                # when 'epg_data' is in the list, core re-parses programmes for
                # this channel right away instead of waiting for the next cycle.
                channel.save(update_fields=changed)
                updated_channels += 1

        twitch_url = f"https://twitch.tv/{login}"
        stream_defaults = {
            "name": channel_name,
            "url": twitch_url,
            "logo_url": stable_icon_url,
            "tvg_id": tvg,
            "stream_profile": profile,
            "is_custom": True,
            "m3u_account": custom_account,
            "custom_properties": {
                "owner": OWNER_TAG,
                "twitch_login": login,
                "channel_id": channel.id,
                "twitch_live": bool(e.get("live")),
                "twitch_viewers": int(e.get("viewer_count") or 0),
            },
        }
        stream = streams_by_url.get(twitch_url)
        if stream is None:
            stream = Stream.objects.create(**stream_defaults)
            created_streams += 1
        else:
            changed = _changed_fields(stream, stream_defaults)
            for k in changed:
                setattr(stream, k, stream_defaults[k])
            if changed == ["custom_properties"]:
                recounted_streams.append(stream)  # viewer counts change on every sync
            elif changed:
                stream.save(update_fields=changed)

        if (channel.id, stream.id) not in channel_streams:
            # The order is only set here: the user may add backup streams.
            ChannelStream.objects.get_or_create(channel=channel, stream=stream, defaults={"order": 0})
        rows[login] = (channel.id, number)

    # Every stream of a streamer notes the channel, and also when there is none any more. There may be two: when somebody
    # has changed the address of one, Twitcharr has made another. One without a channel here stays for the user's channel.
    ours = {login: channel.id for login, channel in managed.items()} | {login: row[0] for login, row in rows.items()}
    for stream in owned_streams:
        login = stream.custom_properties.get("twitch_login")
        note = ours.get(login, stream.custom_properties.get("channel_id", 0))
        if login and stream.id not in stale_streams and stream.custom_properties.get("channel_id") != note:
            stream.custom_properties = {**stream.custom_properties, "channel_id": note}
            recounted_streams.append(stream)
    if recounted_streams:
        Stream.objects.bulk_update(recounted_streams, ["custom_properties"], batch_size=500)
    memberships_added, unknown_profiles = _add_profile_memberships(entries, profile_names, rows)
    used_logo_ids = {logo.id for logo in logos.values()}
    pruned_logos = _prune_owned_orphaned_logos(previous_logo_ids - used_logo_ids)

    message = f"Synced {len(rows)} Twitch channels."
    if unknown_profiles:
        message += (
            f" Unknown channel profiles ignored: {', '.join(unknown_profiles)}."
            " Create them in Dispatcharr first."
        )

    result = {
        "message": message,
        "channels_created": created_channels,
        "channels_updated": updated_channels,
        "channels_pruned": len(stale_channels) + placeholder_channels,
        "streams_created": created_streams,
        "streams_pruned": len(stale_streams) + placeholder_streams,
        "logos_pruned": pruned_logos,
        "channel_names": list(rows),
        "stream_profile_id": profile.id,
        **media_server_integration_info(output_profile.id),
        "channel_group_id": group.id,
        "profile_memberships_added": memberships_added,
        "lineup_rows": rows,
        "lineup_deleted": {c.login for c in stale_channels},
        "lineup_recorded": {c.login for c in recorded_channels},
    }
    if unknown_profiles:
        result["unknown_profiles"] = unknown_profiles
    return result


def _add_profile_memberships(
    entries: list[dict], global_names: list[str], rows: dict[str, tuple[int, float]]
) -> tuple[int, list[str]]:
    """Add the channels to their Dispatcharr channel profiles; returns (added, unknown names)."""
    from apps.channels.models import ChannelProfileMembership

    global_names = [name for name in global_names if (name or "").strip()]
    if not global_names and not any(e.get("profiles") for e in entries):
        return 0, []
    lookup = _channel_profiles_by_name()
    unknown: set[str] = set()
    wanted: set[tuple[int, int]] = set()
    for e in entries:
        profiles, not_found = _select_profiles(global_names + list(e.get("profiles") or []), lookup)
        unknown.update(not_found)
        wanted.update((profile.id, rows[e["login"]][0]) for profile in profiles)
    existing = set(
        ChannelProfileMembership.objects.filter(
            channel_id__in={channel_id for _, channel_id in wanted}
        ).values_list("channel_profile_id", "channel_id")
    )
    missing = sorted(wanted - existing)
    if missing:
        ChannelProfileMembership.objects.bulk_create(
            [
                ChannelProfileMembership(channel_profile_id=profile_id, channel_id=channel_id, enabled=True)
                for profile_id, channel_id in missing
            ],
            ignore_conflicts=True,
        )
    return len(missing), sorted(unknown)


def _logos_in_use(logo_ids: set[int]) -> set[int]:
    """Which of these logos any row still shows, per-channel overrides included."""
    from apps.channels.models import Logo

    used: set[int] = set()
    # include_hidden: ChannelOverride.logo has no reverse name on Logo.
    for relation in Logo._meta.get_fields(include_hidden=True):
        if relation.auto_created and not relation.concrete and relation.field.many_to_one:
            column = relation.field.attname
            rows = relation.related_model._base_manager.filter(**{f"{column}__in": logo_ids})
            used.update(rows.values_list(column, flat=True))
    return used


def _prune_owned_orphaned_logos(candidates: set[int]) -> int:
    """Delete orphaned logos that were demonstrably owned by Twitcharr.

    `candidates`: logos of managed channels that no entry uses any more.
    Capturing them before channel/logo updates lets category mode change
    artwork without leaking one Logo row per category. The second query finds
    the unmistakable cache-busted rows created by Twitcharr releases before
    1.3.0.
    """
    from apps.channels.models import Logo

    stale_ids = candidates | set(
        Logo.objects.filter(name__startswith="Twitch: ", url__contains="twarr_ts=").values_list("id", flat=True)
    )
    if stale_ids:
        stale_ids -= _logos_in_use(stale_ids)
    if stale_ids:
        Logo.objects.filter(id__in=stale_ids).delete()
        logger.info("Pruned %d orphaned Twitcharr logos", len(stale_ids))
    return len(stale_ids)


# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------

def _with_running_session(channel_uuids) -> list:
    """The channels Dispatcharr is streaming right now; all of them when that is unknown."""
    channel_uuids = list(channel_uuids)
    if not channel_uuids:
        return []
    try:
        from apps.proxy.live_proxy.redis_keys import RedisKeys
        from core.utils import RedisClient

        client = RedisClient.get_client()
        return [uuid for uuid in channel_uuids if client.exists(RedisKeys.channel_metadata(str(uuid)))]
    except Exception:
        logger.debug("Could not check for running channels", exc_info=True)
        return channel_uuids


def _stop_proxy_sessions(channel_uuids) -> int:
    channel_uuids = list(channel_uuids)
    if not channel_uuids:
        return 0
    try:
        from apps.proxy.live_proxy.services.channel_service import ChannelService
    except Exception:
        logger.exception("Could not load Dispatcharr proxy service before uninstall")
        return 0

    stopped = 0
    for channel_uuid in channel_uuids:
        try:
            ChannelService.stop_channel(str(channel_uuid))
            stopped += 1
        except Exception:
            logger.debug("No active proxy to stop for Twitcharr channel %s", channel_uuid)
    return stopped


def uninstall_managed_objects(data_dir: str, channel_ids: dict[str, int]) -> dict:
    """Delete everything Twitcharr created, but no stream that a channel of the user plays. `channel_ids`: see
    own_channels."""
    from apps.channels.models import Channel, ChannelStream, Logo, Stream
    from core.models import OutputProfile, StreamProfile

    streams = Stream.objects.filter(custom_properties__owner=OWNER_TAG)
    channels = Channel.objects.filter(id__in=[c.id for c in own_channels(channel_ids)])
    managed_logo_ids = set(
        channels.filter(
            Q(logo__name__startswith="Twitcharr: ") | Q(logo__name__startswith="Twitch: ")
        ).values_list("logo_id", flat=True)
    )
    # Dispatcharr's Channel pre-delete signal stops active proxy sessions. If
    # that happens inside Django's delete transaction, the proxy service may
    # close the current DB connection and abort the collector with
    # "Cannot open a new connection in an atomic block". Stop every managed
    # proxy first, in autocommit mode, so the signal becomes a harmless no-op.
    _stop_proxy_sessions(
        Channel.objects.filter(streams__custom_properties__owner=OWNER_TAG).distinct().values_list("uuid", flat=True)
    )
    channel_count = channels.count()
    channels.delete()
    used = ChannelStream.objects.filter(stream__custom_properties__owner=OWNER_TAG).values_list("stream_id", flat=True)
    kept = list(streams.filter(id__in=list(used)))
    for stream in kept:
        stream.custom_properties = {**stream.custom_properties, "channel_id": 0}
    Stream.objects.bulk_update(kept, ["custom_properties"], batch_size=500)
    streams = streams.exclude(id__in=[stream.id for stream in kept])
    stream_count = streams.count()
    streams.delete()

    profile_count = StreamProfile.objects.filter(name=PROFILE_NAME).delete()[0]
    output_profile_count = OutputProfile.objects.filter(name=OUTPUT_PROFILE_NAME).delete()[0]
    source = find_epg_source(data_dir)
    if source is not None:
        source.delete()

    unused_logo_ids = managed_logo_ids - _logos_in_use(managed_logo_ids) if managed_logo_ids else set()
    if unused_logo_ids:
        Logo.objects.filter(id__in=unused_logo_ids).delete()

    return {
        "channels_deleted": channel_count,
        "streams_deleted": stream_count,
        "stream_profile_deleted": profile_count,
        "output_profile_deleted": output_profile_count,
        "epg_source_deleted": int(source is not None),
        "logos_deleted": len(unused_logo_ids),
    }
