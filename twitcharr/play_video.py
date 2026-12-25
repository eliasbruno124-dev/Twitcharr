"""The player's ffmpeg jobs: repack fMP4, scale a segment to the stream's format or write that into it, draw the ad break card.

Normally every segment is copied 1:1. Hardware transcoding in Emby and Jellyfin
aborts when the picture format changes on the way ("Error reinitializing
filters", measured December 2026), and that includes a missing aspect ratio or
colour description. So everything encoded here carries exactly the format of
the running stream: the encoder writes none of these fields, the bitstream
filter h264_metadata then sets those the stream has, and the result is checked
before it is handed out.

Every job is one short ffmpeg run on the CPU, fed and read through pipes,
with a hard time limit. A job that fails returns None.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import time
from array import array
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache

from . import play_ts
from .play_quality import FAILED_SHARE
from .play_ts import Picture, TsInfo

# Polite towards the rest of the server, but a scaled segment or a card is
# needed within two seconds: more than 5 would starve it on a busy machine.
NICE = 5
# Dispatcharr passes a stream on in blocks of 256 KB and waits up to 6 s for a
# full one (0.35). A card of a few KB would leave the players without data.
BYTES_PER_SECOND = 135_000
# Pieces are encoded with their time stamps moved here, away from the 33-bit overflow.
BASE = 100.0
# The audio of a segment ends up to 0.1 s before its pictures (it is cut by decoding time).
# Silence starts this much early to close the gap; TsWriter leaves out what is too much.
EARLY = 0.2

BACKGROUND = (0x18, 0x18, 0x1B)  # Twitch's dark theme
VIOLET = "0xbf94ff"
BAR = "0x9147ff"
SPEED_SEGMENTS = 15  # so many of them tell how fast this machine scales
STILL_SIDE = 192  # longer side of the background picture that is kept during a break
FONT_FOLDERS = ("/usr/share/fonts", "/usr/local/share/fonts", "~/.fonts", "~/.local/share/fonts")
LAYOUTS = {1: "mono", 2: "stereo", 3: "3.0", 4: "4.0", 5: "5.0", 6: "5.1", 8: "7.1"}
# Matrix names of the scale filter; bt470bg and smpte170m have the coefficients of BT.601.
SCALE_MATRIX = {"bt709": "bt709", "fcc": "fcc", "bt470bg": "bt601", "smpte170m": "bt601", "smpte240m": "smpte240m",
                "bt2020nc": "bt2020", "bt2020c": "bt2020"}
CODES = [{name: code for code, name in table.items()} for table in
         (play_ts.PRIMARIES, play_ts.TRANSFERS, play_ts.MATRICES)]


@dataclass(frozen=True)
class Target:
    """The format of the running stream."""

    picture: Picture
    fps: Fraction
    audio_rate: int
    channels: int  # 0 = no audio

    @property
    def usable(self) -> bool:
        return bool(self.picture and self.picture.width and self.picture.height and self.fps)


@lru_cache(maxsize=4)
def _font(name: str) -> str:
    for folder in FONT_FOLDERS:
        for path, _, files in os.walk(os.path.expanduser(folder)):
            if name in files:
                return os.path.join(path, name)
    return ""


def _quoted(text: str) -> str:
    """A filter option's value: escaped once for the option, once for the filter graph."""
    text = re.sub(r"([\\':])", r"\\\1", text)
    return re.sub(r"([\\'\[\],;])", r"\\\1", text)


def _shown_name(name: str) -> str:
    """A channel name DejaVu can draw, or "" (it has no Chinese, Japanese or Korean characters)."""
    name = " ".join("".join(c if c.isprintable() else " " for c in name).split())
    return name[:30] if all(ord(c) < 0x0700 or 0x1E00 <= ord(c) < 0x2E00 for c in name) else ""


def _countdown(left: float) -> str:
    seconds = math.ceil(left - 0.001)
    return f"back in {seconds // 60}:{seconds % 60:02d}" if seconds > 0 else "back soon"


def _matrix(picture: Picture) -> str:
    """The matrix for conversions; without a description players go by the size."""
    return SCALE_MATRIX.get(picture.matrix, "bt709" if max(picture.width, picture.height) >= 1280 else "bt601")


def _wide(picture: Picture) -> int:
    """Width in square pixels."""
    return round(picture.width * picture.sar[0] / picture.sar[1]) if picture.sar[0] else picture.width


