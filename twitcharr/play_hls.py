"""Read Twitch's HLS playlists: qualities, segments and the ads stitched into them.

What Twitch writes (checked December 2026 against nine recorded sessions with 7,047 segments):

- A live playlist lists 14 finished segments of 2 s. EXT-X-TWITCH-LIVE-SEQUENCE numbers the content the same way in
  every session and quality, counted from the line of the tag. MEDIA-SEQUENCE is only valid within one session: it
  stands still during an ad break and is shifted afterwards.
- Every ad has a DATERANGE of the class "twitch-stitched-ad". It shows up one playlist before the first ad segment.
  "twitch-stream-source" ranges name what plays from a moment on; "live" marks the end of a break to the millisecond.
- Content of a live broadcast has the EXTINF title "live". Reruns and premieres have content without it, so another
  title alone never makes a segment an ad.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import urljoin

LIVE = "live"
# The date range of an ad and the dates of its segments differ by a few milliseconds.
START_TOLERANCE = 0.5
# Ads of one break follow each other directly; a longer gap has content in it.
BREAK_GAP = 1.5

_ATTRIBUTE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_QUALITY = re.compile(r"(\d{3,4})p(\d{0,3})")


@dataclass(frozen=True)
class Variant:
    """One quality of a session."""

    name: str  # as Streamlink calls it: "1080p60", "480p"
    group: str  # Twitch's own name: "chunked" for the source, else like "720p60"
    width: int
    height: int
    fps: float
    mbps: float
    codecs: str
    url: str = field(repr=False)  # contains an access token

    @property
    def portrait(self) -> bool:
        return self.height > self.width


@dataclass
class Master:
    variants: list[Variant]  # best first, portrait pictures last
    country: str  # where Twitch sees the request coming from
    stream_time: float | None  # seconds since the broadcast began


@dataclass(frozen=True)
class Segment:
    url: str = field(repr=False)
    duration: float
    seq: int  # MEDIA-SEQUENCE number, only valid within the session
    num: int | None  # number of the live content, the same in every session; None for ads and in recordings
    date: float | None
    ad: bool
    map_url: str = ""
    discontinuity: bool = False


@dataclass(frozen=True)
class Spot:
    """One ad of a break as its date range describes it."""

    start: float
    duration: float  # 0 = not given
    position: int  # 0 = first ad of the break
    count: int  # ads in the break, as far as Twitch knew at that moment
    filled: float  # seconds of the whole break without the padding of each ad, 0 = not given
    roll: str = ""  # "PREROLL", "MIDROLL"

    @property
    def end(self) -> float:
        return self.start + self.duration


@dataclass
class Playlist:
    segments: list[Segment]  # finished ones only, no EXT-X-TWITCH-PREFETCH
    ended: bool = False
    target: float = 2.0
    elapsed: float | None = None  # broadcast time at the first segment
    spots: dict[float, Spot] = field(default_factory=dict)  # start of each ad -> ad
    sources: list[tuple[float, str]] = field(default_factory=list)  # (from when, what plays), sorted
    map_url: str = ""


# --- small helpers -----------------------------------------------------------

def _attributes(line: str) -> dict[str, str]:
    return {name: value.strip('"') for name, value in _ATTRIBUTE.findall(line.partition(":")[2])}


def _number(text: str | None, default: float = 0.0) -> float:
    try:
        value = float(text or "")
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def _seconds(text: str | None) -> float | None:
    value = _number(text, -1.0)
    return value if value >= 0 else None


def timestamp(text: str | None) -> float | None:
    """Unix time of a date as Twitch writes it."""
    try:
        moment = datetime.fromisoformat(text or "")
        return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()
    except (ValueError, OverflowError):
        return None


def _is_playlist(text: str) -> bool:
    return text[:64].lstrip("\ufeff \t\r\n").startswith("#EXTM3U")


def _tag(attributes: dict[str, str], ending: str) -> str:
    """Twitch writes X-TV-TWITCH-…, Amazon's IVS documentation X-NET-LIVE-VIDEO-… for the same thing."""
    for name, value in attributes.items():
        if name.endswith(ending):
            return value
    return ""


# --- master playlist -----------------------------------------------------------

