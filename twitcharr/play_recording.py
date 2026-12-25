"""Bridge an ad with the recording Twitch makes of the running broadcast: the same content without ads, seconds later.

Its parts are 10 s long. The time stamps of the first one loaded tell where in the recording the output is; from there
on the parts simply follow one another, whatever their time stamps are.
"""
from __future__ import annotations

import bisect
import math
from typing import TYPE_CHECKING

from . import play_quality
from .play_hls import Playlist, Variant
from .play_sources import Archive, NotAvailable, Offline
from .play_state import JOIN, Choice, Job, Piece, near, reason

if TYPE_CHECKING:
    from .play_engine import Engine

ARCHIVE_LIMIT = 8.0
INDEX_LIMIT = 6.0
PART_LIMIT = 20.0
PART_SECONDS = 10.0
# A stream that begins here: this much goes out at once, the rest at the speed of the stream, because the next part
# may take as long as this one lasts.
START_SECONDS = 6.0
# The end of the recording lies this far behind live on average (measured December 2026: 2 s before to 10 s behind).
BEHIND_SECONDS = 4.0
# The output is never further than this from the end of the recording.
WINDOW_SECONDS = 100.0
# The index is asked this often for the next part, from shortly before it is due.
INDEX_SECONDS = 0.5
# A new part is noticed and loaded this long after it turned up in the index.
NEXT_SECONDS = 2.0
# So much is loaded ahead when it is there.
AHEAD_SECONDS = 15.0
# A recording that begins later than the broadcast differs from it by this much at most.
LEAD_SECONDS = 60.0
# With every stream in which its parts came earlier, a channel gets so much closer to live again.
FORGET_SECONDS = 1.0
# A channel without a recording is asked again after this time, one with a problem earlier.
NONE_SECONDS = 300.0
RETRY_SECONDS = 60.0


