"""Which quality to play, and when to change it. Pure logic: no network, no clock of its own.

The stream keeps one picture format from start to end, because the VAAPI
transcoding of Emby and Jellyfin ends the playback when it changes. The best
quality the line usually carries sets that format. When the line gets slower,
a smaller quality is loaded instead and scaled up to the format on the CPU.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

# A quality needs this many times its bitrate as measured bandwidth.
MARGIN = 1.5

# A segment that took more than this share of its duration to load counts as slow ...
SLOW_LOAD = 0.7
# ... and this many slow ones among the last WINDOW mean: the line does not carry this quality.
SLOW_COUNT = 3
WINDOW = 5
# The quality to step down to must load within this share of the segment duration.
DOWN_LOAD = 0.6
# After a step down a segment is loaded once more in the best quality to see whether the line carries it again
# (play_upgrade). When a single download crawled that may be over in a moment: at once, and then after this time.
TRY_SECONDS = 2.0
# Each try in vain doubles the time until the next one, up to this. Nobody sees one, it only keeps the line busy: for the
# length of a segment, or a few times that when smaller qualities are tried after the best one.
LONGEST_TRY_SECONDS = 60.0
# No need to wait when the small segments load so many times faster than at the tries in vain: the dip is over.
FASTER = 2.0
# When the line was too slow for some segments: not before this time. A step up that does not hold for HOLD_SECONDS
# doubles it. On a busy line the quality otherwise swings between two steps (measured 2026-12-16: 17 times in 50 minutes).
SLOW_TRY_SECONDS = 15.0
LONGEST_SLOW_TRY_SECONDS = 240.0
HOLD_SECONDS = 600.0
# In a recording nothing can be loaded twice, its parts are too long. There a step up needs a quality in which the last
# part would have taken no more than this share of its duration.
PART_SHARE = 0.35
# Several streams share one line. The one with the highest bitrate gives way first; a slow stream
# that is not the highest waits this long for the others before it steps down itself.
SHARE_WAIT_SECONDS = 10.0
SETTLE_SECONDS = 10.0

# An encode slower than this share of real time cannot keep up for long.
CPU_SLOW_SHARE = 0.8
# Stands for "does not work" among the speeds: half the frame rate would not help either.
FAILED_SHARE = 2.0
CPU_RETRY_SECONDS = 600.0
# On a line that does not carry the best quality the picture would stand still without scaling. There it is given up only
# after so long, because a machine may be busy for some seconds.
CPU_SLOW_SECONDS = 15.0
# After so many segments in a row that took less than this at half the frame rate, all of the pictures are back.
CPU_FAST_SHARE = 0.3
CPU_FAST_COUNT = 10
# When that did not last this long, the next time it takes twice as many.
CPU_HOLD_SECONDS = 120.0


@dataclass(frozen=True)
class Cap:
    """Upper limit from the quality setting; 0 = no limit."""
    lines: int = 0
    fps: int = 0


NO_CAP = Cap()


def cap_from_chain(chain: str) -> Cap:
    """The limit a quality chain stands for: its first entry ("720p60,720p,...,best" = at most 720p60)."""
    first = (chain or "").split(",", 1)[0].strip().lower()
    if first == "worst":
        return Cap(1, 1)
    match = re.fullmatch(r"(\d+)p(\d*)", first)
    return Cap(int(match.group(1)), int(match.group(2) or 0)) if match else NO_CAP


def lines(variant) -> int:
    """Picture lines as in the name: "1080p" also for an upright 1080x1920 picture."""
    return min(variant.width, variant.height) if variant.width and variant.height else variant.height


def rank(variant) -> tuple:
    return (variant.width * variant.height or variant.height ** 2, variant.fps, variant.mbps)


def _landscape(variants: list) -> list:
    """Channels may send an upright picture next to the normal one; it is played only if there is nothing else."""
    normal = [v for v in variants if v.width >= v.height]
    return normal or list(variants)


def choose(variants: list, cap: Cap = NO_CAP, mbps: float | None = None, margin: float = MARGIN):
    """The best variant within the limit that `mbps` carries; without a match the smallest one."""
    usable = sorted(_landscape(variants), key=rank, reverse=True)
    if not usable:
        return None
    inside = [v for v in usable if (not cap.lines or lines(v) <= cap.lines)
              and (not cap.fps or v.fps <= cap.fps * 1.05)]
    if not inside:
        return usable[-1]
    if mbps is not None:
        inside = [v for v in inside if v.mbps * margin <= mbps] or inside[-1:]
    return inside[0]


def ladder(variants: list, top) -> list:
    """`top` and everything below it, best first: what can stand in for `top` when scaled up."""
    lower = [v for v in _landscape(variants) if v.name != top.name and rank(v)[:2] < rank(top)[:2]
             and (v.width >= v.height) == (top.width >= top.height) and v.mbps < top.mbps]
    return [top, *sorted(lower, key=rank, reverse=True)]


def match(variants: list, wanted):
    """The same quality in another session or a recording, or the closest one below it."""
    for variant in variants:
        if variant.name == wanted.name:
            return variant
    return choose(variants, Cap(lines(wanted), math.ceil(wanted.fps)))


@dataclass
class Load:
    at: float
    seconds: float  # busy time of the line for this segment
    first: float    # part of it before the first byte
    mbit: float
    duration: float
    done: bool = True
    late: bool = True  # there was not much time left

    @property
    def rate(self) -> float:
        """Mbit/s while data arrived."""
        return self.mbit / max(0.02, self.seconds - self.first)


@dataclass(frozen=True)
class Step:
    variant: object
    reason: str
    up: bool = False
    counts: bool = True  # False: made room for another stream, no failure of the last step up
    sudden: bool = False  # because of a single download


@dataclass
class Adapter:
    """Follows the line: takes load times, returns the variant to load next."""
    ladder: list               # best first, ladder[0] sets the picture format
    playing: object
    now: float = 0.0           # start of the stream
    pid: int = 0
    loads: list[Load] = field(default_factory=list)
    changed: float = 0.0
    slow_since: float | None = None
    raised: float | None = -math.inf  # the last step up, None = none since the line was too slow
    try_at: float = 0.0        # when to try the best quality
    wait: float = TRY_SECONDS  # so long until the time after that, if it is in vain
    slow_wait: float = SLOW_TRY_SECONDS  # so long the last step down because of a slow line lasted at least
    vain: float = 0.0          # the highest rate at a try in vain since the last step, 0 = there was none
    stuck: int = 0             # so many of them in a row brought next to nothing although the small segments load fast
    rest: list = field(default_factory=list)  # what the line may carry instead: to be tried right after it, best first
    rest_at: float = 0.0       # since when
    bad: set[str] = field(default_factory=set)  # smaller qualities that do not load right now

    def __post_init__(self) -> None:
        self.started = self.changed = self.now

    # observations -----------------------------------------------------------

    def note(self, load: Load) -> None:
        self.loads = (self.loads + [load])[-WINDOW:]

    def rate(self, last: int = 3) -> float:
        """Throughput in Mbit/s while something was loading; 0 without a sample."""
        recent = self.loads[-last:]
        seconds = sum(max(0.02, load.seconds - load.first) for load in recent)
        return sum(load.mbit for load in recent) / seconds if recent else 0.0

    def _slow(self) -> int:
        return sum(1 for load in self.loads[-WINDOW:] if not load.done or load.seconds > SLOW_LOAD * load.duration)

    @property
    def is_slow(self) -> bool:
        """The line does not carry this quality, and that has used up a good part of the time in hand."""
        recent = self.loads[-2:]
        return bool(recent) and recent[-1].late and (self._slow() >= SLOW_COUNT or (
            len(recent) == 2 and all(not x.done or x.seconds > 1.5 * x.duration for x in recent)))

    @property
    def can_up(self) -> bool:
        return self.playing is not self.ladder[0]

    def lower(self) -> list:
        return [v for v in self.ladder[self.ladder.index(self.playing) + 1:] if v.name not in self.bad]

    def higher(self) -> list:
        return [v for v in self.ladder[:self.ladder.index(self.playing)] if v.name not in self.bad]

    def fit(self, rate: float) -> object | None:
        """The best variant below the playing one that loads fast enough at `rate` Mbit/s."""
        below = self.lower()
        if not below:
            return None
        return next((v for v in below if v.mbps <= DOWN_LOAD * rate), below[-1])

    # decisions --------------------------------------------------------------

    def step(self, now: float, others: list[dict] = ()) -> Step | None:
        """The step down to make now, or None. `others`: the other streams on this line
        ({"rate", "slow", "can_up", "pid"})."""
        slow = self.is_slow
        self.slow_since = (self.slow_since or now) if slow else None
        rates = [float(o["rate"]) for o in others]
        mine = self.playing.mbps

        def above(other: dict) -> bool:  # equal bitrates: the lower process number gives way first
            return other["rate"] > mine + 0.01 or (abs(other["rate"] - mine) <= 0.01 and other["pid"] < self.pid)

        highest = not any(above(o) for o in others)
        below = self.lower()
        if slow and below and (highest or now - self.slow_since >= SHARE_WAIT_SECONDS):
            count = self._slow()
            return Step(self.fit(self.rate()), f"loads too slowly ({count} of the last "
                        f"{len(self.loads[-WINDOW:])} segments, {self.rate():.1f} Mbit/s)")
        quiet = now - self.changed
        if (any(o["slow"] for o in others) and not slow and below and highest
                and any(r < mine - 0.01 for r in rates) and quiet >= SETTLE_SECONDS + 2 * WINDOW):
            return Step(below[0], "makes room for another stream on the line (it has the highest bitrate)",
                        counts=False)
        return None

    def may_try(self, others) -> bool:
        """A stream on this line that has less goes first, and none may be in trouble."""
        return not self.is_slow and not any(
            other["slow"] or other["can_up"] and other["rate"] < self.playing.mbps - 0.01 for other in others)

    @property
    def much_faster(self) -> bool:
        """The last segment came at a rate that the line did not have when the best quality was tried in vain."""
        return self.vain > 0.0 and self.rate(1) >= FASTER * self.vain

    def part(self, load: Load) -> Step | None:
        """A part of the recording has arrived. It is long enough to tell how long a better one takes."""
        for variant in self.higher():
            if (PART_SHARE * load.duration - load.first) * load.rate >= variant.mbps * load.duration:
                return Step(variant, f"the line carries {load.rate:.1f} Mbit/s", up=True)
        return None

    @property
    def trying(self) -> object:
        """The better quality to load a segment in once more."""
        return self.rest[0] if self.rest else self.ladder[0]

    @property
    def due(self) -> float:
        """When to do that."""
        return self.rest_at if self.rest else self.try_at

    def tried(self, now: float, variant, load: Load | None, others: list[dict] = (), capacity: float = 0.0) -> Step | None:
        """This better quality was loaded while a smaller one plays, None = that was not possible. The step up, if any: only
        to what has arrived in time. `capacity`: what the line is known to carry."""
        best, rate, room = self.ladder[0], load.rate if load else 0.0, math.inf
        if variant is best:
            self.stuck = self.stuck + 1 if load is None or not load.done and FASTER * rate <= self.rate() else 0
            rate = self.rate() if self.stuck > 1 else rate  # that is not the line
        if others:
            # What the other streams loaded in that time is left out of the rate already. In the rest of the time they need
            # the line as well. A capacity remembered from a bad moment must not lock the quality.
            used = sum(float(other["rate"]) for other in others)
            room = max(capacity - used, rate - used * (max(0.0, 1.0 - load.seconds / load.duration) if load else 1.0))
        if load and load.done and load.seconds * MARGIN <= load.duration and variant.mbps * MARGIN <= room:
            return Step(variant, "the line carries it again", up=True)
        self.rest_at, self.rest = now, [other for other in self.rest if other is not variant]
        if load:
            self.vain = max(self.vain, rate, *(small.rate for small in self.loads))
        if variant is best:
            self.try_at, self.wait = now + self.wait, min(2 * self.wait, LONGEST_TRY_SECONDS)
            self.rest = [other for other in self.higher()[1:] if other.mbps * MARGIN <= min(rate, room)]
        return None

    def apply(self, step: Step, now: float) -> None:
        self.stuck, self.rest = self.stuck if step.up else 0, []
        if step.up:
            self.raised = now if self.raised is None else self.raised
        elif step.sudden:
            self.try_at, self.wait = now, TRY_SECONDS
        else:
            if step.counts and self.raised is not None:  # a line that gets slower and slower is one failure
                held = now - self.raised >= HOLD_SECONDS
                self.slow_wait = SLOW_TRY_SECONDS if held else min(2 * self.slow_wait, LONGEST_SLOW_TRY_SECONDS)
                self.raised = None
            self.try_at, self.wait = now + self.slow_wait, min(2 * self.slow_wait, LONGEST_TRY_SECONDS)
        self.playing = step.variant
        self.changed = now
        self.slow_since = None
        self.loads = []
        self.vain = 0.0


@dataclass
class Cpu:
    """Can this machine scale fast enough? Full frame rate, else half of it, else not for a while."""
    half: bool = False
    off_until: float | None = None
    shares: list[float] = field(default_factory=list)
    failures: int = 0
    slow_since: float | None = None
    fast: int = 0
    patience: int = CPU_FAST_COUNT
    full_since: float | None = None  # when all of the pictures came back last

    @classmethod
    def remembered(cls, full: float | None, half: float | None, now: float) -> Cpu:
        """From the speeds of earlier streams (share of real time). `now` is the engine's clock."""
        cpu = cls()
        if full is not None and full > CPU_SLOW_SHARE:
            cpu.half = True
            if full >= FAILED_SHARE or half is not None and half > CPU_SLOW_SHARE:
                cpu.off_until = now + CPU_RETRY_SECONDS
        return cpu

    def usable(self, now: float) -> bool:
        if self.off_until is not None and now >= self.off_until:
            self.off_until, self.shares, self.failures, self.slow_since = None, [], 0, None
        return self.off_until is None

    def was_usable(self, moment: float) -> bool:
        """Scaling was not off yet."""
        return self.off_until is None or moment < self.off_until - CPU_RETRY_SECONDS

    @property
    def broken(self) -> bool:
        """Scaling is not slow, it does not work at all."""
        return self.failures >= 2

    def note(self, now: float, share: float | None, began: float | None = None, needed: bool = False) -> str:
        """`share` = seconds of work per second of video, None = did not work, `began` = when that was, `needed` = the line
        does not carry the best quality. Returns a line for the log."""
        if share is None:
            self.failures += 1
            if self.broken and self.off_until is None:
                self.off_until = now + CPU_RETRY_SECONDS
                return "scaling did not work, it is off for the next 10 minutes"
            return ""
        self.failures = 0
        self.shares = (self.shares + [share])[-3:]
        slow = sum(1 for s in self.shares if s > CPU_SLOW_SHARE)
        if not slow:
            self.slow_since = None
        elif self.slow_since is None:
            self.slow_since = now if began is None else began
        self.fast = self.fast + 1 if self.half and share < CPU_FAST_SHARE else 0
        if self.off_until is not None:
            return ""
        if self.fast == self.patience:
            self.half, self.fast, self.full_since = False, 0, now
            return "the CPU has room again, scaling continues with the full frame rate"
        if slow < 2 and share < FAILED_SHARE:
            return ""
        if not self.half:
            self.half, self.shares = True, []
            in_vain = self.full_since is not None and now - self.full_since < CPU_HOLD_SECONDS
            self.patience = 2 * self.patience if in_vain else CPU_FAST_COUNT
            return "the CPU is too slow for the full frame rate, scaling continues with half of it"
        if needed and now - self.slow_since < CPU_SLOW_SECONDS:
            return ""
        self.off_until, self.shares = now + CPU_RETRY_SECONDS, []
        return "the CPU is too slow for scaling, it is off for the next 10 minutes"
