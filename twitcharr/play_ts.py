"""MPEG-TS for the player: read what a piece contains, cut it at keyframes, write pieces as one stream.

The player puts one picture together from many pieces: live segments, parts of
the channel's recording, re-encoded segments and the ad break card. Everything
behind it (the muxer, Dispatcharr, Emby's and Jellyfin's hardware decoders)
expects a single stream without a seam. This module works on the 188-byte
packets alone, without ffmpeg: a 2-second segment has about 11,000 of them, so
whole columns of bytes are handled at once (`data[3::188]`) and only the few
hundred packets that carry a time stamp are touched one by one.

Time stamps are 90 kHz ticks and count modulo 2^33 (26.5 hours).
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import astuple, dataclass, field
from fractions import Fraction
from functools import lru_cache
from itertools import pairwise, zip_longest
from math import gcd
from typing import NamedTuple

PACKET = 188
CLOCK = 90000
WRAP = 1 << 33
VIDEO_PID = 0x101
AUDIO_PID = 0x100
PMT_PID = 0x1000

# A piece that starts this close behind the previous one continues it: a frame
# the streamer's encoder dropped is no reason to move everything that follows.
JOIN_GAP = CLOCK // 4
# How much audio from around it a cut part takes along; LATE_AUDIO is one AAC frame at 32 kHz or more.
EARLY_AUDIO, LATE_AUDIO = CLOCK // 10, CLOCK // 30
# A hole in the audio up to this long is filled with silence, so one piece without any sound always is: parts of a
# recording last up to 17 s. Every ffmpeg on the way holds the pictures back for 10 s when a track stops (measured), and
# players that count samples run ahead of the picture by every missing frame.
AUDIO_HOLE = 40 * CLOCK
# Some recordings have their audio several seconds beside the pictures (measured December 2026). Further outside its own
# piece it has broken time stamps.
STRAY = 12 * CLOCK
CODECS = {0x1B: "h264", 0x24: "hevc"}
AUDIO_TYPES = (0x0F, 0x11)  # AAC as ADTS, AAC as LATM
ADTS_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)
COMMON_RATES = [Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30), Fraction(48),
                Fraction(50), Fraction(60000, 1001), Fraction(60), Fraction(90), Fraction(100), Fraction(120)]

# Codes of H.264 tables E-3 to E-5 with ffmpeg's names. 2 (unspecified) becomes "", like a missing entry.
PRIMARIES = {1: "bt709", 4: "bt470m", 5: "bt470bg", 6: "smpte170m", 7: "smpte240m", 8: "film", 9: "bt2020",
             10: "smpte428", 11: "smpte431", 12: "smpte432", 22: "ebu3213"}
TRANSFERS = {1: "bt709", 4: "bt470m", 5: "bt470bg", 6: "smpte170m", 7: "smpte240m", 8: "linear", 9: "log100",
             10: "log316", 11: "iec61966-2-4", 12: "bt1361e", 13: "iec61966-2-1", 14: "bt2020-10", 15: "bt2020-12",
             16: "smpte2084", 17: "smpte428", 18: "arib-std-b67"}
MATRICES = {0: "gbr", 1: "bt709", 4: "fcc", 5: "bt470bg", 6: "smpte170m", 7: "smpte240m", 8: "ycgco", 9: "bt2020nc",
            10: "bt2020c", 11: "smpte2085", 12: "chroma-derived-nc", 13: "chroma-derived-c", 14: "ictcp"}
PIXEL_SHAPES = {1: (1, 1), 2: (12, 11), 3: (10, 11), 4: (16, 11), 5: (40, 33), 6: (24, 11), 7: (20, 11), 8: (32, 11),
                9: (80, 33), 10: (18, 11), 11: (15, 11), 12: (64, 33), 13: (160, 99), 14: (4, 3), 15: (3, 2),
                16: (2, 1)}


@dataclass(frozen=True)
class Picture:
    """What must never change while a stream plays: hardware transcoders abort when it does.

    `sar` is (0, 1) when the stream names no aspect ratio. Decoders treat that
    as a different value than 1:1, so the two are kept apart here as well.
    """

    width: int
    height: int
    sar: tuple[int, int] = (1, 1)
    color_range: str = ""  # "tv", "pc" or "" (not given)
    matrix: str = ""  # ffmpeg's names ("bt709"), "" = not given
    primaries: str = ""
    transfer: str = ""

    def says_less(self, other: Picture) -> bool:
        """The other one names more, but only what a player assumes for this one anyway."""
        colours = ("bt709" if max(self.width, self.height) >= 1280 else None,) * 3
        usual = Picture(self.width, self.height, (1, 1), "tv", *colours)
        return self != other and all(
            mine == his or mine in ((0, 1), "") and his == assumed
            for mine, his, assumed in zip(astuple(self), astuple(other), astuple(usual), strict=True))


@dataclass
class TsInfo:
    pmt_pid: int | None = None
    video_pid: int | None = None
    audio_pid: int | None = None
    video_codec: str = ""  # "h264", "hevc" or ""
    start: float | None = None  # first picture in display order, seconds as in the file (0 to WRAP / CLOCK)
    end: float | None = None  # last picture plus one frame; runs on past WRAP / CLOCK
    frame: float = 1 / 30  # usual distance between two pictures, seconds
    frames: int = 0
    keyframes: list[tuple[int, float]] = field(default_factory=list)  # (byte position of the packet, time)
    picture: Picture | None = None
    fps: Fraction | None = None
    audio_rate: int = 0  # 0 = no audio
    channels: int = 0


# ---------------------------------------------------------------------------
# Packets
# ---------------------------------------------------------------------------

VIDEO, AUDIO = 1, 2  # marks in a packet map; 0 = not needed (tables, ID3, padding)
RUNS = {VIDEO: re.compile(b"\x01+"), AUDIO: re.compile(b"\x02+")}
WANTED = re.compile(b"[^\x00]+")
# How the second, third and fourth byte of a packet are rewritten: both PIDs start with 0x1.
PID_HIGH = bytes(x & 0x40 | VIDEO_PID >> 8 for x in range(256))
PID_LOW = bytes.maketrans(bytes((VIDEO, AUDIO)), bytes((VIDEO_PID & 0xFF, AUDIO_PID & 0xFF)))
CONTROL = bytes(x & 0x30 for x in range(256))


class _Pes(NamedTuple):
    packet: int  # number of the packet it starts in
    stamps: int  # byte position of the PTS, the DTS follows
    body: int  # byte position of the first payload byte
    pts: int
    dts: int
    both: bool  # has a DTS of its own


@lru_cache(maxsize=32)
def _match(value: int, mask: int, mark: int = 0xFF) -> bytes:
    """Translation table: bytes equal to `value` under `mask` become `mark`, all others 0."""
    return bytes(mark if x & mask == value else 0 for x in range(256))


def _number(column: bytes) -> int:
    """A column as one number, to combine it with another one bit by bit."""
    return int.from_bytes(column, "little")


def _find_all(column: bytes, wanted: int = 0xFF, start: int = 0, stop: int | None = None) -> list[int]:
    stop = len(column) if stop is None else stop
    found = []
    at = column.find(wanted, start, stop)
    while at >= 0:
        found.append(at)
        at = column.find(wanted, at + 1, stop)
    return found


def _around(ticks: int) -> int:
    """A difference of two time stamps, across the overflow if that is the shorter way."""
    return (ticks + WRAP // 2) % WRAP - WRAP // 2


def _ticks(seconds: float) -> int:
    return round(seconds * CLOCK)


def _stamp(data: bytes, at: int) -> int:
    return ((data[at] >> 1 & 0x07) << 30 | data[at + 1] << 22 | data[at + 2] >> 1 << 15
            | data[at + 3] << 7 | data[at + 4] >> 1)


def _put_stamp(data: bytearray, at: int, ticks: int) -> None:
    ticks %= WRAP
    data[at] = data[at] & 0xF0 | ticks >> 29 & 0x0E | 1
    data[at + 1] = ticks >> 22 & 0xFF
    data[at + 2] = ticks >> 14 & 0xFE | 1
    data[at + 3] = ticks >> 7 & 0xFF
    data[at + 4] = ticks << 1 & 0xFE | 1


def _payload_at(data: bytes, packet: int) -> int:
    """Byte position of a packet's payload; its end when it has none."""
    base = packet * PACKET
    flags = data[base + 3]
    if not flags & 0x10:
        return base + PACKET
    return min(base + PACKET, base + 4 + (1 + data[base + 4] if flags & 0x20 else 0))


