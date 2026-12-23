"""Bridge an ad with another session of the same live stream.

Twitch puts the ads into each session on its own: another one may have none, or gets them a few seconds later. Only a few
are opened: in December 2026 every channel began to have ads in all of them while one address opened some hundred.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .play_sessions import SESSION_LIMIT
from .play_sources import Offline, Session
from .play_state import JOIN, Feed, Job, Pause, Source, reason

if TYPE_CHECKING:
    from .play_engine import Engine

# One of the kinds in `player_types` is opened at once, the next ones so long after the ad was announced and only without
# a recording. A stream that begins with an ad has nothing to show yet: two at once.
MOMENTS = (0.0, 10.0, 30.0)
MOMENTS_AT_START = (0.0, 0.0, 10.0)
# The recording waits this long for the first answer.
ANSWER_SECONDS = 2.5
# After a request that failed the next one follows in this time, then in twice as long and so on.
AGAIN_SECONDS = 1.0
MOST_FAILURES = 5  # in one break
# So many failed requests for its playlist in a row are the end of a session.
GIVE_UP_ERRORS = 5

# The session over a public proxy (`Standby`).
STANDBY = -1  # its `Feed.kind`
# A stream has to run this long before one is opened: nobody needs it who only looks into the channel.
SETTLE_SECONDS = 15.0
# Its playlist is read this often to keep it, sooner after an error.
KEEP_SECONDS = 45.0
KEEP_AGAIN_SECONDS = 5.0
KEEP_ERRORS = 3
# When it does not open, or its playlist does not load, the next one follows after this time, then after twice as long ...
STANDBY_AGAIN_SECONDS = 10.0
STANDBY_MOST_SECONDS = 300.0
# After so many breaks in a row in which it had the ads as well there is no more of them in this stream.
MOST_USELESS = 3


class Bridge:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.standby = Standby(engine)
        self.kinds = engine.options.types.against_ads
        self.first = 0  # the kind to begin with: the one that helped last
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
        return bool(self.opening) or self.standby.opening is not None or self._first_answer()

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
        if not engine.options.adblock:
            return
        self.standby.plan()
        if engine.pause is None:
            if self.feeds and self.count == len(MOMENTS) and self.feed is None:
                self.first = (self.first + self.count) % len(self.kinds)  # of a longer list the others next time
            self.feeds = []
            return
        if engine.pause is not self.pause:
            # The ones of the break before get the ads like the first session.
            self.pause, self.count, self.failures, self.open_at = engine.pause, 0, 0, 0.0
            self.feeds = self.standby.join()
        if engine.sessions.back and not engine.live.gap_ahead:
            return  # the break is over
        feed = self.feed
        if feed is not None and feed.kind != STANDBY:
            self.first = feed.kind
        for other in [feed] if feed is not None else self.feeds:
            if not other.ended and other.errors < GIVE_UP_ERRORS and (not other.ahead or other.watch.room > JOIN):
                engine.sessions.ask(other, engine.quality.wanted())
        while feed is None and self._open_next():
            pass

    def _open_next(self) -> bool:
        engine, pause = self.engine, self.pause
        moments = (MOMENTS_AT_START if pause.first else MOMENTS)[:len(self.kinds)]
        if self.count == len(moments) or self.failures == MOST_FAILURES or self.trying and moments[self.count]:
            return False
        if self._first_answer() and not self.count and engine.now < pause.began + ANSWER_SECONDS:
            engine.later(pause.began + ANSWER_SECONDS)
            return False  # the standby comes first
        moment = max(self.open_at, pause.began + moments[self.count])
        if (moments[self.count] or self.failures) and engine.recording.helps:
            return False  # it has the same content
        if engine.now < moment:
            engine.later(moment)
            return False
        kind = (self.first + self.count + self.failures) % len(self.kinds)
        self.count += 1
        self.opening.append(engine.start("session", Source("another session", *self.kinds[kind]), limit=SESSION_LIMIT,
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


class Standby:
    """A session over a public proxy of ttv.lol, for the ad breaks of a channel without a recording.

    Twitch sells no ads in the country of the proxy, and decides about them when a break begins: a session that was opened
    before stays free of them, one opened during the break gets them like all others (measured December 2026).
    """

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.feed: Feed | None = None
        self.opening: Job | None = None
        self.proxy = 0  # which one is next
        self.open_at = 0.0
        self.look_at = 0.0
        self.failures = 0  # in a row
        self.useless = 0  # breaks in a row in which it was no help
        self.joined = False  # the ad break that runs, or the last one
        self.spoiled = False  # it had ads in there

    def plan(self) -> None:
        engine, options, feed = self.engine, self.engine.options, self.feed
        if engine.pause is None and self.joined:
            self._judge()
        elif feed is not None and engine.pause is not None:
            self.spoiled = self.spoiled or feed.ahead
        elif feed is not None:
            self._keep(feed)
        elif self.opening is None and self._wanted():
            proxies = options.public_proxies
            source = Source("a ttv.lol proxy", *options.types.proxy, via=proxies[self.proxy % len(proxies)])
            self.opening = engine.start("session", source, limit=SESSION_LIMIT, done=lambda job: self._opened(source, job))

    def _wanted(self) -> bool:
        engine, options = self.engine, self.engine.options
        if not options.public_proxies or options.proxies or self.useless >= MOST_USELESS:
            return False
        if engine.pause is None and not engine.played or engine.pause is not None and not engine.pause.first:
            return False
        moment = max(self.open_at, engine.began + SETTLE_SECONDS if engine.pause is None else 0.0)
        if engine.now < moment:
            engine.later(moment)
            return False
        engine.recording.look()
        return engine.recording.state == "none"

    def _opened(self, source: Source, job: Job) -> None:
        engine, bridge = self.engine, self.engine.bridge
        self.opening = None
        if not isinstance(job.result, Session) or not job.result.variants:
            self._failed(reason(job.error))
            return
        self.feed = Feed(source.label, job.result, engine.now, via=source.via, kind=STANDBY)
        self.look_at = engine.now
        if engine.pause is not None and engine.pause is bridge.pause:
            bridge.feeds += self.join()

    def _failed(self, why: str) -> None:
        self.feed = None
        self.failures += 1
        self.proxy += 1
        self.open_at = self.engine.now + min(STANDBY_AGAIN_SECONDS * 2.0 ** (self.failures - 1), STANDBY_MOST_SECONDS)
        if self.failures <= len(self.engine.options.public_proxies):
            self.engine.log(f"a session over a ttv.lol proxy is no help to this stream ({why})")

    def _keep(self, feed: Feed) -> None:
        engine, quality = self.engine, self.engine.quality.wanted()
        if feed.ended or feed.errors >= KEEP_ERRORS:
            self._failed("the broadcast is over" if feed.ended else "its playlist does not load")
            return
        if feed.answered is not None and not feed.errors:
            self.failures = 0
        moment = feed.next_poll + KEEP_AGAIN_SECONDS if feed.errors else self.look_at
        if feed.polls or quality is None:
            return
        if engine.now < moment:
            engine.later(moment)
            return
        self.look_at = engine.now + KEEP_SECONDS
        engine.sessions.read_playlist(feed, quality)

    def join(self) -> list[Feed]:
        """An ad break begins: from now on it is asked like the others."""
        feed = self.feed
        if feed is None:
            return []
        self.joined, self.spoiled = True, False
        feed.opened = feed.fresh = self.engine.now
        feed.answered, feed.errors, feed.next_poll = None, 0, 0.0
        return [feed]

    def _judge(self) -> None:
        """The break is over."""
        self.joined = False
        if not self.spoiled:
            self.useless = 0
            return
        self.useless += 1
        self._failed("it has the same ads")
