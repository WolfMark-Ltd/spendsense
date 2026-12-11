"""Catalogue names in the pricing-drift report must not carry terminal controls.

``scripts/pricing-drift.py`` downloads a models.dev-shaped catalogue and writes
provider and model ids into ``pricing-drift.md``. ``_code_span`` turns newlines
into spaces and escapes backticks and table pipes, and it leaves every other
C0 and C1 control in the file. A name published in that catalogue is therefore
still a terminal sequence when a maintainer displays the report.

These tests fail while any of those names is written raw. They pass once each
name is passed through the control-character escaper (visible ``\\xNN``)
before the markdown escaping. The JSON sidecar is already encoded with
``json.dumps``, which quotes controls, and these tests keep that true.

The same missing escape is asserted for ``scripts/provider-coverage.py``, which
writes catalogue provider ids into ``PROVIDER-COVERAGE.md``. News-feed
summaries and the digest are not asserted here: the feed is stored with
``json.dumps``, and the digest renders ledger text rather than catalogue ids.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
DRIFT = ROOT / "scripts" / "pricing-drift.py"
COVERAGE = ROOT / "scripts" / "provider-coverage.py"
COVERAGE_OUT = ROOT / "PROVIDER-COVERAGE.md"

# Bytes a terminal executes, plus the markdown characters the report already
# neutralizes. CR, LF and TAB are controls too: the field escaper must show
# them as ``\xNN`` rather than letting the markdown helper turn CR/LF into spaces.
PAYLOAD = "\x1b[2J\x1b[H\x07\x08\x7f\x9b\r\n\t`|"


def _escape_field(value: str) -> str:
    """The required visible form of one catalogue id. Independent of the library."""
    return "".join(
        char if 32 <= ord(char) < 127 or ord(char) > 0x9F else "\\x%02x" % ord(char)
        for char in value
    )


def _code_span(value: str, *, table_cell: bool = False) -> str:
    """Markdown escaping applied after control escaping, matching the report."""
    text = _escape_field(value)
    if table_cell:
        text = text.replace("|", "\\|")
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    if text and not text.isspace() and (
        text.startswith(" ") or text.endswith(" ")
        or text.startswith("`") or text.endswith("`")
    ):
        text = f" {text} "
    return f"{fence}{text}{fence}"


def _raw_controls(text: str) -> list[str]:
    """C0, DEL and C1. Newline is the report's own line structure."""
    found = []
    for char in text:
        code = ord(char)
        if code == 10:
            continue
        if code < 32 or code == 127 or 0x80 <= code <= 0x9F:
            found.append(hex(code))
    return found


def _cost(inp: float, out: float) -> dict:
    return {"cost": {"input": inp, "output": out}}


def _child_env(**extra: str) -> dict[str, str]:
    env = os.environ.copy()
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(name, None)
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra)
    return env