def _aligned(data: bytes) -> bytes:
    """Whole packets only, from the first sync byte on."""
    offset = 0
    if data[:1] != b"\x47":
        offset = next((n for n in range(PACKET) if data[n:n + 3 * PACKET:PACKET] == b"\x47\x47\x47"), len(data))
    size = (len(data) - offset) // PACKET * PACKET
    return data[offset:offset + size] if offset or size < len(data) else data


class _Packets:
    """The packets of one piece: which track each belongs to, and where the PES packets start."""

    def __init__(self, data: bytes, info: TsInfo):
        self.data = _aligned(data)
        sync, high, low = (self.data[n::PACKET] for n in range(3))
        self.count = len(sync)
        tracks = 0
        for pid, kind in ((info.video_pid, VIDEO), (info.audio_pid, AUDIO)):
            if pid is not None:
                tracks |= (_number(sync.translate(_match(0x47, 0xFF))) & _number(high.translate(_match(pid >> 8, 0x1F)))
                           & _number(low.translate(_match(pid & 0xFF, 0xFF, kind))))
        self.marks = bytearray(tracks.to_bytes(self.count, "little"))
        self.starts = high.translate(_match(0x40, 0x40))
        self.video, self.audio = self._units(VIDEO), self._units(AUDIO)

    def _units(self, kind: int) -> list[_Pes]:
        """Every PES packet of a track that carries a time stamp."""
        data, found = self.data, []
        both = _number(self.starts) & _number(self.marks.translate(_match(kind, 0xFF)))
        for packet in _find_all(both.to_bytes(self.count, "little")):
            at, end = _payload_at(data, packet), (packet + 1) * PACKET
            if at + 14 > end or data[at:at + 3] != b"\x00\x00\x01" or not data[at + 7] & 0x80:
                continue
            pts, own = _stamp(data, at + 9), bool(data[at + 7] & 0x40) and at + 19 <= end
            found.append(_Pes(packet, at + 9, at + 9 + data[at + 8], pts, _stamp(data, at + 14) if own else pts, own))
        return found

    def unit(self, kind: int, number: int, limit: int = 0) -> tuple[list[int], bytes]:
        """(packets, payload) of one PES packet, of its first `limit` packets if given."""
        units = self.video if kind == VIDEO else self.audio
        first = units[number]
        stop = units[number + 1].packet if number + 1 < len(units) else self.count
        packets = _find_all(self.marks, kind, first.packet, min(stop, first.packet + limit) if limit else stop)
        parts = [self.data[_payload_at(self.data, packet):(packet + 1) * PACKET] for packet in packets]
        return packets, b"".join(parts)[first.body - _payload_at(self.data, first.packet):]