def parse_master(text: str, base_url: str) -> Master:
    """The qualities of a session. Raises ValueError when `text` is no playlist at all."""
    if not _is_playlist(text):
        raise ValueError("the answer is no playlist")
    names: dict[str, str] = {}
    session: dict[str, str] = {}
    found: dict[str, Variant] = {}
    info: dict[str, str] | None = None
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            info = _attributes(line)
        elif line.startswith("#EXT-X-MEDIA:"):
            media = _attributes(line)
            if media.get("TYPE") == "VIDEO":
                names[media.get("GROUP-ID", "")] = media.get("NAME", "")
        elif line.startswith("#EXT-X-SESSION-DATA:"):
            data = _attributes(line)
            session[data.get("DATA-ID", "")] = data.get("VALUE", "")
        elif line.startswith("#EXT-X-TWITCH-INFO:"):
            session.update(_attributes(line))
        elif line and not line.startswith("#") and info is not None:
            variant = _variant(info, names, urljoin(base_url, line))
            if variant is not None:
                found.setdefault(variant.url, variant)
            info = None
    variants = sorted(found.values(), key=lambda v: (not v.portrait, v.height, v.fps, v.mbps), reverse=True)
    country = session.get("USER-COUNTRY", "").upper()
    return Master(variants, country if re.fullmatch(r"[A-Z]{2}", country) else "", _seconds(session.get("STREAM-TIME")))


def _variant(info: dict[str, str], names: dict[str, str], url: str) -> Variant | None:
    group = info.get("VIDEO", "")
    stable = info.get("STABLE-VARIANT-ID", "")
    labels = [names.get(group, ""), info.get("IVS-NAME", ""), group, stable]
    if any(label.lower().startswith("audio") for label in labels):
        return None
    name = ""
    for label in labels:
        label = re.sub(r"\s*\(source\)$", "", label.strip())
        if _QUALITY.fullmatch(label):
            name = label
            break
    size = re.fullmatch(r"(\d+)x(\d+)", info.get("RESOLUTION", ""))
    width, height = (int(size.group(1)), int(size.group(2))) if size else (0, 0)
    fps = _number(info.get("FRAME-RATE"))
    if name:
        lines, rate = _QUALITY.fullmatch(name).groups()
        name = f"{lines}p" if rate == "30" else name  # "480p" and "480p30" are the same quality
        fps = fps or float(rate or 30)
        if not height:
            height, width = int(lines), round(int(lines) * 8 / 9) * 2
    if not height:
        return None  # sound only
    fps = fps or 30.0
    whole = math.ceil(fps - 0.05)  # 59.94 is called 60
    if height > width or info.get("IVS-GROUPS", "").lower() == "portrait":
        name = f"{height}p{whole}_portrait"
    elif not name:
        name = f"{height}p" if whole == 30 else f"{height}p{whole}"
    if not group:
        group = "chunked" if info.get("IVS-VARIANT-SOURCE") == "source" else stable or name
    return Variant(name, group, width, height, fps, _number(info.get("BANDWIDTH")) / 1e6, info.get("CODECS", ""), url)


# --- live and archive playlists --------------------------------------------------

