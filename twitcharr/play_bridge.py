"""Bridge an ad over a public ttv.lol proxy: another session of the same live stream, asked for where Twitch shows no ads.

Twitch decides by the address that asks for a playlist, each time (measured December 2026). So every playlist of such a
session comes over the proxy, and the video as always directly from Twitch. The proxies belong to volunteers: they are
only asked while an ad runs that the recording of the channel does not cover in time, and no more often than necessary.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .play_sessions import HUNG_SECONDS, SESSION_LIMIT, SPARE_SECONDS
from .play_sources import Session
from .play_state import Feed, Job, Pause, Source, reason

if TYPE_CHECKING:
    from .play_engine import Engine

# While the recording may still come, a session is opened so long before a viewer runs dry. It takes about half of that.
LEAD_SECONDS = 6.0
# The same for a stream that begins with an ad, after the beginning of the ad.
START_SECONDS = 3.0
# When none of the proxies has helped they are tried again after this time, then after twice as long and so on.
AGAIN_SECONDS = 4.0
# One that helped for this long has shown that it can: when it stops to, all of them get another chance at once.
STEADY_SECONDS = 15.0
# So many failed requests in a row are the end of a session.
GIVE_UP_ERRORS = 5


class Bridge:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.proxies = engine.options.public_proxies if engine.options.adblock else []
        self.feeds: list[Feed] = []
        self.opening: list[Job] = []
        self.best = 0  # the proxy that helped last
        # in this ad break
        self.pause: Pause | None = None
        self.next = 0  # the proxy whose turn it is
        self.tried = 0  # sessions opened without help
        self.again_at = 0.0
        self.used = False  # content from here went out

    @property
    def feed(self) -> Feed | None:
        """The session that has what comes next."""
        return next((feed for feed in self.feeds if self.engine.sessions.delivers(feed)), None)

    @property
    def trying(self) -> bool:
        """One of them may have it in a moment."""
        return bool(self.opening) or any(self._promises(feed) for feed in self.feeds)

    def _promises(self, feed: Feed) -> bool:
        """It is asked for the first time, or for the first time since the last break."""
        if feed.answered is None:
            return not self.engine.sessions.trouble(feed)
        return not (feed.ahead or feed.errors) and any(
            self.engine.now < job.started + HUNG_SECONDS for job in feed.polls)

    def plan(self) -> None:
        engine, now = self.engine, self.engine.now
        self.feeds = [feed for feed in self.feeds if now - (feed.answered or feed.opened) < SPARE_SECONDS]
        if engine.pause is None or not self.proxies:
            return
        if engine.pause is not self.pause:
            self.pause, self.next, self.tried, self.again_at, self.used = engine.pause, self.best, 0, now, False
        if not self._needed():
            return
        feed = self.feed
        if feed is not None:
            self.best = self.proxies.index(feed.via)
            if now > feed.opened + STEADY_SECONDS:
                self.tried, self.again_at = 0, now
        for other in [feed] if feed is not None else self.feeds:
            if not (other.ahead or other.ended) and other.errors < GIVE_UP_ERRORS:  # one with errors may recover
                engine.sessions.ask(other, engine.quality.wanted())
        if feed is None and not any(self._promises(other) for other in self.feeds):
            self._open_next()

    def _needed(self) -> bool:
        """Nothing else fills this break in time."""
        engine = self.engine
        if engine.sessions.back and (engine.live.num is None or not engine.live.gap_ahead):
            return False
        if self.used or not engine.recording.helps:
            return True
        moment = engine.reserve.dry - LEAD_SECONDS if engine.played else engine.pause.began + START_SECONDS
        if engine.now < moment:
            engine.later(moment)
            return False
        return not engine.has_next()

    def _open_next(self) -> None:
        """One proxy after the other: at once when the one before did not help, beside it when that takes long."""
        engine, now, proxies = self.engine, self.engine.now, len(self.proxies)
        moment = self.opening[-1].started + HUNG_SECONDS if self.opening else now
        if self.tried % proxies == 0:
            if self.opening:
                return
            moment = max(moment, self.again_at)
        if now < moment:
            engine.later(moment)
            return
        which = self.next
        self.next, self.tried = (which + 1) % proxies, self.tried + 1
        if self.tried % proxies == 0:
            self.again_at = now + AGAIN_SECONDS * 2 ** (self.tried // proxies - 1)
        source = Source(f"ttv.lol proxy {which + 1}", via=self.proxies[which])
        self.opening.append(engine.start("session", source, limit=SESSION_LIMIT,
                                         done=lambda job: self._opened(source, job)))
        engine.later(now + HUNG_SECONDS)

    def _opened(self, source: Source, job: Job) -> None:
        self.opening.remove(job)
        if isinstance(job.result, Session) and job.result.variants:
            self.feeds.append(Feed(source.label, job.result, self.engine.now, via=source.via, bridge=True))
        else:
            self.engine.log(f"{source.label} does not help against the ad in this stream ({reason(job.error)})")
