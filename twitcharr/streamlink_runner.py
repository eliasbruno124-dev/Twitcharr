"""Play a channel for Dispatcharr: MPEG-TS without ads on stdout.

    python3 streamlink_runner.py --config <data directory>/twitcharr.streamlinkrc <address> <quality chain>

Twitch channels are played by the engine (play_*.py), which loads the segments itself. Everything else (a recording,
another site) goes through Streamlink as it is. The file keeps its name because the StreamProfiles of existing
installations call it.

Dispatcharr expects the first bytes within 8 s and takes a stream without bytes for 10 s as dead. It ends a stream by
killing the whole process group, so nothing here relies on a clean end: what a killed stream leaves behind is removed
by the next one.
"""
from __future__ import annotations

import contextlib
import ctypes
import importlib
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
from collections.abc import Callable
from urllib.parse import urlsplit

INSPECTION_OPTIONS = frozenset({
    "--help", "-h", "--version", "--plugins", "--json", "-j",
    "--stream-url", "--can-handle-url", "--can-handle-url-no-redirect",
})
EXIT_READER_GONE = 141  # 128 + SIGPIPE, as if ffmpeg had written to a closed pipe
PACKET = 188
# PID 0x1FFF: every reader of MPEG-TS throws these packets away unseen.
NULL_PACKET = b"\x47\x1f\xff\x10" + b"\xff" * (PACKET - 4)
# Until the first picture a few null packets a second show that the stream is being opened. They are too few to count
# as data: viewers still start with the first real picture.
OPENING_AFTER, OPENING_PACKETS, OPENING_MAX = 1.0, 7, 90.0
# A running stream without data (Twitch or the line is down) is bridged with more of them: Dispatcharr passes data on
# in blocks of about 256 KB, and a viewer who gets nothing at all gives up. Some channels have segments of 4 s, so
# that long is no silence yet.
SILENT_AFTER, SILENT_PACKETS, SILENT_MAX = 6.0, 700, 300.0
FILL_EVERY = 1.0
FINISH_SECONDS = 5.0  # for the muxer to hand on the last pictures
HANG_SECONDS = 20.0  # a muxer that takes nothing for so long will not go on
LEFTOVER_SECONDS = 3600.0
KNOWN_DAYS = 30
NOT_CHANNELS = frozenset({"videos", "directory", "settings", "search", "downloads", "p", "team", "embed"})


def _player(name: str) -> types.ModuleType:
    """A file of the player. They form a package of their own, so plugin.py (and with it Django) is never loaded."""
    package = "twitcharr_player"
    if package not in sys.modules:
        module = types.ModuleType(package)
        module.__path__ = [os.path.dirname(os.path.abspath(__file__))]
        sys.modules[package] = module
    return importlib.import_module(f"{package}.{name}")


# --- muxer and output ------------------------------------------------------------------------------

def mux_command(ffmpeg: str) -> list[str]:
    """ffmpeg repeats the program tables all the time, so that readers can join the running stream anywhere."""
    return [
        ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats",
        "-fflags", "+discardcorrupt+genpts", "-probesize", "5M",
        "-analyzeduration", "1000000", "-i", "pipe:0",
        "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
        "-c:v", "copy", "-c:a", "copy",
        "-flush_packets", "1",
        "-mpegts_flags", "+pat_pmt_at_frames+resend_headers+initial_discontinuity",
        "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1",
    ]


def _write_all(fd: int, data: bytes) -> None:
    # Not through sys.stdout: a blocked thread would hold its lock while the interpreter ends.
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


