"""Emby / Jellyfin: guide refresh, tuner address and channel pictures.

Both servers expose the same `/ScheduledTasks` API. Twitcharr finds the
"Refresh Guide" task by `Key == "RefreshGuide"` (or by name) and POSTs to
`/ScheduledTasks/Running/{id}`, so that the server reads Dispatcharr's guide
again after a change. `start_guide_refresh` only starts it, because a run takes
10 to 20 seconds and more; `check_guide_refresh` tells later how it went.

The same code path works for:
  * Jellyfin 10.8+ (X-MediaBrowser-Token / X-Emby-Token)
  * Emby 4.x   (X-Emby-Token)
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

from . import web

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 15
TUNER_HOST_TIMEOUT = 6
# For everything `start_guide_refresh` and `check_guide_refresh` ask, together.
START_BUDGET_S = 15
CHECK_BUDGET_S = 6
# A run shows up within seconds. When nothing has happened after this long, the trigger was lost.
RUN_SHOWS_UP_S = 60
IMAGE_WARM_TIMEOUT = 6
IMAGE_WARM_LIMIT = 80
# Hard wall-clock budget for the whole warmup. Without it, a slow or
# unreachable media server turns the warmup into up to ~80 sequential
# timeouts (several minutes).
IMAGE_WARM_BUDGET_S = 25
# Thousands of Live TV channels are listed in one answer.
MAX_LIST_BYTES = 32_000_000
GUIDE_TASK_KEY = "RefreshGuide"
TWITCH_TUNER_TAG = "twitch"
NOT_CONFIGURED = "Emby/Jellyfin URL or API key not configured"

# Line breaks, spaces and invisible characters that come along when a key or an address is copied.
_COPIED = re.compile("[\\s\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]+")


class ServerError(Exception):
    """The media server did not do what was asked. The text is safe to show: no key, no address parameters."""


def _headers(api_key: str) -> dict[str, str]:
    return {
        "X-Emby-Token": api_key,
        "X-MediaBrowser-Token": api_key,
        "Authorization": f'MediaBrowser Token="{api_key}"',
        "Accept": "application/json",
        "User-Agent": "Twitcharr",
    }


def _clean_key(api_key: str) -> str:
    key = _COPIED.sub("", api_key or "")
    if not re.fullmatch(r"[!#-~]+", key):
        raise ServerError("The API key contains characters no key has; copy it again")
    return key


def _normalize_url(url: str) -> str:
    """The server's base address, "" if `url` is not an address."""
    url = _COPIED.sub("", url or "")
    if not url:
        return ""
    if not url.lower().startswith(("http://", "https://")):
        url = "http://" + url
    # Credentials belong in the API-key setting; a "?api_key=..." pasted
    # into the URL would otherwise end up in logs and action results.
    parts = urlsplit(_redact_url(url))
    if not parts.hostname:
        return ""
    # Copied from the browser: http://emby:8096/web/index.html
    path = re.sub(r"/web(/[^/]*)?$", "", parts.path.rstrip("/"))
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _redact_url(url: str) -> str:
    """Scheme, host and path only: tuner URLs can carry credentials."""
    try:
        parts = urlsplit(url or "")
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"  # IPv6 literal
        if parts.port:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return ""


def _configured(base_url: str, api_key: str) -> bool:
    return bool((base_url or "").strip() and (api_key or "").strip())


