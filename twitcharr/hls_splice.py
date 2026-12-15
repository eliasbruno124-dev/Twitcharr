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
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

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


@dataclass
class Source:
    label: str  # proxy host or "embed"
    extra: list[str]  # Streamlink arguments that select this source


@dataclass
class Resolved:
    source: Source
    url: str | None = None
    variant: str = ""
    offline: bool = False
    message: str = ""
    seconds: float = 0.0
    playlist: Playlist | None = None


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
            return Playlist(segments, bool(m3u8.is_endlist), float(m3u8.targetduration or 2.0))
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
    return Playlist(segments, endlist, target)


# --- small helpers -----------------------------------------------------------

def safe_log(line: str) -> str:
    """No playlist addresses or tokens in Dispatcharr's log."""
    line = re.sub(r"https?://[^\s\]\"')]+", "<URL>", line)
    return re.sub(r"\b[A-Za-z0-9_+/=-]{48,}\b", "<opaque>", line).rstrip()


def _http_get(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _http_stream(url: str, timeout: float, write) -> int:
    """Download and pass on each chunk as it arrives, like Streamlink. Returns the byte count."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    total = 0
    with urllib.request.urlopen(request, timeout=timeout) as response:
        while True:
            chunk = response.read(65536)
            if not chunk:
                return total
            write(chunk)
            total += len(chunk)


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
            ads.get(item[1].label, 0.0),
            speeds.get(item[1].label, 3.0),
            item[0],
        ))
        return [source for _, source in indexed]


# --- the splicer -------------------------------------------------------------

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
                 on_variant=None):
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
        self.sources = [Source(proxy_label(p), [f"--twitch-proxy-playlist={p}"]) for p in proxies]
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
        result.message = ""
        if not result.url:
            return Resolved(source, message="no stream address", seconds=result.seconds)
        try:
            result.playlist = self._load_playlist(result.url)
        except Exception as exc:
            return Resolved(source, message=f"playlist not loaded ({type(exc).__name__})", seconds=result.seconds)
        return result

    def _load_playlist(self, url: str) -> Playlist:
        text = self.http_get(url, PLAYLIST_TIMEOUT_SECONDS).decode("utf-8", errors="replace")
        return parse_playlist(text, url, self.parser)

    # positions -----------------------------------------------------------------

    def _usable(self, playlist: Playlist) -> list[Segment]:
        return [s for s in playlist.segments if self.low_latency or not s.prefetch]

    def _is_after_last(self, segment: Segment) -> bool:
        if self.last_num is None:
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
                   and (current is None or s.label != current.label)]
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
                    rotation.polls[self.executor.submit(self._load_playlist, session.url)] = label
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
        if result.variant and result.variant != self.variant:
            self.variant = result.variant
            if self.on_variant:
                self.on_variant(result.variant)
        self.rotation = None
        if before is None:
            self.log(f"stream from {result.source.label}, quality {self.variant or 'unknown'}")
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

    def _write_segment(self, segment: Segment) -> bool:
        if segment.map_uri and segment.map_uri != self.map_uri:
            data = None
            for _ in range(SEGMENT_ATTEMPTS):
                try:
                    data = self.http_get(segment.map_uri, PLAYLIST_TIMEOUT_SECONDS)
                    break
                except Exception:
                    continue
            if data is None:
                return False
            self.map_uri = segment.map_uri
            # Every source uses the same initialization section; write it only when it differs.
            if data != self.map_bytes:
                self.map_bytes = data
                self.write(data)
        written = 0
        for _ in range(SEGMENT_ATTEMPTS):
            if self.stopped.is_set():
                return False
            counted = [0]

            def write(chunk: bytes) -> None:
                counted[0] += len(chunk)
                self.write(chunk)

            try:
                written = self.http_stream(segment.uri, max(6.0, segment.duration * 3), write)
                break
            except Exception:
                written = counted[0]
                if written:
                    break  # part of it is out already: a retry would repeat that part
        if not written:
            # Like Streamlink: a segment that cannot be downloaded is skipped.
            self.log(f"segment {segment.num} of the stream not downloaded, skipped")
        self.written += written
        self.progress_at = self.clock()
        self.last_num = segment.num
        self.last_date = segment.date
        self.last_duration = segment.duration or self.last_duration
        return True

    # main loop -----------------------------------------------------------------

    def run(self) -> int:
        """Play until the viewer leaves, the stream ends or the channel is offline."""
        try:
            return self._run()
        finally:
            self.stop_resolves()

    def stop_resolves(self) -> None:
        """End running Streamlink lookups, so the runner can exit at once."""
        self.executor.shutdown(wait=False, cancel_futures=True)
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
            playlist = self._load_playlist(self.current.url)
            self.current.playlist = playlist
            self.current_ok = True
        except Exception:
            self.current_ok = False
            self._start_rotation("playlist")
            return
        pending = self._pending(playlist)
        if pending:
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
            if self.stopped.is_set():
                break
            if self.jump_to is not None:
                if segment.ad:
                    self._skip(segment)
                    continue
                if segment.num >= self.jump_to.num:
                    self.jump_to = None
            if segment.ad:
                break
            if self.rotation is not None and self.rotation.reason != "ad":
                break
            if not self._write_segment(segment):
                if not self.stopped.is_set():
                    self._start_rotation("playlist")
                break
            accepted = self._rotation_step()
            if accepted is not None:
                self._accept(accepted)
                break
        if (self.rotation is None and not self.stopped.is_set() and not self._pending(playlist)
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
