from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory

from cmarkgfm import github_flavored_markdown_to_html

CATALOGUE_MAX_BYTES = 16 * 1024 * 1024
MAX_DELIVERED = CATALOGUE_MAX_BYTES + 1 + 8 * 1024 * 1024
OVERSIZE_BYTES = CATALOGUE_MAX_BYTES + 48 * 1024 * 1024
NEST_DEPTH = 12000

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pricing-drift.py"
BUNDLED = ROOT / "catalogue" / "rates.json"
PROBE = "drift-cap-probe"
MARKER = "unregistered-provider-probe"


def _catalogue(size: int | None = None) -> bytes:
    prefix = (
        '{"providers":{"%s":{"models":{"probe-model":'
        '{"cost":{"input":1,"output":2},"pad":"' % PROBE
    ).encode()
    suffix = b'"}}}}}'
    minimum = len(prefix) + len(suffix)
    if size is None:
        size = minimum
    if size < minimum:
        raise ValueError(f"catalogue cannot be smaller than {minimum} bytes")
    return prefix + b"A" * (size - minimum) + suffix


def _nested() -> bytes:
    return b"[" * NEST_DEPTH + b"0" + b"]" * NEST_DEPTH


class _Reply:
    def __init__(self, status: int, headers: dict[str, str], body: bytes, *,
                 chunked: bool = False, content_length: int | None = None):
        self.status = status
        self.headers = headers
        self.body = body
        self.chunked = chunked
        self.content_length = content_length