class Server:
    """Emby or Jellyfin. All calls together end after `budget` seconds."""

    def __init__(self, base_url: str, api_key: str, budget: float, session: requests.Session | None = None):
        self.base = _normalize_url(base_url)
        if not self.base:
            raise ServerError("The Emby/Jellyfin URL is not a valid address")
        self.headers = _headers(_clean_key(api_key))
        self.session = session or web.Session()
        self.deadline = time.monotonic() + budget

    def call(self, method: str, path: str, *, seconds: float = TUNER_HOST_TIMEOUT, max_bytes: int = web.MAX_BYTES,
             headers: dict[str, str] | None = None, **kwargs) -> requests.Response:
        """The answer with whatever status it has. ServerError if there is none, or if it could only mislead."""
        seconds = min(seconds, self.deadline - time.monotonic())
        if seconds <= 0:
            raise ServerError(f"{self.base} answers too slowly")
        try:
            resp = web.request(method, f"{self.base}{path}", seconds=seconds, max_bytes=max_bytes, session=self.session,
                               headers={**self.headers, **(headers or {})}, **kwargs)
        except requests.RequestException as exc:
            raise ServerError(f"Cannot reach {self.base}: {web.reason(exc)}") from None
        if resp.is_redirect:
            # Followed, a POST would arrive as a GET and do nothing, and the key would go to another address.
            target = _redact_url(urljoin(f"{self.base}{path}", resp.headers["Location"])).removesuffix(path)
            raise ServerError(f"{self.base} redirects to {target or 'another address'}; enter that address instead")
        if resp.status_code == 401:
            raise ServerError("Authentication rejected (check API key)")
        if resp.status_code == 403:
            raise ServerError("The server refuses access (403); check the API key and what it may do")
        return resp

    def get(self, path: str, **kwargs) -> Any:
        """The JSON answer to a GET."""
        resp = self.call("GET", path, **kwargs)
        if resp.status_code != 200:
            hint = "; check the URL" if resp.status_code == 404 else ""
            raise ServerError(f"GET {path} failed ({resp.status_code}){hint}")
        try:
            return resp.json()
        except (ValueError, RecursionError):
            raise ServerError(f"GET {path} returned something other than JSON") from None


def _extract_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        payload = payload.get("Items")
    return [i for i in payload if isinstance(i, dict)] if isinstance(payload, list) else []


def _is_jellyfin(server: Server) -> bool:
    resp = server.call("GET", "/System/Info/Public")
    try:
        info = resp.json()
    except (ValueError, RecursionError):
        return False
    return isinstance(info, dict) and "jellyfin" in str(info.get("ProductName") or "").lower()


# ---------------------------------------------------------------------------
# Tuner address
# ---------------------------------------------------------------------------

def _provider_options(host: dict[str, Any]) -> dict[str, Any]:
    options = host.get("ProviderOptions") or {}
    if isinstance(options, str):
        try:
            parsed = json.loads(options)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return options if isinstance(options, dict) else {}


def _is_twitcharr_tuner_host(host: dict[str, Any]) -> bool:
    if str(host.get("Type") or "").lower() != "m3u":
        return False
    raw_tags = _provider_options(host).get("RequiredTags") or []
    if isinstance(raw_tags, str):
        raw_tags = raw_tags.split(",")
    return isinstance(raw_tags, list) and TWITCH_TUNER_TAG in [str(tag).strip().lower() for tag in raw_tags]


def _safe_m3u_url(existing_url: str, safe_m3u_path: str) -> str:
    try:
        current = urlsplit((existing_url or "").strip())
        safe = urlsplit((safe_m3u_path or "").strip())
    except ValueError:
        return ""
    if not current.scheme or not current.netloc or not safe.path:
        return ""
    return urlunsplit((current.scheme, current.netloc, safe.path, safe.query, safe.fragment))


def ensure_twitcharr_m3u_tuner(
    *,
    base_url: str,
    api_key: str,
    safe_m3u_path: str,
) -> dict[str, Any]:
    """Update Emby M3U tuner hosts tagged for Twitcharr to the safe URL.

    Jellyfin has no tags on tuners and no way to list them, so its tuner stays
    as the user set it up.
    """
    if not _configured(base_url, api_key) or not (safe_m3u_path or "").strip():
        return {"status": "skipped", "message": "Media-server URL, API key or M3U path not configured"}
    try:
        return _update_tuners(Server(base_url, api_key, START_BUDGET_S), safe_m3u_path.strip())
    except ServerError as exc:
        return {"status": "error", "message": str(exc)}


