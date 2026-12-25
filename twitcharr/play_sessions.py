"""The sessions at Twitch: open them, read their playlists, keep the one that delivers in front."""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from typing import TYPE_CHECKING

from . import play_quality
from .play_hls import Segment, Variant
from .play_http import HttpStatus, Progress
from .play_sources import NotAvailable, Offline, Session
from .play_state import JOIN, NEW_SECONDS, SEGMENT_SECONDS, EdgeClock, Feed, Job, Piece, Source, reason

if TYPE_CHECKING:
    from .play_engine import Engine

# Without an answer or without new segments for this long a second session is opened next to the first one.
ANSWER_SECONDS = 4.0
STALE_SECONDS = 7.0
# During a break nothing new comes for up to 8 s (recorded December 2026): after this long the session is dead.
AD_STALE_SECONDS = 20.0
# Playlists and segments come from different servers. When no segment loads for this long, a playlist that goes on is no
# help. A viewer who has no picture yet does not wait that long.
FAILING_SECONDS = 5.0
FAILING_AT_START_SECONDS = 1.5
# One that has brought nothing at all is asked for a single segment this often: a server that was out comes back.
PROBE_SECONDS = 2.0
SESSION_LIMIT = 8.0
OFFLINE_ANSWERS = 2  # so often Twitch has to say that the channel is not live
STREAMLINK_LIMIT = 16.0
PLAYLIST_LIMIT = 6.0
# A request without an answer for this long may be stuck: a second one starts over another connection.
HUNG_SECONDS = 2.5
REMEMBER_SECONDS = 120.0
# A session nobody asked for goes on without an ad of its own for 5 minutes, after 10 it may begin with one (measured
# December 2026).
SPARE_SECONDS = 300.0
MAX_SPARES = 3
# During an ad break another one of the own proxies is tried at once. When nothing else helps the next one follows after
# this time, then after twice as long and so on. The sessions without a proxy are up to `play_bridge`.
HELPER_SECONDS = 15.0
# How often a session is asked whether its ad is over: the one in front, the others.
AD_POLL_SECONDS = 1.5
AD_POLL_SPARE_SECONDS = 3.0
# One that was opened against an ad and has ads itself is asked when they should be over, but at least this often: Twitch
# may announce more of them than come.
AD_POLL_LONGEST_SECONDS = 10.0
# When sessions do not open, the next try follows after 1, 2, 4 seconds and so on, at most after this time. Shorter while
# somebody is watching.
OPEN_LONGEST_SECONDS = 15.0
OPEN_LONGEST_WATCHED_SECONDS = 5.0
# A break that does not end: something else is wrong, look for a new session.
LONG_BREAK_SECONDS = 180.0
# So many of the requests that brought nothing are kept: when the line is gone there are several each second.
LAST_IN_VAIN = 50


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
        # The requests in this quality that brought nothing since the last segment came: session, number of the segment
        # (None = a playlist), and when that was clear.
        self.vain: dict[Job, tuple[Feed, int | None, float]] = {}
        self.count = 0
        # How to open one, best first. The next way is taken when one fails. None = Streamlink does it.
        stream = engine.options.types.stream
        self.ways = [*stream[:2], None, *stream[2:]]
        self.offline: list[float] = []  # when Twitch said that the channel is not live
        self.remember_at = engine.now
        self.remembered: dict = {}  # picture formats
        self.dates = EdgeClock()  # date in the playlist -> clock
        self.past: list[Feed] = []  # sessions that still list the broadcast before the one that plays
        self.current_at = engine.now  # when one last listed something else

    def plan(self) -> None:
        now = self.engine.now
        self.spares = [feed for feed in self.spares if not feed.ended
                       and now - (feed.answered or feed.opened) < SPARE_SECONDS][-MAX_SPARES:]
        self.vain = dict(list(self.vain.items())[-LAST_IN_VAIN:])
        self._find_past()
        self._choose_main()
        self._open_if_needed()
        self._read_playlists()
        self._probe()

    def _find_past(self) -> None:
        """A new broadcast does not begin in all sessions at once. Next to its small numbers the large ones of the last one
        would look like what comes next."""
        feeds = [feed for feed in [*self.feeds(), *self.engine.bridge.feeds] if feed.dated is not None]
        self.past = [feed for feed in feeds if self.is_past(feed, *feed.dated)]
        if len(self.past) < len(feeds) or not feeds:
            self.current_at = self.engine.now
        elif self.engine.now - self.current_at >= STALE_SECONDS:
            self.past = []  # nothing else comes: the dates are wrong
        else:
            self.engine.later(self.current_at + STALE_SECONDS)

    def is_past(self, feed: Feed, number: int, date: float | None) -> bool:
        """This segment of `feed` is of a broadcast before the one that plays, or at first before the newest one listed."""
        last = self.engine.live.latest
        newest = [last] if last else [other.latest for other in [*self.feeds(), *self.engine.bridge.feeds] if other.latest]
        return date is not None and any(feed.is_past(number, date, other) for other in newest)

    @property
    def is_offline(self) -> bool:
        return len(self.offline) >= OFFLINE_ANSWERS

    # --- which session is in front ----------------------------------------------------

    def feeds(self) -> list[Feed]:
        return ([self.main] if self.main else []) + self.spares

    def trouble(self, feed: Feed) -> str:
        """Why a session does not deliver, "" = it does."""
        now = self.engine.now
        if feed.errors >= 2:
            return "its playlist does not load"
        answer, stale = self._patience(feed)
        answer += feed.opened if feed.answered is None else feed.answered
        stale += feed.fresh
        if now >= answer:
            return "its playlist does not answer"
        if now >= stale:
            return "its playlist has nothing new"
        self.engine.later(min(answer, stale))
        if not feed.ahead and self.fails(feed):
            return "its segments do not load"
        return ""

    def fails(self, feed: Feed) -> bool:
        """For some time now nothing has come of any of its segments. One missing segment is no reason, nor is a line on
        which they take long."""
        if feed.failing is None:
            return False
        patience = FAILING_AT_START_SECONDS
        if self.engine.played:  # a second one that Twitch refuses leaves no doubt
            patience = feed.step if len(feed.refused) > 1 else max(FAILING_SECONDS, 1.5 * feed.step + 2.0)
        moment = max(feed.failing, feed.served) + patience
        if self.engine.now < moment:
            self.engine.later(moment)
        return self.engine.now >= moment

    @staticmethod
    def _patience(feed: Feed) -> tuple[float, float]:
        """Longest time without an answer and without anything new. A channel with long segments is asked less often. A
        proxy may be slow: there it counts from the next request, which follows an answer after one segment."""
        answer = max(ANSWER_SECONDS, feed.step + 2.0) + (feed.step if feed.via and feed.answered is not None else 0.0)
        stale = AD_STALE_SECONDS if feed.ahead else STALE_SECONDS
        return answer, max(stale, 1.5 * feed.step + 3.0)

    def delivers(self, feed: Feed) -> bool:
        """It lists content, and no ad comes next."""
        return (feed.answered is not None and not feed.ahead and not feed.ended and feed not in self.past
                and not self.trouble(feed))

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
        if anew is not None and not self._old_content():
            if anew.kind is None:
                self.main = anew  # the next start goes on with it
            # Otherwise the one in front may list the old broadcast for some time to come, and its numbers would get mixed
            # up with the new ones.
            self.engine.restart(f"the channel has begun a new broadcast (segment {anew.newest} is newer than segment "
                                f"{self.engine.live.dated[0]})", same_session=anew.kind is None)
            return
        if main is None or self.delivers(main):
            return
        # Before the first picture the number only tells what was given up.
        played, trouble = self.engine.live.num if self.engine.played else None, self.trouble(main)
        better = [feed for feed in self.spares if self.delivers(feed)
                  and (played is None or (feed.newest or 0) > played)]
        if trouble and not main.ended and not self.any_delivers:
            # Dead, and the others have ads. One of them is no better to look at, but it lives to see their end, and with
            # it this is an ad break, with everything that helps against one.
            better = [feed for feed in self.spares if feed.ahead and feed.answered is not None and not self.trouble(feed)]
        if not better:
            return
        feed = better[0]
        name = feed.label if feed.label != main.label else "another session"
        self.engine.log(f"the stream continues with {name} ({main.label}: "
                        f"{trouble or ('an ad' if main.ahead else 'no answer yet')})")
        self.spares = [main if other is feed else other for other in self.spares]
        self.main, self.remember_at = feed, self.engine.now
        self.engine.live.go_on_with_another(main)
        if not self.engine.played and main.failing is not None and not main.works:
            self.engine.live.begin_again()
        names, others = ({variant.name for variant in other.session.variants} for other in (main, feed))
        if self.engine.quality.target is None and names != others:
            self.engine.quality.adapter = None  # perhaps another broadcast

    def _counts_anew(self, feed: Feed) -> bool:
        """A later date with a smaller live number: the old broadcast is over, and this is the next one."""
        last, newest = self.engine.live.dated, feed.newest
        segment = next((table[newest] for table in feed.known.values() if newest in table), None)
        if last is None or segment is None or segment.num is None or segment.date is None:
            return False
        later = segment.date - last[1]
        if feed.anew:  # not when what went out last has the new numbers already: then its date fits to them
            feed.anew = abs(later - (segment.num - last[0]) * feed.step) >= NEW_SECONDS
        return feed.anew or segment.num <= last[0] and later > NEW_SECONDS

    def _old_content(self) -> bool:
        """There is still something of the old broadcast to go out."""
        live = self.engine.live
        return self.engine.has_next() or any(
            number not in live.pieces or not live.lost(live.pieces[number]) for number in [*live.pieces, *self.listed(live.num)])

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
            self._open(self._source())
        job, source = self.opening[0]
        if len(self.opening) == 1 and source.via and all(feed.answered is None for feed in self.feeds()):
            # A proxy may be slow or dead: at the start the direct way begins next to it.
            engine.later(job.started + HUNG_SECONDS)
            if engine.now >= job.started + HUNG_SECONDS:
                self._open(Source("Twitch directly", *self.ways[0]))

    def _wanted(self) -> str:
        """Why another session is needed: "start", "trouble", "ads", or "" for not at all."""
        engine, main = self.engine, self.main
        if main is None:
            return "start"
        if main.ended:
            return ""
        if self.engine.detour.needs_another:
            return "trouble"
        if self.any_delivers:
            self.offline = []
            return ""
        if main.answered is None:
            return "start"
        if self.trouble(main):
            return "trouble"
        if not main.ahead:
            return ""
        pause, options = engine.pause, engine.options
        if pause is None:
            return ""
        helped = engine.recording.helps or engine.bridge.enough
        others = options.adblock and options.proxies and not (self.helpers and helped)
        if not others and engine.now - pause.began <= LONG_BREAK_SECONDS:
            return ""
        if engine.now < self.helper_at:
            engine.later(self.helper_at)
            return ""
        return "ads"

    def _source(self) -> Source:
        options = self.engine.options
        way = self.ways[self.failures % len(self.ways)]
        if way is None:
            proxies = options.playlist_proxies if options.adblock else []
            return Source("Streamlink", streamlink=True, proxy=proxies[self.count % len(proxies)] if proxies else "")
        in_vain = self.engine.pause is None and self.useless >= len(options.proxies)
        if options.adblock and options.proxies and not self.failures and not in_vain:
            which = self.count % len(options.proxies)
            return Source(f"proxy {which + 1}", *way, via=options.proxies[which])
        return Source("Twitch directly", *way)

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
            # When its playlists or segments do not load either, more sessions do not help: wait longer each time.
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
            self.open_at = now + min(0.5 * 2 ** min(self.failures, 5), OPEN_LONGEST_WATCHED_SECONDS
                                     if self.engine.played else OPEN_LONGEST_SECONDS)
            self.engine.log(f"a new session over {source.label} did not open ({reason(job.error)})")

    # --- playlists ---------------------------------------------------------------------------

    def _read_playlists(self) -> None:
        """The session in front all the time, the others only when it does not deliver, or when something did not load."""
        engine = self.engine
        quality = engine.quality.wanted()
        if quality is None:
            return
        needed = engine.pause is not None or bool(self.vain) or not self.delivers(self.main)
        for feed in self.feeds():
            if not feed.ended and (feed is self.main or needed):
                self.ask(feed, quality)

    def ask(self, feed: Feed, quality: Variant) -> None:
        """Read its playlist if it is time to."""
        engine, moment = self.engine, feed.next_poll
        if len(feed.polls) > 1:
            return
        if feed.polls:
            moment = max(moment, feed.polls[0].started + HUNG_SECONDS)
        elif quality.name != feed.read and feed.answered is not None and feed.errors <= 2:
            moment = engine.now  # the playlist of a newly chosen quality
        if engine.now < moment:
            engine.later(moment)
        else:
            self.read_playlist(feed, quality)

    def read_playlist(self, feed: Feed, quality: Variant) -> None:
        variant = play_quality.match(feed.session.variants, quality)
        if feed.polls:
            feed.reroute(feed.via)  # the first request is stuck
            if not feed.via and feed.polls[0].args[1] is variant:  # it is not the proxy that does not answer
                self.vain[feed.polls[0]] = feed, None, self.engine.now
        elif feed.answered is None and not feed.errors:
            feed.opened = feed.fresh = self.engine.now  # one that was not needed until now is not late
        # Twitch puts the ads in by the address that asks for the playlist, each time: a session opened over a proxy and
        # read directly had every ad (measured December 2026).
        via = feed.via
        feed.polls.append(self.engine.start("playlist", feed.session, variant, via, limit=PLAYLIST_LIMIT,
                                            done=lambda job: self._playlist_loaded(feed, quality, via, job)))

    def _playlist_loaded(self, feed: Feed, quality: Variant, via: str, job: Job) -> None:
        engine, now = self.engine, self.engine.now
        feed.polls = [other for other in feed.polls if other is not job]
        if job.started < feed.asked:
            return  # an older request that was overtaken
        if job.error is not None:
            feed.reroute(via)
            feed.gone += job.gone
            feed.errors += 2 if job.gone else 1
            feed.next_poll = now + min(0.5 * feed.errors, 3.0)
            if quality is engine.quality.wanted() and (not via or isinstance(job.error, HttpStatus | ValueError)):
                self.vain[job] = feed, None, now
            return
        feed.asked, feed.answered, feed.errors, feed.gone = job.started, now, 0, 0
        if quality is engine.quality.wanted():
            self.vain = {other: owner for other, owner in self.vain.items() if other.kind != job.kind}
        for stuck in [other for other in feed.polls if other.started < job.started]:
            feed.polls.remove(stuck)
            engine.cancel(stuck)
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
            feed.next_poll = now + max(1.0, 0.95 * step)
            if segment.date is not None and feed.kind is None:  # those of two sessions differ by about a second
                self.dates.note(feed.seen[feed.newest], segment.date + segment.duration)
        elif feed.ahead and feed.watch.room <= JOIN:  # otherwise content comes first
            feed.next_poll = now + (AD_POLL_SECONDS if feed is self.main else AD_POLL_SPARE_SECONDS)
            if feed.kind is not None:  # its ads may be over before those of the first session
                feed.next_poll = max(feed.next_poll, now + min(feed.watch.left(), AD_POLL_LONGEST_SECONDS))
        else:
            feed.next_poll = now + (0.5 if quiet < 2 * step else 1.0 if quiet < 15.0 else 2.0)
        if feed is self.main and feed.works and not feed.ahead and not feed.ended and (
                now >= self.remember_at or engine.quality.formats != self.remembered):
            self.remember(feed)

    def remember(self, feed: Feed, mbps: float | None = None, same_session: bool = True) -> Job:
        """For the next stream of this channel: it starts faster, and without another ad."""
        self.remember_at = self.engine.now + REMEMBER_SECONDS
        self.remembered = dict(self.engine.quality.formats)
        session = feed.session if same_session else replace(feed.session, variants=[])  # there is nothing to play in it
        return self.engine.start("remember", session, self.remembered, mbps, self.engine.recording.delay, limit=5.0,
                                 done=lambda job: None)

    # --- their segments ---------------------------------------------------------------------------

    def segment_loaded(self, feed: Feed, plays: bool = True) -> None:
        """One of its segments has loaded. `plays` = in the quality that plays."""
        feed.failing, feed.served, self.useless = None, self.engine.now, 0
        if plays:
            self.vain = {}
        if not feed.works:
            feed.works = True
            if feed is self.main and not feed.ahead and not feed.ended:
                self.remember(feed)

    def segment_failed(self, piece: Piece, served: bool = False) -> None:
        """`served` = the server has sent it, so the session is not to blame. When all of it came and is no use, the quality
        may be."""
        feed, job = piece.feed, piece.job
        if not served:
            if feed.failing is None:
                feed.failing, feed.refused = job.started, set()
            if isinstance(job.error, HttpStatus):
                feed.refused.add(piece.segment.url)
        if self.engine.quality.plays(piece) and not (served and job.error is not None):
            self.vain[job] = feed, piece.num, self.engine.now

    @property
    def failed(self) -> dict[Job, tuple[Feed, int | None, float]]:
        """Those of `vain` that may be the fault of the quality. As long as one session gets its playlist, the playlists that
        do not load are not."""
        if not self.vain:
            return {}
        name = self.engine.quality.wanted().name
        lists = any(feed.read == name and feed.answered is not None and not self.trouble(feed)
                    for feed in [*self.feeds(), *self.engine.bridge.feeds])
        return {job: entry for job, entry in self.vain.items() if job.kind != "playlist" or not lists}

    def answer_due(self, failed: Collection[Feed], by: float) -> float:
        """Until then one of the other sessions may have it, of those that were asked by this moment."""
        asked = [(feed, feed.polls[0]) for feed in [*self.feeds(), *self.engine.bridge.feeds] if feed.polls]
        asked += [(piece.feed, piece.job) for piece in self.engine.downloads.active if piece.feed is not None and not piece.extra]
        return max((job.started + HUNG_SECONDS for feed, job in asked if feed not in failed and job.started <= by), default=0.0)

    def hurry(self) -> None:
        """What failed last is tried once more at once."""
        for feed in [*self.feeds(), *self.engine.bridge.feeds]:
            feed.probe_at = self.engine.now
            if feed.errors:
                feed.next_poll = self.engine.now
        for piece in self.engine.live.pieces.values():
            piece.again = 0.0
        self.engine.again()

    def ask_again(self) -> None:
        """For another quality: what went wrong before says nothing about that."""
        for feed in [*self.feeds(), *self.engine.bridge.feeds]:
            for job in feed.polls:
                self.engine.cancel(job)
            feed.polls, feed.errors, feed.gone, feed.failing, feed.next_poll = [], 0, 0, None, self.engine.now
        self.open_at = max(self.open_at, self.engine.now + HUNG_SECONDS)

    def _probe(self) -> None:
        """Nothing is loaded from a session that has brought nothing so far (suppliers), and nobody waits for what it
        lists. It may have been the server, and that comes back: now and then a single segment is tried."""
        engine = self.engine
        if not engine.quality.chosen:
            return
        name = engine.quality.wanted().name
        for feed in [*self.feeds(), *engine.bridge.feeds]:
            if (feed is self.main or feed.works or feed.probe is not None or feed.answered is None or feed.after_ads is None
                    or engine.now - feed.answered >= 10.0 or not self.fails(feed)):
                continue
            numbers = [number for number in feed.known.get(name, {}) if number >= feed.after_ads]
            if not numbers:
                continue
            if engine.now < feed.probe_at:
                engine.later(feed.probe_at)
                continue
            number = max(numbers)
            feed.probe = engine.start("segment", feed.known[name][number], limit=HUNG_SECONDS, progress=Progress(),
                                      done=lambda job, feed=feed, number=number: self._probed(feed, name, number, job))

    def _probed(self, feed: Feed, name: str, number: int, job: Job) -> None:
        engine = self.engine
        feed.probe, feed.probe_at = None, engine.now + PROBE_SECONDS
        if job.error is None:
            self.segment_loaded(feed)
        elif name == engine.quality.wanted().name and not self.listed(engine.live.num) and engine.recording.at is None:
            self.vain[job] = feed, number, engine.now  # only such sessions list what comes next: it may be the quality

    # --- what they list ---------------------------------------------------------------------------

    def suppliers(self) -> list[Feed]:
        """Sessions whose segments may be loaded, best first."""
        feeds = [feed for feed in [*self.feeds(), *self.engine.bridge.feeds] if feed.answered is not None and (
            feed is self.main or self.engine.now - feed.answered < 10.0 and (feed.works or not self.fails(feed)))
            and feed not in self.past]
        return sorted(feeds, key=lambda feed: feed.failing is not None)

    def listed(self, after: int | None) -> list[int]:
        """Numbers of the content after `after`. Right after a change of the quality its playlist is not there yet: until
        then what the sessions list in the others counts as well."""
        quality = self.engine.quality
        name, numbers = quality.wanted().name, set()
        for feed in self.suppliers():
            known = feed.known.get(name, {})
            numbers.update(known)
            if quality.changing:
                newest = max(known, default=-1)
                numbers.update(number for table in feed.known.values() for number in table if number > newest)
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

    def segments(self) -> dict[int, Segment]:
        """Every segment of the content that a session lists or has listed lately, by its number."""
        return {number: segment for feed in self.suppliers() for table in feed.known.values()
                for number, segment in table.items()}

    def durations(self) -> dict[int, float]:
        return {number: segment.duration for number, segment in self.segments().items()}
