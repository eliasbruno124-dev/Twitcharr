"""The real world around the engine: Twitch, ffmpeg, files and the muxer.

Every job runs in a thread of its own and has a hard time limit. One that is late counts as failed, whatever its thread
still does; what it brings later is thrown away. So nothing can hold up the engine.
"""
from __future__ import annotations

import contextlib
import itertools
import json
import os
import re
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict

from . import bandwidth, play_hls, play_ts
from .play_hls import Playlist, Segment, Variant
from .play_http import Http, Progress
from .play_sources import Archive, Session, Temporary, Twitch
from .play_state import SENT, Job, Known, Source
from .play_ts import Picture, TsInfo, TsWriter
from .play_video import Encoder, Target

# A job may end by itself with a better reason than "took too long".
GRACE_SECONDS = 0.3
PLAYLIST_BYTES = 8_000_000  # the recording of a very long broadcast
MAX_INITS = 20  # every session and quality of an fMP4 stream has one
HEAD_BYTES = 16384  # the picture format is in the first packets of a segment
# A session that was not used for 5 minutes goes on without an ad, one of 10 minutes may begin with one (measured
# December 2026).
SESSION_SECONDS = 300.0
# A stream that had to start again because the line got slow starts with what it found out, not with a measurement.
RESTART_SECONDS = 60.0
SPEED_SECONDS = 86400.0
KNOWN_DIRNAME = "player"
SPEED_FILENAME = "scaling-speed.json"  # no channel can have this name
# How often a part of a long piece is handed on while it goes out at the speed of the stream.
PORTION_SECONDS = 0.25
# Time stamps of neighbouring key frames further apart than this: the streamer's encoder was started again in between.
JUMP_SECONDS = 30.0
# So many pieces waiting for the muxer mean that nobody takes the stream any more.
MAX_WAITING = 60


def safe_log(text: str) -> str:
    """Nothing in the log may tell an address, a token or a login."""
    text = re.sub(r"(?i)[a-z][a-z0-9+.-]{0,20}://[^\s\]\"')]+", "<URL>", text)
    text = re.sub(r"(?i)(authorization\s*[:=]\s*)(?:(?:oauth|bearer|basic)\s+)?[^\s,\]\"}]+", r"\1<redacted>", text)
    text = re.sub(r"(?i)(oauth:|bearer\s+|(?:token|password|authorization)[=: ]+)[^\s,\]\"}]+", r"\1<redacted>", text)
    return re.sub(r"\b[A-Za-z0-9_+/=-]{48,}\b", "<opaque>", text).rstrip()


def log(text: str) -> None:
    """One line for Dispatcharr's log. It shows those with the word "stream"."""
    print(f"Twitcharr: {safe_log(text)}", file=sys.stderr, flush=True)