def _update_tuners(server: Server, path: str) -> dict[str, Any]:
    if server.call("GET", "/LiveTv/TunerHosts").status_code in (404, 405):
        return {"status": "skipped", "message": "This server does not list its tuners; set the M3U URL there"}
    payload = server.get("/LiveTv/TunerHosts")
    checked = 0
    updated: list[dict[str, str]] = []
    unchanged: list[str] = []
    errors: list[str] = []
    for host in _extract_items(payload):
        if not _is_twitcharr_tuner_host(host):
            continue
        checked += 1
        host_id = str(host.get("Id") or "")
        old_url = str(host.get("Url") or "")
        new_url = _safe_m3u_url(old_url, path)
        if not new_url:
            errors.append(f"{host_id or 'unknown'}: cannot build safe tuner URL")
            continue
        if old_url == new_url:
            unchanged.append(host_id)
            continue
        statuses = []
        for method in ("POST", "PUT"):
            update = server.call(method, "/LiveTv/TunerHosts", json={**host, "Url": new_url})
            if update.status_code in (200, 204):
                updated.append({"id": host_id, "old_url": _redact_url(old_url), "new_url": _redact_url(new_url)})
                break
            statuses.append(f"{method} returned {update.status_code}")
        else:
            errors.append(f"{host_id or 'unknown'}: {', '.join(statuses)}")

    if not checked:
        return {"status": "skipped", "message": "No M3U tuner host with RequiredTags including Twitch found"}
    result: dict[str, Any] = {"status": "ok", "checked": checked, "updated": updated, "unchanged": unchanged}
    if errors:
        return {**result, "status": "error", "message": "Could not update every Twitcharr tuner host", "errors": errors}
    if updated:
        return {**result, "message": f"Updated {len(updated)} Twitcharr tuner host(s) to the safe M3U URL"}
    return {**result, "message": "Twitcharr tuner host already uses the safe M3U URL"}


# ---------------------------------------------------------------------------
# Guide refresh
# ---------------------------------------------------------------------------

# Path parts that mark an XMLTV listing provider as Dispatcharr's guide (or
# Twitcharr's own file).
DISPATCHARR_XMLTV_MARKERS = ("/output/epg", "twitch.xmltv")


def _expire_jellyfin_xmltv_cache(server: Server) -> dict[str, Any]:
    """Make Jellyfin download Dispatcharr's XMLTV again on the next guide refresh.

    Jellyfin keeps a downloaded XMLTV file for one hour
    (XmlTvListingsProvider._maxCacheAge); "Refresh Guide" alone re-reads that
    cached copy, so a streamer who went live stayed "Offline" in Jellyfin for
    up to an hour. Saving the listing provider unchanged is Jellyfin's own way
    to drop the cache (ListingsManager.SaveListingProvider). Emby does not
    cache like this and is left alone.
    """
    try:
        config = server.get("/System/Configuration/livetv")
        providers = config.get("ListingProviders") if isinstance(config, dict) else None
        saved = 0
        for provider in _extract_items(providers):
            if str(provider.get("Type") or "").lower() != "xmltv" or not any(
                    marker in str(provider.get("Path") or "") for marker in DISPATCHARR_XMLTV_MARKERS):
                continue
            resp = server.call("POST", "/LiveTv/ListingProviders", json=provider, seconds=DEFAULT_TIMEOUT,
                               params={"validateLogin": "false", "validateListings": "false"})
            if resp.status_code not in (200, 204):
                raise ServerError(f"POST /LiveTv/ListingProviders failed ({resp.status_code})")
            saved += 1
        return {"status": "ok", "message": f"{saved} XMLTV listing provider(s) re-read", "providers": saved}
    except ServerError as exc:
        return {"status": "error", "message": f"XMLTV cache refresh failed: {exc}"}


def _guide_task(server: Server) -> dict[str, Any]:
    tasks = [task for task in _extract_items(server.get("/ScheduledTasks")) if task.get("Id")]
    for task in tasks:
        if task.get("Key") == GUIDE_TASK_KEY:
            return task
    for task in tasks:
        name = str(task.get("Name") or "").lower()
        if "guide" in name and "refresh" in name:
            return task
    raise ServerError("No 'Refresh Guide' scheduled task found on server")


def _is_running(task: dict[str, Any]) -> bool:
    return str(task.get("State") or "idle").lower() != "idle"


def _last_run(task: dict[str, Any]) -> list[str]:
    """Start, end and outcome of the last finished run."""
    result = task.get("LastExecutionResult")
    if not isinstance(result, dict):
        result = {}
    return [str(result.get(key) or "") for key in ("StartTimeUtc", "EndTimeUtc", "Status")]


