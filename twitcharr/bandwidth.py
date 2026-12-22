"""Bandwidth: measure the line before a stream starts, and share it between the streams that run.

The plugin uses it for its measure action and for the quality chain of the StreamProfile, the player for every start.
They run in different processes and meet in small files in the data directory:

- auto_quality.json exists while Maximum quality is Automatic. It holds what the line carried at the last measurements.
- running/<pid>.json is written by each running stream: the quality it loads and whether that is too much for the line.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Cloudflare's anonymous speed test, the one behind speed.cloudflare.com. No account, no key.
SPEEDTEST_URL_TEMPLATE = "https://speed.cloudflare.com/__down?bytes={bytes}"
# The measurement before each start ends after this many seconds whatever happens, connection set-up included.
QUICK_MAX_SECONDS = 2.0
# 25 MB were answered with HTTP 429 after about 35 measurements in 10 minutes (December 2026), 8 MB never.
QUICK_PAYLOAD_BYTES = 8_000_000
# A connection starts slowly; what arrives before this much is there does not count.
QUICK_WARMUP_BYTES = 256 * 1024
# Twitch's best quality needs 8.5 Mbit/s, 13 with the safety margin. Twice that is enough to know: the stream starts
# sooner when the measurement ends there.
ENOUGH_MBPS = 27.0
ENOUGH_SECONDS = 0.5
# Less than this says nothing about the line.
SMALLEST_BYTES = 16 * 1024
FASTEST_MBPS = 1000.0

AUTO_QUALITY_FILENAME = "auto_quality.json"
RUNNING_DIRNAME = "running"
HISTORY = 5  # measurements kept to tell what the line usually carries
# Assumed for a running stream whose quality is not known yet.
UNKNOWN_VARIANT_MBPS = 3.0
# A stream that has not reported for this long no longer counts in the share.
SHARE_STALE_SECONDS = 30.0
SHARE_REPEAT_SECONDS = 10.0

# (quality, usual bitrate in Mbit/s), best first, the bitrate never rising again. 1080p60 is always the streamer's own
# picture: 6.3-8.5 Mbit/s were measured (December 2026), so it counts with Twitch's limit of 8.5. The 50 fps names
# come from regions with 50 Hz; a channel may offer HD only as 60 or 50 fps.
_TWITCH_VARIANT_BITRATES: list[tuple[str, float]] = [
    ("1080p60", 8.5),
    ("1080p50", 8.5),
    ("1080p30", 6.0),
    ("1080p", 6.0),
    ("720p60", 4.5),
    ("720p50", 4.5),
    ("720p30", 3.0),
    ("720p", 3.0),
    ("480p30", 1.5),
    ("480p", 1.5),
    ("360p30", 0.7),
    ("360p", 0.7),
    ("160p30", 0.3),
    ("160p", 0.3),
]


# --- measure ------------------------------------------------------------------------------------

@dataclass
class BandwidthResult:
    mbps: float
    bytes_downloaded: int
    seconds: float
    source: str

    def as_dict(self) -> dict:
        return {
            "mbps": round(self.mbps, 2),
            "bytes_downloaded": self.bytes_downloaded,
            "seconds": round(self.seconds, 3),
            "source": self.source,
        }


def measure_bandwidth_quick(
    *,
    max_seconds: float = QUICK_MAX_SECONDS,
    payload_bytes: int = QUICK_PAYLOAD_BYTES,
    warmup_bytes: int = QUICK_WARMUP_BYTES,
    enough_mbps: float = ENOUGH_MBPS,
    download: Callable | None = None,
) -> BandwidthResult:
    """One download, cut off after `max_seconds`, or as soon as the line is surely fast enough.

    The download runs in a thread of its own and this function only watches how much has arrived, so nothing that
    stalls can stretch the measurement. Raises RuntimeError when no more than a few bytes came.
    """
    from .play_http import Http, Progress

    limit = max(0.2, float(max_seconds))
    http, progress = Http(), Progress()
    done = threading.Event()
    failure: list[Exception] = []
    ended: list[float] = []

    def load() -> None:
        try:
            (download or http.get)(SPEEDTEST_URL_TEMPLATE.format(bytes=int(payload_bytes)), timeout=limit,
                                   progress=progress)
        except Exception as exc:  # only of interest if nothing usable arrived
            failure.append(exc)
        finally:
            ended.append(time.monotonic())
            done.set()

    started = time.monotonic()
    threading.Thread(target=load, name="twitcharr-bandwidth", daemon=True).start()
    warm: tuple[float, int] | None = None  # when the slow start was over, and how much was there then
    while True:
        complete = done.wait(0.02)
        now, have = time.monotonic(), progress.bytes
        if complete or now - started >= limit:
            break
        if warm is None:
            warm = (now, have) if have >= warmup_bytes else None
        elif now - warm[0] >= ENOUGH_SECONDS and _mbps(have - warm[1], now - warm[0]) >= enough_mbps:
            break
    progress.cancelled = True
    http.close()
    end = ended[0] if complete else now
    seconds, measured = (end - warm[0], have - warm[1]) if warm else (0.0, 0)
    if seconds < 0.05 or measured <= 0:
        # The line is so slow that it never left the slow start, or so fast that everything was there at once.
        seconds, measured = end - (progress.first or started), have
    if measured < SMALLEST_BYTES:
        why = failure[0] if failure and not isinstance(failure[0], TimeoutError) else "timeout"
        raise RuntimeError(f"bandwidth probe got too little data in {limit:g} s: {why}")
    mbps = min(FASTEST_MBPS, _mbps(measured, seconds))
    logger.info("Bandwidth probe (max %.1f s): %.2f Mbps (%d bytes in %.2fs)", limit, mbps, measured, seconds)
    return BandwidthResult(mbps=mbps, bytes_downloaded=measured, seconds=seconds,
                           source=f"cloudflare-speedtest (max {limit:g} s)")


def _mbps(size: int, seconds: float) -> float:
    return size * 8e-6 / max(0.005, seconds)


# --- qualities for a bandwidth --------------------------------------------------------------------

def quality_chain_for_bandwidth(
    mbps: float,
    *,
    safety_margin_pct: int = 50,
) -> str:
    """The Streamlink quality chain for a bandwidth: the best quality that fits with the margin, then all below it.

    It always ends with `best`, so something plays whatever a channel offers.
    """
    if mbps <= 0:
        # No measurement: a middle way that most lines carry. The 60 and 50 fps names come before 480p, for channels
        # that have HD only under those.
        return "720p30,720p,720p60,720p50,480p30,480p,360p30,360p,best"
    margin = max(0, min(200, int(safety_margin_pct))) / 100.0
    fitting = next((n for n, (_, bitrate) in enumerate(_TWITCH_VARIANT_BITRATES) if bitrate * (1.0 + margin) <= mbps),
                   None)
    if fitting is None:
        return "worst,best"
    return ",".join([label for label, _ in _TWITCH_VARIANT_BITRATES[fitting:]] + ["best"])


def describe_chain_for(mbps: float, *, safety_margin_pct: int = 50) -> dict:
    """For the message of the measure action."""
    chain = quality_chain_for_bandwidth(mbps, safety_margin_pct=safety_margin_pct)
    head = chain.split(",", 1)[0]
    return {
        "measured_mbps": round(mbps, 2),
        "safety_margin_pct": safety_margin_pct,
        "preferred_quality": head,
        "fallback_chain": chain,
    }


def variant_bitrate_mbps(label: str) -> float:
    """Usual bitrate of a quality; unknown names get a middle value."""
    label = (label or "").strip().lower()
    for name, bitrate in _TWITCH_VARIANT_BITRATES:
        if name == label:
            return bitrate
    if label in {"best", "source", "chunked"}:
        return _TWITCH_VARIANT_BITRATES[0][1]
    if label in {"worst", "audio_only"}:
        return _TWITCH_VARIANT_BITRATES[-1][1]
    return UNKNOWN_VARIANT_MBPS


# --- what the line carries -------------------------------------------------------------------------

def _write_json_atomic(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp, path)


def write_auto_quality(data_dir: str, mbps: float | None, *, safety_margin_pct: int = 50) -> None:
    """Switch the measurement before each start on, and add `mbps` to what the line carried so far.

    None removes the file: with a fixed maximum quality nothing is measured. 0 means automatic, but no measurement
    has been made yet.
    """
    path = os.path.join(data_dir, AUTO_QUALITY_FILENAME)
    if mbps is None:
        try:
            os.remove(path)
        except OSError:
            pass
        return
    current = read_auto_quality(data_dir)
    history = current["history"] if current else []
    mbps = round(max(0.0, float(mbps)), 2)
    if mbps > 0:
        history = [*history, mbps][-HISTORY:]
    payload = {"mbps": mbps, "safety_margin_pct": int(safety_margin_pct), "history": history}
    if payload != current:
        _write_json_atomic(path, payload)


def ensure_auto_quality(data_dir: str, mbps: float | None, *, safety_margin_pct: int = 50) -> None:
    """For every sync: switch the automatic mode on or off. What the stream starts measured since then stays."""
    if mbps is None:
        write_auto_quality(data_dir, None)
        return
    current = read_auto_quality(data_dir)
    if current is None or current["mbps"] <= 0 < mbps:
        write_auto_quality(data_dir, mbps, safety_margin_pct=safety_margin_pct)
    elif current["safety_margin_pct"] != int(safety_margin_pct):
        _write_json_atomic(os.path.join(data_dir, AUTO_QUALITY_FILENAME),
                           {**current, "safety_margin_pct": int(safety_margin_pct)})


def read_auto_quality(data_dir: str) -> dict | None:
    """{"mbps": last measurement, "safety_margin_pct": ..., "history": the last ones}, None = not automatic."""
    try:
        with open(os.path.join(data_dir, AUTO_QUALITY_FILENAME), encoding="utf-8") as f:
            payload = json.load(f)
        mbps = max(0.0, float(payload.get("mbps") or 0))
        margin = payload.get("safety_margin_pct")
        margin = 50 if margin is None else max(0, int(margin))
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    stored = payload.get("history")
    history = [float(value) for value in stored if isinstance(value, int | float) and math.isfinite(value) and value > 0
               ] if isinstance(stored, list) else [mbps] if mbps > 0 else []
    return {"mbps": mbps, "safety_margin_pct": margin, "history": history[-HISTORY:]}


def usual_mbps(data_dir: str) -> float | None:
    """What the line carries when nothing else disturbs it: the second best of the last measurements.

    The best one may have been a lucky moment; one bad moment must not make the picture of a whole stream small.
    """
    auto = read_auto_quality(data_dir)
    values = sorted(auto["history"], reverse=True) if auto else []
    return values[min(1, len(values) - 1)] if values else None


# --- the streams that run ----------------------------------------------------------------------------

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # Process numbers are used again: it must still be a Twitcharr stream.
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"streamlink_runner" in f.read()
    except OSError:
        return True  # no /proc: trust the number


def running_file(data_dir: str, pid: int) -> str:
    return os.path.join(data_dir, RUNNING_DIRNAME, f"{int(pid)}.json")


def register_running(data_dir: str, pid: int, login: str, variant: str = "") -> None:
    now = time.time()
    _write_json_atomic(running_file(data_dir, pid), {
        "pid": int(pid), "login": login or "", "variant": variant or "", "started": int(now), "updated": now,
    })


def unregister_running(data_dir: str, pid: int) -> None:
    try:
        os.remove(running_file(data_dir, pid))
    except OSError:
        pass


def running_streams(data_dir: str, *, exclude_pid: int | None = None) -> list[dict]:
    """Running Twitcharr streams; files of ended ones are removed on the way."""
    folder = os.path.join(data_dir, RUNNING_DIRNAME)
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    streams = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8") as f:
                item = json.load(f)
            pid = int(item.get("pid") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if exclude_pid is not None and pid == exclude_pid:
            continue
        if not _pid_alive(pid):
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        streams.append(item)
    return streams


def stream_mbps(stream: dict) -> float:
    """What a running stream loads: as it says itself, else the usual value of its quality."""
    try:
        mbps = float(stream.get("mbps") or 0)
    except (TypeError, ValueError):
        mbps = 0.0
    return mbps if mbps > 0 else variant_bitrate_mbps(str(stream.get("variant") or ""))


def running_streams_mbps(streams: list[dict]) -> float:
    return sum(stream_mbps(stream) for stream in streams)


class StreamShare:
    """What the running streams tell each other through their running/<pid>.json files.

    Only small files, replaced as a whole, no locks: a stream that crashed simply stops counting.
    """

    def __init__(self, data_dir: str, pid: int, login: str):
        self.data_dir, self.pid, self.login = data_dir, int(pid), login
        self.started = int(time.time())
        self.last: dict = {}
        self.written = 0.0

    def publish(self, variant: str, mbps: float, slow: bool, can_up: bool = False) -> None:
        """`slow`: it does not load fast enough; `can_up`: it plays less than its best quality and could go up."""
        item = {"pid": self.pid, "login": self.login, "variant": variant or "", "mbps": round(float(mbps), 2),
                "slow": bool(slow), "can_up": bool(can_up), "started": self.started}
        now = time.time()
        if item == self.last and 0 <= now - self.written < SHARE_REPEAT_SECONDS:
            return
        try:
            _write_json_atomic(running_file(self.data_dir, self.pid), {**item, "updated": now})
            self.last, self.written = item, now
        except OSError:
            pass

    def others(self) -> list[dict]:
        """The other streams that still report, each with "rate", "slow", "can_up" and "pid"."""
        now = time.time()
        found = []
        for stream in running_streams(self.data_dir, exclude_pid=self.pid):
            try:
                quiet = now - float(stream.get("updated") or stream.get("started") or 0)
            except (TypeError, ValueError):
                continue
            if quiet < SHARE_STALE_SECONDS:
                found.append({"rate": stream_mbps(stream), "slow": bool(stream.get("slow")),
                              "can_up": bool(stream.get("can_up")), "pid": int(stream.get("pid") or 0)})
        return found

    def capacity_mbps(self) -> float:
        """What the line carried at the last measurement, 0 = never measured."""
        auto = read_auto_quality(self.data_dir)
        return float(auto["mbps"]) if auto else 0.0
