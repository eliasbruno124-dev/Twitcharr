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
# Up again only when the better quality would have loaded within this share ...
UP_LOAD = 0.5
# ... for this long. In the first minute a bad start measurement is corrected faster.
UP_AFTER_SECONDS = 60.0
UP_AFTER_START_SECONDS = 15.0
# With twice that much room there is no doubt: after a short dip of the line the good picture is back soon.
UP_EASY_SECONDS = 15.0
START_PHASE_SECONDS = 60.0
# The first segments after a step up are a trial: one slow one takes it back at once.
TRIAL_SEGMENTS = 2
# A step up that has to be taken back within UP_HOLD_SECONDS failed: the next attempt waits twice
# as long and needs more room. On a busy line the quality otherwise swings between two steps
# (measured 2026-12-16: 17 times in 50 minutes).
UP_HOLD_SECONDS = 600.0
UP_WAIT_MAX_SECONDS = 960.0
UP_FAIL_FACTOR = 0.8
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


@dataclass(frozen=True)
class Step:
    variant: object
    reason: str
    up: bool = False
    counts: bool = True  # False: made room for another stream, no failure of the last step up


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
    up_wait: float = UP_AFTER_SECONDS
    up_fails: int = 0
    last_up: float | None = None
    last_fail: float | None = None
    before_up: object = None
    trial: int = 0

    def __post_init__(self) -> None:
        self.started = self.changed = self.now

    # observations -----------------------------------------------------------

    def note(self, load: Load) -> None:
        self.loads = (self.loads + [load])[-60:]
        if self.trial and load.done and load.seconds <= SLOW_LOAD * load.duration:
            self.trial -= 1

    def rate(self, last: int = 3) -> float:
        """Throughput in Mbit/s while something was loading; 0 without a sample."""
        recent = self.loads[-last:]
        seconds = sum(max(0.02, load.seconds - load.first) for load in recent)
        return sum(load.mbit for load in recent) / seconds if recent else 0.0

    def _slow(self) -> int:
        return sum(1 for load in self.loads[-WINDOW:] if not load.done or load.seconds > SLOW_LOAD * load.duration)

    @property
    def is_slow(self) -> bool:
        recent = self.loads[-2:]
        return self._slow() >= SLOW_COUNT or (
            len(recent) == 2 and all(not x.done or x.seconds > 1.5 * x.duration for x in recent))

    @property
    def can_up(self) -> bool:
        return self.playing is not self.ladder[0]

    def _predict(self, variant, load: Load) -> float:
        """Seconds the same segment would have taken in `variant`: the wait for the first byte stays."""
        share = variant.mbps / max(0.05, self.playing.mbps)
        return load.first + max(0.0, load.seconds - load.first) * share

    def lower(self) -> list:
        return self.ladder[self.ladder.index(self.playing) + 1:]

    def fit(self, rate: float) -> object | None:
        """The best variant below the playing one that loads fast enough at `rate` Mbit/s."""
        below = self.lower()
        if not below:
            return None
        return next((v for v in below if v.mbps <= DOWN_LOAD * rate), below[-1])

    # decisions --------------------------------------------------------------

    def step(self, now: float, others: list[dict] = (), capacity: float = 0.0, *, may_scale: bool = True) -> Step | None:
        """The change to make now, or None. `others`: the other streams on this line
        ({"rate", "slow", "can_up", "pid"}), `capacity`: what the line is known to carry."""
        self._forget(now)
        if not may_scale:
            return None
        slow = self.is_slow
        self.slow_since = (self.slow_since or now) if slow else None
        if self.trial and self.loads and (not self.loads[-1].done
                                          or self.loads[-1].seconds > SLOW_LOAD * self.loads[-1].duration):
            back = self.before_up if self.before_up in self.lower() else None
            target = back or self.fit(self.rate(1))
            if target is not None:
                return Step(target, "does not carry the better quality yet")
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
        return self._step_up(now, others, rates, capacity, slow)

    def _step_up(self, now: float, others, rates: list[float], capacity: float, slow: bool) -> Step | None:
        if slow or not self.can_up or any(o["slow"] for o in others):
            return None
        wait = self.up_wait
        if not self.up_fails and now - self.started < START_PHASE_SECONDS:
            wait = UP_AFTER_START_SECONDS
        easy = UP_EASY_SECONDS * 2 ** self.up_fails
        quiet = now - self.changed
        if quiet < min(wait, easy):
            return None
        if any(o["rate"] < self.playing.mbps - 0.01 and o["can_up"] for o in others):
            return None  # a stream with less goes first
        need = UP_LOAD * UP_FAIL_FACTOR ** self.up_fails
        # A capacity remembered from a bad moment must not lock the quality: what this
        # stream just loaded at is a lower limit for the line.
        room = max(capacity, self.rate(5) + sum(rates)) - sum(rates) if others else 0.0
        for variant in self.ladder[:self.ladder.index(self.playing)]:
            if others and variant.mbps * MARGIN > room:
                continue
            if quiet >= wait and self._late(variant, now - min(wait, UP_AFTER_SECONDS), need) <= 1 \
                    or quiet >= easy and self._late(variant, now - UP_EASY_SECONDS, need / 2) == 0:
                return Step(variant, "the line has room again", up=True)
        return None

    def _late(self, variant, since: float, share: float) -> int:
        """How many segments since then would have taken more than `share` of their duration in `variant`."""
        window = [load for load in self.loads if load.at >= since]
        if len(window) < 4:
            return len(self.loads) + 2  # too few to tell
        return sum(1 for load in window if not load.done or self._predict(variant, load) >= share * load.duration)

    def apply(self, step: Step, now: float) -> None:
        if step.up:
            self.last_up, self.before_up, self.trial = now, self.playing, TRIAL_SEGMENTS
        else:
            if step.counts and self.last_up is not None and now - self.last_up < UP_HOLD_SECONDS:
                self.up_fails = min(self.up_fails + 1, 3)
                self.up_wait = min(self.up_wait * 2, UP_WAIT_MAX_SECONDS)
                self.last_up, self.last_fail = None, now
            self.trial = 0
        self.playing = step.variant
        self.changed = now
        self.slow_since = None
        self.loads = []

    def _forget(self, now: float) -> None:
        if self.last_up is not None and now - self.last_up >= UP_HOLD_SECONDS:
            self.up_wait, self.up_fails, self.last_up = UP_AFTER_SECONDS, 0, None  # the step up held
        if self.up_fails and self.last_fail is not None and now - self.last_fail >= 2 * UP_WAIT_MAX_SECONDS:
            self.up_fails, self.last_fail = self.up_fails - 1, now  # an old failure counts less and less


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