def start_guide_refresh(
    *,
    base_url: str,
    api_key: str,
    safe_m3u_path: str = "",
    ensure_tuner: bool = True,
) -> dict[str, Any]:
    """Let Emby or Jellyfin read the guide again, without waiting for it. Never raises.

    `status` in the returned dict:
      * "started": a run began after this call. `marker` (can be stored as
        JSON) is for `check_guide_refresh`.
      * "busy": a run is going on that began earlier and may have read the
        guide before the change. Both servers drop a trigger that arrives
        during a run, so this change needs another call later.
      * "error" or "skipped", see `message`.
    """
    if not _configured(base_url, api_key):
        return {"status": "skipped", "message": NOT_CONFIGURED, "marker": None}
    details: dict[str, Any] = {}
    try:
        server = Server(base_url, api_key, START_BUDGET_S)
        task = _guide_task(server)
        details = {"task_id": task["Id"], "task_name": str(task.get("Name") or "Refresh Guide")}
        if _is_running(task):
            return {"status": "busy", "message": f"{server.base} is still busy with an earlier guide refresh",
                    "marker": None, **details}
        details["tuner_update"] = {"status": "skipped", "message": "Tuner host check skipped"}
        details["xmltv_cache"] = {"status": "skipped", "message": "not Jellyfin"}
        if _is_jellyfin(server):
            details["xmltv_cache"] = _expire_jellyfin_xmltv_cache(server)
        elif ensure_tuner and (safe_m3u_path or "").strip():
            try:
                details["tuner_update"] = _update_tuners(server, safe_m3u_path.strip())
            except ServerError as exc:
                details["tuner_update"] = {"status": "error", "message": str(exc)}
        # A saved listing provider or tuner can make the server refresh the guide by itself.
        last_run = _last_run(task)
        if not _is_running(_guide_task(server)):
            resp = server.call("POST", f"/ScheduledTasks/Running/{task['Id']}")
            if resp.status_code not in (200, 204):
                raise ServerError(f"Starting 'Refresh Guide' failed ({resp.status_code})")
    except ServerError as exc:
        return {"status": "error", "message": str(exc), "marker": None, **details}

    message = f"Started '{details['task_name']}' on {server.base}."
    for part, label in (("tuner_update", "Tuner update failed"), ("xmltv_cache", "Jellyfin may show the old guide")):
        if details[part].get("status") == "error":
            message += f" {label}: {details[part].get('message')}."
    logger.info("Started the Emby/Jellyfin guide refresh on %s", server.base)
    return {"status": "started", "message": message,
            "marker": {"task_id": task["Id"], "last_run": last_run, "at": int(time.time())}, **details}


def _progress(server: Server, marker: dict[str, Any]) -> str:
    task = _guide_task(server)
    if _is_running(task):
        return "running"
    last_run = _last_run(task)
    outcome = last_run[2].lower()
    if last_run == list(marker["last_run"]) or outcome == "cancelled":
        # Not begun yet (Emby answers the trigger first), or replaced by a newer run that is about to begin.
        return "running" if 0 <= time.time() - marker["at"] < RUN_SHOWS_UP_S else "failed"
    return "done" if outcome == "completed" else "failed"


def check_guide_refresh(*, base_url: str, api_key: str, marker: Any) -> str:
    """How the run from `start_guide_refresh` is doing: "running", "done", "failed", or "unknown" without an answer."""
    try:
        return _progress(Server(base_url, api_key, CHECK_BUDGET_S), marker)
    except (ServerError, KeyError, TypeError):
        return "unknown"


def _wait_for_task_idle(server: Server, marker: dict[str, Any] | None = None, *, max_seconds: float = 30) -> str:
    """Wait for the run of `marker`, without one for any run that is going on. Its end, or "running"."""
    deadline = time.monotonic() + max_seconds
    while True:
        try:
            if marker is not None:
                progress = _progress(server, marker)
            else:
                progress = "running" if _is_running(_guide_task(server)) else "done"
        except ServerError:
            progress = "unknown"  # one lost answer does not end the wait
        if progress in ("done", "failed") or time.monotonic() + 1 > deadline:
            return progress
        time.sleep(1)


