"""What goes out, and when: the heart of the player.

One thread owns all state and never blocks. Everything slow (network, ffmpeg, files) is a job in a `World`; the loop
sleeps until a job is done or the next moment has come. The tests replace the world with a simulated Twitch in virtual
time.

- Content has a position in the time stamps of the source. `pos` is the end of what went out last. Whatever continues
  there goes out next, from whichever session, quality or recording: nothing is shown twice, and a change of the source
  cannot be seen.
- A segment goes out `hold` seconds after Twitch published it. That is the time to load it, and Twitch announces an ad
  break about that much earlier, so there is something else at hand when it starts.
- The "Ad break" card appears when an ad is the reason that nothing continues and the viewers would run dry
  (`Reserve`), not before.

The parts: `play_sessions` (sessions and playlists), `play_live` (live segments), `play_bridge` (more sessions during an
ad break), `play_recording` (the same content without ads, a little later), `play_format` (quality and picture format),
`play_upgrade` (the way back to the best quality), `play_detour` (another one for what does not load), `play_card` (the
card).
"""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from .play_bridge import STANDBY, Bridge
from .play_card import Card
from .play_detour import Detour
from .play_format import Quality
from .play_http import Progress
from .play_live import Downloads, Live
from .play_quality import MARGIN, Cpu
from .play_recording import Recording
from .play_sessions import Sessions
from .play_state import (
    JOIN,
    SEGMENT_SECONDS,
    Choice,
    EdgeClock,
    Feed,
    Job,
    Known,
    Pause,
    Piece,
    Reserve,
)
from .play_ts import TsInfo
from .play_upgrade import Upgrade
from .player_types import PlayerTypes

OFFLINE_SECONDS = 6.0
# Not for this country, only for subscribers: after so many refusals in a row there is nothing to wait for.
REFUSED_ANSWERS = 4
GIVE_UP_START_SECONDS = 90.0
GIVE_UP_SECONDS = 300.0
# New content for so long, and none of it follows what went out: a new stream begins with the newest.
STUCK_SECONDS = 10.0
# An ad marker may vanish for a moment: a break is over when none was there for this long.
QUIET_SECONDS = 3.0
# Time stamps further apart than this belong to different starts of the encoder.
AXIS_SECONDS = 60.0
# A segment is listed and loaded this long after Twitch published it, if nothing is wrong.
LOADED_SECONDS = 1.5


class World(Protocol):
    """Everything outside the engine. `start` returns at once; a job past its limit ends with a TimeoutError.

    Kinds of jobs and their results:
    session(source) -> Session · playlist(session, variant, via) -> Playlist · segment(segment) -> (data, TsInfo)
    head(segment) -> TsInfo · archive() -> Archive · index(archive, variant) -> Playlist
    scale(data, info, target, mbps, half_rate) -> (data, TsInfo) · describe(data, info, target) -> (data, TsInfo)
    still(data, info, target) -> background · card(target, name, seconds, remaining, total, background) -> (data, TsInfo)
    measure() -> Mbit/s · share(variant, slow, can_up) -> (others, capacity)
    remember(session, pictures, mbps, delay) -> None
    """

    def now(self) -> float: ...
    def start(self, kind: str, *args, limit: float, progress: Progress | None = None) -> Job: ...
    def cancel(self, job: Job) -> None: ...
    def wait(self, seconds: float) -> None: ...
    def write(self, data: object, info: TsInfo, start: float | None, end: float | None, over: float) -> None: ...
    def log(self, text: str) -> None: ...


@dataclass
class Options:
    login: str
    name: str = ""  # on the card
    chain: str = "best"  # quality setting, its first entry is the upper limit
    auto: bool = False  # start with what the measured bandwidth carries
    margin: float = MARGIN
    usual_mbps: float | None = None  # what the line usually carries
    edge: int = 10  # a new stream starts this many segments of the usual length before the newest one
    adblock: bool = True
    proxies: list[str] = field(default_factory=list)  # HTTP proxies
    public_proxies: list[str] = field(default_factory=list)  # HTTP proxies of others, only for ad breaks
    playlist_proxies: list[str] = field(default_factory=list)  # only for Streamlink
    behind: float = 6.0  # Dispatcharr lets a new viewer start this far behind the newest data (a setting there)
    types: PlayerTypes = field(default_factory=PlayerTypes)
    known: Known = field(default_factory=Known)
    cpu: Cpu = field(default_factory=Cpu)
    pid: int = 0


