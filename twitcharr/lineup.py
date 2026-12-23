"""What Twitcharr remembers about its lineup between two Twitch checks.

One answer from Twitch is a snapshot, and no channel may disappear because of
a single one: Twitch leaves names unanswered, streams drop for a few seconds,
and discovery rules list other channels every few minutes. This module keeps
the last known state of every channel and decides, channel by channel, what a
new answer means. Everything Twitch did answer is applied at once.

The memory is `lineup.json` in the data folder: login -> record. It is only
changed while the live-check lock is held. Times are Unix seconds.

    user, stream, game   last valid answer (stream null = confirmed offline)
    named                the user entered it by name
    rules                discovery rules that brought the channel in
    left                 no rule lists it any more since then
    offline              Twitch says offline since then, not confirmed yet
    missing              Twitch says the channel does not exist since then
    failed               Twitch has not answered for it since then
    shown                in the lineup after the last check
    channel_id, number   its channel in Dispatcharr
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, fields

from .files import read_json, write_text
from .twitch_api import TwitchGame, TwitchStream, TwitchUser

MEMORY_FILENAME = "lineup.json"

# A stream that drops for a few seconds must not end its programme or remove
# its channel: "offline" counts once it was still true this much later.
OFFLINE_CONFIRM_SECONDS = 25
# Channels found by a rule stay this long after the rule stopped listing them,
# so two streamers swapping places do not swap channels in Dispatcharr.
RULE_GRACE_SECONDS = 30 * 60
# Twitch also answers "no such user" during hiccups and while a streamer is suspended, often for days.
# A deleted channel would come back as a new one, without anything that was set up for it in Dispatcharr.
MISSING_CONFIRM_SECONDS = 14 * 24 * 3600
# Until then it counts as offline. Where offline channels are hidden, it stays visible only for a hiccup.
MISSING_HICCUP_SECONDS = 6 * 3600
# Without any answer for this long, "live" is no longer believable.
UNANSWERED_LIVE_SECONDS = 6 * 3600


@dataclass
class Lineup:
    """The settled result of one check; `epg.build_entries` reads it like a TwitchClient."""

    users: dict[str, TwitchUser] = field(default_factory=dict)
    streams: dict[str, TwitchStream] = field(default_factory=dict)
    games: dict[str, TwitchGame] = field(default_factory=dict)
    # No answer and nothing remembered: whatever exists for them stays as it is.
    untouched: set[str] = field(default_factory=set)
    # Stay visible although offline channels are hidden.
    always_shown: set[str] = field(default_factory=set)
    # Records of the channels that are no longer in the lineup.
    dropped: dict[str, dict] = field(default_factory=dict)
    dropping: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unanswered: list[str] = field(default_factory=list)

    @property
    def removed(self) -> set[str]:
        """Dropped because the user took their names out of the settings."""
        return {login for login, rec in self.dropped.items() if rec.get("named")}

    def get_users(self, logins: Iterable[str]) -> dict[str, TwitchUser]:
        return {login: self.users[login] for login in logins if login in self.users}

    def get_streams(self, logins: Iterable[str]) -> dict[str, TwitchStream]:
        return {login: self.streams[login] for login in logins if login in self.streams}

    def get_games(self, ids: Iterable[str]) -> dict[str, TwitchGame]:
        return {str(gid): self.games[str(gid)] for gid in ids if str(gid) in self.games}


def memory_path(data_dir: str) -> str:
    return os.path.join(data_dir, MEMORY_FILENAME)


def load(data_dir: str) -> dict[str, dict] | None:
    """The remembered channels; None when there is no memory yet."""
    channels = read_json(memory_path(data_dir)).get("channels")
    if not isinstance(channels, dict):
        return None
    return {str(login): rec for login, rec in channels.items() if _is_record(rec)}


def _is_record(rec: object) -> bool:
    """A record nobody can read would stop every check."""
    kinds = {"rules": list, "user": dict, "stream": dict | None, "game": dict | None, "channel_id": int | None,
             "number": int | float | None}
    if not isinstance(rec, dict) or not all(isinstance(rec[key], kinds[key]) for key in kinds.keys() & rec.keys()):
        return False
    try:
        for key, cls in (("user", TwitchUser), ("stream", TwitchStream), ("game", TwitchGame)):
            if rec.get(key):
                _restore(cls, rec[key])
    except TypeError:
        return False
    return all(isinstance(rule, str) for rule in rec.get("rules", ()))


def save(data_dir: str, memory: dict[str, dict]) -> bool:
    """Write the memory, unless only viewer counts changed (they do on every check)."""
    if _without_viewers(memory) == _without_viewers(load(data_dir)):
        return False
    write_text(memory_path(data_dir), json.dumps({"version": 1, "channels": memory}, ensure_ascii=False))
    return True


def _without_viewers(memory: dict[str, dict] | None) -> dict | None:
    if memory is None:
        return None
    return {
        login: {**rec, "stream": {**rec["stream"], "viewer_count": 0}} if rec.get("stream") else rec
        for login, rec in memory.items()
    }


def seed(channels: dict[str, tuple[int, float | None]], rules: Iterable[str], now: float) -> dict[str, dict]:
    """First memory from the channels already in Dispatcharr (update from 1.4, lost file).

    `channels`: login -> (channel id, number). Nobody knows which rule brought them in, so every rule counts for them:
    channels no rule lists right now get the usual grace instead of vanishing
    with the update.
    """
    rules = list(rules)
    return {
        login: {"rules": rules, "left": now, "shown": True, "channel_id": channel_id, "number": number}
        for login, (channel_id, number) in channels.items()
    }


def _since(rec: dict, key: str, now: float) -> float:
    """Seconds since `rec[key]`, which starts now if unset.

    A time in the future (the clock was set back) starts again as well:
    waiting longer is harmless, deleting too early is not.
    """
    try:
        start = float(rec.get(key) or 0)
    except (TypeError, ValueError):
        start = 0.0
    if not 0 < start <= now:
        rec[key] = start = now
    return now - start


def _subject(rule: str) -> str:
    """A rule without its number: "top:de:10" and "top:de:25" are the same rule."""
    return rule.rpartition(":")[0]


def _number(rule: str) -> int:
    number = rule.rpartition(":")[2]
    return int(number) if number.isdecimal() else 0


def _is_known(rec: dict) -> bool:
    return bool({"user", "channel_id"} & rec.keys())


def newcomers(memory: dict[str, dict], logins: Iterable[str]) -> list[str]:
    """Those of `logins` nothing is known about yet: just entered, or mistyped."""
    return sorted(login for login in logins if not _is_known(memory.get(login, {})))


def kept_channels(
    memory: dict[str, dict],
    *,
    rules: Iterable[str],
    found: dict[str, list[str]],
    failed_rules: set[str],
    named: set[str],
    recorded: set[str],
    now: float,
    in_use: Callable[[], set[str] | None],
    mistyped: Callable[[], bool],
) -> tuple[list[str], list[str]]:
    """Channels that stay in the lineup for now, although nothing in the settings brings them in any more.

    `found`: rule -> channels it lists right now. `named`: channels the user
    entered by name. `recorded`: channels with recordings in Dispatcharr's own
    DVR. `in_use`: channels playing or being recorded, None if unknown; only
    asked once a grace period is over. `mistyped`: whether an entry in the
    settings finds nothing; only asked when a channel would go because its name
    or its rule is gone from there.

    The second list names those that only stay because of such an entry.
    """
    written: dict[str, list[str]] = {}
    for rule in rules:
        written.setdefault(_subject(rule), []).append(rule)

    def brought_in_by(rec: dict) -> tuple[list[str], list[str]]:
        """The rules that brought a channel in and still exist: as remembered, and as they are written now."""
        before = [rule for rule in rec.get("rules") or [] if _subject(rule) in written]
        return before, [rule for subject in dict.fromkeys(map(_subject, before)) for rule in written[subject]]

    listed_by: dict[str, list[str]] = {}
    for rule, logins in found.items():
        for login in logins:
            listed_by.setdefault(login, []).append(rule)
    for login, sources in listed_by.items():
        rec = memory.setdefault(login, {})
        unknown = [rule for rule in brought_in_by(rec)[1] if rule in failed_rules and rule not in sources]
        rec["rules"] = sources + unknown
        rec.pop("left", None)
    for login in named:
        rec = memory.setdefault(login, {})
        rec["named"] = True
        if login not in listed_by:
            rec.pop("rules", None)
            rec.pop("left", None)

    kept: list[str] = []
    waiting: list[str] = []
    busy: set[str] | None = None
    asked = False
    typo: bool | None = None
    for login, rec in memory.items():
        if login in named:
            continue
        listed = login in listed_by
        before, sources = brought_in_by(rec)
        if rec.get("named") or not sources:  # its name or its rule is gone from the settings
            if not _is_known(rec) and not rec.get("rules"):
                continue  # this was the typo
            typo = mistyped() if typo is None else typo
            if typo:
                if not listed:
                    kept.append(login)
                    if rec.get("shown"):
                        waiting.append(login)
                continue
            if not sources:
                if failed_rules and _since(rec, "left", now) < RULE_GRACE_SECONDS:
                    kept.append(login)  # perhaps a new rule lists it, but Twitch has not answered for that one yet
                elif login in recorded and not rec.get("named"):
                    kept.append(login)  # nobody has decided anything about this one channel
                continue
            rec.pop("named", None)
        if listed:
            continue
        rec["rules"] = sources
        if max(map(_number, sources)) < max(map(_number, before)):
            rec["left"] = now - RULE_GRACE_SECONDS  # the user wants fewer channels
        if any(rule in failed_rules for rule in sources):
            kept.append(login)  # nobody knows whether it is still listed
            continue
        if _since(rec, "left", now) >= RULE_GRACE_SECONDS:
            if not asked:
                busy, asked = in_use(), True
            if busy is not None and login not in busy:
                continue
        kept.append(login)
    return kept, waiting


def settle(memory: dict[str, dict], logins: list[str], client, now: float) -> Lineup:
    """Apply Twitch's answers for `logins` to the memory, channel by channel.

    Records of channels that are not in `logins` any more move to `dropped`.
    """
    users = client.get_users(logins)
    streams = client.get_streams(logins)
    games = client.get_games({s.game_id for s in streams.values() if s.game_id})
    not_existing = set(getattr(client, "missing_logins", None) or ())
    gaps = getattr(client, "gaps", None) or {}
    result = Lineup()
    result.dropped = {login: memory.pop(login) for login in set(memory) - set(logins)}

    for login in logins:
        rec = memory.setdefault(login, {})
        if login in users:
            rec.pop("failed", None)
            rec.pop("missing", None)
            _apply_answer(rec, users[login], streams.get(login), games, gaps.get(login, ()), now)
        elif login in not_existing:
            rec.pop("failed", None)
            result.missing.append(login)
            missing = _since(rec, "missing", now)
            if missing >= MISSING_CONFIRM_SECONDS:
                for key in ("user", "stream", "game", "offline"):
                    rec.pop(key, None)
                continue
            if not rec.get("user"):
                if rec.get("shown"):
                    result.untouched.add(login)
                continue
            _apply_stream(rec, None, None, now)
            if rec.get("shown") and missing < MISSING_HICCUP_SECONDS:
                result.always_shown.add(login)
        else:
            result.unanswered.append(login)
            unanswered = _since(rec, "failed", now)
            if not rec.get("user"):
                result.untouched.add(login)
                continue
            if unanswered >= UNANSWERED_LIVE_SECONDS:
                rec["stream"] = rec["game"] = None
                rec.pop("offline", None)

        if rec.get("offline"):
            result.dropping.append(login)
        result.users[login] = _restore(TwitchUser, rec["user"])
        if rec.get("stream"):
            result.streams[login] = _restore(TwitchStream, rec["stream"])
        if rec.get("game"):
            game = _restore(TwitchGame, rec["game"])
            result.games[game.id] = game
    return result


def _apply_answer(
    rec: dict,
    user: TwitchUser,
    stream: TwitchStream | None,
    games: dict[str, TwitchGame],
    gaps: Iterable[str],
    now: float,
) -> None:
    """`gaps`: fields Twitch could not look up this time. What was known about them still counts."""
    old_user, old_stream, old_game = rec.get("user") or {}, rec.get("stream") or {}, rec.get("game")
    rec["user"] = asdict(user) | {key: old_user[key] for key in gaps if key in old_user}
    _apply_stream(rec, stream, games.get(stream.game_id) if stream else None, now)
    if stream and old_stream.get("started_at") == stream.started_at:
        rec["stream"].update({key: old_stream[key] for key in gaps if key in old_stream})
        if "game_id" in gaps:
            rec["game"] = old_game
    game = rec.get("game")
    if game and old_game and not game["box_art_url"] and game["id"] == old_game.get("id"):
        game["box_art_url"] = old_game.get("box_art_url") or ""


def _apply_stream(rec: dict, stream: TwitchStream | None, game: TwitchGame | None, now: float) -> None:
    """Going live counts at once, going offline once it is confirmed."""
    if stream is None and rec.get("stream") and _since(rec, "offline", now) < OFFLINE_CONFIRM_SECONDS:
        return
    rec.pop("offline", None)
    rec["stream"] = asdict(stream) if stream else None
    rec["game"] = asdict(game) if game else None


def _restore(cls, data: dict):
    """Dataclass from remembered fields; fields of another version are ignored."""
    known = {f.name for f in fields(cls)}
    return cls(**{key: value for key, value in data.items() if key in known})


def remember_shown(memory: dict[str, dict], shown: Iterable[str]) -> None:
    shown = set(shown)
    for login, rec in memory.items():
        if login in shown:
            rec["shown"] = True
        else:
            rec.pop("shown", None)


def remember_channels(
    memory: dict[str, dict], channels: dict[str, tuple[int, float]], deleted: Iterable[str] = ()
) -> None:
    for login in deleted:
        memory.get(login, {}).pop("channel_id", None)
    for login, (channel_id, number) in channels.items():
        if login in memory:
            memory[login].update(channel_id=channel_id, number=number)


def numbers(memory: dict[str, dict]) -> dict[str, float]:
    """login -> channel number it had, so a returning streamer gets the same one again."""
    return {login: float(rec["number"]) for login, rec in memory.items() if rec.get("number")}


def channel_ids(memory: dict[str, dict]) -> dict[str, int]:
    """login -> the channel Twitcharr created for it."""
    return {login: rec["channel_id"] for login, rec in memory.items() if rec.get("channel_id")}


def forget(data_dir: str) -> None:
    """After Uninstall nothing about the old channels applies any more."""
    try:
        os.remove(memory_path(data_dir))
    except OSError:
        pass
