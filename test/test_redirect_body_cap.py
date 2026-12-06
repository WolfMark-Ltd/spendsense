"""Redirect bodies on the live feeds must not be retained without a cap.

``membership_live.fetch_central`` and ``news.fetch_central`` cap the catalogue
body they keep, but they open the feed with ``urllib.request.urlopen``. The
default redirect handler reads a redirect response to the end before that cap
runs, and the socket timeout is per read, so a peer that keeps sending is not
stopped. These tests drive that path against a local server. They fail while
the redirect body is consumed past the cap, and they pass once a redirect body
is discarded without being read and the final body stays capped.

Same-origin redirects must still yield the catalogue. A fix that reads the
redirect body and only then rejects it still fails. A fix that follows a
redirect onto another host and reads that host's redirect body still fails.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import tracemalloc
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from dashboard.plugin_api import membership_plans, membership_plans_refresh, news_refresh
from wolfmark_ledger import membership_api as members
from wolfmark_ledger import membership_live as live
from wolfmark_ledger import news as news_mod

# Larger than the 256 KiB catalogue cap, small enough to move on loopback.
OVERSIZE = live.FEED_MAX_BYTES * 8
# Kernel buffering with a 4 KiB send buffer still accepts a few KiB after the
# client stops reading. Anything at or above this was pulled by the handler's
# unbounded read, not left sitting in the socket buffer.
ACCEPTED_REDIRECT_BYTES = 128 * 1024
# Shorter than FEED_TIMEOUT. A sender that keeps the socket busy must not be
# able to hold the fetch for the whole timeout.
STALL_SECONDS = 2.0
REDIRECT_CODES = (301, 302, 303, 307, 308)
FEED_PATHS = {"/feed/v1/plans.json", "/feed/v1/news.json"}

PLANS_CATALOGUE = {
    "version": 1,
    "catalogue_version": "2026-10-31.1",
    "generated_at": "2026-10-31T00:00:00Z",
    "sources": [],
    "plans": [{
        "id": "redirect-cap",
        "provider_family": "demo",
        "name": "Redirect cap",
        "price": {"amount": 10, "currency": "USD", "period": "month"},
        "verification": {"status": "verified"},
    }],
}
NEWS_FEED = {
    "version": 1,
    "generated_at": "2026-10-31T00:00:00Z",
    "items": [{
        "id": "redirect-cap",
        "category": "new_model",
        "provider": "openai",
        "summary": "A catalogue row used only to finish the redirect.",
        "observed_at": "2026-10-31T00:00:00Z",
        "source_url": "https://example.com/redirect-cap",
    }],
}


class _App:
    def __init__(self, *, mode, code, oversized, encoding, final_body):
        self.mode = mode
        self.code = code
        self.oversized = oversized
        self.encoding = encoding
        self.final_body = final_body
        self.location = "/"
        self.role = "feed"
        self.sent = 0
        self.feed_requests = 0
        self.started = threading.Event()
        self.finished = threading.Event()
        self.stop = threading.Event()
        self.lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        app = self.server.app
        path = self.path.split("?", 1)[0]
        try:
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        except OSError:
            pass
        if path == "/catalogue":
            self._send(200, app.final_body)
            return
        if app.role != "evil" and path not in FEED_PATHS:
            self._send(404, b"")
            return
        with app.lock:
            app.feed_requests += 1
        app.started.set()
        try:
            if app.mode == "body":
                self._write_length(200, None, OVERSIZE)
            elif app.mode == "stream":
                self._drip(app)
            else:
                size = OVERSIZE if app.oversized else 32
                self._write_length(app.code, app.location, size)
        finally:
            app.finished.set()

    def _send(self, status, body, headers=None):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _write_length(self, status, location, size):
        app = self.server.app
        self.send_response(status)
        if location is not None:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(size))
        self.send_header("Connection", "close")
        self.end_headers()
        chunk = b"R" * 1024
        remaining = size
        try:
            while remaining:
                piece = chunk[:min(len(chunk), remaining)]
                self.wfile.write(piece)
                self.wfile.flush()
                remaining -= len(piece)
                with app.lock:
                    app.sent += len(piece)
        except OSError:
            return

    def _drip(self, app):
        self.send_response(app.code)
        self.send_header("Location", app.location)
        if app.encoding == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", str(OVERSIZE))
        self.send_header("Connection", "close")
        self.end_headers()
        chunk = b"R" * 8192
        remaining = OVERSIZE
        try:
            while not app.stop.is_set() and remaining > 0:
                piece = chunk[:min(len(chunk), remaining)]
                if app.encoding == "chunked":
                    frame = f"{len(piece):x}\r\n".encode("ascii") + piece + b"\r\n"
                    self.wfile.write(frame)
                else:
                    self.wfile.write(piece)
                self.wfile.flush()
                remaining -= len(piece)
                with app.lock:
                    app.sent += len(piece)
                time.sleep(0.02)
            if app.encoding == "chunked" and app.stop.is_set():
                return
        except OSError:
            return

    def log_message(self, format, *args):
        return


class _Server:
    def __init__(self, app):
        self.app = app
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.app = app
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self):
        self.app.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class RedirectBodyTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.data = Path(self.scratch.name) / "plugin-data" / "spend-sense"
        self.data.mkdir(parents=True)
        self._servers = []
        self.addCleanup(self._close_servers)
        # urlopen honours a proxy from the environment and would never reach
        # the local server. The product path under test is the direct opener.
        self._prior_proxy = {
            name: os.environ.pop(name, None)
            for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
                         "ALL_PROXY", "all_proxy")
        }
        self.addCleanup(self._restore_proxy)
        if not tracemalloc.is_tracing():
            tracemalloc.start()

    def _restore_proxy(self):
        for name, value in self._prior_proxy.items():
            if value is not None:
                os.environ[name] = value

    def _close_servers(self):
        for server in self._servers:
            server.close()
        self._servers.clear()

    def _enable(self):
        news_mod.save_settings(True, news_mod.settings_path(self.data))

    def _serve(self, *, mode="redirect", code=302, oversized=True, encoding="length",
               final_body=None, location=None, role="feed"):
        app = _App(mode=mode, code=code, oversized=oversized, encoding=encoding,
                   final_body=final_body if final_body is not None else b"{}")
        app.role = role
        server = _Server(app)
        self._servers.append(server)
        if location is None:
            app.location = server.url("/catalogue")
        else:
            app.location = location
        return server

    def _assert_redirect_bounded(self, app, *, retained=None):
        self.assertGreaterEqual(app.feed_requests, 1)
        self.assertTrue(app.finished.wait(15), "redirect response did not finish")
        self.assertLess(
            app.sent, ACCEPTED_REDIRECT_BYTES,
            f"redirect body delivered {app.sent} bytes; the cap is {live.FEED_MAX_BYTES}",
        )
        if retained is not None:
            self.assertLess(
                retained, live.FEED_MAX_BYTES * 3,
                f"fetch retained {retained} bytes after a {OVERSIZE}-byte redirect body",
            )

    def _peak(self, fn):
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        result = fn()
        _current, peak = tracemalloc.get_traced_memory()
        return result, peak - before

    def _plans(self, server, *, retained=True):
        def fetch():
            with mock.patch.object(live, "FEED_URL", server.url("/feed/v1/plans.json")):
                return live.fetch_central(
                    data_dir=self.data, settings={"live_updates": True}, force=True)
        if retained:
            result, retained_bytes = self._peak(fetch)
        else:
            result, retained_bytes = fetch(), None
        self._assert_redirect_bounded(server.app, retained=retained_bytes)
        self.assertEqual(result["state"], "ok", result["error"])
        self.assertEqual(result["book"]["plans"][0]["id"], "redirect-cap")
        return result

    def test_same_origin_redirect_codes_do_not_retain_the_body(self):
        body = json.dumps(PLANS_CATALOGUE).encode("utf-8")
        for code in REDIRECT_CODES:
            with self.subTest(code=code):
                server = self._serve(code=code, final_body=body)
                self._plans(server)

    def test_relative_redirect_does_not_retain_the_body(self):
        body = json.dumps(PLANS_CATALOGUE).encode("utf-8")
        server = self._serve(location="/catalogue", final_body=body)
        self._plans(server)

    def test_redirect_target_cannot_attach_an_uncapped_body(self):
        body = json.dumps(PLANS_CATALOGUE).encode("utf-8")
        plans = self._serve(oversized=False, final_body=body)
        evil = self._serve(role="evil", location=plans.url("/catalogue"), final_body=body)
        plans.app.location = evil.url("/feed/v1/plans.json")

        def fetch():
            with mock.patch.object(live, "FEED_URL", plans.url("/feed/v1/plans.json")):
                return live.fetch_central(
                    data_dir=self.data, settings={"live_updates": True}, force=True)

        _result, retained = self._peak(fetch)
        self.assertGreaterEqual(plans.app.feed_requests, 1)
        if evil.app.feed_requests:
            self.assertTrue(evil.app.finished.wait(5), "redirect target did not finish")
        self.assertLess(evil.app.sent, ACCEPTED_REDIRECT_BYTES,
                        f"redirect target delivered {evil.app.sent} bytes")
        self.assertLess(retained, live.FEED_MAX_BYTES * 3,
                        f"fetch retained {retained} bytes from the redirect target")

    def test_streaming_redirect_does_not_outlive_the_cap(self):
        for encoding in ("length", "chunked"):
            with self.subTest(encoding=encoding):
                body = json.dumps(PLANS_CATALOGUE).encode("utf-8")
                server = self._serve(mode="stream", encoding=encoding, final_body=body)
                self._assert_stalls_closed(
                    server,
                    lambda: live.fetch_central(
                        data_dir=self.data, settings={"live_updates": True}, force=True),
                    live, "/feed/v1/plans.json")

    def test_final_catalogue_body_stays_capped(self):
        server = self._serve(mode="body")
        with mock.patch.object(live, "FEED_URL", server.url("/feed/v1/plans.json")):
            result = live.fetch_central(
                data_dir=self.data, settings={"live_updates": True}, force=True)
        self.assertTrue(server.app.finished.wait(15))
        self.assertGreaterEqual(server.app.sent, live.FEED_MAX_BYTES)
        self.assertLess(server.app.sent, live.FEED_MAX_BYTES + 512 * 1024)
        self.assertEqual(result["state"], "error")
        self.assertIn("ValueError", result["error"])

    def test_background_refresh_from_membership_plans_does_not_retain_the_body(self):
        self._enable()
        body = json.dumps(PLANS_CATALOGUE).encode("utf-8")
        server = self._serve(final_body=body)
        with mock.patch.object(live, "FEED_URL", server.url("/feed/v1/plans.json")):
            queued = live.queue_due_refresh(data_dir=self.data)
            self.assertTrue(queued)
            self._wait_background(server)
        cached = live.load_cache(live.cache_path(self.data))
        self._assert_redirect_bounded(server.app)
        self.assertEqual(cached["state"], "ok", cached["error"])
        self.assertEqual(cached["book"]["plans"][0]["id"], "redirect-cap")

    def test_plans_refresh_payload_does_not_retain_the_body(self):
        self._enable()
        body = json.dumps(PLANS_CATALOGUE).encode("utf-8")
        server = self._serve(final_body=body)
        with mock.patch.object(live, "FEED_URL", server.url("/feed/v1/plans.json")):
            payload = members.refresh_plans_payload(data_dir=self.data)
        self._assert_redirect_bounded(server.app)
        self.assertEqual(payload["central"]["state"], "ok", payload["central"]["error"])

    def test_membership_plans_route_does_not_retain_the_body(self):
        self._run_default_dir(lambda: membership_plans(), live, "/feed/v1/plans.json",
                              json.dumps(PLANS_CATALOGUE).encode("utf-8"))

    def test_membership_plans_refresh_route_does_not_retain_the_body(self):
        self._run_default_dir(lambda: membership_plans_refresh(), live, "/feed/v1/plans.json",
                              json.dumps(PLANS_CATALOGUE).encode("utf-8"))

    def test_news_fetch_does_not_retain_a_redirect_body(self):
        body = json.dumps(NEWS_FEED).encode("utf-8")
        server = self._serve(final_body=body)
        result, retained = self._peak(lambda: self._news_fetch(server))
        self._assert_redirect_bounded(server.app, retained=retained)
        self.assertEqual(result["state"], "ok", result["error"])
        self.assertEqual(result["feed"]["items"][0]["id"], "redirect-cap")

    def test_news_redirect_target_cannot_attach_an_uncapped_body(self):
        body = json.dumps(NEWS_FEED).encode("utf-8")
        feed = self._serve(oversized=False, final_body=body)
        evil = self._serve(role="evil", location=feed.url("/catalogue"), final_body=body)
        feed.app.location = evil.url("/feed/v1/news.json")
        result, retained = self._peak(lambda: self._news_fetch(feed))
        self.assertGreaterEqual(feed.app.feed_requests, 1)
        if evil.app.feed_requests:
            self.assertTrue(evil.app.finished.wait(5), "redirect target did not finish")
        self.assertLess(evil.app.sent, ACCEPTED_REDIRECT_BYTES)
        self.assertLess(retained, news_mod.FEED_MAX_BYTES * 3)
        self.assertNotEqual(result["state"], "disabled")

    def test_news_streaming_redirect_does_not_outlive_the_cap(self):
        for encoding in ("length", "chunked"):
            with self.subTest(encoding=encoding):
                body = json.dumps(NEWS_FEED).encode("utf-8")
                server = self._serve(mode="stream", encoding=encoding, final_body=body)
                self._assert_stalls_closed(
                    server, lambda: self._news_fetch(server), news_mod, "/feed/v1/news.json")

    def test_news_final_body_stays_capped(self):
        server = self._serve(mode="body")
        result = self._news_fetch(server)
        self.assertTrue(server.app.finished.wait(15))
        self.assertGreaterEqual(server.app.sent, news_mod.FEED_MAX_BYTES)
        self.assertLess(server.app.sent, news_mod.FEED_MAX_BYTES + 512 * 1024)
        self.assertEqual(result["state"], "error")
        self.assertIn("ValueError", result["error"])

    def test_news_refresh_payload_does_not_retain_the_body(self):
        self._enable()
        body = json.dumps(NEWS_FEED).encode("utf-8")
        server = self._serve(final_body=body)
        with mock.patch.object(news_mod, "FEED_URL", server.url("/feed/v1/news.json")):
            payload = news_mod.refresh_payload(data_dir=self.data, home=self.data, now=time.time())
        self._assert_redirect_bounded(server.app)
        self.assertEqual(payload["central"]["state"], "ok", payload["central"]["error"])

    def test_news_refresh_route_does_not_retain_the_body(self):
        self._run_default_dir(lambda: news_refresh({"throttled": False}), news_mod,
                              "/feed/v1/news.json", json.dumps(NEWS_FEED).encode("utf-8"))

    def _news_fetch(self, server):
        with mock.patch.object(news_mod, "FEED_URL", server.url("/feed/v1/news.json")):
            return news_mod.fetch_central(
                data_dir=self.data, settings={"live_updates": True},
                home=self.data, force=True)

    def _run_default_dir(self, call, module, path, body):
        home = Path(self.scratch.name) / "hermes-home"
        home.mkdir(parents=True)
        prior = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(home)
        self.addCleanup(self._restore_env, "HERMES_HOME", prior)
        data = home / "plugin-data" / "spend-sense"
        news_mod.save_settings(True, news_mod.settings_path(data))
        server = self._serve(final_body=body)
        with mock.patch.object(module, "FEED_URL", server.url(path)):
            call()
            if module is live:
                self._wait_background(server, data_dir=data)
        self._assert_redirect_bounded(server.app)

    def _restore_env(self, name, value):
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

    def _wait_background(self, server, data_dir=None):
        target = data_dir if data_dir is not None else self.data
        deadline = time.monotonic() + 15
        while live.refresh_pending(target) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(live.refresh_pending(target), "background plans refresh did not finish")
        self.assertTrue(server.app.finished.wait(5), "background refresh never reached the feed")

    def _assert_stalls_closed(self, server, fetch, module, path):
        box = {}

        def run():
            tracemalloc.reset_peak()
            before = tracemalloc.get_traced_memory()[0]
            with mock.patch.object(module, "FEED_URL", server.url(path)):
                try:
                    box["result"] = fetch()
                except Exception as exc:  # noqa: BLE001 - the stall itself is the failure
                    box["error"] = exc
            _current, peak = tracemalloc.get_traced_memory()
            box["retained"] = peak - before

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        self.assertTrue(server.app.started.wait(STALL_SECONDS),
                        "feed request never arrived")
        worker.join(STALL_SECONDS)
        alive = worker.is_alive()
        with server.app.lock:
            sent = server.app.sent
        server.app.stop.set()
        worker.join(live.FEED_TIMEOUT + 2)
        self.assertFalse(
            alive,
            f"redirect body was still being read after {STALL_SECONDS}s "
            f"({sent} bytes) inside the {module.FEED_TIMEOUT}s socket timeout",
        )
        self.assertLess(sent, ACCEPTED_REDIRECT_BYTES,
                        f"streaming redirect delivered {sent} bytes")
        self.assertLess(box.get("retained", 0), module.FEED_MAX_BYTES * 3)


if __name__ == "__main__":
    unittest.main()
