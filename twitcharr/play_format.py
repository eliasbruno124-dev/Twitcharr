"""The quality that is loaded, and the picture format that goes out.

The format never changes during a stream. It is that of the best quality the line usually carries; when a smaller one
has to stand in, its pictures are scaled up to it on the CPU. The one exception: a channel that never played before and
begins with a long ad. Its card has the usual format, and the first content may differ from that.
"""
from __future__ import annotations

from dataclasses import replace
from fractions import Fraction
from typing import TYPE_CHECKING

from . import play_quality
from .play_hls import Variant
from .play_live import WATCH_SECONDS
from .play_quality import Adapter, Load, Step
from .play_state import JOIN, Job, Piece, reason
from .play_ts import Picture, TsInfo
from .play_video import Target

if TYPE_CHECKING:
    from .play_engine import Engine

MEASURE_LIMIT = 2.5
HEAD_LIMIT = 4.0
HEAD_TRIES = 2
SHARE_SECONDS = 5.0
# A download without a first byte for this long is started again.
HUNG_SECONDS = 2.5
# A quality that does not load is left alone for this long.
BAD_SECONDS = 300.0
# When playlists fail that loaded so recently, the line or Twitch is the reason and not this quality.
WORKED_SECONDS = 10.0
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
        self.codec = ""
        self.pictures = dict(options.known.pictures)
        self.mbps = options.known.mbps
        self.carried = 0.0  # what the line carried when the CPU was too slow for scaling
        self.measuring = False
        self.heading = False
        self.heads = 0  # how often the beginning of a segment was loaded
        self.look_at = 0.0  # when to read the playlist of the best quality again, if a smaller one plays
        self.errors = 0
        self.worked = -1e9  # when a playlist of the playing quality arrived last
        self.bad: dict[str, float] = {}  # quality -> not again before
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
            engine.start("head", known[max(known)], limit=HEAD_LIMIT, done=self._head_loaded)
        elif not feed.polls:
            if engine.now < self.look_at:
                engine.later(self.look_at)
                return
            self.look_at = engine.now + 1.0
            engine.sessions.read_playlist(feed, top)

    def _head_loaded(self, job: Job) -> None:
        self.heading = False
        if job.error is None and job.result.picture is not None:
            self.pictures[self.top.name] = job.result.picture
        elif not self.fixed:
            self.adapter.ladder = self.adapter.ladder[self.adapter.ladder.index(self.adapter.playing):]

    def format_from(self, piece: Piece) -> bool:
        """Fix the format with the first piece. False = the picture of the best quality is not known yet."""
        top = self.top or piece.variant
        picture = piece.info.picture
        if piece.variant.name != top.name:
            picture = self.pictures.get(top.name)
            if picture is None:
                return self.guessed  # until a piece of the best quality shows the true one
        elif picture is not None:
            self.pictures[top.name] = picture
        self._set_format(picture, top, piece.info)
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
            self._set_format(picture or usual_picture(self.top, main.session.variants), self.top, None)
        return self.target is not None

    def _set_format(self, picture, variant: Variant, info: TsInfo | None) -> None:
        fps = Fraction(round(variant.fps * 1000), 1000)
        if info is None:
            self.target, self.codec = Target(picture, fps, 48000, 2), "h264"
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
            elif not self.cpu.usable(engine.now) and not self.cpu.was_usable(piece.job.started):
                piece.state = "failed"
                if engine.now - engine.last_content > STUCK_SECONDS and engine.played:
                    engine.restart("the picture has another format and this machine is too slow to convert it",
                                   mbps=self.adapter.rate() or self.carried or None)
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

    def _scale(self, piece: Piece) -> None:
        piece.state = "scaling"
        mbps = max(self.top.mbps if self.top else 0.0, piece.variant.mbps)
        piece.job = self.engine.start("scale", piece.data, piece.info, self.target, mbps, self.cpu.half,
                                      limit=max(6.0, 2.0 * piece.length), done=lambda job: self._scaled(piece, job))

    def _scaled(self, piece: Piece, job: Job) -> None:
        done = job.error is None and job.result
        share = (job.finished - job.started) / max(0.1, piece.length)
        if not done:
            piece.tries += 1
            share = max(1.0, share) if isinstance(job.error, TimeoutError) else None
        # A line that carries the best quality can do without scaling.
        needed = self.adapter is None or self.adapter.rate() < self.top.mbps
        note = self.cpu.note(self.engine.now, share, job.started, needed)
        if done:
            piece.data, piece.info = job.result
            piece.state = "ready"
        else:
            piece.state = "loaded" if piece.tries < 2 or self.cpu.broken else "failed"
        if note:
            self.engine.log(f"stream: {note}{f' ({reason(job.error)})' if job.error else ''}")

    # --- follow the line -----------------------------------------------------------------------------

    def loaded(self, piece: Piece, load: Load) -> None:
        if self.adapter and piece.variant.name == self.adapter.playing.name:
            self.adapter.note(load)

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
        step = adapter.step(engine.now, self.others, self.capacity)
        if step and engine.now >= self.bad.get(step.variant.name, 0.0):
            self._change(step)

    def _shared(self, job: Job) -> None:
        self.sharing = False
        self.share_at = self.engine.now + SHARE_SECONDS
        if job.error is None and job.result:
            self.others, self.capacity = job.result

    def _change(self, step: Step) -> None:
        engine, adapter = self.engine, self.adapter
        engine.log(f"stream quality {adapter.playing.name} -> {step.variant.name}: {step.reason}")
        adapter.apply(step, engine.now)
        if self.target is None and not self.cpu.usable(engine.now):
            # Nothing has gone out yet: the stream gets the format of this quality, for nothing can be scaled.
            adapter.ladder = adapter.ladder[adapter.ladder.index(step.variant):]
        self.errors, self.worked = 0, -1e9
        self.share_at = engine.now
        engine.again()  # the playlist of the new quality is needed now
        for piece in list(engine.live.pieces.values()):
            # What waits or crawls is loaded in the new quality; on the way up the running download may finish.
            if piece.state == "new" or piece.state == "loading" and not step.up and not piece.nearly_there:
                engine.live.drop(piece)

    def loads(self, quality: Variant) -> None:
        """A playlist of this quality has arrived."""
        if quality is self.wanted():
            self.errors, self.worked = 0, self.engine.now

    def failed(self, quality: Variant) -> None:
        """A smaller quality whose playlist does not load is left again. One that worked just now is not to blame."""
        if not self.adapter or quality is not self.adapter.playing or quality is self.top:
            return
        self.errors += 1
        if self.errors >= 3 and self.engine.now >= self.worked + WORKED_SECONDS:
            self.bad[quality.name] = self.engine.now + BAD_SECONDS
            above = self.adapter.ladder[self.adapter.ladder.index(quality) - 1]
            self._change(Step(above, f"{quality.name} does not load", up=True))

    def _watch_downloads(self) -> None:
        """A download that cannot make it in time is given up early and repeated in a smaller quality."""
        engine, adapter = self.engine, self.adapter
        for piece in list(engine.downloads.active):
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
            scales = self.cpu.usable(engine.now)
            if piece.variant.name != adapter.playing.name or not adapter.lower() or not scales and self.target is not None:
                continue
            rate = progress.bytes * 8e-6 / waited
            size = progress.size or piece.variant.mbps * piece.segment.duration * 125000
            left = max(0.0, size - progress.bytes) * 8e-6 / max(rate, 0.01)
            # A part of the recording may be late because Twitch wrote it late: then a smaller one is no help.
            slow = piece.num is not None or left > 0.5 * piece.segment.duration
            if slow and engine.now + left > self._last_moment(piece) and not piece.nearly_there:
                line = rate * len(engine.downloads.active)
                if not scales and adapter.playing.mbps <= play_quality.DOWN_LOAD * line:
                    continue  # only the first picture is late, and this quality stays for the whole stream
                adapter.note(Load(engine.now, engine.now - job.started, progress.first - job.started,
                                  progress.bytes * 8e-6, piece.segment.duration, done=False))
                # At the start there is only time for one such change, so the next quality has to load for sure.
                self._change(Step(adapter.fit(0.6 * line if scales and not engine.played else line),
                                  f"the download would come too late ({line:.1f} Mbit/s)"))
                return

    def _last_moment(self, piece: Piece) -> float:
        """When a segment must be there so that no viewer runs dry."""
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
        return engine.reserve.dry + before - JOIN