def _joined(data: bytes | bytearray, marks: bytes) -> bytes:
    """The packets that carry a mark, in order."""
    if 0 not in marks:
        return bytes(data)
    view = memoryview(data)
    return b"".join([view[run.start() * PACKET:run.end() * PACKET] for run in WANTED.finditer(marks)])


# ---------------------------------------------------------------------------
# Program tables
# ---------------------------------------------------------------------------

def _section(data: bytes, packet: int) -> tuple[bytes, int]:
    """(table section in this packet, end of its entries)."""
    at, end = _payload_at(data, packet), (packet + 1) * PACKET
    section = data[at + 1 + data[at]:end] if at < end else b""
    if len(section) < 12:
        return b"", 0
    return section, min(len(section), 3 + ((section[1] & 0x0F) << 8 | section[2]) - 4)


def _read_tables(data: bytes, info: TsInfo) -> None:
    for packet in _find_all(data[1::PACKET].translate(_match(0x40, 0x40))):
        base = packet * PACKET
        pid = (data[base + 1] & 0x1F) << 8 | data[base + 2]
        if pid == 0 and info.pmt_pid is None:
            section, stop = _section(data, packet)
            for at in range(8, stop - 3, 4):
                if section[at] or section[at + 1]:  # program 0 names the network table
                    info.pmt_pid = (section[at + 2] & 0x1F) << 8 | section[at + 3]
                    break
        elif pid == info.pmt_pid:
            section, stop = _section(data, packet)
            at = 12 + ((section[10] & 0x0F) << 8 | section[11]) if section else 0
            while at + 5 <= stop:
                kind, pid = section[at], (section[at + 1] & 0x1F) << 8 | section[at + 2]
                if kind in CODECS and info.video_pid is None:
                    info.video_pid, info.video_codec = pid, CODECS[kind]
                elif kind in AUDIO_TYPES and info.audio_pid is None:
                    info.audio_pid = pid
                at += 5 + ((section[at + 3] & 0x0F) << 8 | section[at + 4])
            if section:
                return


def _table_packet(pid: int, section: bytes) -> bytes:
    crc = 0xFFFFFFFF  # CRC-32/MPEG-2
    for byte in section:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1 ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1) & 0xFFFFFFFF
    packet = bytes((0x47, 0x40 | pid >> 8, pid & 0xFF, 0x10, 0)) + section + crc.to_bytes(4, "big")
    return packet.ljust(PACKET, b"\xff")


@lru_cache(maxsize=16)
def _tables(video_pid: int | None, codec: str, audio_pid: int | None, version: int = 0) -> bytes:
    """PAT and PMT that name just these tracks."""
    pat = bytes((0x00, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xE0 | PMT_PID >> 8, PMT_PID & 0xFF))
    tracks = b""
    for pid, kind in ((audio_pid, 0x0F), (video_pid, 0x24 if codec == "hevc" else 0x1B)):
        if pid is not None:
            tracks += bytes((kind, 0xE0 | pid >> 8, pid & 0xFF, 0xF0, 0))
    clock = video_pid if video_pid is not None else audio_pid if audio_pid is not None else 0x1FFF
    pmt = bytes((0x02, 0xB0, 13 + len(tracks), 0, 1, 0xC1 | version % 32 << 1, 0, 0, 0xE0 | clock >> 8, clock & 0xFF,
                 0xF0, 0)) + tracks
    return _table_packet(0, pat) + _table_packet(PMT_PID, pmt)


# ---------------------------------------------------------------------------
# Picture format
# ---------------------------------------------------------------------------

