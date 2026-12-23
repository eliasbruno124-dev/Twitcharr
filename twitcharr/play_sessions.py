"""The sessions at Twitch: open them, read their playlists, keep the one that delivers in front."""
from __future__ import annotations

from typing import TYPE_CHECKING

from . import play_quality
from .play_hls import Segment, Variant
from .play_sources import NotAvailable, Offline, Session
from .play_state import SEGMENT_SECONDS, EdgeClock, Feed, Job, Source, reason

if TYPE_CHECKING:
    from .play_engine import Engine

# Without an answer or without new segments for this long a second session is opened next to the first one.
ANSWER_SECONDS = 4.0
STALE_SECONDS = 7.0
SESSION_LIMIT = 8.0
STREAMLINK_LIMIT = 16.0
PLAYLIST_LIMIT = 6.0
# A request without an answer for this long may be stuck: a second one starts over another connection.
HUNG_SECONDS = 2.5
REMEMBER_SECONDS = 120.0
# A session nobody asked for goes on without an ad of its own for 5 minutes, after 10 it may begin with one (measured
# December 2026).
SPARE_SECONDS = 300.0
MAX_SPARES = 3
# During an ad break another session is tried at once, the next one after this time, then after twice as long and so on,
# and only where that can help. A stream that begins with an ad tries so many at once: often one of them has none.
HELPER_SECONDS = 15.0
HELPERS_AT_START = 2
# How often a session is asked whether its ad is over: the one in front, the others.
AD_POLL_SECONDS = 1.5
AD_POLL_SPARE_SECONDS = 3.0
# A break that does not end: something else is wrong, look for a new session.
LONG_BREAK_SECONDS = 180.0


