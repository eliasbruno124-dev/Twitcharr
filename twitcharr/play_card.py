"""The "Ad break" card: shown when an ad is the reason that nothing goes on and the viewers would run dry."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .play_state import SEGMENT_SECONDS, Job, reason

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
# A stream that begins with an ad waits this long for the recording before the card shows.
START_SECONDS = 3.0


class Card:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.running = False
        self.background: object = None
        self.asked = False  # for the background
        self.job: Job | None = None
        self.ready: tuple | None = None  # the next piece: (data, info)
        self.last: tuple | None = None
        self.failures = 0

    def stop(self) -> None:
        self.running = False

    def clear(self) -> None:
        """The break is over: the next one gets a new background and countdown."""
        if self.job is not None:
            self.engine.cancel(self.job)
        self.running = self.asked = False
        self.background = self.job = self.ready = self.last = None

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
        if self.job is None and self.ready is None:
            if engine.now < moment - AHEAD_SECONDS:
                engine.later(moment - AHEAD_SECONDS)
                return
            self._make(moment)
        if engine.now < moment:
            engine.later(moment)
        elif self.ready is not None:
            self.last, self.ready = self.ready, None
            self._show(self.last)
        elif self.last is not None and engine.now >= moment + 0.3:
            self._show(self.last)  # the machine is slow: rather the same seconds again than nothing
        else:
            engine.later(moment + 0.3)

    def _moment(self) -> float | None:
        """When a card has to go out unless something better comes first. None = not at all."""
        engine = self.engine
        if not engine.played and not self.running:
            begin = engine.pause.began + (START_SECONDS if engine.recording.helps else 0.0)
            if engine.now < begin:
                engine.later(begin)
                return None
            return engine.now if engine.quality.format_for_card() else None
        if engine.quality.target is None:
            return None
        if engine.recording.helps or not self.running and engine.sessions.any_delivers:
            return engine.reserve.dry - 0.2  # something better is on its way: wait as long as nobody notices
        return engine.reserve.due + (0.0 if self.running else GRACE_SECONDS)

    def _show(self, piece: tuple) -> None:
        engine = self.engine
        data, info = piece
        seconds = info.end - info.start
        if not self.running:
            self.running = True
            engine.log("stream shows the ad break card")
        engine.world.write(data, info, None, None, 0.0)
        engine.reserve.wrote(engine.now, seconds, usual=False)
        engine.pause.card += seconds
        engine.again()

    def _still_made(self, job: Job) -> None:
        self.background = job.result

    def _make(self, moment: float) -> None:
        engine = self.engine
        back = self._back_at()
        remaining = None if back is None else max(0.0, back - moment)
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
        if self.failures == 1:
            self.engine.log(f"the ad break card of this stream could not be made ({reason(job.error)})")

    def _back_at(self) -> float | None:
        """When the live content goes out again. None = not known, or the recording may be faster."""
        engine = self.engine
        if engine.recording.state == "open":
            return None
        live = engine.live.next_piece()
        if live is not None and live.seen:
            return live.seen + engine.need
        end, lag = engine.sessions.main.watch.end(), engine.sessions.dates.lag
        if end is None or lag is None:
            return None
        back = end + lag + SEGMENT_SECONDS + engine.need
        return back if back > engine.now + 1.0 else None
