"""HTTP for the player: open connections, proxies, and a time limit that covers everything.

`timeout` is the time for the whole request: name lookup, connection, proxy, TLS, headers and body. A server that
sends one byte a second or a proxy that never answers cannot hold up the player for longer.

Connections stay open between requests (measured December 2026: a segment took 0.9 instead of 3.0 s, a playlist
0.09 instead of 0.29 s). A segment is never handed on in part: what is missing is loaded with a second request.

Only the standard library. No exception text names an address, a proxy or its password, so callers may log it.
"""
from __future__ import annotations

import base64
import errno
import http.client
import io
import json
import re
import select
import socket
import ssl
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

# A current desktop browser: Twitch refuses the access token to unknown clients at times.
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:157.0) Gecko/20100101 Firefox/157.0"
IDLE_SECONDS = 25.0  # Twitch's servers close an idle connection after 30 s
IDLE_PER_TARGET = 4
# A request over a connection that was open already gets this long for its first byte. The network may have dropped
# the connection without telling us; a new one then has the rest of the time.
REUSE_PATIENCE = 2.0
TICK = 0.2  # a waiting request looks this often whether it was cancelled
NAME_FRESH = 300.0
NAME_RETRY = 30.0  # after a failed lookup the old addresses are used this long before asking again
NAME_PATIENCE = 0.5  # how long a lookup may take when there are old addresses to go on with
FAMILY_SECONDS = 600.0  # so long IPv6 comes last after it did not get through but IPv4 did (or the other way round)
NAME_AGAIN = 1.5  # a lost DNS packet costs 5 s in the C library; a second lookup beside it usually answers at once
MAX_LOOKUPS = 3
# Some names answer with one address at a time, in turn, and its server may be dead: both public proxies share three
# servers, one of them did not answer at all (measured December 2026). So while no connection stands, the next address is
# tried beside the first one, and the name is looked up again.
DIAL_SECONDS = 0.4
DIAL_TICK = 0.05
MOST_DIALS = 6
ADDRESS_SECONDS = 3600.0  # so long an address stays known after it was in an answer
MOST_KNOWN = 32  # per name, the latest ones
BAD_SECONDS = 300.0  # so long one that did not work comes last
MAX_REDIRECTS = 3
MAX_RESUMES = 4
CHUNK = 65536
ERROR_BODY = 8192
WRONG_LOGIN = "the proxy wants another user name or password"


class HttpError(OSError):
    """No usable answer. The text is safe to log."""


class HttpTimeout(HttpError, TimeoutError):
    """The time for the whole request is over."""


class HttpCancelled(HttpError):
    """`Progress.cancelled` was set, or the client was closed."""


class HttpProxyError(HttpError):
    """The proxy did not pass the request on. Says nothing about the server behind it."""


class HttpStatus(HttpError):
    """The server answered with something other than success."""

    def __init__(self, status: int, body: bytes = b""):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.body = body  # its first bytes: Twitch explains there why it refuses a stream


@dataclass
class Progress:
    """State of a running download. The download fills it; whoever started it may set `cancelled`."""

    bytes: int = 0
    size: int = 0  # as announced by the server, 0 = unknown
    first: float | None = None  # when the first byte of the body arrived
    cancelled: bool = False


class _Dead(OSError):
    """A kept-open connection turned out to be gone."""


class _Limits:
    """The time left for one request, checked wherever the request waits."""

    def __init__(self, clock: Callable[[], float], timeout: float, progress: Progress | None, closed: threading.Event):
        self.clock = clock
        self.deadline = clock() + timeout
        self.progress = progress
        self.closed = closed
        self.step = "name lookup"

    def left(self) -> float:
        if self.closed.is_set() or self.progress is not None and self.progress.cancelled:
            raise HttpCancelled("cancelled")
        left = self.deadline - self.clock()
        if left <= 0:
            raise HttpTimeout(f"timed out ({self.step})")
        return left

    def tick(self) -> float:
        return min(TICK, self.left())


# --- name lookup -----------------------------------------------------------------

Address = tuple[int, tuple]  # family, socket address


@dataclass
class _Name:
    addresses: dict[Address, float] = field(default_factory=dict)  # and when an answer had them last
    until: float = 0.0  # fresh until then
    running: int = 0
    asked: float = 0.0
    failures: int = 0


