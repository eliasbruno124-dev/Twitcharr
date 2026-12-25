"""The way back to the best quality: the same segment once more.

How fast a small segment loads says little about a large one, and a stream that just changes over has to live with the
answer. So while a smaller quality plays, a segment that is at hand and has some seconds until it goes out is loaded a
second time in the best quality. When it arrives in time it takes the place of the small one, and the stream goes on in
the best quality: of a short hitch of the line nothing can be seen. When it does not, nothing is lost, and it has shown
what the line carries. If that is enough for another one that is better than the one that plays, this is tried next.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING

from .play_hls import Segment, Variant
from .play_http import REUSE_PATIENCE
from .play_live import WATCH_SECONDS
from .play_quality import MARGIN, TRY_SECONDS, Load, match, rank
from .play_state import Job, Piece

if TYPE_CHECKING:
    from .play_engine import Engine

LIST_LIMIT = 4.0
# The better one has to be there so long before the segment goes out.
SPARE_SECONDS = 0.5
# Without live numbers the date tells whether it is the same segment. So much it may differ.
SAME_SECONDS = 0.3
# Without a first byte for this long it is given up: nobody waits for it.
HUNG_SECONDS = 1.5


class Upgrade:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.piece: Piece | None = None  # on its way
        self.better: Variant | None = None  # the quality that it is to show
        self.reading: Job | None = None  # the playlist of the better quality
        self.pace = 1 / MARGIN  # so long it takes at most, as a share of the segment
        self.end = 0.0  # when the one on its way is given up

    def plan(self) -> None:
        engine = self.engine
        if self.piece is not None:
            self._watch(self.piece)
            return
        if (self.reading is not None or not engine.played or engine.downloads.active
                or engine.recording.parts and not engine.recording.rests
                or any(piece.state == "new" for piece in engine.live.pieces.values())):
            return  # what is missing comes first
        better = engine.quality.worth_trying()
        small = self._small(better) if better is not None else None
        if small is None:
            return
        segment = self._twin(small, better)
        if segment is not None:
            self._load(small, segment, better)
        else:
            variant = match(small.feed.session.variants, better)
            self.reading = engine.start("playlist", small.feed.session, variant, small.feed.via, limit=LIST_LIMIT,
                                        done=lambda job: self._listed(small, better, job))

    @property
    def testing(self) -> bool:
        """A smaller quality plays, and the question is what the line carries."""
        return self.engine.quality.wanted() is not self.engine.quality.top

    def _small(self, better: Variant) -> Piece | None:
        """The last segment at hand in a smaller quality that has enough time left, from a session that has a better one.
        The last one, for then the quality changes only once. When there is none because the session lacks the quality that
        is to be tried, this one is done with."""
        alike = False
        for _, piece in sorted(self.engine.live.pieces.items(), reverse=True):
            if piece.at_hand and (piece.again <= self.engine.now or self.testing) and self._time(piece) >= self._needed(piece):
                variant = match(piece.feed.session.variants, better)
                if rank(variant) > rank(piece.variant):
                    return piece
                alike = alike or variant.name == piece.variant.name
        if alike and better is not self.engine.quality.top:
            self.engine.quality.tried(better, None)  # what the session has instead is at hand already: on to the next one
            self.engine.again()
        return None

    def _needed(self, piece: Piece) -> float:
        """So much time it needs. Close to live or with long segments none of them may have that at any time. Then this is
        waited for two segments long at most: the better one comes too late, but shows what the line carries."""
        seconds, engine = piece.segment.duration, self.engine
        if self.testing and engine.now >= engine.quality.adapter.due + 2 * seconds:
            return -math.inf
        return seconds * self.pace + SPARE_SECONDS

    def _time(self, piece: Piece) -> float:
        """Until it goes out."""
        engine = self.engine
        return engine.live.published(piece) + engine.distance - engine.now

    @staticmethod
    def _twin(small: Piece, better: Variant) -> Segment | None:
        """The same segment in the better quality."""
        segment, other = small.feed.known.get(better.name, {}).get(small.num), small.segment
        if segment is None or segment.num is None and None not in (segment.date, other.date) and (
                abs(segment.date - other.date) > SAME_SECONDS):
            return None
        return segment

    def _listed(self, small: Piece, better: Variant, job: Job) -> None:
        self.reading = None
        if job.error is None:
            small.feed.learn(better.name, job.result, self.engine.live.dated)
        if self._twin(small, better) is None:
            small.again = self.engine.now + TRY_SECONDS
            self.engine.quality.tried(better, None)

    def _load(self, small: Piece, segment: Segment, better: Variant) -> None:
        small.again = self.engine.now + TRY_SECONDS
        variant = match(small.feed.session.variants, better)
        self.piece, self.better = Piece(segment, variant, small.num, small.feed, small.seen, extra=True), better
        limit = self._time(small) - SPARE_SECONDS
        if self.testing:  # a line that needs longer than the segment lasts does not carry it
            limit = min(segment.duration, max(limit, segment.duration / MARGIN))
        self.end = self.engine.now + limit
        # When the first byte does not come within a part of the time limit, play_http closes the idle connections as well.
        self.engine.downloads.load(self.piece, max(limit, 2.5 * REUSE_PATIENCE))

    def _watch(self, piece: Piece) -> None:
        """Give it up as soon as it cannot be there in time any more."""
        engine, job, progress = self.engine, piece.job, piece.job.progress
        engine.later(min(engine.now + WATCH_SECONDS, self.end))
        if progress.first is None:
            arrives = job.started if engine.now < job.started + HUNG_SECONDS else math.inf
        else:
            waited = engine.now - progress.first
            size = progress.size or piece.variant.mbps * piece.segment.duration * 125000
            arrives = progress.first + waited * size / max(1, progress.bytes) if waited >= 1.0 else engine.now
        if max(arrives, engine.now) >= self.end:
            engine.downloads.stop(piece)
            self.loaded(piece, Load(engine.now, piece.busy, engine.downloads.waited(piece, engine.now),
                                    progress.bytes * 8e-6, piece.segment.duration, done=False))

    def loaded(self, piece: Piece, load: Load) -> None:
        """It is there, or it did not work out."""
        self.piece = None
        load.done = piece.state == "loaded"
        self.pace = min(MARGIN * load.seconds / load.duration, 1 / MARGIN) if load.done else 1 / MARGIN
        self.engine.quality.tried(self.better, load)
        if load.done and self.engine.quality.plays(piece) and not (self.testing and self._small_follows(piece)):
            self.engine.live.replace(piece)

    def _small_follows(self, piece: Piece) -> bool:
        """What comes in the meantime is loaded again only when the best quality plays: the picture would get better, worse
        and better again."""
        return any(number > piece.num and rank(other.variant) < rank(piece.variant)
                   for number, other in self.engine.live.pieces.items())
