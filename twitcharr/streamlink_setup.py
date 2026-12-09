"""Manages the StreamProfile / Channel / Stream / Logo / ChannelGroup rows
used to play Twitch streams via streamlink + the auto-updated streamlink-ttvlol.

The plugin marks every object it owns with a custom_properties tag so it can
clean up safely on uninstall. Channels for logins that are no longer live (and
'show offline channels' is OFF) are pruned each cycle so the lineup tracks the
actual live state.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import threading
from urllib.parse import urlencode

from django.db import transaction

from . import ttvlol
from .epg import channel_tvg_id

logger = logging.getLogger(__name__)

PROFILE_NAME = "Twitcharr (ad-free, low-latency)"
OUTPUT_PROFILE_NAME = "Twitcharr Emby AAC Video First"
OUTPUT_PROFILE_COMMAND = "ffmpeg"
MEDIA_SERVER_OUTPUT_FORMAT = "mpegts"
OUTPUT_PROFILE_PARAMETERS = (
    "-fflags +discardcorrupt+genpts+nobuffer "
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
    low_latency: bool,
    fast_startup: bool = False,
    player_type: str = "site",
) -> list[str]:
    """Return the long-lived Streamlink options written to the config file.

    Twitcharr always writes the stable profile (``fast_startup=False``,
    ``low_latency=False``): measured on 2026-11-24, it delivers the first
    megabyte in ~1.7 s versus ~6.5 s for the aggressive live-edge-1 profile,
    because it starts with finished segments instead of waiting for new ones,
    and it rides out short stalls. Since 1.3.9 it starts ten segments back
    (``hls-live-edge=10``) so a media server's start buffer fills at once.
    The parameters remain for callers.
    """
    base_http_timeout = "5" if fast_startup else "10"
    base_segment_timeout = "4" if fast_startup else "6"
    base_stream_timeout = "10" if fast_startup else "20"
    base_segment_attempts = "1" if fast_startup else "2"

    lines: list[str] = [
        "loglevel=warning",
        "stdout",
        f"plugin-dir={plugin_dirs}",
        f"http-timeout={base_http_timeout}",
        f"stream-segment-attempts={base_segment_attempts}",
        f"stream-segment-timeout={base_segment_timeout}",
        f"stream-timeout={base_stream_timeout}",
        # Dispatcharr containers usually do not have a usable browser. With
        # ttv.lol playlist proxies, Streamlink does not need client-integrity.
        "webbrowser=no",
        *(["twitch-disable-ads"] if _needs_disable_ads_flag(_streamlink_version()) else []),
        "twitch-proxy-playlist-fallback",
        # Twitch plays far fewer pre-roll ads for embedded players (measured
        # 2026-11-24: 0 of 24 starts with "embed", 3 of 9 with "site", 4 of 24
        # through ttv.lol proxies) while offering the same qualities.
        f"twitch-access-token-param=playerType={player_type}",
        "twitch-access-token-param=platform=web",
        "retry-streams=1",
        "retry-max=2",
    ]
    if not low_latency:
        # Start ten finished segments behind live. The media server gets about
        # 20 s of video at once and can fill its start buffer right away instead
        # of waiting for it in real time (measured 2026-12-01 with Emby: cold
        # start 5.5-8 s instead of 14 s). Costs about 14 s extra delay to live.
        lines.append("hls-live-edge=10")
    if fast_startup:
        lines.extend([
            "hls-playlist-reload-attempts=2",
            "hls-playlist-reload-time=segment",
        ])
    if proxy_servers.strip():
        lines.append(f"twitch-proxy-playlist={proxy_servers.strip()}")
    if low_latency:
        lines.extend([
            "twitch-low-latency",
            f"hls-live-edge={1 if fast_startup else 2}",
            f"stream-segment-threads={4 if fast_startup else 3}",
            "hls-segment-stream-data",
        ])
    return lines


def _write_streamlink_config(
    *,
    data_dir: str,
    plugin_dirs: str,
    proxy_servers: str,
    low_latency: bool,
    fast_startup: bool,
    player_type: str = "site",
) -> str:
    os.makedirs(data_dir, exist_ok=True)
    path = streamlink_config_path(data_dir)
    lines = build_streamlink_config_lines(
        plugin_dirs=plugin_dirs,
        proxy_servers=proxy_servers,
        low_latency=low_latency,
        fast_startup=fast_startup,
        player_type=player_type,
    )
    content = "\n".join(lines) + "\n"
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == content:
                return path  # unchanged: no rewrite on every scheduler tick
    except OSError:
        pass
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)
    return path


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
    low_latency: bool,
    fast_startup: bool = False,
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

    plugin_dirs = ttvlol.plugin_dir(data_dir)
    config_path = _write_streamlink_config(
        data_dir=data_dir,
        plugin_dirs=plugin_dirs,
        proxy_servers=proxy_servers,
        low_latency=low_latency,
        fast_startup=fast_startup,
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


def get_or_create_media_server_output_profile():
    """Create the Emby/Jellyfin-safe OutputProfile used by Twitcharr M3Us.

    Keep the existing profile ID, tuner URLs and AAC stereo policy. This
    shared profile may also be used by non-Twitch channels, so its audio
    normalization must remain independent of the Twitch input runner.
    """
    from core.models import OutputProfile

    profile, _ = OutputProfile.objects.update_or_create(
        name=OUTPUT_PROFILE_NAME,
        defaults={
            "command": OUTPUT_PROFILE_COMMAND,
            "parameters": OUTPUT_PROFILE_PARAMETERS,
            "is_active": True,
            "locked": False,
        },
    )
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

def _logo_for(login: str, display_name: str, icon_url: str):
    from apps.channels.models import Logo

    icon_url = _db_safe_url(icon_url)
    if not icon_url:
        return None
    managed_name = f"Twitcharr: {display_name or login}"
    logo, created = Logo.objects.get_or_create(
        url=icon_url,
        defaults={"name": managed_name},
    )
    if not created and logo.name.startswith(("Twitcharr: ", "Twitch: ")) and logo.name != managed_name:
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
    """
    from apps.m3u.models import M3UAccount

    try:
        account = M3UAccount.get_custom_account()
    except M3UAccount.DoesNotExist:
        account, _ = M3UAccount.objects.get_or_create(
            name="custom",
            defaults={"is_active": True, "locked": True, "max_streams": 0},
        )

    if not account.is_active or account.max_streams != 0:
        account.is_active = True
        account.max_streams = 0
        account.save(update_fields=["is_active", "max_streams"])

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
    updates = []
    if not profile.is_active:
        profile.is_active = True
        updates.append("is_active")
    if profile.max_streams != 0:
        profile.max_streams = 0
        updates.append("max_streams")
    if updates:
        profile.save(update_fields=updates)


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