class Sessions:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.main: Feed | None = None
        self.spares: list[Feed] = []
        self.opening: list[tuple[Job, Source]] = []
        self.open_at = engine.now
        self.helper_at = 0.0
        self.helpers = 0  # tried in this ad break
        self.failures = 0  # sessions in a row that did not open
        self.useless = 0  # that did, but brought nothing
        self.refused = 0  # of these: definite answers
        self.why_refused = ""
        self.count = 0
        self.offline: list[float] = []  # when Twitch said that the channel is not live
        self.remember_at = engine.now
        self.remembered: dict = {}  # picture formats
        self.dates = EdgeClock()  # date in the playlist -> clock

    def plan(self) -> None:
        now = self.engine.now
        self.spares = [feed for feed in self.spares if not feed.ended
                       and now - (feed.answered or feed.opened) < SPARE_SECONDS][-MAX_SPARES:]
        self._choose_main()
        self._open_if_needed()
        self._read_playlists()

    # --- which session is in front ----------------------------------------------------

    def feeds(self) -> list[Feed]:
        return ([self.main] if self.main else []) + self.spares

    def trouble(self, feed: Feed) -> str:
        """Why a session does not deliver, "" = it does."""
        now = self.engine.now
        if feed.errors >= 2:
            return "its playlist does not load"
        if now - (feed.opened if feed.answered is None else feed.answered) >= ANSWER_SECONDS:
            return "its playlist does not answer"
        if not feed.ahead and now - feed.fresh >= STALE_SECONDS:
            return "its playlist has nothing new"
        return ""

    def delivers(self, feed: Feed) -> bool:
        """It lists content, and no ad comes next."""
        return feed.answered is not None and not feed.ahead and not feed.ended and not self.trouble(feed)

    @property
    def any_delivers(self) -> bool:
        return any(self.delivers(feed) for feed in self.feeds())

    @property
    def ahead(self) -> bool:
        """An ad runs or comes next in the session in front."""
        return self.main is not None and self.main.ahead

    def _choose_main(self) -> None:
        main = self.main
        if main is None or self.delivers(main):
            return
        played = self.engine.live.num
        for feed in self.spares:
            if self.delivers(feed) and (played is None or (feed.newest or 0) > played):
                why = "an ad" if main.ahead else self.trouble(main) or "no answer yet"
                name = feed.label if feed.label != main.label else "another session"
                self.engine.log(f"the stream continues with {name} ({main.label}: {why})")
                self.spares = [main if other is feed else other for other in self.spares]
                self.main = feed
                return

    # --- open sessions --------------------------------------------------------------------

    def _open_if_needed(self) -> None:
        engine = self.engine
        why = self._wanted()
        if not why:
            return
        if why == "ads" or not self.opening:
            if engine.now < self.open_at and (why != "ads" or self.failures):
                engine.later(self.open_at)
                return
            for _ in range(HELPERS_AT_START if why == "ads" and not engine.played else 1):
                self._open(self._source(why))
        job, source = self.opening[0]
        if len(self.opening) == 1 and source.via and all(feed.answered is None for feed in self.feeds()):
            # A proxy may be slow or dead: at the start the direct way begins next to it.
            engine.later(job.started + HUNG_SECONDS)
            if engine.now >= job.started + HUNG_SECONDS:
                self._open(Source("Twitch directly"))

    def _wanted(self) -> str:
        """Why another session is needed: "start", "trouble", "ads", or "" for not at all."""
        engine, main = self.engine, self.main
        if main is None:
            return "start"
        if main.ended:
            return ""
        if self.any_delivers:
            self.useless = 0
            return ""
        if main.answered is None and not main.errors:
            return "start"
        if self.trouble(main):
            return "trouble"
        if not main.ahead:
            engine.later(min(main.answered + ANSWER_SECONDS, main.fresh + STALE_SECONDS))
            return ""
        # Every direct session gets the same mid-roll, and a new one starts with an ad of its own: only a proxy helps,
        # or a second try when a stream begins with an ad.
        pause = engine.pause
        useful = pause is not None and (
            engine.options.adblock and bool(engine.options.proxies)
            or pause.first and engine.recording.state == "none"
            or engine.now - pause.began > LONG_BREAK_SECONDS)
        if not useful:
            return ""
        if engine.now < self.helper_at:
            engine.later(self.helper_at)
            return ""
        return "ads"

    def _source(self, why: str) -> Source:
        options = self.engine.options
        if self.failures % 3 == 2:
            proxies = options.playlist_proxies if options.adblock else []
            return Source("Streamlink", streamlink=True, proxy=proxies[self.count % len(proxies)] if proxies else "")
        second_at_start = why == "ads" and not self.engine.played and self.helpers % 2
        if options.adblock and options.proxies and not self.failures and not second_at_start:
            which = self.count % len(options.proxies)
            return Source(f"proxy {which + 1}", via=options.proxies[which])
        kinds = ("site", "popout", "embed")
        return Source("Twitch directly", player_type=kinds[self.count % len(kinds)] if why == "ads" else "site")

    def ads_begin(self) -> None:
        self.helpers, self.helper_at = 0, self.engine.now

    def _open(self, source: Source) -> None:
        self.count += 1
        if self.engine.pause is not None:
            self.helper_at = self.engine.now + HELPER_SECONDS * 2 ** self.helpers
            self.helpers += 1
        job = self.engine.start("session", source, limit=STREAMLINK_LIMIT if source.streamlink else SESSION_LIMIT,
                                done=lambda job: self._opened(source, job))
        self.opening.append((job, source))

    def _opened(self, source: Source, job: Job) -> None:
        now = self.engine.now
        self.opening = [entry for entry in self.opening if entry[0] is not job]
        session = job.result
        if isinstance(session, Session) and session.variants:
            self.offline, self.failures, self.refused = [], 0, 0
            # When its playlists do not load either, more sessions do not help: wait longer each time.
            self.open_at = now + min(2.0 ** self.useless, 15.0)
            self.useless += 1
            feed = Feed(source.label, session, now, via=source.via)
            if self.main is None:
                self.main = feed
            else:
                self.spares.append(feed)
        elif isinstance(job.error, Offline) and not (source.streamlink and self.refused):
            self.offline.append(now)
            self.open_at = now + 3.0
        else:
            self.failures += 1
            if isinstance(job.error, NotAvailable):
                self.refused, self.why_refused = self.refused + 1, reason(job.error)
            elif isinstance(job.error, Offline):
                self.refused += 1  # Streamlink has the same words for a refusal
            else:
                self.refused = 0
            self.open_at = now + min(0.5 * 2 ** min(self.failures, 5), 15.0)
            self.engine.log(f"a new session over {source.label} did not open ({reason(job.error)})")

    # --- playlists ---------------------------------------------------------------------------

    def _read_playlists(self) -> None:
        """The session in front all the time, the others only when it does not deliver."""
        engine = self.engine
        quality = engine.quality.wanted()
        if quality is None:
            return
        needed = engine.pause is not None or not self.delivers(self.main)
        for feed in self.feeds():
            if feed.ended or feed is not self.main and not needed:
                continue
            if feed.polls:
                stuck = feed.polls[0].started + HUNG_SECONDS
                if len(feed.polls) > 1 or engine.now < stuck:
                    engine.later(stuck if len(feed.polls) == 1 else None)
                    continue
            elif engine.now < feed.next_poll and (feed.answered is None or quality.name in feed.known):
                engine.later(feed.next_poll)
                continue
            self.read_playlist(feed, quality)

    def read_playlist(self, feed: Feed, quality: Variant) -> None:
        variant = play_quality.match(feed.session.variants, quality)
        # Twitch puts the ads in by the address that asks for the playlist, each time: a session opened over a proxy and
        # read directly had every ad (measured December 2026).
        feed.polls.append(self.engine.start("playlist", feed.session, variant, feed.via, limit=PLAYLIST_LIMIT,
                                            done=lambda job: self._playlist_loaded(feed, quality, job)))

    def _playlist_loaded(self, feed: Feed, quality: Variant, job: Job) -> None:
        engine, now = self.engine, self.engine.now
        feed.polls = [other for other in feed.polls if other is not job]
        if job.error is not None:
            feed.errors += 2 if job.gone else 1
            feed.next_poll = now + min(0.5 * feed.errors, 3.0)
            engine.quality.failed(quality)
            return
        if job.started < feed.asked:
            return  # an older request that was overtaken
        feed.asked, feed.answered, feed.errors = job.started, now, 0
        engine.quality.loads(quality)
        fresh = feed.take(quality.name, job.result, now, engine.live.dated)
        step = job.result.segments[-1].duration if job.result.segments else SEGMENT_SECONDS
        quiet = now - feed.fresh
        if fresh:
            feed.next_poll = now + max(1.0, 0.95 * step)
            segment = feed.known[quality.name][feed.newest]
            if segment.date is not None:
                self.dates.note(feed.seen[feed.newest], segment.date + segment.duration)
        elif feed.ahead:
            feed.next_poll = now + (AD_POLL_SECONDS if feed is self.main else AD_POLL_SPARE_SECONDS)
        else:
            feed.next_poll = now + (0.5 if quiet < 2 * step else 1.0 if quiet < 15.0 else 2.0)
        if feed is self.main and not feed.ahead and (
                now >= self.remember_at or engine.quality.pictures != self.remembered):
            self.remember(feed)

    def remember(self, feed: Feed, mbps: float | None = None) -> Job:
        """For the next stream of this channel: it starts faster, and without another ad."""
        self.remember_at = self.engine.now + REMEMBER_SECONDS
        self.remembered = dict(self.engine.quality.pictures)
        return self.engine.start("remember", feed.session, self.remembered, mbps, self.engine.recording.part, limit=5.0,
                                 done=lambda job: None)

    # --- what they list ---------------------------------------------------------------------------

    def suppliers(self) -> list[Feed]:
        """Sessions whose segments may be loaded, best first."""
        return [feed for feed in self.feeds() if feed.answered is not None
                and (feed is self.main or self.engine.now - feed.answered < 10.0)]

    def listed(self, after: int | None) -> list[int]:
        """Numbers of the content after `after`."""
        name = self.engine.quality.wanted().name
        numbers = {number for feed in self.suppliers() for number in feed.known.get(name, {})}
        return sorted(number for number in numbers if after is None or number > after)

    def first_number(self, edge: int | None) -> int | None:
        """Where a stream begins: `edge` segments before the newest one, after the ads. None = with the oldest."""
        name = self.engine.quality.wanted().name
        for feed in self.suppliers():
            if feed.after_ads is None:
                continue
            numbers = sorted(number for number in feed.known.get(name, {}) if number >= feed.after_ads)
            if numbers:
                return numbers[0] if edge is None else numbers[-edge:][0]
        return None

    def find(self, number: int, without: Feed | None = None) -> tuple[Feed, Segment, Variant] | None:
        """The segment with this number in the quality to load."""
        quality = self.engine.quality.wanted()
        for feed in self.suppliers():
            segment = feed.known.get(quality.name, {}).get(number)
            if segment is not None and feed is not without:
                return feed, segment, play_quality.match(feed.session.variants, quality)
        return None

    def durations(self) -> dict[int, float]:
        return {number: segment.duration for feed in self.suppliers() for table in feed.known.values()
                for number, segment in table.items()}
