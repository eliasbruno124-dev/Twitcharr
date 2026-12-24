"""Tests of the proxies Twitcharr can use, all in parallel and each within a fixed time.

  * `test_proxies(csv)`: does the address of each ttv.lol proxy answer at all?
  * `rank_playlist_proxies(csv, login)`: which of them return a playlist, best first.
  * `test_http_proxies(list)`: does playback work through these HTTP proxies, and from which country?

The ttv.lol proxies belong to strangers: whatever one of them sends, no more
than PROBE_BYTES are read, for no longer than the time limit.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import quote, urlencode

import requests

from . import web
from .player_types import Kind
from .twitch_api import TwitchClient

PROBE_TIMEOUT_S = 4.0
PROBE_BYTES = 64_000
PROBE_THREADS = 16
TUNNEL_TARGET = "https://gql.twitch.tv/"
# For one live session through one of the user's own proxies; the player waits just as long.
HTTP_PROXY_TIMEOUT_S = 8.0


def _probe(url: str, timeout: float, playlist: str = "") -> dict:
    """Ask one proxy for the address `playlist`, or whether it answers at all."""
    address, options = playlist or url, {}
    if url.lower().startswith("httpproxy://"):
        proxy = "http://" + url.split("://", 1)[1].strip("/")
        # Streamlink sends its Twitch API and playlist requests through this
        # proxy; a tunnelled request to Twitch shows whether it is usable.
        address, options = TUNNEL_TARGET, {"proxies": {"http": proxy, "https": proxy}}
    start = time.monotonic()
    try:
        resp = web.request("GET", address, seconds=timeout, max_bytes=PROBE_BYTES,
                           headers={"User-Agent": "Twitcharr-ProxyProbe"}, **options)
        ok = resp.status_code == 200 and resp.content.lstrip().startswith(b"#EXTM3U") if playlist else \
            resp.status_code < 500
    except web.TooLarge as exc:
        resp = exc.response
        ok = not playlist and resp.status_code < 500
    except requests.Timeout:
        return {"status": "timeout", "latency_ms": int(timeout * 1000)}
    except requests.RequestException as exc:
        return {"status": "error", "message": web.reason(exc)}
    return {
        "status": "ok" if ok else "error",
        "http_code": resp.status_code,
        "latency_ms": int((time.monotonic() - start) * 1000),
    }


def _addresses(proxy_servers_csv: str) -> list[str]:
    return [u.strip() for u in (proxy_servers_csv or "").split(",") if u.strip()]


def _without_login(url: str) -> str:
    """The address without user name and password."""
    scheme, separator, rest = url.rpartition("://")
    host, slash, path = rest.partition("/")
    return f"{scheme}{separator}{host.rpartition('@')[2]}{slash}{path}"


def test_proxies(proxy_servers_csv: str, *, timeout: float = PROBE_TIMEOUT_S) -> list[dict]:
    """Check whether each proxy URL answers. Runs in parallel; `url` comes back without credentials."""
    urls = _addresses(proxy_servers_csv)
    if not urls:
        return []
    with ThreadPoolExecutor(max_workers=min(PROBE_THREADS, len(urls))) as pool:
        results = list(pool.map(lambda url: {"url": _without_login(url), **_probe(url, timeout)}, urls))
    # Sort: working first (by latency), then failures.
    results.sort(key=lambda r: (
        0 if r.get("status") == "ok" else (1 if r.get("status") == "timeout" else 2),
        r.get("latency_ms", 99_999),
    ))
    return results


PROXY_RANK_BUCKET_MS = 250


def rank_playlist_proxies(proxy_servers_csv: str, login: str, *,
                          timeout: float = PROBE_TIMEOUT_S) -> list[dict]:
    """Probe each ttv.lol proxy with a real playlist request and rank them.

    streamlink-ttvlol uses the first proxy that returns a playlist and only
    then falls back to Twitch itself (with ads). A proxy that answers its
    root URL can still fail playlist requests, so the probe asks for the
    same ``/playlist/<login>.m3u8`` the plugin requests, for a channel that
    is live right now. Working proxies come first, fastest first; latencies
    within one bucket keep their configured order so the list does not flap.
    ``httpproxy://`` entries are checked with a tunnelled request to Twitch.
    ``[channel]`` templates cannot be probed and keep their place after the
    working proxies; failures go last.
    """
    urls = _addresses(proxy_servers_csv)
    if not urls or not login:
        return []

    def _one(index: int, url: str) -> dict:
        entry: dict[str, Any] = {"url": url, "index": index}
        lowered = url.lower()
        if lowered.startswith("httpproxy://"):
            return entry | _probe(url, timeout)
        if "[channel]" in url or not lowered.startswith(("http://", "https://")):
            return entry | {"status": "untested"}
        # Same URL as streamlink-ttvlol: it quotes the whole URL with
        # safe=":/", so the query string travels inside the path.
        # Proxies answer the plain form with HTTP 500.
        query = urlencode({
            "platform": "web", "allow_source": "true", "allow_audio_only": "true",
            "fast_bread": "true", "supported_codecs": "h264",
        })
        playlist = quote(f"{url.rstrip('/')}/playlist/{login.lower()}.m3u8?{query}", safe=":/")
        return entry | _probe(url, timeout, playlist)

    with ThreadPoolExecutor(max_workers=min(PROBE_THREADS, len(urls))) as pool:
        results = list(pool.map(lambda item: _one(*item), enumerate(urls)))

    def _key(r: dict):
        if r.get("status") == "ok":
            return (0, r.get("latency_ms", 0) // PROXY_RANK_BUCKET_MS, r["index"])
        if r.get("status") == "untested":
            return (1, 0, r["index"])
        return (2, 0, r["index"])

    results.sort(key=_key)
    return results


def test_http_proxies(proxies: list[tuple[str, Kind]], login: str = "") -> list[dict]:
    """Open a live session through each of these HTTP proxies, with the code the player uses.

    `proxies` are addresses, each with the player that the session claims to be.
    Returns for each proxy {"proxy": "host:port", "ok", "country", "seconds", "message"}.
    `country` is where Twitch saw the request coming from, which decides about
    the ads. `login` should be live; otherwise the channel with the most
    viewers is used. No credentials in the result.
    """
    if not proxies:
        return []
    from .play_http import Http, HttpError
    from .play_sources import NotAvailable, Offline, Temporary, Twitch

    http = Http()
    twitch = Twitch(http)

    def candidates() -> Iterator[str]:
        if login:
            yield login
        yield from TwitchClient().top_streams(3)

    def live_channel() -> tuple[str, str]:
        """A channel that can be opened without a proxy, so that a later failure is the proxy's. Or "" and why not."""
        player_type, platform = proxies[0][1]
        problem = "it named no live channel"
        try:
            for name in candidates():
                try:
                    twitch.open(name, player_type=player_type, platform=platform, timeout=HTTP_PROXY_TIMEOUT_S)
                    return name, ""
                except (NotAvailable, Offline) as exc:
                    problem = str(exc)
        except (HttpError, Temporary, RuntimeError) as exc:
            problem = str(exc)
        return "", f"Not tested, because Twitch gives no stream without a proxy either: {problem}"

    def probe(entry: tuple[str, Kind]) -> dict:
        proxy, (player_type, platform) = entry
        result = {"proxy": _without_login(proxy).split("://", 1)[-1].strip("/"),
                  "ok": False, "country": "", "seconds": 0.0, "message": problem}
        if channel:
            start = time.monotonic()
            try:
                session = twitch.open(channel, player_type=player_type, platform=platform, via=proxy,
                                      timeout=HTTP_PROXY_TIMEOUT_S)
                result.update(ok=True, country=session.country)
            except (HttpError, NotAvailable, Offline, Temporary) as exc:
                result["message"] = str(exc)
            result["seconds"] = round(time.monotonic() - start, 3)
        return result

    try:
        channel, problem = live_channel()
        with ThreadPoolExecutor(max_workers=min(PROBE_THREADS, len(proxies))) as pool:
            return list(pool.map(probe, proxies))
    finally:
        twitch.close()
        http.close()
