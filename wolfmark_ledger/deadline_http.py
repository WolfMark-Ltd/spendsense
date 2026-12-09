"""HTTP downloads bounded by one total deadline.

The stdlib ``urlopen(..., timeout=)`` is a per-operation socket timeout: a
peer that sends one byte before each read expires keeps the transfer open
indefinitely. :func:`urlopen` here treats ``timeout`` as a single wall-clock
budget for the whole transfer, including redirects, proxy tunnels, the TLS
handshake, the headers and the body. Every socket the request opens is
watched, and when the budget passes they are shut down so a blocked read
returns at once; reads after that raise :class:`TimeoutError` rather than
handing back a truncated body.
"""

from __future__ import annotations

import http.client
import socket
import threading
import time
import urllib.request
from typing import Any, Iterable


# The two live feeds may resolve concurrently. A resolver call can outlive its
# caller on platforms where getaddrinfo cannot be interrupted, so admit only a
# fixed number and fail fast while all slots are occupied.
_MAX_PENDING_DNS = 2
_PENDING_DNS = threading.BoundedSemaphore(_MAX_PENDING_DNS)


def _resolve_addresses(host: str, port: int, deadline: "_Deadline"):
    if not _PENDING_DNS.acquire(blocking=False):
        raise TimeoutError("DNS resolution capacity is exhausted")

    completed = threading.Event()
    result: list[tuple[Any, BaseException | None]] = []

    def resolve() -> None:
        try:
            result.append((socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM), None))
        except Exception as exc:
            result.append((None, exc))
        finally:
            _PENDING_DNS.release()
            completed.set()

    worker = threading.Thread(target=resolve, name="spendsense-feed-dns", daemon=True)
    try:
        worker.start()
    except BaseException:
        _PENDING_DNS.release()
        raise

    if not completed.wait(deadline.remaining()):
        raise TimeoutError("download deadline passed during DNS resolution")
    deadline.remaining()
    addresses, error = result[0]
    if error is not None:
        raise error
    return addresses


class _Deadline:
    def __init__(self, timeout: float):
        self._expires = time.monotonic() + max(0.0, float(timeout))
        self._lock = threading.Lock()
        self._watched: list[socket.socket] = []
        self._expired = False
        self._finished = False
        self._timer: threading.Timer | None = None

    @property
    def expired(self) -> bool:
        return self._expired or time.monotonic() >= self._expires

    def remaining(self) -> float:
        left = self._expires - time.monotonic()
        if self._expired or left <= 0:
            raise TimeoutError("download deadline passed")
        return left

    def watch(self, sock: socket.socket) -> socket.socket:
        # A duplicate handle shuts down the same connection after TLS wrapping
        # has detached the original socket object.
        watcher = sock.dup()
        with self._lock:
            if self._expired or self._finished or time.monotonic() >= self._expires:
                self._expired = not self._finished
            else:
                self._watched.append(watcher)
                if self._timer is None:
                    self._timer = threading.Timer(self._expires - time.monotonic(), self._expire)
                    self._timer.daemon = True
                    self._timer.start()
                    return watcher
                return watcher
        _shutdown(watcher)
        raise TimeoutError("download deadline passed")

    def unwatch(self, watcher: socket.socket | None) -> None:
        if watcher is None:
            return
        with self._lock:
            try:
                self._watched.remove(watcher)
            except ValueError:
                return
        try:
            watcher.close()
        except OSError:
            pass

    def _expire(self) -> None:
        with self._lock:
            if self._finished:
                return
            self._expired = True
            watched, self._watched = self._watched, []
        for watcher in watched:
            _shutdown(watcher)

    def finish(self) -> None:
        with self._lock:
            self._finished = True
            timer, self._timer = self._timer, None
            watched, self._watched = self._watched, []
        if timer is not None:
            timer.cancel()
        for watcher in watched:
            try:
                watcher.close()
            except OSError:
                pass


def _shutdown(watcher: socket.socket) -> None:
    try:
        watcher.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        watcher.close()
    except OSError:
        pass


