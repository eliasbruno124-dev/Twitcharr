"""The quality that is loaded, and the picture format that goes out.

The format never changes during a stream. It is that of the best quality the line usually carries; when a smaller one
has to stand in, its pictures are scaled up to it on the CPU. What only says less about its pictures than the stream does
is copied, and what is missing is written into it.

The one exception is a stream that begins with the card, and whose first content contradicts what the card says about its
pictures: on a channel that never played before, or that has changed when this machine is too slow to scale. The sound of
a card is a guess as well.
"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from fractions import Fraction
from typing import TYPE_CHECKING

from . import play_quality
from .play_hls import Variant
from .play_live import WATCH_SECONDS
from .play_quality import Adapter, Load, Step
from .play_state import JOIN, SENT, Feed, Job, Piece, reason
from .play_ts import Picture, TsInfo
from .play_video import Target

if TYPE_CHECKING:
    from .play_engine import Engine

MEASURE_LIMIT = 2.5
HEAD_LIMIT = 4.0
HEAD_TRIES = 2
LOOK_LIMIT = 2.5
LOOK_TRIES = 3
SHARE_SECONDS = 5.0
# Copying a segment takes 0.1 to 0.5 s, after this long it has failed. After so many failures in a row the others are scaled
# at once, and after a while one is copied again: the machine may only have been busy.
DESCRIBE_LIMIT = 2.0
DESCRIBE_TRIES = 3
DESCRIBE_AGAIN_SECONDS = 60.0
# A download without a first byte for this long is started again.
HUNG_SECONDS = 2.5
# How a download goes on is clear so long after its first second.
SURE_SECONDS = 2.0
# The playlist of another quality is there within this time.
CHANGE_SECONDS = 5.0
# A smaller quality that does not load is left out for this long, the next time for twice as long and so on.
BAD_SECONDS = 60.0
LONGEST_BAD_SECONDS = 240.0
# At the start a segment has to be there after this time.
START_SECONDS = 4.0
# Without any way to keep the format the stream starts again after this long without content.
STUCK_SECONDS = 10.0
# A stream begins with an ad and the channel never played before, so its format is not known. A card in a wrong format
# may end the playback in Emby, so the first content is waited for when it comes soon.
GUESS_SECONDS = 5.0
SOON_SECONDS = 10.0  # so little of the ad is left: ...
WAIT_SECONDS = 20.0  # ... then wait so long


def usual_picture(variant: Variant, variants: list[Variant]) -> Picture:
    """What Twitch's streams mostly say about their picture (right for 51 of 64 channels, December 2026).

    The broadcaster's own quality ("chunked") names everything, those that Twitch makes from it lack the aspect ratio.
    Channels without a "chunked" one come as fMP4, which names nothing.
    """
    size = variant.width, variant.height
    if not any(other.group == "chunked" for other in variants):
        return Picture(*size, (0, 1))
    return Picture(*size, (1, 1) if variant.group == "chunked" else (0, 1), "tv", "bt709", "bt709", "bt709")


class Quality:
    def __init__(self, engine: Engine) -> None:
        options = engine.options
        self.engine = engine
        self.cap = play_quality.cap_from_chain(options.chain)
        self.cpu = options.cpu
        self.adapter: Adapter | None = None
        self.target: Target | None = None
        self.guessed = False  # `target` is only what is usual: the first content sets the true one
        self.of_card: Picture | None = None  # before any content the card had this one
        self.codec = ""
        self.pictures = dict(options.known.pictures)
        self.before = self.pictures.pop(SENT, None)  # what the stream before this one has sent, if that ended just now
        self.undescribed = 0  # so many segments in a row could not be copied
        self.describe_at = 0.0  # when to try it again after too many of them
        self.mbps = options.known.mbps
        self.carried = 0.0  # what the line carried when the CPU was too slow for scaling
        self.measuring = False
        self.heading = False
        self.heads = 0  # how often the beginning of a segment was loaded
        self.looks = 0  # how often the playlist of the best quality was read in vain, while a smaller one plays
        self.look_at = 0.0  # when to read it again
        self.bad: dict[str, tuple[float, float]] = {}  # quality -> not again before, and how long that was
        self.keep = engine.usual_hold / 2  # of the time until a segment goes out so much has to be left when it is loaded
        self.sharing = False
        self.share_at = engine.now
        self.others: list[dict] = []
        self.capacity = 0.0

    def begin(self) -> None:
        if self.engine.options.auto and self.mbps is None:
            self.measuring = True
            self.engine.start("measure", limit=MEASURE_LIMIT, done=self._measured)

    def _measured(self, job: Job) -> None:
        self.measuring = False
        if job.error is None:
            self.mbps = job.result
        else:
            self.engine.log(f"the bandwidth for this stream could not be measured ({reason(job.error)})")

    @property
    def chosen(self) -> bool:
        return self.adapter is not None

    @property
    def top(self) -> Variant | None:
        """The quality that sets the format."""
        return self.adapter.ladder[0] if self.adapter else None

    @property
    def changing(self) -> bool:
        """The quality has just changed, and the viewers have enough in hand to wait for its playlist."""
        engine = self.engine
        return (engine.played and self.adapter is not None and self.adapter.changed > self.adapter.started
                and engine.now < min(self.adapter.changed + CHANGE_SECONDS, engine.reserve.dry - JOIN))

    def wanted(self) -> Variant | None:
        """The quality to load. Before it is chosen: the best one allowed, so its playlist is there already."""
        if self.adapter:
            return self.adapter.playing
        main = self.engine.sessions.main
        return play_quality.choose(main.session.variants, self.cap) if main else None

    def plan(self) -> None:
        if self.adapter is None and self.engine.sessions.main is not None and not self.measuring:
            self._choose()
        if self.adapter is None:
            return
        self.adapter.bad = {name for name, (until, _) in self.bad.items() if self.engine.now < until}
        if not self.fixed:
            self._find_format()
        self._watch_downloads()
        self._adapt()

    def _choose(self) -> None:
        options = self.engine.options
        variants = self.engine.sessions.main.session.variants
        best = play_quality.choose(variants, self.cap)
        if best is None:
            return
        top = playing = best
        now = self.mbps or (options.usual_mbps if options.auto else None)
        if now:
            usual = max(now, options.usual_mbps or 0.0) if options.auto else None
            top = play_quality.choose(variants, self.cap, usual, options.margin)
            playing = play_quality.choose(variants, self.cap, now, options.margin)
        ladder = play_quality.ladder(variants, top)
        # A stream that had to start again because the CPU is too slow for scaling has left `mbps`.
        if playing not in ladder or options.known.mbps or not self.cpu.usable(self.engine.now):
            ladder = play_quality.ladder(variants, playing)
        self.adapter = Adapter(ladder, playing, self.engine.now, options.pid)
        self.engine.sessions.vain = {}
        self.engine.again()  # its playlist is needed now

    # --- the format --------------------------------------------------------------------------------

    @property
    def fixed(self) -> bool:
        return self.target is not None and not self.guessed

    def _find_format(self) -> None:
        """The stream begins with a smaller quality or with an ad: the beginning of one segment of the best quality shows
        its picture."""
        engine, main, top = self.engine, self.engine.sessions.main, self.top
        if (self.adapter.playing is top and engine.pause is None or top.name in self.pictures
                or self.heading or self.heads >= HEAD_TRIES):
            return
        feed = main if main.newest is not None else engine.bridge.feed
        if feed is None or play_quality.match(feed.session.variants, top).name != top.name:
            return  # only ads are listed, or this session lacks the best quality: there is nothing to look at
        known = feed.known.get(top.name)
        if known:
            self.heading, self.heads = True, self.heads + 1
            engine.start("head", known[max(known)], limit=HEAD_LIMIT, done=lambda job: self._head_loaded(top, job))
        elif engine.now < self.look_at:
            engine.later(self.look_at)
        else:
            self.heading, self.look_at = True, engine.now + 1.0
            engine.start("playlist", feed.session, play_quality.match(feed.session.variants, top), feed.via, limit=LOOK_LIMIT,
                         done=lambda job: self._head_listed(feed, top, job))

    def _head_listed(self, feed: Feed, top: Variant, job: Job) -> None:
        self.heading = False
        if job.error is None:
            feed.learn(top.name, job.result, self.engine.live.dated)
            return
        self.looks += 1
        if self.looks >= LOOK_TRIES:
            self._settle_for_less(top)

    def _head_loaded(self, top: Variant, job: Job) -> None:
        self.heading = False
        if job.error is None and job.result.picture is not None:
            self.pictures[top.name] = job.result.picture
        else:
            self._settle_for_less(top)

    def _settle_for_less(self, top: Variant) -> None:
        """The picture of the best quality cannot be found out: the stream gets the format of the one that plays. Once cards
        have gone out in the usual format, that stays if this machine can scale what plays up to it."""
        if self.top is not top or self.fixed:
            return
        if self.engine.card.shown and self.cpu.usable(self.engine.now):
            self.heads = HEAD_TRIES  # nobody looks for it any more
            return
        self.adapter.ladder = self.adapter.ladder[self.adapter.ladder.index(self.adapter.playing):]
        if self.guessed:
            self.target, self.guessed = None, False
            self.engine.card.forget()

    def format_from(self, piece: Piece) -> bool:
        """Fix the format with the first piece. False = the picture of the best quality is not known yet."""
        top = self.top or piece.variant
        picture = piece.info.picture
        if piece.variant.name != top.name:
            picture = self.pictures.get(top.name)
        elif picture is not None:
            self.pictures[top.name] = picture
        if picture is None and (self.guessed or piece.variant.name != top.name):
            return self.guessed  # until a piece of the best quality shows the true one
        if self.guessed and (self.engine.played or self.engine.card.shown and picture.says_less(self.target.picture)):
            picture = self.target.picture  # that has gone out already, and what comes can be made to fit
        self._set_format(self._as_before(picture), top, piece.info)
        self.guessed = False
        return True

    def format_for_card(self) -> bool:
        """Before any content the format is only known from an earlier stream of the channel. After a while it is
        guessed: a card that is wrong in a detail is better than nothing until the ad is over."""
        engine = self.engine
        if self.target is None and self.top is not None:
            picture, main = self.pictures.get(self.top.name), engine.sessions.main
            wait = WAIT_SECONDS if main.watch.left() < SOON_SECONDS else GUESS_SECONDS
            if picture is None and engine.now < engine.pause.began + wait:
                engine.later(engine.pause.began + wait)
                return False
            self.guessed = picture is None
            picture = self._as_before(picture) or usual_picture(self.top, main.session.variants)
            self._set_format(picture, self.top, None)
        return self.target is not None

    def _as_before(self, picture: Picture | None) -> Picture | None:
        """Whoever watched the stream before this one gets this one right after it."""
        return self.before if picture and self.before and picture.says_less(self.before) else picture

    @property
    def formats(self) -> dict[str, Picture]:
        """What the next stream of this channel should know."""
        if self.target is None or self.target.picture is None or self.guessed and not self.engine.played:
            return self.pictures
        return {**self.pictures, SENT: self.target.picture}

    def _set_format(self, picture, variant: Variant, info: TsInfo | None) -> None:
        if self.target is not None and picture != self.target.picture:
            self.engine.card.forget()
            for piece in self._in_order():  # what was converted to the old format does not fit any more either
                piece.state = "loaded" if piece.state == "ready" else piece.state
            self.engine.again()
        fps = Fraction(round(variant.fps * 1000), 1000)
        if info is None:
            self.target, self.codec, self.of_card = Target(picture, fps, 48000, 2), "h264", picture
            return
        if variant.width == (info.picture.width if info.picture else 0) and info.fps:
            fps = info.fps
        self.target, self.codec = Target(picture, fps, info.audio_rate, info.channels), info.video_codec

    def _complete(self, info: TsInfo) -> None:
        """A stream may begin before its picture or its sound does."""
        if self.target.picture is None and info.picture is not None:
            self.target = replace(self.target, picture=info.picture, fps=info.fps or self.target.fps)
            self.codec = info.video_codec
        if not self.target.channels and info.channels:
            self.target = replace(self.target, audio_rate=info.audio_rate, channels=info.channels)

    def fits(self, info: TsInfo) -> bool:
        if self.target.picture is None or info.picture is None:
            return True
        return info.picture == self.target.picture and info.video_codec == self.codec

    def _describable(self, piece: Piece) -> bool:
        """It only says less about its pictures than the stream does. To write the rest into it takes next to no time."""
        if not piece.info.video_codec == self.codec == "h264" or not piece.info.picture.says_less(self.target.picture):
            return False
        if not self.cpu.usable(self.engine.now):
            return piece.uncopied < 2  # nothing else makes it fit
        return not piece.uncopied and (self.undescribed < DESCRIBE_TRIES or self.engine.now >= self.describe_at)

    def convert(self) -> None:
        """Loaded pieces become ready, usually at once. One with another picture is converted first."""
        engine = self.engine
        pieces = self._in_order()
        busy = any(piece.state == "scaling" for piece in pieces)
        for piece in pieces:
            # Two that arrive almost together: the one that goes out first is converted first.
            busy = busy or piece.state == "loading" and piece.nearly_there
            if piece.state != "loaded" or not self.fixed and not self.format_from(piece):
                continue
            self._complete(piece.info)
            if self.fits(piece.info):
                piece.state = "ready"
            elif self._describable(piece):
                if not busy:
                    busy = True
                    self._describe(piece)
            elif not self.cpu.usable(engine.now) and not self.cpu.was_usable(piece.job.started):
                if (not engine.played and self.target.picture in (self.of_card, self.before)
                        and piece.variant.name == (self.top or piece.variant).name):
                    self._set_format(piece.info.picture, piece.variant, piece.info)  # better than nothing at all
                    piece.state = "ready"
                    continue
                piece.state = "failed"
                if engine.now - engine.last_content > STUCK_SECONDS and engine.played:
                    self.target = None  # the next stream has the format of what comes
                    engine.restart("the picture has another format and this machine is too slow to convert it",
                                   mbps=self.adapter.rate() or self.carried or None)
                    return
            elif self.cpu.broken:  # load it again, in the quality that plays now
                (engine.live if piece.num is not None else engine.recording).drop(piece)
                engine.again()
            elif not busy:  # what was asked for before scaling was given up as too slow is still converted
                busy = True
                self._scale(piece)

    def _in_order(self) -> list[Piece]:
        """The pieces at hand as they go out: what is left from before an ad, the recording, the content after it."""
        live, recording = self.engine.live, self.engine.recording
        numbers, parts = sorted(live.pieces), recording.parts.values()
        # While the output comes from the recording, its next part goes out first. At the start of a stream only once one of
        # them is converted: that takes several times as long as a live segment.
        joined = 0 if recording.at is not None and (
            self.engine.played or any(part.state in ("scaling", "ready") for part in parts)) else sum(
            number == (live.num or 0) + place for place, number in enumerate(numbers, 1))
        return [*(live.pieces[number] for number in numbers[:joined]), *parts,
                *(live.pieces[number] for number in numbers[joined:])]

    def _describe(self, piece: Piece) -> None:
        piece.state = "scaling"
        piece.job = self.engine.start("describe", piece.data, piece.info, self.target, limit=DESCRIBE_LIMIT,
                                      done=lambda job: self._described(piece, job))

    def _described(self, piece: Piece, job: Job) -> None:
        if job.result:
            self.undescribed = 0
        else:
            piece.uncopied += 1
            self.undescribed, self.describe_at = self.undescribed + 1, self.engine.now + DESCRIBE_AGAIN_SECONDS
            if self.undescribed == DESCRIBE_TRIES:
                self.engine.log(f"stream: segments cannot be copied into the format that has gone out ({reason(job.error)})")
        self._converted(piece, job)

    def _converted(self, piece: Piece, job: Job) -> None:
        if job.result:
            piece.data, piece.info = job.result
        piece.state = "ready" if job.result and piece.info.picture == self.target.picture else "loaded"

    def _scale(self, piece: Piece) -> None:
        piece.state = "scaling"
        mbps = max(self.top.mbps if self.top else 0.0, piece.variant.mbps)
        piece.job = self.engine.start("scale", piece.data, piece.info, self.target, mbps, self.cpu.half,
                                      limit=max(6.0, 2.0 * piece.length), done=lambda job: self._scaled(piece, job))

    def _scaled(self, piece: Piece, job: Job) -> None:
        share = (job.finished - job.started) / max(0.1, piece.length)
        if not job.result:
            piece.tries += 1
            share = max(1.0, share) if isinstance(job.error, TimeoutError) else None
        # A line that carries the best quality can do without scaling.
        needed = self.adapter is None or self.adapter.rate() < self.top.mbps
        note = self.cpu.note(self.engine.now, share, job.started, needed)
        self._converted(piece, job)
        if not job.result and piece.tries >= 2 and not self.cpu.broken:
            piece.state = "failed"
        if note:
            self.engine.log(f"stream: {note}{f' ({reason(job.error)})' if job.error else ''}")

    # --- follow the line -----------------------------------------------------------------------------

    def plays(self, piece: Piece) -> bool:
        """It is in the quality that plays, or in what its session has instead of it."""
        if self.adapter is None:
            return False
        variants = piece.feed.session.variants if piece.feed is not None else self.engine.recording.variants
        return play_quality.match(variants, self.adapter.playing).name == piece.variant.name

    def loaded(self, piece: Piece, load: Load) -> None:
        adapter = self.adapter
        if piece.extra or not self.plays(piece):
            return
        adapter.note(load)
        if load.done:
            self.bad.pop(piece.variant.name, None)
        if not load.done or not adapter.can_up:
            return
        if adapter.much_faster:
            adapter.try_at = min(adapter.try_at, self.engine.now)
        if piece.num is None and self.engine.recording.is_newest(piece) and self.engine.now >= adapter.try_at and (
                adapter.may_try(self.others)):
            step = adapter.part(load)
            if step:
                self._change(step)

    def late(self, piece: Piece) -> bool:
        """It is not there with time to spare."""
        engine = self.engine
        return not engine.played or piece.num is None or (
            engine.release_at(engine.live.guess(piece.num + 1)) - engine.now < self.keep)

    def worth_trying(self) -> Variant | None:
        """The best quality, or another one than the one that plays, if the line carries it or if it is time to find that
        out."""
        engine, adapter = self.engine, self.adapter
        if adapter is None:
            return None
        if not adapter.can_up:
            return None if adapter.is_slow else self.top
        if engine.now < adapter.due:
            engine.later(adapter.due)
            return None
        return adapter.trying if adapter.may_try(self.others) else None

    def tried(self, variant: Variant, load: Load | None) -> None:
        """A segment was loaded once more in this better quality. None = no session lists it there."""
        if variant in self.adapter.higher():
            step = self.adapter.tried(self.engine.now, variant, load, self.others, self.capacity)
            if step:
                self._change(step)

    def _adapt(self) -> None:
        engine, adapter = self.engine, self.adapter
        if not self.sharing and engine.now >= self.share_at and engine.played:
            self.sharing = True
            engine.start("share", adapter.playing, adapter.is_slow, adapter.can_up, limit=2.0, done=self._shared)
        if not self.cpu.usable(engine.now):
            too_much = adapter.is_slow and bool(adapter.lower())
            if too_much and self.target is None:
                self._change(Step(adapter.fit(adapter.rate()), f"loads too slowly ({adapter.rate():.1f} Mbit/s)"))
            elif adapter.can_up:
                self.carried = adapter.rate()
                self._change(Step(self.top, "nothing smaller can be scaled up right now", up=True))
            elif too_much and engine.played and adapter.rate() and (  # without any data the line is gone, and that ends
                    engine.now > engine.reserve.dry + 10.0 or engine.too_late()):
                engine.restart("the line does not carry this quality and this machine is too slow to scale a smaller "
                               "one", mbps=adapter.rate())
            return
        step = adapter.step(engine.now, self.others)
        if step:
            self._change(step)

    def leave(self, other: Variant, refused: Collection[str] = ()) -> None:
        """This quality does not load, nor do the `refused` ones, and the other one does (play_detour). The best one is never
        left out: for as long as another one plays it is tried now and then anyway (play_upgrade)."""
        engine, adapter = self.engine, self.adapter
        name = adapter.playing.name
        for bad in {name, *refused} - {other.name, self.top.name}:
            _, before = self.bad.get(bad, (0.0, 0.0))
            seconds = min(2 * before, LONGEST_BAD_SECONDS) or BAD_SECONDS
            self.bad[bad] = engine.now + seconds, seconds
        engine.sessions.ask_again()
        self._change(Step(other, f"{name} does not load", sudden=True))
        if self.top.name == name and name not in self.pictures:
            self._settle_for_less(self.top)
        engine.live.try_failed_again()

    def _shared(self, job: Job) -> None:
        self.sharing = False
        self.share_at = self.engine.now + SHARE_SECONDS
        if job.error is None and job.result:
            self.others, self.capacity = job.result

    def _change(self, step: Step) -> None:
        engine, adapter = self.engine, self.adapter
        engine.log(f"stream quality {adapter.playing.name} -> {step.variant.name}: {step.reason}")
        adapter.apply(step, engine.now)
        engine.sessions.vain = {}
        if self.target is None and not self.cpu.usable(engine.now):
            # Nothing has gone out yet: the stream gets the format of this quality, for nothing can be scaled.
            adapter.ladder = adapter.ladder[adapter.ladder.index(step.variant):]
        self.share_at = engine.now
        engine.again()  # the playlist of the new quality is needed now
        for piece in list(engine.live.pieces.values()):
            # What waits or crawls is loaded in the new quality; on the way up the running download may finish.
            if piece.state == "new" or piece.state == "loading" and not (
                    step.up or piece.nearly_there or self.plays(piece)):
                engine.live.drop(piece)

    def _watch_downloads(self) -> None:
        """A download that cannot make it in time is given up early and repeated in a smaller quality."""
        engine, adapter = self.engine, self.adapter
        for piece in [piece for piece in engine.downloads.active if not piece.extra]:
            engine.downloads.settle(piece)
            job, progress = piece.job, piece.job.progress
            if piece.feed is not None and progress.bytes > piece.got:
                piece.got, piece.feed.served = progress.bytes, engine.now
            if progress.first is None:
                engine.later(engine.now + WATCH_SECONDS)
                if engine.now < max(job.started + HUNG_SECONDS, piece.again):
                    engine.later(max(job.started + HUNG_SECONDS, piece.again))
                else:
                    engine.downloads.repeat(piece)
                continue
            waited = engine.now - progress.first
            if waited < 1.0:
                engine.later(progress.first + 1.0)
                continue
            engine.later(engine.now + WATCH_SECONDS)
            line = engine.downloads.rate(piece)
            size = progress.size or piece.variant.mbps * piece.segment.duration * 125000
            left = piece.left = max(0.0, size - progress.bytes) * 8e-6 * len(engine.downloads.active) / max(line, 0.01)
            scales = self.cpu.usable(engine.now)
            if not self.plays(piece) or not adapter.lower() or not scales and self.target is not None:
                continue
            # A part of the recording may be late because Twitch wrote it late: then a smaller one is no help.
            slow = piece.num is not None or left > 0.5 * piece.segment.duration
            if slow and engine.now + left > self._last_moment(piece) and not piece.nearly_there:
                if not scales and adapter.playing.mbps <= play_quality.DOWN_LOAD * line:
                    continue  # only the first picture is late, and this quality stays for the whole stream
                adapter.note(Load(engine.now, engine.now - job.started, progress.first - job.started,
                                  progress.bytes * 8e-6, piece.segment.duration, done=False))
                # At the start there is only time for one such change, so the next quality has to load for sure.
                self._change(Step(adapter.fit(0.6 * line if scales and not engine.played else line),
                                  f"the download would come too late ({line:.1f} Mbit/s)", sudden=piece.num is not None))
                return

    def _last_moment(self, piece: Piece) -> float:
        """When a segment must be there: with time to spare, and in any case before a viewer runs dry."""
        engine = self.engine
        if piece.num is None:
            before = engine.recording.before(piece)
        else:
            # Only what is really listed: the numbers that an ad has replaced never come.
            lengths = engine.sessions.durations()
            before = sum(lengths[number] for number in engine.sessions.listed(engine.live.num) if number < piece.num)
            if engine.recording.at is not None and engine.pos is not None:
                before = max(before, engine.live.guess(piece.num) - engine.pos)  # until then the recording goes on
        if not engine.played:
            return engine.began + START_SECONDS + before
        dry = engine.reserve.dry + before - JOIN
        if piece.num is None:
            return dry
        begun = piece.job.started
        out = engine.release_at(engine.live.guess(piece.num + 1))
        # The first second may not tell how it goes on. So only what is hopeless is given up then, and later whatever does
        # not leave enough time.
        waited = engine.now - (piece.job.progress.first or engine.now)
        sure = min(1.0, max(0.0, waited - 1.0) / SURE_SECONDS)
        if out > begun:
            moment = out - min(self.keep, (out - begun) / 2) * sure
        else:  # it is late already, as at the start and after an interruption: half of what is left is for the next ones
            moment = (begun + dry) / 2
        # Whatever takes less time of the line than it lasts makes the time in hand grow.
        left = piece.segment.duration - piece.busy
        return min(dry, max(moment, engine.now + left * len(engine.downloads.active)))
