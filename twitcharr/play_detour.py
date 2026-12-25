"""Another quality for what does not load in this one.

When nothing comes any more, that may be the line, the session, Twitch as a whole, or this quality alone. Only the last one
is a reason to play another quality. So a session that has brought nothing is asked for the same segment in another one.
When that arrives and this one still does not, the quality is to blame. The stream goes on in the other one as soon as a
second session had nothing in this quality either, or when none has had it after a few seconds: each has its own servers.

When a single segment does not load, only that one goes out in another quality.
"""
from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from .play_hls import Variant
from .play_quality import match
from .play_state import Feed, Job, Piece

if TYPE_CHECKING:
    from .play_engine import Engine

# When a single request has brought nothing, what is asked for next mostly does.
ALONE_SECONDS = 0.5
# Without an answer for this long it does not load in the other quality either.
ANSWER_SECONDS = 2.5
# So often is looked whether there is one.
LOOK_SECONDS = 0.1
# The same session is asked for a second one after this time ...
AGAIN_SECONDS = 0.25
# ... and for the third one after this time, for the one after that after twice as long and so on. When not even the
# playlists come, it is hardly the quality.
LATER_SECONDS = 0.5
LATER_UNLISTED_SECONDS = 2.0
LONGEST_LATER_SECONDS = 8.0
# So long a second session has to show that it has this quality.
SECOND_SECONDS = 4.0
# A single segment is asked for so long before it goes out. One second before that it is given up in this quality.
SINGLE_SECONDS = 4.0


