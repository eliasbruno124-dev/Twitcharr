"""Automatic recording of live Twitch channels with the Jellyfin/Emby DVR.

Twitcharr knows when a streamer goes live and offline; the media server does
the recording. For every channel in the "Record automatically" setting:

* live: Twitcharr creates a one-off recording timer for the channel's live
  programme (`POST /LiveTv/Timers`). The timer's start lies in the past, so the
  media server starts recording at once.
* offline (confirmed, see plugin.OFFLINE_CONFIRM_SECONDS): Twitcharr cancels
  the timer (`DELETE /LiveTv/Timers/{id}`), which stops the recording. The
  file stays in the media server's recordings library.
* recording ended while the stream still runs, or stalled: a new timer starts
  a new recording, in a new file. Jellyfin does not end a recording when
  Dispatcharr closes the connection; the timer stays "InProgress" and the file
  stops growing. Twitcharr sees that in Dispatcharr itself: a recorded channel
  with no running Dispatcharr stream for STALL_SECONDS is stalled.
* recording cancelled by the user in the media server: not restarted until
  the streamer goes offline and live again.

The live programme of a recorded channel keeps its start time for the whole
stream (epg._programme_window). Otherwise Jellyfin drops the timer on its next
guide refresh and the recording can no longer be stopped.

All calls run in the Celery scheduler tick, never in a web request, with short
timeouts and an overall time budget. Errors are logged and retried on the
next tick; they never stop the live check.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

import requests

from .media_server import _headers, _normalize_url

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 6
BUDGET_SECONDS = 20
# The media server stops a recording at the programme end plus this padding.
# The live programme of a planned stream ends at the planned end; streams
# often run longer. Twitcharr stops the recording itself when the streamer
# goes offline, so the padding only matters if Twitcharr stops running.
POST_PADDING_SECONDS = 12 * 3600
# A programme starting this close to the Twitch stream start is the live one.
START_MATCH_SECONDS = 120
ACTIVE_STATUSES = {"new", "inprogress"}
# A recording without a running Dispatcharr stream for this long is stalled.
STALL_SECONDS = 60
PLACEHOLDER_PREFIXES = ("⚫", "⏰", "📅")


def parse_record_setting(raw: str) -> tuple[set[str], bool]:
    """Logins from the setting, and whether '*' (all channels) was given."""
    logins: set[str] = set()
    record_all = False
    for part in (raw or "").replace("\n", ",").replace(";", ",").split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name == "*":
            record_all = True
            continue
        if "twitch.tv/" in name:
            name = name.split("twitch.tv/", 1)[1]
        name = name.strip("/@ ").split("/", 1)[0].split("?", 1)[0]
        if name:
            logins.add(name)
    return logins, record_all


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    # .NET writes 7 fractional digits; Python accepts at most 6.
    if "." in text:
        head, _, tail = text.partition(".")
        digits = "".join(ch for ch in tail if ch.isdigit())
        rest = tail[len(digits):]
        text = f"{head}.{digits[:6]}{rest}" if digits else f"{head}{rest}"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class _Api:
    def __init__(self, base_url: str, api_key: str, session: requests.Session | None = None):
        self.base = _normalize_url(base_url)
        self.headers = {**_headers(api_key), "Content-Type": "application/json"}
        self.session = session or requests.Session()

    def get(self, path: str, **params) -> Any:
        resp = self.session.get(f"{self.base}{path}", headers=self.headers, params=params or None,
                                timeout=REQUEST_TIMEOUT)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json() if resp.content else None

    def post(self, path: str, body: dict) -> None:
        resp = self.session.post(f"{self.base}{path}", headers=self.headers, json=body, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()

    def delete(self, path: str) -> bool:
        """True if deleted, False if the media server no longer knew it."""
        resp = self.session.delete(f"{self.base}{path}", headers=self.headers, timeout=REQUEST_TIMEOUT)
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return True


def _items(payload: Any) -> list[dict]:
    if isinstance(payload, dict) and isinstance(payload.get("Items"), list):
        return [i for i in payload["Items"] if isinstance(i, dict)]
    if isinstance(payload, list):
        return [i for i in payload if isinstance(i, dict)]
    return []


def _find_channel(channels: list[dict], entry: dict) -> dict | None:
    names = [entry.get("channel_name"), entry.get("display_name"), entry.get("login")]
    for name in names:
        wanted = str(name or "").strip().lower()
        if not wanted:
            continue
        found = [c for c in channels if str(c.get("Name") or "").strip().lower() == wanted]
        if len(found) == 1:
            return found[0]
    return None


def _live_programme(programmes: list[dict], entry: dict) -> dict | None:
    """The live programme airing now, as the media server has it."""
    stream_start = _parse_time(entry.get("started_at"))
    for prog in programmes:
        name = str(prog.get("Name") or "")
        if name.startswith(PLACEHOLDER_PREFIXES):
            continue
        start = _parse_time(prog.get("StartDate"))
        if stream_start and start and abs((start - stream_start).total_seconds()) <= START_MATCH_SECONDS:
            return prog
        if prog.get("IsLive") and not stream_start:
            return prog
    return None


def _start_recording(api: _Api, entry: dict, channels: list[dict]) -> dict:
    channel = _find_channel(channels, entry)
    if channel is None:
        return {"status": "waiting", "message": "channel not found in the media server's Live TV"}
    programmes = _items(api.get("/LiveTv/Programs", ChannelIds=channel["Id"], IsAiring="true"))
    programme = _live_programme(programmes, entry)
    if programme is None:
        return {"status": "waiting", "message": "live programme not in the media server's guide yet"}
    defaults = api.get("/LiveTv/Timers/Defaults", programId=programme["Id"]) or {}
    body = {
        key: defaults[key]
        for key in (
            "ChannelId", "ProgramId", "Name", "Overview", "StartDate", "EndDate", "ServiceName",
            "Priority", "KeepUntil", "ExternalProgramId", "ExternalChannelId",
        )
        if key in defaults
    }
    body.update({
        "ChannelId": defaults.get("ChannelId") or channel["Id"],
        "ProgramId": defaults.get("ProgramId") or programme["Id"],
        "PrePaddingSeconds": 0,
        "IsPrePaddingRequired": False,
        "PostPaddingSeconds": POST_PADDING_SECONDS,
        "IsPostPaddingRequired": False,
    })
    api.post("/LiveTv/Timers", body)
    # POST answers 204 without the new id; look the timer up by programme.
    timers = _items(api.get("/LiveTv/Timers", channelId=body["ChannelId"]))
    timer = next((t for t in timers if t.get("ProgramId") == body["ProgramId"]), None)
    if timer is None or not timer.get("Id"):
        return {"status": "error", "message": "timer created but not found afterwards"}
    return {
        "status": "started",
        "timer_id": timer["Id"],
        "channel_id": body["ChannelId"],
        "program_id": body["ProgramId"],
        "name": timer.get("Name") or programme.get("Name") or "",
    }


def sync_recordings(
    *,
    base_url: str,
    api_key: str,
    entries: list[dict],
    wanted: set[str],
    recordings: dict[str, dict],
    playing: set[str] | None = None,
    session: requests.Session | None = None,
    now: float | None = None,
) -> tuple[dict[str, dict], list[dict]]:
    """Bring the media server's recordings in line with Twitcharr's live state.

    `wanted`: logins that should be recording now (live, or offline but not
    confirmed yet). `recordings`: Twitcharr's state from the last tick, by
    login. `playing`: logins with a running Dispatcharr stream, None if
    unknown (then stalls are not detected). Returns the new state and a list
    of what was done, for the log.
    """
    now = time.time() if now is None else now
    deadline = time.monotonic() + BUDGET_SECONDS
    api = _Api(base_url, api_key, session)
    state = {login: dict(rec) for login, rec in (recordings or {}).items() if isinstance(rec, dict)}
    actions: list[dict] = []
    by_login = {str(e.get("login") or "").lower(): e for e in entries}

    # Stop first: a confirmed-offline streamer must not keep a recording
    # running because a later call ran out of time.
    for login in sorted(set(state) - set(wanted)):
        rec = state[login]
        try:
            if rec.get("timer_id") and not rec.get("stopped_by_user") and rec.get("active", True):
                api.delete(f"/LiveTv/Timers/{rec['timer_id']}")
            actions.append({"login": login, "action": "stopped", "timer_id": rec.get("timer_id")})
            state.pop(login, None)
        except requests.RequestException as exc:
            actions.append({"login": login, "action": "stop-failed", "error": str(exc)})

    channels: list[dict] | None = None
    for login in sorted(wanted):
        if time.monotonic() > deadline:
            actions.append({"login": login, "action": "deferred", "message": "time budget used up"})
            continue
        entry = by_login.get(login)
        rec = state.get(login)
        try:
            if rec and entry and entry.get("live") and entry.get("started_at") and \
                    rec.get("stream_start") and rec["stream_start"] != entry["started_at"]:
                # A new stream (offline and live again between two ticks).
                if rec.get("timer_id") and rec.get("active", True):
                    api.delete(f"/LiveTv/Timers/{rec['timer_id']}")
                actions.append({"login": login, "action": "stopped", "reason": "new stream"})
                state.pop(login, None)
                rec = None
            if rec and rec.get("stopped_by_user"):
                continue
            if rec and rec.get("timer_id"):
                timer = api.get(f"/LiveTv/Timers/{rec['timer_id']}")
                if timer is None:
                    # Only the user (or the media server losing the programme)
                    # removes a timer; do not fight it.
                    rec["stopped_by_user"] = True
                    rec["active"] = False
                    actions.append({"login": login, "action": "cancelled-in-media-server"})
                    continue
                status = str(timer.get("Status") or "").lower()
                stalled = False
                if status == "inprogress" and playing is not None:
                    if login in playing:
                        rec.pop("idle_since", None)
                    else:
                        idle_since = float(rec.setdefault("idle_since", now))
                        stalled = now - idle_since >= STALL_SECONDS and \
                            now - float(rec.get("started_at") or 0) >= STALL_SECONDS
                if status in ACTIVE_STATUSES and not stalled:
                    continue
                if stalled:
                    status = "stalled"
                # Completed, Error or Cancelled while the stream still runs:
                # the connection dropped. Clear the old timer (one timer per
                # programme) and record on into a new file.
                try:
                    api.delete(f"/LiveTv/Timers/{rec['timer_id']}")
                except requests.RequestException:
                    pass
                actions.append({"login": login, "action": "restarting", "previous_status": status})
                rec = None
                state.pop(login, None)
            if entry is None or not entry.get("live"):
                continue  # offline, not confirmed yet, and nothing recording
            if channels is None:
                channels = _items(api.get("/LiveTv/Channels", EnableUserData="false"))
            result = _start_recording(api, entry, channels)
            if result["status"] == "started":
                state[login] = {
                    "timer_id": result["timer_id"],
                    "channel_id": result["channel_id"],
                    "program_id": result["program_id"],
                    "stream_start": entry.get("started_at") or "",
                    "started_at": int(now),
                    "active": True,
                }
                actions.append({"login": login, "action": "started", "timer_id": result["timer_id"],
                                "name": result["name"]})
            else:
                actions.append({"login": login, "action": result["status"], "message": result["message"]})
        except requests.RequestException as exc:
            actions.append({"login": login, "action": "error", "error": str(exc)})
    for a in actions:
        if a["action"] in {"started", "stopped", "restarting", "cancelled-in-media-server"}:
            logger.info("Twitcharr recording %s: %s", a["login"], a["action"])
        elif a["action"] in {"error", "stop-failed"}:
            logger.warning("Twitcharr recording %s: %s", a["login"], a.get("error"))
    return state, actions


def release_recordings(state: dict[str, dict], *, base_url: str, api_key: str, budget: float = 6.0) -> dict[str, dict]:
    """End every recording Twitcharr started; returns what could not be ended ({} = all done)."""
    left, _actions = sync_recordings(base_url=base_url, api_key=api_key, entries=[], wanted=set(), recordings=state)
    return left
