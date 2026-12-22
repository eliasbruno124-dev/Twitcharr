"""HTTP requests that end in time and stay small.

`requests` applies its timeout to every single read: a server that sends one
byte now and then, or never stops sending, holds the caller for as long as it
likes, and with it the live check that waits for the answer. `request` counts
everything against one limit (name lookup, connection, headers, body) and
reads no more than `max_bytes`.

Redirects are not followed unless asked for: a media server that redirects to
https would turn a POST into a GET and hand the API key to another address.
"""

from __future__ import annotations

import re
import socket
import threading
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPException
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.exceptions import HTTPError

MAX_BYTES = 2_000_000
CHUNK_BYTES = 16_384


class TooLarge(requests.RequestException):
    """The answer is larger than the caller accepts."""


class _Watched:
    """A connection that the thread using it can be separated from."""

    def connect(self) -> None:
        worker = threading.current_thread()
        if isinstance(worker, _Worker):
            worker.connections.append(self)
        super().connect()
        if getattr(worker, "abandoned", False):
            self.close()
            raise TimeoutError("connected too late")


class _HTTPConnection(_Watched, HTTPConnection):
    pass


class _HTTPSConnection(_Watched, HTTPSConnection):
    pass


class _Adapter(HTTPAdapter):
    """Reads every answer up to a size limit and remembers its connections, so that they can be cut off."""

    max_bytes = MAX_BYTES

    def __init__(self) -> None:
        self.connections: deque[Any] = deque(maxlen=16)
        super().__init__(pool_connections=4, pool_maxsize=2)

    def get_connection_with_tls_context(self, *args, **kwargs):
        pool = super().get_connection_with_tls_context(*args, **kwargs)
        pool.ConnectionCls = _HTTPSConnection if pool.scheme == "https" else _HTTPConnection
        return pool

    def send(self, request, **kwargs) -> requests.Response:
        kwargs["stream"] = True  # and read here, where the size is counted
        response = super().send(request, **kwargs)
        body = bytearray()
        try:
            for chunk in response.iter_content(CHUNK_BYTES):
                body += chunk
                if len(body) > self.max_bytes:
                    raise TooLarge(f"answer larger than {self.max_bytes} bytes", response=response)
        except BaseException:
            response.close()
            raise
        response._content = bytes(body)  # what `content`, `text` and `json()` read from
        return response


class Session(requests.Session):
    """Keeps connections open between requests. For one request at a time."""

    def __init__(self) -> None:
        super().__init__()
        self.adapter = _Adapter()
        self.mount("https://", self.adapter)
        self.mount("http://", self.adapter)

    def cut(self) -> None:
        """End whatever another thread is still waiting for on this session."""
        for connection in list(self.adapter.connections):
            try:
                # Closing would not wake a waiting read. The plain socket method, because
                # SSLSocket.shutdown() discards the TLS state the other thread is using.
                socket.socket.shutdown(connection.sock, socket.SHUT_RDWR)
            except (AttributeError, OSError, TypeError, ValueError):
                pass


class SessionPool:
    """Sessions for threads that work side by side: each keeps its connection open for the next request."""

    def __init__(self) -> None:
        self._idle: list[Session] = []

    @contextmanager
    def session(self) -> Iterator[Session]:
        session = self._idle.pop() if self._idle else Session()
        try:
            yield session
        finally:
            self._idle.append(session)


class _Worker(threading.Thread):
    def __init__(self, call, connections: deque[Any]) -> None:
        super().__init__(name="twitcharr-request", daemon=True)
        self.call = call
        self.connections = connections
        self.abandoned = False
        self.response: requests.Response | None = None
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self.response = self.call()
        except BaseException as exc:  # noqa: BLE001 - raised again in the thread that asked
            self.error = exc


def request(
    method: str,
    url: str,
    *,
    seconds: float,
    max_bytes: int = MAX_BYTES,
    session: requests.Session | None = None,
    allow_redirects: bool = False,
    **kwargs,
) -> requests.Response:
    """The complete answer within `seconds`, or a `requests.RequestException`.

    Takes the arguments of `requests.request` except `timeout` and `stream`.
    """
    http = session if session is not None else Session()
    adapter = getattr(http, "adapter", None)
    if adapter is not None:
        adapter.max_bytes = max_bytes
    # Well below the whole: a name with an unreachable first address (IPv6 without a route) must
    # leave time for the next one.
    timeout = (min(max(seconds / 3, 1.5), 4.0), seconds)
    # A thread, because nothing else can interrupt a name lookup.
    worker = _Worker(lambda: http.request(method, url, timeout=timeout, allow_redirects=allow_redirects, **kwargs),
                     adapter.connections if adapter is not None else deque(maxlen=1))
    worker.start()
    worker.join(max(0.0, seconds))
    if worker.is_alive():
        worker.abandoned = True
        if adapter is not None:
            http.cut()
        raise requests.Timeout(f"no complete answer within {seconds:g} s")
    if session is None:
        http.close()
    if isinstance(worker.error, (OSError, ValueError, HTTPException, HTTPError)) and \
            not isinstance(worker.error, requests.RequestException):
        # requests passes some on as they are, such as those of a password it cannot encode.
        raise requests.RequestException(type(worker.error).__name__) from worker.error
    if worker.error is not None:
        raise worker.error
    return worker.response


def reason(exc: BaseException) -> str:
    """Why a request failed, in a few words. Exception texts carry the full address, with keys and passwords."""
    if isinstance(exc, TooLarge):
        return "answer too large"
    if isinstance(exc, requests.exceptions.SSLError):
        return "TLS certificate not accepted"
    if isinstance(exc, requests.Timeout):
        return "no answer in time"
    if isinstance(exc, requests.exceptions.ProxyError):
        refusal = re.search(r"Tunnel connection failed: (\d{3})", str(exc))
        if refusal and refusal.group(1) == "407":
            return "the proxy wants another user name or password"
        return f"the proxy refuses the connection ({refusal.group(1)})" if refusal else "no connection to the proxy"
    if isinstance(exc, requests.ConnectionError):
        text = str(exc)
        if "NameResolution" in text or "getaddrinfo" in text or "Name or service not known" in text:
            return "host name not found"
        return "connection refused" if "refused" in text else "connection failed"
    if isinstance(exc, requests.exceptions.ChunkedEncodingError):
        return "the connection broke off"
    if isinstance(exc, (requests.exceptions.InvalidURL, requests.exceptions.MissingSchema,
                        requests.exceptions.InvalidSchema)):
        return "not a valid address"
    if isinstance(exc, ValueError):
        return "unreadable answer"
    return type(exc).__name__