def trigger_guide_refresh(
    *,
    base_url: str,
    api_key: str,
    safe_m3u_path: str = "",
    ensure_tuner: bool = True,
    warm_images: bool = True,
    wait_seconds: float = 30,
) -> dict[str, Any]:
    """Refresh the Live TV guide on Emby or Jellyfin and wait for the result, for the button.

    Waits up to `wait_seconds`, first for an earlier run to end if there is one.
    Returns a dict with `status` ("ok" / "partial" / "skipped" / "error") and a
    `message`. Never raises. `started` tells whether a run began after the call.
    """
    deadline = time.monotonic() + wait_seconds

    def start() -> dict[str, Any]:
        return start_guide_refresh(base_url=base_url, api_key=api_key, safe_m3u_path=safe_m3u_path,
                                   ensure_tuner=ensure_tuner)

    result = start()
    if result["status"] in {"skipped", "error"}:
        return {**result, "started": False}
    server = Server(base_url, api_key, wait_seconds + START_BUDGET_S)
    while result["status"] == "busy" and time.monotonic() < deadline:
        _wait_for_task_idle(server, max_seconds=deadline - time.monotonic())
        result = start()
    marker = result.pop("marker", None)
    if result["status"] == "error":
        return {**result, "started": False}
    if result["status"] == "busy":
        return {**result, "status": "partial", "started": False, "guide_completed": False,
                "message": f"{result['message']}, which may not contain the latest change. Try again in a minute."}

    completed = _wait_for_task_idle(server, marker, max_seconds=deadline - time.monotonic()) == "done"
    warmup = (
        warm_live_tv_image_cache(base_url=base_url, api_key=api_key)
        if warm_images
        else {"status": "skipped", "message": "Image cache warmup skipped"}
    )
    message = f"{result['message']} {warmup.get('message', 'Image cache warmup checked')}."
    if not completed:
        message += f" 'Refresh Guide' did not report a completed run within {wait_seconds:g} seconds."
    failed = "error" in {result["tuner_update"].get("status"), result["xmltv_cache"].get("status")}
    return {**result, "status": "partial" if failed or not completed else "ok", "message": message, "started": True,
            "guide_completed": completed, "image_cache": warmup}


# ---------------------------------------------------------------------------
# Pictures
# ---------------------------------------------------------------------------

def warm_live_tv_image_cache(*, base_url: str, api_key: str, max_images: int = IMAGE_WARM_LIMIT) -> dict[str, Any]:
    """Ask Emby/Jellyfin for Live TV channel/program images so its cache fills sooner."""
    if not _configured(base_url, api_key):
        return {"status": "skipped", "message": NOT_CONFIGURED}
    warmed = 0
    failures = 0
    problem = ""
    try:
        server = Server(base_url, api_key, IMAGE_WARM_BUDGET_S)
        item_ids: dict[str, None] = {}
        for path in ("/LiveTv/Channels", "/LiveTv/Programs"):
            params = {"EnableImages": "true", "ImageTypeLimit": "1", "Limit": str(max_images)}
            for item in _extract_items(server.get(path, params=params, seconds=DEFAULT_TIMEOUT)):
                if item.get("Id"):
                    item_ids.setdefault(str(item["Id"]).strip())
        for item_id in list(item_ids)[:max_images]:
            if time.monotonic() >= server.deadline:
                problem = f"stopped at {IMAGE_WARM_BUDGET_S}s budget"
                break
            try:
                resp = server.call("GET", f"/Items/{item_id}/Images/Primary", seconds=IMAGE_WARM_TIMEOUT,
                                   params={"MaxWidth": "480", "Quality": "85"})
            except ServerError:
                failures += 1
                continue
            if resp.status_code == 200:
                warmed += 1
            elif resp.status_code not in (404, 204):
                failures += 1
    except ServerError as exc:
        problem = str(exc)
        failures += 1
    message = f"Warmed {warmed} Live TV image cache entries" + (f" ({problem})" if problem else "")
    return {
        "status": "ok" if warmed or not failures else "error",
        "message": message,
        "images_warmed": warmed,
        "failures": failures,
        "budget_exhausted": bool(problem),
    }


