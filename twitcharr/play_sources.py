"""Open sessions at Twitch: the live stream, the recording of a running broadcast, and Streamlink as a fallback.

A live session is what every visitor of twitch.tv gets without an account: an access token from the public GraphQL
API and, in exchange for it, a playlist with all qualities from "usher". Twitch puts ads into each session on its own.

While a channel is live, about half of the larger ones are recorded as well. That recording holds the same content
without the ads, a few seconds behind. Recordings for subscribers only are left alone.

`Offline` and `NotAvailable` are definite answers. Everything else (`Temporary`, `HttpError`) says nothing about the
channel; the same request may work a moment later. No text names an address, a token or a proxy.
"""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

from .play_hls import Master, Variant, parse_master, timestamp
from .play_http import Http, HttpProxyError, HttpStatus, read_proxy

GQL_URL = "https://gql.twitch.tv/gql"
USHER_URL = "https://usher.ttvnw.net"
CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # the public one of twitch.tv, as in twitch_api.py
WEB_PLAYER = {"Origin": "https://player.twitch.tv", "Referer": "https://player.twitch.tv/"}
SETTINGS_FILE = "player.json"
LIVE_EDGE = 10  # segments behind live at the start, unless the Streamlink config says otherwise
BEHIND = 6.0  # Dispatcharr's default

# The full text instead of its hash: Twitch replaces the hashes of its own player from time to time.
TOKEN_QUERY = """
query PlaybackAccessToken_Template($login: String!, $isLive: Boolean!, $vodID: ID!, $isVod: Boolean!,
                                   $playerType: String!, $platform: String!) {
  streamPlaybackAccessToken(channelName: $login, params: {platform: $platform, playerBackend: "mediaplayer",
                                                          playerType: $playerType}) @include(if: $isLive) {
    value signature authorization { isForbidden forbiddenReasonCode }
  }
  videoPlaybackAccessToken(id: $vodID, params: {platform: $platform, playerBackend: "mediaplayer",
                                                playerType: $playerType}) @include(if: $isVod) {
    value signature authorization { isForbidden forbiddenReasonCode }
  }
}
"""

RECORDING_QUERY = """
query TwitcharrRecording($login: String!) {
  user(login: $login) {
    videos(first: 1, type: ARCHIVE, sort: TIME) { edges { node { id status createdAt } } }
  }
}
"""


class Offline(Exception):
    """The channel is not live, or there is no such channel."""


class NotAvailable(Exception):
    """This source does not exist or is not open to everyone. Asking again does not help."""


class Temporary(Exception):
    """Twitch or Streamlink gave no usable answer this time."""


@dataclass
class Session:
    """A live session of its own, with ads (or none) of its own."""

    label: str  # for the log
    login: str
    variants: list[Variant] = field(repr=False)
    via: str = field(default="", repr=False)  # the proxy it was opened through
    opened: float = 0.0  # Unix time
    country: str = ""  # where Twitch saw the request coming from


@dataclass
class Archive:
    """The recording of the broadcast that is running now."""

    video_id: str
    variants: list[Variant] = field(repr=False)
    created: float | None = None