class _Server:
    def __init__(self, routes: dict[str, _Reply]):
        self.routes = routes
        self.requests: list[str] = []
        self.payload_sent: dict[str, int] = {}
        self.finished: dict[str, threading.Event] = {}
        self.error: BaseException | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def url(self, path: str = "/api.json") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def wait_for(self, path: str, timeout: float = 5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if path in self.requests:
                    return True
            time.sleep(0.01)
        return False

    def wait_finished(self, path: str, timeout: float = 8) -> bool:
        with self._lock:
            event = self.finished.setdefault(path, threading.Event())
        return event.wait(timeout)

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=8)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _address = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle(conn)
            except BaseException as exc:
                self.error = exc
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(5)
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024)
        received = b""
        while b"\r\n\r\n" not in received:
            chunk = conn.recv(4096)
            if not chunk:
                return
            received += chunk
            if len(received) > 65536:
                return
        request_line = received.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        parts = request_line.split(" ", 2)
        path = parts[1].split("?", 1)[0] if len(parts) > 1 else "/"
        with self._lock:
            self.requests.append(path)
            reply = self.routes.get(path)
            done = self.finished.setdefault(path, threading.Event())
        if reply is None:
            reply = _Reply(404, {}, b"")
        sent = self._send(conn, reply)
        with self._lock:
            self.payload_sent[path] = self.payload_sent.get(path, 0) + sent
        done.set()

    def _send(self, conn: socket.socket, reply: _Reply) -> int:
        if reply.chunked:
            head = (
                f"HTTP/1.1 {reply.status} X\r\n"
                "Content-Type: application/json\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
            self._push(conn, head)
            return self._push_chunked(conn, reply.body)
        headers = "".join(f"{name}: {value}\r\n" for name, value in reply.headers.items())
        content_length = len(reply.body) if reply.content_length is None else reply.content_length
        head = (
            f"HTTP/1.1 {reply.status} X\r\n"
            f"Content-Length: {content_length}\r\n"
            f"{headers}Connection: close\r\n\r\n"
        ).encode()
        self._push(conn, head)
        return self._push(conn, reply.body)

    def _push(self, conn: socket.socket, blob: bytes) -> int:
        sent = 0
        view = memoryview(blob)
        try:
            while sent < len(view):
                count = conn.send(view[sent:sent + 4096])
                if count <= 0:
                    break
                sent += count
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        return sent

    def _push_chunked(self, conn: socket.socket, body: bytes) -> int:
        sent = 0
        for start in range(0, len(body), 4096):
            piece = body[start:start + 4096]
            frame = b"%X\r\n%s\r\n" % (len(piece), piece)
            pushed = self._push(conn, frame)
            overhead = len(frame) - len(piece)
            if pushed <= overhead:
                break
            sent += min(len(piece), pushed - overhead)
            if pushed < len(frame):
                break
        else:
            self._push(conn, b"0\r\n\r\n")
        return sent


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(name, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    return env


class _Outcome:
    def __init__(self, proc: subprocess.CompletedProcess[bytes], report: str | None, sidecar: str | None):
        self.proc = proc
        self.report = report
        self.sidecar = sidecar


def _run(url: str, bundled: Path = BUNDLED) -> _Outcome:
    with TemporaryDirectory() as directory:
        out = Path(directory) / "pricing-drift.md"
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--url", url, "--out", str(out), "--bundled", str(bundled)],
            cwd=ROOT,
            capture_output=True,
            timeout=60,
            env=_child_env(),
            check=False,
        )
        sidecar = out.with_suffix(".json")
        return _Outcome(
            proc,
            out.read_text(encoding="utf-8") if out.is_file() else None,
            sidecar.read_text(encoding="utf-8") if sidecar.is_file() else None,
        )


class PricingDriftDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.nested = _nested()
        if len(cls.nested) > CATALOGUE_MAX_BYTES:
            raise AssertionError("nested fixture is larger than the download limit")

    def test_a_catalogue_inside_the_limit_is_compared(self) -> None:
        self._assert_compared(_catalogue())

    def test_a_catalogue_of_exactly_16_mib_is_compared(self) -> None:
        self._assert_compared(_catalogue(CATALOGUE_MAX_BYTES))

    def test_one_byte_over_the_limit_is_refused(self) -> None:
        self._assert_refused(self._exchange(_Reply(
            200, {"Content-Type": "application/json"}, _catalogue(CATALOGUE_MAX_BYTES + 1))))

    def test_an_oversize_body_is_refused_before_it_is_consumed(self) -> None:
        outcome, server = self._exchange_tracked(_Reply(
            200, {"Content-Type": "application/json"}, _catalogue(OVERSIZE_BYTES)))
        self._assert_refused(outcome)
        self.assertLess(server.payload_sent.get("/api.json", 0), MAX_DELIVERED)

    def test_a_chunked_oversize_body_is_refused_before_it_is_consumed(self) -> None:
        outcome, server = self._exchange_tracked(_Reply(
            200, {}, _catalogue(OVERSIZE_BYTES), chunked=True))
        self._assert_refused(outcome)
        self.assertLess(server.payload_sent.get("/api.json", 0), MAX_DELIVERED)

    def test_a_same_origin_redirect_to_an_oversize_catalogue_is_refused(self) -> None:
        server = _Server({
            "/api.json": _Reply(302, {"Location": "/final"}, b""),
            "/final": _Reply(200, {"Content-Type": "application/json"}, _catalogue(OVERSIZE_BYTES)),
        })
        try:
            outcome = _run(server.url())
            self.assertTrue(server.wait_finished("/api.json"))
            self.assertTrue(server.wait_finished("/final"))
        finally:
            server.close()
        self.assertIsNone(server.error)
        self._assert_refused(outcome)
        self.assertLess(server.payload_sent["/final"], MAX_DELIVERED)

    def test_an_oversize_redirect_entity_is_not_consumed(self) -> None:
        server = _Server({
            "/api.json": _Reply(
                302, {"Location": "/final", "Content-Type": "application/json"},
                _catalogue(OVERSIZE_BYTES)),
            "/final": _Reply(200, {"Content-Type": "application/json"}, _catalogue()),
        })
        try:
            outcome = _run(server.url())
            self.assertTrue(server.wait_finished("/api.json"))
            self.assertTrue(server.wait_finished("/final"))
        finally:
            server.close()
        self.assertIsNone(server.error)
        self.assertLess(server.payload_sent.get("/api.json", 0), MAX_DELIVERED)
        self.assertEqual(outcome.proc.returncode, 0, outcome.proc.stderr.decode(errors="replace"))
        self.assertIsNotNone(outcome.report)
        assert outcome.report is not None
        self.assertIn(PROBE, outcome.report)

    def test_a_same_origin_redirect_to_a_catalogue_inside_the_limit_is_compared(self) -> None:
        server = _Server({
            "/api.json": _Reply(302, {"Location": "/final"}, b""),
            "/final": _Reply(200, {"Content-Type": "application/json"}, _catalogue()),
        })
        try:
            outcome = _run(server.url())
            self.assertTrue(server.wait_finished("/api.json"))
            self.assertTrue(server.wait_finished("/final"))
        finally:
            server.close()
        self.assertIsNone(server.error)
        self.assertEqual(outcome.proc.returncode, 0, outcome.proc.stderr.decode(errors="replace"))
        self.assertIsNotNone(outcome.report)
        assert outcome.report is not None
        self.assertIn(PROBE, outcome.report)

    def test_an_off_origin_redirect_is_not_contacted(self) -> None:
        foreign = _Server({"/rates.json": _Reply(
            200, {"Content-Type": "application/json"},
            json.dumps({"providers": {MARKER: {"models": {"leak": {
                "cost": {"input": 917263, "output": 1}}}}}}).encode())})
        registered = _Server({"/api.json": _Reply(
            302, {"Location": foreign.url("/rates.json")}, b"")})
        try:
            outcome = _run(registered.url())
            registered.wait_finished("/api.json")
        finally:
            registered.close()
            foreign.close()
        self.assertIsNone(registered.error)
        self.assertEqual(foreign.requests, [])
        self._assert_clean_failure(outcome)
        self.assertNotIn(MARKER.encode(), outcome.proc.stdout)

    def test_deeply_nested_json_is_a_clean_error(self) -> None:
        self._assert_clean_failure(self._exchange(_Reply(
            200, {"Content-Type": "application/json"}, self.nested)))

    def test_deeply_nested_json_after_a_same_origin_redirect_is_a_clean_error(self) -> None:
        server = _Server({
            "/api.json": _Reply(302, {"Location": "/final"}, b""),
            "/final": _Reply(200, {"Content-Type": "application/json"}, self.nested),
        })
        try:
            outcome = _run(server.url())
            server.wait_finished("/api.json")
            server.wait_finished("/final")
        finally:
            server.close()
        self.assertIsNone(server.error)
        self._assert_clean_failure(outcome)

    def test_malformed_json_does_not_write_a_report(self) -> None:
        self._assert_clean_failure(self._exchange(_Reply(
            200, {"Content-Type": "application/json"}, b'{"providers":')))

    def test_malformed_catalogue_shape_does_not_write_a_report(self) -> None:
        document = {
            "providers": {PROBE: {
                "models": {"probe-model": {
                    "cost": {"input": 1, "output": 2, "tiers": 5},
                }},
            }},
        }
        self._assert_clean_failure(self._exchange(_Reply(
            200, {"Content-Type": "application/json"}, json.dumps(document).encode())))

    def test_non_object_provider_models_do_not_appear_as_removed(self) -> None:
        cost = {"input": 1, "output": 2}
        baseline = {"providers": {
            "bad-provider": {"models": {"old-model": {"cost": cost}}},
            "kept-provider": {"models": {"kept-model": {"cost": cost}}},
        }}
        current = {"providers": {
            "bad-provider": {"models": 5},
            "kept-provider": {"models": {"kept-model": {"cost": cost}}},
        }}
        with TemporaryDirectory() as directory:
            bundled = Path(directory) / "bundled.json"
            bundled.write_text(json.dumps(baseline), encoding="utf-8")
            outcome = self._exchange(
                _Reply(200, {"Content-Type": "application/json"}, json.dumps(current).encode()),
                bundled=bundled)
        self._assert_clean_failure(outcome)

    def test_non_object_model_entries_do_not_appear_as_removed(self) -> None:
        cost = {"input": 1, "output": 2}
        baseline = {"providers": {"provider": {"models": {
            "removed-model": {"cost": cost},
            "kept-model": {"cost": cost},
        }}}}
        current = {"providers": {"provider": {"models": {
            "removed-model": 5,
            "kept-model": {"cost": cost},
        }}}}
        with TemporaryDirectory() as directory:
            bundled = Path(directory) / "bundled.json"
            bundled.write_text(json.dumps(baseline), encoding="utf-8")
            outcome = self._exchange(
                _Reply(200, {"Content-Type": "application/json"}, json.dumps(current).encode()),
                bundled=bundled)
        self._assert_clean_failure(outcome)

    def test_object_tiers_do_not_allow_a_misleading_report(self) -> None:
        document = {"providers": {PROBE: {"models": {"probe-model": {
            "cost": {"input": 1, "output": 2,
                     "tiers": {"threshold": 100, "input": 3, "output": 4}},
        }}}}}
        self._assert_clean_failure(self._exchange(_Reply(
            200, {"Content-Type": "application/json"}, json.dumps(document).encode())))

    def test_flat_map_provider_shape_remains_supported(self) -> None:
        document = {"flat-provider": {
            "flat-model": {"cost": {"input": 1, "output": 2}},
        }}
        with TemporaryDirectory() as directory:
            bundled = Path(directory) / "bundled.json"
            bundled.write_text(json.dumps(document), encoding="utf-8")
            outcome = self._exchange(
                _Reply(200, {"Content-Type": "application/json"}, json.dumps(document).encode()),
                bundled=bundled)
        self.assertEqual(outcome.proc.returncode, 0, outcome.proc.stderr.decode(errors="replace"))
        self.assertIsNotNone(outcome.report)

    def test_valid_json_shorter_than_content_length_is_rejected(self) -> None:
        document = {"providers": {PROBE: {"models": {"model": {
            "cost": {"input": 1, "output": 2},
        }}}}}
        body = json.dumps(document).encode()
        self._assert_clean_failure(self._exchange(_Reply(
            200, {"Content-Type": "application/json"}, body,
            content_length=len(body) + 7)))

    def test_valid_json_without_priced_providers_does_not_write_a_report(self) -> None:
        self._assert_clean_failure(self._exchange(_Reply(
            200, {"Content-Type": "application/json"}, b'{"providers":{}}')))

    def test_json_delimiters_inside_a_string_do_not_count_as_nesting(self) -> None:
        document = {
            "providers": {PROBE: {
                "models": {"probe-model": {
                    "cost": {"input": 1, "output": 2},
                    "description": "[{" * 100,
                }},
            }},
        }
        body = json.dumps(document).encode()
        self._assert_compared(body)

    def test_hostile_identifiers_render_literally_and_remain_raw_in_json(self) -> None:
        provider = 'vendor`|[click](https://evil.example)'
        model = 'model``|![pixel](https://evil.example/pixel)'
        boundary_provider = "provider`"
        boundary_model = "`model"
        spaced_provider = " provider "
        spaced_model = " model "
        added_provider = 'new`|[visit](https://evil.example)'
        added_model = 'new``<img src=//evil.example/pixel>'
        baseline = {"providers": {
            provider: {"models": {model: {"cost": {"input": 1, "output": 2}}}},
            boundary_provider: {"models": {boundary_model: {
                "cost": {"input": 1, "output": 2},
            }}},
            spaced_provider: {"models": {spaced_model: {
                "cost": {"input": 1, "output": 2},
            }}},
        }}
        current = {"providers": {
            provider: {"models": {
                model: {"cost": {"input": 2, "output": 3}},
                added_model: {"cost": {"input": 4, "output": 5}},
            }},
            boundary_provider: {"models": {boundary_model: {
                "cost": {"input": 2, "output": 3},
            }}},
            spaced_provider: {"models": {spaced_model: {
                "cost": {"input": 2, "output": 3},
            }}},
            added_provider: {"models": {added_model: {"cost": {"input": 4, "output": 5}}}},
        }}

        with TemporaryDirectory() as directory:
            bundled = Path(directory) / "bundled.json"
            bundled.write_text(json.dumps(baseline), encoding="utf-8")
            outcome = self._exchange(
                _Reply(200, {"Content-Type": "application/json"}, json.dumps(current).encode()),
                bundled=bundled)

        self.assertEqual(outcome.proc.returncode, 0, outcome.proc.stderr.decode(errors="replace"))
        self.assertIsNotNone(outcome.report)
        self.assertIsNotNone(outcome.sidecar)
        assert outcome.report is not None and outcome.sidecar is not None

        class _RenderedHtml(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.tags = []
                self.text = []
                self.code_contents = []
                self.current_code = None

            def handle_starttag(self, tag, attrs):
                self.tags.append(tag)
                if tag == "code":
                    self.current_code = []

            def handle_endtag(self, tag):
                if tag == "code" and self.current_code is not None:
                    self.code_contents.append("".join(self.current_code))
                    self.current_code = None

            def handle_data(self, data):
                self.text.append(data)
                if self.current_code is not None:
                    self.current_code.append(data)

        rendered = _RenderedHtml()
        rendered.feed(github_flavored_markdown_to_html(outcome.report))
        visible = "".join(rendered.text)
        for identifier in (provider, model, added_provider, added_model):
            self.assertIn(identifier, visible)
        self.assertIn(boundary_provider, rendered.code_contents)
        self.assertIn(boundary_model, rendered.code_contents)
        self.assertIn(spaced_provider, rendered.code_contents)
        self.assertIn(spaced_model, rendered.code_contents)
        self.assertNotIn("a", rendered.tags)
        self.assertNotIn("img", rendered.tags)

        sidecar = json.loads(outcome.sidecar)
        self.assertEqual(sidecar["added_providers"], [added_provider])
        self.assertEqual(sidecar["added_models"], [[provider, added_model]])
        changes = {(row["provider"], row["model"]): row for row in sidecar["rate_changes"]}
        self.assertEqual(changes[(provider, model)]["provider"], provider)
        self.assertEqual(changes[(provider, model)]["model"], model)
        self.assertEqual(changes[(boundary_provider, boundary_model)]["provider"], boundary_provider)
        self.assertEqual(changes[(spaced_provider, spaced_model)]["model"], spaced_model)

    def _assert_compared(self, body: bytes) -> None:
        outcome = self._exchange(_Reply(200, {"Content-Type": "application/json"}, body))
        self.assertEqual(outcome.proc.returncode, 0, outcome.proc.stderr.decode(errors="replace"))
        self.assertNotIn(b"Traceback", outcome.proc.stderr)
        self.assertIsNotNone(outcome.report)
        assert outcome.report is not None
        self.assertIn(PROBE, outcome.report)
        self.assertIsNotNone(outcome.sidecar)

    def _assert_refused(self, outcome: _Outcome) -> None:
        self.assertNotEqual(outcome.proc.returncode, 0)
        self.assertNotIn(b"Traceback", outcome.proc.stderr)
        self.assertIsNone(outcome.report)
        self.assertIsNone(outcome.sidecar)
        self.assertNotIn(PROBE.encode(), outcome.proc.stdout)

    def _assert_clean_failure(self, outcome: _Outcome) -> None:
        self.assertNotEqual(outcome.proc.returncode, 0)
        self.assertNotIn(b"Traceback", outcome.proc.stderr)
        self.assertIsNone(outcome.report)
        self.assertIsNone(outcome.sidecar)

    def _exchange(self, reply: _Reply, bundled: Path = BUNDLED) -> _Outcome:
        return self._exchange_tracked(reply, bundled=bundled)[0]

    def _exchange_tracked(self, reply: _Reply, bundled: Path = BUNDLED) -> tuple[_Outcome, _Server]:
        server = _Server({"/api.json": reply})
        try:
            outcome = _run(server.url(), bundled=bundled)
            self.assertTrue(server.wait_for("/api.json"))
            self.assertTrue(server.wait_finished("/api.json"))
        finally:
            server.close()
        self.assertIsNone(server.error)
        return outcome, server


if __name__ == "__main__":
    unittest.main()
