"""Twitcharr — Twitch live-TV plugin for Dispatcharr.

Combines:
  * an auto-updated streamlink-ttvlol twitch.py for proxy-aware low-latency playback
  * a continuously refreshed XMLTV guide (twitch2tuner-style)
  * direct Channel/Stream/EPGData rows in Dispatcharr — no manual M3U/EPG setup
  * Twitch channel discovery (game/top/search) directly inside the lineup field
  * coalesced Emby/Jellyfin guide refreshes on meaningful EPG changes
"""

from __future__ import annotations

import calendar
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)


def _forget_old_submodules() -> None:
    """Make every other Twitcharr module load fresh together with this one.

    Celery forks its worker processes. A child has the parent's modules but a
    new plugin manager that knows nothing about them: after an update it
    reloads plugin.py only and would run it with helper modules of the
    previous version. Only under the package name Dispatcharr's loader uses.
    """
    package = __package__ or ""
    if not package.startswith("_dispatcharr_plugin_"):
        return
    parent = sys.modules.get(package)
    for name in [n for n in sys.modules if n.startswith(f"{package}.") and n != __name__]:
        del sys.modules[name]
        # "from . import epg" looks at the package object first.
        with contextlib.suppress(AttributeError):
            delattr(parent, name.rpartition(".")[2])


def _use_dispatcharr_log_level() -> None:
    """Dispatcharr's workers leave the root logger at WARNING; its level belongs on our loggers."""
    try:
        from django.conf import settings as django_settings

        logging.getLogger(__package__ or __name__).setLevel(getattr(django_settings, "LOG_LEVEL", None) or "INFO")
    except Exception:
        logger.debug("Could not read Dispatcharr's log level", exc_info=True)


_forget_old_submodules()
_use_dispatcharr_log_level()


# ---------------------------------------------------------------------------
# Manifest / defaults
# ---------------------------------------------------------------------------

def _plugin_key() -> str:
    """Dispatcharr stores a plugin's settings under its folder name, written like this."""
    folder = os.path.basename(os.path.dirname(os.path.abspath(__file__)))
    return folder.replace(" ", "_").lower() or "twitcharr"


PLUGIN_KEY = _plugin_key()
GITHUB_REPO = "eliasbruno124-dev/Twitcharr"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_REPO}"
GITHUB_RAW_URL = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main"
DONATE_URL = "https://paypal.me/eliasbruno123"
OFFLINE_ARTWORK_URL = f"{GITHUB_RAW_URL}/twitcharr/assets/offline.png"
UPCOMING_ARTWORK_URL = f"{GITHUB_RAW_URL}/twitcharr/assets/upcoming.png"
# Fallback chains per maximum quality. High frame rates first: some streamers
# only offer HD at 60 fps, streams from 50 Hz regions at 50 fps (1080p50).
# Lower variants follow so a stream without the exact variant still starts;
# "best" is the last resort for streams that only offer their source quality.
MAX_QUALITY_CHAINS = {
    "1080p": "1080p60,1080p50,1080p,1080p30,720p60,720p50,720p,720p30,480p30,480p,360p30,360p,160p30,160p,best",
    "720p": "720p60,720p50,720p,720p30,480p30,480p,360p30,360p,160p30,160p,best",
    "480p": "480p30,480p,360p30,360p,160p30,160p,best",
}


# Built-in starting list; the project's public list is added at runtime.
DEFAULT_TTVLOL_PROXY_SERVERS = (
    "https://eu.luminous.dev,"
    "https://eu2.luminous.dev,"
    "https://lb-eu.cdn-perfprod.com,"
    "https://lb-eu2.cdn-perfprod.com"
)
# HTTP proxies of the same project for ad breaks, and when that was looked up. A list that was downloaded later knows better.
DEFAULT_PUBLIC_PROXIES = (
    "httpproxy://chromium.api.cdn-perfprod.com:2023",
    "httpproxy://firefox.api.cdn-perfprod.com:2023",
)
DEFAULT_PUBLIC_PROXIES_AT = calendar.timegm((2026, 12, 23, 0, 0, 0))
# Headroom above Twitch's advertised bitrate for adaptive quality.
BANDWIDTH_SAFETY_MARGIN_PCT = 50
DEFAULT_SETTINGS: dict[str, Any] = {
    "channel_group_name": "Twitch",
    "channel_profiles": "",
    "channel_name_prefix": "",
    "channel_name_suffix": "",
    "channel_name_overrides": "",
    "starting_channel_number": 9000,
    "data_dir": "",  # empty: _stable_data_dir()
    "include_offline": True,
    "offline_programmes": True,
    "show_schedule": True,
    "upcoming_lead_minutes": 30,
    "time_zone": "",
    "live_indicator_mode": "xmltv",
    "description_separator": r"\n",
    "channel_logo_mode": "profile",
    "programme_artwork": "category",
    "adblock": True,
    "public_proxies": True,
    "http_proxies": "",
    "github_updates": False,
    "max_quality": "auto",
    "connection_bandwidth_mbps": 0,
    "media_server_url": "",
    "media_server_api_key": "",
    "auto_record": "",
}

# The media server is refreshed only when the guide visibly changes. The one
# exception is data expiry: programmes are written for 24 hours, so an otherwise
# unchanged guide is re-read once before it would run out on the server.
MEDIA_SERVER_REFRESH_MAX_AGE_SECONDS = 20 * 60 * 60
MEDIA_SERVER_REFRESH_MIN_SPACING_SECONDS = 60
MEDIA_SERVER_REFRESH_RETRY_SECONDS = 5 * 60
# A guide refresh takes the media server seconds to minutes. One that is still
# running after this long, or whose fate stays unknown, is given up and repeated.
MEDIA_SERVER_RUN_MAX_SECONDS = 30 * 60
MEDIA_SERVER_RUN_UNKNOWN_SECONDS = 5 * 60
# Without a visible change, Dispatcharr's guide rows (viewer count, self-heal)
# are rewritten at most this often; Twitch itself is checked every tick.
FULL_SYNC_SECONDS = 10 * 60
# Dispatcharr re-reads the guide of a new channel in the background and can
# clear or replace its programmes while doing so. Watch for that this long.
HEAL_SECONDS = 2 * 60
# A new stream is in the media server's guide within a few minutes. A recording that still waits
# for its channel after the first time is reported, and tried again only this often from then on.
RECORDING_WAIT_SECONDS = 10 * 60
RECORDING_RETRY_SECONDS = 5 * 60


def _load_manifest() -> dict:
    try:
        with open(os.path.join(os.path.dirname(__file__), "plugin.json"), "r", encoding="utf-8") as f:
            return json.loads(f.read())
    except Exception:
        logger.exception("Could not load plugin.json")
        return {}


_MANIFEST = _load_manifest()
try:
    # Fingerprint of the running code, recorded with every scheduled refresh
    # so a stale module in a long-lived worker process is easy to spot.
    with open(__file__, "rb") as _source:
        _CODE_ID = hashlib.sha256(_source.read()).hexdigest()[:12]
except OSError:
    _CODE_ID = "unknown"


def _merge_defaults(settings: dict | None) -> dict:
    merged: dict[str, Any] = dict(DEFAULT_SETTINGS)
    for field in _MANIFEST.get("fields", []):
        field_id = field.get("id")
        if field_id and "default" in field:
            merged[field_id] = field.get("default")
    merged.update(settings or {})
    if _legacy_adblock_off(settings or {}):
        merged["adblock"] = False
    legacy_quality = _legacy_max_quality(settings or {})
    if legacy_quality:
        merged["max_quality"] = legacy_quality
    return merged


def _legacy_max_quality(raw: dict) -> str:
    """Maximum quality for a "Stream quality" value saved before v1.3.4."""
    if "max_quality" in raw:
        return ""
    value = str(raw.get("stream_quality") or "").strip().lower()
    if not value:
        return ""
    if value == "adaptive":
        return "auto"
    first = value.split(",", 1)[0].strip()
    if first in {"best", "source"} or first.startswith("1080"):
        return "1080p"
    if first.startswith("720"):
        return "720p"
    if first.startswith(("480", "360", "160", "worst", "audio")):
        return "480p"
    return "auto"


def _legacy_adblock_off(raw: dict) -> bool:
    """True when ad blocking was turned off with a setting of an earlier version.

    v1.3.4 had an on/off ttv.lol switch, earlier versions an emptied proxy
    field to turn proxies off; both "off" choices stay off.
    """
    if "adblock" in raw:
        return False
    if "ad_blocking" in raw:
        return str(raw.get("ad_blocking")).strip().lower() == "off"
    if "use_ttvlol" in raw:
        return str(raw.get("use_ttvlol")).strip().lower() in {"false", "0", "off", "no", ""}
    return str(raw.get("ttvlol_proxy_servers", "x")).strip() == ""


def _migrate_legacy_settings() -> bool:
    """Store settings that replace pre-1.3.4 fields, once.

    Dispatcharr fills missing fields with manifest defaults before actions
    run, so only the stored settings show whether the switch was ever set.
    Saving it makes the settings page, actions and scheduler agree.
    """
    try:
        from apps.plugins.models import PluginConfig

        cfg = PluginConfig.objects.filter(key=PLUGIN_KEY).first()
        if not cfg or not isinstance(cfg.settings, dict):
            return False
        changed = False
        legacy_quality = _legacy_max_quality(cfg.settings)
        if legacy_quality:
            _save_setting("max_quality", legacy_quality)
            logger.info("Twitcharr: stream quality from an earlier version became maximum quality %s", legacy_quality)
            changed = True
        if _legacy_adblock_off(cfg.settings):
            _save_setting("adblock", False)
            logger.info("Twitcharr: ad blocking switched off in an earlier version stays off")
            changed = True
        return changed
    except Exception:
        logger.debug("Twitcharr could not migrate legacy settings", exc_info=True)
    return False


def _text_setting(
    settings: dict,
    key: str,
    default: str = "",
    *,
    fallback_on_empty: bool = False,
) -> str:
    if key not in settings or settings.get(key) is None:
        return default
    value = str(settings.get(key)).strip()
    if fallback_on_empty and not value:
        return default
    return value


def _raw_text_setting(settings: dict, key: str, default: str = "") -> str:
    """Return text without trimming meaningful prefix/suffix whitespace."""
    value = settings.get(key, default)
    return default if value is None else str(value)


def _channel_name_templates(settings: dict) -> dict[str, str]:
    """Parse `login = TTV | {name}` per-channel display templates."""
    raw = _raw_text_setting(settings, "channel_name_overrides")
    templates: dict[str, str] = {}
    for line in raw.replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        separator = "=>" if "=>" in line else "="
        if separator not in line:
            continue
        login, template = line.split(separator, 1)
        login = login.strip().rstrip("/").rsplit("/", 1)[-1].lower()
        template = template.strip()
        if login.replace("_", "").isalnum() and "{name}" in template:
            templates[login] = template
    return templates


def _bool_setting(settings: dict, key: str, default: bool = False) -> bool:
    value = settings.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on", "enabled"}:
            return True
        if normalized in {"0", "false", "no", "n", "off", "disabled", ""}:
            return False
    return bool(value)