class Recording:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.state = "closed"  # closed, opening, open, none
        self.again = 0.0  # next attempt to open it
        self.failures = 0
        self.archive: Archive | None = None
        self.quality: Variant | None = None  # of the live stream
        self.variant: Variant | None = None  # the same here
        self.missing: set[str] = set()  # what Twitch does not have here, in this ad break
        self.index: Playlist | None = None
        self.measured: float | None = None  # `delay` in this stream
        self.starts: list[float] = []  # broadcast time at the start of each part
        self.total = 0.0  # and at the end of the last one
        self.asked = -1e9  # last request for the index
        self.taken: float | None = None  # last answer
        self.grown: float | None = None  # when the index got its newest part, if somebody looked
        self.takes = 0.0  # so long after that a part was ready to go out, on this line and machine
        self.timed: float | None = None  # `grown` of the part that was measured
        self.reading: Job | None = None  # request for the index on its way
        self.parts: dict[int, Piece] = {}
        self.offset: float | None = None  # time stamp minus broadcast time in the part loaded last
        # Broadcast time here minus the one the live playlist tells: recordings may begin later. None = not known yet
        self.lead: float | None = None
        self.misses = 0  # parts loaded in vain while looking for the right one
        self.hint: int | None = None  # the part to look at next
        self.at: float | None = None  # broadcast time where the output goes on; None = the output is not from here

    @property
    def helps(self) -> bool:
        """It is worth waiting for."""
        return (self.engine.pause is not None and self.engine.options.adblock
                and self.state in ("closed", "opening", "open"))

    @property
    def arriving(self) -> bool:
        """The part where the output goes on is on its way."""
        piece = self.parts.get(self._number(self.at)) if self.at is not None else None
        return piece is not None and piece.state in ("loading", "loaded", "scaling")

    @property
    def rests(self) -> bool:
        """The live content goes on without it. What it has at hand stays, in case that ends."""
        return self.engine.live.goes_on and (self.engine.sessions.back or self.engine.bridge.holds)

    @property
    def busy(self) -> bool:
        """One request at a time: they share the line."""
        return self.reading is not None or any(piece.state == "loading" for piece in self.parts.values())

    @property
    def variants(self) -> list[Variant]:
        return [variant for variant in self.archive.variants if variant.name not in self.missing]

    def is_newest(self, piece: Piece) -> bool:
        """No other part waits to be loaded after this one."""
        return self.parts.get(len(self.starts) - 1) is piece

    @property
    def delay(self) -> float:
        """So much more than the usual hold a part of this channel needs to be in time, for the next stream."""
        before = self.engine.options.known.delay
        if self.measured is None and self.state != "none":
            return before
        return max(0.0, before - FORGET_SECONDS, min(self.measured or 0.0, self.engine.MAX_DELAY_HOLD))

    def _drop(self, number: int) -> None:
        self.engine.downloads.stop(self.parts.pop(number))

    def drop(self, piece: Piece) -> None:
        self._drop(next(number for number, part in self.parts.items() if part is piece))

    def plan(self) -> None:
        engine = self.engine
        if engine.pause is None:
            if self.missing:  # in the next one it may be there again
                self.missing.clear()
                self.quality = None
            for number in list(self.parts):
                self._drop(number)
            return
        if not engine.options.adblock:
            return
        if self.state == "none" and engine.now >= self.again:
            self.state = "closed"
        self.look()
        if self.state == "open":
            if self.rests:
                return
            self._follow_quality()
            if self.taken is None or self.taken < engine.pause.began - 1.0:
                self._load_index()  # the one from the last ad break says nothing about now
                return
            position = self._wanted()
            if position is not None:
                self._load_from(position)

    def look(self) -> None:
        """Find out whether the channel has one."""
        engine = self.engine
        if self.state == "closed" and engine.now >= self.again and engine.quality.wanted() is not None:
            self.state = "opening"
            engine.start("archive", limit=ARCHIVE_LIMIT, done=self._opened)
        elif self.state in ("closed", "none") and engine.now < self.again:
            engine.later(self.again)

    def reset(self) -> None:
        """The live content goes on."""
        self.at = self.hint = None
        self.misses = 0
        if self.lead is None:
            self._compare()

    def _compare(self) -> None:
        """By how much the recording begins later shows as soon as the same time stamps were seen here and live."""
        live = self.engine.live.offset
        if live is not None and self.offset is not None:
            lead = live - near(self.offset, live)
            if abs(lead) < LEAD_SECONDS:
                self.lead = lead

    # --- open it, read its index ----------------------------------------------------------------

    def _opened(self, job: Job) -> None:
        engine = self.engine
        quality = engine.quality.wanted()
        archive = job.result
        if job.error is None and archive.variants and quality is not None:
            self.archive, self.state, self.failures = archive, "open", 0
            self.quality, self.variant = quality, play_quality.match(self.variants, quality)
            return
        final = job.error is None or isinstance(job.error, NotAvailable | Offline)
        self.failures += 1
        if final or self.failures >= 3:
            self._give_up(reason(job.error), NONE_SECONDS if final else RETRY_SECONDS)
        else:
            self.state, self.again = "closed", engine.now + 1.0

    def _give_up(self, why: str, seconds: float) -> None:
        self.engine.log(f"no recording to bridge the ads in this stream ({why})")
        self.state, self.again, self.failures = "none", self.engine.now + seconds, 0
        self.archive = self.index = self.taken = self.grown = self.offset = self.lead = None
        self.starts = []
        for number in list(self.parts):
            self._drop(number)
        self.reset()

    def _follow_quality(self) -> None:
        """The stream changed its quality: go on with the same one here. The parts of all of them begin together."""
        quality = self.engine.quality.wanted()
        if quality is self.quality:
            return
        before, self.quality = self.variant, quality
        self.variant = play_quality.match(self.variants, quality)
        if self.variant == before:
            return
        self.taken = None
        if self.reading is not None:
            self.engine.cancel(self.reading)
            self.reading = None
        for number, piece in list(self.parts.items()):
            slower = self.variant.mbps < before.mbps and not piece.nearly_there
            if piece.state == "new" or piece.state == "loading" and slower:
                self._drop(number)

    def _leave_quality(self) -> bool:
        """Twitch does not have something in this quality. False = in none of the others either."""
        self.missing.add(self.variant.name)
        if not self.variants:
            self.missing.clear()
            return False
        self.quality, self.failures, self.asked = None, 0, -1e9  # `_follow_quality` takes another one, and at once
        return True

    def _load_index(self) -> None:
        """Again as soon as the next part should be in it."""
        engine = self.engine
        if self.busy:
            return
        moment = self.asked + INDEX_SECONDS
        if self.taken is not None and self.grown is not None and self.index is not None and self.index.segments:
            moment = max(moment, self.grown + self.index.segments[-1].duration - 1.5)
        if engine.now < moment:
            engine.later(moment)
            return
        self.asked = engine.now
        self.reading = engine.start("index", self.archive, self.variant, limit=INDEX_LIMIT, done=self._index_loaded)

    def _index_loaded(self, job: Job) -> None:
        self.reading = None
        if self.state != "open":
            return
        now = self.engine.now
        if job.error is not None or not job.result.segments:
            self.failures += 1
            if (self.failures >= 3 or job.gone) and not (job.gone and self._leave_quality()):
                self._give_up(reason(job.error), RETRY_SECONDS)
            return
        self.failures = 0
        before = len(self.starts)
        self.index = job.result
        self.starts, self.total = [], 0.0
        for segment in self.index.segments:
            self.starts.append(self.total)
            self.total += segment.duration
        if len(self.starts) > before:
            self.grown = now if self.taken is not None and now - self.taken < 3.0 else None
        self.taken = now

    # --- find the place ------------------------------------------------------------------------------

    def _number(self, position: float) -> int | None:
        """The part with this broadcast time, None = it is not there yet."""
        if not self.starts or position >= self.total - JOIN:
            return None
        return max(0, bisect.bisect_right(self.starts, position + JOIN) - 1)

    def _locate(self, stamp: float) -> float | None:
        """Broadcast time of a time stamp, read from the parts at hand.

        Time stamps start again with the encoder, so the same ones can lie further back as well: nearest part first.
        """
        expected = self._expected(stamp)
        order = sorted(self.parts, reverse=True) if expected is None else \
            sorted(self.parts, key=lambda number: abs(self.starts[number] - expected))
        for number in order:
            piece = self.parts[number]
            if piece.info is not None:
                inside = stamp - piece.start(stamp)
                if -JOIN <= inside <= piece.length + JOIN and not self._elsewhere(self.starts[number] + inside, expected):
                    return self.starts[number] + inside
        return None

    def _wanted(self) -> float | None:
        """Broadcast time from which on content is needed, None = none is."""
        engine = self.engine
        if engine.pos is None:
            if self.at is None:
                self.at = max(0.0, self.total - START_SECONDS - PART_SECONDS)
            return self.at
        if self.at is not None:
            return self._not_too_old(self.at, len(self.starts) - 1)
        stamp = engine.live.end_of_content()
        if stamp is None:
            return None
        position = self._locate(stamp)
        return self._guess(stamp) if position is None else position

    def _expected(self, stamp: float) -> float | None:
        """Broadcast time of a time stamp by what the live playlist tells about it."""
        offset = self.engine.live.offset
        return None if offset is None else stamp - near(offset, stamp - self.total) + (self.lead or 0.0)

    def _guess(self, stamp: float) -> float:
        if self.hint is not None:
            return self.starts[self.hint]
        expected = self._expected(stamp)
        by_parts = None if self.offset is None else stamp - near(self.offset, stamp - self.total)
        if by_parts is not None and self._elsewhere(by_parts, expected):
            by_parts = None
        for position in (by_parts, expected) if self.lead is None else (expected, by_parts):
            if position is not None and self._plausible(position):
                # The first part loaded tells exactly where things lie, so better a wrong one now than waiting for the
                # right one.
                return position if self.offset is not None else min(position, self.starts[-1])
        published = stamp + (self.engine.clock.lag or 0.0)
        return min(self.total + PART_SECONDS, max(0.0, self.total + published - self.taken + BEHIND_SECONDS))

    def _elsewhere(self, position: float, expected: float | None) -> bool:
        """The same time stamps from before the encoder was started again."""
        return expected is not None and self._plausible(expected) and abs(position - expected) > LEAD_SECONDS

    def _plausible(self, position: float) -> bool:
        """The output is never far from the end of the recording."""
        return self.total - WINDOW_SECONDS < position < self.total + WINDOW_SECONDS / 2

    def _not_too_old(self, position: float, newest: int) -> float:
        """After an interruption the oldest content is skipped. The `newest` part is never too old."""
        late = self.engine.too_late()
        return max(position, min(position + late, self.starts[newest])) if late else position

    # --- load the parts ----------------------------------------------------------------------------------

    def _load_from(self, position: float) -> None:
        """The part at `position` and what follows, as far as it is there and the live content is not back."""
        engine = self.engine
        for number in [n for n in self.parts if self.at is not None and n < len(self.starts) - 1
                       and self.starts[n + 1] <= position + JOIN]:
            self._drop(number)
        number = self._number(position)
        while number is not None and number < len(self.starts):
            piece = self.parts.get(number)
            if piece is None or piece.state == "new":
                if self.busy:
                    return
                if piece is None:
                    piece = self.parts[number] = Piece(self.index.segments[number], self.variant)
                if engine.now < piece.again:
                    engine.later(piece.again)
                    return
                engine.downloads.load(piece, PART_LIMIT)
                return
            if piece.info is None and piece.state != "failed":
                return
            if piece.info is not None and self._live_in(piece) is not None:
                return
            number += 1
            if number < len(self.starts) and self.starts[number] - position > AHEAD_SECONDS:
                return
        self._load_index()

    def before(self, piece: Piece) -> float:
        """Seconds of content that go out before this part."""
        number = next((n for n, part in self.parts.items() if part is piece), None)
        return 0.0 if number is None or self.at is None else max(0.0, self.starts[number] - self.at)

    def _live_in(self, piece: Piece, live: Piece | None = None) -> float | None:
        """Where in this part the live content takes over, in seconds after its start."""
        live = live or self.engine.live.next_loaded()
        if live is None or live.info is None:
            return None
        inside = live.start(piece.info.start) - piece.info.start
        return inside if -JOIN <= inside <= piece.length + JOIN else None

    def loaded(self, piece: Piece) -> None:
        """A part has arrived (or failed for good): learn from its time stamps where it lies."""
        engine = self.engine
        number = next((n for n, part in self.parts.items() if part is piece), None)
        if number is None:
            return
        if piece.state == "failed" and piece.job.gone and piece.variant is self.variant and self._leave_quality():
            self._drop(number)
        if piece.info is None:
            return
        start = piece.start(engine.pos)
        self.offset = start - self.starts[number]
        if engine.pos is None:
            engine.clock.assume(engine.now - engine.hold, start + self.total - PART_SECONDS - self.starts[number])
            return
        if engine.clock.lag is not None and abs(start - engine.pos) < WINDOW_SECONDS:
            # In time means: before a viewer runs dry. The stream keeps that distance to live from the next card on.
            needed = engine.due_at(max(start, engine.pos))  # the first part may begin long before the ad
            late = engine.now - needed - (engine.reserve.dry - engine.reserve.due) + 1.0
            engine.need = max(engine.need, engine.usual_hold + min(engine.MAX_EXTRA_HOLD, late))
            self.measured = max(engine.usual_hold + late - engine.HOLD, -math.inf if self.measured is None else
                                self.measured)
        if self.at is not None:
            return
        self._compare()
        stamp = engine.live.end_of_content()
        self.hint = None
        if stamp is None or self._locate(stamp) is not None:
            return
        self.misses += 1
        if self.misses > 4:
            self._give_up("it does not match", RETRY_SECONDS)
        elif not self._plausible(stamp - self.offset):
            # The encoder was started again, and this part comes from the other side of that.
            self.hint = number + 1 if number + 1 < len(self.starts) else max(0, number - 1)

    # --- output ---------------------------------------------------------------------------------------------

    def choice(self, live: Piece | None) -> Choice | None:
        """What goes out next from here, up to the start of the live content if that is known."""
        engine = self.engine
        if self.state != "open" or not self.starts or engine.pause is None:  # the last piece may just have ended the break
            return None
        position = self.at
        if position is None:
            position = self._locate(engine.pos) if engine.pos is not None else None
            if position is None:
                return None
        # Only for something newer that is there: the next part does not come sooner when this one is cut short.
        position = self._not_too_old(position, max((n for n, part in self.parts.items() if part.ready), default=0))
        number, begin = self._number(position), None
        while begin is None:
            piece = self.parts.get(number)
            if piece is None or piece.state not in ("ready", "failed"):
                return None
            if piece.ready:
                begin = piece.key_from(max(0.0, position - self.starts[number]))
            if begin is None:
                number += 1  # nothing of this part is left, or it did not load
        finish = piece.length
        takeover = self._live_in(piece, live) if live is not None else None
        if takeover is not None and takeover > begin + JOIN:
            finish = piece.key_near(takeover, begin)
        moment = engine.now
        if engine.pos is not None:
            first = piece.start(engine.pos) + begin
            same_axis = abs(first - engine.pos) < WINDOW_SECONDS
            moment = engine.release_at(first + engine.sessions.step) if same_axis else engine.reserve.due
        if number == len(self.starts) - 1 and self.grown is not None and self.timed != self.grown:
            self.timed, self.takes = self.grown, engine.now - self.grown
        if engine.card.running and takeover is None:
            moment = max(moment, self._steady_from(position))
        return Choice(piece, begin, finish, moment)

    def _steady_from(self, position: float) -> float:
        """From when on the output can go on here without running dry before the next part: one long card is better
        than two short ones."""
        if self.grown is None:
            return self.engine.now
        return (self.grown + self.index.segments[-1].duration + max(NEXT_SECONDS, self.takes)
                - (self.total - position))

    def wrote(self, choice: Choice) -> None:
        number = next(n for n, part in self.parts.items() if part is choice.piece)
        whole = choice.finish >= choice.piece.length - JOIN
        self.at = self.starts[number] + (self.index.segments[number].duration if whole else choice.finish)