class _Names:
    """Name lookups that cannot hold up a request, and what is known about the addresses.

    getaddrinfo() knows no time limit and blocks for up to 10-20 s when a DNS server does not answer. It runs in a
    thread of its own; the request waits only as long as its time allows, or goes on with the addresses of earlier
    lookups.
    """

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._changed = threading.Condition()
        self._names: dict[tuple[str, int], _Name] = {}
        self._worked: dict[Address, float] = {}  # when it did last
        self._failed: dict[Address, float] = {}
        self._avoided: dict[int, float] = {}  # address family -> until when

    def find(self, host: str, port: int, limits: _Limits) -> None:
        """Wait until there are addresses."""
        with self._changed:
            name = self._names.setdefault((host, port), _Name())
            begun, failures = self._clock(), name.failures
            while not (name.addresses and self._clock() < name.until):
                now = self._clock()
                failed = name.failures > failures
                if name.addresses and (failed or now - begun >= NAME_PATIENCE):
                    name.until = now + NAME_RETRY
                    break
                if failed and not name.running:
                    raise HttpError("server name not found")
                if not name.running or now - name.asked >= NAME_AGAIN and name.running < MAX_LOOKUPS:
                    self._start(host, port, name)
                self._changed.wait(limits.tick())

    def again(self, host: str, port: int, since: float) -> bool:
        """Look the name up once more, unless that was done after `since`. False = no answer is on its way."""
        with self._changed:
            name = self._names[host, port]
            if not name.running and name.asked < since:
                self._start(host, port, name)
            return name.running > 0

    def next(self, host: str, port: int, tried: list[Address]) -> Address | None:
        """The address to try now: one that worked comes first. Those that failed a short time ago come last and take
        turns: after an outage of the line all of them have, and no more than `MOST_DIALS` are tried at a time."""
        with self._changed:
            now = self._clock()
            left = {address: (self._avoided.get(address[0], 0.0) > now,
                              self._failed[address] if self.failed(address) else 0.0,
                              -self._worked.get(address, 0.0), -seen)
                    for address, seen in self._names[host, port].addresses.items() if address not in tried}
            return min(left, key=lambda address: left[address], default=None)

    def failed(self, address: Address) -> bool:
        moment = self._failed.get(address)
        return moment is not None and self._clock() - moment < BAD_SECONDS

    def rate(self, address: Address, good: bool) -> None:
        with self._changed:
            (self._failed if good else self._worked).pop(address, None)
            (self._worked if good else self._failed)[address] = self._clock()

    def avoid(self, families: set[int]) -> None:
        """A container often has IPv6 addresses but no way out: do not find that out again for every server."""
        with self._changed:
            self._avoided.update(dict.fromkeys(families, self._clock() + FAMILY_SECONDS))

    def _start(self, host: str, port: int, name: _Name) -> None:
        name.asked = self._clock()
        try:
            threading.Thread(target=self._ask, args=(host, port, name), name="twitcharr-dns", daemon=True).start()
            name.running += 1  # _ask() waits for the lock before it counts down again
        except RuntimeError:
            if not name.addresses and not name.running:
                raise HttpError("no thread for the name lookup") from None

    def _ask(self, host: str, port: int, name: _Name) -> None:
        try:
            found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
                                       flags=socket.AI_ADDRCONFIG)  # no IPv6 where the machine has none
        except (OSError, UnicodeError):
            found = []
        with self._changed:
            now = self._clock()
            name.running -= 1
            if found:
                name.addresses.update(dict.fromkeys(((item[0], item[4]) for item in found), now))
                for address in sorted(name.addresses, key=lambda known: -name.addresses[known])[MOST_KNOWN:]:
                    del name.addresses[address]
                name.until = now + NAME_FRESH
                for known in (name.addresses, self._worked, self._failed):
                    for address in [address for address, moment in known.items() if now - moment >= ADDRESS_SECONDS]:
                        del known[address]
            else:
                name.failures += 1
            self._changed.notify_all()


# --- one connection ----------------------------------------------------------------

