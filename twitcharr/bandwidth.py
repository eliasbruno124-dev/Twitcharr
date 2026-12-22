"""Bandwidth measurement + adaptive quality selection.

Streamlink itself cannot do mid-stream ABR (it pipes one chosen variant out as
a single muxed stream). What we can do — and what this module exists for — is
pick the *highest* Twitch variant whose sustained bitrate still fits in the
user's real connection, and feed Streamlink a left-to-right fallback chain so
the next-best variant takes over if Twitch happens not to expose the preferred
one for a given streamer.

Workflow:

    1. measure_bandwidth_mbps() probes Cloudflare's speedtest CDN by streaming
       a known-size payload and timing it. Cheap, anonymous, no API key.
    2. quality_chain_for_bandwidth(mbps, safety_pct) maps the measured Mbps
       to a comma-separated streamlink quality chain.

The numbers below come from Twitch's published live encoder targets — the
actual on-the-wire bitrate jitters, so we apply a configurable safety margin
(default 30 %) on top.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Cloudflare's anonymous speedtest endpoint — same one speed.cloudflare.com
# uses for its public test. No auth, no tokens, no rate limits we care about.
SPEEDTEST_URL_TEMPLATE = "https://speed.cloudflare.com/__down?bytes={bytes}"
DEFAULT_PAYLOAD_BYTES = 8_000_000  # fast enough for plugin action timeouts
DEFAULT_TIMEOUT_S = 8
DEFAULT_PROBES = 2  # take the *minimum* throughput across N back-to-back probes
# The measurement before each stream start: one download that ends after at
# most this many seconds in total (connection set-up included), also on a bad
# line. A payload that finishes early still gives the right rate.
QUICK_MAX_SECONDS = 2.0
# 8 MB: Cloudflare answered the 25 MB download with HTTP 429 after about 35
# measurements in 10 minutes (tested 2026-12-09); 1 MB and 8 MB kept working.
QUICK_PAYLOAD_BYTES = 8_000_000
QUICK_WARMUP_BYTES = 256 * 1024

# Files in the data directory shared with streamlink_runner.py (same container).
# AUTO_QUALITY_FILENAME holds the measured line capacity while Maximum quality
# is Automatic; without it the runner plays the chain from the StreamProfile.
AUTO_QUALITY_FILENAME = "auto_quality.json"
# One small file per running Twitcharr stream (PID, login, variant).
RUNNING_DIRNAME = "running"
# Assumed bitrate of a running stream whose variant is not known yet.
UNKNOWN_VARIANT_MBPS = 3.0


# (label, approx bitrate Mbps). 1080p is always the streamer's source, which
# measured 6.3-8.5 Mbit/s on live channels (2026-12-09), so it is planned
# with Twitch's 8.5 Mbit/s cap. Order matters: highest quality first, with bitrate never increasing
# after a lower tier. Some streams expose HD only as 60fps labels, streams
# from 50 Hz regions as 50fps labels (1080p50); adaptive must include those
# or it picks a lower variant than the connection can carry.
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


def _single_probe(payload_bytes: int, timeout: int) -> tuple[int, float]:
    """One HTTP-streaming download. Returns (bytes_downloaded, elapsed_seconds).

    Skips the first ~512 KB so TCP slow-start doesn't bias the reading
    downwards — sustained throughput is what matters for streaming.
    """
    import requests

    url = SPEEDTEST_URL_TEMPLATE.format(bytes=int(payload_bytes))
    headers = {"User-Agent": "Twitcharr-BandwidthProbe", "Accept": "*/*"}

    warmup_bytes = 512 * 1024
    started: float | None = None
    consumed = 0
    measured = 0
    with requests.get(url, stream=True, timeout=timeout, headers=headers) as resp:
        resp.raise_for_status()
        for chunk in resp.iter_content(chunk_size=128 * 1024):
            if not chunk:
                continue
            consumed += len(chunk)
            if started is None:
                if consumed < warmup_bytes:
                    continue
                started = time.monotonic()
                measured = 0
                continue
            measured += len(chunk)
            if time.monotonic() - started > timeout:
                break

    if started is None:
        # Never got past warmup — fall back to whatever we did get.
        return consumed, max(0.001, timeout)
    elapsed = max(0.001, time.monotonic() - started)
    return measured, elapsed


def measure_bandwidth_mbps(
    *,
    payload_bytes: int = DEFAULT_PAYLOAD_BYTES,
    timeout: int = DEFAULT_TIMEOUT_S,
    probes: int = DEFAULT_PROBES,
) -> BandwidthResult:
    """Run `probes` back-to-back downloads and keep the *minimum* throughput.

    Why minimum and not average: streaming has to survive the worst second
    of your network, not the average one. Picking the slowest of N probes is
    cheap, anonymous, and gives us a "no stutter" floor to plan against.
    """
    n = max(1, int(probes))
    samples: list[tuple[int, float]] = []
    for _ in range(n):
        try:
            samples.append(_single_probe(payload_bytes, timeout))
        except Exception as exc:
            logger.warning("Bandwidth probe failed: %s", exc)
            if not samples:
                raise

    rates = [(b * 8) / s / 1_000_000.0 for b, s in samples]
    mbps = min(rates)
    total_bytes = sum(b for b, _ in samples)
    total_seconds = sum(s for _, s in samples)

    logger.info(
        "Bandwidth probe (min of %d): %.2f Mbps (rates=%s, %d bytes in %.2fs)",
        len(rates),
        mbps,
        ", ".join(f"{r:.2f}" for r in rates),
        total_bytes,
        total_seconds,
    )
    return BandwidthResult(
        mbps=mbps,
        bytes_downloaded=total_bytes,
        seconds=total_seconds,
        source=f"cloudflare-speedtest (min of {len(rates)} probes)",
    )


def measure_bandwidth_quick(
    *,
    max_seconds: float = QUICK_MAX_SECONDS,
    payload_bytes: int = QUICK_PAYLOAD_BYTES,
    warmup_bytes: int = QUICK_WARMUP_BYTES,
    _download=None,
) -> BandwidthResult:
    """One download, cut off after `max_seconds` wall time whatever happens.

    The download runs in a daemon thread; the caller waits at most
    `max_seconds` and computes the rate from what arrived by then. A stalled
    connection can therefore not stretch the measurement. Raises when too
    little arrived for a reading.
    """
    import threading

    limit = max(0.2, float(max_seconds))
    progress = {"bytes": 0, "measured": 0, "t0": None, "error": None, "done": False}
    stop = threading.Event()
    lock = threading.Lock()

    def on_chunk(size: int) -> bool:
        now = time.monotonic()
        with lock:
            progress["bytes"] += size
            if progress["t0"] is None:
                if progress["bytes"] >= warmup_bytes:
                    progress["t0"] = now  # TCP slow start is over
            else:
                progress["measured"] += size
                progress["t1"] = now
        return not stop.is_set()

    def worker() -> None:
        try:
            (_download or _download_chunks)(payload_bytes, limit, on_chunk)
        except Exception as exc:  # reported below if nothing usable arrived
            progress["error"] = exc
        finally:
            progress["done"] = True

    thread = threading.Thread(target=worker, name="twitcharr-bandwidth", daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(limit)
    stop.set()
    with lock:
        t0, measured = progress["t0"], progress["measured"]
        t1 = progress.get("t1") or t0
    if t0 is not None and not progress["done"]:
        t1 = min(time.monotonic(), started + limit)  # still downloading: it ran until the cut
    seconds = (t1 - t0) if t0 is not None else 0.0
    if t0 is None or measured <= 0 or seconds <= 0.05:
        raise RuntimeError(f"bandwidth probe got too little data in {limit:g} s: {progress['error'] or 'timeout'}")
    mbps = measured * 8 / seconds / 1_000_000.0
    logger.info("Bandwidth probe (max %.1f s): %.2f Mbps (%d bytes in %.2fs)", limit, mbps, measured, seconds)
    return BandwidthResult(mbps=mbps, bytes_downloaded=measured, seconds=seconds,
                           source=f"cloudflare-speedtest (max {limit:g} s)")


def _download_chunks(payload_bytes: int, limit: float, on_chunk) -> None:
    import requests

    url = SPEEDTEST_URL_TEMPLATE.format(bytes=int(payload_bytes))
    headers = {"User-Agent": "Twitcharr-BandwidthProbe", "Accept": "*/*"}
    with requests.get(url, stream=True, timeout=(limit, limit), headers=headers) as resp:
        resp.raise_for_status()
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            if chunk and not on_chunk(len(chunk)):
                break


def quality_chain_for_bandwidth(
    mbps: float,
    *,
    safety_margin_pct: int = 50,
) -> str:
    """Return a streamlink quality chain that fits the given bandwidth.

    Picks the highest Twitch variant whose `bitrate * (1 + safety_margin_pct/100)`
    still fits in `mbps`, then appends progressively lower variants as fallbacks
    so the chain is robust when a streamer doesn't expose the preferred variant.
    Always ends with `best` so we never refuse to play.
    """
    if mbps <= 0:
        # No reading — be conservative: pick a mid-tier chain that survives
        # most home connections; keep 720p60/720p50 after the 30fps labels so HD-only
        # 60fps streams do not drop straight to 480p.
        return "720p30,720p,720p60,720p50,480p30,480p,360p30,360p,best"

    margin = max(0, min(200, int(safety_margin_pct))) / 100.0
    chain: list[str] = []
    started = False
    for label, bitrate in _TWITCH_VARIANT_BITRATES:
        if not started:
            if bitrate * (1.0 + margin) <= mbps:
                started = True
                chain.append(label)
        else:
            chain.append(label)

    if not chain:
        # Bandwidth too low even for 160p safety — let streamlink pick worst.
        return "worst,best"

    if "best" not in chain:
        chain.append("best")
    return ",".join(chain)


def describe_chain_for(mbps: float, *, safety_margin_pct: int = 50) -> dict:
    """Human-readable diagnostic — used by the 'Measure bandwidth' action."""
    chain = quality_chain_for_bandwidth(mbps, safety_margin_pct=safety_margin_pct)
    head = chain.split(",", 1)[0]
    return {
        "measured_mbps": round(mbps, 2),
        "safety_margin_pct": safety_margin_pct,
        "preferred_quality": head,
        "fallback_chain": chain,
    }


def variant_bitrate_mbps(label: str) -> float:
    """Approximate Twitch bitrate of a variant label; unknown labels get a middle value."""
    label = (label or "").strip().lower()
    for name, bitrate in _TWITCH_VARIANT_BITRATES:
        if name == label:
            return bitrate
    if label in {"best", "source", "chunked"}:
        return _TWITCH_VARIANT_BITRATES[0][1]
    if label in {"worst", "audio_only"}:
        return _TWITCH_VARIANT_BITRATES[-1][1]
    return UNKNOWN_VARIANT_MBPS


# ---------------------------------------------------------------------------
# Shared with streamlink_runner.py: measured capacity and running streams
# ---------------------------------------------------------------------------


def _write_json_atomic(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp, path)


def write_auto_quality(data_dir: str, mbps: float | None, *, safety_margin_pct: int = 50) -> None:
    """Switch the runner's start measurement on (with the last capacity as fallback).

    None removes the file: a fixed maximum quality, the runner plays the
    StreamProfile chain without measuring. 0 means automatic without any
    measurement yet.
    """
    path = os.path.join(data_dir, AUTO_QUALITY_FILENAME)
    if mbps is None:
        try:
            os.remove(path)
        except OSError:
            pass
        return
    payload = {"mbps": round(max(0.0, float(mbps)), 2), "safety_margin_pct": int(safety_margin_pct)}
    try:
        with open(path, encoding="utf-8") as f:
            if json.load(f) == payload:
                return
    except (OSError, ValueError):
        pass
    _write_json_atomic(path, payload)


def ensure_auto_quality(data_dir: str, mbps: float | None, *, safety_margin_pct: int = 50) -> None:
    """Called on every sync: switch automatic mode on or off without overwriting
    the fresher capacity that stream starts write back."""
    if mbps is None:
        write_auto_quality(data_dir, None)
        return
    current = read_auto_quality(data_dir)
    if current is None or (current["mbps"] <= 0 < mbps) or current["safety_margin_pct"] != int(safety_margin_pct):
        write_auto_quality(data_dir, mbps, safety_margin_pct=safety_margin_pct)


def read_auto_quality(data_dir: str) -> dict | None:
    try:
        with open(os.path.join(data_dir, AUTO_QUALITY_FILENAME), encoding="utf-8") as f:
            payload = json.load(f)
        mbps = max(0.0, float(payload.get("mbps") or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return {"mbps": mbps, "safety_margin_pct": int(payload.get("safety_margin_pct") or 50)}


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
    # Guard against a reused PID: the process must still be a Twitcharr runner.
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"streamlink_runner" in f.read()
    except OSError:
        return True  # no /proc: trust the PID


def running_file(data_dir: str, pid: int) -> str:
    return os.path.join(data_dir, RUNNING_DIRNAME, f"{int(pid)}.json")


def register_running(data_dir: str, pid: int, login: str, variant: str = "") -> None:
    _write_json_atomic(running_file(data_dir, pid), {
        "pid": int(pid), "login": login or "", "variant": variant or "", "started": int(time.time()),
    })


def unregister_running(data_dir: str, pid: int) -> None:
    try:
        os.remove(running_file(data_dir, pid))
    except OSError:
        pass


def running_streams(data_dir: str, *, exclude_pid: int | None = None) -> list[dict]:
    """Running Twitcharr streams; files of ended runners are removed on the way."""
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


# A stream that has not reported for this long no longer counts in the share.
SHARE_STALE_SECONDS = 30.0


class StreamShare:
    """What the running Twitcharr streams tell each other through their running/<pid>.json files.

    Each stream writes its playing variant (the one it downloads, which may be
    a lower one scaled up) and whether its downloads are too slow; it reads the
    others' files. Only small atomic file writes and reads, no locks: a stream
    that crashed simply stops counting after SHARE_STALE_SECONDS.
    """

    def __init__(self, data_dir: str, pid: int, login: str):
        self.data_dir, self.pid, self.login = data_dir, int(pid), login
        self.started = int(time.time())
        self.last: dict = {}

    def publish(self, playing: str, start_variant: str, slow: bool, can_up: bool = False) -> None:
        """`slow`: downloads too slow for the line; `can_up`: playing below its start quality and able to go up."""
        item = {"pid": self.pid, "login": self.login, "variant": playing or "", "start_variant": start_variant or "",
                "slow": bool(slow), "can_up": bool(can_up), "started": self.started}
        if item == self.last and time.time() - self.last.get("_at", 0) < SHARE_STALE_SECONDS / 3:
            return
        try:
            _write_json_atomic(running_file(self.data_dir, self.pid), {**item, "updated": time.time()})
            self.last = {**item, "_at": time.time()}
        except OSError:
            pass

    def others(self) -> list[dict]:
        now = time.time()
        return [s for s in running_streams(self.data_dir, exclude_pid=self.pid)
                if now - float(s.get("updated") or s.get("started") or 0) < SHARE_STALE_SECONDS or "updated" not in s]

    def capacity_mbps(self) -> float:
        auto = read_auto_quality(self.data_dir)
        return float(auto["mbps"]) if auto else 0.0


def running_streams_mbps(streams: list[dict]) -> float:
    return sum(variant_bitrate_mbps(str(s.get("variant") or "")) for s in streams)


def chain_for_new_stream(data_dir: str, own_pid: int) -> str | None:
    """Quality chain for a stream that starts now, or None without a measurement.

    The measured line capacity is split evenly between this stream and the
    Twitcharr streams already running.
    """
    auto = read_auto_quality(data_dir)
    if auto is None or auto["mbps"] <= 0:
        return None
    others = len(running_streams(data_dir, exclude_pid=own_pid))
    share = auto["mbps"] / (others + 1)
    return quality_chain_for_bandwidth(share, safety_margin_pct=auto["safety_margin_pct"])


def chain_for_start(data_dir: str, own_pid: int, *, measure=None, log=None) -> str | None:
    """Quality chain for a stream that starts now, measured right before it.

    Only while Maximum quality is Automatic (the capacity file exists);
    otherwise None and the runner plays the StreamProfile chain. The
    measurement takes at most QUICK_MAX_SECONDS. Streams that already play
    hold their part of the line, so what the probe finds free is this
    stream's budget. The capacity (free plus running) is written back as the
    fallback for a start whose measurement fails, which then gets an equal
    share of it.
    """
    auto = read_auto_quality(data_dir)
    if auto is None:
        return None
    margin = auto["safety_margin_pct"]
    try:
        result = (measure or measure_bandwidth_quick)()
    except Exception as exc:
        if log:
            log(f"bandwidth measurement failed ({exc}); using the last value")
        return chain_for_new_stream(data_dir, own_pid)
    running = running_streams(data_dir, exclude_pid=own_pid)
    chain = quality_chain_for_bandwidth(result.mbps, safety_margin_pct=margin)
    try:
        write_auto_quality(data_dir, result.mbps + running_streams_mbps(running), safety_margin_pct=margin)
    except OSError:
        pass
    if log:
        log(f"measured {result.mbps:.1f} Mbit/s free in {result.seconds:.1f} s"
            f" ({len(running)} other stream(s) playing), quality {chain.split(',', 1)[0]}")
    return chain
