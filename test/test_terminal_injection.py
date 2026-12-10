"""Control bytes from a pricing page must not reach a reviewer's terminal.

The daily source check and the catalogue maintenance command download a
registered pricing page, parse plan headers and limit cells, and print the
resulting change summaries and conflict notes. A page can contain a raw ESC
or other C0 control (an HTML character reference for U+001B is deleted by the
HTML5 decoder and is not the payload). These tests fail while that byte is
still printed, and pass once each printed review text replaces C0 and C1
controls with a visible backslash-x sequence such as ``\\x1b``.

``json.dumps`` already escapes controls, so ``--json`` and the report file are
not a terminal payload. OpenCode Go and CommandCode drop any plan name that is
not an exact known label, so a control in those names never becomes a plan.
Ollama and Hugging Face plan names are fixed in the parser. Those paths are
not asserted. The CommandCode conflict note is asserted, because that note is
the limits cell and is printed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from wolfmark_ledger import source_check as source_check
from wolfmark_ledger import terminal_text
from wolfmark_ledger.catalogue_money import slug

ROOT = Path(__file__).resolve().parent.parent
CATALOGUE = ROOT / "catalogue"
SOURCE_CHECK = ROOT / "scripts" / "source-check.py"
MAINTAIN = ROOT / "scripts" / "catalogue-maintain.py"
WORKFLOW = ROOT / ".github" / "workflows" / "source-check.yml"

ESC = "\x1b"
BS = "\x08"
# Letters stay in the slug; the controls are the part a terminal executes.
KHEAD = f"Audit{ESC}[2K{BS}KHEAD"
CLIMIT = f"$2{ESC}[2K{BS}CLIMIT"


def kilo_page() -> str:
    """Kilo table whose extra header is a plan name carrying terminal controls."""
    return f"""<html><body><table>
<tr><th>Plan</th><th>Individual</th><th>Teams</th><th>Enterprise</th><th>{KHEAD}</th></tr>
<tr><td>Platform plan</td><td>Free</td><td>$15/user/month</td><td>Custom</td><td>$40/user/month</td></tr>
</table></body></html>
"""


def commandcode_page() -> str:
    """CommandCode page whose Go limit cell carries the same controls.

    The plan name stays ``Go`` so the known-name allowlist accepts the row.
    The conflict note is what the source check prints.
    """
    return f"""<html><body>