class Detour:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.other: Variant | None = None  # the quality that is asked for
        self.reading: Job | None = None  # its playlist
        self.spare: Piece | None = None  # the segment in it
        self.since: float | None = None  # when that began to arrive, None = it has not
        self.asked: list[tuple[Feed, str]] = []  # which session was asked for which quality
        self.refused: list[tuple[Feed, str]] = []  # those of them that did not load either
        self.again: dict[Feed, float] = {}  # it is asked once more at this moment
        self.began = 0.0  # when the last one was

    @property
    def failed(self) -> dict[Feed, float]:
        """The sessions in which this quality has not loaded since the other one has, and since when that is clear."""
        failed: dict[Feed, float] = {}
        for feed, _, moment in self.engine.sessions.failed.values():
            if moment > self.since:
                failed.setdefault(feed, moment)
        return failed

    @property
    def needs_another(self) -> bool:
        """This quality does not load from the only session there is. The next one may have it."""
        engine = self.engine
        if self.since is None or engine.pause is not None:
            return False
        failed = self.failed
        return len(failed) == 1 and all(feed in failed or feed.ended for feed in engine.sessions.feeds())

    @property
    def missing(self) -> Piece | None:
        """A segment that has not loaded although it goes out soon."""
        engine = self.engine
        for number, piece in sorted(engine.live.pieces.items()) if engine.played else ():
            if piece.tries > 1 and piece.state in ("new", "loading"):
                moment = engine.release_at(engine.live.guess(number + 1)) - SINGLE_SECONDS
                if engine.now >= moment:
                    return piece
                engine.later(moment)
                break
        return None

    def plan(self) -> None:
        engine, quality, failed, missing = self.engine, self.engine.quality, {}, None
        if quality.adapter is not None and (quality.target is None or quality.cpu.usable(engine.now)):
            failed, missing = engine.sessions.failed, self.missing
        if not failed and (missing is None or self.spare is not None and self.spare.num != missing.num):
            self._stop()
            if not engine.sessions.vain:  # it loads again, or another one plays
                self.asked, self.refused, self.again = [], [], {}
            return
        if self.spare is not None and self.spare.extra:
            self._watch(self.spare)
        if self.since is not None:
            self._decide()
        elif self.reading is None and self.spare is None:
            newest = list(failed.values())[::-1] or [(missing.feed, missing.num, 0.0)]
            alone = newest[-1][2] + ALONE_SECONDS
            if len(newest) > 1 or engine.now >= alone:
                self._ask({feed: (number, moment) for feed, number, moment in newest[::-1]})
            else:
                engine.later(alone)

    def _stop(self) -> None:
        if self.reading is not None:
            self.engine.cancel(self.reading)
        if self.spare is not None and self.spare.extra:
            self.engine.downloads.stop(self.spare)
        self.reading = self.spare = self.since = None

    def _ask(self, last: dict[Feed, tuple[int | None, float]]) -> None:
        """`last` = what did not load last in each session, and when that was clear."""
        engine, adapter = self.engine, self.engine.quality.adapter
        for feed, (_, moment) in last.items():
            self.again.setdefault(feed, moment)
        lower, higher = adapter.lower(), adapter.higher()
        # The best one comes from the streamer. Twitch makes the others from it, and they may all fail together. Last come
        # those that did not load a while ago.
        others = [*lower[:1], *higher[:1], *lower[1:], *higher[:0:-1]]
        others += [variant for variant in adapter.ladder if variant not in others and variant is not adapter.playing]
        pairs = [(feed, number, variant) for feed, (number, _) in last.items() for variant in others
                 if match(feed.session.variants, variant).name == variant.name
                 != match(feed.session.variants, adapter.playing).name]  # a session may have another one instead of that
        if not pairs:
            return
        # A session may be dead as well: the one that has waited longest comes first, and in it what was asked for least.
        names = [name for _, name in self.asked]
        feed, number, self.other = min(pairs, key=lambda pair: (
            self.again[pair[0]], self.asked.count((pair[0], pair[2].name)), names.count(pair[2].name)))
        moment = self.again[feed]
        if len(names) > 1:  # when Twitch refuses everything, each one more is asked for later
            moment = max(moment, self.began + min(LATER_SECONDS * max(1.0, len(self.refused) / 4), LONGEST_LATER_SECONDS))
        if engine.now < moment:
            engine.later(moment)
            return
        self.began = engine.now
        self.asked.append((feed, self.other.name))
        self._wait(feed, engine.now, LATER_UNLISTED_SECONDS)
        variant = match(feed.session.variants, self.other)
        self.reading = engine.start("playlist", feed.session, variant, feed.via, limit=ANSWER_SECONDS,
                                    done=lambda job: self._listed(feed, number, variant, job))

    def _wait(self, feed: Feed, began: float, seconds: float) -> None:
        count = sum(other is feed for other, _ in self.asked)
        self.again[feed] = began + (AGAIN_SECONDS if count == 1 else min(seconds * 2 ** (count - 2), LONGEST_LATER_SECONDS))

    def _listed(self, feed: Feed, number: int | None, variant: Variant, job: Job) -> None:
        self.reading = None
        if job.error is not None:
            self.refused.append(self.asked[-1])
            return
        self._wait(feed, job.started, LATER_SECONDS)
        listed = feed.learn(variant.name, job.result, self.engine.live.dated)
        found = number
        if number not in listed and self.engine.sessions.failed:  # any segment tells whether the quality loads
            found = max(listed, default=None)
        if found in listed:
            self.spare = Piece(listed[found], variant, found, feed, feed.seen.get(found, self.engine.now), extra=True)
            self.engine.downloads.load(self.spare)
        elif number is None:  # nothing but an ad yet: this playlist loads, and in the quality that plays not even that does
            self._loads()

    def _watch(self, spare: Piece) -> None:
        """Its first data settle it: how long the rest takes depends on the line."""
        engine, job = self.engine, spare.job
        if spare.state == "failed" or job.progress.first is None and engine.now >= job.started + ANSWER_SECONDS:
            self.refused.append(self.asked[-1])
            self._stop()
        elif self.since is None and job.progress.first is not None:
            self._loads()
        elif self.since is None:
            engine.later(min(engine.now + LOOK_SECONDS, job.started + ANSWER_SECONDS))

    def _loads(self) -> None:
        self.since = self.engine.now
        self.engine.sessions.hurry()

    def _decide(self) -> None:
        engine, failed = self.engine, self.failed
        if not failed or self._ask_another(failed):
            return  # it is asked for once more
        by = min([self.since + SECOND_SECONDS, *sorted(failed.values())[1:2]])
        moment = max(by, engine.sessions.answer_due(failed, by))
        if engine.now < moment:
            engine.later(moment)
            return
        last, _ = self.asked[-1]
        engine.quality.leave(self.other, {name for feed, name in self.refused if feed is last})
        if self.spare is not None:
            engine.live.take(self.spare)
        self._stop()

    def _ask_another(self, failed: Collection[Feed]) -> bool:
        """What one that has failed did not bring is asked of another one as soon as that lists it."""
        engine, asked = self.engine, False
        for piece in list(engine.live.pieces.values()):  # one that is due may be given up
            waits = engine.now < piece.again if piece.state == "new" else (
                piece.state == "loading" and piece.job.progress.first is None)
            found = engine.sessions.find(piece.num, piece.feed) if waits and piece.feed in failed else None
            if found is not None and found[0] not in failed:
                piece.again, piece.tries, asked = 0.0, max(1, piece.tries), True  # with the next one it is not asked again
                if piece.state == "loading":
                    engine.downloads.repeat(piece)
        if asked:
            engine.again()
        return asked