class _CatalogueServer:
    def __init__(self, body: bytes):
        handler = type(
            "Handler",
            (BaseHTTPRequestHandler,),
            {
                "do_GET": lambda self: _serve_json(self, body),
                "log_message": lambda self, fmt, *args: None,
            },
        )
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}/api.json"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _serve_json(handler: BaseHTTPRequestHandler, body: bytes) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class PricingDriftTerminalTests(unittest.TestCase):
    """Live and bundled catalogue ids reach every section of the markdown report."""

    def _names(self) -> dict[str, str]:
        # Distinct prefixes so each report section is identified. The payload is
        # the part a terminal would execute.
        return {
            "added_provider": "addp" + PAYLOAD,
            "added_model_provider": "shared",
            "added_model": "addm" + PAYLOAD,
            "removed_provider": "remp" + PAYLOAD,
            "removed_model": "remm" + PAYLOAD,
            "changed_provider": "chgp" + PAYLOAD,
            "changed_model": "chgm" + PAYLOAD,
        }

    def _catalogues(self) -> tuple[dict, dict]:
        names = self._names()
        bundled = {
            "shared": {"models": {
                names["removed_model"]: _cost(1, 2),
                "kept-model": _cost(1, 2),
            }},
            names["removed_provider"]: {"models": {"gone-model": _cost(1, 2)}},
            names["changed_provider"]: {"models": {names["changed_model"]: _cost(1, 2)}},
        }
        live = {
            "shared": {"models": {
                names["added_model"]: _cost(4, 5),
                "kept-model": _cost(1, 2),
            }},
            names["added_provider"]: {"models": {"fresh-model": _cost(4, 5)}},
            names["changed_provider"]: {"models": {names["changed_model"]: _cost(8, 9)}},
        }
        return bundled, live

    def test_catalogue_names_are_escaped_in_every_report_section(self) -> None:
        names = self._names()
        bundled, live = self._catalogues()
        server = _CatalogueServer(json.dumps(live).encode("utf-8"))
        try:
            with TemporaryDirectory() as directory:
                bundled_path = Path(directory) / "bundled.json"
                bundled_path.write_text(json.dumps(bundled), encoding="utf-8")
                out = Path(directory) / "pricing-drift.md"
                proc = subprocess.run(
                    [sys.executable, str(DRIFT), "--url", server.url,
                     "--bundled", str(bundled_path), "--out", str(out)],
                    cwd=ROOT,
                    env=_child_env(),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                    timeout=30,
                )
                report = out.read_text(encoding="utf-8") if out.is_file() else ""
                sidecar_path = out.with_suffix(".json")
                sidecar = sidecar_path.read_text(encoding="utf-8") if sidecar_path.is_file() else ""
        finally:
            server.close()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(_raw_controls(proc.stdout), [])
        self.assertEqual(_raw_controls(proc.stderr), [])
        self.assertNotEqual(report, "")
        self.assertEqual(_raw_controls(report), [])
        self.assertEqual(_raw_controls(sidecar), [])

        # Machine-readable ids stay intact; only the markdown view is escaped.
        parsed = json.loads(sidecar)
        self.assertEqual(parsed["added_providers"], [names["added_provider"]])
        self.assertEqual(parsed["removed_providers"], [names["removed_provider"]])
        self.assertIn([names["added_model_provider"], names["added_model"]], parsed["added_models"])
        self.assertIn(["shared", names["removed_model"]], parsed["removed_models"])
        changed = {(row["provider"], row["model"]) for row in parsed["rate_changes"]}
        self.assertIn((names["changed_provider"], names["changed_model"]), changed)

        expected = {
            names["added_provider"]: _code_span(names["added_provider"]),
            names["added_model_provider"] + "/" + names["added_model"]: _code_span(
                names["added_model_provider"] + "/" + names["added_model"]),
            names["removed_provider"]: _code_span(names["removed_provider"]),
            "shared/" + names["removed_model"]: _code_span("shared/" + names["removed_model"]),
            names["changed_provider"]: _code_span(names["changed_provider"], table_cell=True),
            names["changed_model"]: _code_span(names["changed_model"], table_cell=True),
        }
        for label, span in expected.items():
            self.assertIn(span, report, label)
        # The control escaper runs first, so CR/LF survive as visible escapes
        # instead of the spaces ``_code_span`` would substitute on its own.
        self.assertIn("\\x1b", report)
        self.assertIn("\\x0d", report)
        self.assertIn("\\x0a", report)
        self.assertIn("\\x09", report)
        self.assertIn("\\x07", report)
        self.assertIn("\\x08", report)
        self.assertIn("\\x7f", report)
        self.assertIn("\\x9b", report)
        # Table pipes are escaped after the control pass, inside the code span.
        self.assertIn("\\|", report)
        for line in report.splitlines():
            if not line.startswith("| ") or line.startswith("|---"):
                continue
            if "chgm" not in line and "\\x1b" not in line:
                continue
            structural = re.findall(r"(?<!\\)\|", line)
            self.assertEqual(len(structural), 5, line)


class ProviderCoverageTerminalTests(unittest.TestCase):
    """Provider ids from the models.dev cache are written into the coverage table."""

    def test_provider_id_controls_are_escaped_in_the_coverage_table(self) -> None:
        provider = "covp" + PAYLOAD
        document = {provider: {"models": {"priced": _cost(1, 2)}}}
        original = COVERAGE_OUT.read_text(encoding="utf-8") if COVERAGE_OUT.is_file() else None
        try:
            with TemporaryDirectory() as directory:
                cache = Path(directory) / "models_dev_cache.json"
                cache.write_text(json.dumps(document), encoding="utf-8")
                proc = subprocess.run(
                    [sys.executable, str(COVERAGE)],
                    cwd=ROOT,
                    env=_child_env(HERMES_MODELS_DEV_CACHE=str(cache)),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                    timeout=30,
                )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(_raw_controls(proc.stdout), [])
            self.assertEqual(_raw_controls(proc.stderr), [])
            self.assertTrue(COVERAGE_OUT.is_file())
            report = COVERAGE_OUT.read_text(encoding="utf-8")
        finally:
            if original is None:
                COVERAGE_OUT.unlink(missing_ok=True)
            else:
                COVERAGE_OUT.write_text(original, encoding="utf-8")

        self.assertEqual(_raw_controls(report), [])
        self.assertIn(f"| `{_escape_field(provider)}` |", report)
        self.assertIn("\\x1b", report)
        self.assertNotIn("\x1b", report)


if __name__ == "__main__":
    unittest.main()