class Pump(threading.Thread):
    """Copies the muxer's output to stdout and bridges silent times with null packets."""

    def __init__(self, source: int, target: int, alive: Callable[[], bool], clock=time.monotonic) -> None:
        super().__init__(name="twitcharr-pump", daemon=True)
        self.source, self.target, self.alive, self.clock = source, target, alive, clock
        self.reader_gone = threading.Event()
        self.started_at: float | None = None  # first real data
        self.last = clock()  # when the reader took the latest of it
        self.blocked = False  # the reader does not take what it is given

    def _hand_on(self, data: bytes) -> None:
        self.blocked = True
        _write_all(self.target, data)
        self.blocked = False

    def run(self) -> None:
        filled, rest = 0.0, b""
        try:
            while True:
                if select.select([self.source], [], [], 0.25)[0]:
                    chunk = os.read(self.source, 65536)
                    if not chunk:
                        return
                    rest += chunk
                    whole = len(rest) // PACKET * PACKET  # null packets may only go between two packets
                    self._hand_on(rest[:whole])
                    rest = rest[whole:]
                    self.last = self.clock()
                    self.started_at = self.started_at or self.last
                    continue
                now = self.clock()
                if now - filled < FILL_EVERY or not self.alive():
                    continue
                running = self.started_at is not None
                after, packets, longest = (SILENT_AFTER, SILENT_PACKETS, SILENT_MAX) if running else (
                    OPENING_AFTER, OPENING_PACKETS, OPENING_MAX)
                if after <= now - self.last <= longest:
                    self._hand_on(NULL_PACKET * packets)
                    filled = now
        except (OSError, ValueError):
            self.reader_gone.set()


class Pipeline:
    """The muxer with everything behind it, and the reasons to end."""

    def __init__(self, ffmpeg: str, alive: Callable[[], bool]) -> None:
        self.signal = 0
        self.asked = threading.Event()  # to end
        self.handlers = {number: signal.signal(number, self._on_signal) for number in (signal.SIGTERM, signal.SIGINT)}
        # Its children stay in the process group that Dispatcharr kills.
        self.muxer = subprocess.Popen(mux_command(ffmpeg), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, bufsize=0)
        threading.Thread(target=relay_errors, args=(self.muxer.stderr, "mux"), daemon=True).start()
        self.fed = False
        self.feeding: float | None = None  # since when the muxer is being given data
        self.pump = Pump(self.muxer.stdout.fileno(), sys.stdout.fileno(), alive)
        self.pump.start()

    def _on_signal(self, number: int, _frame: object) -> None:
        self.signal = number
        self.asked.set()

    def write(self, data: bytes) -> None:
        """Into the muxer. Waits until it has taken the data."""
        self.fed, self.feeding = True, time.monotonic()
        _write_all(self.muxer.stdin.fileno(), data)
        self.feeding = None

    @property
    def muxer_hangs(self) -> bool:
        """It takes nothing more, and that is not because the reader has stopped reading."""
        since = self.feeding
        return since is not None and not self.pump.blocked and (
            time.monotonic() - max(since, self.pump.last) > HANG_SECONDS)

    def supervise(self, playing: Callable[[], bool], stuck: Callable[[], bool] = lambda: False) -> int | None:
        """Wait for the end. None = everything was played, else the exit code."""
        while playing():
            self.asked.wait(0.1)
            if self.signal:
                return 128 + self.signal
            if self.pump.reader_gone.is_set():
                return EXIT_READER_GONE
            code, why = self.muxer.poll(), ""
            if code is not None:
                why = f"its ffmpeg has ended (code {code})"
            elif self.muxer_hangs:
                why = "its ffmpeg does not go on"
            elif stuck():
                why = "nobody takes it any more"
            if why:
                print(f"Twitcharr: the stream ends because {why}", file=sys.stderr, flush=True)
                return code if code and code > 0 else 1
        if not self.fed:
            return None  # an empty input would only make the muxer complain
        self._close_input()
        until = time.monotonic() + FINISH_SECONDS
        while self.pump.is_alive() and time.monotonic() < until and not self.signal:
            self.pump.join(0.1)
        if self.signal:
            return 128 + self.signal
        return EXIT_READER_GONE if self.pump.reader_gone.is_set() else None

    def _close_input(self) -> None:
        try:
            self.muxer.stdin.close()
        except OSError:
            pass

    def close(self) -> None:
        # The muxer first: while it hangs on a reader that does not read, closing its input would hang as well.
        end_process(self.muxer)
        self._close_input()
        for number, handler in self.handlers.items():
            signal.signal(number, handler)


def end_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.kill()
    try:
        process.wait(2)
    except subprocess.TimeoutExpired:
        pass