def _still_size(picture: Picture) -> tuple[int, int]:
    wide, high = _wide(picture), picture.height
    return tuple(max(16, round(side * STILL_SIDE / max(wide, high))) for side in (wide, high))


class Encoder:
    """Runs the jobs. `speed` tells how long scaling takes, as a share of real time."""

    def __init__(self, ffmpeg: str, *, run=subprocess.run, clock=time.monotonic):
        self.ffmpeg = ffmpeg
        self.speed: dict[str, float] = {}
        self._shares: dict[str, deque[float]] = {}
        self.trouble = "unusable input"  # why a job failed last
        self._start = run
        self._clock = clock
        # Not preexec_fn: it can hang between fork and exec in a process with threads.
        nice = shutil.which("nice")
        self._command = [*([nice, "-n", str(NICE)] if nice else []), ffmpeg, "-hide_banner", "-loglevel", "error",
                         "-nostdin"]

    def _run(self, arguments: list[str], data: bytes | None, limit: float) -> bytes | None:
        source = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
        try:
            done = self._start([*self._command, *arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=max(0.1, limit), **source)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.trouble = f"ffmpeg: {type(exc).__name__}"
            return None
        if done.returncode == 0 and done.stdout:
            return done.stdout
        lines = (done.stderr or b"").decode("utf-8", "replace").split("\n")
        said = next((line.strip()[-160:] for line in lines if line.strip()), f"code {done.returncode}")
        self.trouble = f"ffmpeg: {said}"
        return None

    # -- fMP4 ---------------------------------------------------------------

    def remux(self, init: bytes, fragment: bytes, *, limit: float) -> bytes | None:
        """An fMP4 segment as MPEG-TS, with the time stamps it has.

        Some channels come as fMP4 (all their qualities, with the same times
        as each other). As MPEG-TS they are handled like the others.
        """
        audio = b"soun" in init
        tracks = [*(["-map", "0:a:0"] if audio else []), "-map", "0:v:0", *_pids(audio)]
        out = self._run(["-copyts", "-i", "pipe:0", *tracks, "-c", "copy", *_TS], init + fragment, limit)
        return out if out and play_ts.inspect(out).start is not None else None

    # -- encoding -----------------------------------------------------------

    def _finished(self, out: bytes | None, target: Target, seconds: float) -> tuple[bytes, TsInfo] | None:
        """Only what really carries the stream's format may go on; small pieces are filled up."""
        info = play_ts.inspect(out) if out else None
        if not info:
            return None
        if not info.frames or not info.keyframes or info.picture != target.picture:
            self.trouble = "the result does not fit the stream"
            return None
        return play_ts.fill(out, info, int(seconds * BYTES_PER_SECOND)), info

    def scale(self, data: bytes, info: TsInfo, target: Target, *, mbps: float, half_rate: bool = False,
              limit: float) -> bytes | None:
        """A segment of another quality or format in the stream's format, at the same time stamps.

        Every picture of the segment stays where it is: 30 pictures per second
        are not doubled to 60. `half_rate` leaves out every second one when
        there are more than half as many as the stream has.
        """
        if info.start is None or info.end is None or not info.frames or not target.usable:
            return None
        picture, seconds = target.picture, max(0.1, info.end - info.start)
        steps = max(1, round(float((info.fps or target.fps) * 2 / target.fps))) if half_rate else 1
        filters = [f"select='not(mod(n,{steps}))'"] if steps > 1 else []
        filters += [_fit(info.picture, picture), *_neutral()]
        audio, tracks = self._audio_for(info, target)
        rate = max(500, round(mbps * 1000))
        fps = float(info.fps or target.fps) / steps
        # The recording hands over to the live stream at a key frame, so they stay where they were as well.
        keys = ",".join(f"{BASE + key - info.start - 0.01:.3f}" for _, key in info.keyframes[1:])
        arguments = [
            *_READ, *tracks, "-vf", ",".join(filters), "-fps_mode", "passthrough", "-enc_time_base", "1:90000",
            *_x264(target, round(fps * 2)), *(["-force_key_frames", keys] if keys else []),
            "-crf", "21", "-maxrate", f"{rate}k", "-bufsize", f"{rate // 2}k",
            *audio, *_TS]
        away = BASE - info.start
        started = self._clock()
        out = self._run(arguments, play_ts.shift(data, info, away), limit)
        took = self._clock() - started
        finished = self._finished(out, target, seconds)
        self._remember(target, half_rate, took / seconds if finished or took >= limit else None)
        return play_ts.shift(*finished, -away) if finished else None

    def describe(self, data: bytes, info: TsInfo, target: Target, *, limit: float) -> bytes | None:
        """A segment that only says less about its pictures than the stream does: copied, with the rest written into it."""
        if info.start is None or info.end is None or not info.frames:
            return None
        away = BASE - info.start
        audio, tracks = self._audio_for(info, target)
        out = self._run([*_READ, *tracks, "-c:v", "copy", *_names(target.picture), *audio, *_TS],
                        play_ts.shift(data, info, away), limit)
        finished = self._finished(out, target, info.end - info.start)
        if finished and finished[1].frames != info.frames:
            self.trouble = "the result lacks pictures"
            return None
        return play_ts.shift(*finished, -away) if finished else None

    def _remember(self, target: Target, half_rate: bool, share: float | None) -> None:
        """`share` = None: it did not work. That is not fast, and the next stream should know it from the start."""
        key = f"{target.picture.width}x{target.picture.height}@{round(target.fps)}{'/2' if half_rate else ''}"
        if share is None:
            self.speed.setdefault(key, FAILED_SHARE)  # what worked before says more than a single broken segment
            return
        self._shares.setdefault(key, deque(maxlen=SPEED_SEGMENTS)).append(share)
        self.speed[key] = self._usual(key)
        full = key.removesuffix("/2")
        if half_rate and full in self._shares:
            # From here on nobody measures how long all of the pictures take. It is no less than half of them do.
            self.speed[full] = max(self._usual(full), self.speed[key])

    def _usual(self, key: str) -> float:
        """The one in the middle: that the machine was busy for a moment does not count for the next streams."""
        shares = sorted(self._shares[key])
        return shares[(len(shares) - 1) // 2]

    @staticmethod
    def _audio_for(info: TsInfo, target: Target) -> tuple[list[str], list[str]]:
        """(audio options, tracks): copied when it fits, else converted; silence when the segment has none."""
        if not target.channels:
            return [], ["-map", "0:v:0", *_pids(False)]
        aac = ["-c:a", "aac", "-b:a", "160k", "-ar", str(target.audio_rate), "-ac", str(target.channels)]
        if not info.audio_rate:
            silence = _silence(target, (info.end or 0.0) - (info.start or 0.0), BASE)
            return aac, [*silence, "-map", "1:a:0", "-map", "0:v:0", *_pids(True)]
        same = (info.audio_rate, info.channels) == (target.audio_rate, target.channels)
        return ["-c:a", "copy"] if same else aac, ["-map", "0:a:0", "-map", "0:v:0", *_pids(True)]

    # -- ad break card ------------------------------------------------------

    def still(self, data: bytes, info: TsInfo, target: Target, *, limit: float) -> bytes | None:
        """The last picture as the card's background: small, blurred and dark. For card() only.

        It is made once per break. A small 16-bit picture is enough, because
        only soft shapes are left of it.
        """
        if not info.frames or not target.usable:
            return None
        if info.keyframes:  # decode the last group only
            data = play_ts.cut(data, info, info.keyframes[-1][1], None) or data
            info = play_ts.inspect(data)
        wide, high = _still_size(target.picture)
        source = info.picture or target.picture
        look = (f"select='gte(n,{info.frames - 3})',scale={wide}:{high}:flags=area:"
                f"in_color_matrix={_matrix(source)}:in_range={source.color_range or 'tv'},"
                f"format=gbrp16le,gblur=sigma={STILL_SIDE / 27:.1f}:steps=3,format=rgb48le")
        out = self._run(["-skip_loop_filter", "all", "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0", "-vf", look,
                         "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"], data, limit)
        size = wide * high * 6
        if not out or len(out) < size:
            return None
        pixels = array("H", out[-size:])
        # Bright pictures are dimmed further, so the text stays readable on every one of them.
        gain = min(0.45, 0.22 * 65535 / max(1, max(pixels)))
        floor = [value * 257 for value in BACKGROUND]
        for channel, low in enumerate(floor):
            pixels[channel::3] = array("H", [int(low + value * gain) for value in pixels[channel::3]])
        return pixels.tobytes()

    def card(self, target: Target, *, name: str, seconds: float, remaining: float | None, total: float | None,
             background: bytes | None, limit: float) -> bytes | None:
        """One piece of the ad break card, drawn when it is needed.

        "Ad break", the channel name, a countdown that starts at `remaining`
        (None: "back soon") and a bar that fills up over `total` seconds. Two
        pieces in a row look like one: same input, same encoder settings, so
        the picture does not jump where they meet. Above 30 pictures per second
        every second one is left out; nothing on the card moves faster.
        """
        if not target.usable:
            return None
        picture, fps = target.picture, target.fps / (2 if target.fps > 30 else 1)
        count = max(1, round(seconds * fps))
        texts: list[tuple[int, str]] = []  # (first frame, countdown)
        for number in range(count):
            text = _countdown(remaining - float(number / fps)) if remaining is not None else "back soon"
            if not texts or texts[-1][1] != text:
                texts.append((number, text))
        wide, high = _wide(picture), picture.height
        size = _still_size(picture)
        if background is not None and len(background) != size[0] * size[1] * 6:
            background = None  # made for another format
        colour = "0x" + bytes(BACKGROUND).hex()
        source = (["-f", "rawvideo", "-pixel_format", "rgb48le", "-video_size", f"{size[0]}x{size[1]}",
                   "-framerate", str(fps), "-i", "pipe:0"] if background is not None else
                  ["-f", "lavfi", "-i", f"color=c={colour}:s={size[0]}x{size[1]}:r={fps}:d={float(1 / fps):.6f}"])
        convert = f"out_color_matrix={_matrix(picture)}:out_range={picture.color_range or 'tv'}"
        bar = max(2, round(high / 270) * 2)
        moving = remaining is not None and bool(total) and total > 0
        # Each countdown value is one picture that lasts until the next one. The copy behind
        # the last one is needed: the fps filter drops the final picture of its input.
        starts = "+".join(f"eq(N,{number})*{first}" for number, first in enumerate([*(n for n, _ in texts), count]))
        graph = [f"[0:v]scale={wide}:{high}:flags=bicubic,format=gbrp",
                 *_card_text(name, texts, wide, high),
                 *([f"drawbox=x=0:y=ih-{bar}:w=iw:h={bar}:color=white@0.16:t=fill"] if moving else []),
                 f"scale={picture.width}:{high}:flags=bicubic:{convert}", "format=yuv420p",
                 # Fixed grain: without it dark gradients show steps. The same in every piece.
                 *(["noise=c0s=3:c0_seed=1"] if background is not None else []),
                 f"setpts='{starts}'", f"fps={fps}", "tpad=stop=-1:stop_mode=clone", f"trim=end_frame={count}"]
        line = ",".join(graph)
        if moving:
            left, step = 1 - remaining / total, float(1 / fps) / total
            line += (f"[card];color=c={BAR}:s={picture.width}x{bar}:r={fps}:d={float(1 / fps):.6f},format=gbrp,"
                     f"scale={convert},format=yuv420p[bar];[card][bar]overlay=y=H-h:"
                     f"x='W*(min(1,max(0,{left:.6f}+{step:.8f}*n))-1)'")
        line += "," + ",".join(_neutral()) + "[v]"
        audio = ["-map", "1:a:0", "-map", "[v]", *_pids(True), "-c:a", "aac", "-b:a", "128k",
                 "-ar", str(target.audio_rate)] if target.channels else ["-map", "[v]", *_pids(False)]
        silence = _silence(target, float(count / fps), 0.0) if target.channels else []
        out = self._run([*source, *silence, "-filter_complex", line, *audio, *_x264(target, count + 1), "-qp", "18",
                         "-threads", "1", "-output_ts_offset", str(BASE), *_TS], background, limit)
        finished = self._finished(out, target, float(count / fps))
        return finished[0] if finished else None


_READ = ["-copyts", "-correct_ts_overflow", "0", "-f", "mpegts", "-i", "pipe:0"]
_TS = ["-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"]


def _pids(audio: bool) -> list[str]:
    """Twitch's PIDs. The audio track comes first; without one the video is track 0."""
    return ["-streamid", f"0:{play_ts.AUDIO_PID}", "-streamid", f"1:{play_ts.VIDEO_PID}"] if audio else \
        ["-streamid", f"0:{play_ts.VIDEO_PID}"]


def _silence(target: Target, seconds: float, start: float) -> list[str]:
    """An input with silence for `seconds` of pictures that begin at `start`."""
    return ["-itsoffset", f"{start - EARLY:.6f}", "-t", f"{seconds + EARLY:.6f}", "-f", "lavfi", "-i",
            f"anullsrc=r={target.audio_rate}:cl={LAYOUTS.get(target.channels, 'stereo')}"]


def _neutral() -> list[str]:
    """Frames without aspect ratio and colour description: x264 then writes none."""
    return ["setsar=0", "setparams=range=unspecified:color_primaries=unknown:color_trc=unknown:colorspace=unknown"]


def _x264(target: Target, group: int) -> list[str]:
    """Encoder options and the fields that make the result look like the stream.

    ultrafast: several streams may need it at once on a busy server. On its own
    it produces the Baseline profile. A stream can begin with the card, and a
    hardware decoder set up for Baseline is not made for the High profile that
    follows. The 8x8 transform turns it into High and costs nothing measurable.
    """
    return ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", str(max(1, group)), "-bf", "0",
            "-sc_threshold", "0", "-8x8dct", "1", *_names(target.picture)]


def _names(picture: Picture) -> list[str]:
    """The bitstream filter that writes aspect ratio and colours into H.264."""
    fields = []
    if picture.sar[0]:
        fields.append(f"sample_aspect_ratio={picture.sar[0]}/{picture.sar[1]}")
    if picture.color_range:
        fields.append(f"video_full_range_flag={int(picture.color_range == 'pc')}")
    if picture.primaries or picture.transfer or picture.matrix:
        for option, codes, value in zip(("colour_primaries", "transfer_characteristics", "matrix_coefficients"), CODES,
                                        (picture.primaries, picture.transfer, picture.matrix), strict=True):
            fields.append(f"{option}={codes.get(value, 2)}")
    return ["-bsf:v", "h264_metadata=" + ":".join(fields)] if fields else []


def _fit(source: Picture | None, target: Picture) -> str:
    """Scale filter from one format to the other, colours included; another shape gets black bars."""
    wide, high = target.width, target.height
    colours = pad = ""
    if source and source.width:
        colours = (f":in_color_matrix={_matrix(source)}:out_color_matrix={_matrix(target)}"
                   f":in_range={source.color_range or 'tv'}:out_range={target.color_range or 'tv'}")
        shape = (_wide(source) / source.height) / (_wide(target) / target.height)
        if not 0.97 < shape < 1.03:
            wide, high = (round(wide * shape / 2) * 2, high) if shape < 1 else (wide, round(high / shape / 2) * 2)
            pad = f",pad={target.width}:{target.height}:(ow-iw)/2:(oh-ih)/2"
    return f"scale={wide}:{high}:flags=bicubic{colours},format=yuv420p{pad}"


def _card_text(name: str, texts: list[tuple[int, str]], wide: int, high: int) -> list[str]:
    """Title and name, then one copy of the picture per countdown value (and one more) with that value."""
    bold = _font("DejaVuSans-Bold.ttf") or _font("DejaVuSans.ttf")
    regular = _font("DejaVuSans.ttf") or bold
    copies = f"tpad=stop={len(texts)}:stop_mode=clone"
    if not bold:
        return [copies]
    unit = min(wide / 1200, high / 1080)

    def text(font: str, value: str, size: float, colour: str, line: float, more: str = "") -> str:
        # `ascent` turns y into the baseline, so the lines stay put whatever letters they have.
        return (f"drawtext=fontfile={_quoted(font)}:expansion=none:text={_quoted(value)}:fontcolor={colour}:"
                f"fontsize={max(8, round(size))}:x=(w-tw)/2:y={round(high / 2 + line * unit)}-ascent{more}")

    lines = [text(bold, "Ad break", 124 * unit, "white", 40)]
    shown = _shown_name(name)
    if shown:
        lines.append(text(bold, shown, min(52 * unit, 0.9 * wide / (0.72 * len(shown))), VIOLET, -102))
    lines.append(copies)
    for number, (_, value) in enumerate(texts):
        when = "eq" if number + 1 < len(texts) else "gte"
        lines.append(text(regular, value, 52 * unit, "0xdedee3", 140, f":enable={when}(n\\,{number})"))
    return lines