def _int_setting(
    settings: dict,
    key: str,
    default: int,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    try:
        value = int(float(settings.get(key, default)))
    except (TypeError, ValueError):
        value = default
    if min_value is not None:
        value = max(min_value, value)
    if max_value is not None:
        value = min(max_value, value)
    return value


def _float_setting(settings: dict, key: str, default: float) -> float:
    try:
        return float(settings.get(key, default))
    except (TypeError, ValueError):
        return default


def _adblock(settings: dict) -> bool:
    return _bool_setting(settings, "adblock", True)


def _uses_ttvlol(settings: dict) -> bool:
    """Whether any server of the ttv.lol project may be asked, by the player, by Streamlink or by a test."""
    return _adblock(settings) and _bool_setting(settings, "public_proxies", True)


def _asks_github(settings: dict) -> bool:
    """Whether Twitcharr renews its lists and the ttv.lol plugin by itself, or only when a button is pressed.

    The rules of Dispatcharr's plugin catalog want the user to agree to such requests: a missing value means no.
    """
    return _bool_setting(settings, "github_updates", False)


def _player_type(settings: dict) -> str:
    # Used for direct requests: the embed-player switch and ttv.lol's own
    # fallback. Twitch plays far fewer ads for embedded players.
    return "embed" if _adblock(settings) else "site"


def _base_proxies(settings: dict) -> list[str]:
    """Built-in proxies plus any list saved by earlier versions' proxy field."""
    proxies = _proxy_list(DEFAULT_TTVLOL_PROXY_SERVERS)
    for url in _proxy_list(str(settings.get("ttvlol_proxy_servers") or "")):
        if url not in proxies:
            proxies.append(url)
    return proxies


def _proxy_servers(settings: dict) -> str:
    """Proxies used before the first measurement (empty: ttv.lol is off)."""
    return ",".join(_base_proxies(settings)) if _uses_ttvlol(settings) else ""


PROXY_RANK_INTERVAL_SECONDS = 60 * 60
MAX_RANKED_PROXIES = 6
MAX_HTTP_PROXIES = 5
MAX_PUBLIC_PROXIES = 4
_HTTP_PROXY_ADDRESS = re.compile(r"(?:[A-Za-z0-9._-]{1,253}|\[[0-9A-Fa-f:.]{2,45}\]):(\d{1,5})")


def _proxy_list(csv: str) -> list[str]:
    return [u.strip() for u in (csv or "").split(",") if u.strip()]


def _is_http_proxy(url: str) -> bool:
    return url.lower().startswith("httpproxy://")


def _redact_proxy(url: str) -> str:
    """The proxy address without user name and password, for logs, messages and the state file."""
    scheme, separator, address = url.partition("://")
    if not separator:
        scheme, address = "", url
    return f"{scheme}{separator}{address.rsplit('@', 1)[-1]}"


def _http_proxies(settings: dict) -> tuple[list[str], list[str]]:
    """The user's own HTTP proxies, ready for use, and a warning per unusable entry.

    A warning names the entry by its position only: it may hold a password.
    """
    proxies: list[str] = []
    warnings: list[str] = []
    entries = [entry for entry in re.split(r"[,\s]+", _text_setting(settings, "http_proxies")) if entry]
    for position, entry in enumerate(entries, start=1):
        scheme, separator, rest = entry.partition("://")
        if not separator:
            scheme, rest = "http", entry
        credentials, at, address = rest.rstrip("/").rpartition("@")
        match = _HTTP_PROXY_ADDRESS.fullmatch(address)
        if scheme.lower() != "http" or not match or not 0 < int(match.group(1)) <= 65535:
            warnings.append(f"HTTP proxy {position} is ignored: write it as http://user:password@host:port.")
            continue
        user, colon, password = credentials.partition(":")
        login = "".join((quote(unquote(user), safe=""), colon, quote(unquote(password), safe=""), at))
        proxy = f"http://{login}{address}"
        if proxy not in proxies:
            proxies.append(proxy)
    if len(proxies) > MAX_HTTP_PROXIES:
        warnings.append(f"Only the first {MAX_HTTP_PROXIES} HTTP proxies are used.")
    return proxies[:MAX_HTTP_PROXIES], warnings


def _public_proxies(settings: dict) -> list[str]:
    """ttv.lol's HTTP proxies for ad breaks, as the player wants them: those that answered last time first.

    Nothing is downloaded here, see _renew_lists.
    """
    proxies = [url for url in _candidate_proxies(settings) if _is_http_proxy(url)]
    results = _load_schedule_state(settings).get("last_proxy_rank_result")
    places = {str(result.get("url")): (0 if result.get("status") == "ok" else 2, place)
              for place, result in enumerate(results if isinstance(results, list) else []) if isinstance(result, dict)}
    proxies.sort(key=lambda url: places.get(_redact_proxy(url), (1, 0)))
    return [f"http://{url.partition('://')[2]}" for url in proxies[:MAX_PUBLIC_PROXIES]]


def _proxy_rank_key(settings: dict) -> str:
    # The measured order belongs to these inputs; changing them invalidates it.
    # Hashed, because a proxy saved by an earlier version may hold a password.
    return hashlib.sha256(",".join(_base_proxies(settings)).encode("utf-8")).hexdigest()[:16]


def _effective_proxy_servers(settings: dict) -> str:
    """The ttv.lol proxies Streamlink gets: the last measured order, if any.

    With ttv.lol turned off Streamlink gets no proxy and plays from Twitch
    directly. Until a measurement exists the built-in list applies.
    """
    if not _uses_ttvlol(settings):
        return ""
    fallback = _proxy_servers(settings)
    try:
        state = _load_schedule_state(settings)
    except Exception:
        return fallback
    ranked = state.get("proxy_order")
    if state.get("proxy_rank_key") != _proxy_rank_key(settings) or not isinstance(ranked, list) or not ranked:
        return fallback
    # The state file holds the order without credentials.
    full = {_redact_proxy(url): url for url in _base_proxies(settings)}
    return ",".join(full.get(str(url), str(url)) for url in ranked)


def _proxy_rank_due(settings: dict, state: dict, now: float) -> bool:
    """Once an hour. Sooner while there is no order yet, but less and less often when no server answers."""
    if not _uses_ttvlol(settings):
        return False
    wait = PROXY_RANK_INTERVAL_SECONDS
    if state.get("proxy_rank_key") != _proxy_rank_key(settings):
        wait = min(wait, SCHEDULER_POLL_SECONDS * 2 ** (1 + min(_failed_rankings(state), 10)))
    return _due(state.get("last_proxy_rank"), wait, now)


def _failed_rankings(state: dict) -> int:
    failed = state.get("proxy_rank_failed")
    return failed if isinstance(failed, int) and failed > 0 else 0


def _proxy_order(base: list[str], results: list[dict]) -> list[str]:
    """Best-first proxy list for Streamlink from a ranking.

    streamlink-ttvlol walks the list until one proxy returns a playlist and
    then falls back to Twitch itself. Playlist proxies (https://) fail with an
    error it catches, so dead ones only cost time. An HTTP proxy that fails
    raises an error it does not catch: the stream start fails and the fallback
    never runs. HTTP proxies are therefore only listed when no playlist proxy
    works, as the one ad-free option left.
    """
    ok = [r["url"] for r in results if r.get("status") == "ok"]
    playlist_ok = [u for u in ok if not _is_http_proxy(u)][:MAX_RANKED_PROXIES]
    untested = [r["url"] for r in results if r.get("status") == "untested" and r["url"] in base]
    if playlist_ok:
        head = playlist_ok + untested
    else:
        head = [u for u in ok if _is_http_proxy(u)][:2] + untested
    # Built-in playlist proxies that failed stay at the end: they come back on
    # their own once they work again and cost nothing while others work.
    tail = [u for u in base if u not in head and not _is_http_proxy(u)]
    return head + tail


def _candidate_proxies(settings: dict) -> list[str]:
    """Every server of the ttv.lol project that is known: the built-in ones and the list as it was downloaded last."""
    from . import ttvlol

    if not _uses_ttvlol(settings):
        return []
    data_dir = _data_dir(settings)
    listed = ttvlol.listed_proxies(data_dir)
    if not listed or ttvlol.proxies_listed_at(data_dir) < DEFAULT_PUBLIC_PROXIES_AT:
        listed += DEFAULT_PUBLIC_PROXIES
    return list(dict.fromkeys([*_base_proxies(settings), *listed]))


def _rank_proxies(settings: dict) -> dict:
    """Measure the ttv.lol proxies against a live channel, best first.

    They belong to strangers, so the channel is one of the biggest at Twitch
    and none of the user's. Rewrites only the files that are read at every
    stream start; running streams keep their proxy. When no proxy works
    (network trouble), the order stays as it is.
    """
    from . import diagnostics

    with _schedule_state(settings) as state:
        state["last_proxy_rank"] = int(time.time())  # also after an error: no attempt on every tick
        failed = _failed_rankings(state)
        state["proxy_rank_failed"] = failed + 1  # until it has worked
    channels = _twitch_client(settings).top_streams(3)
    if not channels:
        return {"status": "skipped", "reason": "Twitch names no live channel"}
    base = _base_proxies(settings)
    candidates = _candidate_proxies(settings)
    before = _effective_proxy_servers(settings)
    # Another one after a failure: this one may be blocked in the country of the proxies.
    channel = channels[failed % len(channels)]
    results = diagnostics.rank_playlist_proxies(",".join(candidates), channel, timeout=5.0)
    for r in results:
        r["source"] = "built-in" if r["url"] in base else "ttv.lol list"
    with _schedule_state(settings) as state:
        state["last_proxy_rank_result"] = [_public_proxy_result(r) for r in results]
        working = [r["url"] for r in results if r.get("status") == "ok"]
        if working:
            state["proxy_order"] = [_redact_proxy(url) for url in _proxy_order(base, results)]
            state["proxy_rank_key"] = _proxy_rank_key(settings)
        if not all(_is_http_proxy(url) for url in working):  # they answer whatever the channel is
            state.pop("proxy_rank_failed", None)
    after = _effective_proxy_servers(settings)
    order = [_redact_proxy(url) for url in _proxy_list(after)]
    _write_player_files_anew()
    if after != before:
        logger.info("Twitcharr ttv.lol proxy order: %s", ", ".join(order))
    return {"status": "ok", "order": order, "changed": after != before}


def _public_proxy_result(result: dict) -> dict:
    """A probe result without credentials; error texts can repeat the whole address."""
    url = _redact_proxy(result["url"])
    public = {**result, "url": url}
    if url != result["url"]:
        public.pop("message", None)
    return public


def _write_player_files(settings: dict) -> None:
    """Update the files every stream start reads: Streamlink options and player settings."""
    from . import streamlink_setup

    data_dir = _data_dir(settings)
    streamlink_setup.write_streamlink_config(
        data_dir,
        proxy_servers=_effective_proxy_servers(settings),
        player_type=_player_type(settings),
    )
    streamlink_setup.write_player_settings(
        data_dir,
        adblock=_adblock(settings),
        http_proxies=_http_proxies(settings)[0] if _adblock(settings) else [],
        public_proxies=_public_proxies(settings),
        behind=streamlink_setup.new_viewers_behind(),
    )


def _write_player_files_anew() -> None:
    """After a wait for Twitch or a download: a switch may have been turned meanwhile."""
    config = _enabled_config()
    if config:
        _write_player_files(config[1])


def _artwork_url(address: str) -> str:
    """Address of a fixed picture; changes only with a new version."""
    return f"{address}?v={str(_MANIFEST.get('version') or '').strip() or '1'}"


# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------


def _load_settings() -> dict:
    try:
        from apps.plugins.models import PluginConfig

        cfg = PluginConfig.objects.filter(key=PLUGIN_KEY).first()
        if cfg:
            return _settings_of(cfg)
    except Exception:
        logger.exception("Failed to load plugin settings from DB")
    return _merge_defaults({})


def _settings_of(cfg) -> dict:
    stored = cfg.settings if isinstance(cfg.settings, dict) else {}
    if (_legacy_adblock_off(stored) or _legacy_max_quality(stored)) and _migrate_legacy_settings():
        cfg.refresh_from_db()
        stored = cfg.settings
    return _merge_defaults(stored)


def _enabled_config() -> tuple[int, dict] | None:
    """(row id, settings) for the scheduler; None while the plugin is disabled or once it is deleted.

    Dispatcharr deletes its files first, then its data, and other processes see the row until the very end. A check in
    between would write the data again, passwords included.
    Database errors are raised: default settings would look like an emptied
    channel list.
    """
    from apps.plugins.models import PluginConfig

    if not os.path.exists(__file__):
        return None
    cfg = PluginConfig.objects.filter(key=PLUGIN_KEY, enabled=True).first()
    return (cfg.id, _settings_of(cfg)) if cfg else None


def _save_setting(key: str, value: Any) -> None:
    from django.db import transaction

    from apps.plugins.models import PluginConfig

    # Lock the row like Dispatcharr's own settings save, so a settings form
    # saved at the same moment cannot overwrite this value or vice versa.
    with transaction.atomic():
        cfg = PluginConfig.objects.select_for_update().get(key=PLUGIN_KEY)
        settings = dict(cfg.settings or {})
        settings[key] = value
        cfg.settings = settings
        cfg.save(update_fields=["settings", "updated_at"])


# Up to 1.4.5. In Dispatcharr's all-in-one image this folder is on no volume:
# it was lost with every container update, and separate containers did not share it.
LEGACY_DATA_DIR = "/app/data/plugins/twitcharr"
_LEGACY_FILES = (
    "ttvlol-proxies.txt", "proxy_state.json", "auto_quality.json", "schedule_cache.json", "twitch.xmltv",
    "streamlink_plugins/twitch.py", "streamlink_plugins/.state.json",
)
_stable_dir_ready = ""


def _data_dir(settings: dict) -> str:
    raw = (settings.get("data_dir") or "").strip()
    if not raw or os.path.normpath(raw) == LEGACY_DATA_DIR:
        return _stable_data_dir(LEGACY_DATA_DIR)
    plugin_dir = os.path.dirname(os.path.abspath(__file__))
    if os.path.commonpath((plugin_dir, os.path.abspath(raw))) == plugin_dir:
        # An update of the plugin replaces its folder, and everything Twitcharr knew was gone.
        return _stable_data_dir(raw)
    return raw  # chosen by the user


def _stable_data_dir(old: str) -> str:
    """`_data/<plugin>` next to the plugin folders: survives container and plugin updates.

    The same folder as context["data_dir"] on Dispatcharr >= 0.34. Built here
    because the scheduler gets no context and older versions pass none. What an
    earlier version left in the folder `old` is taken over once.
    """
    global _stable_dir_ready
    plugin_dir = os.path.dirname(os.path.abspath(__file__))
    target = os.path.join(os.path.dirname(plugin_dir), "_data", PLUGIN_KEY)
    if _stable_dir_ready == target and os.path.isdir(target):
        return target
    if not os.path.isdir(target):
        os.makedirs(target, exist_ok=True)
        _give_to_plugin_owner(target)
    state = os.path.join(target, STATE_FILENAME)
    if os.path.exists(os.path.join(old, STATE_FILENAME)) and not os.path.exists(state):
        try:
            with _file_lock(os.path.join(target, ".move.lock"), 10):
                if not os.path.exists(state):  # another process was faster
                    _copy_legacy_data(old, target)
        except OSError:
            logger.warning("Twitcharr could not take over its data from %s", old, exc_info=True)
    _stable_dir_ready = target
    return target


def _give_to_plugin_owner(folder: str) -> None:
    """With separate containers Celery runs as root, but the streams, which also write here, do not."""
    if os.geteuid() != 0:
        return
    try:
        owner = os.stat(os.path.dirname(os.path.abspath(__file__)))
        for path in (folder, os.path.dirname(folder)):
            if os.stat(path).st_uid == 0:
                os.chown(path, owner.st_uid, owner.st_gid)
    except OSError:
        logger.debug("Could not change the owner of %s", folder, exc_info=True)


def _copy_legacy_data(source: str, target: str) -> None:
    """Copy, never move: streams that are playing still read the old folder."""
    import shutil

    from .files import read_json, write_text

    for name in _LEGACY_FILES:
        old, new = os.path.join(source, name), os.path.join(target, name)
        if os.path.isfile(old):
            os.makedirs(os.path.dirname(new), exist_ok=True)
            partial = f"{new}.{os.getpid()}.tmp"
            shutil.copy2(old, partial)  # with its date: that of the proxy list says how old it is
            os.chmod(partial, 0o644)
            os.replace(partial, new)
    state = read_json(os.path.join(source, STATE_FILENAME))
    for key in (
        # The next check writes the new paths into StreamProfile, config and EPG source.
        "last_synced_fingerprint", "last_live_check", "last_epg_refresh",
        # May hold credentials of a proxy; measured again within a minute.
        "proxy_order", "proxy_rank_key", "last_proxy_rank", "last_proxy_rank_result",
        # Replaced by lineup.json.
        "offline_pending", "offline_pending_since", "last_live_logins",
    ):
        state.pop(key, None)
    write_text(os.path.join(target, STATE_FILENAME), json.dumps(state))  # last: marks the copy as complete
    logger.info("Twitcharr copied its data from %s to %s", source, target)


def _twitch_client(_settings: dict):
    from .twitch_api import TwitchClient

    return TwitchClient()


def _profile_names(settings: dict) -> list[str]:
    """Global channel-profile names from settings (comma-separated, '*' = all)."""
    raw = _text_setting(settings, "channel_profiles")
    return [p.strip() for p in raw.split(",") if p.strip()]


def _max_quality(settings: dict) -> str:
    mode = _text_setting(settings, "max_quality", "auto", fallback_on_empty=True).strip().lower()
    return mode if mode == "auto" or mode in MAX_QUALITY_CHAINS else "auto"


def _resolve_stream_quality(settings: dict) -> str:
    """Return the quality chain passed to Streamlink.

    "auto" picks the highest Twitch variant the last measured connection can
    carry; a fixed maximum uses its fallback chain. Streamlink takes the first
    variant of the chain the stream offers. In auto mode the runner measures
    again right before each start and replaces this chain.
    """
    mode = _max_quality(settings)
    if mode != "auto":
        return MAX_QUALITY_CHAINS[mode]

    from . import bandwidth

    return bandwidth.quality_chain_for_bandwidth(
        _measured_capacity_mbps(settings), safety_margin_pct=BANDWIDTH_SAFETY_MARGIN_PCT
    )


def _measured_capacity_mbps(settings: dict) -> float:
    """Line capacity from the newest measurement; the saved setting is the fallback."""
    try:
        measured = float(_load_schedule_state(settings).get("last_bandwidth_mbps") or 0)
        if measured > 0:
            return measured
    except Exception as exc:
        logger.debug("Could not load the last measured bandwidth: %s", exc)
    return _float_setting(settings, "connection_bandwidth_mbps", 0)


def _auto_quality_mbps(settings: dict) -> float | None:
    """Capacity handed to the stream runner; None while a fixed maximum is set."""
    if _max_quality(settings) != "auto":
        return None
    return _measured_capacity_mbps(settings)


def _playing_logins() -> set[str] | None:
    """Twitch logins with a running Dispatcharr stream; None if unknown."""
    try:
        from apps.channels.models import Channel
        from apps.proxy.live_proxy.redis_keys import RedisKeys
        from core.utils import RedisClient

        client = RedisClient.get_client()
        rows = (
            Channel.objects.filter(streams__custom_properties__owner="twitcharr", tvg_id__startswith="twitch.")
            .values_list("uuid", "tvg_id")
            .distinct()
        )
        return {
            str(tvg_id)[len("twitch."):].lower()
            for uuid, tvg_id in rows
            if client.exists(RedisKeys.channel_metadata(str(uuid)))
        }
    except Exception:
        logger.debug("Could not check for running Twitch channels", exc_info=True)
        return None


def _bandwidth_check_due(settings: dict, state: dict) -> bool:
    """Only the very first measurement is scheduled; later ones run before each stream start."""
    if _max_quality(settings) != "auto":
        return False
    return not state.get("last_bandwidth_at")


def _record_bandwidth(settings: dict, result) -> dict:
    """Store a measurement as line capacity: what was free plus what Twitcharr streams use.

    Streams that play during the measurement share the line with it, so the
    probe only sees the spare part. Their bitrate (from the variant each
    runner reported) is added back.
    """
    from . import bandwidth

    data_dir = _data_dir(settings)
    running = bandwidth.running_streams(data_dir)
    running_mbps = bandwidth.running_streams_mbps(running)
    capacity = round(result.mbps + running_mbps, 2)
    with _schedule_state(settings) as state:
        state.update({
            "last_bandwidth_mbps": capacity,
            "last_bandwidth_at": int(time.time()),
        })
    if _max_quality(settings) == "auto":
        bandwidth.write_auto_quality(data_dir, capacity, safety_margin_pct=BANDWIDTH_SAFETY_MARGIN_PCT)
    return {"capacity_mbps": capacity, "free_mbps": round(result.mbps, 2),
            "running_streams": len(running), "running_mbps": round(running_mbps, 2)}


# ---------------------------------------------------------------------------
# Asking Twitch and writing to Dispatcharr (shared by scheduler and actions)
# ---------------------------------------------------------------------------


class _Check(NamedTuple):
    """One round of questions to Twitch, settled against what the lineup remembers."""

    lineup: Any  # lineup.Lineup
    logins: list[str]
    entries: list[dict]
    memory: dict[str, dict]
    failed_rules: list[str]
    problems: list[str]  # entries of the channels field that can never find anything
    waiting: list[str]  # channels that stay only because of such an entry


def _gather_entries(settings: dict, *, fresh_schedules: bool = False) -> _Check:
    """Ask Twitch for the whole lineup and build the guide entries. Writes nothing.

    `fresh_schedules` also downloads due stream schedules (actions); the
    scheduler does that after its live check.
    """
    from . import epg, lineup, streamlink_setup
    from . import twitch_api as tw

    problems: list[str] = []
    items = tw.parse_login_list(settings.get("channels") or "", problems)
    client = _twitch_client(settings)
    logins, profiles_by_login = tw.resolve_logins(client, items) if items else ([], {})
    rules = [tw.rule_key(item) for item in items if item["type"] != "login"]
    problems += [f"Twitch has no {'category' if rule.startswith('game:') else 'channel'} for {rule}."
                 for rule in sorted(client.missing_rules)]
    named = {item["value"] for item in items if item["type"] == "login"}
    now = time.time()
    memory = _lineup_memory(settings, rules)
    recorded = {c.login for c in streamlink_setup.own_channels(lineup.channel_ids(memory)) if c.recorded}
    kept, waiting = lineup.kept_channels(
        memory,
        rules=rules,
        found=client.rule_logins,
        failed_rules=client.failed_rules,
        named=named,
        recorded=recorded,
        now=now,
        in_use=lambda: _logins_in_use(settings, recorded),
        mistyped=lambda: _maybe_mistyped(client, problems, lineup.newcomers(memory, named), [*logins, *memory]),
    )
    logins += kept
    problems += _not_recordable(settings, logins)
    settled = lineup.settle(memory, logins, client, now)
    settled.untouched |= recorded & set(settled.missing) - set(settled.users)  # banned for longer than a few hours

    # Changing image URLs make Emby/Jellyfin download every image again. Box
    # art and avatars have their own URL per image, so a daily value is enough
    # to pick up replaced images; the live preview frame changes constantly.
    epg.set_local_time_zone(_text_setting(settings, "time_zone"))
    live_artwork = _programme_artwork(settings) == "live"
    cache_bust = int(now) if live_artwork else int(now) - int(now) % 86400
    entries = epg.build_entries(
        settled,
        logins,
        include_offline=_bool_setting(settings, "include_offline", True),
        offline_icon_url=_artwork_url(OFFLINE_ARTWORK_URL),
        use_live_thumbnails=live_artwork,
        cache_bust=cache_bust,
        profiles_by_login=profiles_by_login,
        channel_name_prefix=_raw_text_setting(settings, "channel_name_prefix"),
        channel_name_suffix=_raw_text_setting(settings, "channel_name_suffix"),
        channel_name_templates=_channel_name_templates(settings),
        live_indicator_mode=_text_setting(
            settings, "live_indicator_mode", DEFAULT_SETTINGS["live_indicator_mode"], fallback_on_empty=True
        ),
        description_separator=_raw_text_setting(
            settings, "description_separator", DEFAULT_SETTINGS["description_separator"]
        ),
        channel_logo_mode=_text_setting(
            settings, "channel_logo_mode", DEFAULT_SETTINGS["channel_logo_mode"], fallback_on_empty=True
        ),
        schedules=_load_schedules(settings, settled, fresh=fresh_schedules),
        upcoming_lead_minutes=_upcoming_lead_minutes(settings),
        upcoming_program_icon_url=_artwork_url(UPCOMING_ARTWORK_URL),
        offline_programmes=_bool_setting(settings, "offline_programmes", True),
        record_logins=_record_logins(settings, logins),
        always_shown=settled.always_shown | recorded,
    )
    lineup.remember_shown(memory, {e["login"] for e in entries} | settled.untouched)
    return _Check(settled, logins, entries, memory, sorted(client.failed_rules), problems, sorted(waiting))


def _maybe_mistyped(client, problems: list[str], new: list[str], everybody: list[str]) -> bool:
    """Whether an entry of the channels field finds nothing, so that a name missing there may be a typo.

    `new`: names in the field that Twitcharr has not seen before. `everybody`: all names this check asks for, so that
    it takes one request and not two.
    """
    from . import twitch_api as tw

    if client.missing_rules or any(isinstance(problem, tw.Ignored) for problem in problems):
        return True
    if not new:
        return False
    try:
        client.get_users(everybody)
        return len(client.get_users(new)) < len(new)
    except RuntimeError:
        return True  # nobody knows yet


def _lineup_memory(settings: dict, rules: list[str]) -> dict[str, dict]:
    """What is remembered about the channels; without a memory (update from 1.4, lost file) those in Dispatcharr."""
    from . import lineup

    memory = lineup.load(_data_dir(settings))
    return lineup.seed(_known_channels(), rules, time.time()) if memory is None else memory


def _known_channels() -> dict[str, tuple[int, float | None]]:
    """login -> (id, number) of the channels Twitcharr has in Dispatcharr."""
    from . import streamlink_setup

    return {c.login: (c.id, c.channel_number) for c in reversed(streamlink_setup.own_channels(first_run=True))}


def _logins_in_use(settings: dict, recorded: set[str]) -> set[str] | None:
    """Channels that play or are being recorded; None if Dispatcharr could not be asked."""
    playing = _playing_logins()
    if playing is None:
        return None
    return playing | set(_load_schedule_state(settings).get("recordings") or {}) | recorded


def _check_notes(check: _Check) -> dict[str, str]:
    """What the user should know about this check, as sentences by topic."""
    notes = {problem: problem for problem in check.problems}
    if check.lineup.missing:
        names = ", ".join(check.lineup.missing)
        notes[f"missing {names}"] = f"Not found on Twitch: {names}."
    if check.lineup.unanswered:
        names = ", ".join(check.lineup.unanswered)
        notes["unanswered"] = f"Twitch did not answer for {names}; they stay as they were."
    if check.failed_rules:
        names = ", ".join(check.failed_rules)
        notes["rules"] = f"Twitch did not answer for {names}; the channels found before stay."
    if check.waiting:
        names = ", ".join(check.waiting[:10]) + (f" and {len(check.waiting) - 10} more" if check.waiting[10:] else "")
        notes["waiting"] = (
            f"Kept although no longer in the list, because an entry that finds nothing may be a typo: {names}."
        )
    return notes


def _report_once_a_day(settings: dict, notes: dict[str, str]) -> None:
    """Log one message per topic and day instead of one on every scheduler tick."""
    today = time.strftime("%Y-%m-%d")
    reported = _load_schedule_state(settings).get("reported") or {}
    new = [topic for topic in notes if reported.get(topic) != today]
    if not new:
        return
    try:
        with _schedule_state(settings) as state:
            kept = {topic: day for topic, day in (state.get("reported") or {}).items() if day == today}
            state["reported"] = kept | dict.fromkeys(new, today)
    except OSError:
        return  # full disk: said once it can be noted, otherwise it would be said every 30 seconds
    for topic in new:
        logger.warning("Twitcharr: %s", notes[topic])


def _record_logins(settings: dict, logins: list[str]) -> set[str]:
    """Channels the media server's DVR records automatically while live."""
    if not _media_server_configured(settings):
        return set()
    from . import recorder

    named, record_all = recorder.parse_record_setting(_raw_text_setting(settings, "auto_record"))
    known = {str(login).lower() for login in logins}
    return known if record_all else named & known


def _not_recordable(settings: dict, logins: list[str]) -> list[str]:
    """Names under "Record automatically" without a channel; nothing else would say that they are never recorded."""
    if not logins or not _media_server_configured(settings):
        return []
    from . import recorder

    named, _ = recorder.parse_record_setting(_raw_text_setting(settings, "auto_record"))
    unknown = ", ".join(sorted(named - {str(login).lower() for login in logins}))
    return [f"Record automatically: not among the channels, so not recorded: {unknown}."] if unknown else []


def _upcoming_lead_minutes(settings: dict) -> int:
    return _int_setting(
        settings, "upcoming_lead_minutes", DEFAULT_SETTINGS["upcoming_lead_minutes"], min_value=0, max_value=1440
    )


def _load_schedules(settings: dict, lineup, *, fresh: bool) -> dict:
    """Twitch stream schedules of the lineup (cached, anonymous)."""
    if not _bool_setting(settings, "show_schedule", True):
        return {}
    try:
        from . import schedule

        # Live channels too: their guide continues with the plan after the
        # live programme.
        channels = {login: user.id for login, user in lineup.users.items() if user.id}
        if not channels:
            return {}
        load = schedule.load_schedules if fresh else schedule.cached_schedules
        return load(channels, _data_dir(settings))
    except Exception:
        # The schedule is extra information: without it the guide falls
        # back to plain "Offline" programmes.
        logger.exception("Could not load Twitch stream schedules")
        return {}


def _programme_artwork(settings: dict) -> str:
    mode = _text_setting(
        settings, "programme_artwork", DEFAULT_SETTINGS["programme_artwork"], fallback_on_empty=True
    ).strip().lower()
    return mode if mode in {"live", "category"} else DEFAULT_SETTINGS["programme_artwork"]


def _write_epg(settings: dict, entries: list[dict], *, keep: set[str] | frozenset[str] = frozenset()) -> dict:
    from datetime import datetime, timezone

    from . import epg

    data_dir = _data_dir(settings)
    now = datetime.now(timezone.utc).replace(microsecond=0)  # the same programme times in file and database
    try:
        channels, programmes = epg.write_xmltv(entries, epg.xmltv_path(data_dir), now=now)
    except OSError as exc:  # full disk: channels and guide in the database can still follow Twitch
        _warn_of_failure("Writing Twitcharr's guide file", exc)
        channels, programmes = len(entries), 0
    db_result = epg.upsert_db(entries, data_dir, keep=keep, now=now)
    return {
        "status": "ok",
        "message": f"Wrote guide for {channels} channels and {programmes} programmes.",
        "xmltv_path": epg.xmltv_path(data_dir),
        **db_result,
    }


def _sync_channels_from_entries(
    settings: dict,
    entries: list[dict],
    *,
    keep: set[str] | frozenset[str] = frozenset(),
    memory: dict[str, dict],
    dropped: dict[str, dict],
    removed: set[str],
) -> dict:
    from . import lineup, streamlink_setup

    _write_player_files_anew()
    result = streamlink_setup.sync_channels(
        entries,
        data_dir=_data_dir(settings),
        group_name=_text_setting(
            settings,
            "channel_group_name",
            DEFAULT_SETTINGS["channel_group_name"],
            fallback_on_empty=True,
        ),
        starting_channel_number=_int_setting(
            settings,
            "starting_channel_number",
            DEFAULT_SETTINGS["starting_channel_number"],
            min_value=1,
        ),
        quality=_resolve_stream_quality(settings),
        auto_mbps=_auto_quality_mbps(settings),
        profile_names=_profile_names(settings),
        keep=keep,
        removed=removed,
        numbers=lineup.numbers(memory),
        channel_ids=lineup.channel_ids(dropped | memory),
    )
    recorded = result.pop("lineup_recorded")
    memory.update({login: rec for login, rec in dropped.items() if login in recorded})
    lineup.remember_channels(memory, result.pop("lineup_rows"), result.pop("lineup_deleted"))
    return result


def _write_lineup(settings: dict, check: _Check) -> dict:
    """Bring Dispatcharr in line with a check: guide file and rows, channels, links between them."""
    from . import epg, lineup

    guide = _write_epg(settings, check.entries, keep=check.lineup.untouched)
    result = _sync_channels_from_entries(
        settings, check.entries, keep=check.lineup.untouched, memory=check.memory,
        dropped=check.lineup.dropped, removed=check.lineup.removed,
    )
    lineup.save(_data_dir(settings), check.memory)
    healed = _heal_guide(settings, check.entries)
    guide["output_cache"] = epg.invalidate_dispatcharr_output_cache()
    if not check.entries:
        result["message"] = "Nothing live right now. Offline channels pruned."
    return {
        "status": "ok",
        "channels_synced": len(result["channel_names"]),
        "guide": guide,
        **healed,
        **result,
    }


def _heal_guide(settings: dict, entries: list[dict]) -> dict:
    """Re-attach guide rows and programmes that Dispatcharr's own guide import displaced.

    Creating a channel makes Dispatcharr's parse task wipe and re-read the
    programmes for that tvg_id; if it loses that race the channel sits
    without guide data until the next sync.
    """
    from . import epg

    data_dir = _data_dir(settings)
    return {
        "epg_link": epg.link_channels_to_epg(entries, data_dir),
        "programs_healed": epg.ensure_programs(entries, data_dir)["programs_healed"],
    }


def _remember_sync(settings: dict, check: _Check, result: dict) -> None:
    """Record a finished sync for the scheduler, the media-server refresh and the settings page."""
    now = int(time.time())
    guide_fingerprint = _guide_semantic_fingerprint(check.entries)
    with _schedule_state(settings) as state:
        state.pop("last_epg_error", None)
        state.pop("last_epg_skip_reason", None)
        state.update({
            "last_epg_refresh": now,
            "last_epg_status": "ok",
            "last_epg_pid": os.getpid(),
            "last_epg_code": _CODE_ID,
            "last_sync_result": result,
            "last_live_check": now,
            "last_live_check_action": "sync",
            "last_synced_fingerprint": _sync_fingerprint(settings, guide_fingerprint),
            "guide_fingerprint": guide_fingerprint,
        })
        if result["channels_created"] or result["programs_healed"] or result["epg_link"]["linked_channels"]:
            state["last_channels_created"] = now
            # Also with an unchanged guide, for example for a channel that was deleted by hand.
            state["media_refresh_owed"] = True


# ---------------------------------------------------------------------------
# Action implementations
# ---------------------------------------------------------------------------

def _run_update_ttvlol(settings: dict, *, force: bool = False) -> dict:
    """Install or verify the newest stable ttv.lol release.

    `force=True` reinstalls the newest release. Every download must match the
    SHA-256 digest published in GitHub's release metadata and valid Python.
    """
    from . import ttvlol

    data_dir = _data_dir(settings)
    result = ttvlol.update_ttvlol(data_dir, force=force)
    _write_player_files_anew()  # its options may only be used once it is there
    # A release the installed Streamlink cannot load is left out; the reason starts with its name.
    left_out = result.skipped_reason.startswith("ttv.lol release")
    if result.updated:
        message = f"ttv.lol updated to {result.release_tag or 'latest'} ({result.bytes_written} bytes)."
    elif left_out:
        message = f"{result.skipped_reason}."
    else:
        message = f"ttv.lol is on the newest verified release ({result.release_tag or 'latest'})."
    return {
        "status": "partial" if left_out else "ok",
        "message": message,
        "updated": result.updated,
        "release_tag": result.release_tag,
        "path": result.target_path,
        "bytes": result.bytes_written,
        "sha256": result.sha256,
        "skipped_reason": result.skipped_reason,
    }


def _no_progress(_percent: int, _message: str) -> None:
    """Stands in for context["report_progress"], which Dispatcharr < 0.34 does not pass."""


def _why_nothing_to_sync(settings: dict, check: _Check | None) -> list[str]:
    """Why there is no lineup to write; [] when there is one.

    An empty field or a typo must not delete the channels that exist.
    """
    if check is None or not _settings_have_twitch_inputs(settings):
        return ["No Twitch channels configured. Existing Twitcharr channels stay until you explicitly clean up managed channels."]
    if check.lineup.users:
        return []
    notes = list(_check_notes(check).values())
    if check.logins:
        return ["No matching Twitch channels found.", *notes]
    return notes or ["The discovery rules find no channel right now. The lineup stays as it is."]


def _finish_action(settings: dict, check: _Check, result: dict) -> dict:
    """Start the media-server refresh and put everything the user should know into the message."""
    refresh = _start_guide_refresh(settings) if _media_server_configured(settings) else {
        "status": "skipped", "message": "No Emby/Jellyfin URL or API key configured",
    }
    notes = list(_check_notes(check).values())
    status = refresh.get("status")
    if status == "error":
        notes.append(f"Emby/Jellyfin: {refresh.get('message') or 'the guide refresh could not be started'}")
    elif status in {"started", "busy"}:
        result["message"] += " Emby/Jellyfin is reading the new guide."
    result.update({
        "media_server_refresh": refresh,
        "media_server_status": status,
        "media_server_message": refresh.get("message", ""),
    })
    if result.get("unknown_profiles"):
        result["status"] = "partial"
    return _with_notes(result, notes)


def _with_notes(result: dict, notes: list[str]) -> dict:
    """Dispatcharr shows nothing but the message of a result, so everything has to be in there."""
    if notes:
        result["message"] = " ".join([str(result.get("message") or ""), *notes]).strip()
        if result.get("status") == "ok":
            result["status"] = "partial"
    return result


def _stop_after_uninstall(settings: dict) -> None:
    """GitHub or Twitch may have taken so long that Uninstall was pressed meanwhile."""
    if not _automatic_work_allowed(settings):
        raise _Busy("Cleanup was requested or the plugin was switched off meanwhile, so nothing was synced.")


def _run_sync_channels(settings: dict, progress: Callable[[int, str], None] = _no_progress) -> dict:
    progress(20, "Asking Twitch")
    check = _gather_entries(settings, fresh_schedules=True)
    nothing = _why_nothing_to_sync(settings, check)
    if nothing:
        return {"status": "error", "message": " ".join(nothing)}
    _stop_after_uninstall(settings)
    progress(60, f"Updating {len(check.entries)} channels and their guide")
    result = _write_lineup(settings, check)
    _remember_sync(settings, check, result)
    if _media_server_configured(settings):
        progress(90, "Telling the media server")
    return _finish_action(settings, check, result)


def _update_ttvlol_for_action(settings: dict) -> dict:
    """ttv.lol check as one step of a larger action: a GitHub problem must not stop the rest."""
    from . import ttvlol

    try:
        return _run_update_ttvlol(settings, force=False)
    except Exception as exc:
        logger.warning("Twitcharr could not check for a new ttv.lol release: %s", exc)
        usable = ttvlol.usable(_data_dir(settings))
        return {
            "status": "error",
            "unreachable": isinstance(exc, ttvlol.Unreachable),
            "message": f"The ttv.lol check failed ({exc}); "
                       + ("the installed version stays in use." if usable else "streams start without it for now."),
        }


def _renew_lists(settings: dict, *, force: bool = False) -> bool:
    """The lists of player types and of public proxies, each once a day or with `force`. False = one did not load.

    A failed download keeps the old one.
    """
    from . import player_types, ttvlol

    changed = player_types.refresh(_data_dir(settings), force=force)
    if changed:
        logger.info("Twitcharr has a new list of player types for its streams")
    renewed = not _uses_ttvlol(settings) or ttvlol.refresh_proxies(_data_dir(settings), force=force)
    return renewed and changed is not None


def _renew_from_github(settings: dict) -> tuple[dict, list[str]]:
    """The ttv.lol plugin and the lists, as one step of "Sync now": how the plugin fared, and what to tell the user."""
    ttv_result = _update_ttvlol_for_action(settings)
    notes = [ttv_result["message"]] if ttv_result["status"] == "error" else []
    if ttv_result.get("unreachable"):
        return ttv_result, notes  # the lists would only take longer
    try:
        renewed = _renew_lists(settings, force=True)
    except OSError as exc:
        logger.warning("Twitcharr could not save its lists from GitHub: %s", exc)
        renewed = False
    if not renewed:
        notes.append("The lists for ad breaks could not be renewed from GitHub, the ones from before stay in use.")
    return ttv_result, notes


# "Sync now" is called "setup". The others were buttons of their own up to 1.4.5; scripts may still use them.
SYNC_ACTIONS = {"setup", "sync_channels", "refresh_epg", "run_all"}
# These two never had anything to do with GitHub, and a script may use them every few minutes.
SYNC_WITHOUT_GITHUB = {"sync_channels", "refresh_epg"}


def _run_setup(
    settings: dict, progress: Callable[[int, str], None] = _no_progress, *, github: bool = True,
) -> dict:
    """Everything at once: ttv.lol first, so that playback works, then guide, channels and media server."""
    from . import epg, streamlink_setup

    data_dir = _data_dir(settings)
    os.makedirs(data_dir, exist_ok=True)
    ttv_result, notes = {}, []
    if github:
        progress(5, "Checking ttv.lol")
        ttv_result, notes = _renew_from_github(settings)
        _stop_after_uninstall(settings)
    info: dict[str, Any] = {
        "data_dir": data_dir,
        "ttvlol_release_tag": ttv_result.get("release_tag", ""),
        "ttvlol_path": ttv_result.get("path", ""),
        "schedule": _ensure_schedule_running(settings),
    }
    if _settings_have_twitch_inputs(settings):
        result = _run_sync_channels(settings, progress)
        if result["status"] == "error":
            return {**info, **_with_notes(result, notes)}
    else:
        _write_player_files_anew()
        profile = _update_stream_profile(settings)
        output_profile = streamlink_setup.get_or_create_media_server_output_profile()
        result = {
            "status": "partial",
            "message": "No channels configured. The existing channel lineup was not changed. Add Twitch channels or a discovery rule, then press Sync now again.",
            "stream_profile_id": profile.id,
            **streamlink_setup.media_server_integration_info(output_profile.id),
        }
    _with_notes(result, notes)
    # "file" is the one field besides the message that Dispatcharr shows.
    return {
        **info, **result, "epg_source_id": epg.get_or_create_epg_source(data_dir).id,
        "file": result["media_server_m3u_path"],
    }


def _update_stream_profile(settings: dict):
    from . import streamlink_setup

    return streamlink_setup.get_or_create_stream_profile(
        data_dir=_data_dir(settings),
        quality=_resolve_stream_quality(settings),
        auto_mbps=_auto_quality_mbps(settings),
    )


# ---------------------------------------------------------------------------
# Media server (Emby / Jellyfin) refresh
# ---------------------------------------------------------------------------


def _trigger_media_server(settings: dict, *, ensure_tuner: bool = True, warm_images: bool = True, **options) -> dict:
    """Run a guide refresh and wait for its end (button and Uninstall)."""
    url = _text_setting(settings, "media_server_url")
    key = _text_setting(settings, "media_server_api_key")
    if not url or not key:
        return {"status": "skipped", "message": "No Emby/Jellyfin URL or API key configured"}
    try:
        from . import media_server

        return media_server.trigger_guide_refresh(
            base_url=url,
            api_key=key,
            safe_m3u_path=_media_server_m3u_path() if ensure_tuner else "",
            ensure_tuner=ensure_tuner,
            warm_images=warm_images,
            **options,
        )
    except Exception as exc:
        logger.exception("Media-server guide refresh failed")
        return {"status": "error", "message": str(exc)}


def _media_server_m3u_path() -> str:
    """M3U address with the managed OutputProfile; "" before the first sync and after Uninstall."""
    from core.models import OutputProfile

    from . import streamlink_setup

    profile_id = (
        OutputProfile.objects.filter(name=streamlink_setup.OUTPUT_PROFILE_NAME).values_list("id", flat=True).first()
    )
    return streamlink_setup.media_server_m3u_path(profile_id) if profile_id else ""


def _start_guide_refresh(settings: dict) -> dict:
    """Tell the media server to read the guide now. Its end is checked on the following ticks."""
    from . import media_server

    # Read first: what is written while the server already reads may be missing there.
    fingerprint = _load_schedule_state(settings).get("guide_fingerprint")
    try:
        result = media_server.start_guide_refresh(
            base_url=_text_setting(settings, "media_server_url"),
            api_key=_text_setting(settings, "media_server_api_key"),
            safe_m3u_path=_media_server_m3u_path(),
        )
    except Exception as exc:
        logger.exception("Media-server guide refresh failed")
        result = {"status": "error", "message": str(exc)}
    now = int(time.time())
    with _schedule_state(settings) as state:
        state["last_media_server_refresh"] = {k: v for k, v in result.items() if k != "marker"}
        if result.get("status") == "started":
            state["media_run"] = {
                "marker": result.get("marker"), "fingerprint": fingerprint, "started_at": now,
            }
            state.pop("media_refresh_owed", None)
        elif result.get("status") == "busy":
            # The server is still reading the guide from before this change:
            # the change stays owed, and the next tick tries again.
            state["media_refresh_owed"] = True
        if result.get("status") != "busy":
            state["last_media_server_attempt_at"] = now
    return result


def _follow_guide_refresh(settings: dict) -> str:
    """Look at the guide refresh that was started: "" (none), "running", "done" or "failed"."""
    from . import media_server

    run = _load_schedule_state(settings).get("media_run")
    if not run:
        return ""
    progress = media_server.check_guide_refresh(
        base_url=_text_setting(settings, "media_server_url"),
        api_key=_text_setting(settings, "media_server_api_key"),
        marker=run.get("marker"),
    )
    now = time.time()
    if progress in {"running", "unknown"}:
        patience = MEDIA_SERVER_RUN_MAX_SECONDS if progress == "running" else MEDIA_SERVER_RUN_UNKNOWN_SECONDS
        if not _due(run.get("started_at"), patience, now):
            return "running"
    with _schedule_state(settings) as state:
        state.pop("media_run", None)
        if progress == "done":
            state["last_guide_semantic_fingerprint"] = run.get("fingerprint")
            state["last_media_server_refresh_at"] = int(now)
            state["last_media_server_refresh"] = {"status": "ok", "message": "The guide refresh has finished."}
        else:
            # Not remembered as transferred, so it is started again after the retry pause.
            state["last_media_server_attempt_at"] = int(now)
            state["last_media_server_refresh"] = {
                "status": "error", "message": f"The guide refresh did not finish ({progress}).",
            }
    if progress == "done":
        return "done"
    _report_once_a_day(settings, {"guide": "The Emby/Jellyfin guide refresh did not finish; it is started again."})
    return "failed"


MEDIA_LOGO_RECHECK_SECONDS = 30 * 60


def _current_channel_logos() -> dict[str, str]:
    from . import streamlink_setup

    return {c.name: c.logo.url for c in streamlink_setup.own_channels() if c.logo and c.logo.url}


def _sync_media_logos(settings: dict, *, force: bool = False) -> dict:
    """Keep the Emby/Jellyfin channel logos equal to Dispatcharr's.

    Uploads only when a logo changed. The scheduler forces a full check after
    each media-server guide refresh it triggered, because that is when channel
    items get recreated. After a failure the next timed attempt waits 30
    minutes instead of retrying on every scheduler tick.
    """
    from . import media_server

    url = _text_setting(settings, "media_server_url")
    key = _text_setting(settings, "media_server_api_key")
    if not url or not key:
        return {"status": "skipped", "message": "Emby/Jellyfin URL or API key not configured"}
    logos = _current_channel_logos()
    state = _load_schedule_state(settings)
    previous = state.get("media_logos") or {}
    # Channels the media server could not match or whose logo failed are
    # retried every 30 minutes instead of triggering a full run per tick.
    # Without such a failure, logos are only sent when one actually changes.
    pending = state.get("media_logos_pending") or {}
    now = time.time()

    def settled(name: str, logo: str) -> bool:
        done = previous.get(name)
        return (isinstance(done, dict) and done.get("url") == logo) or pending.get(name) == logo

    unchanged = all(settled(name, logo) for name, logo in logos.items())
    recheck = _due(state.get("media_logos_checked"), MEDIA_LOGO_RECHECK_SECONDS, now)
    if not force and unchanged and not (pending and recheck):
        return {"status": "unchanged", "message": "Channel logos are up to date"}
    result = media_server.sync_channel_logos(
        base_url=url, api_key=key, logos=logos, uploaded=previous,
        files={_artwork_url(OFFLINE_ARTWORK_URL): os.path.join(os.path.dirname(__file__), "assets", "offline.png")},
    )
    with _schedule_state(settings) as state:
        state["media_logos"] = result.pop("uploaded", previous)
        state["media_logos_pending"] = {
            name: logos[name] for name in (result.get("failed") or []) + (result.get("skipped") or []) if name in logos
        }
        if result.get("status") == "error" and not result.get("changed"):
            # Media server unreachable or refusing: every channel waits for the next check.
            state["media_logos_pending"] = dict(logos)
        state["media_logos_checked"] = int(now)
    return result


def _recordings_wanted(settings: dict, recordings: dict, check: _Check) -> set[str]:
    """Logins that should be recording after this check.

    Live channels. One that dropped seconds ago and is not confirmed offline
    yet, or that Twitch gave no answer for, only keeps the recording it has.
    """
    recording = set(recordings)
    configured = _record_logins(settings, [*(e["login"] for e in check.entries), *recording])
    live = {str(e["login"]).lower() for e in check.entries if e.get("live")}
    dropping, unanswered = set(check.lineup.dropping), set(check.lineup.untouched)
    return ((live - dropping) | (recording & (dropping | unanswered))) & configured


def _sync_recordings(settings: dict, check: _Check, *, new_guide: bool = False) -> None:
    """Start and stop DVR recordings in Emby/Jellyfin. `new_guide`: the server has just read the guide."""
    from . import recorder

    state = _load_schedule_state(settings)
    recordings = state.get("recordings") or {}
    waiting = state.get("recordings_waiting") or {}  # login -> [waiting since, last attempt]
    wanted = _recordings_wanted(settings, recordings, check)
    if not wanted and not recordings and not waiting:
        return
    now = int(time.time())
    resting = set() if new_guide else {
        login for login, (since, tried) in waiting.items()
        if now - since > RECORDING_WAIT_SECONDS and now - tried < RECORDING_RETRY_SECONDS
    } & wanted
    new_state, actions = recorder.sync_recordings(
        base_url=_text_setting(settings, "media_server_url"),
        api_key=_text_setting(settings, "media_server_api_key"),
        entries=check.entries,
        wanted=wanted - resting,
        recordings=recordings,
        playing=_playing_logins() if recordings else None,
    )
    reasons = {a["login"]: a["message"] for a in actions if a["action"] == "waiting"}
    waiting = {login: waiting[login] for login in resting} | {
        login: [waiting.get(login, [now])[0], now] for login in reasons
    }
    with _schedule_state(settings) as state:
        state["recordings"], state["recordings_waiting"] = new_state, waiting
    _report_once_a_day(settings, {
        f"recording {login}": f"{login} is live but not recorded: {reason}."
        for login, reason in reasons.items() if now - waiting[login][0] > RECORDING_WAIT_SECONDS
    })


def _release_recordings(settings: dict) -> list[str]:
    """End the recordings Twitcharr started, when nobody will be left to end them later.

    Returns the logins the media server could not end; those stay in the
    state and are ended by the next check, if there is one.
    """
    recordings = _load_schedule_state(settings).get("recordings") or {}
    if not recordings:
        return []
    left: dict = {}  # without URL or API key nothing can be ended any more: forget them
    if _media_server_configured(settings):
        from . import recorder

        try:
            left = recorder.release_recordings(
                recordings,
                base_url=_text_setting(settings, "media_server_url"),
                api_key=_text_setting(settings, "media_server_api_key"),
            )
        except Exception:
            logger.exception("Twitcharr could not end its recordings in the media server")
            left = recordings
    with _schedule_state(settings) as state:
        if left:
            state["recordings"] = left
        else:
            state.pop("recordings", None)
    return sorted(left)


def _run_refresh_media_server(settings: dict, progress: Callable[[int, str], None] = _no_progress) -> dict:
    progress(10, "Emby/Jellyfin is reading the guide")
    fingerprint = _load_schedule_state(settings).get("guide_fingerprint")
    trigger = _trigger_media_server(settings)
    if trigger.get("status") in {"ok", "partial"} and trigger.get("guide_completed", True):
        with _schedule_state(settings) as state:
            state.pop("media_run", None)
            state.pop("media_refresh_owed", None)
            state["last_guide_semantic_fingerprint"] = fingerprint
            state["last_media_server_refresh_at"] = int(time.time())
    progress(80, "Updating channel logos")
    try:
        trigger["logos"] = _sync_media_logos(settings, force=True)
    except Exception as exc:
        logger.exception("Twitcharr could not update media-server channel logos")
        trigger["logos"] = {"status": "error", "message": type(exc).__name__}
    result = {
        "status": trigger.get("status", "ok"),
        "message": trigger.get("message", "Media server checked."),
        "media_server_status": trigger.get("status"),
        "task_id": trigger.get("task_id"),
        "task_name": trigger.get("task_name"),
        "trigger": trigger,
    }
    if result["status"] in {"ok", "partial"} and trigger["logos"].get("status") == "error":
        _with_notes(result, [f"Channel logos: {trigger['logos'].get('message')}."])
    return result


def _validate_settings(settings: dict) -> dict:
    """Cheap local settings validation for the action results.

    It intentionally avoids network calls so action handlers can reuse it
    without slowing down the normal sync path.
    """
    errors: list[str] = []
    warnings: list[str] = []

    channels = _text_setting(settings, "channels")
    for line in channels.replace("\r", "\n").split("\n"):
        token = line.strip()
        if not token:
            continue
        low = token.lower()
        if "oauth" in low or low.startswith(("client-id", "client_id", "client secret", "client-secret")):
            errors.append(
                "Remove Twitch OAuth / Client-ID text from 'Twitch channels and discovery'. "
                "Twitcharr only needs channel names or discovery tokens."
            )
            break

    try:
        raw_start = int(float(settings.get("starting_channel_number", 9000)))
    except (TypeError, ValueError):
        raw_start = 9000
    if raw_start < 1:
        errors.append("Starting channel number must be 1 or higher.")

    bandwidth_mbps = _float_setting(settings, "connection_bandwidth_mbps", 0)
    if bandwidth_mbps < 0:
        errors.append("Connection bandwidth must be 0 or higher.")

    media_url = _text_setting(settings, "media_server_url")
    media_key = _text_setting(settings, "media_server_api_key")
    auto_record = _text_setting(settings, "auto_record")
    if bool(media_url) != bool(media_key):
        warnings.append("Set both Emby/Jellyfin URL and API key, or leave both empty.")
    elif auto_record and not media_url:
        warnings.append("'Record automatically' needs the Emby/Jellyfin URL and API key.")
    if auto_record:
        from . import recorder

        problems: list[str] = []
        recorder.parse_record_setting(auto_record, problems)
        warnings.extend(f"Record automatically: {problem}" for problem in problems)

    indicator = _text_setting(settings, "live_indicator_mode", "xmltv", fallback_on_empty=True)
    if indicator not in {"xmltv", "emoji", "both", "none"}:
        errors.append("Live indicator must be one of: xmltv, emoji, both, none.")

    try:
        lead = int(float(settings.get("upcoming_lead_minutes", 30)))
    except (TypeError, ValueError):
        lead = -1
    if not 0 <= lead <= 1440:
        errors.append("Coming up lead time must be between 0 and 1440 minutes.")

    time_zone = _text_setting(settings, "time_zone")
    if time_zone:
        from . import epg

        if epg.resolve_time_zone(time_zone) is None:
            errors.append(f"Time zone '{time_zone}' is unknown. Use a name like Europe/Berlin, or leave it empty.")

    warnings.extend(_http_proxies(settings)[1])

    logo_mode = _text_setting(settings, "channel_logo_mode", "profile", fallback_on_empty=True)
    if logo_mode not in {"profile", "category"}:
        errors.append("Channel logo must be either profile or category.")

    for line_number, line in enumerate(
        _raw_text_setting(settings, "channel_name_overrides").replace("\r", "\n").split("\n"),
        start=1,
    ):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        separator = "=>" if "=>" in line else "="
        if separator not in line or "{name}" not in line.split(separator, 1)[1]:
            errors.append(
                f"Per-channel name template on line {line_number} must use "
                "'login = ... {name} ...'."
            )
            break

    return {
        "status": "error" if errors else ("warning" if warnings else "ok"),
        "errors": errors,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


def _scheduler_is_running() -> bool:
    return bool(_scheduler_thread and _scheduler_thread.is_alive())


def _run_test_proxies(settings: dict) -> dict:
    """Probe every ttv.lol proxy URL, and open a stream through each HTTP proxy that the player uses."""
    from . import diagnostics, player_types

    if not _adblock(settings):
        return {"status": "skipped", "message": "The ad blocker is turned off, no proxy is used.", "proxies": []}
    own, public = _http_proxies(settings)[0], _public_proxies(settings)
    candidates = _candidate_proxies(settings)
    if not own and not candidates:
        return {"status": "skipped", "message": "The public proxies are turned off, no proxy is used.", "proxies": []}
    results = diagnostics.test_proxies(",".join(candidates), timeout=5.0)
    types = player_types.read(_data_dir(settings))  # the player opens the same ones
    tested = diagnostics.test_http_proxies([(proxy, types.stream[0]) for proxy in own]
                                           + [(proxy, types.proxy) for proxy in public])
    own_results, public_results = tested[:len(own)], tested[len(own):]
    # Several servers stand behind one name. The first test asks a single one, the player the next one when it is dead.
    opened = {f"httpproxy://{r.get('proxy')}": r for r in public_results if r.get("ok")}
    for r in results:
        if r.get("status") != "ok" and r["url"] in opened:
            r.update(status="ok", latency_ms=int(float(opened[r["url"]].get("seconds") or 0) * 1000))
            r.pop("message", None)
    alive = sum(1 for r in results if r.get("status") == "ok")
    message = f"{alive}/{len(results)} ttv.lol proxies reachable." if results else ""
    for name, group in (("Own HTTP proxy", own_results), ("Proxy for ad breaks", public_results)):
        for r in group:
            # "proxy" is host:port, never the credentials.
            details = ", ".join(str(d) for d in (r.get("country"), f"{float(r.get('seconds') or 0):.1f} s") if d)
            message += (
                f" {name} {r.get('proxy')} works ({details})."
                if r.get("ok")
                else f" {name} {r.get('proxy')} failed: {r.get('message') or 'no answer'}."
            )
    works = alive or any(r.get("ok") for r in tested)
    # One of the public ones is enough.
    failed = any(not r.get("ok") for r in own_results) or bool(public) and not any(r.get("ok") for r in public_results)
    return {
        "status": "error" if not works else ("partial" if failed else "ok"),
        "message": message.strip(),
        "summary": f"{alive}/{len(results)} proxies reachable",
        "reachable": alive,
        "total": len(results),
        "proxies": [_public_proxy_result(r) for r in results],
        "http_proxies": own_results,
        "public_proxies": public_results,
        "active_order": [_redact_proxy(url) for url in _proxy_list(_effective_proxy_servers(settings))],
        "next": "Twitcharr orders the proxies automatically and skips dead ones.",
    }


# ---------------------------------------------------------------------------
# Bandwidth probe (drives the 'adaptive' quality mode)
# ---------------------------------------------------------------------------


def _run_measure_bandwidth(settings: dict) -> dict:
    """Measure the line now (at most QUICK_MAX_SECONDS) and update the StreamProfile.

    Same measurement as before each stream start; streams that are playing
    are added back to the free bandwidth the probe sees.
    """
    from . import bandwidth

    try:
        result = bandwidth.measure_bandwidth_quick()
    except Exception as exc:
        logger.exception("Bandwidth probe failed")
        return {"status": "error", "message": str(exc)}

    try:
        recorded = _record_bandwidth(settings, result)
    except Exception as exc:
        logger.exception("Could not persist bandwidth probe result")
        return {"status": "error", "message": f"Measured {result.mbps:.2f} Mbps but could not save it: {exc}"}
    capacity = recorded["capacity_mbps"]

    profile_update: dict[str, Any] = {"stream_profile_updated": False}
    if _automatic_work_allowed(settings):  # after Uninstall nothing comes back before the next sync
        try:
            profile_update = {"stream_profile_updated": True, "stream_profile_id": _update_stream_profile(settings).id}
        except Exception as exc:
            logger.exception("Could not update StreamProfile after bandwidth probe")
            profile_update["stream_profile_error"] = str(exc)

    description = bandwidth.describe_chain_for(capacity, safety_margin_pct=BANDWIDTH_SAFETY_MARGIN_PCT)
    running = recorded["running_streams"]
    maximum = _max_quality(settings)
    return {
        "status": "ok",
        "message": (
            f"Measured {capacity} Mbps"
            + (f" ({recorded['free_mbps']} free + {recorded['running_mbps']} used by {running} running stream(s))"
               if running else "")
            + (f". Streams start with up to {description['preferred_quality']}." if maximum == "auto"
               else f". Streams keep using the maximum quality you set, {maximum}.")
        ),
        **result.as_dict(),
        **recorded,
        **description,
        **profile_update,
        "active_now": maximum == "auto",
    }


def _outside_transaction(func: Callable[[], dict]) -> dict:
    """Run `func` with its own database connection when the caller holds a transaction.

    Dispatcharr >= 0.33 deletes a plugin inside transaction.atomic(). Stopping
    a channel that is playing can close the connection, which would break that
    transaction after the plugin files are already gone.
    """
    from django.db import connection, connections

    if not connection.in_atomic_block:
        return func()
    outcome: dict = {}

    def work() -> None:
        try:
            outcome["value"] = func()
        except Exception as exc:
            outcome["error"] = exc
        finally:
            connections.close_all()

    thread = threading.Thread(target=work, name="TwitcharrUninstall", daemon=True)
    thread.start()
    thread.join(timeout=45)
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value") or {"status": "error", "message": "The cleanup is still running in the background."}


def _run_uninstall(settings: dict, *, deleted: bool = False) -> dict:
    """Remove everything Twitcharr created in Dispatcharr and keep the scheduler from bringing it back.

    `deleted`: Dispatcharr is removing the plugin itself and waits for this.
    Must not touch the PluginConfig row then, Dispatcharr holds its lock.
    """
    from . import lineup, streamlink_setup

    data_dir = _data_dir(settings)
    # Acquire every lock before pausing or deleting anything. In particular,
    # a manual sync must not resume work halfway through a cleanup. If a lock
    # is busy, preserve the existing paused/running state and allow a retry.
    # The combined wait budget leaves room for the host's action timeout.
    locks = []
    try:
        for job, seconds in (("action", 3), ("epg_refresh", 20), ("media_server", 5), ("upkeep", 5)):
            lock = _wait_for_job_lock(settings, job, seconds)
            if not lock:
                return {
                    "status": "partial",
                    "message": "Cleanup not started: Twitcharr is busy. No channels, recordings or settings were removed. Wait until the current task ends, then retry cleanup.",
                    "cleanup_started": False,
                    "busy_job": job,
                }
            locks.append(lock)
        _set_paused(settings, True)
        _stop_scheduler()
        still_recording = _release_recordings(settings)
        uninstall_result = streamlink_setup.uninstall_managed_objects(
            data_dir, lineup.channel_ids(_lineup_memory(settings, []))
        )
        lineup.forget(data_dir)
        refresh = _trigger_media_server(
            settings, ensure_tuner=False, warm_images=False, wait_seconds=0 if deleted else 10
        )
    finally:
        for lock in reversed(locks):
            _release_job_lock(lock)
    return {
        "status": "partial" if still_recording or refresh.get("status") == "error" else "ok",
        "cleanup_started": True,
        "message": (
            f"Cleanup complete: {uninstall_result['channels_deleted']} channels, their guide and all other "
            "managed objects were removed. Automatic updates are paused until the next sync."
            + (f" Emby/Jellyfin: {refresh.get('message')}." if refresh.get("status") == "error" else "")
            + (f" End these recordings there yourself: {', '.join(still_recording)}." if still_recording else "")
        ),
        **uninstall_result,
        "still_recording": still_recording,
        "media_server_refresh": refresh,
        "media_server_status": refresh.get("status"),
        "media_server_message": refresh.get("message", ""),
    }


def _plugin_was_deleted() -> bool:
    """The files alone are also gone for a moment while Dispatcharr installs an update."""
    from apps.plugins.models import PluginConfig

    return not os.path.exists(__file__) and not PluginConfig.objects.filter(key=PLUGIN_KEY).exists()


def _remove_unmanaged_data_dir() -> None:
    """Dispatcharr >= 0.34 asks the user whether to keep the data folder; older versions leave it behind."""
    import importlib.util
    import shutil

    if _stable_dir_ready and importlib.util.find_spec("apps.plugins.sandbox") is None:
        shutil.rmtree(_stable_dir_ready, ignore_errors=True)


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------

LEGACY_EPG_TASK_NAME = "twitcharr__refresh_epg"
LEGACY_TTVLOL_TASK_NAME = "twitcharr__update_ttvlol"
SCHEDULER_POLL_SECONDS = 30

_scheduler_lock = threading.RLock()
_scheduler_stop = threading.Event()
_scheduler_thread: threading.Thread | None = None


def _stop_superseded_schedulers() -> int:
    """Stop scheduler threads left behind by an older Twitcharr import.

    Dispatcharr can keep the previous unmanaged plugin module in ``sys.modules``
    while loading an uploaded replacement under a new private module name.  A
    disabled v1.3.1 instance would otherwise continue using the shared settings
    row and overwrite channels refreshed by v1.3.2.  The most recently
    initialised Twitcharr module becomes the sole scheduler owner in this
    process; actions remain available on every loaded instance.
    """
    current_module = sys.modules.get(__name__)
    stopped = 0
    for module_name, module in list(sys.modules.items()):
        if module is None or module is current_module:
            continue
        plugin_class = getattr(module, "Plugin", None)
        if getattr(plugin_class, "name", None) != "Twitcharr":
            continue
        stop_event = getattr(module, "_scheduler_stop", None)
        thread = getattr(module, "_scheduler_thread", None)
        if not callable(getattr(stop_event, "set", None)):
            continue
        is_alive = getattr(thread, "is_alive", None)
        if not callable(is_alive) or not is_alive():
            continue
        stop_event.set()
        if thread is not threading.current_thread():
            join = getattr(thread, "join", None)
            if callable(join):
                join(timeout=5)
        stopped += 1
        logger.info("Stopped superseded Twitcharr scheduler from %s", module_name)
    return stopped


def _is_celery_worker() -> bool:
    """True in Dispatcharr's Celery workers, the only processes that run the scheduler.

    Not in the web server: Dispatcharr's uWSGI workers run gevent with
    monkey-patching, a plugin background thread there becomes a greenlet on
    the very OS thread that serves every HTTP request, so one blocking call
    can freeze the whole web UI (see Dispatcharr's uwsgi.ini comments). Not in
    manage.py commands, Daphne or Celery beat either: they load the plugin as
    well, but a check in a command that ends a moment later stops half-way.
    """
    program = " ".join(str(arg) for arg in sys.argv[:1]).lower()
    return "celery" in program and "worker" in sys.argv[1:]


STATE_FILENAME = ".scheduler_state.json"


def _schedule_state_path(settings: dict) -> str:
    return os.path.join(_data_dir(settings), STATE_FILENAME)


def _load_schedule_state(settings: dict) -> dict:
    from .files import read_json

    return read_json(_schedule_state_path(settings))


def _save_schedule_state(settings: dict, state: dict) -> None:
    from .files import write_text

    write_text(_schedule_state_path(settings), json.dumps(state))


@contextlib.contextmanager
def _file_lock(path: str, seconds: float) -> Iterator[None]:
    """A short lock between processes. After `seconds` it goes on without: that is better than a process that hangs."""
    _LOCK_PATHS.add(os.path.realpath(path))
    fd = _open_lock_file(path)
    try:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.02)
            except OSError:
                break  # some network file systems have no locks
        yield
    finally:
        # Not only closed: a child forked in this moment holds a copy of the fd.
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextlib.contextmanager
def _schedule_state(settings: dict) -> Iterator[dict]:
    """Change the state file in one step; the live check and the side work write it in parallel."""
    path = _schedule_state_path(settings)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _file_lock(f"{path}.lock", 5):
        state = _load_schedule_state(settings)
        yield state
        _save_schedule_state(settings, state)


def _due(last: Any, interval: float, now: float) -> bool:
    """True once `interval` seconds have passed since `last`.

    A time in the future (the clock was set back) counts as due: otherwise the
    job would rest until the clock has caught up.
    """
    try:
        age = now - float(last or 0)
    except (TypeError, ValueError):
        return True
    return not 0 <= age < interval


_LOCK_FDS: dict[str, int] = {}
_LOCK_PATHS: set[str] = set()
_LOCK_BUSY_WARN_SECONDS = 10 * 60
_LOCK_BUSY_WARNED: dict[str, float] = {}


def _drop_inherited_job_locks() -> None:
    """Close job-lock fds a forked child inherited from its parent.

    flock() belongs to the open file description, which fork() shares with
    the child. Celery's autoscaler forks pool processes from the worker
    whose scheduler thread may hold a job lock at that moment; the child
    has no scheduler thread, never releases the lock, and kept the live
    check blocked for as long as it lived. The /proc scan also catches an
    fd opened by another thread just before the fork but not yet recorded.
    """
    fds = set(_LOCK_FDS.values())
    _LOCK_FDS.clear()
    _LOCK_BUSY_WARNED.clear()
    if _LOCK_PATHS:
        try:
            for name in os.listdir("/proc/self/fd"):
                try:
                    if os.readlink(f"/proc/self/fd/{name}") in _LOCK_PATHS:
                        fds.add(int(name))
                except (OSError, ValueError):
                    continue
        except OSError:
            pass
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_drop_inherited_job_locks)