def parse_playlist(text: str, base_url: str) -> Playlist:
    """A live playlist or one of a recording. Raises ValueError when `text` is no playlist at all.

    Recordings grow to several thousand segments and are read every few seconds, hence the plain loop.
    """
    if not _is_playlist(text):
        raise ValueError("the answer is no playlist")
    folder = re.sub(r"[?#].*", "", base_url, flags=re.DOTALL)
    folder = folder[:folder.rfind("/") + 1]
    listed: list[tuple] = []
    numbers: dict[int, int] = {}  # position in `listed` -> LIVE-SEQUENCE written in front of it
    playlist = Playlist([])
    first = 0
    duration = 0.0
    title = map_url = ""
    date: float | None = None
    discontinuity = False
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line[0] != "#":
            if "/" not in line and ":" not in line:
                line = folder + line
            elif not line.startswith(("https://", "http://")):
                line = urljoin(base_url, line)
            listed.append((line, duration, date, title, map_url, discontinuity))
            # A segment without a date of its own starts where the one before it ends.
            date = None if date is None else date + duration
            duration, title, discontinuity = 0.0, "", False
        elif line.startswith("#EXTINF:"):
            length, _, title = line[8:].partition(",")
            duration = max(0.0, _number(length))
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            date = timestamp(line[25:])
        elif line.startswith("#EXT-X-DATERANGE:"):
            _read_range(_attributes(line), playlist)
        elif line == "#EXT-X-DISCONTINUITY":
            discontinuity = True
        elif line.startswith("#EXT-X-TWITCH-LIVE-SEQUENCE:"):
            numbers[len(listed)] = int(_number(line[28:]))
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            first = int(_number(line[22:]))
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            playlist.target = _number(line[22:], 2.0) or 2.0
        elif line.startswith("#EXT-X-TWITCH-ELAPSED-SECS:"):
            playlist.elapsed = _seconds(line[27:])
        elif line.startswith("#EXT-X-MAP:"):
            uri = _attributes(line).get("URI", "")
            map_url = urljoin(base_url, uri) if uri else ""
        elif line == "#EXT-X-ENDLIST":
            playlist.ended = True
    playlist.sources.sort()
    ads = _Ads(playlist.spots, playlist.sources) if playlist.spots else None
    segments = playlist.segments
    number: int | None = None
    for index, (url, duration, date, title, init, discontinuity) in enumerate(listed):
        number = numbers.get(index, number)
        ad = ads.is_ad(title, date, duration, number is not None) if ads else "Amazon" in title
        segments.append(Segment(url, duration, first + index, None if ad else number, date, ad, init, discontinuity))
        if ad:
            number = None  # the content went on during the ad: only the next tag knows its number
        elif number is not None:
            number += 1
    playlist.map_url = next((s.map_url for s in reversed(segments) if not s.ad), map_url)
    return playlist


def _read_range(attributes: dict[str, str], playlist: Playlist) -> None:
    kind = attributes.get("CLASS", "")
    marker = attributes.get("ID", "")
    start = timestamp(attributes.get("START-DATE"))
    if start is None:
        return
    if kind.endswith("stitched-ad") or marker.startswith("stitched-ad-"):
        duration = _number(attributes.get("DURATION"))
        if duration <= 0:
            # The ID repeats it: stitched-ad-<Unix time>-<nanoseconds>
            duration = max(0.0, _number(marker.rpartition("-")[2]) / 1e9) if marker.count("-") >= 3 else 0.0
        playlist.spots[start] = Spot(
            start, duration, int(_number(_tag(attributes, "-AD-POD-POSITION"))),
            max(1, int(_number(_tag(attributes, "-AD-POD-LENGTH"), 1.0))),
            max(0.0, _number(_tag(attributes, "-AD-POD-FILLED-DURATION"))), _tag(attributes, "-AD-ROLL-TYPE"))
    elif kind.endswith("stream-source"):
        name = _tag(attributes, "-STREAM-SOURCE")
        if name:
            playlist.sources.append((start, name))


class _Ads:
    """Tells the ads in one playlist from the content."""

    def __init__(self, spots: dict[float, Spot], sources: list[tuple[float, str]]):
        self.spots = sorted(spots.values(), key=lambda spot: spot.start)
        self.sources = sources
        before = [name for start, name in sources if start < self.spots[0].start - START_TOLERANCE]
        self.own = {LIVE, before[-1]} if before else {LIVE}  # what the channel itself sends

    def is_ad(self, title: str, date: float | None, duration: float, numbered: bool) -> bool:
        """`numbered`: a LIVE-SEQUENCE tag counts this segment as content."""
        title = title.strip()
        if title == LIVE:
            return False
        if "Amazon" in title or date is None:
            return True
        half = duration / 2  # the range of an ad may reach a millisecond into the content after it
        for spot in self.spots:
            if spot.start - START_TOLERANCE <= date < spot.end - half:
                return True
        playing = [(start, name) for start, name in self.sources if start <= date + 0.05]
        if numbered or not playing or playing[-1][1] in self.own:
            return False
        # Not known as content and outside the marked ads. Twitch does not always mark every ad of a break (one
        # recorded break announced five and marked one), so what else it says about this moment decides.
        since = playing[-1][0]
        return any(abs(spot.start - since) <= START_TOLERANCE  # an ad that runs longer than its range
                   or spot.position == 0 and spot.start <= date < spot.start + spot.filled - half
                   for spot in self.spots)