@dataclass(frozen=True)
class _Route:
    """Where a request goes; connections are kept open per route."""

    secure: bool
    host: str
    port: int
    proxy: tuple[str, int, str] | None = field(default=None, repr=False)  # host, port, Proxy-Authorization

    @property
    def authority(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port == (443 if self.secure else 80) else f"{host}:{self.port}"


class _Reader(io.BufferedReader):
    """Belongs to the connection, not to one answer: http.client flushes and closes it after each of them."""

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


class _Socket(io.RawIOBase):
    """The bytes from the socket as http.client reads them, within the limits of the current request."""

    def __init__(self, link: _Link):
        self.link = link

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        link = self.link
        while True:
            wait = link.limits.tick()
            if link.patience is not None:
                rest = link.patience - link.limits.clock()
                if rest <= 0:
                    raise _Dead("no answer over an open connection")
                wait = min(wait, rest)
            link.sock.settimeout(max(0.001, wait))
            try:
                count = link.sock.recv_into(buffer)
            except TimeoutError:
                continue
            link.patience = None
            return count


class _Link:
    """One connection to a server, direct or through a proxy."""

    def __init__(self, sock: socket.socket, limits: _Limits, address: Address | None = None):
        self.sock = sock
        self.limits = limits
        self.address = address
        self.patience: float | None = None  # until then the first byte has to arrive
        self.idle_since = 0.0
        self.reader = _Reader(_Socket(self), CHUNK)

    def makefile(self, *_args) -> _Reader:
        return self.reader

    def ask(self, limits: _Limits, method: str, target: str, headers: dict[str, str], body: bytes = b"",
            kept: bool = False) -> http.client.HTTPResponse:
        """Send a request and read the head of the answer. `kept`: the connection was open already."""
        self.limits = limits
        self.patience = limits.clock() + min(REUSE_PATIENCE, limits.left() * 0.4) if kept else None
        lines = [f"{method} {target} HTTP/1.1", *(f"{name}: {value}" for name, value in headers.items())]
        self.sock.settimeout(limits.left())
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
        response = http.client.HTTPResponse(self, method=method)
        response.begin()
        return response

    def usable(self) -> bool:
        """Nothing may arrive on an idle connection; if something does, it is the server closing it."""
        poll = select.poll()
        poll.register(self.sock, select.POLLIN)
        return not poll.poll(0)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# --- the client ----------------------------------------------------------------------

class Http:
    """HTTP client for several threads at once."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._names = _Names(clock)
        self._lock = threading.Lock()
        self._idle: dict[_Route, list[_Link]] = {}
        self._closed = threading.Event()
        self._tls: ssl.SSLContext | None = None
        self._environment = getproxies_environment()

    def get(self, url: str, *, timeout: float, via: str = "", headers: dict | None = None, limit: int = 64_000_000,
            progress: Progress | None = None, first: int = 0) -> bytes:
        """The whole answer, or an exception: never a part of it, unless only the `first` bytes are wanted.

        `via` is an HTTP proxy, "http://[user:password@]host:port"; without it the proxies of the environment
        (HTTPS_PROXY, NO_PROXY) apply. More than `limit` bytes are refused.
        """
        limits = _Limits(self._clock, timeout, progress, self._closed)
        for _ in range(MAX_REDIRECTS + 1):
            answer = self._load(limits, "GET", url, via, headers or {}, b"", limit, first)
            if isinstance(answer, bytes):
                return answer
            target = urljoin(url, answer.location)
            if url.startswith("https:") and not target.startswith("https:"):
                raise HttpError("redirected to an insecure address")
            url = target
        raise HttpError("too many redirects")

    def post_json(self, url: str, payload, *, timeout: float, headers: dict | None = None, via: str = "") -> object:
        """Send `payload` as JSON and return the decoded answer. Only for requests that may be repeated."""
        limits = _Limits(self._clock, timeout, None, self._closed)
        body = json.dumps(payload).encode()
        answer = self._load(limits, "POST", url, via, {"Content-Type": "application/json", **(headers or {})}, body,
                            4_000_000)
        if not isinstance(answer, bytes):
            raise HttpStatus(answer.status)
        try:
            return json.loads(answer)
        except (ValueError, RecursionError):
            raise HttpError("the answer is not JSON") from None

    def close(self) -> None:
        """Close all connections; running requests end within a moment."""
        self._closed.set()
        with self._lock:
            links = [link for idle in self._idle.values() for link in idle]
            self._idle.clear()
        for link in links:
            link.close()

    # one request ---------------------------------------------------------------------

    def _load(self, limits: _Limits, method: str, url: str, via: str, headers: dict, body: bytes,
              limit: int, first: int = 0) -> bytes | _Redirect:
        route, target, path = self._route(url, via)
        text = method == "POST" or path.endswith((".m3u8", ".json"))
        headers = {"Host": route.authority, "User-Agent": USER_AGENT, "Accept": "*/*",
                   "Accept-Encoding": "gzip" if text else "identity", **headers}
        if body:
            headers["Content-Length"] = str(len(body))
        if route.proxy is not None and not route.secure and route.proxy[2]:
            headers["Proxy-Authorization"] = route.proxy[2]
        if any(re.search(r"[\r\n\0]", f"{name}{value}") for name, value in headers.items()):
            raise HttpError("unusable header")
        have = bytearray()
        total = 0
        for _ in range(MAX_RESUMES + 1):
            headers.pop("Range", None)
            if have:
                headers["Range"] = f"bytes={len(have)}-"
            elif first:
                headers["Range"] = f"bytes=0-{first - 1}"
            link, response = self._send(limits, route, method, target, headers, body)
            limits.step = "download"
            keep = False
            try:
                if response.status == 407 and route.proxy is not None:
                    raise HttpProxyError(WRONG_LOGIN)
                if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                    self._explanation(response)
                    keep = _finished(response)
                    return _Redirect(response.status, response.getheader("Location") or "")
                size = response.length or 0
                skip = 0
                if have and response.status == 206 and _range_start(response) == len(have):
                    size += len(have)
                elif response.status == 200:
                    skip = len(have)  # the server ignored the range and starts again
                if response.status not in (200, 206) or response.status == 206 and not have and not first:
                    explanation = self._explanation(response)
                    keep = _finished(response)
                    raise HttpStatus(response.status, explanation)
                if size > limit:
                    raise HttpError("the answer is too large")
                if have and (size != total or response.status == 206 and _range_start(response) != len(have)):
                    have, skip = bytearray(), 0  # another file: from the start
                    if response.status == 206:
                        continue
                total = size
                if self._read(limits, response, have, skip, limit, first):
                    keep = _finished(response)
                    return bytes(have[:first or None])
            except (HttpTimeout, HttpCancelled):
                self._names.rate(link.address, good=False)  # perhaps another server of the network does better
                raise
            except HttpError:
                raise
            except (OSError, ValueError, zlib.error, http.client.HTTPException):
                limits.left()  # the connection broke: load the rest, if there is time
            finally:
                self._give_back(route, link, keep)
            if text or first or _coding(response) != "identity":
                have = bytearray()  # a playlist may have moved on, and a range counts compressed bytes
        raise HttpError("the answer broke off")

    def _read(self, limits: _Limits, response: http.client.HTTPResponse, have: bytearray, skip: int,
              limit: int, first: int) -> bool:
        """Append the body, or its `first` bytes, to `have`; False if the connection ended before that."""
        progress = limits.progress
        coding = _coding(response)
        if coding not in ("identity", "gzip", "x-gzip"):
            raise HttpError("unknown content encoding")
        unpack = zlib.decompressobj(16 + zlib.MAX_WBITS) if coding != "identity" else None
        expected = response.length
        if progress is not None:
            progress.size = len(have) - skip + expected if expected is not None else 0
            progress.bytes = len(have)
        received = 0
        while expected is None or received < expected:
            chunk = response.read1(CHUNK)
            if not chunk:
                break
            received += len(chunk)
            if progress is not None and progress.first is None:
                progress.first = self._clock()
            if skip:
                skip, chunk = max(0, skip - len(chunk)), chunk[skip:]
            if unpack is not None:
                chunk = unpack.decompress(chunk, limit - len(have) + 1)
            have += chunk
            if len(have) > limit:
                raise HttpError("the answer is too large")
            if progress is not None:
                progress.bytes = len(have)
            if first and len(have) >= first:
                return True  # some servers send the whole file anyway
        return (expected is None or received == expected) and (unpack is None or unpack.eof)

    @staticmethod
    def _explanation(response: http.client.HTTPResponse) -> bytes:
        """The first bytes of an answer that is not a success. Reading them keeps the connection usable."""
        data = bytearray()
        try:
            while len(data) < ERROR_BODY and (chunk := response.read1(ERROR_BODY - len(data))):
                data += chunk
            if _coding(response) in ("gzip", "x-gzip"):
                return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(bytes(data), ERROR_BODY)
        except (OSError, ValueError, zlib.error, http.client.HTTPException):
            pass
        return bytes(data)

    # connections -----------------------------------------------------------------------

    def _route(self, url: str, via: str) -> tuple[_Route, str, str]:
        """Route, request target and path of `url`."""
        if not re.fullmatch(r"https?://[\x21-\x7e]+", url):
            raise HttpError("unusable address")
        try:
            parts = urlsplit(url)
            secure = parts.scheme == "https"
            host, port = parts.hostname or "", parts.port or (443 if secure else 80)
        except ValueError:
            raise HttpError("unusable address") from None
        if not host:
            raise HttpError("unusable address")
        path = parts.path or "/"
        target = f"{path}?{parts.query}" if parts.query else path
        if not via:
            via = self._environment.get(parts.scheme) or self._environment.get("all") or ""
            if via and proxy_bypass_environment(host if parts.port is None else f"{host}:{port}", self._environment):
                via = ""
        route = _Route(secure, host, port, read_proxy(via) if via else None)
        if route.proxy is not None and not secure:
            target = f"http://{route.authority}{target}"
        return route, target, path

    def _send(self, limits: _Limits, route: _Route, method: str, target: str, headers: dict,
              body: bytes) -> tuple[_Link, http.client.HTTPResponse]:
        """Send the request over an open connection, or over a new one if there is none or it is dead."""
        limits.left()
        link = self._take(route)
        for kept in (True, False):
            if link is None:
                if kept:
                    continue
                link = self._connect(limits, route)
            limits.step = "answer"
            try:
                return link, link.ask(limits, method, target, headers, body, kept)
            except HttpError:
                if not kept:  # it takes connections but does not answer: another server of the network next time
                    self._names.rate(link.address, good=False)
                link.close()
                raise
            except (OSError, ValueError, http.client.HTTPException):
                link.close()
                link = None
                if kept:
                    self._drop(route)  # most likely the network has lost them all
                limits.left()
        raise HttpError("the connection broke before the answer")

    def _take(self, route: _Route) -> _Link | None:
        with self._lock:
            stale = self._sweep()
            idle = self._idle.get(route, [])
            link = None
            while idle and link is None:
                link = idle.pop()
                if not link.usable():
                    stale.append(link)
                    link = None
        for old in stale:
            old.close()
        return link

    def _drop(self, route: _Route) -> None:
        with self._lock:
            links = self._idle.pop(route, [])
        for link in links:
            link.close()

    def _give_back(self, route: _Route, link: _Link, keep: bool) -> None:
        with self._lock:
            stale = self._sweep()
            if keep and not self._closed.is_set() and len(self._idle.get(route, ())) < IDLE_PER_TARGET:
                link.idle_since = self._clock()
                self._idle.setdefault(route, []).append(link)
            else:
                stale.append(link)
        for old in stale:
            old.close()

    def _sweep(self) -> list[_Link]:
        """Take the connections that were idle for too long out of the list."""
        limit = self._clock() - IDLE_SECONDS
        stale = []
        for route, idle in list(self._idle.items()):
            stale += [link for link in idle if link.idle_since < limit]
            idle[:] = [link for link in idle if link.idle_since >= limit]
            if not idle:
                del self._idle[route]
        return stale

    def _connect(self, limits: _Limits, route: _Route) -> _Link:
        host, port = route.proxy[:2] if route.proxy else (route.host, route.port)
        limits.step = "name lookup"
        sock, address = self._dial(limits, host, port, route.proxy is not None)
        good = False
        try:
            if route.proxy is not None and route.secure:
                limits.step = "proxy"
                self._tunnel(limits, sock, route)
            if route.secure:
                limits.step = "TLS"
                sock = self._encrypt(limits, sock, route.host)
            good = True
            return _Link(sock, limits, address)
        except HttpError:
            raise
        except ssl.SSLCertVerificationError:
            raise HttpError("the certificate of the server is not valid") from None
        except (OSError, ValueError, http.client.HTTPException):
            if limits.step == "proxy":
                raise HttpProxyError("the proxy closed the connection") from None
            raise HttpError("the connection broke while it was set up") from None
        finally:
            self._names.rate(address, good)
            if not good:
                sock.close()

    def _dial(self, limits: _Limits, host: str, port: int, proxied: bool) -> tuple[socket.socket, Address]:
        """The first TCP connection that stands."""
        names = self._names
        names.find(host, port, limits)
        limits.step = "connection to the proxy" if proxied else "connection"
        tried: list[Address] = []
        dials: dict[int, tuple[socket.socket, Address]] = {}
        poll = select.poll()
        begun = after = refused = limits.clock()
        count = 0
        try:
            while True:
                now = limits.clock()
                if now >= after or not dials:
                    address = names.next(host, port, tried) if count < MOST_DIALS else None
                    if address is not None:
                        after = now if names.failed(address) else now + DIAL_SECONDS
                        tried.append(address)
                        sock = _begin(*address)
                        if sock is None:  # not even an attempt: neither counts, nor calls for another lookup
                            names.rate(address, good=False)
                        else:
                            count += 1
                            dials[sock.fileno()] = sock, address
                            poll.register(sock, select.POLLOUT)
                        continue
                    waiting = names.again(host, port, (begun + now) / 2 if dials else refused)  # less and less often
                    if not dials and not (waiting and now - refused < NAME_PATIENCE):
                        break
                for number, _ in poll.poll(min(limits.tick(), DIAL_TICK) * 1000):
                    sock, address = dials.pop(number)
                    poll.unregister(number)
                    if not sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                        silent = tried[:tried.index(address)]
                        names.avoid({other[0] for other in silent} - {address[0]})
                        for other in silent:
                            names.rate(other, good=False)
                        return sock, address
                    sock.close()
                    refused = now
                    names.rate(address, good=False)
        except HttpTimeout:
            for _, address in dials.values():
                names.rate(address, good=False)
            raise
        finally:
            for sock, _ in dials.values():
                sock.close()
        raise HttpProxyError("no connection to the proxy") if proxied else HttpError("no connection to the server")

    def _tunnel(self, limits: _Limits, sock: socket.socket, route: _Route) -> None:
        assert route.proxy is not None
        host = f"[{route.host}]" if ":" in route.host else route.host
        headers = {"Host": f"{host}:{route.port}"}
        if route.proxy[2]:
            headers["Proxy-Authorization"] = route.proxy[2]
        response = _Link(sock, limits).ask(limits, "CONNECT", f"{host}:{route.port}", headers)
        if response.status == 407:
            raise HttpProxyError(WRONG_LOGIN)
        if not 200 <= response.status < 300:
            raise HttpProxyError(f"the proxy refuses the connection (HTTP {response.status})")

    def _encrypt(self, limits: _Limits, sock: socket.socket, host: str) -> ssl.SSLSocket:
        with self._lock:
            if self._tls is None:
                self._tls = ssl.create_default_context()
                self._tls.set_alpn_protocols(["http/1.1"])
        secure = self._tls.wrap_socket(sock, server_hostname=host, do_handshake_on_connect=False)
        done = False
        try:
            while not done:
                secure.settimeout(limits.tick())
                try:
                    secure.do_handshake()
                    done = True
                except HttpError:
                    raise
                except TimeoutError:
                    pass  # not in one go: the handshake goes on where it stopped
            return secure
        finally:
            if not done:
                secure.close()


@dataclass(frozen=True)
class _Redirect:
    status: int
    location: str


def read_proxy(via: str) -> tuple[str, int, str]:
    """Host, port and Proxy-Authorization of "http://[user:password@]host:port". Raises HttpProxyError."""
    try:
        parts = urlsplit(via if "://" in via else f"http://{via}")
        host, port = parts.hostname or "", parts.port or 80
    except ValueError:
        raise HttpProxyError("unusable proxy address") from None
    if parts.scheme != "http":
        raise HttpProxyError("only HTTP proxies can be used")
    if not re.fullmatch(r"[A-Za-z0-9._-]+|[0-9a-fA-F:.]+", host):
        raise HttpProxyError("unusable proxy address")
    login = ""
    if parts.username is not None:
        pair = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
        login = "Basic " + base64.b64encode(pair.encode()).decode()
    return host, port, login


def _begin(family: int, address: tuple) -> socket.socket | None:
    """A connection that is being set up; None if that is not possible at all (no IPv6 on this machine)."""
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return None
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setblocking(False)
        if sock.connect_ex(address) in (0, errno.EINPROGRESS):
            return sock
    except OSError:
        pass
    sock.close()
    return None


def _finished(response: http.client.HTTPResponse) -> bool:
    """The answer was read to its end and the server keeps the connection open."""
    done = response.isclosed() if response.length is None else response.length == 0
    return done and not response.will_close


def _coding(response: http.client.HTTPResponse) -> str:
    return (response.getheader("Content-Encoding") or "identity").strip().lower()


def _range_start(response: http.client.HTTPResponse) -> int:
    match = re.match(r"bytes (\d+)-", response.getheader("Content-Range") or "")
    return int(match.group(1)) if match else -1