def _warn_if_job_lock_stuck(path: str, fd: int) -> None:
    """Log when another process has held a job lock for too long."""
    try:
        holder = os.pread(fd, 64, 0).decode(errors="replace").split()
        pid, since = holder[0], int(holder[1])
    except (OSError, IndexError, ValueError):
        return
    now = time.time()
    held = now - since
    if held < _LOCK_BUSY_WARN_SECONDS:
        return
    if now - _LOCK_BUSY_WARNED.get(path, 0) < _LOCK_BUSY_WARN_SECONDS:
        return
    _LOCK_BUSY_WARNED[path] = now
    logger.warning(
        "Twitcharr job lock %s has been held by process %s for %d min; "
        "the job is skipped until it is released",
        os.path.basename(path), pid, int(held // 60),
    )


def _open_lock_file(path: str) -> int:
    try:
        return os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    except PermissionError:
        # Created by a process of another user. flock() needs no write access.
        return os.open(path, os.O_RDONLY)


_lock_fallback_warned = False


def _job_lock(settings: dict, name: str) -> str:
    """Take a cross-process job lock, or return "" when another process has it.

    flock() on a file in the data directory: the kernel releases it when the
    holding process ends, so a lock left by a crash or container restart can
    never block the job (the old create-exclusive lock file survived those
    and blocked until its TTL; taking over a stale one was racy). A forked
    child drops inherited locks (`_drop_inherited_job_locks`).
    """
    global _lock_fallback_warned
    data_dir = _data_dir(settings)
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, f".{name}.lock")
    if path in _LOCK_FDS:
        return ""  # already held by this process
    # A data folder on a network drive may not support locks at all. All
    # processes of one container still agree on a file in the temp folder.
    folder_id = hashlib.sha256(os.path.realpath(data_dir).encode("utf-8")).hexdigest()[:12]
    for candidate in (path, os.path.join(tempfile.gettempdir(), f"twitcharr-{folder_id}-{name}.lock")):
        _LOCK_PATHS.add(os.path.realpath(candidate))
        fd = -1
        try:
            fd = _open_lock_file(candidate)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _warn_if_job_lock_stuck(path, fd)
            os.close(fd)
            return ""
        except OSError as exc:
            if fd >= 0:
                os.close(fd)
            if not _lock_fallback_warned:
                _lock_fallback_warned = True
                logger.warning("Twitcharr cannot lock files in %s (%s), using the temp folder", data_dir, exc)
            continue
        _LOCK_BUSY_WARNED.pop(path, None)
        with contextlib.suppress(OSError):  # only for the "held by" warning above
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()} {int(time.time())}\n".encode())
        _LOCK_FDS[path] = fd
        return path
    return ""


