"""The live segments: which one comes next, its download, and where it continues what went out."""
from __future__ import annotations

import math
from typing import TYPE_CHECKING

from .play_http import Progress
from .play_quality import Load
from .play_state import JOIN, SEGMENT_SECONDS, Feed, Job, Piece, near, reason

if TYPE_CHECKING:
    from .play_engine import Engine
    from .play_hls import Variant

SEGMENT_LIMIT = 12.0
SEGMENT_SHARE = 4.0  # ... or so many times its own length: on a slow line two long ones may load at once
SEGMENT_TRIES = 4
GONE_TRIES = 2  # when Twitch says that there is no such segment
# How often running downloads are looked at: nobody tells when one begins or slows down.
WATCH_SECONDS = 0.5
# Another session may repeat content this far back.
REPEAT_SECONDS = 45.0
# What ends this long before the output went out with the recording. It may end up to so much later than its date says.
RECORDED_SECONDS = 1.0
# Time stamps that jump by more than this belong to a new start of the encoder.
AXIS_SECONDS = 10.0
# A date that is so much earlier than the numbers say was set back.
SET_BACK_SECONDS = 1.0


class Downloads:
    """Loads pieces of video, live or recorded, and keeps count of how busy the line was with each."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.active: list[Piece] = []
        self.counted = engine.now
        self.complained = False

    def load(self, piece: Piece, limit: float) -> None:
        self._count()
        piece.state = "loading"
        self.active.append(piece)
        self._ask(piece, limit)

    def _ask(self, piece: Piece, limit: float) -> None:
        piece.busy, piece.got = 0.0, 0
        piece.job = self.engine.start("segment", piece.segment, limit=limit, progress=Progress(),
                                      done=lambda job: self._loaded(piece, job))
        self.engine.later(self.engine.now + WATCH_SECONDS)

    def stop(self, piece: Piece) -> None:
        if piece in self.active:
            self._count()
            self.active.remove(piece)
            for job in [piece.job, *(request[0] for request in piece.earlier)]:
                self.engine.cancel(job)
            piece.earlier = []

    def repeat(self, piece: Piece) -> None:
        """No answer for a while: it is asked for once more. The first request goes on, for the line may just be slow."""
        before, tries = (piece.job, piece.feed, piece.variant), piece.tries
        self._blame(piece)
        if piece.num is not None and not self.engine.live.find(piece):
            piece.tries = tries  # no session has it right now
        elif piece.tries >= SEGMENT_TRIES and self._hopeless(piece):
            self.stop(piece)
            self._give_up(piece, "no answer")
        else:
            self._count()
            piece.earlier.append(before)
            self._ask(piece, piece.job.limit)

    def settle(self, piece: Piece, answered: Job | None = None) -> None:
        """Of several requests for the same the first one with an answer goes on, and the others are given up."""
        if not piece.earlier:
            return
        requests = [*piece.earlier, (piece.job, piece.feed, piece.variant)]
        answered = answered or min((job for job, *_ in requests if job.progress.first is not None),
                                   key=lambda job: job.progress.first, default=None)
        if answered is None:
            return
        self._count()
        piece.earlier = []
        for request in requests:
            if request[0] is answered:
                self._go_on_with(piece, *request)
            else:
                self.engine.cancel(request[0])

    def _go_on_with(self, piece: Piece, job: Job, feed: Feed | None, variant: Variant) -> None:
        piece.job, piece.feed, piece.variant, piece.segment = job, feed, variant, job.args[0]
        piece.busy, piece.got = self.engine.now - job.started, 0

    def _count(self) -> None:
        """Downloads at the same time share the line: each is charged its part of the time."""
        now = self.engine.now
        for piece in self.active:
            piece.busy += (now - max(self.counted, piece.job.started)) / len(self.active)
        self.counted = now

    def _loaded(self, piece: Piece, job: Job) -> None:
        self._count()
        if piece.earlier and job.error is not None:  # the others go on
            if job is piece.job:
                self._blame(piece)
                piece.again = self.engine.now + min(0.5 * piece.tries, 2.0)
                self._go_on_with(piece, *piece.earlier.pop())
            else:
                piece.earlier = [request for request in piece.earlier if request[0] is not job]
            return
        self.settle(piece, job)
        self.active.remove(piece)
        self._take(piece, job)
        if piece.num is None:
            self.engine.recording.loaded(piece)

    def _take(self, piece: Piece, job: Job) -> None:
        progress = job.progress
        waited = min(piece.busy, (progress.first or job.finished) - job.started)
        load = Load(job.finished, piece.busy, waited, progress.bytes * 8e-6, piece.segment.duration,
                    done=job.error is None)
        if job.error is not None:
            slow = isinstance(job.error, TimeoutError)
            if slow:
                self.engine.quality.loaded(piece, load)
            self.failed(piece, reason(job.error), gone=job.gone, served=slow and progress.first is not None)
            return
        if piece.feed is not None:
            self.engine.sessions.segment_loaded(piece.feed)
        self.engine.quality.loaded(piece, load)
        data, info = job.result
        if info.start is None or info.end is None or info.end <= info.start:
            self.failed(piece, "it has no picture", served=True)
            return
        if info.end - info.start > 1.5 * piece.segment.duration + 2.0:
            self.failed(piece, "its time stamps are broken", served=True)  # it would hold up everything behind it
            return
        piece.data, piece.info, piece.state = data, info, "loaded"
        self.complained = False

    def failed(self, piece: Piece, why: str, gone: bool = False, served: bool = False) -> None:
        """Try again, from another session if there is one, and in the end go on without it. `served` = the server has
        sent it, so the session is not to blame."""
        self._blame(piece, served)
        if piece.tries >= (GONE_TRIES if gone else SEGMENT_TRIES) and (served or self._hopeless(piece)):
            self._give_up(piece, why)
            return
        piece.state = "new"
        piece.again = self.engine.now + (0.0 if piece.tries < 2 else min(0.5 * piece.tries, 2.0))

    def _blame(self, piece: Piece, served: bool = False) -> None:
        piece.tries += 1
        if piece.feed is not None and not served:
            self.engine.sessions.segment_failed(piece.feed, piece.job.started)

    def _give_up(self, piece: Piece, why: str) -> None:
        piece.state = "failed"
        if not self.complained:
            self.complained = True
            self.engine.log(f"a part of the stream did not load ({why}), playback goes on after it")

    def _hopeless(self, piece: Piece) -> bool:
        """One of Twitch's servers may just not have the segment yet, or refuse it for a moment. So it is asked for again
        as long as there is time."""
        engine = self.engine
        return piece.num is None or not engine.played or (
            engine.now >= engine.release_at(engine.live.guess(piece.num + 1)) - 1.0)


class Live:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.num: int | None = None  # number of the last segment that went out or was passed over
        self.source: Feed | None = None  # its session
        self.recorded = 0.0  # seconds from the recording that went out since then
        self.crossed = False  # and in there the encoder was started again
        self.anchor: tuple[int, float] | None = None  # number and time stamp of the last segment that went out
        self.dated: tuple[int, float, float] | None = None  # its number, date and duration
        self.latest: tuple[int, float, float] | None = None  # its number, date and when it was published
        self.offset: float | None = None  # time stamp minus broadcast time
        self.pieces: dict[int, Piece] = {}

    # --- downloads --------------------------------------------------------------------------

    def plan(self) -> None:
        engine = self.engine
        sessions = engine.sessions
        if not engine.quality.chosen:
            return
        if self.num is not None and engine.pos is None and max(sessions.listed(None), default=self.num) < self.num:
            self.begin_again()  # that was a number of the broadcast before this one
        if self.num is None:
            first = sessions.first_number(engine.options.edge * SEGMENT_SECONDS if engine.pos is None else None)
            if first is None:
                return
            self.num = first - 1
        self._skip_old()
        numbers = sessions.listed(self.num)
        while numbers and self._recorded_already(numbers[0]):
            self._pass(numbers.pop(0))
        for number, piece in list(self.pieces.items()):
            if piece.state == "new" and number not in numbers or (
                    piece.feed in sessions.past and sessions.is_past(piece.feed, number, piece.segment.date)):
                self.drop(piece)  # no session lists it any more, or only one that still has the broadcast before this one
        for number in numbers:
            if number not in self.pieces:
                self.pieces[number] = Piece(None, engine.quality.wanted(), number)
        loading = [piece for piece in self.pieces.values() if piece.state == "loading"]
        active, repeated = len(loading), any(piece.tries for piece in loading)
        for number in numbers:
            piece = self.pieces[number]
            if piece.state != "new":
                continue
            # Next to one that did not load at first, another one shows whether the session is to blame.
            if active >= (2 if repeated or self._hurry(number) else 1):
                break
            if engine.now < piece.again:
                engine.later(piece.again)
            elif self._load(piece):
                active += 1

    def _load(self, piece: Piece) -> bool:
        if not self.find(piece):
            return False
        self.engine.downloads.load(piece, max(SEGMENT_LIMIT, SEGMENT_SHARE * piece.segment.duration))
        return True

    def find(self, piece: Piece) -> bool:
        """Where to load it from. False = no session has it."""
        sessions = self.engine.sessions
        found = sessions.find(piece.num, piece.feed if piece.tries >= 2 else None) or sessions.find(piece.num)
        if found is None:
            return False
        piece.feed, piece.segment, piece.variant = found
        piece.seen = piece.feed.seen.get(piece.num, self.engine.now)
        return True

    def _hurry(self, number: int) -> bool:
        """At the start and when it is late: two downloads at once."""
        engine = self.engine
        if not engine.played or engine.clock.lag is None:
            return True
        return engine.now > engine.release_at(self.guess(number + 1)) - 1.5

    def begin_again(self) -> None:
        """Nothing of what the first session listed can be played, and nothing went out yet."""
        for piece in list(self.pieces.values()):
            self.drop(piece)
        self.num = None

    def drop(self, piece: Piece) -> None:
        self.engine.downloads.stop(piece)
        self.pieces.pop(piece.num, None)

    def _skip_old(self) -> None:
        """After an interruption: do not play what lies too far back. The newest segments are never too old."""
        late = self.engine.too_late()
        if not late or self.anchor is None:
            return
        floor = self.engine.pos + late
        keep = max(1, int((self.engine.hold + self.engine.MAX_LATE) / self.engine.sessions.step))
        numbers = self.engine.sessions.listed(self.num)
        for number in numbers[:-keep]:
            if self.guess(number + 1) > floor + JOIN or self._coming(number):
                break
            self._pass(number)

    def _coming(self, number: int) -> bool:
        """It is there, or data of it arrives. A line that is slower than the stream would never finish one if each was
        skipped shortly before its end."""
        piece = self.pieces.get(number)
        return piece is not None and (piece.state in ("loaded", "scaling", "ready")
                                      or piece.state == "loading" and piece.job.progress.first is not None)

    def _recorded_already(self, number: int) -> bool:
        """The recording had all of the segment, so nobody has to load it."""
        if not self.recorded or self.crossed or self.anchor is None:
            return False
        end, certain = self._place(number + 1)
        # The numbers go on during the ads as well. When the date says much less than they do, it was set back.
        known, start = self.anchor
        lengths = self.engine.sessions.durations().values()
        if lengths:
            count = number + 1 - known
            counted = start + count * sum(lengths) / len(lengths)
            if counted - end > SET_BACK_SECONDS + (max(lengths) - min(lengths)) * math.sqrt(count):  # so exact are they
                end = counted
        return certain and end < self.engine.pos - RECORDED_SECONDS

    def _pass(self, number: int) -> None:
        """Count a segment as done without playing it."""
        self.num, self.source = number, None
        if number in self.pieces:
            self.drop(self.pieces[number])

    # --- positions -----------------------------------------------------------------------------

    def guess(self, number: int) -> float:
        """Time stamp at the start of a segment that is not loaded."""
        return self._place(number)[0]

    def _place(self, number: int) -> tuple[float, bool]:
        """The same, and whether that is more than a guess."""
        if self.anchor is None:
            return self.engine.pos or 0.0, False
        known, start = self.anchor
        if number <= known:
            return start, number == known
        listed = self.engine.sessions.segments()
        missing = next((n for n in reversed(range(known, number)) if n not in listed), None)
        if missing is not None and self.dated is not None and self.dated[0] == known:
            # Nobody lists the segments that an ad has replaced, and they may have been longer than the usual ones.
            again = listed.get(missing + 1)
            if again is not None and again.date is not None:
                start += again.date - self.dated[1]
                known, missing = missing + 1, None
        usual = listed[number].duration if number in listed else self.engine.sessions.step
        return start + sum(listed[n].duration if n in listed else usual for n in range(known, number)), missing is None

    def end_of_content(self) -> float | None:
        """Time stamp where the content at hand ends because of an ad. None = it goes on."""
        engine = self.engine
        if self.anchor is None or self.num is None or self.recorded:
            return engine.pos
        end, last = engine.pos, self.num
        for number in engine.sessions.listed(self.num):
            piece = self.pieces.get(number)
            if number != last + 1 or piece is not None and self.lost(piece):
                return end
            end, last = self.guess(number + 1), number
        return end if engine.sessions.ahead or last == self.num else None

    def lost(self, piece: Piece) -> bool:
        """It did not load, or does not while nothing else of its session does."""
        return piece.state == "failed" or piece.state in ("new", "loading") and piece.feed is not None and (
            self.engine.sessions.fails(piece.feed))

    @property
    def goes_on(self) -> bool:
        """As far as is known the live content continues what went out. After a start with the recording nobody knows."""
        return not self.gap_ahead and (self.engine.pos is None or self.anchor is not None)

    @property
    def gap_ahead(self) -> bool:
        """The content at hand has a hole that is still to come."""
        return self.hole is not None

    @property
    def hole(self) -> int | None:
        """The first number that is missing in the content at hand. None = there is no hole in it."""
        if self.num is None:
            return None
        numbers = self.engine.sessions.listed(self.num)
        return next((wanted for wanted, number in enumerate(numbers, self.num + 1) if number != wanted), None)

    @property
    def borrowed(self) -> bool:
        """A part before the end of the content at hand still has to be loaded, and only a session that was opened
        against the ads lists it."""
        name = self.engine.quality.wanted().name
        own = {number for feed in self.engine.sessions.feeds() for number in feed.known.get(name, {})}
        return any(piece.state in ("new", "loading") and number not in own and number < max(own, default=0)
                   for number, piece in self.pieces.items())

    def next_loaded(self) -> Piece | None:
        """The first segment whose time stamps are known."""
        return next((piece for number, piece in sorted(self.pieces.items())
                     if piece.info is not None and piece.state != "failed"), None)

    # --- output --------------------------------------------------------------------------------------

    def next_piece(self) -> Piece | None:
        """The next segment, whatever its state. What went out already or did not load is passed over."""
        for number in sorted(self.pieces):
            piece = self.pieces[number]
            if piece.state == "failed" or piece.ready and (self._is_old(piece) or self._overtaken(piece)):
                self._pass(number)
                continue
            return piece
        return None

    def _overtaken(self, piece: Piece) -> bool:
        """It is from before a new start of the encoder, and the recording was already past that: its time stamps lie
        ahead, but the content after it went out."""
        return self.crossed and self.entry(piece) is None and any(
            other.ready and number > piece.num and self._is_old(other) for number, other in self.pieces.items())

    def on_its_way(self) -> bool:
        """More content comes before an ad does: it loads, or Twitch publishes it in a moment."""
        sessions, piece = self.engine.sessions, self.next_piece()
        return (sessions.any_delivers or self.engine.bridge.feed is not None or sessions.main.watch.room > JOIN
                or piece is not None and not piece.ready)

    def _follows(self, piece: Piece) -> bool:
        """The number alone tells that this is the next segment, whatever its time stamps are."""
        return not self.recorded and piece.num == (self.num or 0) + 1 and (
            piece.numbered or piece.feed is self.source)

    def _is_old(self, piece: Piece) -> bool:
        """All of it went out already, from the recording or (without live numbers) from another session."""
        position = self.engine.pos
        if position is None or not self.recorded and (piece.numbered or self._follows(piece)):
            return False
        start = piece.start(position)
        return start > position - self.recorded - REPEAT_SECONDS and piece.key_from(position - start) is None

    def entry(self, piece: Piece) -> float | None:
        """Where the piece continues what went out, in seconds after its start. None = something is missing before."""
        position = self.engine.pos
        if position is None or self._follows(piece):
            return 0.0
        ahead = position - piece.start(position)
        return piece.key_from(ahead) if -JOIN <= ahead < REPEAT_SECONDS else None

    def published(self, piece: Piece) -> float:
        """When Twitch published the segment. That may be earlier than it was seen: nobody looks all the time."""
        lag = self.engine.clock.lag
        if lag is not None:
            moment = piece.start(self.engine.pos) + piece.length + lag
            if abs(moment - piece.seen) < 60.0:  # otherwise the encoder was restarted: another time axis
                return min(moment, piece.seen)
        return piece.seen

    def wrote(self, piece: Piece, before: float | None) -> None:
        """`piece` went out; `before` = where the output was until then."""
        engine = self.engine
        start = piece.start(before)
        if (self.anchor is not None and before is not None and abs(start - before) > AXIS_SECONDS
                and abs(start - near(self.guess(piece.num), start)) > AXIS_SECONDS):
            engine.clock.reset()  # the encoder was restarted
        engine.clock.note(piece.seen, start + piece.length)
        self.anchor = (piece.num, start)
        if piece.segment.date is not None:
            self.dated = (piece.num, piece.segment.date, piece.segment.duration)
            self.latest = (piece.num, piece.segment.date, piece.seen)
        position = piece.feed.times.get(piece.num)
        self.offset = start - position if position is not None else None
        self.num, self.source, self.recorded, self.crossed = piece.num, piece.feed, 0.0, False
        for number in [n for n in self.pieces if n <= piece.num]:
            del self.pieces[number]

    def new_axis(self, seconds: float) -> None:
        """The recording went on with time stamps `seconds` lower than before."""
        if self.anchor is not None:
            self.anchor = (self.anchor[0], self.anchor[1] - seconds)
        self.offset = None
