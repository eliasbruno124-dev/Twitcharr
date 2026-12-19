"""Keep one output resolution for the whole stream: re-encode on the CPU when needed.

Emby's and Jellyfin's VAAPI transcoding aborts when the resolution changes
mid-stream (measured 09.12.2026), so the stream keeps the format it started
with (resolution and frame rate of the starting variant, "R"). Normally every
segment is copied 1:1. Two cases go through the bridge instead:

- The line gets too slow for R: a lower variant of the same session is
  downloaded and each segment is scaled back to R with libx264. Twitch's
  variants share segment numbers, timestamps and the audio track, so the
  re-encoded segment keeps its original timestamps (-copyts) and audio
  (copy) and slots in between copied segments without a jump.
- No source is ad-free in time: instead of a frozen picture the stream shows
  an "Ad break" card with the channel name and the time left, with silence,
  one piece per ad segment, until the content continues.

Twitch writes audio on PID 0x100 and video on PID 0x101; re-encoded segments
use the same PIDs (the muxer reads one continuous MPEG-TS: other PIDs
corrupt it).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time

TS_PACKET_SIZE = 188
PTS_CLOCK = 90000.0
PTS_WRAP = 1 << 33
# Twitch's width for each variant height.
WIDTHS = {1080: 1920, 936: 1664, 900: 1600, 720: 1280, 540: 960, 480: 852, 360: 640, 160: 284}
ADTS_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]
# A re-encode slower than this share of the segment duration cannot keep up for long.
SLOW_SHARE = 0.8
# The ad break card counts down from this many seconds; longer breaks show
# the full time until the rest fits. Pieces are cut from it per ad segment.
CARD_SECONDS = 120
PIECE_SECONDS = 2.5
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REGULAR = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def variant_format(name: str) -> tuple[int, int, int] | None:
    """(width, height, fps) of a Twitch variant name: "1080p60" -> (1920, 1080, 60), "720p" -> 30 fps."""
    match = re.fullmatch(r"(\d+)p(\d+)?(?: \(source\))?", (name or "").strip())
    if not match:
        return None
    height = int(match.group(1))
    width = WIDTHS.get(height, int(round(height * 16 / 9 / 2)) * 2)
    return width, height, int(match.group(2) or 30)


def lower_variants(streams: dict, name: str) -> list[str]:
    """Variants of this session below `name`, best first (lower resolution, or same with fewer fps)."""
    top = variant_format(name)
    if top is None:
        return []
    found = []
    for other in streams:
        fmt = variant_format(other)
        if fmt is None or other == name:
            continue
        if (fmt[1], fmt[2]) < (top[1], top[2]):
            found.append((fmt[1], fmt[2], other))
    return [n for _, _, n in sorted(found, reverse=True)]


class TsInfo:
    """What the next filler segment has to match: PIDs, audio format and where the video ends."""

    def __init__(self):
        self.pmt_pid: int | None = None
        self.video_pid: int | None = None
        self.audio_pid: int | None = None
        self.sample_rate = 48000
        self.channels = 2
        self.video_end: float | None = None  # seconds (PTS of the last frame + one frame)
        self.frame = 1 / 30

    def scan(self, data: bytes) -> None:
        view = memoryview(data)
        last = None
        pts_seen: list[int] = []
        for offset in range(0, len(view) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
            packet = view[offset:offset + TS_PACKET_SIZE]
            if packet[0] != 0x47:
                continue
            pusi = packet[1] & 0x40
            pid = ((packet[1] & 0x1F) << 8) | packet[2]
            if not pusi:
                continue
            start = 4
            if packet[3] & 0x20:
                start += 1 + packet[4]
            if start >= TS_PACKET_SIZE:
                continue
            payload = packet[start:]
            if pid == 0:
                self._pat(payload)
            elif pid == self.pmt_pid:
                self._pmt(payload)
            elif pid in (self.video_pid, self.audio_pid) and len(payload) > 14 and payload[0:3] == b"\x00\x00\x01":
                pts = _pes_pts(payload)
                if pts is None:
                    continue
                if pid == self.video_pid:
                    pts_seen.append(pts)
                    last = pts if last is None or (pts - last) % PTS_WRAP < PTS_WRAP // 2 else last
                else:
                    self._adts(payload)
        if last is not None:
            ordered = sorted(pts_seen)
            steps = [b - a for a, b in zip(ordered, ordered[1:]) if 0 < b - a < PTS_CLOCK]
            if steps:
                self.frame = sorted(steps)[len(steps) // 2] / PTS_CLOCK
            self.video_end = last / PTS_CLOCK + self.frame

    def _pat(self, payload) -> None:
        section = payload[1 + payload[0]:]
        if len(section) >= 12:
            self.pmt_pid = ((section[10] & 0x1F) << 8) | section[11]

    def _pmt(self, payload) -> None:
        section = payload[1 + payload[0]:]
        if len(section) < 12:
            return
        length = ((section[1] & 0x0F) << 8) | section[2]
        info = ((section[10] & 0x0F) << 8) | section[11]
        pos, end = 12 + info, min(len(section), 3 + length - 4)
        while pos + 5 <= end:
            kind = section[pos]
            pid = ((section[pos + 1] & 0x1F) << 8) | section[pos + 2]
            if kind in (0x1B, 0x24) and self.video_pid is None:
                self.video_pid = pid
            elif kind in (0x0F, 0x11) and self.audio_pid is None:
                self.audio_pid = pid
            pos += 5 + (((section[pos + 3] & 0x0F) << 8) | section[pos + 4])

    def _adts(self, payload) -> None:
        body = payload[9 + payload[8]:]
        if len(body) >= 4 and body[0] == 0xFF and (body[1] & 0xF0) == 0xF0:
            index = (body[2] >> 2) & 0x0F
            if index < len(ADTS_RATES):
                self.sample_rate = ADTS_RATES[index]
            self.channels = ((body[2] & 0x01) << 2) | (body[3] >> 6) or 2


def _pes_pts(payload) -> int | None:
    if len(payload) < 14 or not payload[7] & 0x80:
        return None
    p = payload[9:14]
    return ((p[0] >> 1) & 0x07) << 30 | p[1] << 22 | (p[2] >> 1) << 15 | p[3] << 7 | p[4] >> 1


def remux_to_ts(ffmpeg: str, data: bytes, run=subprocess.run, timeout: float = 5.0) -> bytes | None:
    """One fragmented-MP4 segment (init + fragment) as MPEG-TS with Twitch's PIDs and its own timestamps.

    A few channels come as fMP4 (measured 15.12.2026: all their variants,
    with the same timestamps as each other). As MPEG-TS they get the same
    handling as the others: ad break card, scaling, gap filling.
    """
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-copyts", "-i", "pipe:0",
               "-map", "0:a:0", "-map", "0:v:0", "-streamid", "0:256", "-streamid", "1:257",
               "-c", "copy", "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"]
    try:
        done = run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 and done.stdout else None


class Bridge:
    """Runs the CPU encodes for one stream. Every call returns MPEG-TS bytes or None."""

    # ultrafast: several streams may scale at once on a busy server (15.12.2026: with
    # superfast four parallel streams needed 2.1-2.6 s per 2 s segment).
    def __init__(self, ffmpeg: str, fmt: tuple[int, int, int], info: TsInfo, *,
                 preset: str = "ultrafast", run=subprocess.run, clock=time.monotonic, cache_dir: str = ""):
        self.ffmpeg = ffmpeg
        self.width, self.height, self.fps = fmt
        self.info = info
        self.preset = preset
        self.run = run
        self.clock = clock
        self.slow: list[bool] = []  # last encodes: slower than SLOW_SHARE of real time?
        self.last_seconds = 0.0
        self.workdir = tempfile.mkdtemp(prefix="twitcharr-bridge-")
        self.template: str | None = None
        self.countdown = False  # template is the full countdown card (else a short card without one)
        self.cache_dir = cache_dir
        self.measured = False  # width/height taken from a real picture of the stream
        self.sar = "1/1"
        self.color: dict = {"color_range": "tv", "color_space": "bt709", "color_primaries": "bt709",
                            "color_transfer": "bt709"}

    def close(self) -> None:
        shutil.rmtree(self.workdir, ignore_errors=True)
        self.template = None

    def _pids(self) -> list[str]:
        # Output stream 0 is audio, 1 is video (mapped in that order), like Twitch.
        return ["-streamid", f"0:{self.info.audio_pid or 0x100}", "-streamid", f"1:{self.info.video_pid or 0x101}"]

    def _x264(self, bitrate_mbps: float, gop: int) -> list[str]:
        rate = f"{max(0.5, bitrate_mbps):.1f}M"
        return ["-c:v", "libx264", "-preset", self.preset, "-profile:v", "high", "-pix_fmt", "yuv420p",
                "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0", "-bf", "0",
                "-b:v", rate, "-maxrate", rate, "-bufsize", rate, *self._colour()]

    def _call(self, command: list[str], data: bytes | None, timeout: float) -> bytes | None:
        try:
            done = self.run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout if done.returncode == 0 and done.stdout else None

    def too_slow(self) -> bool:
        """Two of the last three encodes needed more than SLOW_SHARE of real time."""
        return sum(self.slow[-3:]) >= 2

    def scale(self, data: bytes, duration: float, bitrate_mbps: float) -> bytes | None:
        """One segment of a lower variant, scaled to the stream's format, original timestamps."""
        if not self.measured:
            return None  # the stream's real size is not known yet (e.g. not 16:9)
        gop = max(1, int(round(self.fps * max(duration, 0.5))))
        command = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-copyts", "-f", "mpegts", "-i", "pipe:0",
                   # Audio is required: without it video would become output 0 and get the audio PID.
                   "-map", "0:a:0", "-map", "0:v:0", *self._pids(),
                   "-vf", f"scale={self.width}:{self.height}:flags=bicubic,fps={self.fps},{self._picture()}",
                   *self._x264(bitrate_mbps, gop), "-c:a", "copy",
                   "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"]
        started = self.clock()
        out = self._call(command, data, max(4.0, duration * 2))
        self.last_seconds = self.clock() - started
        self.slow = (self.slow + [self.last_seconds > SLOW_SHARE * max(duration, 0.5)])[-5:]
        return out

    def _nice(self):
        # Background work must not take CPU from the streams that are playing.
        try:
            os.nice(10)
        except OSError:
            pass

    def measure(self, segment: bytes) -> bool:
        """Take the stream's real picture format from one decoded frame.

        Size (also for channels that are not 16:9), aspect ratio and colour
        description. Embys ffmpeg rebuilds its filters whenever one of them
        changes between frames, and with VAAPI that rebuild fails ("Error
        reinitializing filters", measured 16.12.2026 when a scaled segment had
        no aspect ratio): card and scaled segments must carry exactly these values.
        """
        probe = os.path.join(os.path.dirname(self.ffmpeg), "ffprobe") if os.path.dirname(self.ffmpeg) else "ffprobe"
        out = self._call([probe, "-v", "error", "-f", "mpegts", "-i", "pipe:0", "-select_streams", "v:0",
                          "-read_intervals", "%+#1", "-show_entries",
                          "frame=width,height,sample_aspect_ratio,color_range,color_space,color_primaries,color_transfer",
                          "-of", "json"], segment, 5.0)
        try:
            frame = json.loads(out or b"{}").get("frames", [])[0]
            self.width, self.height = int(frame["width"]), int(frame["height"])
        except (ValueError, IndexError, KeyError, TypeError):
            return False
        sar = str(frame.get("sample_aspect_ratio") or "1:1")
        self.sar = sar.replace(":", "/") if re.fullmatch(r"\d+:\d+", sar) and not sar.startswith("0") else "1/1"
        self.color = {key: str(frame[key]) for key in ("color_range", "color_space", "color_primaries", "color_transfer")
                      if frame.get(key) and frame.get(key) != "unknown"}
        self.measured = True
        return True

    def _picture(self) -> str:
        """Filter tail that gives every encoded frame the stream's aspect ratio."""
        names = {"color_range": "range", "color_space": "colorspace", "color_primaries": "color_primaries",
                 "color_transfer": "color_trc"}
        tags = ":".join(f"{names[k]}={v}" for k, v in self.color.items())
        return f"setsar={self.sar}" + (f",setparams={tags}" if tags else "")

    def _colour(self) -> list[str]:
        names = {"color_range": "-color_range", "color_space": "-colorspace",
                 "color_primaries": "-color_primaries", "color_transfer": "-color_trc"}
        args: list[str] = []
        for key, value in self.color.items():
            args += [names[key], value]
        return args

    def _card_command(self, name: str, seconds: int, countdown: bool, target: str) -> list[str]:
        scale = self.height / 1080.0
        size = lambda px: max(8, int(px * scale))  # noqa: E731
        left = (f"%{{eif\\:trunc(({seconds}-t)/60)\\:d}}\\:"
                f"%{{eif\\:mod(trunc({seconds}-t)\\,60)\\:d\\:2}}")
        text = (f"drawtext=fontfile={FONT_BOLD}:text='Ad break':fontcolor=white:fontsize={size(96)}:"
                f"x=(w-tw)/2:y=h/2-{size(160)},"
                f"drawtext=fontfile={FONT_REGULAR}:text='{name}':fontcolor=0xbf94ff:fontsize={size(64)}:"
                f"x=(w-tw)/2:y=h/2-{size(20)}")
        if countdown:
            text += (f",drawtext=fontfile={FONT_REGULAR}:text='back in {left}':fontcolor=0xadadb8:"
                     f"fontsize={size(56)}:x=(w-tw)/2:y=h/2+{size(90)}")
        layout = "stereo" if self.info.channels == 2 else ("mono" if self.info.channels == 1 else f"{self.info.channels}c")
        return [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"color=c=0x18181b:s={self.width}x{self.height}:r={self.fps}",
                "-f", "lavfi", "-i", f"anullsrc=r={self.info.sample_rate}:cl={layout}",
                "-t", str(seconds), "-map", "1:a", "-map", "0:v", *self._pids(), "-vf", text + f",format=yuv420p,{self._picture()}",
                *self._x264(1.0, self.fps), "-preset", "ultrafast", "-tune", "stillimage",
                "-c:a", "aac", "-ar", str(self.info.sample_rate), "-b:a", "128k",
                "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", target]

    def _build(self, command: list[str], target: str, timeout: float) -> bool:
        try:
            self.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout,
                     preexec_fn=self._nice)
        except (OSError, subprocess.SubprocessError):
            return False
        return os.path.exists(target) and os.path.getsize(target) > 0

    def prepare_card(self, channel: str) -> bool:
        """Have the ad break card ready, as early as possible.

        First a short card without the countdown (about 0.5 s of CPU), right
        after the stream started. Then the full card: CARD_SECONDS of a
        countdown with a keyframe every second, "Ad break", the channel name
        and "back in m:ss", with silence. It is kept in the plugin's data
        folder per channel and format, so only the first stream of a channel
        builds it (about 10 s of CPU at low priority, in a worker thread).
        """
        if not (os.path.exists(FONT_BOLD) and os.path.exists(FONT_REGULAR)):
            return False
        name = re.sub(r"[^A-Za-z0-9_ -]", "", channel)[:40]
        key = re.sub(r"[^A-Za-z0-9_-]", "_", f"{name}-{self.width}x{self.height}-{self.fps}-"
                                              f"{self.info.sample_rate}-{self.info.channels}-{self.info.audio_pid}-"
                                              f"{self.info.video_pid}-{self.sar}-{'-'.join(self.color.values())}-v2")
        cache = os.path.join(self.cache_dir, "cards") if self.cache_dir else ""
        cached = os.path.join(cache, f"{key}.ts") if cache else ""
        if cached and os.path.exists(cached) and os.path.getsize(cached) > 0:
            self.template, self.countdown = cached, True
            return True
        quick = os.path.join(self.workdir, "card-short.ts")
        if self._build(self._card_command(name, int(PIECE_SECONDS) + 1, False, quick), quick, 20.0):
            self.template, self.countdown = quick, False
        full = os.path.join(self.workdir, "card.ts")
        if not self._build(self._card_command(name, CARD_SECONDS, True, full), full, 120.0):
            return self.template is not None
        if cache:
            try:
                os.makedirs(cache, exist_ok=True)
                tmp = f"{cached}.{os.getpid()}.tmp"
                shutil.copyfile(full, tmp)
                os.replace(tmp, cached)
                full = cached
                old = sorted((os.path.join(cache, n) for n in os.listdir(cache) if n.endswith(".ts")),
                             key=os.path.getmtime)
                for path in old[:-30]:  # at most 30 cards (about 13 MB each at 1080p)
                    os.remove(path)
            except OSError:
                pass
        self.template, self.countdown = full, True
        return True

    def filler(self, start: float, duration: float, remaining: float) -> bytes | None:
        """`duration` seconds of the card, timestamps from `start`, countdown showing `remaining`."""
        template, countdown = self.template, self.countdown
        if template is None:
            return None
        out = b""
        while duration > 0.001:
            piece = min(duration, PIECE_SECONDS)
            # One frame short: the content after an ad must not start before the card ends.
            length = max(piece - 1.0 / self.fps, 1.0 / self.fps)
            # Whole seconds: the card has a keyframe at every second.
            offset = min(max(0, int(round(CARD_SECONDS - remaining))), CARD_SECONDS - int(PIECE_SECONDS) - 1) \
                if countdown else 0
            command = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", str(offset), "-i", template,
                       "-t", f"{length:.3f}", "-map", "0:a", "-map", "0:v", *self._pids(),
                       "-c", "copy", "-output_ts_offset", f"{start % (PTS_WRAP / PTS_CLOCK):.6f}",
                       "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"]
            data = self._call(command, None, 3.0)
            if not data:
                return out or None
            out += data
            start += piece
            duration -= piece
            remaining -= piece
        return out
