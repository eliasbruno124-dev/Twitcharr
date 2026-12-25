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
* the live programme is being recorded already, by a timer Twitcharr does not
  know: taken over instead of creating a second one. That happens after an
  answer got lost or Twitcharr's state file did. Jellyfin refuses a second
  timer for a programme, and nobody would end the first one.

The live programme of a recorded channel keeps its start time for the whole
stream (epg._programme_window). Otherwise Jellyfin drops the timer on its next
guide refresh and the recording can no longer be stopped.

All calls run in the Celery scheduler tick, never in a web request, with short
timeouts and an overall time budget. Errors are logged and retried on the
next tick; they never stop the live check. Without a clear answer from the
media server nothing is assumed: the state stays as it is.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from typing import Any

import requests

from .media_server import (
    DEFAULT_TIMEOUT,
    MAX_LIST_BYTES,
    Server,
    ServerError,
    _extract_items,
)
from .twitch_api import parse_login_list, warn_rarely

logger = logging.getLogger(__name__)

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
# A channel that is live but cannot be played ends every recording soon after its start. The pause before
# the next one doubles up to MAX_RESTART_PAUSE. Any other recording goes on at once.
SHORT_RECORDING_SECONDS = 180
MAX_RESTART_PAUSE = 900
# A timer that is gone this close to its end was not cancelled by anybody.
ENDED_BY_ITSELF_SECONDS = 300
PLACEHOLDER_PREFIXES = ("⚫", "⏰", "📅")