class World:
    """What `play_engine.World` describes, for real."""

    def __init__(self, login: str, *, http: Http, twitch: Twitch, encoder: Encoder, output: Output, notes: Notes,
                 share: bandwidth.StreamShare | None = None,
                 measure: Callable[[], bandwidth.BandwidthResult] = bandwidth.measure_bandwidth_quick) -> None:
        self.login = login
        self.http, self.twitch, self.encoder = http, twitch, encoder
        self.output, self.notes, self.share = output, notes, share
        self.measure = measure
        self.now = time.monotonic
        self.log = log
        self.changed = threading.Condition()
        self.running: list[Job] = []
        self.news = False  # a job has ended since the engine looked last
        self.inits: dict[str, bytes] = {}  # start of an fMP4 stream

    # --- jobs ---------------------------------------------------------------------------------

    def start(self, kind: str, *args, limit: float, progress: Progress | None = None) -> Job:
        job = Job(kind, args, self.now(), limit, progress)
        with self.changed:
            self.running.append(job)
        try:
            threading.Thread(target=self._work, args=(job,), name=f"twitcharr-{kind}", daemon=True).start()
        except RuntimeError as exc:  # the system has no more threads
            self._end(job, None, exc)
        return job

    def _work(self, job: Job) -> None:
        try:
            self._end(job, getattr(self, f"_{job.kind}")(job, *job.args), None)
        except Exception as exc:
            self._end(job, None, exc)

    def _end(self, job: Job, result: object, error: Exception | None) -> None:
        with self.changed:
            if job not in self.running:
                return  # too late, or nobody wants it any more
            self.running.remove(job)
            job.result, job.error, job.finished = result, error, self.now()
            self.news = True
            self.changed.notify_all()

    def cancel(self, job: Job) -> None:
        with self.changed:
            if job in self.running:
                self.running.remove(job)
        if job.progress is not None:
            job.progress.cancelled = True

    def wait(self, seconds: float) -> None:
        """Sleep until a job has ended, `seconds` at most."""
        until = self.now() + seconds
        with self.changed:
            while not self.news:
                now = self.now()
                late = [job for job in self.running if now >= job.started + job.limit + GRACE_SECONDS]
                for job in late:
                    if job.progress is not None:
                        job.progress.cancelled = True
                    self._end(job, None, TimeoutError())
                if late or now >= until:
                    break
                self.changed.wait(min([until, *(job.started + job.limit + GRACE_SECONDS for job in self.running)])
                                  - now)
            self.news = False

    def write(self, data: bytes, info: TsInfo, start: float | None, end: float | None, over: float) -> None:
        self.output.put(data, info, start, end, over)

    # --- Twitch ---------------------------------------------------------------------------------

    def _session(self, job: Job, source: Source) -> Session:
        if source.streamlink:
            return self.twitch.open_with_streamlink(self.login, proxy=source.proxy, timeout=job.limit)
        return self.twitch.open(self.login, player_type=source.player_type, platform=source.platform, via=source.via,
                                timeout=job.limit)

    def _playlist(self, job: Job, session: Session, variant: Variant, via: str) -> Playlist:
        return self._read(variant.url, job.limit, via)

    def _read(self, url: str, limit: float, via: str = "") -> Playlist:
        body = self.http.get(url, timeout=limit, via=via, limit=PLAYLIST_BYTES)
        return play_hls.parse_playlist(body.decode("utf-8", "replace"), url)

    def _archive(self, job: Job) -> Archive:
        return self.twitch.archive(self.login, timeout=job.limit)

    def _index(self, job: Job, archive: Archive, variant: Variant) -> Playlist:
        return self._read(variant.url, job.limit)

    def _segment(self, job: Job, segment: Segment) -> tuple[bytes, TsInfo]:
        until = job.started + job.limit
        data = self.http.get(segment.url, timeout=job.limit, progress=job.progress)
        if segment.map_url:
            init = self.inits.get(segment.map_url)
            if init is None:
                init = self.inits[segment.map_url] = self.http.get(segment.map_url, timeout=until - self.now())
                for old in list(self.inits)[:-MAX_INITS]:
                    self.inits.pop(old, None)
            data = self.encoder.remux(init, data, limit=max(0.5, until - self.now()))
            if data is None:
                raise Temporary("this part of the stream cannot be repacked")
        return one_axis(data, play_ts.inspect(data))

    def _head(self, job: Job, segment: Segment) -> TsInfo:
        """What a segment looks like, from its first packets."""
        if segment.map_url:
            return self._segment(job, segment)[1]
        return play_ts.inspect(self.http.get(segment.url, timeout=job.limit, first=HEAD_BYTES))

    # --- pictures ---------------------------------------------------------------------------------

    def _scale(self, job: Job, data: bytes, info: TsInfo, target: Target, mbps: float, half: bool
               ) -> tuple[bytes, TsInfo]:
        done = self.encoder.scale(data, info, target, mbps=mbps, half_rate=half, limit=job.limit)
        self.notes.speed(self.encoder.speed)
        return self._made(job, done)

    def _describe(self, job: Job, data: bytes, info: TsInfo, target: Target) -> tuple[bytes, TsInfo]:
        return self._made(job, self.encoder.describe(data, info, target, limit=job.limit))

    def _still(self, job: Job, data: bytes, info: TsInfo, target: Target) -> bytes | None:
        return self.encoder.still(data, info, target, limit=job.limit)

    def _card(self, job: Job, target: Target, name: str, seconds: float, remaining: float | None, total: float | None,
              background: bytes | None) -> tuple[bytes, TsInfo]:
        return self._made(job, self.encoder.card(target, name=name, seconds=seconds, remaining=remaining, total=total,
                                                 background=background, limit=job.limit))

    def _made(self, job: Job, data: bytes | None) -> tuple[bytes, TsInfo]:
        if data is None:
            raise TimeoutError if self.now() >= job.started + job.limit else Temporary(self.encoder.trouble)
        return data, play_ts.inspect(data)

    # --- the line, files ----------------------------------------------------------------------------

    def _measure(self, job: Job) -> float:
        """What is free on the line right now. With what the other streams load it is also what the line carries."""
        try:
            result = self.measure()
        except RuntimeError as exc:
            raise Temporary(str(exc)) from None
        if self.share is not None:
            others = sum(other["rate"] for other in self.share.others())
            auto = bandwidth.read_auto_quality(self.share.data_dir)
            if auto is not None:
                with contextlib.suppress(OSError):  # full disk
                    bandwidth.write_auto_quality(self.share.data_dir, result.mbps + others,
                                                 safety_margin_pct=auto["safety_margin_pct"])
        self.log(f"{result.mbps:.0f} Mbit/s are free for this stream (measured in {result.seconds:.1f} s)")
        return result.mbps

    def _share(self, job: Job, variant: Variant, slow: bool, can_up: bool) -> tuple[list[dict], float]:
        if self.share is None:
            return [], 0.0
        self.share.publish(variant.name, variant.mbps, slow, can_up)
        return self.share.others(), self.share.capacity_mbps()

    def _remember(self, job: Job, session: Session, pictures: dict[str, Picture], mbps: float | None,
                  delay: float) -> None:
        self.notes.save(session, pictures, mbps, delay)