LOGO_MAX_BYTES = 2_000_000
LOGO_TIMEOUT = 10
LOGO_BUDGET_S = 60


def sync_channel_logos(
    *,
    base_url: str,
    api_key: str,
    logos: dict[str, str],
    uploaded: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """Push the current channel logos to Emby/Jellyfin Live TV channels.

    Emby downloads a tuner channel's logo once and never replaces it, so a
    logo that follows the current game kept showing the first one forever
    (and Twitcharr's old Dispatcharr logo URLs disappear when the category
    changes). `logos` maps channel name -> image URL, `uploaded` is the
    previous result (name -> {"id", "url"}); only channels whose logo or
    media-server item changed are uploaded. Emby clients prefer
    LogoLightColor, then LogoLight; Jellyfin has only Primary.
    """
    if not _configured(base_url, api_key):
        return {"status": "skipped", "message": NOT_CONFIGURED, "uploaded": uploaded}
    try:
        server = Server(base_url, api_key, LOGO_BUDGET_S)
        channels = _extract_items(server.get("/LiveTv/Channels", seconds=DEFAULT_TIMEOUT, max_bytes=MAX_LIST_BYTES,
                                             params={"EnableImages": "false", "Limit": "5000"}))
        image_types = ["Primary"] if _is_jellyfin(server) else ["LogoLightColor", "LogoLight"]
    except ServerError as exc:
        return {"status": "error", "message": f"Could not list Live TV channels: {exc}", "uploaded": uploaded}
    by_name: dict[str, list[str]] = {}
    for item in channels:
        name = str(item.get("Name") or "")
        if name in logos and item.get("Id"):
            by_name.setdefault(name, []).append(str(item["Id"]))
    result = dict(uploaded)
    changed: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    late: list[str] = []
    problems: list[str] = []
    images = web.Session()
    for name, url in sorted(logos.items()):
        ids = by_name.get(name) or []
        if len(ids) != 1 or not url:
            skipped.append(name)  # not in the media server yet, or ambiguous name
            continue
        item_id = ids[0]
        if uploaded.get(name) == {"id": item_id, "url": url}:
            continue
        if time.monotonic() >= server.deadline:
            late.append(name)
            continue
        if len(problems) > 1:
            failed.append(name)
            continue
        try:
            image = web.request("GET", url, seconds=LOGO_TIMEOUT, max_bytes=LOGO_MAX_BYTES, session=images,
                                allow_redirects=True)
        except requests.RequestException as exc:
            logger.info("Could not load the %s logo: %s", name, web.reason(exc))
            failed.append(name)
            continue
        content_type = image.headers.get("Content-Type", "").split(";", 1)[0].strip()
        if image.status_code != 200 or not content_type.startswith("image/") or content_type == "image/svg+xml":
            failed.append(name)
            continue
        try:
            for image_type in image_types:
                resp = server.call("POST", f"/Items/{item_id}/Images/{image_type}", seconds=DEFAULT_TIMEOUT,
                                   headers={"Content-Type": content_type}, data=base64.b64encode(image.content))
                if resp.status_code not in (200, 204):
                    logger.info("Could not update the %s logo in the media server: HTTP %s", name, resp.status_code)
                    failed.append(name)
                    break
            else:
                result[name] = {"id": item_id, "url": url}
                changed.append(name)
                problems.clear()
        except ServerError as exc:
            # Twice in a row: the server is gone or redirects, and the other uploads would fail the same way.
            problems.append(str(exc))
            (late if time.monotonic() >= server.deadline else failed).append(name)
    for name in list(result):
        if name not in logos:
            result.pop(name)
    if not changed:
        failed += late  # Nothing got through in all that time. Otherwise the next call goes on with them.
    message = f"Updated {len(changed)} channel logo(s)" + (f", {len(failed)} failed" if failed else "")
    if failed and problems:
        message += f": {problems[-1]}"
    return {"status": "error" if failed and not changed else "ok", "message": message,
            "changed": changed, "failed": failed, "skipped": skipped, "uploaded": result}