def _managed_logo_ids() -> set[int]:
    """Return only logos currently attached to channels owned by Twitcharr."""
    from apps.channels.models import Channel
    from django.db.models import Q

    return set(
        Channel.objects.filter(streams__custom_properties__owner=OWNER_TAG)
        .filter(Q(logo__name__startswith="Twitcharr: ") | Q(logo__name__startswith="Twitch: "))
        .exclude(logo_id__isnull=True)
        .values_list("logo_id", flat=True)
    )


@transaction.atomic
def sync_channels(
    entries: list[dict],
    *,
    data_dir: str,
    group_name: str,
    starting_channel_number: int,
    proxy_servers: str,
    quality: str,
    low_latency: bool,
    offline_icon_url: str = "",
    offline_program_icon_url: str = "",
    fast_startup: bool = False,
    player_type: str = "site",
    profile_names: list[str] | None = None,
    prune: bool = True,
    auto_mbps: float | None = None,
) -> dict:
    """Create / update Channel + Stream rows for every entry.

    Idempotent: re-running matches existing rows by Stream.url and Channel.tvg_id.
    Channels for logins outside the current entry list are pruned (so toggling
    'show offline' OFF actually removes those channels).

    `profile_names` (global setting) plus each entry's `profiles` list control
    Dispatcharr channel-profile membership: channels are added to those
    profiles with enabled=True. Membership is only ever *added* — a user who
    manually removed or disabled a channel in some profile keeps that choice.

    Returns counts plus a list of synced logins (for logging / UI).
    """
    from apps.channels.models import Channel, ChannelProfileMembership, ChannelStream, Stream

    profile = get_or_create_stream_profile(
        data_dir=data_dir,
        proxy_servers=proxy_servers,
        quality=quality,
        low_latency=low_latency,
        fast_startup=fast_startup,
        player_type=player_type,
        auto_mbps=auto_mbps,
    )
    output_profile = get_or_create_media_server_output_profile()
    group = _channel_group(group_name)
    custom_account = _custom_m3u_account()

    created_channels = 0
    updated_channels = 0
    created_streams = 0
    synced_logins: list[str] = []
    real_entries = list(entries)
    synced_tvg_ids: set[str] = {channel_tvg_id(e["login"]) for e in real_entries}
    legacy_placeholder_channels, legacy_placeholder_streams = _delete_legacy_placeholder()
    previously_managed_logo_ids = _managed_logo_ids()
    # Without a complete Twitch answer, missing entries are not "removed".
    pruned_channels, pruned_streams = _prune_unmanaged(synced_tvg_ids) if prune else (0, 0)
    pruned_channels += legacy_placeholder_channels
    pruned_streams += legacy_placeholder_streams

    global_profile_names = [p for p in (profile_names or []) if (p or "").strip()]
    wants_profiles = bool(global_profile_names) or any(e.get("profiles") for e in real_entries)
    profile_lookup = _channel_profiles_by_name() if wants_profiles else {}
    memberships_added = 0
    unknown_profiles: set[str] = set()

    # Prefetch every EPGData row for the upcoming tvg_ids in one query so we
    # can attach `epg_data` at Channel creation time. Without this, channels
    # are created with a NULL epg_data_id and then patched a few lines later,
    # which leaves a brief window where the UI shows the channel without its
    # guide data.
    epg_by_tvg: dict[str, "object"] = {}
    try:
        from apps.epg.models import EPGData

        all_tvg_ids = [channel_tvg_id(e["login"]) for e in real_entries]
        epg_by_tvg = {
            row.tvg_id: row
            for row in EPGData.objects.filter(tvg_id__in=all_tvg_ids)
        }
    except Exception:
        logger.exception("Could not prefetch EPGData rows; channels will be linked after creation")

    existing_channels = list(
        Channel.objects.filter(
            tvg_id__in=synced_tvg_ids,
            streams__custom_properties__owner=OWNER_TAG,
        ).distinct()
    )
    existing_by_tvg = {channel.tvg_id: channel for channel in existing_channels}

    # Keep existing channel numbers stable across syncs. Renumbering caused
    # Emby/Jellyfin to show stale guide data on the channel that took over
    # a freed slot (e.g. with include_offline=False, B moving from 9001 to
    # 9000 inherits A's cached programme for a while). New entries get the
    # next free slot above starting_channel_number; offline streamers leave
    # a numeric gap until they come back online.
    used_numbers: set[float] = set(
        Channel.objects.exclude(id__in=[channel.id for channel in existing_channels]).values_list(
            "channel_number", flat=True
        )
    )
    for ch in existing_channels:
        if ch.channel_number:
            used_numbers.add(float(ch.channel_number))

    next_free_cursor = float(starting_channel_number)

    for idx, e in enumerate(real_entries):
        login = e["login"]
        tvg = channel_tvg_id(login)
        channel_name = e.get("channel_name") or e["display_name"]

        twitch_url = f"https://twitch.tv/{login}"
        # Logos must use the stable URL: cache-busted URLs change every cycle
        # and Logo.url is unique, so each refresh would mint a new Logo row.
        stable_icon_url = e.get("icon_url_stable") or e["icon_url"]
        logo = _logo_for(login, channel_name, stable_icon_url)

        existing_for_number = existing_by_tvg.get(tvg)
        if existing_for_number and existing_for_number.channel_number:
            number = float(existing_for_number.channel_number)
        else:
            number = _next_channel_number(next_free_cursor, used_numbers)
            used_numbers.add(number)
            next_free_cursor = number + 1

        stream_defaults = {
            "name": channel_name,
            "url": twitch_url,
            "logo_url": _db_safe_url(stable_icon_url),
            "tvg_id": tvg,
            "stream_profile": profile,
            "is_custom": True,
            "m3u_account": custom_account,
            "custom_properties": {
                "owner": OWNER_TAG,
                "twitch_login": login,
                "twitch_live": bool(e.get("live")),
                "twitch_viewers": int(e.get("viewer_count") or 0),
            },
        }
        stream = Stream.objects.filter(
            url=twitch_url,
            is_custom=True,
            custom_properties__owner=OWNER_TAG,
        ).first()
        if stream:
            changed = _changed_fields(stream, stream_defaults)
            if changed:
                for k in changed:
                    setattr(stream, k, stream_defaults[k])
                stream.save(update_fields=changed)
        else:
            stream = Stream.objects.create(**stream_defaults)
            created_streams += 1

        epg_row = epg_by_tvg.get(tvg)
        ch_defaults = {
            "name": channel_name,
            "channel_group": group,
            "tvg_id": tvg,
            "stream_profile": profile,
            "logo": logo,
            "channel_number": number,
        }
        if epg_row is not None:
            ch_defaults["epg_data"] = epg_row
        channel = existing_by_tvg.get(tvg)
        if channel:
            changed = _changed_fields(channel, ch_defaults)
            if changed:
                for k in changed:
                    setattr(channel, k, ch_defaults[k])
                # update_fields keeps Dispatcharr's post_save signals accurate:
                # when 'epg_data' is in the list, core re-parses programmes for
                # this channel right away instead of waiting for the next cycle.
                channel.save(update_fields=changed)
                updated_channels += 1
        else:
            channel = Channel.objects.create(**ch_defaults)
            created_channels += 1

        ChannelStream.objects.update_or_create(
            channel=channel, stream=stream, defaults={"order": 0}
        )

        if wants_profiles:
            wanted, unknown = _select_profiles(
                global_profile_names + list(e.get("profiles") or []),
                profile_lookup,
            )
            unknown_profiles.update(unknown)
            for channel_profile in wanted:
                _, membership_created = ChannelProfileMembership.objects.get_or_create(
                    channel_profile=channel_profile,
                    channel=channel,
                    defaults={"enabled": True},
                )
                if membership_created:
                    memberships_added += 1

        synced_logins.append(login)

    pruned_logos = _prune_owned_orphaned_logos(previously_managed_logo_ids)

    message = f"Synced {len(synced_logins)} Twitch channels."
    if unknown_profiles:
        message += (
            f" Unknown channel profiles ignored: {', '.join(sorted(unknown_profiles))}."
            " Create them in Dispatcharr first."
        )

    result = {
        "message": message,
        "channels_created": created_channels,
        "channels_updated": updated_channels,
        "channels_pruned": pruned_channels,
        "streams_created": created_streams,
        "streams_pruned": pruned_streams,
        "logos_pruned": pruned_logos,
        "channel_names": synced_logins,
        "stream_profile_id": profile.id,
        **media_server_integration_info(output_profile.id),
        "channel_group_id": group.id,
        "profile_memberships_added": memberships_added,
    }
    if unknown_profiles:
        result["unknown_profiles"] = sorted(unknown_profiles)
        logger.warning("Twitcharr: unknown channel profiles ignored: %s", ", ".join(sorted(unknown_profiles)))
    return result


