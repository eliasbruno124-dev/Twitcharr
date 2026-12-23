"""HTTP for the player: open connections, proxies, and a time limit that covers everything.

`timeout` is the time for the whole request: name lookup, connection, proxy, TLS, headers and body. A server that
sends one byte a second or a proxy that never answers cannot hold up the player for longer.

Connections stay open between requests (measured December 2026: a segment took 0.9 instead of 3.0 s, a playlist
0.09 instead of 0.29 s). A segment is never handed on in part: what is missing is loaded with a second request.

Only the standard library. No exception text names an address, a proxy or its password, so callers may log it.
"""
from __future__ import annotations

import base64
import contextlib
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
from functools import partial
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

# A current desktop browser: Twitch refuses the access token to unknown clients at times.
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:157.0) Gecko/20100101 Firefox/157.0"
IDLE_SECONDS = 25.0  # Twitch's servers close an idle connection after 30 s
IDLE_PER_TARGET = 4
# A request over a connection that was open already gets this long for its first byte. The network may have dropped
# the connection without telling us; a new one then has the rest of the time.
REUSE_PATIENCE = 2.0
# A server that is silent for so long after it took a connection comes last for the requests that begin now. This one
# goes on waiting for it.
DOUBT_SECONDS = 2.0
DOUBT_AGAIN = 0.2  # the same after an open connection to it has just gone silent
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
MOST_DIALS = 6  # at a time
# When none of them has answered by then, the next ones have their turn, or the same again. The kernel repeats a request
# for a connection after 1, 3 and 7 s only: a line that was gone for a moment would have been back for a while.
ROUND_SECONDS = 2.0
# A server that takes the connection but does not get ready for so long is left when there is another one. When all of
# them are slow (a proxy far away in the evening), the next one gets more time.
SET_UP_SECONDS = 3.0
MOST_PATIENCE = 10.0
# An answer that stops in the middle goes on over a new connection after this time. After an outage the server sends the
# next bytes only as much later as the outage took, and never if the router has forgotten the connection.
STALL_SECONDS = 3.0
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
    """Nothing comes over this connection any more. Another one may do better."""


class _Limits:
    """The time left for one request, checked wherever the request waits."""

    def __init__(self, clock: Callable[[], float], timeout: float, progress: Progress | None, closed: threading.Event):
        self.clock = clock
        self.deadline = clock() + timeout
        self.progress = progress
        self.closed = closed
        self.asked = clock()  # when the server that is at work now got its first word
        self.doubt: Callable[[], None] | None = None  # called when it is silent for DOUBT_SECONDS
        self.doubt_after = DOUBT_SECONDS
        self.step = "name lookup"
        self.until: float | None = None  # when this step is given up ...
        self.others: Callable[[], bool] = lambda: True  # ... if there is another way

    def left(self) -> float:
        if self.closed.is_set() or self.progress is not None and self.progress.cancelled:
            raise HttpCancelled("cancelled")
        now = self.clock()
        if now >= self.deadline:
            raise HttpTimeout(f"timed out ({self.step})")
        if self.doubt is not None and now >= self.asked + self.doubt_after:
            doubt, self.doubt = self.doubt, None
            doubt()
        if self.until is not None and now >= self.until and self.others():
            raise _Dead("no answer")
        return self.deadline - now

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
    patience: float = 0.0  # for a server that has taken the connection to get ready, if more than the usual one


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
        self._useless: set[Address] = set()  # of the failed ones those that took the connection first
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
            late = self._clock() - name.asked >= NAME_AGAIN
            if name.asked < since if not name.running else late and name.running < MAX_LOOKUPS:
                self._start(host, port, name)
            return name.running > 0

    def next(self, host: str, port: int, tried: list[Address]) -> Address | None:
        """The address to try now. IPv4 and IPv6 alternate, because one of them may lead nowhere. Of each, one that
        worked comes first. Those that failed a short time ago come last and take turns: after an outage of the line
        all of them have."""
        with self._changed:
            now = self._clock()
            families = [family for family, _ in tried]
            left = {address: (families.count(address[0]), self._avoided.get(address[0], 0.0) > now,
                              self._failed[address] if self._bad(address) else 0.0,
                              -self._worked.get(address, 0.0), -seen)
                    for address, seen in self._names[host, port].addresses.items() if address not in tried}
            return min(left, key=lambda address: left[address], default=None)

    def _bad(self, address: Address) -> bool:
        moment = self._failed.get(address)
        return moment is not None and self._clock() - moment < BAD_SECONDS

    def bad(self, address: Address) -> bool:
        with self._changed:
            return self._bad(address)

    def better(self, host: str, port: int) -> bool:
        """One is known that did not fail."""
        with self._changed:
            address = self.next(host, port, [])
            return address is not None and not self._bad(address)

    def silent(self, address: Address) -> bool:
        """It did not take a connection lately. If it does now, that is good news."""
        with self._changed:
            return self._bad(address) and address not in self._useless

    def useless(self, address: Address) -> bool:
        """It took a connection lately and then was no help. It would win every race against a good one that is farther
        away."""
        with self._changed:
            return self._bad(address) and address in self._useless

    def rate(self, address: Address, good: bool, connected: bool = False) -> None:
        with self._changed:
            (self._failed if good else self._worked).pop(address, None)
            (self._worked if good else self._failed)[address] = self._clock()
            (self._useless.add if connected and not good else self._useless.discard)(address)

    def unsure(self, host: str, port: int, address: Address) -> None:
        """Those that are fine come before it, but not those that failed. Perhaps the name server knows another one."""
        with self._changed:
            self._worked[address] = -self._clock()  # negative = when it fell silent
        self.again(host, port, self._clock())

    def hushed(self, address: Address) -> bool:
        """unsure() was the last thing that was said about it."""
        with self._changed:
            return self._worked.get(address, 0.0) < 0

    def doubt(self, host: str, port: int, address: Address) -> None:
        """It has taken a connection and is silent. Perhaps the name server knows another one."""
        self.rate(address, good=False, connected=True)
        self.again(host, port, self._clock())

    def patience(self, host: str, port: int) -> float:
        with self._changed:
            return max(SET_UP_SECONDS, self._names[host, port].patience)

    def took(self, host: str, port: int, seconds: float | None) -> None:
        """So long a server needed to get ready. None = it was left before that."""
        with self._changed:
            needed = self.patience(host, port) if seconds is None else seconds
            self._names[host, port].patience = min(1.5 * needed, MOST_PATIENCE)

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
                    for address in [address for address, moment in known.items()
                                    if now - abs(moment) >= ADDRESS_SECONDS]:
                        del known[address]
                self._useless &= self._failed.keys()
            else:
                name.failures += 1
            self._changed.notify_all()