def _wait_for_job_lock(settings: dict, name: str, seconds: float) -> str:
    deadline = time.monotonic() + seconds
    while True:
        lock = _job_lock(settings, name)
        if lock or time.monotonic() >= deadline:
            return lock
        time.sleep(0.25)


def _release_job_lock(path: str) -> None:
    fd = _LOCK_FDS.pop(path, None)
    if fd is not None:
        with contextlib.suppress(OSError):
            # Closing is not enough: a child forked a moment ago still has a copy of the fd.
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _stable_artwork_url(value: str | None) -> str:
    """Remove cache-busters that do not represent a guide-content change."""
    if not value:
        return ""
    parsed = urlsplit(str(value))
    query = [
        (key, item)
        for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in {"twarr_ts", "ts", "cache", "cache_bust", "cb", "_"}
    ]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _guide_semantic_fingerprint(entries: list[dict]) -> str:
    """Hash only changes that a media-server client can meaningfully display."""
    fields = []
    for entry in sorted(entries, key=lambda item: str(item.get("login") or "").lower()):
        fields.append({
            "login": str(entry.get("login") or "").lower(),
            "display_name": str(entry.get("display_name") or ""),
            "channel_name": str(entry.get("channel_name") or ""),
            "live": bool(entry.get("live")),
            # The programme title ends with the live viewer count, which changes
            # every minute; hashing it made Emby re-read the whole guide (all
            # tuners) on every 2-minute tick. Stream title and game are what a
            # viewer notices; the count follows with the next visible change.
            "stream_title": str(entry.get("stream_title") or ""),
            "game_name": str(entry.get("game_name") or ""),
            "channel_art": _stable_artwork_url(
                entry.get("icon_url_stable") or entry.get("icon_url")
            ),
            "programme_art": _stable_artwork_url(entry.get("program_icon_url")),
            # A new or moved scheduled stream, and the switch to "Coming up",
            # are visible guide changes.
            "schedule": [
                [seg.get("start"), seg.get("end"), seg.get("title"), seg.get("category")]
                for seg in entry.get("schedule") or []
            ],
            "schedule_days": entry.get("schedule_days") or [],
            "upcoming": [(entry.get("upcoming") or {}).get("start") or "", entry.get("upcoming_phase") or ""],
            # Switching offline programmes on or off adds or removes guide rows.
            "offline_programmes": bool(entry.get("offline_programmes", True)),
            # A recorded programme begins with the stream (epg._programme_window). The media server has to know that
            # before it can record: also when the channel was already live when recording was switched on.
            "recorded_from": str(entry.get("started_at") or "") if entry.get("live") and entry.get("record") else "",
        })
    payload = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _media_refresh_spacing_ok(state: dict, now: float) -> bool:
    last_ok = float(state.get("last_media_server_refresh_at") or 0)
    last_try = max(last_ok, float(state.get("last_media_server_attempt_at") or 0))
    # Several changes within a minute are bundled into one media-server refresh
    # (a refresh re-reads every tuner and takes 10-20 s on Emby); after a failed
    # attempt the next one waits longer.
    spacing = MEDIA_SERVER_REFRESH_RETRY_SECONDS if last_try > last_ok else MEDIA_SERVER_REFRESH_MIN_SPACING_SECONDS
    return _due(last_try, spacing, now)


