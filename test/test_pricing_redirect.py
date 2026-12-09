"""Redirects in the pricing fetches must stay on the registered host.

The daily source check and the pricing-drift script download a registered
pricing URL with the default opener. These tests are the spec for pinning that
download to the URL's own host: they fail while an off-host redirect is
followed, and they pass once a redirect is acted on only when its host is
still the registered one.

A fix that fetches the other host and then discards the body still fails.
A fix that checks the registered URL, requests it again, and follows whatever
that second response says still fails. A same-host redirect must still be
parsed, so disabling every redirect is not a fix.

``scripts/catalogue-maintain.py`` reads pages through
``catalogue_sources.fetch``, so the fetch tests cover it. ``news.fetch_central``
and ``membership_live.fetch_central`` also open URLs, and they are not part of
this suite: those URLs are the product's own feed host, not a pricing page.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request
from unittest import mock

from wolfmark_ledger import catalogue_sources as S
from wolfmark_ledger import pinned_http
from wolfmark_ledger.pinned_http import _OriginBoundRedirectHandler, _origin, open_pinned
from wolfmark_ledger import source_check as C


class PinnedOpenerDeadlineTests(unittest.TestCase):
    def test_total_deadline_is_opt_in(self):
        response = object()
        opener = mock.Mock()
        opener.open.return_value = response
        with (mock.patch.object(pinned_http, "build_opener", return_value=opener) as build_opener,
              mock.patch.object(pinned_http, "_deadline_urlopen") as deadline_urlopen):
            result = open_pinned("https://catalogue.example/pricing", timeout=20)
        self.assertIs(result, response)
        build_opener.assert_called_once()
        opener.open.assert_called_once()
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 20)
        deadline_urlopen.assert_not_called()

ROOT = Path(__file__).resolve().parent.parent
CATALOGUE = ROOT / "catalogue"
FIX = ROOT / "test" / "fixtures" / "catalogue"
OPENCODE_PAGE = (FIX / "baseline" / "sources" / "opencode-go-plan.txt").read_text(encoding="utf-8")

# Distinctive plan cell. It is not in the committed catalogue, so the only way
# it can reach a report is by being parsed out of a fetched body.
MARKER = "SSRFPLAN9F3C"
PRICE = "917263"
FOREIGN_PAGE = """<html><body><table>
<tr><th>Feature</th><th>Individual</th><th>Teams</th><th>Enterprise SSRFPLAN9F3C</th></tr>
<tr><td>Platform plan</td><td>$0</td><td>$15/user/month</td><td>$917263/user/month</td></tr>
</table></body></html>
"""
def _actions_job_summary(report: dict) -> str:
    """Text the source-check workflow writes to the Actions job summary.

    Mirrors the inline script in .github/workflows/source-check.yml. The
    report itself is what that workflow uploads.
    """
    lines = [
        f"## Source check {report['generated_at']}",
        f"changes: {len(report['changes'])} | blocking: {len(report['blocking'])}",
    ]
    for change in report["changes"]:
        lines.append(f"- {change['key']} {change['summary']}")
    unreadable = [
        entry["source_id"] + " (" + str(entry["snapshot_status"]) + ")"
        for entry in report["sources"]
        if not entry["usable"]
    ]
    if unreadable:
        lines.append("unreadable sources, not compared: " + ", ".join(unreadable))
    return "\n".join(lines)


def _published(report: dict, out: Path, stdout: str) -> str:
    parts = [stdout, _actions_job_summary(report), json.dumps(report)]
    candidates = out.parent / "candidates"
    if candidates.is_dir():
        for path in sorted(candidates.iterdir()):
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


class _App:
    def __init__(self):
        self.requests = []
        self.routes = {}
        self.hops = 0
        self.lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        app = self.server.app
        with app.lock:
            app.requests.append(path)
            route = app.routes.get(path)
        if route is None:
            self._send(404, b"")
            return
        status, headers, body = route()
        self._send(status, body, headers)

    def _send(self, status, body, headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler):
        self.connections = 0
        super().__init__(server_address, handler)

    def get_request(self):
        request, address = super().get_request()
        self.connections += 1
        return request, address


class _Sink:
    """Accepts TCP connections and records them. Speaks no protocol."""

    def __init__(self, host):
        self.accepts = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self.accepts += 1
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()

    def reset(self):
        with self._lock:
            self.accepts = 0

    def count(self):
        with self._lock:
            return self.accepts

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


def _redirect(location, code=302):
    def route():
        return code, {"Location": location}, b""
    return route


def _page(body, content_type):
    def route():
        return 200, {"Content-Type": content_type}, body
    return route


class PricingRedirectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proxy_environment = mock.patch.dict(os.environ, {
            "http_proxy": "", "https_proxy": "", "all_proxy": "", "ftp_proxy": "",
            "HTTP_PROXY": "", "HTTPS_PROXY": "", "ALL_PROXY": "", "FTP_PROXY": "",
            "no_proxy": "127.0.0.1,localhost,::1",
            "NO_PROXY": "127.0.0.1,localhost,::1",
        })
        cls.proxy_environment.start()
        cls.addClassCleanup(cls.proxy_environment.stop)
        cls.reg_app = _App()
        cls.foreign_app = _App()
        cls.reg = _Server(("127.0.0.1", 0), _Handler)
        cls.reg.app = cls.reg_app
        cls.foreign = _Server(("127.0.0.1", 0), _Handler)
        cls.foreign.app = cls.foreign_app
        cls.reg_port = cls.reg.server_address[1]
        cls.foreign_port = cls.foreign.server_address[1]
        cls.reg_thread = threading.Thread(target=cls.reg.serve_forever, daemon=True)
        cls.foreign_thread = threading.Thread(target=cls.foreign.serve_forever, daemon=True)
        cls.reg_thread.start()
        cls.foreign_thread.start()
        cls.ftp_sink = _Sink("127.0.0.1")
        cls.foreign_root = f"http://127.0.0.1:{cls.foreign_port}"
        cls.reg_root = f"http://127.0.0.1:{cls.reg_port}"

    @classmethod
    def tearDownClass(cls):
        cls.reg.shutdown()
        cls.foreign.shutdown()
        cls.reg.server_close()
        cls.foreign.server_close()
        cls.ftp_sink.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for app in (self.reg_app, self.foreign_app):
            with app.lock:
                app.requests.clear()
                app.routes.clear()
                app.hops = 0
        self.ftp_sink.reset()

    def tearDown(self):
        self.tmp.cleanup()

    def _catalogue(self, source_id, url):
        dest = Path(self.tmp.name) / "catalogue"
        dest.mkdir()
        shutil.copy(CATALOGUE / "plans.json", dest / "plans.json")
        shutil.copytree(CATALOGUE / "baselines", dest / "baselines")
        data = json.loads((CATALOGUE / "sources.json").read_text(encoding="utf-8"))
        matched = False
        for row in data["sources"]:
            if row.get("id") == source_id:
                row["url"] = url
                row["status"] = "fetched"
                row["parsed"] = True
                matched = True
        if not matched:
            raise AssertionError(f"no source {source_id}")
        (dest / "sources.json").write_text(json.dumps(data), encoding="utf-8")
        return dest

    def _run_check(self, source_id, url):
        catalogue = self._catalogue(source_id, url)
        out = Path(self.tmp.name) / "source-check" / "report.json"
        stdout = io.StringIO()
        with mock.patch("sys.stdout", stdout):
            C.main(["--catalogue-dir", str(catalogue), "--sources", source_id,
                    "--out", str(out)])
        report = json.loads(out.read_text(encoding="utf-8"))
        return report, out, stdout.getvalue()

    def _assert_foreign_untouched(self, published):
        with self.foreign_app.lock:
            seen = list(self.foreign_app.requests)
        self.assertEqual(seen, [], f"redirect target was requested: {seen}")
        self.assertNotIn(MARKER, published)
        self.assertNotIn(PRICE, published)

    def test_redirect_chain_is_not_followed_or_published(self):
        # First response stays on the registered host. The next hop, and any
        # second request for the registered URL, names the other host. The
        # runner must not open that host, and the plan cells on it must not
        # reach the report or the job summary.
        foreign_page = self.foreign_root + "/stolen"

        def registered():
            with self.reg_app.lock:
                self.reg_app.hops += 1
                hop = self.reg_app.hops
            if hop % 2 == 1:
                return 302, {"Location": self.reg_root + "/mid"}, b""
            return 302, {"Location": foreign_page}, b""

        self.reg_app.routes["/pricing"] = registered
        self.reg_app.routes["/mid"] = _redirect(foreign_page)
        self.foreign_app.routes["/stolen"] = _page(FOREIGN_PAGE, "text/html; charset=utf-8")

        report, out, stdout = self._run_check(
            "kilocode-pricing", self.reg_root + "/pricing")
        with self.reg_app.lock:
            self.assertEqual(self.reg_app.requests, ["/pricing", "/mid"])
        self._assert_foreign_untouched(_published(report, out, stdout))

    def test_direct_cross_host_redirect_is_not_fetched(self):
        stolen = f"http://localhost:{self.reg_port}/stolen"
        self.reg_app.routes["/pricing"] = _redirect(stolen)
        result = S.fetch({
            "id": "kilocode-pricing",
            "url": self.reg_root + "/pricing",
            "status": "fetched",
        })
        with self.reg_app.lock:
            self.assertIn("/pricing", self.reg_app.requests)
        with self.reg_app.lock:
            seen = list(self.reg_app.requests)
        self.assertEqual(seen, ["/pricing"], f"different hostname was requested: {seen}")
        self.assertNotIn(MARKER, result.get("body") or "")
        self.assertNotIn(PRICE, result.get("body") or "")
        self.assertNotIn(MARKER, result.get("error") or "")

    def test_rejected_redirect_error_is_closed_without_following_the_target(self):
        self.reg_app.routes["/pricing"] = _redirect(self.foreign_root + "/stolen")
        with self.assertRaises(HTTPError):
            open_pinned(self.reg_root + "/pricing", timeout=2)

        with self.reg_app.lock:
            self.assertEqual(self.reg_app.requests, ["/pricing"])
        with self.foreign_app.lock:
            self.assertEqual(self.foreign_app.requests, [])

    def test_redirect_response_is_closed_without_reading_its_body(self):
        class _Response:
            def __init__(self):
                self.read_calls = 0
                self.close_calls = 0

            def read(self, *args, **kwargs):
                self.read_calls += 1
                return b"redirect body"

            def close(self):
                self.close_calls += 1

        response = _Response()
        request = Request(self.reg_root + "/pricing")
        headers = Message()
        headers["Location"] = self.foreign_root + "/stolen"
        handler = _OriginBoundRedirectHandler(_origin(self.reg_root))
        with self.assertRaises(HTTPError):
            handler.http_error_302(request, response, 302, "Found", headers)
        self.assertEqual(response.read_calls, 0)
        self.assertEqual(response.close_calls, 1)

    def test_same_host_different_port_redirect_is_not_fetched(self):
        self.reg_app.routes["/pricing"] = _redirect(self.foreign_root + "/stolen")
        self.foreign_app.routes["/stolen"] = _page(FOREIGN_PAGE, "text/html; charset=utf-8")
        S.fetch({"id": "kilocode-pricing", "url": self.reg_root + "/pricing", "status": "fetched"})
        with self.foreign_app.lock:
            self.assertEqual(self.foreign_app.requests, [])

    def test_every_supported_redirect_status_is_origin_checked(self):
        statuses = (301, 302, 303, 307, 308)
        for status in statuses:
            path = f"/status-{status}"
            self.reg_app.routes[path] = _redirect(self.foreign_root + f"/stolen-{status}", status)
            S.fetch({"id": "kilocode-pricing", "url": self.reg_root + path, "status": "fetched"})
        with self.foreign_app.lock:
            self.assertEqual(self.foreign_app.requests, [])

    def test_protocol_relative_redirect_is_not_fetched(self):
        location = f"//{self.foreign.server_address[0]}:{self.foreign_port}/stolen"
        self.reg_app.routes["/pricing"] = _redirect(location)
        self.foreign_app.routes["/stolen"] = _page(FOREIGN_PAGE, "text/html; charset=utf-8")
        result = S.fetch({
            "id": "kilocode-pricing",
            "url": self.reg_root + "/pricing",
            "status": "fetched",
        })
        with self.foreign_app.lock:
            seen = list(self.foreign_app.requests)
        self.assertEqual(seen, [], f"protocol-relative redirect was requested: {seen}")
        self.assertNotIn(MARKER, result.get("body") or "")

    def test_https_redirect_target_is_not_contacted(self):
        before = self.reg.connections
        self.reg_app.routes["/pricing"] = _redirect(f"https://127.0.0.1:{self.reg_port}/stolen")
        S.fetch({
            "id": "kilocode-pricing",
            "url": self.reg_root + "/pricing",
            "status": "fetched",
        })
        self.assertEqual(self.reg.connections, before + 1, "HTTPS redirect opened another connection")

    def test_ftp_redirect_target_is_not_contacted(self):
        self.reg_app.routes["/pricing"] = _redirect(f"ftp://127.0.0.1:{self.ftp_sink.port}/stolen")
        S.fetch({
            "id": "kilocode-pricing",
            "url": self.reg_root + "/pricing",
            "status": "fetched",
        })
        self.assertEqual(self.ftp_sink.count(), 0, "FTP redirect opened another connection")

    def test_same_host_redirect_is_still_parsed(self):
        self.reg_app.routes["/start"] = _redirect("/plans")
        self.reg_app.routes["/plans"] = _page(OPENCODE_PAGE, "text/plain; charset=utf-8")
        fetched = S.fetch({
            "id": "opencode-go-plan",
            "url": self.reg_root + "/start",
            "status": "fetched",
        })
        self.assertEqual(fetched["status"], "fetched")
        self.assertIn("$10/month", fetched["body"])
        with self.reg_app.lock:
            self.assertIn("/plans", self.reg_app.requests)
        report, _out, _stdout = self._run_check(
            "opencode-go-plan", self.reg_root + "/start")
        entry = next(row for row in report["sources"]
                     if row["source_id"] == "opencode-go-plan")
        self.assertTrue(entry["usable"])
        self.assertEqual(entry["snapshot_status"], "fetched")
        self.assertEqual(entry["status"], "unchanged")
        self.assertEqual(report["changes"], [])

if __name__ == "__main__":
    unittest.main()