class _Bits:
    """Reads a parameter set or slice header bit by bit."""

    def __init__(self, data: bytes):
        data = data.replace(b"\x00\x00\x03", b"\x00\x00")  # emulation prevention
        self.left = len(data) * 8
        self.value = int.from_bytes(data, "big")

    def u(self, bits: int = 1) -> int:
        self.left -= bits
        if self.left < 0:
            raise ValueError("the data ends early")
        return self.value >> self.left & (1 << bits) - 1

    def ue(self, times: int = 1) -> int:
        """Exp-Golomb code, the last one of `times`."""
        code = 0
        for _ in range(times):
            zeros = 0
            while not self.u():
                zeros += 1
            code = (1 << zeros) - 1 + self.u(zeros)
        return code

    def se(self) -> int:
        code = self.ue()
        return (code + 1) // 2 if code & 1 else -(code // 2)


def _cropped(bits: _Bits, width: int, height: int, chroma: int, lines: int = 1) -> tuple[int, int]:
    if bits.u():
        left, right, top, bottom = bits.ue(), bits.ue(), bits.ue(), bits.ue()
        width -= (left + right) * (2 if chroma in (1, 2) else 1)
        height -= (top + bottom) * (2 if chroma == 1 else 1) * lines
    return width, height


def _skip_scaling_lists(bits: _Bits, lists: int) -> None:
    for number in range(lists):
        if bits.u():
            last = following = 8
            for _ in range(16 if number < 6 else 64):
                if following:
                    following = (last + bits.se()) % 256
                last = following or last