def one_axis(data: bytes, info: TsInfo) -> tuple[bytes, TsInfo]:
    """A part of the recording may contain a restart of the streamer's encoder, where the time stamps start again.

    Such a piece has no beginning and no end one could work with. The longer half of it does; the other one is lost.
    """
    keys = info.keyframes
    jumps = [n for n in range(1, len(keys)) if not 0 <= keys[n][1] - keys[n - 1][1] < JUMP_SECONDS]
    if not jumps:
        return data, info
    edges = [0, *jumps, len(keys)]
    first, last = max(itertools.pairwise(edges), key=lambda part: part[1] - part[0])
    half = data[keys[first][0] if first else 0:keys[last][0] if last < len(keys) else None]
    if first:
        half = data[:2 * play_ts.PACKET] + half  # Twitch writes the tables only once, at the very beginning
    return half, play_ts.inspect(half)


class Output:
    """Hands the pieces to the muxer one after the other, in a thread of its own because the muxer may be slow."""

    def __init__(self, write: Callable[[bytes], None]) -> None:
        self._write = write  # returns when the muxer has taken the bytes
        self._changed = threading.Condition()
        self._waiting: deque[tuple] = deque()
        self._made: list[bytes] = []
        self._writer = TsWriter(self._made.append)
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="twitcharr-output", daemon=True)
        self._thread.start()

    @property
    def stuck(self) -> bool:
        return len(self._waiting) > MAX_WAITING

    def put(self, data: bytes, info: TsInfo, start: float | None, end: float | None, over: float) -> None:
        """`start` and `end` cut the piece, `over`: its last seconds go out at the speed of the stream."""
        with self._changed:
            if not self.stuck:
                self._waiting.append((data, info, start, end, over))
            self._changed.notify_all()

    def close(self, limit: float) -> None:
        """No more pieces: write what is waiting, `limit` seconds at most."""
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        self._thread.join(limit)

    def _next(self, seconds: float | None = None) -> tuple | None:
        with self._changed:
            if not self._waiting and not self._closed:
                self._changed.wait(seconds)
            return self._waiting.popleft() if self._waiting else None

    def _run(self) -> None:
        try:
            while True:
                piece = self._next()
                while piece is not None:
                    piece = self._send(*piece)
                if self._closed and not self._waiting:
                    return
        except (OSError, ValueError):
            with self._changed:
                self._closed = True  # the muxer is gone; the process ends because of that

    def _send(self, data: bytes, info: TsInfo, start: float | None, end: float | None, over: float) -> tuple | None:
        """Write a piece. Returns the next one if that came while the rest of this one was still going out."""
        blob, seconds = self._output(data, info, start, end)
        at_once = len(blob)
        if 0.0 < over and seconds > 0.0:
            at_once = int(len(blob) * max(0.0, 1.0 - over / seconds)) // play_ts.PACKET * play_ts.PACKET
        self._write(blob[:at_once])
        begun, sent = time.monotonic(), at_once
        while sent < len(blob):
            piece = self._next(PORTION_SECONDS)
            if piece is not None or self._closed:
                self._write(blob[sent:])
                return piece
            share = min(1.0, (time.monotonic() - begun) / over)
            goal = at_once + int((len(blob) - at_once) * share) // play_ts.PACKET * play_ts.PACKET
            goal = len(blob) if share >= 1.0 else goal
            if goal > sent:
                self._write(blob[sent:goal])
                sent = goal
        return None

    def _output(self, data: bytes, info: TsInfo, start: float | None, end: float | None) -> tuple[bytes, float]:
        """The piece as it continues the output, and its length."""
        if start is not None or end is not None:
            data = play_ts.cut(data, info, start, end)
            info = play_ts.inspect(data)
        self._made.clear()
        if info.start is not None and info.end is not None:
            self._writer.put(data, info)
            return b"".join(self._made), info.end - info.start
        return b"", 0.0


