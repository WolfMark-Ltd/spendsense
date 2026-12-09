"""Redirect bodies on the opt-in feeds must not be buffered.

Model News and the membership-plan catalogue download a fixed HTTPS URL with
``urllib.request.urlopen``. The 256 KiB cap is applied only to the response
those calls return, which is the response after redirects have finished.
Python's default redirect handler reads each redirect body with ``fp.read()``
and no size argument before it follows ``Location``.

These tests are the spec for closing that gap. They fail while a refresh
blocks in that read, or follows a redirect whose body was not discarded.
They pass when the download discards redirect bodies without reading them,
refuses a redirect that leaves the feed host, and still enforces the existing
cap on the final body. A same-host redirect whose body is empty of attacker
bytes must still deliver the final feed.

The two downloads are ``wolfmark_ledger.news.fetch_central`` (reached by
``POST /news/refresh``) and ``wolfmark_ledger.membership_live.fetch_central``
(reached by ``POST /membership/plans/refresh`` and by the background refresh
``GET /membership/plans`` queues). Both are covered. Pricing fetches already
go through ``open_pinned`` and are not part of this bug.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlsplit

from wolfmark_ledger import membership_live as plans_live
from wolfmark_ledger import news as news_mod

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dashboard import plugin_api
except Exception:  # pragma: no cover - depends on the test interpreter
    FastAPI = None  # type: ignore
    TestClient = None  # type: ignore
    plugin_api = None  # type: ignore


#: Larger than the feed cap, and never actually transmitted when the client
#: discards the redirect body. The vulnerable handler will not follow
#: ``Location`` until this many bytes have been read.
REDIRECT_BODY_BYTES = 8 * 1024 * 1024

NEWS_FEED = {
    "version": 1,
    "generated_at": "2026-11-02T00:00:00+00:00",
    "items": [{
        "id": "redirect-final",
        "category": "price_reduction",
        "provider": "acme",
        "model": "alpha",
        "summary": "alpha got cheaper.",
        "previous": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75},
        "current": {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5},
        "observed_at": "2026-11-02T00:00:00+00:00",
        "effective_at": "",
        "source_url": "https://example.com/pricing",
        "confidence": "verified",
        "provenance": "models.dev",
        "conditions": "",
    }],
}

PLANS_FEED = {
    "version": 1,
    "catalogue_version": "2026-12-02.2",
    "generated_at": "2026-12-03T00:00:00Z",
    "plans": [{
        "id": "redirect-plan",
        "provider_family": "demo",
        "name": "demo redirect-plan",
        "price": {"amount": 10.0, "currency": "USD", "period": "month"},
        "verification": {"status": "verified"},
    }],
    "sources": [],
}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        path = urlsplit(self.path).path
        server = self.server
        server.connections.append(self.connection)
        with server.lock:
            server.hits.append(path)
        action = server.routes.get(path)
        if action is None:
            self.send_error(404)
            return
        action(self)

    def do_HEAD(self):
        self.do_GET()


class FeedDouble:
    """Local stand-in for the feed host. Sends a redirect and then waits.

    The body is not written unless a test asks for it. A client that reads
    the redirect body cannot reach ``Location`` while this object is still
    waiting.
    """

    def __init__(self):
        self.httpd = _Server(("127.0.0.1", 0), _Handler)
        self.httpd.routes = {}
        self.httpd.hits = []
        self.httpd.lock = threading.Lock()
        self.httpd.connections = []
        self.httpd.headers_sent = threading.Event()
        self.httpd.stop = threading.Event()
        self.httpd.bytes_sent = 0
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def root(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        for action in list(self.httpd.routes.values()):
            release = getattr(action, "release", None)
            if release is not None:
                release.set()
        self.httpd.stop.set()
        for conn in list(self.httpd.connections):
            try:
                conn.shutdown(2)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)


def _json_response(payload):
    raw = json.dumps(payload).encode("utf-8")

    def action(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    return action


def _withhold_redirect(location, *, status=302, chunked=False, body_size=REDIRECT_BODY_BYTES):
    release = threading.Event()

    def action(handler):
        handler.send_response(status)
        handler.send_header("Location", location)
        handler.send_header("Cache-Control", "no-store")
        if chunked:
            handler.send_header("Transfer-Encoding", "chunked")
        else:
            handler.send_header("Content-Length", str(body_size))
        handler.end_headers()
        try:
            handler.wfile.flush()
        except OSError:
            pass
        handler.server.headers_sent.set()
        # The body stays unsent. A client that reads it cannot reach Location.
        release.wait()

    action.release = release
    return action


def _stream_redirect(location, *, chunk=8192, gap=0.2):
    """Keep sending a chunked redirect body until the test tells the server to stop."""

    def action(handler):
        handler.send_response(302)
        handler.send_header("Location", location)
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        try:
            handler.wfile.flush()
        except OSError:
            return
        handler.server.headers_sent.set()
        while not handler.server.stop.is_set():
            with handler.server.lock:
                followed = len(handler.server.hits) > 1
            if followed:
                return
            piece = b"R" * chunk
            packet = f"{len(piece):X}\r\n".encode("ascii") + piece + b"\r\n"
            try:
                handler.wfile.write(packet)
                handler.wfile.flush()
            except OSError:
                return
            handler.server.bytes_sent += len(piece)
            if handler.server.stop.wait(gap):
                return

    return action


def _oversized_final(max_bytes):
    raw = b"{" + b" " * (max_bytes + 64) + b"}"

    def action(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        try:
            handler.wfile.write(raw)
            handler.wfile.flush()
        except OSError:
            pass
        handler.server.headers_sent.set()

    return action


@unittest.skipUnless(plugin_api is not None, "FastAPI/httpx not installed in this interpreter")
class FeedRedirectBodyTests(unittest.TestCase):
    def setUp(self):
        self._proxy = {
            "http_proxy": "", "https_proxy": "", "all_proxy": "", "ftp_proxy": "",
            "HTTP_PROXY": "", "HTTPS_PROXY": "", "ALL_PROXY": "", "FTP_PROXY": "",
            "no_proxy": "127.0.0.1,localhost,::1",
            "NO_PROXY": "127.0.0.1,localhost,::1",
        }
        self._saved_env = {key: os.environ.get(key) for key in self._proxy}
        os.environ.update(self._proxy)
        self.scratch = tempfile.TemporaryDirectory()
        self.home = self.scratch.name
        self._saved_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = self.home
        self.feed = FeedDouble()
        self.foreign = FeedDouble()
        self.done = threading.Event()
        self.box = {}
        self.worker = None
        app = FastAPI()
        app.include_router(plugin_api.router, prefix="/api/plugins/spend-sense")
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.addCleanup(self.scratch.cleanup)
        self.addCleanup(self._restore_env)
        self.addCleanup(self.feed.close)
        self.addCleanup(self.foreign.close)

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if self._saved_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._saved_home
        if self.worker is not None:
            self.feed.httpd.stop.set()
            self.foreign.httpd.stop.set()
            self.worker.join(5)

    def _enable_live_updates(self):
        response = self.client.put(
            "/api/plugins/spend-sense/news/settings",
            json={"live_updates": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["live_updates"])

    def _start(self, call):
        def runner():
            try:
                self.box["result"] = call()
            except BaseException as exc:  # noqa: BLE001 - surface the failure after the join
                self.box["error"] = exc
            finally:
                self.done.set()

        self.worker = threading.Thread(target=runner, daemon=True)
        self.worker.start()

    def _assert_finished_without_redirect_body(self, server, *, wait):
        self.assertTrue(
            server.httpd.headers_sent.wait(30),
            f"feed was not requested; hits={server.httpd.hits}")
        finished = self.done.wait(wait)
        with server.httpd.lock:
            hits = list(server.httpd.hits)
        self.assertTrue(
            finished,
            "download blocked in the redirect body "
            f"(bytes_sent={server.httpd.bytes_sent}, requests={hits})")
        self.assertNotIn("error", self.box, self.box.get("error"))
        return hits

    def test_news_refresh_does_not_buffer_a_same_host_redirect_body(self):
        final = self.feed.root() + "/feed/v1/news-final.json"
        self.feed.httpd.routes["/feed/v1/news.json"] = _withhold_redirect(final)
        self.feed.httpd.routes["/feed/v1/news-final.json"] = _json_response(NEWS_FEED)
        self._enable_live_updates()
        with mock.patch.object(news_mod, "FEED_URL", self.feed.root() + "/feed/v1/news.json"):
            self._start(lambda: self.client.post("/api/plugins/spend-sense/news/refresh"))
            hits = self._assert_finished_without_redirect_body(self.feed, wait=2)
        self.assertEqual(hits, ["/feed/v1/news.json", "/feed/v1/news-final.json"])
        response = self.box["result"]
        self.assertEqual(response.status_code, 200, response.text)
        central = response.json()["central"]
        self.assertEqual(central["state"], "ok")
        self.assertEqual(central["items"][0]["id"], "redirect-final")
        self.assertEqual(self.feed.httpd.bytes_sent, 0)

    def test_news_refresh_follows_a_relative_same_host_redirect(self):
        final_path = "/feed/v1/news-final.json"
        redirect = _withhold_redirect(final_path)
        self.feed.httpd.routes["/feed/v1/news.json"] = redirect
        self.feed.httpd.routes[final_path] = _json_response(NEWS_FEED)
        self._enable_live_updates()
        with mock.patch.object(news_mod, "FEED_URL", self.feed.root() + "/feed/v1/news.json"):
            self._start(lambda: news_mod.fetch_central(force=True))
            hits = self._assert_finished_without_redirect_body(self.feed, wait=2)
        self.assertEqual(hits, ["/feed/v1/news.json", final_path])
        self.assertEqual(self.box["result"]["state"], "ok")
        self.assertEqual(self.box["result"]["feed"]["items"][0]["id"], "redirect-final")
        redirect.release.set()

    def test_news_refresh_does_not_buffer_a_chunked_redirect_body(self):
        final = self.feed.root() + "/feed/v1/news-final.json"
        self.feed.httpd.routes["/feed/v1/news.json"] = _withhold_redirect(final, chunked=True)
        self.feed.httpd.routes["/feed/v1/news-final.json"] = _json_response(NEWS_FEED)
        self._enable_live_updates()
        with mock.patch.object(news_mod, "FEED_URL", self.feed.root() + "/feed/v1/news.json"):
            self._start(lambda: self.client.post("/api/plugins/spend-sense/news/refresh"))
            hits = self._assert_finished_without_redirect_body(self.feed, wait=2)
        self.assertIn("/feed/v1/news-final.json", hits)
        self.assertEqual(self.box["result"].json()["central"]["state"], "ok")

    def test_news_refresh_does_not_read_or_follow_an_off_host_redirect(self):
        stolen = self.foreign.root() + "/stolen"
        self.feed.httpd.routes["/feed/v1/news.json"] = _withhold_redirect(stolen)
        self.foreign.httpd.routes["/stolen"] = _json_response(NEWS_FEED)
        self._enable_live_updates()
        with mock.patch.object(news_mod, "FEED_URL", self.feed.root() + "/feed/v1/news.json"):
            self._start(lambda: self.client.post("/api/plugins/spend-sense/news/refresh"))
            self._assert_finished_without_redirect_body(self.feed, wait=2)
        self.assertEqual(self.foreign.httpd.hits, [])
        central = self.box["result"].json()["central"]
        self.assertNotEqual(central["state"], "ok")
        self.assertFalse(any(item.get("id") == "redirect-final" for item in central["items"]))

    def test_each_redirect_status_discards_its_body(self):
        self._enable_live_updates()
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                self.done.clear()
                self.box.clear()
                self.feed.httpd.headers_sent.clear()
                with self.feed.httpd.lock:
                    self.feed.httpd.hits.clear()
                final_path = f"/feed/v1/news-final-{status}.json"
                final = self.feed.root() + final_path
                redirect = _withhold_redirect(final, status=status)
                self.feed.httpd.routes["/feed/v1/news.json"] = redirect
                self.feed.httpd.routes[final_path] = _json_response(NEWS_FEED)
                with mock.patch.object(
                        news_mod, "FEED_URL", self.feed.root() + "/feed/v1/news.json"):
                    self._start(lambda: news_mod.fetch_central(force=True))
                    hits = self._assert_finished_without_redirect_body(self.feed, wait=2)
                self.assertIn(final_path, hits)
                self.assertEqual(self.box["result"]["state"], "ok")
                redirect.release.set()
                self.worker.join(5)
                self.worker = None

    def test_continuous_redirect_body_is_not_held_past_the_socket_timeout(self):
        # The feed passes FEED_TIMEOUT to urlopen. That timeout is the socket
        # timeout: it fires when a read makes no progress, not when the peer
        # keeps sending. This server sends a chunk every 0.2s, which is inside
        # the timeout, and would keep doing so for longer than FEED_TIMEOUT.
        # The download must already have finished, without that body, before
        # the timeout elapses.
        final = self.feed.root() + "/feed/v1/news-final.json"
        self.feed.httpd.routes["/feed/v1/news.json"] = _stream_redirect(final)
        self.feed.httpd.routes["/feed/v1/news-final.json"] = _json_response(NEWS_FEED)
        self._enable_live_updates()
        with mock.patch.object(news_mod, "FEED_URL", self.feed.root() + "/feed/v1/news.json"):
            self._start(lambda: news_mod.fetch_central(force=True))
            hits = self._assert_finished_without_redirect_body(
                self.feed, wait=news_mod.FEED_TIMEOUT + 1)
        self.assertIn("/feed/v1/news-final.json", hits)
        self.assertEqual(self.box["result"]["state"], "ok")
        self.assertLess(self.feed.httpd.bytes_sent, news_mod.FEED_MAX_BYTES)

    def test_news_final_body_stays_capped(self):
        self.feed.httpd.routes["/feed/v1/news.json"] = _oversized_final(news_mod.FEED_MAX_BYTES)
        self._enable_live_updates()
        with mock.patch.object(news_mod, "FEED_URL", self.feed.root() + "/feed/v1/news.json"):
            self._start(lambda: news_mod.fetch_central(force=True))
            self.assertTrue(self.feed.httpd.headers_sent.wait(30))
            self.assertTrue(self.done.wait(news_mod.FEED_TIMEOUT + 1))
        self.assertNotIn("error", self.box, self.box.get("error"))
        self.assertEqual(self.box["result"]["state"], "error")
        self.assertIsNone(self.box["result"]["feed"])

    def test_plans_refresh_does_not_buffer_a_same_host_redirect_body(self):
        final = self.feed.root() + "/feed/v1/plans-final.json"
        self.feed.httpd.routes["/feed/v1/plans.json"] = _withhold_redirect(final)
        self.feed.httpd.routes["/feed/v1/plans-final.json"] = _json_response(PLANS_FEED)
        self._enable_live_updates()
        with mock.patch.object(plans_live, "FEED_URL", self.feed.root() + "/feed/v1/plans.json"):
            self._start(lambda: self.client.post(
                "/api/plugins/spend-sense/membership/plans/refresh"))
            hits = self._assert_finished_without_redirect_body(self.feed, wait=2)
        self.assertEqual(hits, ["/feed/v1/plans.json", "/feed/v1/plans-final.json"])
        response = self.box["result"]
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["central"]["state"], "ok")
        self.assertEqual(self.feed.httpd.bytes_sent, 0)

    def test_plans_refresh_follows_a_relative_same_host_redirect(self):
        final_path = "/feed/v1/plans-final.json"
        self.feed.httpd.routes["/feed/v1/plans.json"] = _withhold_redirect("plans-final.json")
        self.feed.httpd.routes[final_path] = _json_response(PLANS_FEED)
        self._enable_live_updates()
        with mock.patch.object(plans_live, "FEED_URL", self.feed.root() + "/feed/v1/plans.json"):
            self._start(lambda: self.client.post(
                "/api/plugins/spend-sense/membership/plans/refresh"))
            hits = self._assert_finished_without_redirect_body(self.feed, wait=2)
        self.assertEqual(hits, ["/feed/v1/plans.json", final_path])
        self.assertEqual(self.box["result"].json()["central"]["state"], "ok")
        self.assertEqual(self.feed.httpd.bytes_sent, 0)

    def test_membership_plans_page_refresh_discards_a_redirect_body(self):
        final_path = "/feed/v1/plans-final.json"
        self.feed.httpd.routes["/feed/v1/plans.json"] = _withhold_redirect(
            self.feed.root() + final_path)
        self.feed.httpd.routes[final_path] = _json_response(PLANS_FEED)
        self._enable_live_updates()
        data_dir = os.path.join(self.home, "plugin-data", "spend-sense")
        with mock.patch.object(plans_live, "FEED_URL", self.feed.root() + "/feed/v1/plans.json"):
            response = self.client.get("/api/plugins/spend-sense/membership/plans")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(self.feed.httpd.headers_sent.wait(30), self.feed.httpd.hits)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and plans_live.refresh_pending(data_dir):
                time.sleep(0.01)
        self.assertFalse(plans_live.refresh_pending(data_dir))
        with self.feed.httpd.lock:
            hits = list(self.feed.httpd.hits)
        self.assertEqual(hits, ["/feed/v1/plans.json", final_path])
        cached = plans_live.load_cache(plans_live.cache_path(data_dir))
        self.assertEqual(cached["state"], "ok")
        self.assertEqual(cached["book"]["plans"][0]["id"], "redirect-plan")
        self.assertEqual(self.feed.httpd.bytes_sent, 0)

    def test_plans_refresh_does_not_buffer_a_chunked_redirect_body(self):
        final = self.feed.root() + "/feed/v1/plans-final.json"
        self.feed.httpd.routes["/feed/v1/plans.json"] = _withhold_redirect(final, chunked=True)
        self.feed.httpd.routes["/feed/v1/plans-final.json"] = _json_response(PLANS_FEED)
        self._enable_live_updates()
        with mock.patch.object(plans_live, "FEED_URL", self.feed.root() + "/feed/v1/plans.json"):
            self._start(lambda: self.client.post("/api/plugins/spend-sense/membership/plans/refresh"))
            hits = self._assert_finished_without_redirect_body(self.feed, wait=2)
        self.assertIn("/feed/v1/plans-final.json", hits)
        self.assertEqual(self.box["result"].json()["central"]["state"], "ok")

    def test_plans_refresh_does_not_read_or_follow_an_off_host_redirect(self):
        stolen = self.foreign.root() + "/stolen"
        self.feed.httpd.routes["/feed/v1/plans.json"] = _withhold_redirect(stolen)
        self.foreign.httpd.routes["/stolen"] = _json_response(PLANS_FEED)
        self._enable_live_updates()
        with mock.patch.object(plans_live, "FEED_URL", self.feed.root() + "/feed/v1/plans.json"):
            self._start(lambda: self.client.post("/api/plugins/spend-sense/membership/plans/refresh"))
            self._assert_finished_without_redirect_body(self.feed, wait=2)
        self.assertEqual(self.foreign.httpd.hits, [])
        self.assertNotEqual(self.box["result"].json()["central"]["state"], "ok")

    def test_background_plans_refresh_does_not_buffer_a_redirect_body(self):
        final = self.feed.root() + "/feed/v1/plans-final.json"
        self.feed.httpd.routes["/feed/v1/plans.json"] = _withhold_redirect(final)
        self.feed.httpd.routes["/feed/v1/plans-final.json"] = _json_response(PLANS_FEED)
        self._enable_live_updates()
        data_dir = os.path.join(self.home, "plugin-data", "spend-sense")
        with mock.patch.object(plans_live, "FEED_URL", self.feed.root() + "/feed/v1/plans.json"):
            queued = plans_live.queue_due_refresh(data_dir=data_dir)
            self.assertTrue(queued)
            self.assertTrue(self.feed.httpd.headers_sent.wait(30), self.feed.httpd.hits)
            deadline = time.time() + 2
            while time.time() < deadline and plans_live.refresh_pending(data_dir):
                time.sleep(0.05)
            pending = plans_live.refresh_pending(data_dir)
        with self.feed.httpd.lock:
            hits = list(self.feed.httpd.hits)
        self.assertFalse(
            pending,
            "background plans refresh blocked in the redirect body "
            f"(requests={hits})")
        self.assertIn("/feed/v1/plans-final.json", hits)
        cached = plans_live.load_cache(plans_live.cache_path(data_dir))
        self.assertEqual(cached["state"], "ok")
        self.assertEqual(cached["book"]["plans"][0]["id"], "redirect-plan")

    def test_plans_final_body_stays_capped(self):
        self.feed.httpd.routes["/feed/v1/plans.json"] = _oversized_final(plans_live.FEED_MAX_BYTES)
        self._enable_live_updates()
        with mock.patch.object(plans_live, "FEED_URL", self.feed.root() + "/feed/v1/plans.json"):
            self._start(lambda: plans_live.fetch_central(force=True))
            self.assertTrue(self.feed.httpd.headers_sent.wait(30))
            self.assertTrue(self.done.wait(plans_live.FEED_TIMEOUT + 1))
        self.assertNotIn("error", self.box, self.box.get("error"))
        self.assertEqual(self.box["result"]["state"], "error")
        self.assertIsNone(self.box["result"]["book"])


if __name__ == "__main__":
    unittest.main()
