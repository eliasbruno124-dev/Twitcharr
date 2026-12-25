"""Bridge an ad with another session of the same live stream.

Twitch puts the ads into each session on its own: another one may have none, or gets them a few seconds later. Only a
few are opened: in December 2026 every channel began to have ads in all of them while one address opened some hundred.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .play_hls import AdWatch
from .play_sessions import HUNG_SECONDS, SESSION_LIMIT, SPARE_SECONDS
from .play_sources import Offline, Session
from .play_state import Feed, Job, Pause, Source, reason

if TYPE_CHECKING:
    from .play_engine import Engine

# One of the kinds in `player_types` is opened at once, the next ones so long after the ad was announced and only
# without a recording. A stream that begins with an ad has nothing to show yet: two at once.
MOMENTS = (0.0, 10.0, 30.0)
MOMENTS_AT_START = (0.0, 0.0, 10.0)
# The recording waits this long for the first answer.
ANSWER_SECONDS = 2.5
# After a request that failed the next one follows in this time, then in twice as long and so on.
AGAIN_SECONDS = 1.0
MOST_FAILURES = 5  # in one break
# So many failed requests for its playlist in a row are the end of a session.
GIVE_UP_ERRORS = 5
# After content for this long the next ads are a new break, although the stream has not come that far yet.
BACK_SECONDS = 3.0
# Less than this of a break from one kind of session is no help: many have some content first, and then the ads.
HELP_SECONDS = 10.0

# The session over a public proxy (`Standby`).
STANDBY = -1  # its `Feed.kind`
# A stream has to run this long before one is opened: nobody needs it who only looks into the channel.
SETTLE_SECONDS = 15.0
# Its playlist is read this often to keep it and the connection to it (`IDLE_SECONDS` in play_http), sooner after an
# error. While new connections to a proxy failed, 34 of 35 requests over open ones were answered (measured December 2026).
KEEP_SECONDS = 20.0
KEEP_AGAIN_SECONDS = 5.0
# When none of the proxies has opened one, they are asked again after this time, then after twice as long and so on.
STANDBY_AGAIN_SECONDS = 10.0
STANDBY_MOST_SECONDS = 120.0
PAUSE_AGAIN_SECONDS = 1.0  # the same during an ad break
PAUSE_MOST_SECONDS = 30.0
# So many are opened one after the other during a break: for the one that was not there, and for those that have the ads
# as well (on an evening in December 2026 4 of 12, and 5 of 13 of the new ones). As long as nothing else helps, the next
# ones follow after this time, twice this time and so on.
MOST_IN_A_BREAK = 4
MORE_SECONDS = 5.0
# After so many breaks in a row in which they had the ads as well there are none of them for this time.
MOST_USELESS = 3
REST_SECONDS = 1800.0
# Twitch says so often that there is no such playlist: the session is over. Other errors are the proxy's.
MOST_GONE = 2


class Bridge:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.standby = Standby(engine)
        self.kinds = engine.options.types.against_ads
        self.first = 0  # the kind to begin with
        self.opening: list[Job] = []
        # in this ad break
        self.pause: Pause | None = None
        self.feeds: list[Feed] = []
        self.count = 0  # sessions opened, or about to
        self.failures = 0  # those that did not open
        self.open_at = 0.0
        self.began = 0.0  # its ads, or those that came after content again
        self.back: float | None = None  # since when the first session has content after them

    @property
    def feed(self) -> Feed | None:
        """The session that lists content, and no ad after it."""
        return next((feed for feed in self.feeds if self.engine.sessions.delivers(feed)), None)

    @property
    def enough(self) -> bool:
        """The stream goes on with one of them. Not when a piece is missing before what it lists: another one may still
        have that."""
        feed, hole = self.feed, self.engine.live.hole
        return feed is not None and (hole is None or hole > (feed.newest or 0))

    @property
    def trying(self) -> bool:
        """One of them may have it in a moment."""
        return self.answer_due or bool(self.standby.opening)

    @property
    def answer_due(self) -> bool:
        """One of them was opened just now, and what it lists is not known yet."""
        return bool(self.opening) or self._first_answer()

    @property
    def holds(self) -> bool:
        """There is no need to load the same from the recording: a session has it, or may have it in a moment."""
        feed = self.feed
        if feed is not None and feed.after_ads is not None:  # not only the end of its ads
            # When nothing loads from one of them, that may be the servers' fault. The recording has others.
            return feed.works or not any(self.engine.sessions.fails(other) for other in self.feeds)
        until = self.began + ANSWER_SECONDS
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
        if self.feeds and engine.pause is not self.pause:
            self._learn()
            self.feeds = []  # in the next break they get the ads like the first session
        if engine.pause is None:
            self.standby.plan()
            return
        if engine.pause is not self.pause:
            self.pause, self.count, self.failures, self.open_at = engine.pause, 0, 0, 0.0
            self.began, self.back = self.pause.began, None
            self.feeds = self.standby.join(self.pause)
        self._next_ads()
        if engine.sessions.back and not engine.live.gap_ahead and not engine.live.borrowed:
            return  # the break is over
        feed, enough = self.feed, self.enough
        # The ads of this one are over, but nothing follows.
        stuck = feed is not None and feed.after_ads is None and engine.now - feed.fresh > feed.step + 1.0
        # One that lists what is still to be loaded, too: without an answer for a while it counts as dead.
        lenders = [piece.feed for piece in engine.live.pieces.values() if piece.state in ("new", "loading")] \
            if engine.live.borrowed else []
        unlisted = engine.live.unlisted
        for other in self.feeds:
            helps = other is feed or feed is None or stuck or other in lenders or not enough and other.answered is None or (
                any(number in table for number in unlisted for table in other.known.values()))
            if helps and self._worth_asking(other):
                engine.sessions.ask(other, engine.quality.wanted())
        while not enough and self._open_next():
            pass
        self.standby.plan()

    def _next_ads(self) -> None:
        """The next ads may come before the content after the last ones went out. They need sessions of their own."""
        engine = self.engine
        if engine.sessions.back:
            self.back = self.back or engine.now
        elif engine.sessions.ahead:
            if self.back is not None and engine.now - self.back >= BACK_SECONDS and not engine.recording.helps:
                self.count, self.failures, self.open_at, self.began = 0, 0, 0.0, engine.now
            self.back = None

    def _learn(self) -> None:
        """The next break begins with the kind that helped most in this one, or else with the next ones of a longer
        list."""
        seconds, kind = max((self.pause.others[kind], kind) for kind in range(len(self.kinds)))
        if seconds >= HELP_SECONDS:
            self.first = kind
        elif self.count == len(MOMENTS):
            self.first = (self.first + self.count) % len(self.kinds)

    @staticmethod
    def _worth_asking(feed: Feed) -> bool:
        return not feed.ended and (feed.gone < MOST_GONE if feed.routes else feed.errors < GIVE_UP_ERRORS)

    def _open_next(self) -> bool:
        engine, pause = self.engine, self.pause
        moments = (MOMENTS_AT_START if pause.first else MOMENTS)[:len(self.kinds)]
        if self.count == len(moments) or self.failures == MOST_FAILURES:
            return False
        if moments[self.count] and self.answer_due:
            return False
        if self._first_answer() and not self.count and engine.now < self.began + ANSWER_SECONDS:
            engine.later(self.began + ANSWER_SECONDS)
            return False  # the standby comes first
        moment = max(self.open_at, self.began + moments[self.count])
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
        self.count = max(0, self.count - 1)  # it may be from before the next ads (`_next_ads`)
        engine.log(f"another session against the ad in this stream did not open ({reason(job.error)})")


class Standby:
    """A session over a public proxy of ttv.lol, for the ad breaks.

    Twitch sells few ads in the countries these proxies are in. As an embedded player such a session was free of them in
    8 of 9 breaks, as the website in none of 69 (measured December 2026). The proxies do not always answer, so it is
    opened before the break and read over whichever of them does. It comes before the recording, which many channels do
    not have and which is sometimes too late: in 3 of 15 breaks for some seconds.
    """

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.feed: Feed | None = None
        self.opening: list[Job] = []
        self.proxy = 0  # which one opens the next session
        self.open_at = 0.0
        self.look_at = 0.0
        self.failures = 0  # in a row
        self.told: set[str] = set()  # why, as far as it is in the log
        self.useless = 0  # breaks in a row in which it was no help
        self.rest_until = 0.0
        # in this ad break, or in the last one
        self.pause: Pause | None = None  # None = it is over, and what the session was good for is known
        self.spoiled = False  # it has ads in there: the next proxy opens another one
        self.ads = False  # one of them had
        self.count = 0  # opened
        self.latest = 0.0  # when the last one was

    @property
    def lost(self) -> bool:
        """There is none, or it plays nothing any more."""
        return self.feed is None or self.feed.ended or self.feed.gone >= MOST_GONE

    @property
    def doubtful(self) -> bool:
        """Another one is needed: there is none, it has ads, or it does not load over any of the proxies. That is not
        always their fault: one was dead over both of them while they served others (seen December 2026)."""
        if self.lost or self.spoiled:
            return True
        if self.engine.pause is None:
            return self.feed.errors >= 2 * len(self.feed.routes)  # nobody waits for it now
        return bool(self.engine.sessions.trouble(self.feed))

    def plan(self) -> None:
        if self.engine.pause is None:
            if self.pause is not None:
                self._judge()
            if self.feed is not None:
                self._keep(self.feed)
        elif self.feed is not None and self.feed.ahead:
            self.spoiled = self.ads = True
        while self._wanted():
            self._open()

    def _wanted(self) -> bool:
        """This is the moment to open another one."""
        engine, options = self.engine, self.engine.options
        if not options.public_proxies or options.proxies or engine.now < self.rest_until or not self.doubtful:
            return False
        moment = self.open_at
        if engine.pause is None:
            if self.opening or not engine.played:
                return False
            moment = max(moment, engine.began + SETTLE_SECONDS)
        else:
            if engine.bridge.enough:
                return False
            more = self.count + len(self.opening) - MOST_IN_A_BREAK + 1
            if more > 0:
                if self.opening or engine.recording.helps:
                    return False
                moment = max(moment, self.latest + MORE_SECONDS * more)
            if self.spoiled and engine.bridge.answer_due:
                return False  # first one that needs no proxy is tried
            if self.opening and (engine.played or len(self.opening) > 1):  # another proxy next to one that is slow or dead
                moment = max(moment, self.opening[-1].started + HUNG_SECONDS)
        if engine.now < moment:
            engine.later(moment)
            return False
        engine.recording.look()  # that there is none should be known before the first break, too
        return True

    def _open(self) -> None:
        options = self.engine.options
        via = options.public_proxies[self.proxy % len(options.public_proxies)]
        self.proxy += 1
        source = Source("a ttv.lol proxy", *options.types.proxy, via=via)
        self.opening.append(self.engine.start("session", source, limit=SESSION_LIMIT,
                                              done=lambda job: self._opened(source, job)))

    def _opened(self, source: Source, job: Job) -> None:
        engine = self.engine
        self.opening.remove(job)
        if not isinstance(job.result, Session) or not job.result.variants:
            self._failed(reason(job.error))
            return
        feed = Feed(source.label, job.result, engine.now, via=source.via, routes=tuple(engine.options.public_proxies),
                    kind=STANDBY)
        if self.doubtful:
            self.feed, self.spoiled, self.look_at = feed, False, engine.now
        if engine.pause is not None and engine.pause is engine.bridge.pause:
            self.count, self.latest = self.count + 1, engine.now
            engine.bridge.feeds.append(feed)

    def _failed(self, why: str) -> None:
        """Each proxy gets its turn at once, then all of them later again."""
        engine, proxies = self.engine, len(self.engine.options.public_proxies)
        self.failures += 1
        rounds, others = divmod(self.failures, proxies)
        first, most = (STANDBY_AGAIN_SECONDS, STANDBY_MOST_SECONDS) if engine.pause is None else (
            PAUSE_AGAIN_SECONDS, PAUSE_MOST_SECONDS)
        self.open_at = engine.now + (0.0 if others else min(first * 2.0 ** (rounds - 1), most))
        if why not in self.told:
            self.told.add(why)
            engine.log(f"a session over a ttv.lol proxy is no help to this stream ({why})")

    def _keep(self, feed: Feed) -> None:
        engine, quality = self.engine, self.engine.quality.wanted()
        if feed.ended:
            return  # the others will say so in a moment
        if self.lost or engine.now - (feed.opened if feed.answered is None else feed.answered) >= SPARE_SECONDS:
            self.feed = None
            self._failed("its playlist does not load")
            return
        if feed.answered is not None and not feed.errors and not self.spoiled:
            self.failures = 0
            self.told.clear()
        if feed.polls or quality is None:
            return
        moment = feed.next_poll + min(KEEP_AGAIN_SECONDS * feed.errors, KEEP_SECONDS) if feed.errors else self.look_at
        if engine.now < moment:
            engine.later(moment)
            return
        self.look_at = engine.now + KEEP_SECONDS
        engine.sessions.read_playlist(feed, quality)

    def join(self, pause: Pause) -> list[Feed]:
        """An ad break begins: from now on it is asked like the others."""
        if self.pause is not None:
            self._judge()
        self.pause, self.spoiled, self.ads = pause, False, False
        self.count, self.failures, self.open_at = 0, 0, 0.0
        feed = self.feed
        if feed is None:
            return []
        feed.opened = feed.fresh = self.engine.now
        feed.answered, feed.errors, feed.gone, feed.failing, feed.next_poll = None, 0, 0, None, 0.0
        feed.watch = AdWatch()  # an ad in its last playlist is long over
        return [feed]

    def _judge(self) -> None:
        """The break is over. A session that was no help stays until there is another one: a second break may follow."""
        helped, self.pause = self.pause.others[STANDBY] >= HELP_SECONDS, None
        self.spoiled = self.spoiled and not helped
        if self.spoiled:
            self._failed("it has the same ads")
        if helped or not self.ads and self.feed is not None and self.feed.answered is not None:
            self.useless = 0
        elif self.ads:
            self.useless += 1
            if self.useless >= MOST_USELESS:
                self.feed, self.rest_until = None, self.engine.now + REST_SECONDS
                self.engine.log(f"over the ttv.lol proxies this stream had the ads in {self.useless} breaks in a row, the "
                                f"next session is opened in {REST_SECONDS / 60:.0f} minutes")