def relay_errors(pipe, label: str) -> None:
    """Warnings and errors of a program go to the log, without addresses and tokens."""
    safe_log = _player("play_world").safe_log
    try:
        while line := pipe.readline(8192):
            text = safe_log(line.decode("utf-8", errors="replace"))
            if text and not re.search(r"\]\[(?:info|debug|trace|all)\]", text):
                print(f"[Twitcharr {label}] {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


# --- what to play ------------------------------------------------------------------------------------

def config_path(arguments: list[str]) -> str:
    path = ""
    for number, argument in enumerate(arguments):
        if argument == "--config" and number + 1 < len(arguments):
            path = arguments[number + 1]
        elif argument.startswith("--config="):
            path = argument.split("=", 1)[1]
    return path


def channel_login(arguments: list[str]) -> str:
    """The channel an address leads to, "" when it is something else than a live channel at Twitch."""
    for argument in arguments:
        address = argument if "://" in argument else f"https://{argument}"
        try:
            parts = urlsplit(address)
        except ValueError:
            continue
        name = parts.path.strip("/").lower()
        if (parts.hostname or "") in ("twitch.tv", "www.twitch.tv", "m.twitch.tv", "go.twitch.tv") \
                and re.fullmatch(r"[a-z0-9_]+", name) and name not in NOT_CHANNELS:
            return name
    return ""


def play_channel(login: str, chain: str, *, config: str, ffmpeg: str, streamlink: str) -> int:
    bandwidth, engine, world = _player("bandwidth"), _player("play_engine"), _player("play_world")
    quality, sources = _player("play_quality"), _player("play_sources")
    data_dir = os.path.dirname(config)
    share = None
    if data_dir:
        # Before the measurement: a stream that starts at the same moment sees this one.
        share = bandwidth.StreamShare(data_dir, os.getpid(), login)
        try:
            bandwidth.register_running(data_dir, os.getpid(), login)
        except OSError:
            share = None
    result: list[int] = []
    player = threading.Thread(target=lambda: result.append(play()), name="twitcharr-engine", daemon=True)
    pipeline = Pipeline(ffmpeg, player.is_alive)
    http = _player("play_http").Http()
    twitch = sources.Twitch(http, streamlink=streamlink, config_path=config, login=login)
    output = world.Output(pipeline.write)

    def play() -> int:
        notes = world.Notes(data_dir, login)
        settings = sources.player_settings(data_dir, config)
        auto = bandwidth.read_auto_quality(data_dir) if data_dir else None
        limit = "best" if auto else chain
        usual = bandwidth.usual_mbps(data_dir) if auto else None
        if usual and share is not None:
            usual /= len(share.others()) + 1  # they share the line evenly
        options = engine.Options(
            login=login, chain=limit, auto=auto is not None, usual_mbps=usual, edge=settings["live_edge"],
            margin=1 + auto["safety_margin_pct"] / 100 if auto else quality.MARGIN,
            adblock=settings["adblock"], proxies=settings["http_proxies"], public_proxies=settings["public_proxies"],
            playlist_proxies=settings["playlist_proxies"], behind=settings["behind"], known=notes.load(),
            types=_player("player_types").read(data_dir), pid=os.getpid(),
            cpu=quality.Cpu.remembered(*notes.known_speed(quality.cap_from_chain(limit).lines), time.monotonic()))
        encoder = _player("play_video").Encoder(ffmpeg)
        try:
            code = engine.Engine(world.World(login, http=http, twitch=twitch, encoder=encoder, output=output,
                                             notes=notes, share=share), options).run()
        except Exception as exc:
            world.log(f"the stream ends because of a fault in the player ({type(exc).__name__}: {exc})")
            code = 1
        output.close(FINISH_SECONDS)
        return code

    try:
        player.start()
        code = pipeline.supervise(player.is_alive, lambda: output.stuck)
        return code if code is not None else (result or [1])[0]
    finally:
        pipeline.close()
        twitch.close()
        http.close()
        if data_dir:
            bandwidth.unregister_running(data_dir, os.getpid())


def play_other(arguments: list[str], *, config: str, ffmpeg: str, streamlink: str) -> int:
    """Streamlink into the muxer. With automatic quality the line is measured first."""
    bandwidth, world = _player("bandwidth"), _player("play_world")
    auto = bandwidth.read_auto_quality(os.path.dirname(config)) if config else None
    source: list[subprocess.Popen] = []
    pipeline = Pipeline(ffmpeg, lambda: not source or source[0].poll() is None)
    try:
        if auto and len(arguments) > 1 and "://" not in arguments[-1] and not arguments[-1].startswith("-"):
            try:
                mbps = bandwidth.measure_bandwidth_quick().mbps
            except RuntimeError:
                mbps = bandwidth.usual_mbps(os.path.dirname(config)) or 0.0
            arguments = [*arguments[:-1], bandwidth.quality_chain_for_bandwidth(
                mbps, safety_margin_pct=auto["safety_margin_pct"])]
        source.append(subprocess.Popen([streamlink, *arguments], stdin=subprocess.DEVNULL,
                                       stdout=pipeline.muxer.stdin, stderr=subprocess.PIPE))
        pipeline.fed = True
        threading.Thread(target=relay_errors, args=(source[0].stderr, "source"), daemon=True).start()
        world.log("this stream is no Twitch channel, Streamlink plays it")
        code = pipeline.supervise(lambda: source[0].poll() is None)
        if code is None and source[0].returncode:
            code = source[0].returncode if source[0].returncode > 0 else 128 - source[0].returncode
        return code or 0
    finally:
        for process in source:
            end_process(process)
        pipeline.close()


def return_memory() -> None:
    """Segments and parts of a recording take 2 to 10 MB. Without this the C library keeps that memory after use: up to
    150 MB for each stream instead of 50."""
    with contextlib.suppress(OSError, AttributeError):  # another C library
        mallopt = ctypes.CDLL(None).mallopt
        mallopt(-3, 128 * 1024)  # M_MMAP_THRESHOLD: larger pieces go back to the system at once
        mallopt(-8, 2)  # M_ARENA_MAX: not one heap for each thread


def clean_up(data_dir: str) -> None:
    """Remove what killed streams and older versions left behind."""
    now = time.time()

    def old(path: str, seconds: float = LEFTOVER_SECONDS) -> bool:
        try:
            return now - os.stat(path).st_mtime > seconds
        except OSError:
            return False

    def entries(folder: str) -> list[str]:
        try:
            return [os.path.join(folder, name) for name in os.listdir(folder)]
        except OSError:
            return []

    # Up to 1.4.5: a folder per scaled stream in /tmp, and the pieces of the card in the data directory.
    folders = [path for path in entries(tempfile.gettempdir()) if os.path.basename(path).startswith("twitcharr-bridge-")]
    folders += [os.path.join(data_dir, "cards")] if data_dir else []
    for path in folders:
        if os.path.isdir(path) and not os.path.islink(path) and old(path):
            shutil.rmtree(path, ignore_errors=True)
    for folder in ("", "running", "player") if data_dir else ():
        for path in entries(os.path.join(data_dir, folder)):
            if path.endswith(".tmp") and old(path) or folder == "player" and old(path, KNOWN_DAYS * 86400):
                try:
                    os.remove(path)
                except OSError:
                    pass


def run(arguments: list[str], *, streamlink: str | None = None, ffmpeg: str | None = None) -> int:
    streamlink = streamlink or shutil.which("streamlink") or ""
    ffmpeg = ffmpeg or shutil.which("ffmpeg") or ""
    if any(argument.split("=", 1)[0] in INSPECTION_OPTIONS for argument in arguments) and streamlink:
        # Questions about an address are Streamlink's business.
        os.execv(streamlink, [streamlink, *arguments])
    login = channel_login(arguments[-2:])
    if not ffmpeg or not (streamlink or login):
        print(f"Twitcharr requires {'streamlink and ' if not login else ''}ffmpeg.", file=sys.stderr)
        return 127
    return_memory()
    config = config_path(arguments)
    threading.Thread(target=clean_up, args=(os.path.dirname(config),), daemon=True).start()
    try:
        if login:
            return play_channel(login, arguments[-1], config=config, ffmpeg=ffmpeg, streamlink=streamlink)
        return play_other(arguments, config=config, ffmpeg=ffmpeg, streamlink=streamlink)
    except OSError as exc:
        print(f"Twitcharr could not start the stream ({type(exc).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    code = run(sys.argv[1:])
    sys.stderr.flush()
    os._exit(code)  # threads may still wait for an answer that nobody needs any more