class Twitch:
    """Opens sessions. May be used by several threads at once."""

    def __init__(self, http: Http, *, streamlink: str = "", config_path: str = "", login: str = ""):
        self._http = http
        self._streamlink = streamlink
        self._config_path = config_path
        self._login = login
        self._lock = threading.Lock()
        self._running: set[subprocess.Popen] = set()
        self._closed = False

    # live ----------------------------------------------------------------------------

    def open(self, login: str, *, player_type: str = "site", platform: str = "web", via: str = "",
             timeout: float = 8.0) -> Session:
        """A new live session. `player_type` and `platform` say what is asking, Twitch decides about the ads by that.
        `via` is an HTTP proxy: Twitch notes in the token which address has asked for it."""
        login = _checked(login or self._login)
        deadline = time.monotonic() + timeout
        connected = self._http.prepare(USHER_URL, timeout=timeout, via=via)  # over a proxy this saves about a second
        value, signature = self._token(deadline, player_type, platform, login=login, via=via)
        access = {"sig": signature, "token": value, "fast_bread": "true"}
        if platform != "web":
            access["player_type"] = player_type
        connected(_left(deadline))
        master = self._usher(f"/api/v2/channel/hls/{login}.m3u8", access, deadline, via, live=True)
        label = player_type if platform == "web" else f"{player_type} on {platform}"
        return Session(f"{label} via proxy" if via else label, login, master.variants, via, time.time(), master.country)

    # recording -------------------------------------------------------------------------

    def archive(self, login: str, *, timeout: float = 8.0) -> Archive:
        """The recording of the running broadcast, if the channel has one that everyone may watch."""
        login = _checked(login or self._login)
        deadline = time.monotonic() + timeout
        user = self._ask("TwitcharrRecording", RECORDING_QUERY, {"login": login}, "user", deadline)
        try:
            node = user["videos"]["edges"][0]["node"]
            video_id, status = str(node["id"]), node["status"]
        except (KeyError, IndexError, TypeError):
            raise NotAvailable("the channel has no recordings") from None
        if status != "RECORDING" or not video_id.isdigit():
            raise NotAvailable("this broadcast is not recorded")
        value, signature = self._token(deadline, "site", video=video_id)
        master = self._usher(f"/vod/v2/{video_id}.m3u8", {"nauthsig": signature, "nauth": value}, deadline)
        if any("/v1/vod/" in urlsplit(variant.url).path for variant in master.variants):
            # Twitch prepares recordings with ads in them this way. They are of no use against an ad.
            raise NotAvailable("the recording has ads in it")
        return Archive(video_id, master.variants, timestamp(node.get("createdAt")))

    # Twitch's answers --------------------------------------------------------------------

    def _ask(self, name: str, query: str, variables: dict, wanted: str, deadline: float, via: str = "") -> dict | None:
        """One object of a GraphQL answer; None if Twitch knows nothing by that name."""
        try:
            answer = self._http.post_json(
                GQL_URL, {"operationName": name, "query": query, "variables": variables}, timeout=_left(deadline),
                headers={"Client-ID": CLIENT_ID, **WEB_PLAYER}, via=via)
        except HttpStatus as exc:
            raise Temporary(f"Twitch's API answers HTTP {exc.status}") from None
        data = answer.get("data") if isinstance(answer, dict) else None
        found = data.get(wanted) if isinstance(data, dict) else None
        if isinstance(found, dict):
            return found
        if not isinstance(data, dict) or answer.get("errors"):
            # An empty object together with "errors" (a declined integrity check, a timeout) does not mean offline.
            raise Temporary("Twitch's API gave no usable answer")
        return None

    def _token(self, deadline: float, player_type: str, platform: str = "web", *, login: str = "", video: str = "",
               via: str = "") -> tuple[str, str]:
        token = self._ask("PlaybackAccessToken_Template", TOKEN_QUERY, {
            "isLive": bool(login), "login": login, "isVod": bool(video), "vodID": video,
            "playerType": player_type, "platform": platform,
        }, "streamPlaybackAccessToken" if login else "videoPlaybackAccessToken", deadline, via)
        if token is None:
            if login:
                raise Offline("there is no such channel")
            raise NotAvailable("the recording is gone")
        rights = token.get("authorization")
        if isinstance(rights, dict) and rights.get("isForbidden"):
            raise NotAvailable(_reason(str(rights.get("forbiddenReasonCode"))))
        value, signature = token.get("value"), token.get("signature")
        if not (isinstance(value, str) and isinstance(signature, str) and value and signature):
            raise Temporary("Twitch gave no access token")
        return value, signature

    def _usher(self, path: str, access: dict[str, str], deadline: float, via: str = "", live: bool = False) -> Master:
        url = f"{USHER_URL}{path}?" + urlencode({
            "platform": "web", "p": random.randrange(1_000_000), "allow_source": "true", "allow_audio_only": "true",
            "playlist_include_framerate": "true", "multigroup_video": "true", "supported_codecs": "h264", **access})
        try:
            body = self._http.get(url, timeout=_left(deadline), via=via, headers=WEB_PLAYER, limit=1_000_000)
        except HttpStatus as exc:
            raise _refusal(exc, live) from None
        try:
            master = parse_master(body.decode("utf-8", "replace"), url)
        except ValueError:
            raise Temporary("Twitch sent something other than a playlist") from None
        if not master.variants:
            raise NotAvailable("there is no picture, only sound")
        return master

    # Streamlink ----------------------------------------------------------------------------

    def open_with_streamlink(self, login: str, *, proxy: str = "", timeout: float = 15.0) -> Session:
        """The way that keeps working when Twitch changes something and Streamlink has been updated for it.

        `proxy` is an entry of twitch-proxy-playlist in the Streamlink config. It needs the ttv.lol version of
        Streamlink's Twitch plugin (twitch.py in a plugin-dir of the config).
        """
        login = _checked(login or self._login)
        if not self._streamlink:
            raise NotAvailable("Streamlink is not installed")
        # Without the config file: it holds options that only the ttv.lol plugin knows, and "stdout".
        command = [self._streamlink, "--no-config", "--json", "--webbrowser=no"]
        if proxy:
            folders = [folder for folder in _plugin_dirs(self._config_path)
                       if os.path.isfile(os.path.join(folder, "twitch.py"))]
            if not folders:
                raise NotAvailable("the ttv.lol plugin for Streamlink is missing")
            command += [f"--plugin-dir={folder}" for folder in folders] + [f"--twitch-proxy-playlist={proxy}"]
        answer = self._run([*command, f"https://twitch.tv/{login}"], timeout)
        streams = answer.get("streams")
        if not isinstance(streams, dict) or not streams:
            # Streamlink words a stream that is not there and one that Twitch refuses the same way. With a playlist
            # proxy it even means "no proxy answered", so only the plain call may call a channel offline.
            if "No playable streams" in str(answer.get("error")) and not proxy:
                raise Offline("Streamlink found no stream")
            raise Temporary("Streamlink found no stream")
        variants = [variant for name, stream in streams.items() if (variant := _named(name, stream)) is not None]
        if not variants:
            raise NotAvailable("there is no picture, only sound")
        variants.sort(key=lambda v: (not v.portrait, v.height, v.fps), reverse=True)
        return Session("ttv.lol" if proxy else "Streamlink", login, variants, "", time.time())

    def _run(self, command: list[str], timeout: float) -> dict:
        """The JSON that Streamlink prints."""
        if self._closed:
            raise Temporary("the player is ending")
        try:
            # No session or process group of its own: Dispatcharr stops a stream by killing the whole group.
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)
        except OSError:
            raise NotAvailable("Streamlink cannot be started") from None
        with self._lock:
            self._running.add(process)
            closed = self._closed
        try:
            if closed:
                process.kill()
            output = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Temporary("Streamlink gave no answer in time") from None
        finally:
            _end(process)
            with self._lock:
                self._running.discard(process)
        for printed in output:  # depending on its options Streamlink prints the JSON on stderr, behind its log
            text = printed.decode("utf-8", "replace")
            for start in re.finditer(r"^\{", text, re.MULTILINE):
                try:
                    answer = json.JSONDecoder().raw_decode(text, start.start())[0]
                except (ValueError, RecursionError):
                    continue
                if "streams" in answer or "error" in answer:
                    return answer
        if process.returncode == 2:
            raise NotAvailable("this Streamlink does not know one of the options")
        raise Temporary("Streamlink gave no usable answer")

    def close(self) -> None:
        """End running Streamlink processes."""
        with self._lock:
            self._closed = True
            running = list(self._running)
        for process in running:
            process.kill()


