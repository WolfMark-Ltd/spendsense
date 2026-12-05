"""The pricing drift script must bound the catalogue it downloads.

``scripts/pricing-drift.py`` fetches the live catalogue with
``urllib.request.urlopen`` and ``response.read()``, then decodes and parses
whatever came back. News and plan feeds already stop at ``FEED_MAX_BYTES``
and refuse the rest before decoding. A catalogue body, including one reached
by a redirect and one carried as the redirect's own entity, has to stop at
that same cap. A document nested deeply enough to exhaust the JSON parser's
C recursion budget has to end the run as an error, not an unhandled crash.

These tests speak HTTP to the real script. They fail while an oversized body
is accepted or fully consumed, and while a nested document prints a traceback.
A catalogue inside the cap, including one reached by a redirect, is still compared.

``wolfmark_ledger.catalogue_sources.fetch``, ``news.fetch_central`` and
``membership_live`` already cap their reads, so they are not covered here.
``--cache`` reads a file the operator passed on the command line; that path
is not a network body.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from wolfmark_ledger.membership_live import FEED_MAX_BYTES as PLANS_FEED_MAX_BYTES
from wolfmark_ledger.news import FEED_MAX_BYTES as NEWS_FEED_MAX_BYTES

# News and plans both stop at this size. The drift download must too.
CATALOGUE_MAX_BYTES = NEWS_FEED_MAX_BYTES
# read(cap + 1) is how those feeds notice the overflow. Kernel buffering can
# deliver a little more than the process keeps; it cannot deliver a body that
# was actually consumed whole.
MAX_DELIVERED = CATALOGUE_MAX_BYTES + 1 + 256 * 1024
# Large enough that consuming it, not merely touching the cap, exceeds MAX_DELIVERED.
OVERSIZE_BYTES = 2 * 1024 * 1024
# Above CPython 3.12's C recursion budget (C_RECURSION_LIMIT, 10000 on this
# platform). sys.setrecursionlimit does not raise that budget.
NEST_DEPTH = 12000

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pricing-drift.py"
BUNDLED = ROOT / "catalogue" / "rates.json"
PROBE = "drift-cap-probe"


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
    return prefix + (b"A" * (size - minimum)) + suffix


def _nested() -> bytes:
    return b"[" * NEST_DEPTH + b"0" + b"]" * NEST_DEPTH


class _Reply:
    def __init__(self, status: int, headers: dict[str, str], body: bytes, *, chunked: bool = False):
        self.status = status
        self.headers = headers
        self.body = body
        self.chunked = chunked


class _Server:
    """One HTTP connection. Counts catalogue payload bytes copied to the socket."""

    def __init__(self, reply: _Reply):
        self.reply = reply
        self.payload_sent = 0
        self.done = threading.Event()
        self.error: BaseException | None = None
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self._sock.settimeout(30)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def url(self, path: str = "/api.json") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=5)

    def _serve(self) -> None:
        conn: socket.socket | None = None
        try:
            conn, _addr = self._sock.accept()
            conn.settimeout(20)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_WINDOW_CLAMP, 4096)
            received = b""
            while b"\r\n\r\n" not in received:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                received += chunk
                if len(received) > 65536:
                    break
            self.payload_sent = self._send(conn)
        except BaseException as exc:  # noqa: BLE001 - reported to the test thread
            self.error = exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            self.done.set()

    def _send(self, conn: socket.socket) -> int:
        reply = self.reply
        if reply.chunked:
            head = (
                f"HTTP/1.1 {reply.status} X\r\n"
                "Content-Type: application/json\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode()
            self._push(conn, head)
            return self._push_chunked(conn, reply.body)
        header_lines = "".join(f"{name}: {value}\r\n" for name, value in reply.headers.items())
        head = (
            f"HTTP/1.1 {reply.status} X\r\n"
            f"Content-Length: {len(reply.body)}\r\n"
            f"{header_lines}"
            "Connection: close\r\n"
            "\r\n"
        ).encode()
        self._push(conn, head)
        return self._push(conn, reply.body)

    def _push(self, conn: socket.socket, blob: bytes) -> int:
        view = memoryview(blob)
        sent = 0
        try:
            while sent < len(view):
                count = conn.send(view[sent:sent + 1024])
                if count <= 0:
                    break
                sent += count
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        return sent

    def _push_chunked(self, conn: socket.socket, body: bytes) -> int:
        sent = 0
        step = 1024
        try:
            while sent < len(body):
                piece = body[sent:sent + step]
                frame = b"%X\r\n%s\r\n" % (len(piece), piece)
                pushed = self._push(conn, frame)
                # A short frame write still means the client stopped. Count only
                # payload bytes that fit in what the socket accepted.
                overhead = len(frame) - len(piece)
                if pushed <= overhead:
                    break
                sent += min(len(piece), pushed - overhead)
                if pushed < len(frame):
                    break
            else:
                self._push(conn, b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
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


def _run(url: str) -> _Outcome:
    with TemporaryDirectory() as directory:
        out = Path(directory) / "pricing-drift.md"
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--url", url, "--out", str(out), "--bundled", str(BUNDLED)],
            cwd=ROOT,
            capture_output=True,
            timeout=30,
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
        if NEWS_FEED_MAX_BYTES != PLANS_FEED_MAX_BYTES:
            raise AssertionError("news and plans feed caps diverged; the drift cap follows both")
        cls.small = _catalogue()
        cls.at_cap = _catalogue(CATALOGUE_MAX_BYTES)
        cls.one_over = _catalogue(CATALOGUE_MAX_BYTES + 1)
        cls.oversize = _catalogue(OVERSIZE_BYTES)
        cls.nested = _nested()
        # The nested fixture has to be something this interpreter actually rejects,
        # and small enough that a size cap would not be what stops it.
        if len(cls.nested) > CATALOGUE_MAX_BYTES:
            raise AssertionError("nested catalogue is larger than the size cap")
        try:
            json.loads(cls.nested.decode())
        except RecursionError:
            pass
        else:
            raise AssertionError("this Python accepted the nested catalogue; the crash test would not bite")

    def test_a_catalogue_inside_the_cap_is_compared(self) -> None:
        self._assert_compared(self.small)

    def test_a_catalogue_of_exactly_the_cap_is_compared(self) -> None:
        self._assert_compared(self.at_cap)

    def test_one_byte_over_the_cap_is_refused(self) -> None:
        outcome = self._exchange(_Reply(200, {"Content-Type": "application/json"}, self.one_over))
        self._assert_refused(outcome)

    def test_an_oversize_body_is_refused_before_it_is_consumed(self) -> None:
        outcome, server = self._exchange_tracked(
            _Reply(200, {"Content-Type": "application/json"}, self.oversize))
        self._assert_refused(outcome)
        self.assertLess(server.payload_sent, MAX_DELIVERED,
                        f"delivered {server.payload_sent} catalogue bytes")

    def test_a_chunked_oversize_body_is_refused_before_it_is_consumed(self) -> None:
        outcome, server = self._exchange_tracked(_Reply(200, {}, self.oversize, chunked=True))
        self._assert_refused(outcome)
        self.assertLess(server.payload_sent, MAX_DELIVERED,
                        f"delivered {server.payload_sent} chunked catalogue bytes")

    def test_a_redirect_to_an_oversize_catalogue_is_refused_before_it_is_consumed(self) -> None:
        final = _Server(_Reply(200, {"Content-Type": "application/json"}, self.oversize))
        try:
            redirect = _Server(_Reply(
                302,
                {"Location": final.url(), "Content-Type": "text/plain"},
                b"",
            ))
            try:
                outcome = _run(redirect.url())
                redirect.done.wait(timeout=5)
                final.done.wait(timeout=5)
            finally:
                redirect.close()
        finally:
            final.close()
        self.assertIsNone(redirect.error)
        self.assertIsNone(final.error)
        self._assert_refused(outcome)
        self.assertLess(final.payload_sent, MAX_DELIVERED,
                        f"delivered {final.payload_sent} bytes after the redirect")

    def test_a_redirect_entity_larger_than_the_cap_is_not_consumed(self) -> None:
        # The default opener reads a redirect's entity before following it.
        # That body is attacker-controlled catalogue-URL content too.
        final = _Server(_Reply(200, {"Content-Type": "application/json"}, self.small))
        try:
            redirect = _Server(_Reply(
                302,
                {"Location": final.url(), "Content-Type": "application/json"},
                self.oversize,
            ))
            try:
                outcome = _run(redirect.url())
                redirect.done.wait(timeout=5)
                final.done.wait(timeout=5)
            finally:
                redirect.close()
        finally:
            final.close()
        self.assertIsNone(redirect.error)
        self.assertIsNone(final.error)
        self.assertLess(redirect.payload_sent, MAX_DELIVERED,
                        f"delivered {redirect.payload_sent} redirect-entity bytes")
        # Following the redirect to a catalogue inside the cap may still compare.
        # It must not be how the oversized entity gets into the process.
        if outcome.proc.returncode == 0:
            self.assertIsNotNone(outcome.report)
            assert outcome.report is not None
            self.assertIn(PROBE, outcome.report)

    def test_a_redirect_to_a_catalogue_inside_the_cap_is_compared(self) -> None:
        final = _Server(_Reply(200, {"Content-Type": "application/json"}, self.small))
        try:
            redirect = _Server(_Reply(
                302,
                {"Location": final.url(), "Content-Type": "text/plain"},
                b"",
            ))
            try:
                outcome = _run(redirect.url())
                redirect.done.wait(timeout=5)
                final.done.wait(timeout=5)
            finally:
                redirect.close()
        finally:
            final.close()
        self.assertIsNone(redirect.error)
        self.assertIsNone(final.error)
        self.assertEqual(outcome.proc.returncode, 0, outcome.proc.stderr.decode(errors="replace"))
        self.assertIsNotNone(outcome.report)
        assert outcome.report is not None
        self.assertIn(PROBE, outcome.report)

    def test_a_deeply_nested_document_is_an_error_not_a_crash(self) -> None:
        outcome = self._exchange(_Reply(200, {"Content-Type": "application/json"}, self.nested))
        self._assert_clean_failure(outcome)

    def test_a_redirect_to_a_deeply_nested_document_is_an_error_not_a_crash(self) -> None:
        final = _Server(_Reply(200, {"Content-Type": "application/json"}, self.nested))
        try:
            redirect = _Server(_Reply(
                302,
                {"Location": final.url(), "Content-Type": "text/plain"},
                b"",
            ))
            try:
                outcome = _run(redirect.url())
                redirect.done.wait(timeout=5)
                final.done.wait(timeout=5)
            finally:
                redirect.close()
        finally:
            final.close()
        self.assertIsNone(redirect.error)
        self.assertIsNone(final.error)
        self._assert_clean_failure(outcome)

    def _assert_compared(self, body: bytes) -> None:
        outcome = self._exchange(_Reply(200, {"Content-Type": "application/json"}, body))
        self.assertEqual(outcome.proc.returncode, 0, outcome.proc.stderr.decode(errors="replace"))
        self.assertNotIn(b"Traceback", outcome.proc.stderr)
        self.assertIsNotNone(outcome.report)
        assert outcome.report is not None
        self.assertIn(PROBE, outcome.report)
        self.assertIsNotNone(outcome.sidecar)

    def _assert_refused(self, outcome: _Outcome) -> None:
        self.assertNotEqual(outcome.proc.returncode, 0, outcome.proc.stdout.decode(errors="replace"))
        self.assertNotIn(b"Traceback", outcome.proc.stderr)
        self.assertIsNone(outcome.report, "pricing drift wrote a report for a refused catalogue")
        self.assertIsNone(outcome.sidecar, "pricing drift wrote a JSON sidecar for a refused catalogue")
        self.assertNotIn(PROBE.encode(), outcome.proc.stdout)

    def _assert_clean_failure(self, outcome: _Outcome) -> None:
        self.assertNotEqual(outcome.proc.returncode, 0)
        stderr = outcome.proc.stderr.decode(errors="replace")
        self.assertNotIn("Traceback", stderr)
        self.assertIsNone(outcome.report)
        self.assertIsNone(outcome.sidecar)

    def _exchange(self, reply: _Reply) -> _Outcome:
        outcome, _server = self._exchange_tracked(reply)
        return outcome

    def _exchange_tracked(self, reply: _Reply) -> tuple[_Outcome, _Server]:
        server = _Server(reply)
        try:
            outcome = _run(server.url())
            self.assertTrue(server.done.wait(timeout=5))
        finally:
            server.close()
        self.assertIsNone(server.error)
        return outcome, server


if __name__ == "__main__":
    unittest.main()