class Notes:
    """What a stream leaves behind for the next one of the same channel, in <data directory>/player/<login>.json.

    The file holds the addresses of a session, so only its owner may read it.
    """

    def __init__(self, data_dir: str, login: str) -> None:
        self.folder = os.path.join(data_dir, KNOWN_DIRNAME) if data_dir else ""
        self.path = os.path.join(self.folder, f"{login}.json") if data_dir else ""
        self.lock = threading.Lock()
        self.speeds: dict[str, float] = {}

    def load(self) -> Known:
        stored = _read_json(self.path) or {}
        now = time.time()
        known = Known()
        try:
            age = now - float(stored["saved"])
            pictures = {name: _picture(value) for name, value in stored["pictures"].items()
                        if name != SENT or 0 <= age < SESSION_SECONDS}
            session = None
            if 0 <= age < SESSION_SECONDS:
                variants = [Variant(**value) for value in stored["variants"]]
                session = Session("the last stream", str(stored["login"]), variants, "", float(stored["opened"]))
            mbps = stored.get("mbps") if 0 <= age < RESTART_SECONDS else None
            known = Known(session if session and session.variants else None, pictures, float(mbps) if mbps else None,
                          float(stored.get("delay") or 0.0), stored.get("proxied") is True)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            pass  # written by another version
        return known

    def save(self, session: Session, pictures: dict[str, Picture], mbps: float | None, delay: float = 0.0) -> None:
        if not self.path:
            return
        self._write(self.path, {
            "version": 1, "saved": time.time(), "login": session.login, "opened": session.opened, "mbps": mbps,
            "variants": [asdict(variant) for variant in session.variants], "proxied": bool(session.via),
            "pictures": {name: asdict(picture) for name, picture in pictures.items()}, "delay": round(delay, 1),
        })

    def speed(self, speeds: dict[str, float]) -> None:
        """How long scaling takes on this machine, as a share of real time."""
        speeds = {name: round(share, 2) for name, share in speeds.items()}
        if self.folder and speeds != self.speeds:
            self.speeds = speeds
            path = os.path.join(self.folder, SPEED_FILENAME)
            self._write(path, {**self._speeds(), **{name: [share, time.time()] for name, share in speeds.items()}})

    def _speeds(self) -> dict[str, list]:
        stored = _read_json(os.path.join(self.folder, SPEED_FILENAME)) if self.folder else None
        now = time.time()
        return {name: value for name, value in (stored or {}).items()
                if isinstance(value, list) and len(value) == 2 and all(isinstance(x, int | float) for x in value)
                and 0 <= now - value[1] < SPEED_SECONDS}

    def known_speed(self, height: int) -> tuple[float | None, float | None]:
        """(full, half frame rate) for pictures of this height at 60 fps; 0 = for the largest one known."""
        speeds = self._speeds()
        sizes = sorted((int(match.group(2)), name) for name in speeds
                       if (match := re.fullmatch(r"(\d+)x(\d+)@(?:50|60)", name.split("/")[0])))
        names = [name.split("/")[0] for lines, name in sizes if not height or lines == height]
        if not names:
            return None, None
        full, half = speeds.get(names[-1]), speeds.get(f"{names[-1]}/2")
        return full[0] if full else None, half[0] if half else None

    def _write(self, path: str, content: dict) -> None:
        """Only the next start gets better by this: a full or read-only disk must not cost a finished piece."""
        with self.lock, contextlib.suppress(OSError):
            tmp = f"{path}.{os.getpid()}.tmp"
            os.makedirs(self.folder, exist_ok=True)
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
                json.dump(content, file)
            os.replace(tmp, path)


def _read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as file:
            stored = json.load(file)
    except (OSError, ValueError, RecursionError):
        return None
    return stored if isinstance(stored, dict) else None


def _picture(stored: dict) -> Picture:
    return Picture(**{**stored, "sar": tuple(int(x) for x in stored["sar"])})