class Engine:
    # A segment goes out this long after Twitch published it. Four seconds would do for loading and for the notice
    # Twitch gives of an ad; eight let the recording arrive in time as well (its parts are 10 s long). The first viewer
    # does not feel it: a stream starts 20 s behind live anyway, this only moves reserve from his buffer to here.
    HOLD = 8.0
    # The recordings of some channels take longer, mostly because their parts are 12 s long: so much more at most.
    MAX_DELAY_HOLD = 4.0
    # For a stream that had to wait for the end of an ad with nothing to show, unless there is older content by then.
    SHORT_HOLD = 4.0
    # What a late recording costs once is kept as distance to live, so the next ad break needs no card.
    MAX_EXTRA_HOLD = 12.0
    # So much longer when the part of the recording that is missing loads already.
    ARRIVING_SECONDS = 4.0
    # After an interruption older content is skipped: nobody wants to be further behind live than this.
    MAX_LATE = 12.0

    def __init__(self, world: World, options: Options) -> None:
        self.world = world
        self.options = options
        self.log = world.log
        self.now = self.began = world.now()
        self.code: int | None = None
        self.wake = math.inf
        self.jobs: list[tuple[Job, Callable[[Job], None]]] = []
        # output
        self.pos: float | None = None
        self.clock = EdgeClock()  # time stamps -> clock
        # A stream that is meant to start close to live has less time in hand.
        longer = min(max(0.0, options.known.delay), self.MAX_DELAY_HOLD)
        self.usual_hold = min(self.HOLD + longer, max(1, options.edge - 1) * SEGMENT_SECONDS)
        self.hold = self.usual_hold
        self.need = self.usual_hold  # what the recording of this channel needs to be in time
        self.reserve = Reserve(options.behind)
        self.played = False
        self.last_content = self.now
        self.latest: Piece | None = None
        self.pause: Pause | None = None
        self.idle: float | None = None  # since when a session delivers, and nothing of it is at hand
        # parts
        self.downloads = Downloads(self)
        self.sessions = Sessions(self)
        self.bridge = Bridge(self)
        self.quality = Quality(self)
        self.live = Live(self)
        self.upgrade = Upgrade(self)
        self.detour = Detour(self)
        self.recording = Recording(self)
        self.card = Card(self)

    # --- the loop --------------------------------------------------------------------------------

    def run(self) -> int:
        """Play until the broadcast ends. 0 = it ended, 1 = nothing could be played."""
        self.quality.begin()
        known, proxies = self.options.known, self.options.proxies if self.options.adblock else []
        if known.session is not None and (known.proxied or not proxies):
            # The session of a few minutes ago still works, and it has its first ad behind it. With an own proxy that
            # only goes for one opened over it: the others get the ads of this address.
            self.sessions.main = Feed("the session of the last stream", known.session, self.now,
                                      via=proxies[0] if proxies else "")
            self.sessions.open_at = self.now + 0.5
        while self.code is None:
            self.now = self.world.now()
            self.wake = math.inf
            self._harvest()
            self.sessions.plan()
            self.quality.plan()
            self.live.plan()
            self.detour.plan()  # now that everything is on its way that a session has
            self.upgrade.plan()
            self._watch_ads()
            self.bridge.plan()
            self.recording.plan()
            self.quality.convert()
            self._write()
            self._check_end()
            if self.code is None:
                self.card.plan()
                self.world.wait(max(0.0, self.wake - self.world.now()))
        for job, _ in self.jobs:
            self.world.cancel(job)
        return self.code

    def start(self, kind: str, *args, limit: float, done: Callable[[Job], None],
              progress: Progress | None = None) -> Job:
        job = self.world.start(kind, *args, limit=limit, progress=progress)
        self.jobs.append((job, done))
        return job

    def cancel(self, job: Job) -> None:
        self.jobs = [entry for entry in self.jobs if entry[0] is not job]
        self.world.cancel(job)

    def later(self, moment: float | None) -> None:
        """Look again at this moment. A little later than now at the earliest, so that rounding never spins the loop."""
        if moment is not None:
            self.wake = min(self.wake, max(moment, self.now + 0.01))

    def again(self) -> None:
        """Look again at once: something has changed that parts which had their turn should know."""
        self.wake = self.now

    def _harvest(self) -> None:
        # Look once at each: it may end in another thread at any moment.
        finished = [entry for entry in self.jobs if entry[0].finished is not None]
        for entry in sorted(finished, key=lambda entry: entry[0].finished):
            if entry in self.jobs:  # the one before may have cancelled it
                self.jobs.remove(entry)
                job, done = entry
                done(job)

    # --- when ----------------------------------------------------------------------------------------

    @property
    def distance(self) -> float:
        """Content goes out this long after Twitch published it. After a card the stream takes the distance that the
        recording of this channel needs."""
        return self.need if self.card.running else self.hold

    def release_at(self, end: float) -> float:
        """When content that ends at this time stamp goes out."""
        return end + (self.clock.lag or 0.0) + self.distance

    def due_at(self, stamp: float) -> float:
        """When the content from this time stamp on goes out in a stream without any delay."""
        return stamp + self.sessions.step + (self.clock.lag or 0.0) + self.usual_hold

    def too_late(self) -> float:
        """Seconds of content to skip after an interruption."""
        if self.pos is None or self.clock.lag is None or not self.card.running and self.now < self.reserve.dry:
            return 0.0
        return max(0.0, self.now - self.due_at(self.pos) - self.MAX_LATE)

    # --- output ---------------------------------------------------------------------------------------

    def _next(self) -> Choice | None:
        """What goes out next. None = nothing is there, or waiting is better."""
        live = self.live.next_piece()
        if live is None or not live.ready:
            return self.recording.choice(live)
        if self.pos is None:
            if self.pause is not None and not self.recording.helps:
                self.hold = self.need = min(self.usual_hold, max(self.SHORT_HOLD, self.now - live.seen))
            self.clock.note(live.seen, live.start(None) + live.length)
        entry = self.live.entry(live)
        if entry is None:
            choice = self.recording.choice(live)
            if choice is not None:
                return choice
            if self.recording.helps:
                # The card covers the time until the recording has caught up, as long as that is not hopeless.
                patience = self.due_at(self.pos) + self.MAX_EXTRA_HOLD
                if not self.card.running:
                    patience = max(patience, self.reserve.dry)
                if self.recording.arriving:
                    patience += self.ARRIVING_SECONDS
                if self.now < patience:
                    self.later(patience)
                    return None
            entry = 0.0
        return Choice(live, entry, live.length, self.live.published(live) + self.distance)

    def goes_on_at(self) -> float | None:
        """When something real goes out next. None = nothing is at hand."""
        choice = self._next()
        return None if choice is None else choice.at

    def goes_on_until(self, moment: float) -> bool:
        """Something real goes out before this moment."""
        at = self.goes_on_at()
        if at is None or at > moment:
            return False
        self.later(at)
        return True

    def has_next(self) -> bool:
        return self._next() is not None

    def early_lasts(self) -> bool:
        """What is at hand goes out before its time, and the viewers have enough until the segment after it is there.
        Otherwise they would see a little content, then the card, then the rest."""
        choice = self._next()
        if choice.piece.num is None or choice.piece.start(self.pos) + choice.begin - self.pos < JOIN:
            return True  # it goes on where the last piece ended
        coming = self.live.published(choice.piece) + self.sessions.step + LOADED_SECONDS
        return coming <= self.reserve.dry + choice.finish - choice.begin

    def put_early(self) -> None:
        """What is at hand goes out before its time, better than a card. The stream stays that much closer to live."""
        choice = self._next()
        self.hold = max(self.SHORT_HOLD, self.hold - max(0.0, choice.at - self.now))
        self._put(choice)
        self.again()

    def _write(self) -> None:
        while self.code is None:
            choice = self._next()
            if choice is None:
                return
            if choice.at <= self.now + 0.001:
                self._put(choice)
                continue
            self.later(choice.at)
            # An ad without a card has left the viewers less in hand, and one of the longest segments would now come too
            # late for them. During a break the card decides.
            if self.pause is not None or not self.played or choice.at < self.reserve.dry + 0.1:
                return
            if self.now < self.reserve.last_call:
                self.later(self.reserve.last_call)
                return
            self._put(choice, usual=False)

    def _put(self, choice: Choice, usual: bool = True) -> None:
        piece, info = choice.piece, choice.piece.info
        recorded = piece.num is None
        seconds = choice.finish - choice.begin
        before = self.pos
        start = piece.start(before)
        if recorded and before is not None and abs(start + choice.begin - before) > AXIS_SECONDS:
            self.clock.move(before - start - choice.begin)  # the encoder was started again
            self.live.new_axis(before - start - choice.begin)
        if self.card.running:
            # What the card made late stays late: the stream now has more in hand for the next ad.
            late = self.now - (self.due_at(start + choice.begin) if recorded else
                               self.live.published(piece) + choice.begin + self.usual_hold)
            self.hold = max(self.need, self.usual_hold + min(self.MAX_EXTRA_HOLD, late))
            self.card.stop()
        over = 0.0
        if recorded:
            over = min(max(0.0, self.release_at(start + choice.finish) - self.now), max(0.0, seconds - self.sessions.step))
        self.world.write(piece.data, info, info.start + choice.begin if choice.begin > 0.001 else None,
                         info.start + choice.finish if choice.finish < piece.length - 0.001 else None, over)
        self.reserve.step = self.sessions.step
        pause = self.pause
        # A stream that begins with an ad, but has another session at once, runs like any other.
        normal = pause is None or not self.played or pause.first and not recorded and not pause.card
        self.reserve.wrote(self.now, seconds, over, usual=usual and normal)
        if not self.played:
            self.played = True
            self.log(f"stream runs after {self.now - self.began:.1f} s with {piece.variant.name} from "
                     f"{'the recording' if recorded else piece.feed.label}")
        self.pos = start + choice.finish
        self.latest, self.last_content = piece, self.now
        if recorded:
            self.recording.wrote(choice)
            if self.live.recorded and abs(start + choice.begin - before) > JOIN:
                self.live.crossed = True  # its parts follow one another, their time stamps did not
            self.live.recorded += seconds
            self.live.source = None
            self.pause.recorded += seconds
        else:
            if self.pause is not None and before is not None and JOIN < start + choice.begin - before < AXIS_SECONDS:
                self.pause.missing += start + choice.begin - before
            if self.pause is not None and piece.feed.kind is not None and piece.num not in self.sessions.main.seen:
                self.pause.others[piece.feed.kind] += seconds
            self.live.wrote(piece, before)
            self.recording.reset()
            self._pause_passed(piece)

    # --- ads --------------------------------------------------------------------------------------------

    def _watch_ads(self) -> None:
        main = self.sessions.main
        if main is None and self.pause is not None:
            self.pause = None  # its session has ended with the broadcast
            self.card.clear()
        if main is None or not self.quality.chosen:
            return
        if self.pause is None:
            if not main.ahead:
                return
            self.pause = Pause(self.now, not self.played)
            self.sessions.ads_begin()
        length = main.watch.length()
        if length > self.pause.length + 1.0:
            self.pause.length = length
            self.log(f"Twitch {'shows' if self.pause.first else 'announces'} an ad of {length:.0f} s in this stream, "
                     "it is not shown")

    def _pause_passed(self, piece: Piece) -> None:
        """Live content goes out: the break is over when no ad is ahead any more, and no hole that it has left."""
        pause = self.pause
        if pause is None:
            return
        if self.sessions.ahead or not self.sessions.back or piece.feed.ahead or piece.feed.after_ads is None or (
                self.live.gap_ahead or self.live.borrowed):
            pause.quiet = None
            return
        pause.quiet = pause.quiet or self.now
        if self.now - pause.quiet < QUIET_SECONDS:
            return
        self.pause = None
        self.sessions.remember_at = self.now  # with what the recording has shown
        self.card.clear()
        proxied = pause.others[STANDBY]
        parts = [f"{seconds:.0f} s {name}" for seconds, name in
                 ((pause.others.total() - proxied, "from another session"), (proxied, "over a ttv.lol proxy"),
                  (pause.recorded, "from the recording"),
                  (pause.card, "of the card"), (0.0 if pause.card else pause.missing, "are missing")) if seconds >= 0.5]
        self.log(f"ad break over, the live stream goes on ({' and '.join(parts) or 'nothing is missing'})")

    # --- the end ---------------------------------------------------------------------------------------------

    def restart(self, why: str, mbps: float | None = None, same_session: bool = True) -> None:
        """Only a new stream helps. Dispatcharr starts it at once."""
        self.log(f"the stream starts again: {why}")
        if self.sessions.main is not None:
            self.sessions.remember(self.sessions.main, mbps, same_session)
        self.code = 0

    def _check_end(self) -> None:
        main = self.sessions.main
        # A session plays its ads to the end, also when the broadcast has ended: look at the one that the content comes
        # from as well.
        front = main if main is None or not main.ahead else self.live.source or main
        waiting = any(piece.state != "failed" for piece in self.live.pieces.values()) or self.has_next()
        if front is not None and (front.ended or main.ended) and not waiting:
            self.log("the broadcast is over, the stream ends")
            self.code = 0 if self.played else 1
        elif self.sessions.is_offline and not waiting and (
                front is None or self.sessions.trouble(front)):
            quiet_until = front.fresh + OFFLINE_SECONDS if front is not None and self.played else self.now
            if self.now >= quiet_until:
                self.log("the channel is offline, the stream ends")
                self.code = 0 if self.played else 1
            self.later(quiet_until)
        elif main is None and self.sessions.refused >= REFUSED_ANSWERS:
            self.log(f"Twitch does not give out this stream ({self.sessions.why_refused})")
            self.code = 1
        if not self.played or waiting or main is None or not self.sessions.delivers(main):
            self.idle = None
        elif self.idle is None:
            self.idle = self.now
        elif main.fresh - self.idle >= STUCK_SECONDS:
            self.restart("nothing that Twitch lists goes on where it stopped")
        limit = GIVE_UP_SECONDS if self.played or self.card.running else GIVE_UP_START_SECONDS
        self.later(self.last_content + limit)
        if self.now - self.last_content >= limit and self.code is None:
            self.log(f"no stream content for {limit:.0f} s, giving up")
            self.code = 0 if self.played else 1
