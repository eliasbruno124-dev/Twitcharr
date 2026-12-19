"""Read Twitch's HLS playlist directly and splice around ads by switching proxies.

Streamlink only resolves the variant playlist (one short call per proxy); this
module downloads the segments itself and feeds them into one long-running
muxer. Every ttv.lol proxy and the embedded player point to the same Twitch
CDN: segment numbers, PROGRAM-DATE-TIME and the bytes of each segment are
identical (measured 09.12.2026 on six proxies plus Twitch direct). When ad
segments show up in the playlist, the reader asks the next proxy for the same
variant and continues with the first segment it has not written yet. The
muxer sees one continuous stream, so Dispatcharr and Emby see no restart, no
jump and no change of resolution.

Limit: Twitch keeps about 28 s (14 segments of 2 s) in a live playlist. If no
source is ad-free before the next segment falls out of that window, the
content is gone and the reader continues at the first content segment it can
get. It never ends the stream because of an ad.

With ffmpeg available the stream also keeps running when nothing is ad-free
or the line gets slow (bridge.py, 1.4.5): every ad segment is replaced by the
"Ad break" card with a countdown, and a lower variant is scaled back to the starting
resolution while the line cannot carry it. Emby and Jellyfin never see a
pause or a change of resolution.
"""
from __future__ import annotations

import importlib.util
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

try:
    from . import bridge as _bridge_mod  # imported as part of the plugin package (tests)
except ImportError:
    import bridge as _bridge_mod  # run as a script: it sits next to this file, sys.path[0]

# Proxies that delivered an ad are tried last for this long, per channel.
AD_AVOID_SECONDS = 300.0
# Hard limit for one Streamlink call that resolves a source.
RESOLVE_TIMEOUT_SECONDS = 15.0
# Without an ad the fastest proxy is asked alone first; the others follow if it
# has not delivered after this long (or failed). An ad asks all proxies at once.
FIRST_PROXY_SECONDS = 2.0
# Proxies that have not answered after this long no longer hold back the embed player.
PROXY_STAGE_SECONDS = 5.0
# Sessions already open are polled this often while a search runs. Twitch
# starts every new session with its own pre-roll, so an open session whose ad
# runs out beats opening new ones.
POLL_SECONDS = 1.0
# After every source was tried once without success, wait this long before the next round.
ROUND_PAUSE_SECONDS = 2.0
# Consecutive rounds in which every source reports the channel offline end the stream.
OFFLINE_ROUNDS = 2
PLAYLIST_TIMEOUT_SECONDS = 6.0
# A failed resolve counts as this slow when proxies are ordered.
FAILED_RESOLVE_SECONDS = 15.0
SEGMENT_ATTEMPTS = 2
TEST_AD_FILENAME = "test_ad.json"  # TEST ONLY, see Splicer._read_test_ad
TS_PACKET = 188
DEFAULT_WEAVER_PROXIES = ("chromium.api.cdn-perfprod.com:2023", "firefox.api.cdn-perfprod.com:2023")
# A variant playlist through an HTTP proxy took 1.1-1.2 s (at most 3.2 s).
WEAVER_TIMEOUT_SECONDS = 6.0
# Line watch while copying: this many of the last LINE_WINDOW segments took
# more than SLOW_LOAD of their duration to download -> one variant down.
LINE_WINDOW = 5
LINE_SLOW_COUNT = 3
SLOW_LOAD = 0.7
# While scaling, download and encode together over this share also count as slow.
SLOW_TOTAL = 0.9
# Back up one step only after this long at the lower variant with all but one
# segment fast enough that the higher one would have needed < UP_LOAD.
UP_AFTER_SECONDS = 60.0
UP_LOAD = 0.5
# A step up that has to be taken back within UP_HOLD_SECONDS failed: the next
# attempt waits twice as long (at most UP_WAIT_MAX_SECONDS) and needs more room
# (UP_LOAD times UP_FAIL_FACTOR per failure). On a busy line the quality
# otherwise swung between two steps every 1-2 minutes (16.12.2026: 17 times in
# 50 minutes). After UP_HOLD_SECONDS at the higher step everything resets.
UP_HOLD_SECONDS = 600.0
UP_WAIT_MAX_SECONDS = 960.0
UP_FAIL_FACTOR = 0.8
# No other quality change within this long after the last one.
SETTLE_SECONDS = 10.0
# Several streams on one line: the one with the highest bitrate steps down
# first. A slow stream that is not the highest waits this long for the others
# before it steps down itself. Up only with the next quality (times this
# margin) fitting into what the other streams leave of the measured capacity,
# the lowest stream that can still go up first.
SHARE_WAIT_SECONDS = 10.0
SHARE_MARGIN = 1.5
# Segments this close to the live end are held back. An ad shows up there
# first, so the search for an ad-free source has these seconds before the
# picture would need the ad segment (playback is ~20 s behind live anyway).
LOOKAHEAD_SEGMENTS = 2
# Only when no ad-free source turned up this long after the ad was seen, ad
# segments become the still picture (the search keeps running).
FILL_AFTER_SECONDS = 3.0
STATE_FILENAME = "proxy_state.json"
EMBED = "embed"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


@dataclass
class Segment:
    num: int
    uri: str
    duration: float
    date: float | None  # PROGRAM-DATE-TIME as a Unix timestamp
    ad: bool
    prefetch: bool = False
    map_uri: str | None = None


@dataclass
class Playlist:
    segments: list[Segment]
    endlist: bool = False
    targetduration: float = 2.0
    ad_ranges: list = field(default_factory=list)  # (start, end) Unix times of Twitch's stitched ads