<table>
<tr><th>Plan</th><th>Price/mo</th><th>Credits/mo</th><th>Included</th></tr>
<tr><td>Go</td><td>$1</td><td>$10</td><td>requests</td></tr>
</table>
<table>
<tr><th>Plan</th><th>5-hour limit</th><th>Weekly limit</th></tr>
<tr><td>Go</td><td>{CLIMIT}</td><td>$5</td></tr>
</table>
<p>Go plan. The rolling windows stay at $3 of usage in any 5 hours and $6 in any 7 days.</p>
</body></html>
"""


def kilo_plan_key() -> str:
    return f"plan_added:kilocode.{slug(KHEAD)}"


def _raw_controls(text: str) -> list[str]:
    """C0 and C1 controls other than tab and newline, which structure the report."""
    found = []
    for char in text:
        code = ord(char)
        if code in (9, 10):
            continue
        if code < 32 or code == 127 or 0x80 <= code <= 0x9F:
            found.append(hex(code))
    return found


def assert_review_text(testcase: unittest.TestCase, text: str, marker: str) -> None:
    """The marker is still shown, and the controls are a visible ``\\xNN`` sequence."""
    testcase.assertIn(marker, text)
    testcase.assertEqual(_raw_controls(text), [])
    testcase.assertRegex(text, r"\\x1[bB]")
    testcase.assertRegex(text, r"\\x08")


ALL_CONTROLS = (
    "".join(chr(code) for code in range(0x00, 0x20))
    + "\x7f"
    + "".join(chr(code) for code in range(0x80, 0xA0))
)


def _strict_controls(text: str) -> list[str]:
    """Every C0/C1 control and DEL, tab and newline included."""
    return [hex(ord(char)) for char in text
            if ord(char) < 32 or ord(char) == 127 or 0x80 <= ord(char) <= 0x9F]


class TerminalTextTests(unittest.TestCase):
    """Field escaping covers every control; assembled output keeps layout only."""

    def test_escape_controls_escapes_every_c0_c1_and_del(self):
        escaped = terminal_text.escape_controls(f"a{ALL_CONTROLS}b")
        self.assertEqual(_strict_controls(escaped), [])
        self.assertTrue(escaped.startswith("a"))
        self.assertTrue(escaped.endswith("b"))
        self.assertEqual(escaped.count("\\x"), len(ALL_CONTROLS))
        for code in (*range(0x20), 0x7F, *range(0x80, 0xA0)):
            self.assertIn("\\x%02x" % code, escaped)

    def test_escape_output_preserves_only_newline_and_tab(self):
        escaped = terminal_text.escape_output(ALL_CONTROLS)
        self.assertIn("\t", escaped)
        self.assertIn("\n", escaped)
        self.assertNotIn("\\x09", escaped)
        self.assertNotIn("\\x0a", escaped)
        for code in (*range(0x20), 0x7F, *range(0x80, 0xA0)):
            if code in (9, 10):
                continue
            self.assertIn("\\x%02x" % code, escaped)
        self.assertEqual(_raw_controls(escaped), [])


def workflow_summary_source() -> str:
    """Python the source-check workflow appends to the job summary."""
    text = WORKFLOW.read_text(encoding="utf-8")
    marker = "<<'PY'\n"
    start = text.index(marker) + len(marker)
    lines = []
    for line in text[start:].splitlines(keepends=True):
        if line.strip() == "PY":
            break
        lines.append(line)
    else:
        raise AssertionError("source-check workflow summary script has no terminator")
    return textwrap.dedent("".join(lines))


def render_job_summary(report: dict, directory: Path) -> str:
    """Run the workflow summary step the way ``python3 - >> $GITHUB_STEP_SUMMARY`` does."""
    run = directory / "run"
    target = run / "source-check"
    target.mkdir(parents=True, exist_ok=True)
    (target / "report.json").write_text(json.dumps(report), encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(
        [sys.executable, "-c", workflow_summary_source()],
        cwd=run,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    return completed.stdout


def _run(script: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = self.server.body
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, body: bytes):
        self.body = body
        super().__init__(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/pricing"

    def close(self):
        self.shutdown()
        self.server_close()
        self.thread.join(timeout=2)


class TerminalInjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "catalogue"
        shutil.copytree(
            CATALOGUE,
            self.dir,
            ignore=shutil.ignore_patterns("revisions", "history", "__pycache__"),
        )
        self.fixtures = Path(self.tmp.name) / "fixtures"
        self.fixtures.mkdir()
        (self.fixtures / "kilocode-pricing.html").write_text(kilo_page(), encoding="utf-8")
        (self.fixtures / "commandcode-pricing.html").write_text(
            commandcode_page(), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_source_check_prints_a_kilo_plan_name_without_raw_controls(self):
        completed = _run(SOURCE_CHECK, [
            "--catalogue-dir", str(self.dir),
            "--fixtures", str(self.fixtures),
            "--sources", "kilocode-pricing",
        ])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        text = completed.stdout + completed.stderr
        self.assertIn(kilo_plan_key(), text)
        assert_review_text(self, text, "KHEAD")

    def test_fetched_kilo_page_is_printed_without_raw_controls(self):
        """The download path, not only a fixture read, keeps the page bytes."""
        server = _Server(kilo_page().encode("utf-8"))
        try:
            register = json.loads((self.dir / "sources.json").read_text(encoding="utf-8"))
            for source in register["sources"]:
                if source.get("id") == "kilocode-pricing":
                    source["url"] = server.url
            (self.dir / "sources.json").write_text(
                json.dumps(register), encoding="utf-8")
            completed = _run(SOURCE_CHECK, [
                "--catalogue-dir", str(self.dir),
                "--sources", "kilocode-pricing",
            ])
        finally:
            server.close()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        text = completed.stdout + completed.stderr
        self.assertIn(kilo_plan_key(), text)
        assert_review_text(self, text, "KHEAD")

    def test_source_check_prints_a_commandcode_conflict_note_without_raw_controls(self):
        completed = _run(SOURCE_CHECK, [
            "--catalogue-dir", str(self.dir),
            "--fixtures", str(self.fixtures),
            "--sources", "commandcode-pricing",
        ])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        text = completed.stdout + completed.stderr
        self.assertIn("conflicts within live sources:", text)
        self.assertIn("commandcode.go", text)
        assert_review_text(self, text, "CLIMIT")

    def test_catalogue_check_stage_and_review_print_the_plan_name_without_raw_controls(self):
        common = ["--catalogue-dir", str(self.dir), "--fixtures", str(self.fixtures),
                  "--family", "kilocode"]
        check = _run(MAINTAIN, [*common, "check"])
        self.assertEqual(check.returncode, 0, check.stderr)
        check_text = check.stdout + check.stderr
        self.assertIn(kilo_plan_key(), check_text)
        assert_review_text(self, check_text, "KHEAD")

        stage = _run(MAINTAIN, [*common, "stage", "--note", "price review"])
        self.assertEqual(stage.returncode, 0, stage.stderr)
        stage_text = stage.stdout + stage.stderr
        self.assertIn(kilo_plan_key(), stage_text)
        assert_review_text(self, stage_text, "KHEAD")
        match = re.search(r"staged (rev-\S+)", stage.stdout)
        self.assertIsNotNone(match, stage.stdout)
        review = _run(MAINTAIN, [
            "--catalogue-dir", str(self.dir), "review", match.group(1),
        ])
        self.assertEqual(review.returncode, 0, review.stderr)
        review_text = review.stdout + review.stderr
        self.assertIn(kilo_plan_key(), review_text)
        assert_review_text(self, review_text, "KHEAD")

    def test_a_carried_forward_summary_is_printed_without_raw_controls(self):
        """A prior report is loaded from JSON, which restores the control, then printed."""
        prior = {
            "changes": [{
                "key": "plan_added:kilocode.carried",
                "plan_id": "kilocode.carried",
                "family": "kilocode",
                "action": "plan_added",
                "materiality": "review",
                "summary": f"New plan carried{ESC}[2K{BS}CARRY",
                "evidence": {"source_id": "kilocode-pricing"},
            }],
        }
        prior_path = Path(self.tmp.name) / "prior.json"
        prior_path.write_text(json.dumps(prior), encoding="utf-8")
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        completed = _run(SOURCE_CHECK, [
            "--catalogue-dir", str(self.dir),
            "--fixtures", str(empty),
            "--sources", "kilocode-pricing",
            "--prior", str(prior_path),
        ])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        text = completed.stdout + completed.stderr
        self.assertIn("plan_added:kilocode.carried", text)
        self.assertIn("[carried forward]", text)
        assert_review_text(self, text, "CARRY")

    def test_a_carried_summary_cannot_forge_a_review_line(self):
        """Tab, CR, LF, DEL and C1 controls in a field stay inline and visible."""
        prior = {
            "changes": [{
                "key": "plan_added:kilocode.carried",
                "plan_id": "kilocode.carried",
                "family": "kilocode",
                "action": "plan_added",
                "materiality": "review",
                "summary": "New plan carried\tline\r\nFORGED owner line\x7f\x85\x9b\x1bCARRY",
                "evidence": {"source_id": "kilocode-pricing"},
            }],
        }
        prior_path = Path(self.tmp.name) / "prior-forge.json"
        prior_path.write_text(json.dumps(prior), encoding="utf-8")
        empty = Path(self.tmp.name) / "empty-forge"
        empty.mkdir()
        completed = _run(SOURCE_CHECK, [
            "--catalogue-dir", str(self.dir),
            "--fixtures", str(empty),
            "--sources", "kilocode-pricing",
            "--prior", str(prior_path),
        ])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        text = completed.stdout + completed.stderr
        self.assertIn("CARRY", text)
        self.assertEqual(_raw_controls(text), [])
        self.assertNotIn("\nFORGED", text)
        self.assertNotIn("\rFORGED", text)
        for escape in (r"\x09", r"\x0d", r"\x0a", r"\x7f", r"\x85", r"\x9b"):
            self.assertIn(escape, text)
        forged_lines = [line for line in text.splitlines() if "FORGED" in line]
        self.assertTrue(forged_lines)
        self.assertTrue(all("New plan carried" in line for line in forged_lines))

    def test_actions_job_summary_rewrites_the_parsed_name_without_raw_controls(self):
        report = source_check.check(
            self.dir,
            offline_dir=self.fixtures,
            source_ids=["kilocode-pricing"],
            generated_at="2026-12-09T00:00:00Z",
        )
        self.assertIn(kilo_plan_key(), {change["key"] for change in report["changes"]})
        text = render_job_summary(report, Path(self.tmp.name))
        self.assertIn(kilo_plan_key(), text)
        assert_review_text(self, text, "KHEAD")


if __name__ == "__main__":
    unittest.main()