@dataclass(eq=False)
class _Dial:
    """A connection that is being set up."""

    sock: socket.socket
    address: Address
    begun: float


class _Dials:
    """TCP connections to the servers of one name, set up beside each other.

    next() returns the first one that stands. It may turn out to be of no use, so the others go on until close().
    """

    def __init__(self, names: _Names, limits: _Limits, host: str, port: int):
        self._names = names
        self._limits = limits
        self._name = host, port
        self._poll = select.poll()
        self._open: dict[int, _Dial] = {}
        self._first: _Dial | None = None
        self._latest = 0.0  # when the last one was begun
        self._silent = False  # its server did not take connections lately
        self._begun = self._failed = limits.clock()
        self._dead: set[int] = set()  # address families nobody answered in
        self._useless: list[Address] = []
        # in this round
        self._tried: list[Address] = []
        self._count = 0

    @property
    def others(self) -> bool:
        """There is something to go on with if the last one is of no use."""
        return bool(self._open) or self._address() is not None

    def next(self) -> tuple[socket.socket, Address] | None:
        """The next connection that stands; None if no server takes one."""
        clock = self._limits.clock
        try:
            while True:
                now, address = clock(), self._address()
                # Each server gets a moment's start over the next one, but not if it did not answer lately. One that was
                # of no use waits for all others.
                waited = not self._open or now - self._latest >= DIAL_SECONDS
                if address is not None:
                    if (waited or self._silent and not self._names.useless(address)) and not self._ask(address, now):
                        self._start(address, now)
                        continue
                elif self._open and now - self._latest >= ROUND_SECONDS and not self._poll.poll(0):
                    self._next_round(now)
                    continue
                elif waited or self._silent:
                    since = (self._begun + now) / 2 if self._open else self._failed  # less and less often
                    waiting = self._names.again(*self._name, since)
                    if not self._open and not (waiting and now - self._failed < NAME_PATIENCE):
                        return None
                for number, _ in self._poll.poll(min(self._limits.tick(), DIAL_TICK) * 1000):
                    dial = self._end(number)
                    if not dial.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                        self._judge()
                        self._names.avoid(self._dead - {dial.address[0]})
                        return dial.sock, dial.address
                    dial.sock.close()
                    self._missed(dial.address)
        except HttpError:
            self._judge()
            raise

    def drop(self, address: Address) -> None:
        """The connection that stood was of no use."""
        self._useless.append(address)
        self._failed = self._limits.clock()

    def close(self) -> None:
        for number in list(self._open):
            self._end(number).sock.close()

    def _address(self) -> Address | None:
        return self._names.next(*self._name, self._tried) if self._count < MOST_DIALS else None

    def _ask(self, address: Address, now: float) -> bool:
        """No better one than this is known, and it failed lately: the name server may list others by now. One that was of
        no use waits a moment for the answer (True)."""
        return (self._names.bad(address) and self._names.again(*self._name, self._begun)
                and self._names.useless(address) and now - self._begun < NAME_PATIENCE)

    def _start(self, address: Address, now: float) -> None:
        self._tried.append(address)
        silent = self._names.silent(address)
        sock = _begin(*address)
        if sock is None:  # this machine has no way there: that was not even an attempt
            self._names.rate(address, good=False)
            self._dead.add(address[0])
            return
        dial = _Dial(sock, address, now)
        self._open[sock.fileno()] = dial
        self._poll.register(sock, select.POLLOUT)
        self._first = self._first or dial
        self._latest, self._silent = now, silent
        self._count += 1

    def _end(self, number: int) -> _Dial:
        self._poll.unregister(number)
        return self._open.pop(number)

    def _next_round(self, now: float) -> None:
        """Nobody has answered. The very first connection stays: on a slow line it may still come about."""
        self._judge()
        for number, dial in list(self._open.items()):
            if dial is not self._first:
                self._end(number).sock.close()
        self._tried, self._useless, self._count = self._useless, [], 0
        self._latest, self._silent = now, True

    def _judge(self) -> None:
        """Those that had their moment and did not answer."""
        now = self._limits.clock()
        for dial in self._open.values():
            if now - dial.begun >= DIAL_SECONDS:
                self._names.rate(dial.address, good=False)
                self._dead.add(dial.address[0])

    def _missed(self, address: Address) -> None:
        self._failed = self._limits.clock()
        self._names.rate(address, good=False)
        self._dead.add(address[0])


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

    @property
    def server(self) -> tuple[str, int]:
        """Where the connection goes."""
        return self.proxy[:2] if self.proxy else (self.host, self.port)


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
                    raise _Dead("nothing more arrives")
                wait = min(wait, rest)
            link.sock.settimeout(max(0.001, wait))
            try:
                count = link.sock.recv_into(buffer)
            except TimeoutError:
                continue
            link.patience = link.limits.clock() + STALL_SECONDS
            return count