def _h264_sps(nal: bytes) -> tuple[Picture, Fraction | None]:
    """Size, aspect ratio, colours and nominal frame rate (H.264, 7.3.2.1.1 and E.1.1)."""
    bits = _Bits(nal[1:])
    profile = bits.u(8)
    bits.u(16)  # constraint flags, level
    bits.ue()  # number of the parameter set
    chroma = 1
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        chroma = bits.ue()
        lists = 12 if chroma == 3 else 8
        if chroma == 3 and bits.u():
            chroma = 0  # three separate planes are cropped like monochrome
        bits.ue(2)  # bit depths
        bits.u()
        if bits.u():
            _skip_scaling_lists(bits, lists)
    bits.ue()  # frame number length
    order = bits.ue()
    if order == 0:
        bits.ue()
    elif order == 1:
        bits.u()
        bits.ue(2)
        bits.ue(bits.ue())
    bits.ue()  # reference frames
    bits.u()
    width, height = (bits.ue() + 1) * 16, (bits.ue() + 1) * 16
    lines = 1 if bits.u() else 2  # 2: the height counts field pairs
    bits.u(lines)
    width, height = _cropped(bits, width, height * lines, chroma, lines)
    sar, color_range, codes, fps = (0, 1), "", (2, 2, 2), None
    if bits.u():
        if bits.u():
            shape = bits.u(8)
            wide, high = (bits.u(16), bits.u(16)) if shape == 255 else PIXEL_SHAPES.get(shape, (0, 1))
            if wide and high:
                sar = (wide // gcd(wide, high), high // gcd(wide, high))
        if bits.u():
            bits.u()  # overscan
        if bits.u():
            bits.u(3)
            color_range = "pc" if bits.u() else "tv"
            if bits.u():
                codes = bits.u(8), bits.u(8), bits.u(8)
        if bits.u():
            bits.ue(2)  # chroma position
        if bits.u():
            unit, scale = bits.u(32), bits.u(32)
            fps = Fraction(scale, 2 * unit) if unit and scale else None
    return Picture(width, height, sar, color_range, MATRICES.get(codes[2], ""), PRIMARIES.get(codes[0], ""),
                   TRANSFERS.get(codes[1], "")), fps


def _hevc_sps(nal: bytes) -> tuple[Picture, Fraction | None]:
    """The size only (H.265, 7.3.2.2.1): the player asks Twitch for H.264."""
    bits = _Bits(nal[2:])
    bits.u(4)
    layers = bits.u(3)
    bits.u(1 + 88 + 8)  # nesting flag, general profile and level
    present = [(bits.u(), bits.u()) for _ in range(layers)]
    if layers:
        bits.u(2 * (8 - layers))
    for profile, level in present:
        bits.u(88 * profile + 8 * level)
    bits.ue()
    chroma = bits.ue()
    if chroma == 3 and bits.u():
        chroma = 0
    width, height = bits.ue(), bits.ue()
    return Picture(*_cropped(bits, width, height, chroma)), None


@lru_cache(maxsize=64)
def _read_sps(nal: bytes, codec: str) -> tuple[Picture | None, Fraction | None]:
    try:
        return _hevc_sps(nal) if codec == "hevc" else _h264_sps(nal)
    except ValueError:
        return None, None


def _look_at_frame(stream: bytes, codec: str) -> tuple[bool | None, bytes]:
    """(decoding can start here, its SPS); None while `stream` ends before the first slice."""
    hevc, sps = codec == "hevc", b""
    at = stream.find(b"\x00\x00\x01")
    while 0 <= at < len(stream) - 12:
        following = stream.find(b"\x00\x00\x01", at + 3)
        kind = stream[at + 3] >> 1 & 0x3F if hevc else stream[at + 3] & 0x1F
        if kind == (33 if hevc else 7):
            if following < 0:
                break
            sps = stream[at + 3:following].rstrip(b"\x00")
        elif hevc and kind < 32:
            return 16 <= kind <= 21, sps
        elif not hevc and kind == 5:
            return True, sps
        elif not hevc and kind == 1:
            # Encoders with open groups mark their entry points with an SPS and
            # an I slice instead of an IDR picture.
            bits = _Bits(stream[at + 4:at + 12])
            return bool(sps) and bits.ue(2) % 5 == 2, sps
        at = following
    return None, sps


# ---------------------------------------------------------------------------
# Reading a piece
# ---------------------------------------------------------------------------

class _Aac(NamedTuple):
    frames: list[int]  # byte position of every frame that starts here
    rate: int = 0
    channels: int = 0
    length: int = 1920  # ticks per frame; 1024 samples at 48 kHz unless known better


def _aac(stream: bytes) -> _Aac:
    """The AAC frames (ADTS) in the payload of an audio PES."""

    def header(at: int) -> bool:
        return stream[at] == 0xFF and stream[at + 1] & 0xF6 == 0xF0 and stream[at + 2] >> 2 & 15 < len(ADTS_RATES)

    end = len(stream) - 7
    at = stream.find(b"\xff")
    while 0 <= at <= end and not header(at):
        at = stream.find(b"\xff", at + 1)
    if not 0 <= at <= end:
        return _Aac([])
    rate = ADTS_RATES[stream[at + 2] >> 2 & 15]
    channels = (stream[at + 2] & 1) << 2 | stream[at + 3] >> 6
    frames = []
    while at <= end and header(at):
        frames.append(at)
        at += max(7, (stream[at + 3] & 3) << 11 | stream[at + 4] << 3 | stream[at + 5] >> 5)
    return _Aac(frames, rate, {0: 2, 7: 8}.get(channels, channels), round(1024 * CLOCK / rate))


def _frame_rate(frame: float, named: Fraction | None) -> Fraction:
    """The rate the encoder names, unless its pictures come at a different one."""
    if named and abs(float(named) * frame - 1) < 0.05:
        return named
    nearest = min(COMMON_RATES, key=lambda rate: abs(float(rate) * frame - 1))
    return nearest if abs(float(nearest) * frame - 1) < 0.01 else Fraction(round(1000 / frame), 1000)


def _read_audio(packets: _Packets, info: TsInfo) -> None:
    units = packets.audio
    if not units:
        return
    aac = _aac(packets.unit(AUDIO, 0)[1])
    # Not ADTS (never seen from Twitch): its usual format is the best guess.
    info.audio_rate, info.channels = aac.rate or 48000, aac.channels or 2
    if not packets.video:
        last = _aac(packets.unit(AUDIO, len(units) - 1)[1])
        info.start, info.frame = units[0].pts / CLOCK, aac.length / CLOCK
        info.end = (units[0].pts + _around(units[-1].pts - units[0].pts)
                    + aac.length * max(1, len(last.frames))) / CLOCK


def _read_video(packets: _Packets, info: TsInfo) -> None:
    units = packets.video
    if not units:
        return
    # Relative to the first picture, so an overflow inside the piece does not matter.
    times = [_around(unit.pts - units[0].pts) for unit in units]
    shown = sorted(times)
    begin = (units[0].pts + shown[0]) % WRAP
    info.start, info.frames = begin / CLOCK, len(units)
    named, seen = None, set()
    for number, unit in enumerate(units):
        key, sps = _look_at_frame(packets.data[unit.body:(unit.packet + 1) * PACKET], info.video_codec)
        for limit in (16, 400):  # long SEI messages or a parameter set across two packets
            if key is None:
                key, sps = _look_at_frame(packets.unit(VIDEO, number, limit)[1], info.video_codec)
        if key:
            info.keyframes.append((unit.packet * PACKET, (begin + times[number] - shown[0]) / CLOCK))
        if sps and sps not in seen:
            seen.add(sps)
            picture, rate = _read_sps(sps, info.video_codec)
            if info.picture is None:
                info.picture, named = picture, rate
            elif picture != info.picture:
                info.picture = Picture(0, 0)  # changes on the way: equal to no target, so nobody copies it 1:1
    steps = sorted(b - a for a, b in pairwise(shown) if b > a)
    if steps:
        # Streams that came in through RTMP carry whole milliseconds (16, 17, 17 ms):
        # only the mean of the usual steps is the length of a frame.
        usual = steps[len(steps) // 2]
        near = [step for step in steps if usual < 2 * step < 3 * usual]
        info.frame = sum(near) / len(near) / CLOCK
    elif named:
        info.frame = float(1 / named)
    info.fps = _frame_rate(info.frame, named)
    info.end = (begin + shown[-1] - shown[0]) / CLOCK + info.frame


def inspect(data: bytes) -> TsInfo:
    """What a piece of MPEG-TS contains. Never raises: broken or empty data has `start` None."""
    info = TsInfo()
    try:
        data = _aligned(data)
        _read_tables(data, info)
        packets = _Packets(data, info)
        _read_audio(packets, info)
        _read_video(packets, info)
    except (IndexError, ValueError, TypeError, ZeroDivisionError):
        return TsInfo()
    return info


# ---------------------------------------------------------------------------
# Cutting and moving
# ---------------------------------------------------------------------------

def cut(data: bytes, info: TsInfo, start: float | None, end: float | None) -> bytes:
    """From the keyframe at `start` up to the one at `end` (None = as far as the data goes), tables first.

    Each is the first keyframe that is not more than one frame plus 50 ms early.
    Two cuts at the same time therefore share no picture and lose none.

    Audio goes by its own time stamps, never by its place in the file: it may
    be written seconds ahead of the pictures or behind them, one AAC frame per
    PES or ten, and a segment that ends there may have one frame more than one
    that goes on. A part gets every audio PES that can belong to it, and
    TsWriter leaves out what the piece before it already had.
    """
    packets = _Packets(data, info)
    video, audio, marks = packets.video, packets.audio, packets.marks
    keys = {position // PACKET: time for position, time in info.keyframes}

    def find(time: float) -> _Pes | None:
        early = _ticks(-info.frame - 0.05)
        return next((unit for unit in video
                     if unit.packet in keys and _around(_ticks(keys[unit.packet] - time)) >= early), None)

    first = find(start) if start is not None else None
    last = find(end) if end is not None else None
    if (start is not None and first is None) or (last and last is video[0]):
        return b""
    if first and first is video[0]:
        first = None  # nothing but its own audio can be in front of it
    begin, stop = first.packet if first else 0, last.packet if last else packets.count
    kept = bytearray(packets.count)
    kept[begin:stop] = marks[begin:stop].translate(_match(VIDEO, 0xFF, VIDEO))
    for unit, following in zip_longest(audio, audio[1:]):
        # From the PES that is still sounding shortly before the first keyframe is decoded.
        early = first and following and _around(following.pts - first.dts) <= -EARLY_AUDIO
        if early or last and _around(unit.pts - last.pts) >= LATE_AUDIO:
            continue
        for packet in _find_all(marks, AUDIO, unit.packet, following.packet if following else packets.count):
            kept[packet] = AUDIO
    if VIDEO not in kept[begin:stop]:
        return b""
    return _tables(info.video_pid, info.video_codec, info.audio_pid) + _joined(packets.data, kept)


def shift(data: bytes, info: TsInfo, seconds: float) -> bytes:
    """The same piece with all its time stamps moved."""
    packets = _Packets(data, info)
    moved = bytearray(packets.data)
    _move(moved, packets.marks, packets.video + packets.audio, _ticks(seconds))
    return bytes(moved)


def fill(data: bytes, info: TsInfo, size: int) -> bytes:
    """An encoded piece of at least `size` bytes: H.264 filler data behind its last picture."""
    count = -((len(data) - size) // PACKET)
    if count <= 0 or info.video_codec != "h264" or info.video_pid is None:
        return data
    head = bytes((0x47, info.video_pid >> 8, info.video_pid & 0xFF, 0x10))
    filler = (b"\x00\x00\x00\x01\x0c".ljust(count * (PACKET - 4) - 1, b"\xff")) + b"\x80"
    return data + b"".join([head + filler[at:at + PACKET - 4] for at in range(0, len(filler), PACKET - 4)])


def _move(data: bytearray, marks: bytes, units: list[_Pes], ticks: int) -> None:
    """Move PTS, DTS and PCR; the 27 MHz part of the PCR stays as it is."""
    if not ticks % WRAP:
        return
    for unit in units:
        _put_stamp(data, unit.stamps, unit.pts + ticks)
        if unit.both:
            _put_stamp(data, unit.stamps + 5, unit.dts + ticks)
    for packet in _find_all(data[3::PACKET].translate(_match(0x20, 0x20))):
        at = packet * PACKET + 6
        if marks[packet] and data[at - 2] > 6 and data[at - 1] & 0x10:
            clock = (int.from_bytes(data[at:at + 5], "big") >> 7) + ticks
            data[at:at + 5] = (clock % WRAP << 7 | data[at + 4] & 0x7F).to_bytes(5, "big")


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def _audio_packets(pts: int, body: bytes) -> list[bytes]:
    """One audio PES as transport packets; PID and counter follow later."""
    pes = bytearray(b"\x00\x00\x01\xc0\x00\x00\x84\x80\x05\x20\x00\x00\x00\x00") + body
    pes[4:6] = (len(pes) - 6 & 0xFFFF).to_bytes(2, "big")
    _put_stamp(pes, 9, pts)
    packets = []
    for at in range(0, len(pes), PACKET - 4):
        part = bytes(pes[at:at + PACKET - 4])
        spare = PACKET - 4 - len(part)
        if spare:  # an adaptation field fills the last packet up
            part = bytes((spare - 1,)) + b"\x00"[:spare - 1].ljust(spare - 1, b"\xff") + part
        packets.append(bytes((0x47, 0 if at else 0x40, 0, 0x30 if spare else 0x10)) + part)
    return packets


def _silent_frame(frame: bytes, channels: int) -> bytes:
    """An AAC frame like `frame` with nothing in it (ISO 14496-3: no bands, so no scale factors and no data)."""
    body = {1: b"\x00\x00\x00\x07", 2: b"\x21\x00\x00\x00\x00\x1c"}.get(channels)
    if not body:
        return b""  # Twitch has mono and stereo only
    size = 7 + len(body)
    return bytes((0xFF, frame[1] | 1, frame[2], frame[3] & 0xC0, size >> 3, size << 5 & 0xFF | 0x1F, 0xFC)) + body


class TsWriter:
    """Writes pieces one after the other as a single stream.

    Time stamps, counters, PIDs and tables of the output go on as if everything
    came from one encoder. A piece that continues the one before keeps its own
    time stamps. Any other piece (the card, content behind a gap or behind a
    restart of the streamer's encoder) is moved to where the output ends.
    """

    def __init__(self, write: Callable[[bytes], None]):
        self.end: float | None = None
        self._write = write
        self._shift = 0  # output minus file, in ticks
        self._end = 0  # `end` in ticks
        self._last_pts = 0
        self._last_dts: int | None = None
        self._audio_end: int | None = None
        self._audio_lag = 0  # where the audio would end by its number of samples, minus _audio_end
        # An AAC frame with nothing in it, like the ones of the stream; 48 kHz stereo until the first sound comes.
        self._silent = _silent_frame(b"\xff\xf1\x4c\x80", 2)
        self._silent_length = 1920
        self._counters = {VIDEO: 0, AUDIO: 0}
        self._codec: str | None = None  # of the video
        self._version = 0
        self._written = 0

    def put(self, data: bytes, info: TsInfo) -> float:
        """Write one piece. Returns how far it was moved beyond the shift so far (0.0 = it fits as it is)."""
        if info.start is None or info.end is None:
            return 0.0
        packets = _Packets(data, info)
        begin, moved, follows = _ticks(info.start), 0, False
        place = begin
        if self.end is not None:
            place = self._end + _around(begin + self._shift - self._end)
            follows = self._last_pts < place <= self._end + JOIN_GAP
            if not follows:
                moved, place = self._end - place, self._end
        self._shift = place - begin
        out, marks = bytearray(packets.data), bytearray(packets.marks)
        if not follows:
            for kind, units in ((VIDEO, packets.video), (AUDIO, packets.audio)):
                # The end of a PES that starts in another piece.
                for packet in _find_all(marks, kind, 0, units[0].packet if units else None):
                    marks[packet] = 0
        span = max(1, _ticks(info.end - info.start))
        audio, silence = self._new_audio(packets, out, marks, begin, span)
        _move(out, marks, packets.video + audio, self._shift)
        self._order_decoding(out, packets.video, begin)
        if silence:
            out, marks = bytearray(silence) + out, bytes((AUDIO,)) * (len(silence) // PACKET) + marks
        self._label(out, marks)
        self._write(self._program(info) + _joined(out, marks))
        self._end = place + span
        self.end = self._end / CLOCK
        self._last_pts = max((place + _around(unit.pts - begin) for unit in packets.video), default=self._end - 1)
        return moved / CLOCK

    def _program(self, info: TsInfo) -> bytes:
        """Tables in front of every piece. There is always sound in them: the muxer behind this knows only the
        tracks from the start, and the sound of some streams begins after the picture."""
        codec = info.video_codec or self._codec or ""
        if codec != self._codec:
            self._version += self._codec is not None
            self._codec = codec
        tables = bytearray(_tables(VIDEO_PID if codec else None, codec, AUDIO_PID, self._version))
        for packet in (0, PACKET):
            tables[packet + 3] |= self._written % 16
        self._written += 1
        return bytes(tables)

    def _new_audio(self, packets: _Packets, out: bytearray, marks: bytearray, begin: int,
                   span: int) -> tuple[list[_Pes], bytes]:
        """Make the audio go on where it ended: (PES packets that stay as they are, silence to put in front).

        Leaves out what comes before that point, in single AAC frames, because
        a PES may hold old and new ones. The same rule keeps the sound of
        skipped content out of the card.

        Two sources do not share the same grid of frames, so half a frame too
        much or too little remains at a seam. That is counted (`_audio_lag`) and
        evened out at the next ones: many players go by the number of samples,
        and after a minute of card pieces they would be 0.15 s off.
        """
        base, times = begin + self._shift, {}  # number of the PES: its time in the output
        for number, unit in enumerate(packets.audio):
            moment = base + _around(unit.pts - begin)
            if -STRAY < moment - base < span + STRAY:
                times[number] = moment
            else:  # a broken time stamp; no player gets past it
                for packet in packets.unit(AUDIO, number)[0]:
                    marks[packet] = 0
        if self._audio_end is None and (not times or times[min(times)] > base + CLOCK // 2):
            self._audio_end = base  # the stream begins before its sound does
        if not times:
            return [], self._fill(base + span)
        numbers = list(times)
        tail = packets.unit(AUDIO, numbers[-1])[1]
        aac = _aac(tail)
        length, half = aac.length, aac.length // 2
        if aac.frames:
            self._silent, self._silent_length = _silent_frame(tail[aac.frames[0]:], aac.channels), length
        first = times[numbers[0]]
        silence = self._fill(first)
        due = base - CLOCK // 20 if self._audio_end is None else self._audio_end + self._audio_lag
        while numbers and times[numbers[0]] < due - half:
            number = numbers.pop(0)
            places, body = packets.unit(AUDIO, number)
            frames = _aac(body).frames
            old = (due - half - times[number] + length - 1) // length
            rest = []
            if old < len(frames):
                first = times[number] + old * length
                rest = _audio_packets(first, body[frames[old]:])
            for packet, content in zip(places, rest, strict=False):
                out[packet * PACKET:(packet + 1) * PACKET] = content
            for packet in places[len(rest):]:
                marks[packet] = 0
            if rest:
                break
            if not numbers:
                return [], self._fill(base + span)  # all of it was old
            first = times[numbers[0]]
        lag = due - first  # more than half a frame only behind a hole that stays
        self._audio_lag = lag if -half < lag <= half and self._audio_end is not None else 0
        self._audio_end = max(times.values()) + length * max(1, len(aac.frames))
        return [packets.audio[number] for number in numbers], silence

    def _fill(self, until: int) -> bytes:
        """Silence from where the audio ended up to `until`, in whole AAC frames."""
        if self._audio_end is None or not self._silent:
            return b""
        length, missing = self._silent_length, until - self._audio_end - self._audio_lag
        if not length // 2 <= missing <= AUDIO_HOLE:
            return b""
        count, begin = (missing + length // 2) // length, self._audio_end
        self._audio_end += count * length
        return b"".join(_audio_packets(begin, self._silent * count))

    def _order_decoding(self, out: bytearray, video: list[_Pes], begin: int) -> None:
        """Keep the decoding times rising across the seam.

        Pictures behind B-frames are decoded a few frames before they are shown.
        After a piece without B-frames (the card, a re-encoded segment) the first
        ones would come before the last one written. They share the room that is
        left; when a picture is shown does not change.
        """
        shift, before = self._shift, self._last_dts
        due = [begin + shift + _around(unit.dts - begin) for unit in video]
        if before is not None:
            late = next((n for n, dts in enumerate(due) if dts - before > n), len(due))
            room = (due[late] if late < len(due) else before + late + 1) - before
            for n in range(late):
                due[n] = before + (n + 1) * room // (late + 1)
                if video[n].both:
                    _put_stamp(out, video[n].stamps + 5, due[n])
        if due:
            self._last_dts = due[-1]

    def _label(self, out: bytearray, marks: bytes) -> None:
        """PIDs and continuity counters."""
        flags = bytes(out[3::PACKET])
        for packet in _find_all(flags.translate(_match(0x20, 0x20))):
            if out[packet * PACKET + 4]:
                out[packet * PACKET + 5] &= 0x7F  # no discontinuity: that is the point of this class
        silent = [packet for packet in _find_all(flags.translate(_match(0, 0x10))) if marks[packet]]
        counted = bytearray(marks)
        for packet in silent:
            counted[packet] = 0  # a packet without payload repeats the counter
        counters = bytearray(len(marks))
        before = dict(self._counters)
        for kind, runs in RUNS.items():
            count = self._counters[kind]
            for run in runs.finditer(counted):
                size = run.end() - run.start()
                counters[run.start():run.end()] = (bytes(range(16)) * (size // 16 + 2))[count:count + size]
                count = (count + size) % 16
            self._counters[kind] = count
        for packet in silent:
            last = counted.rfind(marks[packet], 0, packet)
            counters[packet] = counters[last] if last >= 0 else (before[marks[packet]] - 1) % 16
        out[1::PACKET] = out[1::PACKET].translate(PID_HIGH)
        out[2::PACKET] = marks.translate(PID_LOW)
        out[3::PACKET] = (_number(flags.translate(CONTROL)) | _number(counters)).to_bytes(len(marks), "little")