def _scheduled_media_refresh_due(state: dict, fingerprint: str, now: float) -> bool:
    if not _media_refresh_spacing_ok(state, now):
        return False
    return (
        state.get("last_guide_semantic_fingerprint") != fingerprint
        or bool(state.get("media_refresh_owed"))
        or _due(state.get("last_media_server_refresh_at"), MEDIA_SERVER_REFRESH_MAX_AGE_SECONDS, now)
    )


def _ttvlol_due(settings: dict, state: dict, now: float) -> bool:
    """Once per server-local day, or while no ttv.lol file is there."""
    from . import ttvlol

    data_dir = _data_dir(settings)
    checked_today = state.get("last_ttvlol_day") == time.strftime("%Y-%m-%d", time.localtime(now))
    if checked_today and os.path.exists(ttvlol.plugin_file(data_dir)):
        return False
    # False during the pause after a failed attempt.
    return ttvlol.needs_check(data_dir, max_age_hours=0)


def _live_logins(entries: list[dict]) -> list[str]:
    return sorted({str(e.get("login") or "").lower() for e in entries if e.get("live") and e.get("login")})


def _media_server_configured(settings: dict) -> bool:
    return bool(_text_setting(settings, "media_server_url") and _text_setting(settings, "media_server_api_key"))


def _sync_fingerprint(settings: dict, guide_fingerprint: str) -> str:
    """Guide content plus settings and version: a changed setting or an update must also reach Dispatcharr."""
    payload = json.dumps([settings, _MANIFEST.get("version")], ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(f"{guide_fingerprint}|{payload}".encode("utf-8")).hexdigest()


def _points_elsewhere(settings: dict) -> bool:
    """True when the StreamProfile or the guide source is gone or belongs to other files than ours.

    Changed by hand, or right after an update: a process that has not noticed
    the new version yet may write the paths of the old one once more.
    """
    from . import epg, streamlink_setup

    data_dir = _data_dir(settings)
    source = epg.find_epg_source(data_dir)
    return (
        source is None or source.file_path != epg.xmltv_path(data_dir)
        or not streamlink_setup.stream_profile_starts(data_dir)
    )


def _live_check_action(
    state: dict, sync_fingerprint: str, now: float, *, dropping: bool = False, displaced: bool = False
) -> str:
    """Decide what one Twitch live check leads to.

    Twitch is asked every scheduler tick (anonymous Twitch has no push), but
    Dispatcharr is only written when something changed. `dropping`: a channel
    went offline and is not confirmed yet, see lineup.OFFLINE_CONFIRM_SECONDS.
    `displaced`: something in Dispatcharr does not match, see _points_elsewhere.
    """
    if displaced or _due(state.get("last_epg_refresh"), FULL_SYNC_SECONDS, now):
        return "sync"  # viewer counts and Dispatcharr guide self-heal
    if state.get("last_synced_fingerprint") != sync_fingerprint:
        return "sync"
    return "confirm-offline" if dropping else "unchanged"


def _settings_have_twitch_inputs(settings: dict) -> bool:
    """False for an empty field and for one with nothing but comments."""
    from . import twitch_api as tw

    problems: list[str] = []
    return bool(tw.parse_login_list(_text_setting(settings, "channels"), problems) or problems)


def _set_paused(settings: dict, paused: bool) -> None:
    """Uninstall pauses the schedulers of all processes; the next sync action lifts that.

    The marker names the PluginConfig row, so it does not outlive the plugin:
    deleted and installed again, it has a new row and starts by itself.
    """
    from apps.plugins.models import PluginConfig

    if not paused and not _load_schedule_state(settings).get("paused"):
        return
    config_id = PluginConfig.objects.filter(key=PLUGIN_KEY).values_list("id", flat=True).first()
    with _schedule_state(settings) as state:
        if not paused:
            state.pop("paused", None)
            return
        state["paused"] = str(config_id)
        for key in ("last_synced_fingerprint", "last_epg_refresh", "last_live_check", "media_run", "media_logos"):
            state.pop(key, None)


def _automatic_work_allowed(settings: dict) -> bool:
    """False after Uninstall, while the plugin is disabled, and once it is deleted."""
    config = _enabled_config()
    return config is not None and _load_schedule_state(settings).get("paused") != str(config[0])


def _run_scheduled_tick() -> None:
    """One scheduler pass: ask Twitch, compare, write, then the slow side work.

    Several processes run this loop. Whoever gets the live-check lock does the
    pass; the side work has locks of its own, so a slow media server or
    download never delays the next live check.
    """
    config = _enabled_config()
    if config is None or _load_schedule_state(config[1]).get("paused") == str(config[0]):
        return
    settings = config[1]
    try:
        _write_player_files(settings)  # the switches count for the next stream, also while Twitch does not answer
    except Exception as e:
        _warn_of_failure("Writing the player's settings", e)
    check = _live_check(settings)
    if check is None:
        return
    _serve_media_server(settings, check)
    _upkeep(settings, check)


def _warn_of_failure(what: str, error: Exception) -> None:
    """Log what fails with every check once per hour: a full disk or an outage would fill the log with tracebacks."""
    from django.db import InterfaceError, OperationalError

    from .twitch_api import warn_rarely

    outage = isinstance(error, (OSError, RuntimeError, OperationalError, InterfaceError))
    warn_rarely(f"{what}:{type(error).__name__}", 3600, "%s failed: %s", what, error, exc_info=not outage)


def _live_check(settings: dict) -> _Check | None:
    """Ask Twitch and bring Dispatcharr in line; None when this process has nothing to follow up on."""
    from . import epg, lineup

    lock = _job_lock(settings, "epg_refresh")
    if not lock:
        return None
    try:
        if not _automatic_work_allowed(settings):
            return None
        # Every Celery worker process runs its own scheduler loop; the
        # shared state keeps Twitch at one check per tick overall.
        now = time.time()
        if not _due(_load_schedule_state(settings).get("last_live_check"), SCHEDULER_POLL_SECONDS - 5, now):
            return None
        check = _gather_entries(settings) if _settings_have_twitch_inputs(settings) else None
        nothing = _why_nothing_to_sync(settings, check)
        if nothing:
            _skip_live_check(settings, nothing)
            return None
        _report_once_a_day(settings, _check_notes(check))

        state = _load_schedule_state(settings)
        fingerprint = _sync_fingerprint(settings, _guide_semantic_fingerprint(check.entries))
        action = _live_check_action(
            state, fingerprint, now, dropping=bool(check.lineup.dropping),
            # Without its record in the memory nobody would find a channel that is still to be deleted.
            displaced=bool(lineup.channel_ids(check.lineup.dropped)) or _points_elsewhere(settings),
        )
        healing = not _due(state.get("last_channels_created"), HEAL_SECONDS, now)
        if (action == "sync" or healing) and not _automatic_work_allowed(settings):
            return None  # disabled, deleted or uninstalled while Twitch was answering
        if action == "sync":
            _remember_sync(settings, check, _write_lineup(settings, check))
            return check
        lineup.save(_data_dir(settings), check.memory)
        healed = _heal_guide(settings, check.entries) if healing else None
        repaired = bool(healed and (healed["programs_healed"] or healed["epg_link"]["linked_channels"]))
        if repaired:
            epg.invalidate_dispatcharr_output_cache()
        with _schedule_state(settings) as state:
            state["last_live_check"] = int(time.time())
            state["last_live_check_action"] = action
            state["last_epg_status"] = "ok"
            state.pop("last_epg_error", None)
            state.pop("last_epg_skip_reason", None)
            if repaired:
                state["media_refresh_owed"] = True
        return check
    except Exception as e:
        _warn_of_failure("Twitcharr check", e)
        with contextlib.suppress(Exception):
            _write_player_files_anew()
        with contextlib.suppress(OSError), _schedule_state(settings) as state:  # full disk: nothing to note it in
            state.update({
                "last_epg_status": "error",
                "last_epg_error": str(e),
                # Keeps the other worker processes from retrying at once.
                "last_live_check": int(time.time()),
            })
        return None
    finally:
        _release_job_lock(lock)


def _skip_live_check(settings: dict, reasons: list[str]) -> None:
    """There is no usable lineup in the settings: leave Dispatcharr alone and say why."""
    if not _settings_have_twitch_inputs(settings):
        _release_recordings(settings)
    _report_once_a_day(settings, {reason: reason for reason in reasons})
    with _schedule_state(settings) as state:
        state.pop("last_epg_error", None)
        state.update({
            "last_live_check": int(time.time()),
            "last_epg_status": "skipped",
            "last_epg_skip_reason": " ".join(reasons),
        })


# How long the side work waits for a guide refresh when a recording can only
# start once the media server has the live programme.
RECORDING_GUIDE_WAIT_SECONDS = 20


def _serve_media_server(settings: dict, check: _Check) -> None:
    """Bring Emby/Jellyfin in line with Dispatcharr: guide, recordings, channel logos."""
    lock = _job_lock(settings, "media_server")
    if not lock:
        return  # the previous pass is still waiting for the server
    try:
        if not _automatic_work_allowed(settings):
            return
        if not _media_server_configured(settings):
            if _load_schedule_state(settings).get("recordings"):
                _release_recordings(settings)
            return
        progress = _follow_guide_refresh(settings)
        state = _load_schedule_state(settings)
        if progress != "running" and _scheduled_media_refresh_due(
            state, state.get("guide_fingerprint") or "", time.time()
        ):
            started = _start_guide_refresh(settings)
            if started.get("status") == "error":
                _report_once_a_day(settings, {"media server": f"Emby/Jellyfin guide refresh: {started.get('message')}"})
        recordings = state.get("recordings") or {}
        if _recordings_wanted(settings, recordings, check) - set(recordings):
            deadline = time.monotonic() + RECORDING_GUIDE_WAIT_SECONDS
            while _load_schedule_state(settings).get("media_run") and time.monotonic() < deadline:
                time.sleep(2)
                progress = _follow_guide_refresh(settings)
        if not _automatic_work_allowed(settings):
            return  # switched off meanwhile: a recording started now would never be ended
        try:
            _sync_recordings(settings, check, new_guide=progress == "done")
        except Exception as e:
            _warn_of_failure("Twitcharr recording update", e)
        # Channel items get recreated by a guide refresh, so check them all then.
        _sync_media_logos(settings, force=progress == "done")
    except Exception as e:
        _warn_of_failure("Twitcharr media-server update", e)
    finally:
        _release_job_lock(lock)


def _upkeep(settings: dict, check: _Check) -> None:
    """Slow jobs that only need the internet: ttv.lol, proxies, stream schedules, first measurement."""
    lock = _job_lock(settings, "upkeep")
    if not lock:
        return
    try:
        if not _automatic_work_allowed(settings):
            return
        for name, job in (
            ("download of the lists", _scheduled_lists),
            ("ttv.lol update", _scheduled_ttvlol_update),
            ("ttv.lol proxy ranking", _scheduled_proxy_ranking),
            ("stream schedule download", _download_schedules),
            ("bandwidth check", _first_bandwidth_check),
        ):
            try:
                job(settings, check)
            except Exception as e:
                _warn_of_failure(f"Twitcharr {name}", e)
    finally:
        _release_job_lock(lock)


def _scheduled_lists(settings: dict, _check: _Check) -> None:
    if _asks_github(settings):
        _renew_lists(settings)


def _scheduled_ttvlol_update(settings: dict, _check: _Check) -> None:
    if not _asks_github(settings) or not _ttvlol_due(settings, _load_schedule_state(settings), time.time()):
        return
    try:
        result = _run_update_ttvlol(settings, force=False)
    except Exception as e:
        # ttvlol remembers when to try again.
        logger.warning("Scheduled ttv.lol update failed: %s", e)
        outcome = {"last_ttvlol_status": "error", "last_ttvlol_error": str(e)}
    else:
        outcome = {
            "last_ttvlol_day": time.strftime("%Y-%m-%d", time.localtime()),
            "last_ttvlol_status": "ok",
            "last_ttvlol_result": result,
            "last_ttvlol_error": None,
        }
    with _schedule_state(settings) as state:
        state.update({"last_ttvlol_check": int(time.time()), **outcome})


def _scheduled_proxy_ranking(settings: dict, check: _Check) -> None:
    """Only while there is something to watch."""
    if _live_logins(check.entries) and _proxy_rank_due(settings, _load_schedule_state(settings), time.time()):
        _rank_proxies(settings)


def _download_schedules(settings: dict, check: _Check) -> None:
    """Fetch due stream schedules; the next live check sees and writes the changes."""
    if not _bool_setting(settings, "show_schedule", True):
        return
    from . import schedule

    channels = {login: user.id for login, user in check.lineup.users.items() if user.id}
    if channels:
        schedule.refresh_schedules(channels, _data_dir(settings))


def _first_bandwidth_check(settings: dict, _check: _Check) -> None:
    """Automatic quality without any measurement yet (fresh install): measure once.

    Later the runner measures before every start.
    """
    if not _bandwidth_check_due(settings, _load_schedule_state(settings)):
        return
    from . import bandwidth

    try:
        _record_bandwidth(settings, bandwidth.measure_bandwidth_quick())
    except Exception as exc:
        logger.info("Twitcharr could not measure the connection yet: %s", exc)
        # No retry every tick: every stream start measures anyway.
        with _schedule_state(settings) as state:
            state["last_bandwidth_at"] = int(time.time())
        return
    with _schedule_state(settings) as state:
        state["last_epg_refresh"] = 0  # the next check writes the measured quality into the StreamProfile


def _follow_plugin_reload() -> bool:
    """Apply a plugin reload that another Dispatcharr process announced.

    The scheduler runs in Celery worker processes that never execute plugin
    actions. Dispatcharr's plugin-leader-election thread normally follows the
    shared reload token there, but forked children do not inherit that thread
    and a long-running parent was seen keeping the old module for days: the
    guide kept being refreshed with old code until Dispatcharr restarted.
    Without a live leader thread in this process, run the same cached
    discovery it would, which reloads only when the token is newer. With one,
    leave it to Dispatcharr so two reloads never run concurrently.
    """
    if any(t.name == "plugin-leader-election" and t.is_alive() for t in threading.enumerate()):
        return False
    try:
        from apps.plugins.loader import PluginManager

        manager = PluginManager.get()
        get_token = getattr(manager, "_get_reload_token", None)
        seen = getattr(manager, "_last_reload_token", None)
        if not callable(get_token) or not isinstance(seen, (int, float)) or get_token() <= seen:
            return False
        manager.discover_plugins(sync_db=False, use_cache=True)
        return True
    except Exception:
        logger.debug("Twitcharr could not follow a plugin reload", exc_info=True)
        return False


def _scheduler_loop() -> None:
    # Self-update / plugin reload swaps the module behind the running thread.
    # When that happens, every relative import in this loop raises
    # ModuleNotFoundError ('_dispatcharr_plugin_twitcharr' is gone from
    # sys.modules) and we'd spam the log forever. Bail out instead — the
    # freshly loaded module starts its own scheduler in Plugin.__init__.
    own_module = __name__
    own = sys.modules.get(own_module)
    logger.info("Twitcharr self-scheduler started")
    while not _scheduler_stop.is_set():
        if _follow_plugin_reload() and _scheduler_stop.is_set():
            return
        current = sys.modules.get(own_module)
        if current is None or (own is not None and current is not own):
            logger.info("Twitcharr scheduler exiting: module %s was unloaded or replaced", own_module)
            return
        try:
            from django.db import close_old_connections

            close_old_connections()
            if _plugin_was_deleted():
                logger.info("Twitcharr scheduler exiting: the plugin was deleted")
                _remove_unmanaged_data_dir()
                return
            _run_scheduled_tick()
        except ImportError as exc:
            logger.info("Twitcharr scheduler exiting after plugin reload: %s", exc)
            return
        except Exception as e:
            _warn_of_failure("Twitcharr scheduler tick", e)
        finally:
            try:
                from django.db import close_old_connections

                close_old_connections()
            except Exception:
                logger.exception("Twitcharr scheduler could not close its database connection")
        _scheduler_stop.wait(SCHEDULER_POLL_SECONDS)
    logger.info("Twitcharr self-scheduler stopped")


def _start_scheduler() -> bool:
    global _scheduler_thread
    if not _is_celery_worker():
        return False
    with _scheduler_lock:
        if _scheduler_thread and _scheduler_thread.is_alive():
            return False
        _scheduler_stop.clear()
        _scheduler_thread = threading.Thread(
            target=_scheduler_loop,
            name="TwitcharrScheduler",
            daemon=True,
        )
        _scheduler_thread.start()
        return True


def _stop_scheduler() -> bool:
    global _scheduler_thread
    with _scheduler_lock:
        if not _scheduler_thread or not _scheduler_thread.is_alive():
            return False
        _scheduler_stop.set()
        if _scheduler_thread is not threading.current_thread():
            _scheduler_thread.join(timeout=5)
        return True


def _delete_legacy_celery_tasks() -> dict:
    """Remove the periodic tasks of very old versions, if any are left."""
    try:
        from django_celery_beat.models import PeriodicTask

        from core.scheduling import delete_periodic_task

        names = (LEGACY_EPG_TASK_NAME, LEGACY_TTVLOL_TASK_NAME)
        found = set(PeriodicTask.objects.filter(name__in=names).values_list("name", flat=True))
        for name in found:
            delete_periodic_task(name)
    except Exception:
        logger.debug("Could not look for old periodic tasks", exc_info=True)
        found = set()
    return {
        "legacy_epg_task_removed": LEGACY_EPG_TASK_NAME in found,
        "legacy_ttvlol_task_removed": LEGACY_TTVLOL_TASK_NAME in found,
    }


def _ensure_schedule_running(settings: dict) -> dict:
    """Make sure the background scheduler is running and report its status."""
    started = _start_scheduler()
    return {
        "status": "ok",
        # Actions may run in a web worker; the scheduler lives in Celery workers.
        "scheduler": "running" if _scheduler_is_running() else "running in background worker processes",
        "started_now": started,
        "epg_refresh": f"Twitch checked every {SCHEDULER_POLL_SECONDS} s; Dispatcharr and media server updated only on changes",
        "ttvlol_update": "newest verified release, " + (
            "checked daily at midnight (server time)" if _asks_github(settings) else "with Sync now or Update ttv.lol"),
        **_delete_legacy_celery_tasks(),
    }


class _Busy(Exception):
    """An action cannot run right now; the text tells the user why."""


# Longest wait of a button for a scheduled check that is still running.
ACTION_WAIT_SECONDS = 45


@contextlib.contextmanager
def _sync_action(settings: dict) -> Iterator[None]:
    """Run one sync action at a time and never next to a scheduled check. Lifts the pause after Uninstall."""
    installed = _automatic_work_allowed(settings)
    action_lock = _job_lock(settings, "action")
    if not action_lock:
        raise _Busy("Twitcharr is already busy with a sync or refresh that was started before. Wait until it is done.")
    check_lock = ""
    try:
        check_lock = _wait_for_job_lock(settings, "epg_refresh", ACTION_WAIT_SECONDS)
        if not check_lock:
            raise _Busy("The automatic Twitch check is still running. Try again in a minute.")
        if installed:
            _stop_after_uninstall(settings)  # pressed while this one was waiting
        _set_paused(settings, False)
        yield
    finally:
        _release_job_lock(check_lock)
        _release_job_lock(action_lock)


@contextlib.contextmanager
def _exclusive_action(settings: dict, name: str, seconds: float, message: str) -> Iterator[None]:
    lock = _wait_for_job_lock(settings, name, seconds)
    if not lock:
        raise _Busy(message)
    try:
        yield
    finally:
        _release_job_lock(lock)


# ---------------------------------------------------------------------------
# Plugin class
# ---------------------------------------------------------------------------

class Plugin:
    name = "Twitcharr"
    version = str(_MANIFEST.get("version") or "1.5.1")
    description = (
        "Twitch Live TV for Dispatcharr with anonymous metadata, Streamlink "
        "playback, XMLTV guide data and channel sync. No Twitch sign-in required."
    )
    author = "eliasbruno124"
    help_url = GITHUB_REPO_URL
    donate_url = DONATE_URL

    fields: list[dict] = _MANIFEST.get("fields", [])
    actions: list[dict] = _MANIFEST.get("actions", [])

    def __init__(self):
        try:
            from .output_guard import install
            if install():
                logger.info("Twitcharr output lifecycle guard enabled (pid=%s)", os.getpid())
        except Exception:
            logger.warning("Twitcharr output lifecycle guard unavailable")
        try:
            _stop_superseded_schedulers()
            _start_scheduler()
        except Exception:
            logger.exception("Could not start persisted Twitcharr scheduler")

    def run(self, action: str, params: dict, context: dict):
        settings = _merge_defaults((context or {}).get("settings") or {})
        if _migrate_legacy_settings():
            settings = _load_settings()
        plugin_logger = (context or {}).get("logger") or logger
        progress = (context or {}).get("report_progress") or _no_progress
        params = params or {}

        try:
            validation = _validate_settings(settings)
            if validation["errors"] and action != "uninstall":
                progress(100, "Action not completed: invalid settings")
                return {
                    "status": "error",
                    "message": "Plugin settings are invalid: " + " ".join(validation["errors"]),
                    "validation": validation,
                }

            result: dict
            if action in SYNC_ACTIONS:
                with _sync_action(settings):
                    result = _run_setup(settings, progress, github=action not in SYNC_WITHOUT_GITHUB)
            elif action == "update_ttvlol":
                result = _run_update_ttvlol(settings, force=_bool_setting(params, "force", False))
            elif action == "refresh_media_server":
                with _exclusive_action(
                    settings, "media_server", ACTION_WAIT_SECONDS,
                    "Twitcharr is still updating the media server. Try again in a minute.",
                ):
                    result = _run_refresh_media_server(settings, progress)
            elif action == "measure_bandwidth":
                with _exclusive_action(settings, "bandwidth", 0, "A measurement is already running."):
                    result = _run_measure_bandwidth(settings)
            elif action == "test_proxies":
                result = _run_test_proxies(settings)
            elif action == "uninstall":
                result = _run_uninstall(settings)
            else:
                result = {"status": "error", "message": f"Unknown action: {action}"}
            if validation["warnings"] and action != "uninstall":
                result["validation"] = validation
                _with_notes(result, validation["warnings"])
            # Dispatcharr keeps the final progress text; it must match the outcome.
            progress(100, {
                "ok": "Completed",
                "partial": "Not fully completed: see result",
                "error": "Action failed: see result",
                "skipped": "Skipped: see result",
            }.get(result.get("status"), "See action result"))
            return result
        except _Busy as busy:
            progress(100, "Not completed: another task is running")
            return {"status": "partial", "message": str(busy)}
        except Exception as e:
            progress(100, "Action failed: see result")
            plugin_logger.exception("Action %s failed", action)
            return {"status": "error", "message": str(e)}

    def stop(self, context: dict | None = None):
        context = context or {}
        reason = str(context.get("reason") or "").strip().lower()
        uninstall_reasons = {
            "delete",
            "deleted",
            "remove",
            "removed",
            "uninstall",
            "uninstalled",
        }

        try:
            settings = _merge_defaults(context.get("settings") or {})
            if reason in uninstall_reasons:
                return _outside_transaction(lambda: _run_uninstall(settings, deleted=True))
            _stop_scheduler()
            if reason == "disable":
                # Nobody would end them any more once the streamer goes offline.
                _release_recordings(settings)
            return {
                "status": "ok",
                "message": "Scheduler stopped.",
                "reason": reason or "stop",
            }
        except Exception as e:
            logger.exception("Failed to stop Twitcharr plugin")
            return {"status": "error", "message": str(e)}