# --- helpers ---------------------------------------------------------------------------------

def _left(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _checked(login: str) -> str:
    login = login.strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{1,30}", login):
        raise NotAvailable("this is no channel name")
    return login


def _reason(code: str) -> str:
    """Twitch's codes for a refusal in words."""
    code = code.lower()
    if "geo" in code:
        return "not available in this country"
    if re.search("restrict|entitle|subscri", code):
        return "only for subscribers"
    return "Twitch does not allow it"


def _refusal(answer: HttpStatus, live: bool) -> Exception:
    """What it means that usher refuses a playlist.

    It explains itself in JSON: [{"error": "...", "error_code": "transcode_does_not_exist", "type": "error"}].
    """
    text = answer.body.decode("utf-8", "replace").lower()
    found = re.search(r'"error_code"\s*:\s*"([^"]*)"', text)
    code = found.group(1) if found else text[:300]
    if answer.status == 404 or "does_not_exist" in code:
        return Offline("not live") if live else NotAvailable("the recording is gone")
    if answer.status not in (401, 403, 451):
        return answer  # too many requests or trouble at Twitch: nothing about the channel
    if re.search("expired|signature|nauth|token", code):
        return Temporary("Twitch did not accept the access token")
    return NotAvailable(f"{_reason(code)} (HTTP {answer.status})")


def _end(process: subprocess.Popen) -> None:
    """Never wait for Streamlink: something it started may keep its output open."""
    if process.poll() is None:
        process.kill()
        try:
            process.wait(1)
        except subprocess.TimeoutExpired:
            pass
    for pipe in (process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()


# Streamlink names the qualities but gives neither size nor bandwidth; these are Twitch's usual ones (Mbit/s).
_USUAL_MBPS = ((1440, 9.0), (1080, 8.0), (900, 6.0), (720, 3.5), (480, 1.5), (360, 0.7), (0, 0.3))


def _named(name: str, stream: object) -> Variant | None:
    found = re.fullmatch(r"(\d{3,4})p(\d{0,3})(_portrait|_alt)?", name)
    url = stream.get("url") if isinstance(stream, dict) else None
    if not found or not isinstance(url, str) or not url.startswith(("https://", "http://")):
        return None
    name = f"{found.group(1)}p{found.group(3) or ''}" if found.group(2) == "30" else name  # as in play_hls
    height, fps = int(found.group(1)), float(found.group(2) or 30)
    long, short = round(height * 8 / 9) * 2, round(height * 9 / 32) * 2
    mbps = next(rate for lines, rate in _USUAL_MBPS if height >= lines)
    if height >= 720 and fps <= 30:
        mbps *= 0.7
    return Variant(name, name, short if found.group(3) == "_portrait" else long, height, fps, mbps, "", url)


# --- settings ----------------------------------------------------------------------------------

def _config_values(config_path: str, key: str) -> list[str]:
    """All values of an option in a Streamlink config, comma lists taken apart."""
    values: list[str] = []
    try:
        with open(config_path, encoding="utf-8", errors="replace") as file:
            for line in file:
                name, _, value = line.strip().partition("=")
                if name.strip() == key:
                    values += [part.strip() for part in value.split(",") if part.strip()]
    except OSError:
        pass
    return values


def _plugin_dirs(config_path: str) -> list[str]:
    return _config_values(config_path, "plugin-dir") + _config_values(config_path, "plugin-dirs")


def _addresses(entries: object) -> list[str]:
    """The usable ones of a list of HTTP proxies."""
    proxies: list[str] = []
    for entry in entries if isinstance(entries, list) else []:
        address = entry.strip() if isinstance(entry, str) else ""
        address = address if "://" in address else f"http://{address}"
        try:
            read_proxy(address)
        except HttpProxyError:
            continue
        address = address.rstrip("/")
        if address not in proxies:
            proxies.append(address)
    return proxies


def player_settings(data_dir: str, config_path: str) -> dict:
    """What the player has to know from the plugin's settings. Never raises; unusable entries are left out.

    adblock           bridge ads with another source (default True)
    http_proxies      own HTTP proxies, "http://[user:password@]host:port"
    public_proxies    HTTP proxies of ttv.lol for ad breaks, written the same way
    playlist_proxies  entries of twitch-proxy-playlist, for open_with_streamlink()
    live_edge         segments behind live at the start (hls-live-edge)
    behind            seconds behind the newest data at which Dispatcharr lets a new viewer start
    """
    try:
        with open(os.path.join(data_dir, SETTINGS_FILE), encoding="utf-8") as file:
            stored = json.loads(file.read(100_000))
    except (OSError, ValueError, RecursionError):
        stored = None
    if not isinstance(stored, dict):
        stored = {}
    edge = LIVE_EDGE
    for value in _config_values(config_path, "hls-live-edge")[-1:]:
        if value.isdecimal() and 1 <= int(value[:4]) <= 100:
            edge = int(value[:4])
    behind = stored.get("behind")
    return {"adblock": stored.get("adblock") is not False, "http_proxies": _addresses(stored.get("http_proxies")),
            "public_proxies": _addresses(stored.get("public_proxies")),
            "playlist_proxies": _config_values(config_path, "twitch-proxy-playlist"), "live_edge": edge,
            "behind": float(behind) if isinstance(behind, int | float) and 0 <= behind <= 600 else BEHIND}
