"""The things the player works with: jobs, pieces of video, what a session lists, clocks. No decisions here."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .play_hls import AdWatch, Playlist, Segment, Variant
from .play_http import HttpError, HttpStatus, Progress
from .play_sources import NotAvailable, Offline, Session, Temporary
from .play_ts import CLOCK, WRAP, Picture, TsInfo

# Time stamps start over after 26.5 hours.
WRAP_SECONDS = WRAP / CLOCK
# Pieces this close to each other continue one another.
JOIN = 0.35
# Usual length of a live segment. The broadcaster's key frames decide: 4 or 8 s happen as well, so whatever depends on
# it asks for the length on the channel (`Feed.step`).
SEGMENT_SECONDS = 2.0
# Where they differ, the longest of the last ones counts.
STEP_SEGMENTS = 15
# Twitch keeps segments loadable for a while after they left the playlist.
KEEP_NUMBERS = 30
# Live numbers start again with each broadcast. The dates of two sessions differ by about a second.
NEW_SECONDS = 10.0


def near(time_stamp: float, reference: float | None) -> float:
    """`time_stamp` on the axis of `reference`, whatever happened at the wrap."""
    if reference is None:
        return time_stamp
    return time_stamp + round((reference - time_stamp) / WRAP_SECONDS) * WRAP_SECONDS


def reason(error: Exception | None) -> str:
    """Why something did not work, as text for the log: no addresses, no tokens."""
    if error is None:
        return "empty answer"
    if isinstance(error, HttpStatus):
        return f"HTTP {error.status}"
    if isinstance(error, HttpError | NotAvailable | Offline | Temporary):
        return str(error) or type(error).__name__
    return "took too long" if isinstance(error, TimeoutError) else type(error).__name__


@dataclass(eq=False)
class Job:
    """Slow work in the world. Exactly one of `result` and `error` is set once `finished` is."""

    kind: str
    args: tuple
    started: float
    limit: float
    progress: Progress | None = None
    finished: float | None = None
    result: object = None
    error: Exception | None = None

    @property
    def gone(self) -> bool:
        """The server says that this address leads nowhere (any more)."""
        return isinstance(self.error, HttpStatus) and self.error.status in (403, 404, 410)


# A download that is nearly there goes on when it needs no longer than this.
SOON_SECONDS = 2.0


@dataclass(eq=False)
class Piece:
    """A live segment or a part of the recording on its way from Twitch to the output."""

    segment: Segment | None
    variant: Variant
    num: int | None = None  # live number, None = from the recording
    feed: Feed | None = None
    seen: float = 0.0  # when Twitch published it
    state: str = "new"  # new, loading, loaded, scaling, ready, failed
    data: object = None
    info: TsInfo | None = None
    job: Job | None = None
    # Requests for it before `job` that had no answer when the next one was made, with session and quality of each.
    earlier: list[tuple[Job, Feed | None, Variant]] = field(default_factory=list)
    tries: int = 0
    uncopied: int = 0  # so often it could not be copied into the format of the stream
    got: int = 0  # bytes that had arrived when it was looked at last
    again: float = 0.0  # next attempt not before
    busy: float = 0.0  # seconds the line was busy with it
    extra: bool = False  # the same segment in another quality, and nobody waits for it (play_upgrade, play_detour)
    marks: list[tuple[float, int, float]] = field(default_factory=list)  # moment, bytes that were there, `busy`
    left: float = 0.0  # seconds until the rest is there, as far as that can be told

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    @property
    def at_hand(self) -> bool:
        return self.state in ("loaded", "scaling", "ready")

    @property
    def numbered(self) -> bool:
        """Twitch gave it a live number, which is the same in every session."""
        return self.segment is not None and self.segment.num is not None

    @property
    def nearly_there(self) -> bool:
        """Most of it is loaded, and the rest comes soon: no reason to start all over."""
        progress = self.job.progress if self.job else None
        return (progress is not None and progress.size > 0 and progress.bytes >= 0.7 * progress.size
                and self.left <= SOON_SECONDS)

    @property
    def length(self) -> float:
        return self.info.end - self.info.start

    def start(self, reference: float | None) -> float:
        """Time stamp of its start on the axis of `reference`."""
        return near(self.info.start, reference)

    def key_from(self, seconds: float) -> float | None:
        """The key frame at `seconds` after the start, or the first one later. None = there is none before the end."""
        keys = [key - self.info.start for _, key in self.info.keyframes]
        keys = [key for key in keys if seconds - JOIN <= key < self.length - JOIN]
        if seconds <= JOIN:
            keys.append(0.0)
        # An encoder may set two in quick succession: the closer one repeats less.
        return min(keys, key=lambda key: abs(key - seconds), default=None)

    def key_near(self, seconds: float, after: float) -> float:
        """The key frame closest to `seconds` after the start, but later than `after`; the end counts as one."""
        keys = [key - self.info.start for _, key in self.info.keyframes]
        return min([self.length, *(key for key in keys if key > after + JOIN)], key=lambda key: abs(key - seconds))


@dataclass(frozen=True)
class Choice:
    """What goes out next: `piece` from `begin` to `finish` (seconds after its start), not before the moment `at`."""

    piece: Piece
    begin: float
    finish: float
    at: float


class EdgeClock:
    """When does Twitch publish the content that ends at a given time stamp (or date)?

    `lag` = clock minus time stamp. The smallest value of the last minute is the true one: what lies above it is
    our own delay in looking.
    """

    KEEP_SECONDS = 60.0

    def __init__(self) -> None:
        self.samples: list[tuple[float, float]] = []
        self.assumed: float | None = None

    def note(self, seen: float, end: float) -> None:
        self.samples.append((seen, seen - end))
        while len(self.samples) > 5 and self.samples[0][0] < seen - self.KEEP_SECONDS:
            self.samples.pop(0)

    def assume(self, seen: float, end: float) -> None:
        """A first guess, used until there is a real sample."""
        self.assumed = seen - end

    def reset(self) -> None:
        self.samples, self.assumed = [], None

    def move(self, seconds: float) -> None:
        """The time stamps go on `seconds` further down."""
        self.samples = [(seen, lag + seconds) for seen, lag in self.samples]
        self.assumed = None if self.assumed is None else self.assumed + seconds

    @property
    def lag(self) -> float | None:
        return min(lag for _, lag in self.samples) if self.samples else self.assumed


class Reserve:
    """Playing time left for a viewer who joined at a bad moment, right after a write.

    A new viewer starts `behind` seconds before the newest data, the first one with what there is. `total` is what went
    out in seconds; total minus clock is the level, and nobody joined at a higher one than `peak`. What goes out in a
    hurry around an ad break does not count for that: too few join in just that second.
    """

    def __init__(self, behind: float) -> None:
        self.behind = behind
        self.total = 0.0
        self.peak: float | None = None
        self.floor = 0.0  # the level at which the first viewer has nothing left
        self.step = SEGMENT_SECONDS  # length of the live segments: the level swings by this much all the time

    def wrote(self, now: float, seconds: float, over: float = 0.0, usual: bool = True) -> None:
        """`seconds` went out, the last `over` of them spread over as many seconds from now on.

        `usual` = in the normal flow, not around an ad break.
        """
        level = self.total - now
        first = self.peak is None
        self.peak = level if first else min(self.peak, level + max(self.behind, self.step))  # empty is empty
        self.floor = level if first else min(self.floor, level)
        self.total += seconds
        if usual or first:
            self.peak = max(self.peak, self.total - over - now)

    @property
    def due(self) -> float:
        """When the next piece goes out if everything runs as usual."""
        return self.total - (self.peak or 0.0) + self.step

    @property
    def depth(self) -> float:
        """Seconds in hand right after a write if everything runs as usual."""
        return max(self.step, min(self.behind, (self.peak or 0.0) - self.floor))

    @property
    def dry(self) -> float:
        """When somebody has nothing left to play."""
        return self.total - (self.peak or 0.0) + self.depth

    @property
    def last_call(self) -> float:
        """What goes out by then nobody has to wait for."""
        return self.dry - 0.2


@dataclass(eq=False)
class Feed:
    """One session: what its playlists list."""

    label: str
    session: Session
    opened: float
    via: str = ""  # proxy for its playlists
    routes: tuple[str, ...] = ()  # proxies that take turns in that when one does not answer
    kind: int | None = None  # number of its kind if it was opened against an ad (play_bridge), None = one like any other
    watch: AdWatch = field(default_factory=AdWatch)
    known: dict[str, dict[int, Segment]] = field(default_factory=dict)  # quality -> live number -> segment
    read: str = ""  # quality of the playlist that was read last
    seen: dict[int, float] = field(default_factory=dict)  # live number -> when Twitch published it
    dated: tuple[int, float] | None = None  # number and date of its newest content
    latest: tuple[int, float, float] | None = None  # and when it was published; an old playlist in between does not count
    times: dict[int, float] = field(default_factory=dict)  # live number -> broadcast time at its start
    after_ads: int | None = None  # first content number after the last ad in the playlist
    polls: list[Job] = field(default_factory=list)
    next_poll: float = 0.0
    asked: float = 0.0  # start of the newest answered request
    answered: float | None = None
    fresh: float = 0.0  # when something new turned up in the playlist, content or ad
    last: str = ""  # address of the newest segment
    errors: int = 0
    gone: int = 0  # so many times since its last answer Twitch said that there is no such playlist
    failing: float | None = None  # since when none of its segments loads
    refused: set[str] = field(default_factory=set)  # those that Twitch has refused since then
    served: float = 0.0  # when data of one of them arrived last
    works: bool = False  # one of them has loaded
    probe: Job | None = None  # a single segment that is tried after all of them failed
    probe_at: float = 0.0
    ended: bool = False
    anew: bool = False  # its live numbers have started again
    step: float = SEGMENT_SECONDS  # length of its segments, the longest of the last ones

    def __post_init__(self) -> None:
        self.fresh = self.opened

    @property
    def ahead(self) -> bool:
        """An ad runs or comes next."""
        return self.watch.ahead

    @property
    def newest(self) -> int | None:
        return max(self.seen, default=None)

    def is_past(self, number: int, date: float, than: tuple[int, float, float]) -> bool:
        """This segment of the session is of the broadcast before the one with `than` (number, date, when it was published): a
        larger number with an earlier date. When it is as much larger as time has passed, only the clock was set back."""
        other, since, moment = than
        if number <= other or date >= since:
            return False
        lengths = [segment.duration for table in self.known.values() for segment in table.values()]
        ahead = (number - other) * sum(lengths) / max(1, len(lengths))
        return ahead + min(since - date, moment - self.seen.get(number, moment)) >= NEW_SECONDS

    def reroute(self, via: str) -> None:
        """Nothing comes over `via`: the next request takes the next proxy."""
        if via == self.via and via in self.routes:
            self.via = self.routes[(self.routes.index(via) + 1) % len(self.routes)]

    def take(self, quality: str, playlist: Playlist, now: float,
             reference: tuple[int, float, float] | None = None) -> bool:
        """Read a playlist of `quality`. True when it lists new content.

        `reference` = (live number, date, duration) of known content, for playlists without live numbers.
        """
        ads = self.ahead
        self.watch.feed(playlist)
        self.read, self.ended = quality, playlist.ended
        known = self.known.setdefault(quality, {})
        numbers, times = self._numbers(playlist, known, reference)
        if self._starts_again(numbers):
            # Next to the old numbers, which are larger, nothing would ever count as new.
            self.anew = True
            for table in (*self.known.values(), self.seen, self.times):
                table.clear()
        self.times.update(times)
        fresh = [number for number, _ in numbers if number not in self.seen]
        # Only the newest one was published just now, the ones before it that much earlier.
        published = now
        for number, segment in reversed(numbers):
            published = self.seen.setdefault(number, published) - segment.duration
        known.update(numbers)
        for table in (known, self.seen, self.times):
            for number in sorted(table)[:-KEEP_NUMBERS]:
                del table[number]
        segment = next((table[self.newest] for table in self.known.values() if self.newest in table), None)
        self.dated = (self.newest, segment.date) if segment is not None and segment.date is not None else None
        self.step = max((known[number].duration for number in sorted(known)[-STEP_SEGMENTS:]), default=self.step)
        if self.dated is not None and (self.latest is None or not self.is_past(*self.dated, self.latest)):
            self.latest = *self.dated, self.seen[self.newest]
        newest = playlist.segments[-1] if playlist.segments else None
        if fresh or newest is not None and newest.ad and newest.url != self.last or ads and not self.ahead:
            # Ads are listed up to 4 s early. So nothing new comes for up to 8 s when they end, which is no trouble.
            self.fresh = now
        if ads and not self.ahead:
            self.failing = None  # what failed before the ads says nothing about what comes now
        self.last = newest.url if newest is not None else ""
        return bool(fresh)

    def learn(self, quality: str, playlist: Playlist, reference: tuple[int, float, float] | None = None
              ) -> dict[int, Segment]:
        """The addresses in another quality of what it has listed already. Nothing else is taken from this playlist. Returns
        all that it lists."""
        after_ads, known = self.after_ads, self.known.setdefault(quality, {})
        numbers, _ = self._numbers(playlist, known, reference)
        self.after_ads = after_ads
        known.update((number, segment) for number, segment in numbers if number in self.seen)
        for number in sorted(known)[:-KEEP_NUMBERS]:
            del known[number]
        return dict(numbers)

    def _starts_again(self, numbers: list[tuple[int, Segment]]) -> bool:
        """The live numbers begin at the start again, as with a new broadcast. An old playlist has no later date.

        Not all that is known has to be of the old broadcast: a server may still deliver its playlist in between.
        """
        if not numbers or not self.seen or numbers[-1][0] >= max(self.seen):
            return False
        dates = [segment.date for table in self.known.values() for segment in table.values() if segment.date is not None]
        newest = numbers[-1][1].date
        return newest is not None and bool(dates) and newest > max(dates)

    def _numbers(self, playlist: Playlist, known: dict[int, Segment], reference: tuple[int, float, float] | None
                 ) -> tuple[list[tuple[int, Segment]], dict[int, float]]:
        """The content with its live numbers, and the broadcast time of each as long as no ad is in the way."""
        before = {segment.url: number for number, segment in known.items()}
        numbers: list[tuple[int, Segment]] = []
        times: dict[int, float] = {}
        position = playlist.elapsed
        previous: int | None = None
        self.after_ads = None
        for segment in playlist.segments:
            if segment.ad:
                previous = self.after_ads = position = None
                continue
            number = segment.num
            if number is None:
                number = before.get(segment.url)
            if number is None and previous is not None:
                number = previous + 1
            if number is None and reference is not None and segment.date is not None:
                other, date, duration = reference
                number = other + round((segment.date - date) / max(0.5, duration))
            if number is None:
                number = segment.seq  # the same as the live number until the first ad
            if segment.num is not None and numbers and (
                    number < min(other for other, _ in numbers) or number < numbers[-1][0] - 2):
                # They begin again: what is listed before this belongs to a broadcast that is over.
                numbers, times, self.after_ads = [], {}, None
            if self.after_ads is None:
                self.after_ads = number
            numbers.append((number, segment))
            if position is not None:
                times[number] = position
                position += segment.duration
            previous = number
        return numbers, times


@dataclass(eq=False)
class Pause:
    """An ad break and how it was bridged."""

    began: float
    first: bool  # before any content: a pre-roll
    recorded: float = 0.0
    others: Counter[int] = field(default_factory=Counter)  # seconds from other sessions, by `Feed.kind`
    card: float = 0.0
    missing: float = 0.0  # content that nothing could replace, with or without a card in its place
    length: float = 0.0  # as logged
    quiet: float | None = None  # since when no ad is ahead any more


@dataclass(frozen=True)
class Source:
    """How to open a session."""

    label: str
    player_type: str = "site"
    platform: str = "web"
    via: str = ""  # HTTP proxy
    streamlink: bool = False
    proxy: str = ""  # playlist proxy, only together with Streamlink


# Next to the pictures of the qualities: what has gone out.
SENT = ""


@dataclass(frozen=True)
class Known:
    """What earlier streams of this channel left behind."""

    session: Session | None = None  # young enough to be used again
    pictures: dict[str, Picture] = field(default_factory=dict)  # quality (or SENT) -> picture
    mbps: float | None = None  # what the line carried when a stream had to start again just now
    delay: float = 0.0  # so much longer than usual the parts of the recording took
    proxied: bool = False  # the session was opened over an own proxy