def _prune_unmanaged(keep_tvg_ids: set[str]) -> tuple[int, int]:
    """Delete managed Channels and Streams whose tvg_id isn't in `keep_tvg_ids`."""
    from apps.channels.models import Channel, Stream

    stale_channels = (
        Channel.objects.filter(streams__custom_properties__owner=OWNER_TAG)
        .exclude(tvg_id__in=keep_tvg_ids)
        .distinct()
    )
    channel_count = stale_channels.count()
    stale_channels.delete()

    stale_streams = Stream.objects.filter(
        custom_properties__owner=OWNER_TAG,
    ).exclude(tvg_id__in=keep_tvg_ids)
    stream_count = stale_streams.count()
    if stream_count:
        stale_streams.delete()

    return channel_count, stream_count


def _prune_owned_orphaned_logos(previously_managed_logo_ids: set[int]) -> int:
    """Delete orphaned logos that were demonstrably owned by Twitcharr.

    Capturing IDs before channel/logo updates lets category mode change artwork
    without leaking one Logo row per category. The second query removes the
    unmistakable cache-busted rows created by Twitcharr releases before 1.3.0.
    """
    from apps.channels.models import Logo

    owned = Logo.objects.filter(
        id__in=previously_managed_logo_ids,
        channels__isnull=True,
    )
    legacy = Logo.objects.filter(
        name__startswith="Twitch: ",
        url__contains="twarr_ts=",
        channels__isnull=True,
    )
    owned_ids = set(owned.values_list("id", flat=True))
    legacy_ids = set(legacy.values_list("id", flat=True))
    stale_ids = owned_ids | legacy_ids
    count = len(stale_ids)
    if count:
        Logo.objects.filter(id__in=stale_ids).delete()
        logger.info("Pruned %d orphaned Twitcharr logos", count)
    return count


# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------

def _stop_proxy_sessions(channel_uuids) -> int:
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


def uninstall_managed_objects() -> dict:
    from apps.channels.models import Channel, Stream
    from apps.epg.models import EPGSource
    from core.models import OutputProfile, StreamProfile
    from django.db.models import Q
    streams = Stream.objects.filter(custom_properties__owner=OWNER_TAG).distinct()
    stream_count = streams.count()

    channels = Channel.objects.filter(streams__custom_properties__owner=OWNER_TAG).distinct()
    channel_count = channels.count()
    managed_logo_ids = set(
        channels.filter(
            Q(logo__name__startswith="Twitcharr: ") | Q(logo__name__startswith="Twitch: ")
        ).exclude(logo_id__isnull=True).values_list("logo_id", flat=True)
    )
    # Dispatcharr's Channel pre-delete signal stops active proxy sessions. If
    # that happens inside Django's delete transaction, the proxy service may
    # close the current DB connection and abort the collector with
    # "Cannot open a new connection in an atomic block". Stop every managed
    # proxy first, in autocommit mode, so the signal becomes a harmless no-op.
    _stop_proxy_sessions(channels.values_list("uuid", flat=True))
    channels.delete()
    streams.delete()

    profile_count = StreamProfile.objects.filter(name=PROFILE_NAME).delete()[0]
    output_profile_count = OutputProfile.objects.filter(name=OUTPUT_PROFILE_NAME).delete()[0]

    from .epg import EPG_SOURCE_NAME

    source_count = EPGSource.objects.filter(name=EPG_SOURCE_NAME).delete()[0]

    from apps.channels.models import Logo

    logo_count = Logo.objects.filter(
        id__in=managed_logo_ids, channels__isnull=True
    ).delete()[0]

    return {
        "channels_deleted": channel_count,
        "streams_deleted": stream_count,
        "stream_profile_deleted": profile_count,
        "output_profile_deleted": output_profile_count,
        "epg_source_deleted": source_count,
        "logos_deleted": logo_count,
    }
