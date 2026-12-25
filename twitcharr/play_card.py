"""The "Ad break" card: shown when an ad is the reason that nothing goes on and the viewers would run dry."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .play_sessions import AD_POLL_SPARE_SECONDS
from .play_state import Job, reason

if TYPE_CHECKING:
    from .play_engine import Engine

PIECE_SECONDS = 2.0
SHORTEST_SECONDS = 0.5
CARD_LIMIT = 6.0
STILL_LIMIT = 6.0
# A piece is made this long before it is needed.
AHEAD_SECONDS = 2.5
# How long after the usual moment the card begins when nothing else can come.
GRACE_SECONDS = 0.5
# A stream that begins with an ad waits this long for the recording or another session before the card shows.
START_SECONDS = 3.0
# When one has been found its first segment still has to load.
FOUND_SECONDS = 4.5


class Card:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.shown = False  # at least once in this stream
        self.running = False
        self.background: object = None
        self.asked = False  # for the background
        self.job: Job | None = None
        self.ready: tuple | None = None  # the next piece: (data, info)
        self.last: tuple | None = None
        self.failures = 0
        self.retry_at = 0.0  # after a failure

    def stop(self) -> None:
        self.running = False

    def forget(self) -> None:
        """The stream has another picture format than what was made."""
        if self.job is not None:
            self.engine.cancel(self.job)
        self.job = self.ready = self.last = None

    def clear(self) -> None:
        """The break is over: the next one gets a new background and countdown."""
        self.forget()
        self.running = self.asked = False
        self.background = None

    def plan(self) -> None:
        engine = self.engine
        if engine.pause is None:
            return
        moment = self._moment()
        if moment is None:
            return
        if engine.latest is not None and not self.asked:
            self.asked = True
            engine.start("still", engine.latest.data, engine.latest.info, engine.quality.target, limit=STILL_LIMIT,
                         done=self._still_made)
        if engine.goes_on_until(moment + 0.3):
            return
        if engine.played and not self.running and engine.has_next() and engine.early_lasts():
            engine.later(moment)  # only held back: it goes out before a card does
            if engine.now >= moment:
                engine.put_early()
            return
        if self.job is None and self.ready is None:
            if engine.now < moment - AHEAD_SECONDS:
                engine.later(moment - AHEAD_SECONDS)
                return
            if engine.now < self.retry_at:
                engine.later(self.retry_at)
            else:
                self._make(moment)
        if engine.now < moment:
            engine.later(moment)
        elif self.ready is not None:
            self.last, self.ready = self.ready, None
            self._show(self.last)
        elif self.last is not None and engine.now >= moment + 0.3:
            self._show(self.last)  # the machine is slow: rather the same seconds again than nothing
        elif self.last is not None:
            engine.later(moment + 0.3)

    def _moment(self) -> float | None:
        """When a card has to go out unless something better comes first. None = not at all."""
        engine = self.engine
        if not engine.played and not self.running:
            hope = (engine.recording.helps or engine.sessions.trying or engine.bridge.trying
                    or engine.live.on_its_way())
            found = engine.bridge.feed is not None
            begin = engine.pause.began + (FOUND_SECONDS if found else START_SECONDS if hope else 0.0)
            if engine.now < begin:
                engine.later(begin)
                return None
            return engine.now if engine.quality.format_for_card() else None
        if engine.quality.target is None:
            return None
        if engine.recording.helps or not self.running and (engine.bridge.trying or engine.live.on_its_way()):
            return engine.reserve.last_call  # something better is on its way: wait as long as nobody notices
        return min(self._due() if self.running else engine.reserve.due + GRACE_SECONDS, engine.reserve.dry)

    def _due(self) -> float:
        """When the next piece of a running card goes out: early enough that the content after the ad finds as much in
        hand as the ad did. `Reserve.due` counts with the longest segments, and the first one after the ad may be a
        short one: without this the card would be too short by the difference, break after break."""
        engine = self.engine
        live = engine.live.next_piece()
        if not engine.played or live is None or not live.seen:
            return engine.reserve.due
        return engine.reserve.due - engine.reserve.step + live.segment.duration

    def _show(self, piece: tuple) -> None:
        engine = self.engine
        data, info = piece
        seconds = info.end - info.start
        if not self.running:
            self.running = True
            late = engine.recording.helps and engine.recording.state == "open"
            engine.log(f"stream shows the ad break card{', the recording is late' if late else ''}")
        engine.world.write(data, info, None, None, 0.0)
        self.shown = True
        engine.reserve.wrote(engine.now, seconds, usual=False)
        engine.pause.card += seconds
        engine.again()

    def _still_made(self, job: Job) -> None:
        self.background = job.result

    def _make(self, moment: float) -> None:
        engine = self.engine
        back = self._back_at()
        # A card that began late catches up at once, so it lasts from the moment it was due.
        begin = self._due() if engine.played or self.last is not None else moment
        remaining = None if back is None else max(0.0, back - begin)
        seconds = PIECE_SECONDS
        if remaining is not None and 0.0 < remaining < PIECE_SECONDS + SHORTEST_SECONDS:
            seconds = max(SHORTEST_SECONDS, remaining)  # the last piece ends where the content begins
        total = max(engine.sessions.main.watch.length(), remaining or 0.0) or None
        self.job = engine.start("card", engine.quality.target, engine.options.name or engine.options.login, seconds,
                                remaining, total, self.background, limit=CARD_LIMIT, done=self._made)

    def _made(self, job: Job) -> None:
        self.job = None
        if job.error is None and job.result:
            self.ready, self.failures = job.result, 0
            return
        self.failures += 1
        self.retry_at = self.engine.now + min(0.5 * 2 ** self.failures, 15.0)
        if self.failures == 1:
            self.engine.log(f"the ad break card of this stream could not be made ({reason(job.error)})")

    def _back_at(self) -> float | None:
        """When the content goes out again. None = not known, or the recording may be faster."""
        engine = self.engine
        if engine.recording.state == "open":
            return None
        first = None if engine.played else engine.goes_on_at()
        if first is not None:
            return first  # the first content of a stream waits less than the usual time
        end, lag = engine.sessions.main.watch.end(), engine.sessions.dates.lag
        live = engine.live.next_piece()
        if live is not None and live.seen:
            segment = live.segment
            listed = live.seen if segment.date is None or lag is None else segment.date + segment.duration + lag
            # Nobody asks all the time while an ad runs: it was listed a little before it was seen.
            return max(live.seen - AD_POLL_SPARE_SECONDS, min(live.seen, listed)) + engine.need
        if end is None or lag is None:
            return None
        back = end + lag + engine.sessions.step + engine.need
        return back if back > engine.now + 1.0 else None