class AdWatch:
    """Follows the ad breaks of one session, playlist by playlist."""

    def __init__(self) -> None:
        self._ahead = False
        self._spots: list[Spot] = []  # the ads of the latest break, with the largest numbers seen for each
        self._over: float | None = None  # when the content came back
        self._own = LIVE  # name of the channel's own source; reruns may call it something else
        self._listed: float | None = None  # end of the newest segment
        self.room = 0.0  # seconds of content that Twitch still publishes before the announced ad

    def feed(self, playlist: Playlist) -> None:
        segments = playlist.segments
        starts = [spot.start for spot in playlist.spots.values()]
        for start, name in playlist.sources[:1]:
            if not any(abs(start - other) <= START_TOLERANCE for other in starts):
                self._own = name
        if playlist.spots:
            self._merge(playlist.spots)
        elif not any(segment.ad for segment in segments):
            self._spots, self._over = [], None  # the break has left the playlist
        if self._spots:
            last = self._spots[-1].start
            back = [start for start, name in playlist.sources if start > last + 0.01 and name in (LIVE, self._own)]
            if back:
                self._over = back[0]
            elif self._over is not None and self._over <= last:
                self._over = None  # another ad follows
        self._ahead = self._coming(playlist)

    def _merge(self, listed: dict[float, Spot]) -> None:
        spots = {spot.start: spot for spot in self._spots}
        for spot in listed.values():
            old = next((s for s in spots.values() if abs(s.start - spot.start) <= 0.25), None)
            if old is not None:
                del spots[old.start]
                spot = replace(spot, count=max(spot.count, old.count), filled=max(spot.filled, old.filled),
                               duration=spot.duration or old.duration)
            spots[spot.start] = spot
        ordered = sorted(spots.values(), key=lambda s: s.start)
        begin = len(ordered) - 1
        while begin and ordered[begin].start - ordered[begin - 1].end <= BREAK_GAP:
            begin -= 1
        self._spots = ordered[begin:]

    def _coming(self, playlist: Playlist) -> bool:
        last = playlist.segments[-1] if playlist.segments else None
        end = self._listed = last.date + last.duration if last is not None and last.date is not None else None
        self.room = 0.0
        if last is None:
            return bool(self._spots) and self._over is None
        if last.ad:  # after the end of the break, too: an ad that Twitch has not marked
            return self._over is None or last.date is not None and last.date >= self._over
        if end is None:
            return False
        starts = [spot.start for spot in playlist.spots.values() if spot.start >= end - START_TOLERANCE]
        self.room = min(starts, default=end) - end
        return bool(starts)

    @property
    def ahead(self) -> bool:
        """An ad is running, or announced to follow the last segment. False again once the content is back."""
        return self._ahead

    def end(self) -> float | None:
        """When the content comes back after the running or announced break, as a date in this session's playlist.

        Also known for a break that is over, as long as Twitch lists it (14-38 s). None without a break.
        """
        if self._over is not None or not self._spots:
            return self._over
        end = 0.0
        pod: list[Spot] = []
        for spot in self._spots:
            if spot.position == 0:
                pod = []
            pod.append(spot)
            end = max(end, _expected_end(pod))
        return end

    def length(self) -> float:
        """Known length of the whole break in seconds, over all of its ads. 0 without a break."""
        end = self.end()
        return max(0.0, end - self._spots[0].start) if end is not None and self._spots else 0.0

    def left(self) -> float:
        """Seconds of ads that Twitch has not listed yet, as far as known."""
        end = self.end()
        return max(0.0, end - self._listed) if end is not None and self._listed is not None else 0.0


def _expected_end(pod: list[Spot]) -> float:
    """End of a break from the ads known so far. Twitch lists the later ones only shortly before they start."""
    known = pod[-1].end
    declared = pod[0].start + max(spot.filled for spot in pod) if pod[0].position == 0 else 0.0
    missing = max(spot.count for spot in pod) - pod[-1].position - 1
    if missing > 0 and declared <= known + 1.0:
        # The declared length does not cover the ads still to come: they are about as long as the ones before.
        return known + missing * sum(spot.duration for spot in pod) / len(pod)
    return max(known, declared)
