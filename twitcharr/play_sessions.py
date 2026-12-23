"""The sessions at Twitch: open them, read their playlists, keep the one that delivers in front."""
from __future__ import annotations

from typing import TYPE_CHECKING

from . import play_quality
from .play_hls import Segment, Variant
from .play_sources import NotAvailable, Offline, Session
from .play_state import JOIN, SEGMENT_SECONDS, EdgeClock, Feed, Job, Source, reason

if TYPE_CHECKING:
    from .play_engine import Engine

# Without an answer or without new segments for this long a second session is opened next to the first one.
ANSWER_SECONDS = 4.0
STALE_SECONDS = 7.0
# During a break nothing new comes for up to 8 s (recorded December 2026): after this long the session is dead.
AD_STALE_SECONDS = 20.0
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
# A playlist over a public proxy takes about a second, and the segment one more.
BRIDGE_SECONDS = 4.0
# A break that does not end: something else is wrong, look for a new session.
LONG_BREAK_SECONDS = 180.0
# Live numbers start again with each broadcast. The dates of two sessions differ by about a second.
NEW_SECONDS = 10.0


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
        answer, stale = self._patience(feed)
        if now - (feed.opened if feed.answered is None else feed.answered) >= answer:
            return "its playlist does not answer"
        if now - feed.fresh >= stale:
            return "its playlist has nothing new"
        return ""

    def _patience(self, feed: Feed) -> tuple[float, float]:
        """Longest time without an answer and without anything new. A channel with long segments is asked less often."""
        stale = AD_STALE_SECONDS if feed.ahead else STALE_SECONDS
        return max(ANSWER_SECONDS, 2.0 + max(feed.step, self._interval(feed, feed.step))), max(
            stale, 1.5 * feed.step + 3.0)

    def _interval(self, feed: Feed, step: float) -> float:
        """From a new segment in its playlist to the next request, on a channel with segments of `step` seconds."""
        usual = max(1.0, 0.95 * step)
        # Over a public proxy every second segment is early enough, if there is time to load it.
        return max(usual, min(2 * usual, self.engine.hold - BRIDGE_SECONDS)) if feed.bridge else usual

    def delivers(self, feed: Feed) -> bool:
        """It lists content, and no ad comes next."""
        return feed.answered is not None and not feed.ahead and not feed.ended and not self.trouble(feed)

    @property
    def any_delivers(self) -> bool:
        return any(self.delivers(feed) for feed in self.feeds())

    @property
    def back(self) -> bool:
        """One of them lists content after the ads, not just their end."""
        return any(self.delivers(feed) and feed.after_ads is not None for feed in self.feeds())

    @property
    def trying(self) -> bool:
        """Another session is opened, or its first playlist loads: it may have no ad."""
        return bool(self.opening) or any(feed.answered is None for feed in self.feeds())

    @property
    def ahead(self) -> bool:
        """An ad runs or comes next in the session in front."""
        return self.main is not None and self.main.ahead

    @property
    def step(self) -> float:
        """Length of the segments of this channel: content is published this long after it has begun."""
        return self.main.step if self.main is not None else SEGMENT_SECONDS

    def _choose_main(self) -> None:
        main = self.main
        anew = next((feed for feed in [*self.feeds(), *self.engine.bridge.feeds]
                     if self.delivers(feed) and self._counts_anew(feed)), None)
        if anew is not None:
            if not anew.bridge:
                self.main = anew  # the next start goes on with it
            self.engine.restart("the channel has begun a new broadcast")
            return
        if main is None or self.delivers(main):
            return
        played = self.engine.live.num
        # Dead in the middle of a break: another one is no better as long as the ads run, but it lives to see their end.
        dead = main.ahead and self.trouble(main)
        for feed in self.spares:
            if self.delivers(feed) and (played is None or (feed.newest or 0) > played) or (
                    dead and feed.ahead and feed.answered is not None and not self.trouble(feed)):
                why = dead or ("an ad" if main.ahead else self.trouble(main) or "no answer yet")
                name = feed.label if feed.label != main.label else "another session"
                self.engine.log(f"the stream continues with {name} ({main.label}: {why})")
                self.spares = [main if other is feed else other for other in self.spares]
                self.main = feed
                if self.engine.quality.target is None:
                    self.engine.quality.adapter = None  # perhaps another broadcast, with other qualities
                return

    def _counts_anew(self, feed: Feed) -> bool:
        """A later date with a smaller live number: the old broadcast is over, and this is the next one."""
        last, newest = self.engine.live.dated, feed.newest
        segment = next((table[newest] for table in feed.known.values() if newest in table), None)
        return (last is not None and segment is not None and segment.num is not None and segment.date is not None
                and segment.num <= last[0] and segment.date > last[1] + NEW_SECONDS)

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
            self.useless, self.offline = 0, []
            return ""
        if main.answered is None:
            return "start"
        if self.trouble(main):
            return "trouble"
        answer, stale = self._patience(main)
        engine.later(min(main.answered + answer, main.fresh + stale))
        if not main.ahead:
            return ""
        # Every direct session gets the same mid-roll, and a new one starts with an ad of its own: only a proxy helps,
        # or a second try when a stream begins with an ad.
        pause = engine.pause
        useful = pause is not None and (
            engine.options.adblock and bool(engine.options.proxies)
            or pause.first and engine.recording.state == "none" and engine.bridge.feed is None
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
            if not feed.ended and (feed is self.main or needed):
                self.ask(feed, quality)

    def ask(self, feed: Feed, quality: Variant) -> None:
        """Read its playlist if it is time to."""
        engine = self.engine
        if feed.polls:
            stuck = feed.polls[0].started + HUNG_SECONDS
            if len(feed.polls) > 1 or engine.now < stuck:
                engine.later(stuck if len(feed.polls) == 1 else None)
                return
        elif engine.now < feed.next_poll and (quality.name == feed.read or feed.answered is None or feed.errors > 2):
            engine.later(feed.next_poll)  # but the playlist of a newly chosen quality is read at once
            return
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
            if not feed.bridge:
                engine.quality.failed(quality)
            return
        if job.started < feed.asked:
            return  # an older request that was overtaken
        feed.asked, feed.answered, feed.errors = job.started, now, 0
        engine.quality.loads(quality)
        fresh = feed.take(quality.name, job.result, now, engine.live.dated)
        if feed.ended and feed is self.main and feed.session is engine.options.known.session and not engine.played \
                and engine.live.num is None:
            self.main, self.open_at = None, now  # of a broadcast that is over: perhaps the next one has begun
            engine.quality.adapter = None
            return
        step = job.result.segments[-1].duration if job.result.segments else SEGMENT_SECONDS
        quiet = now - feed.fresh
        # None = this quality is listed a little later than the one before.
        segment = feed.known[quality.name].get(feed.newest) if fresh else None
        if segment is not None:
            feed.next_poll = (job.started if feed.bridge else now) + self._interval(feed, step)
            if segment.date is not None and not feed.bridge:
                self.dates.note(feed.seen[feed.newest], segment.date + segment.duration)
        elif feed.ahead and feed.watch.room <= JOIN:  # otherwise content comes first
            feed.next_poll = now + (AD_POLL_SECONDS if feed is self.main else AD_POLL_SPARE_SECONDS)
        else:
            feed.next_poll = now + (0.5 if quiet < 2 * step else 1.0 if quiet < 15.0 else 2.0)
        if feed is self.main and not feed.ahead and not feed.ended and (
                now >= self.remember_at or engine.quality.pictures != self.remembered):
            self.remember(feed)

    def remember(self, feed: Feed, mbps: float | None = None) -> Job:
        """For the next stream of this channel: it starts faster, and without another ad."""
        self.remember_at = self.engine.now + REMEMBER_SECONDS
        self.remembered = dict(self.engine.quality.pictures)
        return self.engine.start("remember", feed.session, self.remembered, mbps, self.engine.recording.delay, limit=5.0,
                                 done=lambda job: None)

    # --- what they list ---------------------------------------------------------------------------

    def suppliers(self) -> list[Feed]:
        """Sessions whose segments may be loaded, best first."""
        return [feed for feed in [*self.feeds(), *self.engine.bridge.feeds] if feed.answered is not None
                and (feed is self.main or self.engine.now - feed.answered < 10.0)]

    def listed(self, after: int | None) -> list[int]:
        """Numbers of the content after `after`."""
        name = self.engine.quality.wanted().name
        numbers = {number for feed in self.suppliers() for number in feed.known.get(name, {})}
        return sorted(number for number in numbers if after is None or number > after)

    def first_number(self, behind: float | None) -> int | None:
        """Where a stream begins: `behind` seconds before the end, but after the ads. None = with the oldest."""
        name = self.engine.quality.wanted().name
        for feed in self.suppliers():
            if feed.after_ads is None:
                continue
            known = feed.known.get(name, {})
            seconds = 0.0
            numbers = sorted((number for number in known if number >= feed.after_ads), reverse=True)
            for number in numbers:
                seconds += known[number].duration
                if number == numbers[-1] or behind is not None and seconds > behind - JOIN:
                    return number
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