class _WatchedConnection:
    _deadline: _Deadline

    def _watched_socket(self, address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
                        source_address=None, *args, **kwargs):
        host, port = address
        addresses = _resolve_addresses(host, port, self._deadline)
        failures = []
        for family, socktype, proto, _canonname, sockaddr in addresses:
            sock = None
            watcher = None
            try:
                sock = socket.socket(family, socktype, proto)
                if source_address is not None:
                    sock.bind(source_address)
                sock.settimeout(self._deadline.remaining())
                watcher = self._deadline.watch(sock)
                sock.connect(sockaddr)
                self._watcher = watcher
                return sock
            except BaseException as exc:
                if watcher is not None:
                    self._deadline.unwatch(watcher)
                if sock is not None:
                    sock.close()
                if not isinstance(exc, OSError):
                    raise
                if self._deadline.expired:
                    raise TimeoutError("download deadline passed") from exc
                failures.append(exc)
        if not failures:
            raise OSError("getaddrinfo returns an empty list")
        raise failures[-1]

    def _deadline_response(self, sock, *args, **kwargs):
        return _DeadlineHTTPResponse(sock, *args, deadline=self._deadline,
                                     watcher=self._watcher, **kwargs)

    def connect(self):
        self.timeout = self._deadline.remaining()
        super().connect()


class _DeadlineHTTPConnection(_WatchedConnection, http.client.HTTPConnection):
    def __init__(self, *args, deadline: _Deadline, **kwargs):
        super().__init__(*args, **kwargs)
        self._deadline = deadline
        self._watcher = None
        self.response_class = self._deadline_response
        self._create_connection = self._watched_socket


class _DeadlineHTTPSConnection(_WatchedConnection, http.client.HTTPSConnection):
    def __init__(self, *args, deadline: _Deadline, **kwargs):
        super().__init__(*args, **kwargs)
        self._deadline = deadline
        self._watcher = None
        self.response_class = self._deadline_response
        self._create_connection = self._watched_socket


class _DeadlineHTTPResponse(http.client.HTTPResponse):
    def __init__(self, *args, deadline: _Deadline, watcher: socket.socket | None,
                 **kwargs):
        super().__init__(*args, **kwargs)
        self._deadline = deadline
        self._watcher = watcher

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._deadline.unwatch(self._watcher)


class _DeadlineHandlerMixin:
    _deadline: _Deadline

    def do_open(self, http_class, req, **kwargs):
        if issubclass(http_class, http.client.HTTPSConnection):
            base = _DeadlineHTTPSConnection
        else:
            base = _DeadlineHTTPConnection
        deadline = self._deadline

        def factory(*args, **kw):
            return base(*args, deadline=deadline, **kw)

        return super().do_open(factory, req, **kwargs)


class _DeadlineHTTPHandler(_DeadlineHandlerMixin, urllib.request.HTTPHandler):
    def __init__(self, deadline: _Deadline):
        super().__init__()
        self._deadline = deadline


class _DeadlineHTTPSHandler(_DeadlineHandlerMixin, urllib.request.HTTPSHandler):
    def __init__(self, deadline: _Deadline):
        super().__init__()
        self._deadline = deadline


class DeadlineResponse:
    """The opened response; reads raise once the deadline has passed."""

    def __init__(self, response, deadline: _Deadline):
        self._response = response
        self._deadline = deadline

    def read(self, *args, **kwargs) -> bytes:
        if self._deadline.expired:
            raise TimeoutError("download deadline passed")
        data = self._response.read(*args, **kwargs)
        if self._deadline.expired:
            raise TimeoutError("download deadline passed")
        return data

    def close(self) -> None:
        try:
            self._response.close()
        finally:
            self._deadline.finish()

    def __enter__(self) -> "DeadlineResponse":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)


def urlopen(request: urllib.request.Request | str, *, timeout: float,
            handlers: Iterable[urllib.request.BaseHandler] = ()) -> DeadlineResponse:
    """Open ``request`` with ``timeout`` as one deadline for the whole transfer.

    ``handlers`` are passed to ``build_opener`` alongside the deadline-aware
    HTTP and HTTPS handlers (for example a redirect policy). Close the
    response, or use it as a context manager, to release the watchdog.
    """
    deadline = _Deadline(timeout)
    try:
        opener = urllib.request.build_opener(
            *handlers, _DeadlineHTTPHandler(deadline), _DeadlineHTTPSHandler(deadline))
        response = opener.open(request, timeout=deadline.remaining())
    except Exception as exc:
        expired = deadline.expired
        deadline.finish()
        if expired and not isinstance(exc, TimeoutError):
            raise TimeoutError("download deadline passed") from exc
        raise
    except BaseException:
        deadline.finish()
        raise
    return DeadlineResponse(response, deadline)
