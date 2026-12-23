"""Bridge an ad with another session of the same live stream.

Twitch puts the ads into each session on its own: another one may have none, or gets them a few seconds later. Only a few
are opened, because an address that opens many gets ads in all of them (seen in December 2026).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .play_sessions import SESSION_LIMIT
from .play_sources import Offline, Session
from .play_state import JOIN, Feed, Job, Pause, Source, reason

if TYPE_CHECKING:
    from .play_engine import Engine

# (player type, platform) that a session claims to be, in the order they are tried. The one that helped comes first in
# the next break.
KINDS = (("popout", "web"), ("site", "ps4"), ("embed", "web"))
# One is opened at once, the next ones so long after the ad was announced and only without a recording. A stream that
# begins with an ad has nothing to show yet: two at once.
MOMENTS = (0.0, 10.0, 30.0)
MOMENTS_AT_START = (0.0, 0.0, 10.0)
# The recording waits this long for the first answer.
ANSWER_SECONDS = 2.5
# After a request that failed the next one follows in this time, then in twice as long and so on.
AGAIN_SECONDS = 1.0
MOST_FAILURES = 5  # in one break
# So many failed requests for its playlist in a row are the end of a session.
GIVE_UP_ERRORS = 5


class Bridge:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.first = 0  # the kind to begin with
        self.opening: list[Job] = []
        # in this ad break
        self.pause: Pause | None = None
        self.feeds: list[Feed] = []
        self.count = 0  # sessions opened, or about to
        self.failures = 0  # those that did not open
        self.open_at = 0.0

    @property
    def feed(self) -> Feed | None:
        """The session that has what comes next, and no ad ahead."""
        return next((feed for feed in self.feeds if self.engine.sessions.delivers(feed)), None)

    @property
    def trying(self) -> bool:
        """One of them may have it in a moment."""
        return bool(self.opening) or self._first_answer()

    @property
    def holds(self) -> bool:
        """There is no need to load the same from the recording: a session has it, or may have it in a moment."""
        if self.feed is not None:
            return True
        until = self.engine.pause.began + ANSWER_SECONDS
        if not self.trying or any(feed.ahead for feed in self.feeds) or self.engine.now >= until:
            return False
        self.engine.later(until)
        return True

    def _first_answer(self) -> bool:
        """The first playlist of one of them is on its way."""
        return any(feed.answered is None and not self.engine.sessions.trouble(feed) for feed in self.feeds)

    def plan(self) -> None:
        engine = self.engine
        if engine.pause is None or not engine.options.adblock:
            return
        if engine.pause is not self.pause:
            # A session from before the break gets the ads like the first one.
            self.pause, self.feeds, self.count, self.failures, self.open_at = engine.pause, [], 0, 0, 0.0
        if engine.sessions.back and (engine.live.num is None or not engine.live.gap_ahead):
            return  # the break is over
        feed = self.feed
        if feed is not None:
            self.first = feed.kind
        for other in [feed] if feed is not None else self.feeds:
            if not other.ended and other.errors < GIVE_UP_ERRORS and (not other.ahead or other.watch.room > JOIN):
                engine.sessions.ask(other, engine.quality.wanted())
        while feed is None and self._open_next():
            pass

    def _open_next(self) -> bool:
        engine, pause = self.engine, self.pause
        moments = MOMENTS_AT_START if pause.first else MOMENTS
        if self.count == len(KINDS) or self.failures == MOST_FAILURES or self.trying and moments[self.count]:
            return False
        moment = max(self.open_at, pause.began + moments[self.count])
        if (moments[self.count] or self.failures) and engine.recording.helps:
            return False  # it has the same content
        if engine.now < moment:
            engine.later(moment)
            return False
        kind = (self.first + self.count + self.failures) % len(KINDS)
        self.count += 1
        self.opening.append(engine.start("session", Source("another session", *KINDS[kind]), limit=SESSION_LIMIT,
                                         done=lambda job: self._opened(pause, kind, job)))
        return True

    def _opened(self, pause: Pause, kind: int, job: Job) -> None:
        self.opening.remove(job)
        engine = self.engine
        if pause is not self.pause:
            return
        if isinstance(job.result, Session) and job.result.variants:
            self.feeds.append(Feed("another session", job.result, engine.now, kind=kind))
            engine.sessions.offline = []
            return
        if isinstance(job.error, Offline):
            engine.sessions.offline.append(engine.now)
        self.open_at = engine.now + AGAIN_SECONDS * 2.0 ** self.failures
        self.failures += 1
        self.count -= 1
        engine.log(f"another session against the ad in this stream did not open ({reason(job.error)})")