def parse_record_setting(raw: str, problems: list[str] | None = None) -> tuple[set[str], bool]:
    """Logins from the setting, and whether '*' (all channels) was given.

    Understands the same names and addresses as the channel list. `problems`
    gets one sentence for everything that was ignored.
    """
    record_all = False
    lines: list[str] = []
    for line in str(raw or "").splitlines():
        entries = re.split(r"[,;]", line.partition("#")[0])
        record_all = record_all or any(entry.strip() == "*" for entry in entries)
        lines.append(", ".join(entry for entry in entries if entry.strip() != "*"))
    items = parse_login_list("\n".join(lines), problems)
    if problems is not None and any(item["type"] != "login" for item in items):
        problems.append("Only names can be recorded automatically, not rules such as top: or game:. "
                        "Use * for every channel.")
    return {item["value"] for item in items if item["type"] == "login"}, record_all


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    # Python 3.11+ accepts .NET's extra fractional digit, preserving offsets.
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _timers(server: Server, channel_id: str = "") -> list[dict]:
    """The media server's recording timers. ServerError if it did not really list them.

    Jellyfin leaves out the completed ones.
    """
    payload = server.get("/LiveTv/Timers", params={"channelId": channel_id} if channel_id else None,
                         max_bytes=MAX_LIST_BYTES)
    items = payload.get("Items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ServerError("GET /LiveTv/Timers returned no list")
    return [timer for timer in items if isinstance(timer, dict) and timer.get("Id")]


def _end_timer(server: Server, timer_id: str) -> None:
    """End a recording. ServerError unless its timer is certainly gone."""
    resp = server.call("DELETE", f"/LiveTv/Timers/{timer_id}")
    if resp.status_code in (200, 204):
        return
    # A reverse proxy answers 404 too while the media server restarts.
    if resp.status_code != 404 or any(timer["Id"] == timer_id for timer in _timers(server)):
        raise ServerError(f"DELETE /LiveTv/Timers failed ({resp.status_code})")


def _is_open(rec: dict) -> bool:
    """Whether there is still something to end."""
    return bool(rec.get("timer_id")) and not rec.get("stopped_by_user") and bool(rec.get("active", True))


def _status(timer: dict) -> str:
    return str(timer.get("Status") or "").lower()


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


def _timer_of(timers: list[dict], channel_id: str, programme_id: str, entry: dict) -> dict | None:
    """The timer that records the live programme, if there is one."""
    for timer in timers:
        if timer.get("ProgramId") == programme_id:
            return timer
    # Emby gives the programmes new ids when it reads the guide again.
    stream_start = _parse_time(entry.get("started_at"))
    for timer in timers:
        start = _parse_time(timer.get("StartDate"))
        if timer.get("ChannelId") == channel_id and _status(timer) in ACTIVE_STATUSES and stream_start and start and \
                abs((start - stream_start).total_seconds()) <= START_MATCH_SECONDS:
            return timer
    return None


def _start_recording(server: Server, entry: dict, channels: list[dict], timers: list[dict]) -> dict:
    channel = _find_channel(channels, entry)
    if channel is None:
        return {"status": "waiting", "message": "the media server's Live TV has no channel, or several, with this name"}
    programmes = _extract_items(server.get("/LiveTv/Programs",
                                           params={"ChannelIds": channel["Id"], "IsAiring": "true"}))
    programme = _live_programme(programmes, entry)
    if programme is None:
        return {"status": "waiting", "message": "live programme not in the media server's guide yet"}
    timer = _timer_of(timers, channel["Id"], programme["Id"], entry)
    if timer and _status(timer) in ACTIVE_STATUSES:
        return {"status": "adopted", **_recording(timer, channel, programme)}
    if timer and _status(timer) == "error":
        _end_timer(server, timer["Id"])  # Jellyfin accepts no other timer for the programme as long as this one exists

    defaults = server.get("/LiveTv/Timers/Defaults", params={"programId": programme["Id"]})
    if not isinstance(defaults, dict):
        defaults = {}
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
    resp = server.call("POST", "/LiveTv/Timers", json=body)
    # POST answers 204 without the new id; look the timer up by programme.
    # Also after an error: 400 can mean that the programme has a timer already.
    created = resp.status_code in (200, 201, 204)
    timer = _timer_of(_timers(server, body["ChannelId"]), body["ChannelId"], body["ProgramId"], entry)
    if timer is None or not (created or _status(timer) in ACTIVE_STATUSES):
        return {"status": "error", "message": "timer created but not found afterwards" if created else
                f"POST /LiveTv/Timers failed ({resp.status_code})"}
    return {"status": "started", **_recording(timer, channel, programme)}


def _recording(timer: dict, channel: dict, programme: dict) -> dict:
    end = _parse_time(timer.get("EndDate"))
    try:
        ends_at = int(end.timestamp() + float(timer.get("PostPaddingSeconds") or 0)) if end else 0
    except (TypeError, ValueError):
        ends_at = 0
    return {
        "timer_id": timer["Id"],
        "channel_id": timer.get("ChannelId") or channel["Id"],
        "program_id": timer.get("ProgramId") or programme["Id"],
        "ends_at": ends_at,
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
    state = {login: dict(rec) for login, rec in (recordings or {}).items() if isinstance(rec, dict)}
    actions: list[dict] = []
    by_login = {str(e.get("login") or "").lower(): e for e in entries}
    to_stop = sorted(set(state) - set(wanted))
    if not state and not any(entry.get("live") for login, entry in by_login.items() if login in wanted):
        return state, actions

    try:
        server = Server(base_url, api_key, BUDGET_SECONDS, session)
        # One list for all of them, and a sign that the server works: a timer
        # missing here is gone, while a 404 can come from a reverse proxy.
        timers = {timer["Id"]: timer for timer in _timers(server)}
    except ServerError as exc:
        actions = [{"login": login, "action": "stop-failed" if login in to_stop else "error", "error": str(exc)}
                   for login in to_stop + sorted(wanted)]
        _log(actions)
        return state, actions

    def end(login: str) -> None:
        timer_id = state[login].get("timer_id")
        if _is_open(state[login]) and timer_id in timers:
            _end_timer(server, timer_id)
            del timers[timer_id]

    # Stop first: a confirmed-offline streamer must not keep a recording
    # running because a later call ran out of time.
    for login in to_stop:
        try:
            end(login)
            actions.append({"login": login, "action": "stopped", "timer_id": state[login].get("timer_id")})
            state.pop(login)
        except ServerError as exc:
            actions.append({"login": login, "action": "stop-failed", "error": str(exc)})

    channels: list[dict] | None = None
    for login in sorted(wanted):
        if time.monotonic() >= server.deadline:
            actions.append({"login": login, "action": "deferred", "message": "time budget used up"})
            continue
        entry = by_login.get(login)
        rec = state.get(login)
        restarts = 0  # in a row, each after a short recording
        try:
            if rec and entry and entry.get("live") and entry.get("started_at") and \
                    rec.get("stream_start") and rec["stream_start"] != entry["started_at"]:
                # A new stream (offline and live again between two ticks).
                end(login)
                actions.append({"login": login, "action": "stopped", "reason": "new stream"})
                state.pop(login)
                rec = None
            if rec and rec.get("stopped_by_user"):
                continue
            if rec and rec.get("timer_id"):
                timer = timers.get(rec["timer_id"])
                if timer is None and not 0 < float(rec.get("ends_at") or 0) - ENDED_BY_ITSELF_SECONDS <= now:
                    # Only the user (or the media server losing the programme)
                    # removes a timer; do not fight it.
                    rec["stopped_by_user"] = True
                    rec["active"] = False
                    actions.append({"login": login, "action": "cancelled-in-media-server"})
                    continue
                status = _status(timer) if timer else "completed"
                if status in {"cancelled", "canceled"}:
                    # Some media servers retain user-cancelled timers.
                    rec["stopped_by_user"] = True
                    rec["active"] = False
                    actions.append({"login": login, "action": "cancelled-in-media-server"})
                    continue
                if status == "inprogress" and playing is not None and login in playing:
                    rec.pop("idle_since", None)
                    continue
                if status == "new" or (status == "inprogress" and playing is None):
                    continue
                # Stalled, or Completed or Error while the stream still runs: the connection dropped.
                idle_since = float(rec.setdefault("idle_since", now))
                if idle_since - float(rec.get("started_at") or 0) < SHORT_RECORDING_SECONDS:
                    restarts = int(rec.get("restarts") or 0)
                pause = min(STALL_SECONDS * 2 ** restarts, MAX_RESTART_PAUSE)
                if now - idle_since < pause and (restarts or status == "inprogress"):
                    continue
                # Clear the old timer (one timer per programme) and record on into a new file.
                end(login)
                actions.append({"login": login, "action": "restarting",
                                "previous_status": "stalled" if status == "inprogress" else status})
                state.pop(login)
                restarts += 1
            if entry is None or not entry.get("live"):
                continue  # offline, not confirmed yet, and nothing recording
            if channels is None:
                channels = _extract_items(server.get(
                    "/LiveTv/Channels", seconds=DEFAULT_TIMEOUT, max_bytes=MAX_LIST_BYTES,
                    params={"EnableUserData": "false", "EnableImages": "false"}))
            result = _start_recording(server, entry, channels, list(timers.values()))
            if result["status"] in {"started", "adopted"}:
                state[login] = {
                    "timer_id": result["timer_id"],
                    "channel_id": result["channel_id"],
                    "program_id": result["program_id"],
                    "stream_start": entry.get("started_at") or "",
                    "started_at": int(now),
                    "ends_at": result["ends_at"],
                    "active": True,
                    "restarts": restarts,
                }
                actions.append({"login": login, "action": result["status"], "timer_id": result["timer_id"],
                                "name": result["name"]})
            elif result["status"] == "error":
                actions.append({"login": login, "action": "error", "error": result["message"]})
            else:
                actions.append({"login": login, "action": result["status"], "message": result["message"]})
        except ServerError as exc:
            actions.append({"login": login, "action": "error", "error": str(exc)})
    _log(actions)
    return state, actions


def _log(actions: list[dict]) -> None:
    for a in actions:
        if a["action"] in {"started", "adopted", "stopped", "restarting", "cancelled-in-media-server"}:
            logger.info("Twitcharr recording %s: %s", a["login"], a["action"])
        elif a["action"] in {"error", "stop-failed"}:
            # Tried again with every tick, which can be all night.
            warn_rarely(f"recording:{a['login']}:{a['error']}", 3600,
                        "Twitcharr recording %s: %s", a["login"], a["error"])


def release_recordings(state: dict[str, dict], *, base_url: str, api_key: str, budget: float = 6.0) -> dict[str, dict]:
    """End the recordings Twitcharr started, because nobody will be left to end them later.

    For Uninstall, disabling and an emptied setting. Returns those that could
    not be ended, in the form of `state`; {} if none is left.
    """
    left = {login: rec for login, rec in (state or {}).items() if isinstance(rec, dict) and _is_open(rec)}
    if not left:
        return {}
    try:
        server = Server(base_url, api_key, budget)
    except ServerError as exc:
        logger.warning("Twitcharr could not end its recordings: %s", exc)
        return left
    for login in sorted(left):
        try:
            _end_timer(server, left[login]["timer_id"])
            logger.info("Twitcharr recording %s: stopped", login)
            del left[login]
        except ServerError as exc:
            logger.warning("Twitcharr could not end the recording of %s: %s", login, exc)
    return left