class _Link:
    """One connection to a server, direct or through a proxy."""

    def __init__(self, sock: socket.socket, limits: _Limits, address: Address):
        self.sock = sock
        self.limits = limits
        self.address = address
        self.patience: float | None = None  # until then the next byte has to arrive
        self.idle_since = 0.0
        self.used = False  # it has carried a request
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
        """Nothing may arrive on an idle connection; if something does, it is the server closing it. Only TLS itself may
        have something to say, above all right after the connection was set up (session tickets)."""
        poll = select.poll()
        poll.register(self.sock, select.POLLIN)
        if not poll.poll(0):
            return True
        if isinstance(self.sock, ssl.SSLSocket):
            self.sock.settimeout(0)
            try:
                self.sock.recv(1)
            except ssl.SSLWantReadError:
                return True
            except OSError:
                pass
        return False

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

    def prepare(self, url: str, *, timeout: float, via: str = "") -> Callable[[float], None]:
        """Set up a connection for a request that follows, while another one still runs. Returns what waits for it, so
        many seconds at most. If it does not come about, the request makes its own."""
        limits = _Limits(self._clock, timeout, None, self._closed)

        def connect() -> None:
            with contextlib.suppress(HttpError):
                route = self._route(url, via)[0]
                if not self._idle.get(route):
                    self._give_back(route, self._connect(limits, route), True)

        thread = threading.Thread(target=connect, name="twitcharr-connect", daemon=True)
        try:
            thread.start()
        except RuntimeError:  # no more threads
            return lambda seconds: None
        return thread.join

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
                    if response.status < 500:
                        keep = _finished(response)
                    elif route.proxy is None or not route.secure:  # what comes through a tunnel is not the proxy's
                        self._leave(limits, route, link.address)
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
                self._blame(limits, link.address)
                raise
            except HttpError:
                raise
            except (OSError, ValueError, zlib.error, http.client.HTTPException):
                pass
            finally:
                self._give_back(route, link, keep)
            self._leave(limits, route, link.address)
            limits.left()  # the connection broke: load the rest, if there is time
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
        for new in (False, True, True):
            if link is None:
                if not new:
                    continue
                link = self._connect(limits, route)
            kept = link.used  # not one from prepare()
            limits.step = "answer"
            if kept:
                limits.asked = self._clock()
            else:
                limits.doubt = partial(self._names.doubt, *route.server, link.address)
            try:
                response = link.ask(limits, method, target, headers, body, kept)
                link.used = True
                if not kept:
                    self._names.rate(link.address, good=True)  # not before: some take connections and are silent
                return link, response
            except HttpError:
                link.close()
                if not kept:
                    self._blame(limits, link.address)
                raise
            except (OSError, ValueError, http.client.HTTPException) as error:
                link.close()
                if not kept:
                    self._blame(limits, link.address)
                else:
                    self._drop(route)  # most likely the network has lost them all
                    if isinstance(error, _Dead):  # or its server hangs
                        self._names.unsure(*route.server, link.address)
                link = None
                limits.left()
            finally:
                limits.doubt = None
        raise HttpError("the connection broke before the answer")

    def _blame(self, limits: _Limits, address: Address) -> None:
        """It takes connections but does not answer, or breaks off: another server of the network next time. One whose
        request was cancelled at once can do nothing for it."""
        cancelled = limits.progress is not None and limits.progress.cancelled or self._closed.is_set()
        if not (cancelled and self._clock() - limits.asked < REUSE_PATIENCE):
            self._names.rate(address, good=False, connected=True)

    def _leave(self, limits: _Limits, route: _Route, address: Address) -> None:
        """Blame it, and use no other open connection to it either when a server is known that is fine."""
        self._blame(limits, address)
        if self._names.bad(address) and self._names.better(*route.server):
            self._drop(route, address)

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

    def _drop(self, route: _Route, address: Address | None = None) -> None:
        """Close the open connections, all of them or those to this address."""
        with self._lock:
            idle = self._idle.pop(route, [])
            kept = [link for link in idle if address not in (None, link.address)]
            if kept:
                self._idle[route] = kept
        for link in idle:
            if link not in kept:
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
        """A connection that is ready for a request. A server may take it and still be of no use (a proxy that refuses,
        a wrong certificate, silence): then the next one has its turn."""
        proxied = route.proxy is not None
        host, port = route.server
        limits.step = "name lookup"
        self._names.find(host, port, limits)
        failed = HttpProxyError("no connection to the proxy") if proxied else HttpError("no connection to the server")
        dials = _Dials(self._names, limits, host, port)
        try:
            while True:
                limits.step = "connection to the proxy" if proxied else "connection"
                found = dials.next()
                if found is None:
                    raise failed
                limits.asked = limits.clock()
                limits.doubt = partial(self._names.doubt, host, port, found[1])
                limits.doubt_after = DOUBT_AGAIN if self._names.hushed(found[1]) else DOUBT_SECONDS
                limits.until = limits.asked + max(self._names.patience(host, port), (limits.deadline - limits.asked) / 2)
                limits.others = lambda: dials.others
                try:
                    return self._set_up(limits, route, *found)
                except (HttpTimeout, HttpCancelled):
                    raise
                except HttpError as error:
                    failed = error
                    dials.drop(found[1])
                finally:
                    limits.doubt = limits.until = None
        finally:
            dials.close()

    def _set_up(self, limits: _Limits, route: _Route, sock: socket.socket, address: Address) -> _Link:
        """The proxy and TLS."""
        link = None
        try:
            if route.proxy is not None and route.secure:
                limits.step = "proxy"
                self._tunnel(limits, sock, address, route)
            if route.secure:
                limits.step = "TLS"
                sock = self._encrypt(limits, sock, route.host)
            link = _Link(sock, limits, address)
            self._names.took(*route.server, self._clock() - limits.asked)
            return link
        except (OSError, ValueError, http.client.HTTPException) as error:
            self._blame(limits, address)
            if isinstance(error, HttpError):
                raise
            if isinstance(error, ssl.SSLCertVerificationError):
                raise HttpError("the certificate of the server is not valid") from None
            silent = isinstance(error, _Dead)
            if silent:
                self._names.took(*route.server, None)
            if limits.step == "proxy":
                raise HttpProxyError("the proxy does not answer" if silent else "the proxy closed the connection"
                                     ) from None
            raise HttpError("the server does not answer" if silent else "the connection broke while it was set up"
                            ) from None
        finally:
            if link is None:
                sock.close()

    def _tunnel(self, limits: _Limits, sock: socket.socket, address: Address, route: _Route) -> None:
        assert route.proxy is not None
        host = f"[{route.host}]" if ":" in route.host else route.host
        headers = {"Host": f"{host}:{route.port}"}
        if route.proxy[2]:
            headers["Proxy-Authorization"] = route.proxy[2]
        response = _Link(sock, limits, address).ask(limits, "CONNECT", f"{host}:{route.port}", headers)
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