def _ad_ranges(text: str) -> list[tuple[float, float]]:
    from datetime import datetime

    ranges = []
    for line in text.splitlines():
        if line.startswith("#EXT-X-DATERANGE:") and ("twitch-stitched-ad" in line or 'ID="stitched-ad-' in line):
            start = re.search(r'START-DATE="([^"]+)"', line)
            length = re.search(r"DURATION=([\d.]+)", line)
            if start and length:
                try:
                    begin = datetime.fromisoformat(start.group(1).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
                ranges.append((begin, begin + float(length.group(1))))
    return ranges


@dataclass
class Source:
    label: str  # proxy host or "embed"
    extra: list[str]  # Streamlink arguments that select this source
    # HTTP proxy ("host:port") through which this source loads its variant
    # playlists. Twitch stitches pre-rolls into the variant playlist depending
    # on where that request comes from (measured 15.12.2026: 0 of 20 sessions
    # with an ad when only this request went through an HTTP proxy, 14 of 20
    # without). A real mid-roll the same evening reached the sessions opened
    # directly, but not one whose token came through such a proxy; so these
    # sources open their session through the proxy as well.
    via: str = ""
    # Mid-stream: ask for the playing session's playlist through `via` instead
    # of opening a new session (instant, no new pre-roll).
    reuse: bool = False


@dataclass
class Resolved:
    source: Source
    url: str | None = None
    variant: str = ""
    offline: bool = False
    message: str = ""
    seconds: float = 0.0
    playlist: Playlist | None = None
    streams: dict = field(default_factory=dict)  # every variant of this session: name -> {"url": ...}
    via: str = ""  # HTTP proxy for this session's playlists (see Source.via)


# --- playlist parsing -------------------------------------------------------

_parser_cache: dict = {}


def _twitch_parser(plugin_dirs: list[str]):
    """The Twitch playlist parser of the Streamlink plugin in use.

    It marks ad segments exactly like Streamlink does (stitched-ad date
    ranges, "Amazon" titles, prefetch segments after a discontinuity).
    Falls back to Streamlink's built-in Twitch plugin, then to None.
    """
    key = tuple(plugin_dirs)
    if key in _parser_cache:
        return _parser_cache[key]
    parser = None
    for folder in plugin_dirs:
        path = os.path.join(folder, "twitch.py")
        if not os.path.isfile(path):
            continue
        try:
            spec = importlib.util.spec_from_file_location("twitcharr_ttvlol_twitch", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            parser = module.TwitchM3U8Parser
            break
        except Exception:
            parser = None
    if parser is None:
        try:
            from streamlink.plugins.twitch import TwitchM3U8Parser as parser  # type: ignore[no-redef]
        except Exception:
            parser = None
    _parser_cache[key] = parser
    return parser


def parse_playlist(text: str, base_uri: str, parser=None) -> Playlist:
    if parser is not None:
        try:
            from streamlink.stream.hls.m3u8 import parse_m3u8

            m3u8 = parse_m3u8(text, base_uri, parser=parser)
            segments = [
                Segment(
                    num=s.num, uri=s.uri, duration=float(s.duration or 0.0),
                    date=s.date.timestamp() if s.date else None,
                    ad=bool(getattr(s, "ad", False)), prefetch=bool(getattr(s, "prefetch", False)),
                    map_uri=s.map.uri if s.map else None,
                )
                for s in m3u8.segments
            ]
            return Playlist(segments, bool(m3u8.is_endlist), float(m3u8.targetduration or 2.0), _ad_ranges(text))
        except Exception:
            pass
    return _parse_simple(text, base_uri)


def _parse_simple(text: str, base_uri: str) -> Playlist:
    """Minimal parser for tests and as a last resort (no Streamlink available)."""
    from datetime import datetime
    from urllib.parse import urljoin

    seq = 0
    target = 2.0
    ad_ranges: list[tuple[float, float]] = []
    segments: list[Segment] = []
    date = None
    duration = 0.0
    title = ""
    map_uri = None
    discontinuity = False
    endlist = False

    def ts(value: str) -> float:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()

    def is_ad(when: float | None, name: str) -> bool:
        return "Amazon" in name or (when is not None and any(a <= when < b for a, b in ad_ranges))

    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            target = float(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-DATERANGE:"):
            attrs = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.split(":", 1)[1]))
            attrs = {k: v.strip('"') for k, v in attrs.items()}
            if attrs.get("CLASS") == "twitch-stitched-ad" or attrs.get("ID", "").startswith("stitched-ad-"):
                start = ts(attrs["START-DATE"])
                ad_ranges.append((start, start + float(attrs.get("DURATION", "0") or 0)))
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            date = ts(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-MAP:"):
            match = re.search(r'URI="([^"]+)"', line)
            map_uri = urljoin(base_uri, match.group(1)) if match else None
        elif line.startswith("#EXT-X-DISCONTINUITY"):
            discontinuity = True
        elif line.startswith("#EXTINF:"):
            value = line[8:]
            duration = float(value.split(",", 1)[0])
            title = value.split(",", 1)[1] if "," in value else ""
        elif line.startswith("#EXT-X-TWITCH-PREFETCH:") and segments:
            last = segments[-1]
            when = last.date + last.duration if last.date is not None else None
            ad = discontinuity or is_ad(when, "")
            segments.append(Segment(last.num + 1, urljoin(base_uri, line.split(":", 1)[1]),
                                    last.duration, when, ad, True, map_uri))
        elif line.startswith("#EXT-X-ENDLIST"):
            endlist = True
        elif line and not line.startswith("#"):
            ad = is_ad(date, title)
            if not ad:
                discontinuity = False
            segments.append(Segment(seq + len([s for s in segments if not s.prefetch]),
                                    urljoin(base_uri, line), duration, date, ad, False, map_uri))
            date = None
            title = ""
    return Playlist(segments, endlist, target, _ad_ranges(text))


# --- small helpers -----------------------------------------------------------

def safe_log(line: str) -> str:
    """No playlist addresses or tokens in Dispatcharr's log."""
    line = re.sub(r"https?://[^\s\]\"')]+", "<URL>", line)
    return re.sub(r"\b[A-Za-z0-9_+/=-]{48,}\b", "<opaque>", line).rstrip()


_openers: dict = {}


def _opener(via: str):
    """urllib opener, through an HTTP proxy (CONNECT) when `via` is "host:port"."""
    if via not in _openers:
        handlers = [urllib.request.ProxyHandler({"http": f"http://{via}", "https": f"http://{via}"} if via else {})]
        _openers[via] = urllib.request.build_opener(*handlers)
    return _openers[via]


def _http_get(url: str, timeout: float, via: str = "") -> bytes:
    """Whole response; `timeout` also limits the total time, not only each read."""
    data = bytearray()
    _http_stream(url, timeout, data.extend, via=via)
    return bytes(data)


def _http_stream(url: str, timeout: float, write, via: str = "") -> int:
    """Download and pass on each chunk as it arrives, like Streamlink. Returns the byte count.

    A throttled line can trickle a segment for half a minute while each read
    still meets the socket timeout; the deadline ends that (15.12.2026: one
    segment took 25 s under a 5 Mbit/s limit and froze the picture).
    """
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    deadline = time.monotonic() + timeout
    total = 0
    with _opener(via).open(request, timeout=timeout) as response:
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("download took too long")
            chunk = response.read(65536)
            if not chunk:
                return total
            write(chunk)
            total += len(chunk)


def weaver_proxies(config_path: str, data_dir: str) -> list[str]:
    """HTTP proxies ("host:port") for variant playlists.

    From the Streamlink config (httpproxy:// entries of twitch-proxy-playlist)
    and the streamlink-ttvlol project list the plugin refreshes daily
    (ttvlol-proxies.txt); the two public TTV LOL PRO proxies if neither has one.
    """
    found: list[str] = []
    entries = list(config_proxies(config_path))
    try:
        with open(os.path.join(data_dir, "ttvlol-proxies.txt"), encoding="utf-8") as f:
            entries += [line.strip() for line in f.read(64000).splitlines()]
    except OSError:
        pass
    for entry in entries:
        match = re.fullmatch(r"httpproxy://([A-Za-z0-9.-]{1,253}:\d{1,5})/?", entry)
        if match and match.group(1) not in found:
            found.append(match.group(1))
    return found[:4] or list(DEFAULT_WEAVER_PROXIES)


def _config_values(config_path: str, key: str) -> list[str]:
    values = []
    try:
        with open(config_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(f"{key}="):
                    values.append(line.split("=", 1)[1].strip())
                elif line == key:
                    values.append("")
    except OSError:
        pass
    return values


def config_proxies(config_path: str) -> list[str]:
    proxies: list[str] = []
    for value in _config_values(config_path, "twitch-proxy-playlist"):
        proxies.extend(p.strip() for p in value.split(",") if p.strip())
    return proxies


def proxy_label(proxy: str) -> str:
    match = re.match(r"^[a-z]+://([^/]+)", proxy)
    return match.group(1) if match else proxy


def pick_variant(streams: dict, chain: str, wanted: str = "") -> str:
    """Stream name to play: the one already playing if available, else the chain.

    The chain is read left to right twice. First only names the channel offers
    as written ("720p" also as "720p30", Twitch's name for it), so a later,
    lower entry wins over a guess: a chain measured for 1080p30 plays 720p60
    on a channel without 1080p30, never its 1080p60 (15.12.2026). Only if no
    entry matches, "720p" may stand for any frame rate of 720p.
    """
    names = [n for n in streams if n not in ("best", "worst")]
    if wanted and wanted in streams:
        return wanted
    entries = [c.strip() for c in chain.split(",") if c.strip()]
    for name in entries:
        if name in ("best", "worst") and name in streams:
            url = streams[name].get("url")
            same = [n for n in names if streams[n].get("url") == url]
            return same[0] if same else name
        for candidate in (name, f"{name}30"):
            if candidate in streams:
                return candidate
    for name in entries:
        for candidate in [n for n in names if re.fullmatch(rf"{re.escape(name)}\d+", n)]:
            return candidate
    return pick_variant(streams, "best") if "best" in streams and chain != "best" else ""


class ProxyState:
    """Per-channel memory of proxies that delivered ads, shared by all runners."""

    def __init__(self, data_dir: str, login: str, clock=time.time):
        self.path = os.path.join(data_dir, STATE_FILENAME) if data_dir else ""
        self.login = login
        self.clock = clock
        self.memory: dict = {}

    def _load(self) -> dict:
        if not self.path:
            return self.memory
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        if not self.path:
            self.memory = data
            return
        tmp = f"{self.path}.{os.getpid()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def ads_seen(self) -> dict[str, float]:
        now = self.clock()
        entries = self._load().get("ads", {}).get(self.login, {})
        return {label: when for label, when in entries.items() if now - when < AD_AVOID_SECONDS}

    def mark_ad(self, label: str) -> None:
        data = self._load()
        now = self.clock()
        ads = data.setdefault("ads", {})
        for login in list(ads):
            ads[login] = {k: v for k, v in ads[login].items() if now - v < AD_AVOID_SECONDS}
            if not ads[login]:
                del ads[login]
        ads.setdefault(self.login, {})[label] = now
        self._save(data)

    def note_seconds(self, label: str, seconds: float) -> None:
        data = self._load()
        speeds = data.setdefault("seconds", {})
        old = speeds.get(label)
        speeds[label] = round(seconds if old is None else 0.5 * old + 0.5 * seconds, 2)
        self._save(data)

    def order(self, sources: list[Source]) -> list[Source]:
        """Ad-free proxies first, faster ones before slower ones, the embed player last."""
        ads = self.ads_seen()
        speeds = self._load().get("seconds", {})
        indexed = list(enumerate(sources))
        indexed.sort(key=lambda item: (
            item[1].label == EMBED,
            item[1].label in ads,
            not item[1].via,  # playlist through an HTTP proxy: the way that is ad-free since December 2026
            ads.get(item[1].label, 0.0),
            speeds.get(item[1].label, 3.0),
            item[0],
        ))
        return [source for _, source in indexed]


# --- the splicer -------------------------------------------------------------

class _ContinuityFixer:
    """MPEG-TS continuity counters that run on across everything written.

    Card pieces, scaled and repacked segments start their counters at 0; the
    muxer then marks the next packet of a PID as corrupt and drops it
    (`+discardcorrupt`), which costs a video frame at every seam (15.12.2026:
    1-5 decode errors per test). Counters are renumbered per PID; a packet cut
    off by an abandoned download is never glued to the next segment.
    """

    def __init__(self, write):
        self.out = write
        self.rest = b""
        self.cc: dict[int, int] = {}

    def boundary(self) -> None:
        self.rest = b""

    def write(self, data: bytes) -> None:
        buf = self.rest + data if self.rest else data
        out = bytearray()
        i, n = 0, len(buf)
        while i + TS_PACKET <= n:
            if buf[i] != 0x47:
                j = buf.find(b"\x47", i + 1)
                i = n if j < 0 else j
                continue
            packet = bytearray(buf[i:i + TS_PACKET])
            pid = ((packet[1] & 0x1F) << 8) | packet[2]
            last = self.cc.get(pid)
            if pid != 0x1FFF and packet[3] & 0x10:  # has payload: the counter steps
                count = packet[3] & 0x0F if last is None else (last + 1) & 0x0F
                packet[3] = (packet[3] & 0xF0) | count
                self.cc[pid] = count
            elif pid != 0x1FFF and last is not None:  # adaptation field only: the counter stays
                packet[3] = (packet[3] & 0xF0) | last
            out += packet
            i += TS_PACKET
        self.rest = bytes(buf[i:]) if i < n else b""
        if out:
            self.out(bytes(out))


@dataclass
class _Rotation:
    """One search for an ad-free source.

    Each round asks all proxies at once (and the current source again, its ad
    may be over) and takes the first that has content where the stream stands.
    Only when none has, the embedded player is asked. Rounds repeat until a
    source fits, with a short pause between them.
    """
    reason: str
    stage: str = "proxies"
    pending: dict = field(default_factory=dict)
    round_started: float = 0.0
    offline: int = 0
    answered: int = 0
    offline_rounds: int = 0
    rounds: int = 0
    reported: set = field(default_factory=set)
    waiting: list = field(default_factory=list)  # proxies not asked yet in this round
    asked: set = field(default_factory=set)  # labels asked in this round
    pause_started: float = 0.0
    # Best source to continue after the ad when none is ad-free in time.
    after_ad: "Resolved | None" = None
    pool: dict = field(default_factory=dict)  # label -> Resolved session that answered
    polls: dict = field(default_factory=dict)  # future -> label of a running playlist reload
    polled_at: dict = field(default_factory=dict)  # label -> time of the last reload


class Splicer:
    """Feed one muxer from the best ad-free Twitch source, segment by segment."""

    def __init__(self, *, streamlink: str, config_path: str, login: str, chain: str,
                 options: list[str], write, stopped: threading.Event, data_dir: str = "",
                 log=None, clock=time.monotonic, http_get=_http_get, resolver=None,
                 on_variant=None, ffmpeg: str | None = None, bridge_factory=None, share=None):
        self.streamlink = streamlink
        self.config_path = config_path
        self.login = login
        self.chain = chain or "best"
        self.options = options
        self.write = write
        self.stopped = stopped
        self.clock = clock
        self.http_get = http_get
        # Injected test downloaders fetch whole segments; the real one streams them.
        self.http_stream = _http_stream if http_get is _http_get else (
            lambda url, timeout, write: (write(data := http_get(url, timeout)), len(data))[1])
        self.resolver = resolver or self._resolve_with_streamlink
        self.on_variant = on_variant
        base_log = log or (lambda text: print(f"Twitcharr: {text}", file=sys.stderr, flush=True))
        self.log = lambda text: base_log(safe_log(text))
        self.state = ProxyState(data_dir, login)
        plugin_dirs = []
        for key in ("plugin-dir", "plugin-dirs"):
            for value in _config_values(config_path, key):
                plugin_dirs.extend(v for v in value.split(",") if v)
        self.parser = _twitch_parser(plugin_dirs)
        proxies = config_proxies(config_path)
        # First the HTTP proxies (see Source.via): the playing session asked
        # through them, and new sessions opened through them.
        weavers = weaver_proxies(config_path, data_dir)
        self.sources = [Source(f"{via.split(':')[0]} (same session)", [f"--twitch-proxy-playlist=httpproxy://{via}"],
                               via, reuse=True) for via in weavers]
        self.sources += [Source(via.split(":")[0], [f"--twitch-proxy-playlist=httpproxy://{via}"], via)
                         for via in weavers]
        self.sources += [Source(proxy_label(p), [f"--twitch-proxy-playlist={p}"])
                         for p in proxies if not p.startswith("httpproxy://")]
        # The embedded player straight from Twitch: last resort with proxies,
        # the only source without them.
        self.sources.append(Source(EMBED, [f"--twitch-proxy-playlist-exclude={login}"]))
        live_edge = _config_values(config_path, "hls-live-edge")
        try:
            self.live_edge = max(1, int(live_edge[-1])) if live_edge else 3
        except ValueError:
            self.live_edge = 3
        self.low_latency = bool(_config_values(config_path, "twitch-low-latency"))
        timeout = _config_values(config_path, "stream-timeout")
        try:
            # Like Streamlink's stream-timeout: no new segment for this long means the source stalls.
            self.stall_seconds = max(6.0, float(timeout[-1])) if timeout else 20.0
        except ValueError:
            self.stall_seconds = 20.0
        self.executor = ThreadPoolExecutor(max_workers=len(self.sources) + 1)
        self._procs: set = set()
        self._lock = threading.Lock()
        self.current: Resolved | None = None
        self.variant = ""
        self.last_num: int | None = None
        self.last_date: float | None = None
        self.last_duration = 2.0
        self.map_uri: str | None = None
        self.map_bytes: bytes | None = None
        self.written = 0
        self.rotation: _Rotation | None = None
        self.ad_since: float | None = None
        self.ad_start: float | None = None  # date of the first ad segment at the current source
        self.jump_to: Segment | None = None  # after an ad every source played: continue here
        self.current_ok = False  # last reload of the current playlist worked
        self.progress_at = 0.0  # last time the current playlist had something new
        # Fixed output format (bridge.py). Without ffmpeg (tests, old setups) it is off.
        self.ffmpeg = ffmpeg
        self.data_dir = data_dir
        # With ffmpeg everything written is MPEG-TS (fMP4 is repacked): counters are renumbered.
        self.test_ad = self._read_test_ad(data_dir) if data_dir else None  # TEST ONLY
        self.ccfix = _ContinuityFixer(write) if ffmpeg else None
        if self.ccfix is not None:
            self.write = self.ccfix.write
        self.bridge_factory = bridge_factory
        self.share = share  # bandwidth.StreamShare: the other streams on the same line
        self.slow_since: float | None = None
        self.up_wait = UP_AFTER_SECONDS
        self.up_fails = 0
        self.last_up: float | None = None
        self.last_fail: float | None = None
        self.lower_failures = 0
        self.scale_failed = False
        self.phase = 0  # changes with every quality step: encoder results of an old step do not count
        self.content_pending = False
        self.encoder: threading.Thread | None = None
        self.encode_queue = None
        self.line_slow = False
        self.inits: dict = {}
        self.bridge = None
        self.bridge_off = not (ffmpeg or bridge_factory)  # no CPU work at all
        self.scale_off = False  # no lower variants (CPU too slow)
        self.filler_off = False  # no still picture during ads
        self.ts_info = None
        self.last_content: bytes | None = None  # last segment copied 1:1 (picture for the filler)
        self.lower: str | None = None  # variant scaled up to self.variant, None = copy 1:1
        self.lower_url: str | None = None
        self.lower_since = 0.0
        self.changed_at = -SETTLE_SECONDS
        # (time, download s, duration, download + encode s, time to first byte s) at the playing variant
        self.loads: list[tuple[float, float, float, float, float]] = []
        self.filling_since: float | None = None
        self.filled = 0.0
        self.card_job = None  # measure + prepare_card, once per stream in a worker thread

    # resolving ---------------------------------------------------------------

    def _resolve_with_streamlink(self, source: Source) -> Resolved:
        started = time.monotonic()
        command = [self.streamlink, *self.options, *source.extra, "--json", f"https://twitch.tv/{self.login}"]
        if self.stopped.is_set():
            return Resolved(source, message="stopped")
        try:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
        except OSError as exc:
            return Resolved(source, message=str(exc), seconds=time.monotonic() - started)
        with self._lock:
            self._procs.add(proc)
        if self.stopped.is_set():
            proc.kill()
        try:
            out, err = proc.communicate(timeout=RESOLVE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return Resolved(source, message="no answer in time", seconds=time.monotonic() - started)
        finally:
            with self._lock:
                self._procs.discard(proc)
        seconds = time.monotonic() - started
        # With "stdout" in the config Streamlink prints its JSON on stderr.
        for text in (out, err):
            start = text.find("{")
            if start < 0:
                continue
            try:
                data = json.loads(text[start:])
            except ValueError:
                continue
            if "streams" in data:
                return Resolved(source, url="", message=json.dumps(data["streams"]), seconds=seconds)
            if "error" in data:
                error = str(data["error"])
                return Resolved(source, offline="No playable streams" in error, message=error, seconds=seconds)
        error = (err or out).strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
        return Resolved(source, offline="No playable streams" in error[0], message=error[0], seconds=seconds)

    def _resolve(self, source: Source) -> Resolved:
        """Resolve one source and load its playlist (runs in the worker thread)."""
        current = self.current
        if source.reuse and current is not None and self.variant in current.streams:
            # Mid-stream the playing session is asked again, through the proxy:
            # no new session, so no new pre-roll and no Streamlink call.
            result = Resolved(source, url=current.streams[self.variant]["url"], variant=self.variant,
                              streams=current.streams)
        else:
            result = self.resolver(source)
        if result.url is None:
            return result
        try:
            streams = json.loads(result.message) if result.message else {}
        except ValueError:
            streams = {}
        if not result.url and streams:
            name = pick_variant(streams, self.chain, self.variant)
            if not name or (self.variant and name != self.variant):
                # Another quality would change the resolution mid-stream (Emby's VAAPI aborts).
                return Resolved(source, message="no matching quality", seconds=result.seconds)
            result.variant = name
            result.url = streams[name]["url"]
            result.streams = streams
        result.message = ""
        if not result.url:
            return Resolved(source, message="no stream address", seconds=result.seconds)
        result.via = source.via
        try:
            result.playlist = self._load_playlist(result.url, source.via)
        except Exception as exc:
            return Resolved(source, message=f"playlist not loaded ({type(exc).__name__})", seconds=result.seconds)
        return result

    def _load_playlist(self, url: str, via: str = "") -> Playlist:
        if via:
            text = self.http_get(url, WEAVER_TIMEOUT_SECONDS, via=via)
        else:
            text = self.http_get(url, PLAYLIST_TIMEOUT_SECONDS)
        playlist = parse_playlist(text.decode("utf-8", errors="replace"), url, self.parser)
        if self.test_ad is not None:
            self._mark_test_ad(playlist)
        return playlist

    # TEST ONLY: simulated ad break -------------------------------------------
    # Twitch ads cannot be forced. For testing the ad break card through a
    # media server, a file TEST_AD_FILENAME in the data folder makes every
    # source "play an ad" for one channel: {"login": "...", "after": 60,
    # "seconds": 30, "until": <Unix time>}. Only streams of that channel that
    # start before "until" are affected; without the file nothing changes.

    def _read_test_ad(self, data_dir: str) -> tuple[float, float] | None:
        try:
            with open(os.path.join(data_dir, TEST_AD_FILENAME), encoding="utf-8") as f:
                spec = json.load(f)
            if str(spec.get("login", "")).lower() != self.login.lower() or time.time() > float(spec["until"]):
                return None
            start = time.time() + float(spec.get("after", 60))
            return start, start + float(spec.get("seconds", 30))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def _mark_test_ad(self, playlist: Playlist) -> None:
        start, end = self.test_ad
        for segment in playlist.segments:
            if segment.date is not None and start <= segment.date < end:
                segment.ad = True
        if not any(a == start for a, _ in playlist.ad_ranges):
            playlist.ad_ranges.append((start, end))

    # positions -----------------------------------------------------------------

    def _usable(self, playlist: Playlist) -> list[Segment]:
        return [s for s in playlist.segments if self.low_latency or not s.prefetch]

    def _is_after_last(self, segment: Segment) -> bool:
        if self.last_num is None:
            return True
        if segment.num == self.last_num + 1:
            # The next number is the next segment, whatever its date says: with
            # uneven segment lengths the dates of a variant do not always match
            # the lengths (19.12.2026, gronkhtv: after a step down a segment
            # was taken for already written and 4 s of the stream were missing).
            return True
        if segment.date is not None and self.last_date is not None:
            return segment.date > self.last_date + self.last_duration / 2
        return segment.num > self.last_num

    def _pending(self, playlist: Playlist) -> list[Segment]:
        """Segments of this playlist that come after the last one written."""
        usable = self._usable(playlist)
        if self.last_num is None:
            # A new stream starts `live_edge` segments before the end, like
            # Streamlink, but never in or before an ad (a pre-roll).
            regular = [s for s in usable if not s.prefetch]
            ads = [i for i, s in enumerate(regular) if s.ad]
            content = regular[ads[-1] + 1:] if ads else regular
            start = max(0, len(content) - self.live_edge)
            first = content[start] if content else None
            return [s for s in usable if first is not None and s.num >= first.num]
        return [s for s in usable if self._is_after_last(s)]

    def _covers(self, playlist: Playlist) -> bool:
        """True if this playlist continues the stream without an ad.

        At the start the whole live edge must be ad-free (a pre-roll shows up
        there). During a mid-roll the source must have content from the next
        segment on and also where the current source plays its ad.
        """
        pending = self._pending(playlist)
        if not pending or pending[0].ad:
            return False
        if self.ad_start is None:
            return not any(s.ad for s in pending)
        return not any(s.ad for s in pending if s.date is None or s.date >= self.ad_start - 0.5)

    def _content_after_ad(self, playlist: Playlist) -> Segment | None:
        """First content segment after the ad segments that block this playlist."""
        pending = self._pending(playlist)
        seen_ad = False
        for segment in pending:
            if segment.ad:
                seen_ad = True
            elif seen_ad:
                return segment
        return None

    def _lost_seconds(self, playlist: Playlist) -> float:
        """Seconds of content between the last written segment and this playlist's next one."""
        pending = self._pending(playlist)
        if not pending or self.last_date is None or pending[0].date is None:
            return 0.0
        return max(0.0, pending[0].date - (self.last_date + self.last_duration))

    # rotation ------------------------------------------------------------------

    def _start_rotation(self, reason: str) -> None:
        if self.rotation is not None:
            return
        self.rotation = _Rotation(reason=reason)
        self._submit_round()

    def _submit_round(self) -> None:
        rotation = self.rotation
        rotation.stage = "proxies"
        rotation.round_started = self.clock()
        rotation.offline = rotation.answered = 0
        rotation.asked = set()
        current = self.current.source if self.current else None
        # Sessions that answered are polled, not opened again (a new session
        # starts with a new pre-roll).
        proxies = [s for s in self.state.order(self.sources)
                   if s.label != EMBED and s.label not in rotation.pool
                   and (current is None or s.label != current.label)
                   # Without a playing session these would only duplicate the new-session ones.
                   and not (s.reuse and self.current is None)]
        if not proxies:
            self._submit_embed()
            return
        if rotation.reason != "ad" and rotation.rounds == 0 and len(proxies) > 1:
            rotation.waiting = proxies[1:]
            proxies = proxies[:1]
        for source in proxies:
            self._submit(source)

    def _submit(self, source: Source) -> None:
        self.rotation.asked.add(source.label)
        if self.stopped.is_set():
            return
        try:
            self.rotation.pending[self.executor.submit(self._resolve, source)] = source
        except RuntimeError:
            pass  # shutting down: the executor takes no more work

    def _submit_waiting(self) -> None:
        rotation = self.rotation
        for source in rotation.waiting:
            self._submit(source)
        rotation.waiting = []

    def _submit_embed(self) -> None:
        rotation = self.rotation
        rotation.stage = "embed"
        embed = next((s for s in self.sources if s.label == EMBED), None)
        current = self.current.source.label if self.current else None
        if embed is not None and EMBED not in rotation.asked and EMBED not in rotation.pool and current != EMBED:
            self._submit(embed)

    def _rotation_step(self) -> Resolved | None:
        """Advance the rotation; returns an accepted source or None."""
        rotation = self.rotation
        if rotation is None:
            return None
        accepted = None
        for future in [f for f in rotation.polls if f.done()]:
            label = rotation.polls.pop(future)
            session = rotation.pool.get(label)
            try:
                session.playlist = future.result()
            except Exception:
                rotation.pool.pop(label, None)  # dead session: the next round opens a new one
                continue
            if accepted is None and self._covers(session.playlist):
                accepted = session
            else:
                self._note_ad(rotation, session)
        for label, session in list(rotation.pool.items()):
            if label in rotation.polls.values() or accepted is not None:
                continue
            if self.clock() - rotation.polled_at.get(label, 0.0) >= POLL_SECONDS:
                rotation.polled_at[label] = self.clock()
                try:
                    rotation.polls[self.executor.submit(self._load_playlist, session.url, session.via)] = label
                except RuntimeError:
                    pass
        for future in [f for f in rotation.pending if f.done()]:
            source = rotation.pending.pop(future)
            try:
                result = future.result()
            except Exception as exc:
                result = Resolved(source, message=type(exc).__name__)
            if result.playlist is not None:
                self.state.note_seconds(result.source.label, result.seconds)
            elif result.message != "stopped":
                self.state.note_seconds(result.source.label, FAILED_RESOLVE_SECONDS)
            if result.offline:
                rotation.offline += 1
                continue
            if result.playlist is None:
                key = f"none:{result.source.label}"
                if result.message and key not in rotation.reported:
                    rotation.reported.add(key)
                    # No Streamlink text here: it holds addresses and words Dispatcharr logs as ERROR.
                    reason = result.message if result.message in (
                        "no answer in time", "no matching quality") else "no answer"
                    self.log(f"{result.source.label} has no usable stream ({reason}), trying the next source")
                continue
            rotation.answered += 1
            rotation.pool[result.source.label] = result
            rotation.polled_at[result.source.label] = self.clock()
            if accepted is None and self._covers(result.playlist):
                accepted = result
            else:
                self._note_ad(rotation, result)
        if accepted is not None:
            # Late answers of the same round are no longer needed.
            for future in [*rotation.pending, *rotation.polls]:
                future.cancel()
            rotation.pending.clear()
            rotation.polls.clear()
            return accepted
        if rotation.waiting and (not rotation.pending
                                 or self.clock() - rotation.round_started >= FIRST_PROXY_SECONDS):
            self._submit_waiting()
            return None
        if rotation.stage == "proxies" and rotation.pending and \
                self.clock() - rotation.round_started >= PROXY_STAGE_SECONDS:
            # Slow proxies keep running and may still win; the embed player starts now.
            self._submit_embed()
            return None
        if rotation.pending:
            return None
        if rotation.stage == "proxies":
            self._submit_embed()
            return None
        if rotation.stage == "embed":
            rotation.stage = "pause"
            rotation.pause_started = self.clock()
            rotation.rounds += 1
            if rotation.after_ad is not None:
                # Every source played the ad at this point: the content of the
                # ad break cannot be had anywhere, continue right after it.
                result, rotation.after_ad = rotation.after_ad, None
                return result
            # Offline only counts while the current source does not play either:
            # during an ad it still delivers, so an ad never ends the stream.
            if rotation.offline and not rotation.answered and not (self.current and self.current_ok):
                rotation.offline_rounds += 1
            else:
                rotation.offline_rounds = 0
        if rotation.offline_rounds < OFFLINE_ROUNDS and self.clock() - rotation.pause_started >= ROUND_PAUSE_SECONDS:
            self._submit_round()
        return None

    def _note_ad(self, rotation: _Rotation, result: Resolved) -> None:
        if not any(s.ad for s in result.playlist.segments if not s.prefetch):
            return
        self.state.mark_ad(result.source.label)
        if result.source.label not in rotation.reported:
            rotation.reported.add(result.source.label)
            self.log(f"{result.source.label} also plays an ad in the stream, trying the next source")
        if self.last_num is not None and self._content_after_ad(result.playlist) is not None:
            keep = rotation.after_ad
            if keep is None or result.source == (self.current.source if self.current else None):
                rotation.after_ad = result

    def _accept(self, result: Resolved) -> None:
        before = self.current.source.label if self.current else None
        reason = self.rotation.reason if self.rotation else ""
        lost = self._lost_seconds(result.playlist) if self.last_num is not None else 0.0
        if self.last_num is not None and not self._covers(result.playlist):
            # Every source played the ad here: write what content comes before
            # it, skip the ad segments and continue at the first content after them.
            resume = self._content_after_ad(result.playlist)
            if resume is not None:
                self.jump_to = resume
                if self.last_date is not None and resume.date is not None:
                    ad_seconds = sum(s.duration for s in self._pending(result.playlist)
                                     if s.ad and s.num < resume.num)
                    lost = ad_seconds
        self.current = result
        self.current_ok = True
        self.progress_at = self.clock()
        if self.lower is not None:
            url = (result.streams.get(self.lower) or {}).get("url")
            if url:
                self.lower_url = url
            else:
                self._leave_lower("the new source lacks that quality")
        if result.variant and result.variant != self.variant:
            self.variant = result.variant
            if self.on_variant:
                self.on_variant(result.variant)
                if self.share is not None:
                    self.share.last = {}  # on_variant rewrote the file: publish again
        self.rotation = None
        if before is None:
            self.log(f"stream from {result.source.label}, quality {self.variant or 'unknown'}")
        elif self.jump_to is not None and self.filling_since is not None:
            self.log(f"every source plays the ad: the ad break card stays until the content continues "
                     f"at {result.source.label}")
        elif self.jump_to is not None:
            self.log(f"stream continues at {result.source.label}; every source played the ad, "
                     f"{lost:.0f} s of the stream skipped")
        elif lost > 0.5:
            self.log(f"stream continues at {result.source.label}, {lost:.0f} s of the stream skipped")
        elif reason == "ad":
            waited = self.clock() - self.ad_since if self.ad_since else 0.0
            self.log(f"stream continues seamlessly at {result.source.label} after {waited:.1f} s "
                     f"(ad at {before})")
        else:
            self.log(f"stream continues seamlessly at {result.source.label} (no new segments at {before})")
        self.ad_since = None
        self.ad_start = None

    # writing -------------------------------------------------------------------

    def _boundary(self) -> None:
        """A new segment (or card piece) starts: drop a packet left half by an abandoned download."""
        if self.ccfix is not None:
            self.ccfix.boundary()

    def _init_section(self, uri: str) -> bytes | None:
        """The fMP4 initialization section (cached: every source and segment uses the same one)."""
        if uri not in self.inits:
            for _ in range(SEGMENT_ATTEMPTS):
                try:
                    self.inits[uri] = self.http_get(uri, PLAYLIST_TIMEOUT_SECONDS)
                    break
                except Exception:
                    continue
            if len(self.inits) > 8:
                self.inits.pop(next(iter(self.inits)))
        return self.inits.get(uri)

    def _write_segment(self, segment: Segment) -> bool:
        # Fragmented MP4 (a few channels) becomes MPEG-TS before the muxer when
        # ffmpeg is there; without it (tests, old setups) it passes as it is.
        convert = bool(segment.map_uri and self.ffmpeg)
        if segment.map_uri and not convert:
            self.bridge_off = True
        if self.lower is not None:
            return self._write_scaled(segment)
        self._drain_encoder()
        self._boundary()
        init = b""
        if segment.map_uri:
            init = self._init_section(segment.map_uri)
            if init is None:
                return False
        if segment.map_uri and not convert and segment.map_uri != self.map_uri:
            self.map_uri = segment.map_uri
            # Every source uses the same initialization section; write it only when it differs.
            if init != self.map_bytes:
                self.map_bytes = init
                self.write(init)
        written = 0
        keep = not self.bridge_off
        started = self.clock()
        parts: list[bytes] = []
        first = 0.0

        whole = bool(segment.map_uri)

        def write(chunk: bytes) -> None:
            if keep or whole:
                parts.append(chunk)
            if not whole:
                self.write(chunk)

        for _ in range(SEGMENT_ATTEMPTS):
            if self.stopped.is_set():
                return False
            parts.clear()
            written, first, failed = self._fetch(segment.uri, self._segment_deadline(segment), write)
            if whole:
                # Fragmented MP4: a cut-off fragment stops the muxer for good (15.12.2026),
                # so a fragment goes out only complete.
                if failed:
                    written = 0
                elif parts and convert:
                    ts = _bridge_mod.remux_to_ts(self.ffmpeg, init + b"".join(parts))
                    parts[:] = [ts] if ts else []
                    if ts:
                        self.write(ts)
                    else:
                        written = 0
                elif parts:
                    self.write(b"".join(parts))
                if written or self.clock() - started > segment.duration:
                    break
                continue
            if written or not failed or self.clock() - started > segment.duration:
                break  # done, or part of it is out already (a retry would repeat it), or no time left
        if not written:
            # Like Streamlink: a segment that cannot be downloaded is skipped.
            self.log(f"segment {segment.num} of the stream not downloaded, skipped")
            self._cover_skip(segment)
            self._note_load(max(self.clock() - started, segment.duration), segment.duration)  # counts as slow
        else:
            seconds = self.clock() - started
            self._note_load(seconds, segment.duration, None, first)
            if keep and parts:
                self._content_written(b"".join(parts))
        self.written += written
        self.progress_at = self.clock()
        self.last_num = segment.num
        self.last_date = segment.date
        self.last_duration = segment.duration or self.last_duration
        return True

    # fixed output format: filler and lower variants (bridge.py) -----------------

    def _content_written(self, data: bytes, encoder: bool = False) -> None:
        """A content segment in the stream's format went out: remember picture and timestamps.

        From the encoder thread only the timestamps and the picture are kept;
        the rest changes the splicer's state and runs in the splicer thread
        (_content_followup, after the next segment or a drain).
        """
        if self.ts_info is None:
            self.ts_info = _bridge_mod.TsInfo()
        self.ts_info.scan(data)
        self.last_content = data
        if encoder:
            self.content_pending = True
            return
        self._content_followup()

    def _content_followup(self) -> None:
        self.content_pending = False
        self._prepare_card()
        if self.filling_since is not None:
            self.log(f"ad break over after {self.clock() - self.filling_since:.0f} s, the stream continues "
                     f"({self.filled:.0f} s showed the ad break card)")
            self.filling_since = None
            if self.rotation is not None and self.rotation.reason == "ad":
                self._drop_rotation()

    def _drop_rotation(self) -> None:
        for future in [*self.rotation.pending, *self.rotation.polls]:
            future.cancel()
        self.rotation = None
        self.ad_since = None
        self.ad_start = None

    def _get_bridge(self):
        if self.bridge_off or self.ts_info is None or self.ts_info.video_end is None:
            return None
        if self.bridge is None:
            fmt = _bridge_mod.variant_format(self.variant)
            if fmt is None:
                self.bridge_off = True
                return None
            factory = self.bridge_factory or (
                lambda f, info: _bridge_mod.Bridge(self.ffmpeg, f, info, cache_dir=self.data_dir))
            self.bridge = factory(fmt, self.ts_info)
        return self.bridge

    def _prepare_card(self) -> None:
        """Once per stream, after the first segment: the real picture size, then the ad break card."""
        bridge = self._get_bridge()
        if bridge is None or self.card_job is not None or self.last_content is None:
            return
        first = self.last_content

        def job() -> bool:
            if not getattr(bridge, "measured", True) and not bridge.measure(first):
                return False
            return bridge.prepare_card(self.login)

        try:
            self.card_job = self.executor.submit(job)
        except RuntimeError:
            pass

    @staticmethod
    def _remaining(playlist: Playlist, segment: Segment) -> float:
        """Seconds of ad left from this segment on: Twitch's stitched-ad ranges, else the ad segments listed."""
        if segment.date is not None:
            ends = [end for start, end in playlist.ad_ranges if start - 0.5 <= segment.date < end]
            if ends:
                return max(ends) - segment.date
        return sum(s.duration for s in playlist.segments if s.ad and s.num >= segment.num and not s.prefetch)

    def _fill(self, segment: Segment, remaining: float) -> bool:
        """Replace one ad segment with a piece of the ad break card; False if that is not possible."""
        self._drain_encoder()
        bridge = self._get_bridge()
        if bridge is None or self.filler_off:
            return False
        duration = segment.duration or self.last_duration
        if self.filling_since is None:
            if bridge.template is None:
                return False  # card not ready (or no fonts): the picture waits, like 1.4.4
            self.filling_since = self.clock()
            self.filled = 0.0
            waited = self.clock() - self.ad_since if self.ad_since else 0.0
            self.log(f"no ad-free source found in {waited:.0f} s: the stream shows the ad break card "
                     f"({remaining:.0f} s of ad) until the content continues")
        data = bridge.filler(self.ts_info.video_end, duration, remaining)
        self._boundary()
        if not data:
            self.filler_off = True
            self.log("ad in the stream: the ad break card did not work, the stream waits for the content")
            return False
        self.write(data)
        self.ts_info.video_end += duration
        self.filled += duration
        self._skip(segment)
        self.progress_at = self.clock()
        return True

    def _bridge_gap(self, segment: Segment) -> None:
        """Content missing before this segment (lost to a slow line): cover it with the card.

        A jump of more than 10 s in the timestamps makes ffmpeg's muxer correct
        audio and video separately, and they stayed apart (15.12.2026, after 26 s
        were lost); with the gap filled the timestamps stay continuous.
        """
        if self.last_date is None or segment.date is None or self.ts_info is None or self.ts_info.video_end is None:
            return
        if self.last_num is not None and segment.num - self.last_num <= 1:
            return  # no segment missing: the dates of neighbouring segments may jitter, the content does not
        gap = segment.date - (self.last_date + self.last_duration)
        if gap >= 1.0:
            self._drain_encoder()
        bridge = self._get_bridge()
        if gap < 1.0 or bridge is None or bridge.template is None or self.filler_off:
            return
        data = bridge.filler(self.ts_info.video_end, gap, gap)
        if data:
            self._boundary()
            self.write(data)
            self.ts_info.video_end += gap
            self.log(f"{gap:.0f} s of the stream could not be loaded, bridged with the card")

    def _cover_skip(self, segment: Segment) -> None:
        """A skipped segment's time is shown as the card, so the timestamps do not jump."""
        bridge = self._get_bridge()
        if bridge is None or bridge.template is None or self.filler_off or self.ts_info.video_end is None:
            return
        duration = segment.duration or self.last_duration
        data = bridge.filler(self.ts_info.video_end, duration, duration)
        if data:
            self._boundary()
            self.write(data)
            self.ts_info.video_end += duration

    def _may_fill(self) -> bool:
        """Fill an ad segment only when the search had its chance (see FILL_AFTER_SECONDS)."""
        if self.rotation is None or self.rotation.rounds >= 1:
            return True
        return self.ad_since is not None and self.clock() - self.ad_since >= FILL_AFTER_SECONDS

    def _play_url(self) -> str:
        return self.lower_url if self.lower is not None and self.lower_url else self.current.url

    def _segment_deadline(self, segment: Segment) -> float:
        """A download may take this long at most, retries included."""
        return max(4.0, 3 * (segment.duration or self.last_duration))

    def _fetch(self, url: str, deadline: float, write) -> tuple[int, float, bool]:
        """Download with a hard deadline: (bytes, seconds to the first byte, failed).

        Socket timeouts only limit each read; a throttled line can trickle one
        segment for half a minute (15.12.2026: 26 s under a 5 Mbit/s limit).
        The download runs in its own thread and is abandoned at the deadline;
        chunks that arrive later are dropped, never written after the next segment.
        """
        lock = threading.Lock()
        state = {"open": True, "bytes": 0, "first": None, "error": None}
        done = threading.Event()
        started = self.clock()

        def sink(chunk: bytes) -> None:
            with lock:
                if not state["open"]:
                    raise TimeoutError("abandoned")
                if state["first"] is None:
                    state["first"] = self.clock() - started
                state["bytes"] += len(chunk)
                write(chunk)

        def run() -> None:
            try:
                self.http_stream(url, deadline, sink)
            except Exception as exc:
                state["error"] = exc
            finally:
                done.set()

        threading.Thread(target=run, daemon=True).start()
        finished = done.wait(deadline)
        with lock:
            state["open"] = False
        return state["bytes"], state["first"] or 0.0, (not finished) or state["error"] is not None

    def _note_load(self, seconds: float, duration: float, total: float | None = None, first: float = 0.0) -> None:
        """One segment at the playing variant: download time, duration, download + encode, time to first byte."""
        self.loads = (self.loads + [(self.clock(), seconds, duration or 2.0,
                                     seconds if total is None else total, min(first, seconds))])[-60:]

    def _publish(self, line_slow: bool = False, can_up: bool = False) -> list:
        """Tell the other streams what this one plays; returns theirs."""
        if self.share is None or not self.variant:
            return []
        try:
            self.share.publish(self.lower or self.variant, self.variant, line_slow, can_up)
            return self.share.others()
        except Exception:
            return []

    def _bitrate(self, name: str) -> float:
        if not name:
            return 0.0
        try:
            try:
                from . import bandwidth
            except ImportError:
                import bandwidth
            return float(bandwidth.variant_bitrate_mbps(name.split()[0]))
        except Exception:
            return 3.0

    def _enter_lower(self, name: str, why: str, count: bool = True) -> None:
        url = (self.current.streams.get(name) or {}).get("url") if self.current else None
        if not url or self.scale_off or self._get_bridge() is None:
            return
        before = self.lower or self.variant
        if count:
            self._note_step(up=self._bitrate(name) > self._bitrate(before))
        self.phase += 1
        self.scale_failed = False
        self.lower_failures = 0
        self.lower, self.lower_url = name, url
        self.lower_since = self.changed_at = self.clock()
        self.loads = []
        self.log(f"stream at {before} {why}: continues at {name}, scaled to {self.variant} on the CPU")

    def _leave_lower(self, why: str, count: bool = False) -> None:
        """`count`: a step up because the line has room (only those count for the hysteresis)."""
        if self.lower is None:
            return
        spent = self.clock() - self.lower_since
        if count:
            self._note_step(up=True)
        self.phase += 1
        self.scale_failed = False
        self.log(f"stream back at {self.variant} copied 1:1 after {spent:.0f} s at {self.lower} ({why})")
        self.lower = self.lower_url = None
        self.lower_failures = 0
        self.changed_at = self.clock()
        self.loads = []

    def _note_step(self, up: bool) -> None:
        """Hysteresis for steps up (see UP_HOLD_SECONDS)."""
        now = self.clock()
        if up:
            self.last_up = now
        elif self.last_up is not None and now - self.last_up < UP_HOLD_SECONDS:
            self.up_fails = min(self.up_fails + 1, 3)
            self.up_wait = min(self.up_wait * 2, UP_WAIT_MAX_SECONDS)
            self.last_up = None
            self.last_fail = now

    def _adapt(self) -> None:
        """Follow the line: one variant down when downloads get slow, back up when there is room again.

        With several streams on the line they share it fairly (see SHARE_WAIT_SECONDS).
        """
        able = not (self.bridge_off or self.scale_off or self.current is None or not self.variant
                    or not self.current.streams)
        now = self.clock()
        recent = self.loads[-LINE_WINDOW:]
        slow = sum(1 for _, seconds, duration, total, _ in recent
                   if seconds > SLOW_LOAD * duration or total > SLOW_TOTAL * duration)
        line_slow = len(recent) >= LINE_WINDOW and \
            sum(1 for _, seconds, duration, _, _ in recent if seconds > SLOW_LOAD * duration) >= LINE_SLOW_COUNT
        is_slow = able and len(recent) >= LINE_WINDOW and slow >= LINE_SLOW_COUNT
        self.line_slow = able and line_slow
        others = self._publish(self.line_slow, able and self.lower is not None)
        if not able:
            return
        playing = self.lower or self.variant
        mine = self._bitrate(playing)
        own_pid = getattr(self.share, "pid", 0)
        known = [o for o in others if o.get("variant")]
        rates = [self._bitrate(str(o["variant"])) for o in known]

        def above(rate: float, other: dict) -> bool:
            # Equal bitrates: the stream with the lower process number gives way first.
            return rate > mine + 0.01 or (abs(rate - mine) <= 0.01 and int(other.get("pid") or 0) < own_pid)

        highest = not any(above(r, o) for r, o in zip(rates, known))
        if is_slow:
            self.slow_since = self.slow_since or now
        else:
            self.slow_since = None
        if now - self.changed_at < SETTLE_SECONDS:
            return
        others_slow = any(o.get("slow") for o in known)
        lower = _bridge_mod.lower_variants(self.current.streams, playing)
        if is_slow and lower and (highest or now - self.slow_since >= SHARE_WAIT_SECONDS):
            why = (f"loads too slowly ({slow} of the last {len(recent)} segments took over {SLOW_LOAD:.0%} "
                   f"of their time)")
            self._enter_lower(lower[0], why if highest or not others else why + ", the other streams did not make room")
            return
        # Making room again only after the last step could show its effect in the others' downloads.
        if (others_slow and not is_slow and lower and highest and any(r < mine - 0.01 for r in rates)
                and now - self.changed_at >= SETTLE_SECONDS + 2 * LINE_WINDOW):
            self._enter_lower(lower[0], "makes room for another stream on the line (it has the highest bitrate)",
                              count=False)
            return
        if self.last_up is not None and now - self.last_up >= UP_HOLD_SECONDS:
            self.up_wait, self.up_fails, self.last_up = UP_AFTER_SECONDS, 0, None  # the step up held
        if self.up_fails and self.last_fail is not None and now - self.last_fail >= 2 * UP_WAIT_MAX_SECONDS:
            self.up_fails, self.last_fail = self.up_fails - 1, now  # an old failure counts less and less
        if is_slow or others_slow or self.lower is None or now - self.changed_at < self.up_wait:
            return
        window = [l for l in self.loads if l[0] >= now - UP_AFTER_SECONDS]
        if len(window) < 5:
            return
        # Variants between the lower one and the stream's own, best first: one step up is the last.
        between = [n for n in _bridge_mod.lower_variants(self.current.streams, self.variant)
                   if self.lower in _bridge_mod.lower_variants(self.current.streams, n)]
        target = between[-1] if between else self.variant
        if known:
            if any(r < mine - 0.01 and o.get("can_up") for r, o in zip(rates, known)):
                return  # a stream with less that can still go up goes first
            capacity = self.share.capacity_mbps() if self.share is not None else 0.0
            if capacity > 0 and self._bitrate(target) * SHARE_MARGIN > capacity - sum(rates):
                return  # the next quality does not fit into what the other streams leave
        factor = self._bitrate(target) / max(0.1, self._bitrate(self.lower))
        # The waiting time before the first byte stays; only the transfer grows with the bitrate.
        need = UP_LOAD * UP_FAIL_FACTOR ** self.up_fails
        if sum(first + (seconds - first) * factor >= need * duration
               for _, seconds, duration, _, first in window) <= 1:
            if target == self.variant:
                self._leave_lower(f"the line has room again for {self.variant}", count=True)
            else:
                self._enter_lower(target, "has room again for more")

    def _write_scaled(self, segment: Segment) -> bool:
        """Download a segment of the lower variant; a worker scales it to the stream's format and writes it.

        Download and encode overlap: the next segment downloads while the
        previous one is encoded. One after the other, a slow line plus the
        encode added up to more than the segment's time (16.12.2026: 54 short
        stalls in 50 minutes at 360p/480p).
        """
        started = self.clock()
        if self.stopped.is_set():
            return False
        buffer = bytearray()
        count, first, failed = self._fetch(segment.uri, self._segment_deadline(segment), buffer.extend)
        data = bytes(buffer) if count and not failed else None
        if data and segment.map_uri:
            init = self._init_section(segment.map_uri)
            data = _bridge_mod.remux_to_ts(self.ffmpeg, init + data) if init and self.ffmpeg else None
        downloaded = self.clock() - started
        bridge = self._get_bridge()
        if data:
            self._note_load(downloaded, segment.duration, None, first)
        else:
            self._note_load(max(downloaded, segment.duration or self.last_duration), segment.duration)  # counts as slow
            self.lower_failures += 1
        if data and bridge is not None:
            self._encode_async(segment, data, bridge)
            if self.content_pending:
                self._content_followup()
        else:
            self._drain_encoder()
            self.log(f"segment {segment.num} of the stream not downloaded, skipped")
            self._cover_skip(segment)
        self.progress_at = self.clock()
        self.last_num = segment.num
        self.last_date = segment.date
        self.last_duration = segment.duration or self.last_duration
        if bridge is not None and bridge.too_slow():
            self._drain_encoder()
            self.scale_off = True
            self._leave_lower(f"the CPU needs {bridge.last_seconds:.1f} s for {segment.duration:.1f} s of video, "
                              f"scaling is off for this stream")
        elif self.scale_failed:
            self.scale_failed = False
            self._drain_encoder()
            self._leave_lower("scaling did not work")
        elif self.lower_failures >= 3:
            self._drain_encoder()
            self._leave_lower(f"{self.lower_failures} of its segments in a row did not load")
        return True

    def _encode_async(self, segment: Segment, data: bytes, bridge) -> None:
        """Queue one segment for the encoder thread (at most two wait; the download waits then)."""
        if self.encoder is None:
            self.encode_queue = queue.Queue(maxsize=2)
            self.encoder = threading.Thread(target=self._encoder_loop, daemon=True)
            self.encoder.start()
        while not self.stopped.is_set():
            try:
                self.encode_queue.put((segment, data, bridge, self.phase), timeout=0.5)
                return
            except queue.Full:
                continue

    def _encoder_loop(self) -> None:
        while not self.stopped.is_set():
            try:
                item = self.encode_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                segment, data, bridge, phase = item
                out = bridge.scale(data, segment.duration or self.last_duration, self._bitrate(self.variant))
                if out and not self.stopped.is_set():
                    self._boundary()
                    self.write(out)
                    self.written += len(out)
                    self._content_written(out, encoder=True)
                    if phase == self.phase:
                        self.lower_failures = 0
                elif not out and phase == self.phase:
                    self.log(f"segment {segment.num} could not be scaled to {self.variant}, skipped")
                    self.scale_failed = True
            except Exception as exc:  # never let the encoder thread die silently
                self.log(f"segment could not be scaled ({type(exc).__name__}), skipped")
                if item[3] == self.phase:
                    self.scale_failed = True
            finally:
                self.encode_queue.task_done()

    def _drain_encoder(self) -> None:
        """Wait until every queued segment is written: nothing else may go out in between."""
        if self.encoder is not None:
            # No time limit: each encode is limited itself (Bridge.scale), and nothing
            # else may be written while the encoder still writes.
            while self.encode_queue.unfinished_tasks and not self.stopped.is_set():
                time.sleep(0.02)
        if self.content_pending:
            self._content_followup()

    # main loop -----------------------------------------------------------------

    def run(self) -> int:
        """Play until the viewer leaves, the stream ends or the channel is offline."""
        try:
            result = self._run()
            self._drain_encoder()  # the last scaled segments still go out
            return result
        finally:
            self.stop_resolves()

    def stop_resolves(self) -> None:
        """End running Streamlink lookups, so the runner can exit at once."""
        self.executor.shutdown(wait=False, cancel_futures=True)
        if self.bridge is not None:
            self.bridge.close()  # also from the runner's main thread: no temp files left behind
        with self._lock:
            procs = list(self._procs)
        for proc in procs:
            try:
                proc.kill()
            except OSError:
                pass

    def _run(self) -> int:
        self._start_rotation("start")
        next_reload = 0.0
        while not self.stopped.is_set():
            accepted = self._rotation_step()
            if accepted is not None:
                self._accept(accepted)
            if self.rotation is not None and self.rotation.offline_rounds >= OFFLINE_ROUNDS:
                self.log("channel is offline, the stream ends")
                return 0 if self.written else 1
            if self.current is None:
                self.stopped.wait(0.05)
                continue
            now = self.clock()
            if now >= next_reload:
                self._reload_and_write()
                next_reload = now + max(0.5, min(2.0, (self.current.playlist.targetduration
                                                       if self.current.playlist else 2.0) / 2))
                if self._ended:
                    self.log("the stream has ended")
                    return 0
            self.stopped.wait(0.05)
        return 0

    _ended = False

    def _reload_and_write(self) -> None:
        try:
            playlist = self._load_playlist(self._play_url(), self.current.via)
            self.current.playlist = playlist
            self.current_ok = True
        except Exception:
            if self.lower is not None:
                self._leave_lower("its playlist did not load")
                return
            self.current_ok = False
            self._start_rotation("playlist")
            return
        # Keeps this stream counted while it writes nothing (ad card, search).
        self._publish(self.line_slow, self.lower is not None and not self.scale_off)
        pending = self._pending(playlist)
        hold: set = set()
        if self.last_num is not None and not playlist.endlist:
            regular = [s.num for s in self._usable(playlist) if not s.prefetch]
            hold = set(regular[-LOOKAHEAD_SEGMENTS:])
        if any(s.num not in hold for s in pending):
            self.progress_at = self.clock()
        rotation = self.rotation
        if rotation is not None and rotation.reason in ("playlist", "stall") and self._covers(playlist):
            # The current source works again before another one was found.
            self.rotation = None
            self.log(f"stream at {self.current.source.label} delivers again")
        upcoming_ad = self.jump_to is None and any(s.ad for s in pending)
        if upcoming_ad and self.rotation is None:
            first_ad = next(s for s in pending if s.ad)
            self.ad_start = first_ad.date
            # Ad segments ahead: look for an ad-free source while the
            # content before them is still being written.
            self.state.mark_ad(self.current.source.label)
            self.ad_since = self.clock()
            self.log(f"ad in the stream at {self.current.source.label}, looking for an ad-free source")
            self._start_rotation("ad")
        elif (upcoming_ad and self.rotation is not None and self.rotation.reason == "ad"
              and self.rotation.rounds >= 1 and self._content_after_ad(playlist) is not None):
            # A whole round found no ad-free source and the ad is over here:
            # continue right after it at the current source.
            self._accept(self.current)
            pending = self._pending(playlist)
        for segment in pending:
            if self.stopped.is_set() or segment.num in hold:
                break
            if self.jump_to is not None:
                if segment.ad:
                    if not self._fill(segment, self._remaining(playlist, segment)):
                        self._skip(segment)
                    continue
                if segment.num >= self.jump_to.num:
                    self.jump_to = None
            if segment.ad:
                # The picture must not stand still while the search runs: an ad
                # segment becomes a piece of the ad break card (the search may
                # still find an ad-free source for the following segments).
                if self._may_fill() and self._fill(segment, self._remaining(playlist, segment)):
                    continue
                break
            if self.rotation is not None and self.rotation.reason != "ad":
                break
            self._bridge_gap(segment)
            mode = self.lower
            if not self._write_segment(segment):
                if not self.stopped.is_set():
                    self._start_rotation("playlist")
                break
            self._adapt()
            if self.lower != mode:
                break  # the other variant's playlist comes with the next reload
            accepted = self._rotation_step()
            if accepted is not None:
                self._accept(accepted)
                break
        writable = [s for s in self._pending(playlist) if s.num not in hold]
        if (self.rotation is None and not self.stopped.is_set() and not writable
                and self.clock() - self.progress_at > self.stall_seconds):
            # The playlist answers but has had nothing new for too long.
            self.log(f"no new segments at {self.current.source.label}, looking for another source of the stream")
            self._start_rotation("stall")
        if playlist.endlist and not any(s.ad for s in pending) and not self._pending(playlist):
            self._ended = True

    def _skip(self, segment: Segment) -> None:
        self.last_num = segment.num
        self.last_date = segment.date
        self.last_duration = segment.duration or self.last_duration
