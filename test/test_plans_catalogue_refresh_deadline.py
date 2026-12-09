"""Plan-catalogue refresh must give up on a slow feed within one deadline.

``membership_live.fetch_central`` passes ``FEED_TIMEOUT`` to ``urlopen`` and
holds the exclusive plans-cache lock across that call. The stdlib timeout is
a per-read socket timeout: a feed that sends another byte before each read
expires never trips it, so the lock stays held and a later refresh blocks in
``flock`` with no deadline of its own.

These tests fail while that is true. They pass once the download has one
total deadline (the configured ``FEED_TIMEOUT``, measured across the whole
transfer, including a redirect) and the plans-cache lock is taken only around
the cache write, after the body has been read. A fix that still holds the
lock for the read fails ``test_in_progress_body_does_not_hold_the_plans_cache_lock``
even if the read now has a deadline. A fix that drops the lock but keeps the
per-read timeout fails the deadline tests. Closing the socket when the
deadline passes is required; draining the rest of a drip is not.

The local server stands in for the configured plans host so the suite does
not contact it. The product code under test is the real ``urlopen``, the real
cache lock, and the real ``/membership/plans`` handlers.

Not covered here, because they do not hold the plans-cache lock across the
read: ``news.fetch_central`` (the lock is only around the later cache write)
and ``catalogue_sources.fetch`` (maintainer pricing checks).
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from wolfmark_ledger import deadline_http
from wolfmark_ledger import membership_live as live
from wolfmark_ledger import membership_store as store
from wolfmark_ledger import news as news_mod
from wolfmark_ledger.filelock import locked

try:
    from dashboard.plugin_api import membership_plans, membership_plans_refresh
except Exception:  # pragma: no cover - the route test skips when FastAPI is absent
    membership_plans = None
    membership_plans_refresh = None


# Scaled stand-in for the shipped 10s FEED_TIMEOUT. The product passes the
# module value through to the socket, so a drip faster than this value and a
# wait longer than one period tells a per-read timeout from a total deadline.
DEADLINE = 1.0
GAP = 0.2
SLACK = 0.75
PROBE = 0.35
BODY_LENGTH = 4000


class _DripServer:
    """HTTP/1.1 peer that trickles a fixed-length body, one byte at a time."""

    def __init__(self, *, gap, length, redirect_to=None, slow_headers=False,
                 close_delimited=False):
        self.gap = gap
        self.length = length
        self.redirect_to = redirect_to
        self.slow_headers = slow_headers
        self.close_delimited = close_delimited
        self.bytes_sent = 0
        self.header_bytes_sent = 0
        self.header_bytes_total = 0
        self.got_request = threading.Event()
        self.headers_started = threading.Event()
        self.body_started = threading.Event()
        self._stop = threading.Event()
        self._clients = []
        self._clients_lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, name="plans-drip", daemon=True)
        self._thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/feed/v1/plans.json"

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._clients_lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass
        self._thread.join(timeout=2)

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except OSError:
                continue
            with self._clients_lock:
                self._clients.append(conn)
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(2)
            data = b""
            while b"\r\n\r\n" not in data and len(data) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            self.got_request.set()
            request_target = data.split(b" ", 2)[1].decode("ascii", "replace")
            if self.redirect_to and request_target != self.redirect_to:
                location = self.redirect_to
                message = (
                    "HTTP/1.1 302 Found\r\n"
                    f"Location: {location}\r\n"
                    "Content-Length: 0\r\n"
                    "Connection: close\r\n\r\n"
                )
                conn.sendall(message.encode("ascii"))
                return
            length_line = "" if self.close_delimited else f"Content-Length: {self.length}\r\n"
            header = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                f"{length_line}"
                "Connection: close\r\n\r\n"
            )
            if self.slow_headers:
                first = b"HTTP/1.1 200 OK\r\nX-Drip: "
                rest = ("\r\nContent-Type: application/json\r\n"
                        f"Content-Length: {self.length}\r\n"
                        "Connection: close\r\n\r\n").encode("ascii")
                self.header_bytes_total = len(first) + 128 + len(rest)
                self.headers_started.set()
                conn.sendall(first)
                self.header_bytes_sent += len(first)
                for _ in range(128):
                    if self._stop.wait(self.gap):
                        return
                    conn.sendall(b"x")
                    self.header_bytes_sent += 1
                conn.sendall(rest)
                self.header_bytes_sent += len(rest)
            else:
                encoded_header = header.encode("ascii")
                self.headers_started.set()
                conn.sendall(encoded_header)
                self.header_bytes_sent = len(encoded_header)
                self.header_bytes_total = len(encoded_header)
            conn.settimeout(None)
            conn.sendall(b"{")
            self.bytes_sent += 1
            self.body_started.set()
            for _ in range(self.length - 1):
                if self._stop.wait(self.gap):
                    return
                conn.sendall(b"{")
                self.bytes_sent += 1
        except OSError:
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass


class PlansRefreshDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.data = Path(self.scratch.name)
        self.servers = []
        self._old_no_proxy = os.environ.get("NO_PROXY")
        os.environ["NO_PROXY"] = "*"
        news_mod.save_settings(True, news_mod.settings_path(self.data))
        self.membership = self.data / store.STORE_NAME
        self.membership.write_bytes(b'{"accounts":[]}\n')
        self.membership_before = self.membership.read_bytes()

    def tearDown(self):
        for server in self.servers:
            server.stop()
        if self._old_no_proxy is None:
            os.environ.pop("NO_PROXY", None)
        else:
            os.environ["NO_PROXY"] = self._old_no_proxy
        deadline = time.monotonic() + 2
        while live.refresh_pending(self.data) and time.monotonic() < deadline:
            time.sleep(0.01)

    def drip(self, *, redirect_to=None, length=BODY_LENGTH):
        server = _DripServer(gap=GAP, length=length, redirect_to=redirect_to)
        self.servers.append(server)
        return server

    def slow_header_server(self):
        server = _DripServer(gap=GAP, length=BODY_LENGTH, slow_headers=True)
        self.servers.append(server)
        return server

    def close_delimited_server(self):
        server = _DripServer(gap=0.15, length=8, close_delimited=True)
        self.servers.append(server)
        return server

    def feed(self, url):
        return mock.patch.multiple(live, FEED_URL=url, FEED_TIMEOUT=DEADLINE)

    def test_https_proxy_connect_keeps_deadline_watcher_until_final_response(self):
        proxy_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        self.addCleanup(proxy_socket.close)
        deadline = deadline_http._Deadline(2)
        self.addCleanup(deadline.finish)
        connection = deadline_http._DeadlineHTTPSConnection("proxy.test", deadline=deadline)
        connection.sock = proxy_socket
        watcher = deadline.watch(proxy_socket)
        connection._watcher = watcher

        def proxy_connect(conn):
            response = conn.response_class(conn.sock, method="CONNECT")
            self.assertIsNone(response._watcher)
            response.close()
            self.assertIn(watcher, deadline._watched)

        with mock.patch.object(http.client.HTTPSConnection, "_tunnel", proxy_connect):
            connection._tunnel()

        self.assertFalse(connection._tunneling)
        response = connection.response_class(proxy_socket)
        self.assertIs(response._watcher, watcher)
        response.close()
        self.assertNotIn(watcher, deadline._watched)

    def test_https_handshake_uses_remaining_budget_after_tcp_connect(self):
        deadline = deadline_http._Deadline(2)
        self.addCleanup(deadline.finish)
        connection = deadline_http._DeadlineHTTPSConnection("feed.test", deadline=deadline)
        raw_socket = mock.Mock()
        tls_socket = mock.Mock()
        context = mock.Mock()
        context.wrap_socket.return_value = tls_socket
        connection._context = context

        def tcp_connect(conn):
            conn.sock = raw_socket
            time.sleep(0.05)

        with mock.patch.object(http.client.HTTPConnection, "connect", tcp_connect):
            connection.connect()

        timeout = raw_socket.settimeout.call_args.args[0]
        self.assertGreater(timeout, 0)
        self.assertLess(timeout, 2)
        context.wrap_socket.assert_called_once_with(
            raw_socket, server_hostname="feed.test")
        self.assertIs(connection.sock, tls_socket)

    def test_close_delimited_response_read1_and_read_keep_one_read_semantics(self):
        server = self.close_delimited_server()
        with deadline_http.urlopen(server.url, timeout=3) as response:
            self.assertTrue(server.body_started.wait(1), "the close-delimited body did not start")
            first = response.read1()
            self.assertTrue(first)
            self.assertLess(server.bytes_sent, server.length,
                            "read1() waited for the close-delimited body to finish")
            remainder = response.read(16)
        self.assertEqual(first + remainder, b"{" * server.length)

    def test_repeated_readinto_calls_share_one_total_deadline(self):
        for method_name in ("readinto", "readinto1"):
            with self.subTest(method=method_name):
                server = self.drip(length=100)
                started = time.monotonic()
                received = 0
                try:
                    with deadline_http.urlopen(server.url, timeout=0.55) as response:
                        buffer = bytearray(1)
                        readinto = getattr(response, method_name)
                        with self.assertRaises(TimeoutError):
                            while True:
                                received += readinto(buffer)
                    elapsed = time.monotonic() - started
                    self.assertGreater(received, 0)
                    self.assertLess(elapsed, 0.9)
                    self.assertLess(server.bytes_sent, server.length)
                finally:
                    server.stop()

    def test_readinto_returns_available_bytes_without_filling_buffer(self):
        for method_name in ("readinto", "readinto1"):
            with self.subTest(method=method_name):
                server = self.drip(length=100)
                try:
                    with deadline_http.urlopen(server.url, timeout=3) as response:
                        self.assertTrue(server.body_started.wait(1), "the feed body did not start")
                        buffer = bytearray(4)
                        count = getattr(response, method_name)(buffer)
                        self.assertGreater(count, 0)
                        self.assertLess(count, len(buffer),
                                        f"{method_name} waited to fill the caller's buffer")
                        self.assertEqual(buffer[:count], b"{" * count)
                        self.assertLess(server.bytes_sent, server.length)
                finally:
                    server.stop()

    def start(self, func):
        done = threading.Event()
        box = {}

        def run():
            try:
                box["value"] = func()
            except Exception as exc:  # noqa: BLE001 - the deadline is about returning, not the error type
                box["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return done, box, thread

    def assert_returned_without_finishing_the_drip(self, done, box, server, thread, message):
        finished = False
        try:
            self.assertTrue(server.body_started.wait(3), "the feed never started sending a body")
            self.assertFalse(done.wait(PROBE), "feed failed before the slow-read deadline checkpoint")
            finished = done.wait(DEADLINE + SLACK)
            self.assertTrue(finished, message)
            self.assertLess(server.bytes_sent, server.length)
            self.assertEqual(self.membership.read_bytes(), self.membership_before)
            self.assertNotIn("error", box, "feed fetch raised instead of returning stale/error state")
            self.assertIn(box["value"]["state"], {"error", "stale"})
            self.assertIn("TimeoutError", box["value"]["error"])
        finally:
            server.stop()
            thread.join(timeout=2)
        if finished:
            self.assertFalse(thread.is_alive(), "refresh thread still blocked after the feed closed")

    def test_dripping_feed_returns_within_one_total_deadline(self):
        server = self.drip()
        with self.feed(server.url):
            done, box, thread = self.start(lambda: live.fetch_central(
                data_dir=self.data, settings={"live_updates": True}))
            self.assert_returned_without_finishing_the_drip(
                done, box, server, thread,
                "fetch_central kept the plans download open past one FEED_TIMEOUT "
                "while bytes arrived inside the per-read timeout")

    def test_dripping_response_header_returns_within_one_total_deadline(self):
        server = self.slow_header_server()
        with self.feed(server.url):
            done, box, thread = self.start(lambda: live.fetch_central(
                data_dir=self.data, settings={"live_updates": True}))
            finished = False
            try:
                self.assertTrue(server.headers_started.wait(3), "the plans host never began its response headers")
                self.assertFalse(done.wait(PROBE), "header request failed before the deadline checkpoint")
                finished = done.wait(DEADLINE + SLACK)
                self.assertTrue(finished, "a dripping response header exceeded one FEED_TIMEOUT")
                self.assertLess(server.header_bytes_sent, server.header_bytes_total)
                self.assertEqual(self.membership.read_bytes(), self.membership_before)
                self.assertNotIn("error", box)
                self.assertIn(box["value"]["state"], {"error", "stale"})
                self.assertIn("TimeoutError", box["value"]["error"])
            finally:
                server.stop()
                thread.join(timeout=2)
            if finished:
                self.assertFalse(thread.is_alive(), "header refresh remained blocked after the feed closed")

    def test_in_progress_body_does_not_hold_the_plans_cache_lock(self):
        server = self.drip()
        acquired = threading.Event()
        release = threading.Event()

        def probe():
            with locked(live.cache_path(self.data)):
                acquired.set()
                release.wait(5)

        probe_thread = threading.Thread(target=probe, name="plans-lock-probe", daemon=True)
        started_probe = False
        with self.feed(server.url):
            done, _box, thread = self.start(lambda: live.fetch_central(
                data_dir=self.data, settings={"live_updates": True}))
            try:
                self.assertTrue(server.body_started.wait(3), "the feed never started sending a body")
                self.assertFalse(done.is_set(), "feed request ended before the lock-scope probe")
                probe_thread.start()
                started_probe = True
                got = acquired.wait(PROBE)
                self.assertFalse(done.is_set(), "feed timed out during the lock-scope probe")
                self.assertTrue(
                    got,
                    "exclusive plans-cache lock stayed held while the body was still downloading")
                self.assertLess(server.bytes_sent, server.length)
            finally:
                release.set()
                server.stop()
                thread.join(timeout=2)
                if started_probe:
                    probe_thread.join(timeout=2)

    def test_same_origin_redirected_drip_returns_within_one_total_deadline(self):
        server = self.drip(redirect_to="/slow")
        with self.feed(server.url):
            done, box, thread = self.start(lambda: live.fetch_central(
                data_dir=self.data, settings={"live_updates": True}))
            finished = False
            try:
                self.assertTrue(server.got_request.wait(3), "the plans host never received the catalogue request")
                self.assertTrue(server.body_started.wait(3), "same-origin redirect never reached the dripping body")
                self.assertFalse(done.wait(PROBE), "redirected body failed before the deadline checkpoint")
                finished = done.wait(DEADLINE + SLACK)
                self.assertTrue(
                    finished,
                    "a redirect to a dripping feed kept the plans download open past one FEED_TIMEOUT")
                self.assertEqual(self.membership.read_bytes(), self.membership_before)
                self.assertNotIn("error", box)
                self.assertIn(box["value"]["state"], {"error", "stale"})
                self.assertIn("TimeoutError", box["value"]["error"])
                self.assertLess(server.bytes_sent, server.length)
            finally:
                server.stop()
                thread.join(timeout=2)
            if finished:
                self.assertFalse(thread.is_alive(), "refresh thread still blocked after the feed closed")

    def test_stalled_dns_deadline_bounds_retries_and_discards_late_results(self):
        server = self.drip(length=8)
        old_book = {"catalogue_version": "2026-12-01.1", "plans": [{"id": "cached"}]}
        old_fetched_at = "2026-12-01T00:00:00+00:00"
        live._atomic_write_json(live.cache_path(self.data), {
            "version": live.PLANS_FEED_VERSION,
            "book": old_book,
            "fetched_at": old_fetched_at,
            "state": "ok",
        })
        release_resolvers = threading.Event()
        resolver_calls = []
        resolver_lock = threading.Lock()

        def stalled_resolver(*_args, **_kwargs):
            with resolver_lock:
                resolver_calls.append(True)
            release_resolvers.wait(3)
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "",
                     ("127.0.0.1", server.port))]

        proxy_environment = {
            "http_proxy": "", "https_proxy": "", "all_proxy": "", "ftp_proxy": "",
            "HTTP_PROXY": "", "HTTPS_PROXY": "", "ALL_PROXY": "", "FTP_PROXY": "",
            "no_proxy": "*", "NO_PROXY": "*",
        }
        try:
            with (mock.patch.dict(os.environ, proxy_environment),
                  mock.patch.multiple(live, FEED_URL=f"http://slow-feed.test:{server.port}/plans.json",
                                      FEED_TIMEOUT=0.4),
                  mock.patch.object(deadline_http.socket, "getaddrinfo",
                                    side_effect=stalled_resolver)):
                for attempt in range(deadline_http._MAX_PENDING_DNS + 1):
                    started = time.monotonic()
                    result = live.fetch_central(
                        data_dir=self.data, settings={"live_updates": True}, force=True)
                    elapsed = time.monotonic() - started
                    self.assertIn(result["state"], {"stale", "error"})
                    self.assertEqual(result.get("book"), old_book)
                    self.assertLess(elapsed, 0.7)
                    if attempt < deadline_http._MAX_PENDING_DNS:
                        self.assertGreater(elapsed, 0.2)
                    else:
                        self.assertLess(elapsed, 0.3)
                    workers = [thread for thread in threading.enumerate()
                               if thread.name == "spendsense-feed-dns" and thread.is_alive()]
                    self.assertLessEqual(len(workers), deadline_http._MAX_PENDING_DNS)
                    self.assertFalse(server.got_request.is_set())
                with resolver_lock:
                    self.assertEqual(len(resolver_calls), deadline_http._MAX_PENDING_DNS)
                self.assertEqual(len(workers), deadline_http._MAX_PENDING_DNS)
        finally:
            release_resolvers.set()

        deadline = time.monotonic() + 2
        while (time.monotonic() < deadline and any(
                thread.name == "spendsense-feed-dns" and thread.is_alive()
                for thread in threading.enumerate())):
            time.sleep(0.01)
        self.assertFalse(server.got_request.wait(0.2), "a timed-out lookup connected late")
        cached = live.load_cache(live.cache_path(self.data))
        self.assertEqual(cached["book"], old_book)
        self.assertEqual(cached["fetched_at"], old_fetched_at)

    def test_concurrent_due_refreshes_share_one_download(self):
        body = json.dumps({
            "version": 1,
            "catalogue_version": "2026-12-08.1",
            "generated_at": "2026-12-08T00:00:00Z",
            "plans": [{
                "id": "shared-refresh",
                "provider_family": "demo",
                "name": "demo shared-refresh",
                "price": {"amount": 10.0, "currency": "USD", "period": "month"},
                "verification": {"status": "verified"},
            }],
            "sources": [],
        }).encode()
        entered = threading.Event()
        release = threading.Event()
        call_count = 0
        call_lock = threading.Lock()
        response = mock.MagicMock()
        response.read.return_value = body
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        def controlled_open(*_args, **_kwargs):
            nonlocal call_count
            with call_lock:
                call_count += 1
            entered.set()
            if not release.wait(2):
                raise TimeoutError("test response was not released")
            return response

        second_started = threading.Event()
        with mock.patch.object(live, "open_pinned", side_effect=controlled_open):
            first_done, first_box, first_thread = self.start(lambda: live.fetch_central(
                data_dir=self.data, settings={"live_updates": True}, now=1_798_765_432.0))
            self.assertTrue(entered.wait(1), "the first refresh never started its download")

            def second_refresh():
                second_started.set()
                return live.fetch_central(data_dir=self.data,
                                          settings={"live_updates": True},
                                          now=1_798_765_432.0)

            second_done, second_box, second_thread = self.start(second_refresh)
            try:
                self.assertTrue(second_started.wait(1), "the second refresh did not start")
                time.sleep(0.05)
                with call_lock:
                    self.assertEqual(call_count, 1)
            finally:
                release.set()
            self.assertTrue(first_done.wait(2), "the first refresh did not finish")
            self.assertTrue(second_done.wait(2), "the second refresh did not finish")
        self.assertNotIn("error", first_box)
        self.assertNotIn("error", second_box)
        self.assertEqual(first_box["value"]["state"], "ok")
        self.assertEqual(second_box["value"]["state"], "ok")
        self.assertEqual(first_box["value"]["book"]["plans"][0]["id"], "shared-refresh")
        self.assertEqual(second_box["value"]["book"]["plans"][0]["id"], "shared-refresh")
        with call_lock:
            self.assertEqual(call_count, 1)
        first_thread.join(timeout=1)
        second_thread.join(timeout=1)

    @unittest.skipUnless(membership_plans is not None, "FastAPI is not installed")
    def test_plans_page_refresh_is_not_pinned_by_a_background_drip(self):
        server = self.drip()
        with self.feed(server.url), mock.patch.object(news_mod, "_plugin_data_dir", return_value=self.data):
            opened = time.monotonic()
            page = membership_plans()
            self.assertLess(time.monotonic() - opened, 1.0)
            self.assertIn("central", page)
            self.assertTrue(server.body_started.wait(3), "opening plans did not start the catalogue download")
            done, box, thread = self.start(membership_plans_refresh)
            finished = False
            try:
                finished = done.wait(DEADLINE + SLACK)
                self.assertTrue(
                    finished,
                    "POST /membership/plans/refresh blocked with no deadline while a "
                    "background catalogue download held the plans-cache lock")
                self.assertEqual(self.membership.read_bytes(), self.membership_before)
                self.assertLess(server.bytes_sent, server.length)
                if "error" not in box:
                    central = box["value"].get("central") or {}
                    self.assertIn(central.get("state"), {"error", "stale"})
            finally:
                server.stop()
                thread.join(timeout=2)
            if finished:
                self.assertFalse(thread.is_alive(), "catalogue refresh was still blocked after the feed closed")


if __name__ == "__main__":
    unittest.main()
