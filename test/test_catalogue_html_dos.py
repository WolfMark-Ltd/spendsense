"""Unclosed pricing-page tables must not stall the source check.

``html_rows`` extracts rows and cells with lazy dot-all expressions. The daily
source-check job downloads the registered Kilo, CommandCode, and OpenCode Go
pages and runs those expressions on the body. A page of repeated open tags
with no matching closer makes the expressions scan the tail once per tag.

These cases fail while that scan is still in place. They pass once a row is
walked linearly and a cell or row with no closer is skipped. A closed table
of the same shape must still parse.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wolfmark_ledger.catalogue_money import html_rows, table_by_headers, text_of  # noqa: E402
from wolfmark_ledger.catalogue_sources import (  # noqa: E402
    SOURCE_MAX_BYTES,
    fetch,
    observe,
    parse_commandcode,
    parse_kilocode,
    parse_opencode_go,
)
from wolfmark_ledger.source_check import check  # noqa: E402

# A few hundred kilobytes of open tags is enough for the quadratic scan to
# outlast the budget, and it is well under the 2 MiB fetch cap.
CELL_BYTES = 400_000
BUDGET_SECONDS = 2.0

_KILO_PAGE = """
<table>
<tr><td>Feature</td><td>Individual</td><td>Teams</td><td>Enterprise</td></tr>
<tr><td>Platform plan</td><td>Free</td><td>$15/user/month</td><td>Custom</td></tr>
</table>
"""
_COMMAND_PAGE = """
<table>
<tr><td>Plan</td><td>Monthly</td><td>Credits</td><td>Notes</td></tr>
<tr><td>Go</td><td>$10</td><td>9K</td><td>base</td></tr>
</table>
"""
_GO_PAGE = """
<table>
<tr><td>Plan</td><td>Price</td><td>Notes</td></tr>
<tr><td>**Go**</td><td>**$10/month**</td><td>x</td></tr>
</table>
"""


def _repeat(tag: str, nbytes: int) -> str:
    if nbytes < len(tag):
        raise RuntimeError("payload shorter than one tag")
    return tag * (nbytes // len(tag))


def cell_page(tag: str) -> str:
    """Closed row, repeated cell openers, no cell closer."""
    page = "<table><tr>" + _repeat(tag, CELL_BYTES) + "</tr></table>"
    lowered = page.lower()
    if "</td>" in lowered or "</th>" in lowered:
        raise RuntimeError("cell payload contains a cell closer")
    if "</tr>" not in lowered:
        raise RuntimeError("cell payload never closes the row")
    if lowered.count(tag.lower()) < 1000:
        raise RuntimeError("cell payload is too small to show the hang")
    if len(page) > SOURCE_MAX_BYTES:
        raise RuntimeError("cell payload exceeds the fetch cap")
    return page


def row_page(tag: str) -> str:
    """Repeated row openers and no row closer."""
    page = "<table>" + _repeat(tag, CELL_BYTES) + "tail"
    lowered = page.lower()
    if "</tr>" in lowered:
        raise RuntimeError("row payload contains a row closer")
    if lowered.count("<tr") < 1000:
        raise RuntimeError("row payload is too small to show the hang")
    if len(page) > SOURCE_MAX_BYTES:
        raise RuntimeError("row payload exceeds the fetch cap")
    return page


def _serve(body: bytes) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _run_check(source_id: str, html: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        Path(directory, f"{source_id}.html").write_text(html, encoding="utf-8")
        report = check(ROOT / "catalogue", offline_dir=directory, source_ids=[source_id])
    entry = next(row for row in report["sources"] if row["source_id"] == source_id)
    if entry["snapshot_status"] != "fixture":
        raise SystemExit(f"{source_id} was not read ({entry['snapshot_status']})")


def _run_maintain(html: str) -> None:
    spec = importlib.util.spec_from_file_location(
        "catalogue_maintain_dos", ROOT / "scripts" / "catalogue-maintain.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        register = root / "sources.json"
        register.write_text(
            '{"version":1,"sources":[{"id":"kilocode-pricing","family":"kilocode",'
            '"adapter":"kilocode_pricing","url":"http://127.0.0.1/pricing",'
            '"status":"fetched","parsed":true,"complete":true}]}',
            encoding="utf-8")
        (root / "kilocode-pricing.html").write_text(html, encoding="utf-8")
        snapshots, observations, _loaded = module._observe(Namespace(
            sources=str(register), family=None, fixtures=str(root)))
    if len(snapshots) != 1 or snapshots[0].get("status") != "fixture":
        raise SystemExit(f"maintain did not read the fixture: {snapshots}")
    if len(observations) != 1 or observations[0].get("source_id") != "kilocode-pricing":
        raise SystemExit(f"maintain did not observe the fixture: {observations}")


def _run_fetch(adapter: str, family: str, source_id: str, html: str) -> None:
    server = _serve(html.encode("utf-8"))
    try:
        source = {
            "id": source_id,
            "url": f"http://127.0.0.1:{server.server_address[1]}/pricing",
            "adapter": adapter,
            "family": family,
            "status": "fetched",
            "parsed": True,
            "complete": True,
        }
        snapshot = fetch(source)
        if snapshot.get("status") != "fetched":
            raise SystemExit(
                f"fetch did not deliver the page: {snapshot.get('status')} {snapshot.get('error')}")
        if snapshot.get("body") != html:
            raise SystemExit("fetch changed the page body before parsing")
        if not (100_000 <= len(html) <= SOURCE_MAX_BYTES):
            raise SystemExit("payload is outside the size the fetcher keeps")
        observe(snapshot, source)
    finally:
        server.shutdown()


def _worker(kind: str) -> None:
    if kind == "rows-td":
        html_rows(cell_page("<td>"))
    elif kind == "rows-th":
        html_rows(cell_page("<th>"))
    elif kind == "rows-td-upper":
        html_rows(cell_page("<TD>"))
    elif kind == "rows-td-attr":
        html_rows(cell_page('<td class="x">'))
    elif kind == "rows-tr":
        html_rows(row_page("<tr>"))
    elif kind == "rows-tr-upper":
        html_rows(row_page("<TR>"))
    elif kind == "parse-kilo":
        parsed = parse_kilocode(cell_page("<td>"))
        if parsed.get("family") != "kilocode":
            raise SystemExit(parsed)
    elif kind == "parse-command":
        parsed = parse_commandcode(cell_page("<td>"))
        if parsed.get("family") != "commandcode":
            raise SystemExit(parsed)
    elif kind == "parse-go":
        parsed = parse_opencode_go(cell_page("<td>"))
        if parsed.get("family") != "opencode-go":
            raise SystemExit(parsed)
    elif kind == "check-kilo":
        _run_check("kilocode-pricing", cell_page("<td>"))
    elif kind == "check-command":
        _run_check("commandcode-pricing", cell_page("<th>"))
    elif kind == "check-go":
        _run_check("opencode-go-plan", cell_page("<TD>"))
    elif kind == "check-rows":
        _run_check("kilocode-pricing", row_page("<tr>"))
    elif kind == "maintain-kilo":
        _run_maintain(cell_page("<td>"))
    elif kind == "fetch-kilo":
        _run_fetch("kilocode_pricing", "kilocode", "kilocode-pricing", cell_page("<td>"))
    elif kind == "fetch-command":
        _run_fetch("commandcode_pricing", "commandcode", "commandcode-pricing", cell_page("<td>"))
    elif kind == "fetch-go":
        _run_fetch("opencode_go", "opencode-go", "opencode-go-plan", cell_page("<th>"))
    elif kind == "closed-cells":
        page = "<tr>" + ("<td>ok</td>" * 20000) + "</tr>"
        rows = html_rows(page)
        if len(rows) != 1 or rows[0] != ["ok"] * 20000:
            raise SystemExit(f"closed table parsed as {len(rows)} rows")
    else:
        raise SystemExit(f"unknown kind {kind}")
    print("DONE", flush=True)


class CatalogueHtmlDosTests(unittest.TestCase):
    def _expect_within_budget(self, kind: str) -> None:
        fetch_worker = kind in {"fetch-kilo", "fetch-command", "fetch-go"}
        proxy_names = (
            "http_proxy", "https_proxy", "all_proxy", "ftp_proxy",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY",
        )
        proxy_environment = {name: "http://127.0.0.1:1" for name in proxy_names}
        proxy_environment.update({"no_proxy": "", "NO_PROXY": ""})
        with patch.dict(os.environ, proxy_environment if fetch_worker else {}):
            child_environment = os.environ.copy() if fetch_worker else None
            if child_environment is not None:
                proxy_names_lower = {name.lower() for name in proxy_names}
                for name in tuple(child_environment):
                    if name.lower() in proxy_names_lower or name.lower() == "no_proxy":
                        child_environment.pop(name)
                child_environment.update({
                    name.upper() if os.name == "nt" else name: ""
                    for name in proxy_names_lower
                })
                no_proxy_name = "NO_PROXY" if os.name == "nt" else "no_proxy"
                child_environment[no_proxy_name] = "127.0.0.1,localhost,::1"
            try:
                completed = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), "--worker", kind],
                    cwd=ROOT,
                    env=child_environment,
                    timeout=BUDGET_SECONDS,
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                self.fail(
                    f"{kind} did not finish within {BUDGET_SECONDS:.0f}s; "
                    "unclosed table tags still backtrack")
        self.assertEqual(
            completed.returncode, 0,
            f"{kind} exited {completed.returncode}\n{completed.stdout}\n{completed.stderr}")
        self.assertIn("DONE", completed.stdout)

    def test_closed_row_of_unclosed_td_cells_finishes(self):
        self._expect_within_budget("rows-td")

    def test_closed_row_of_unclosed_th_cells_finishes(self):
        self._expect_within_budget("rows-th")

    def test_closed_row_of_unclosed_uppercase_cells_finishes(self):
        self._expect_within_budget("rows-td-upper")

    def test_closed_row_of_unclosed_cells_with_attributes_finishes(self):
        self._expect_within_budget("rows-td-attr")

    def test_unclosed_rows_finish(self):
        self._expect_within_budget("rows-tr")

    def test_unclosed_uppercase_rows_finish(self):
        self._expect_within_budget("rows-tr-upper")

    def test_kilocode_parser_finishes_on_unclosed_cells(self):
        self._expect_within_budget("parse-kilo")

    def test_commandcode_parser_finishes_on_unclosed_cells(self):
        self._expect_within_budget("parse-command")

    def test_opencode_go_parser_finishes_on_unclosed_cells(self):
        self._expect_within_budget("parse-go")

    def test_source_check_finishes_on_kilocode_page(self):
        self._expect_within_budget("check-kilo")

    def test_source_check_finishes_on_commandcode_page(self):
        self._expect_within_budget("check-command")

    def test_source_check_finishes_on_opencode_go_page(self):
        self._expect_within_budget("check-go")

    def test_source_check_finishes_on_unclosed_rows(self):
        self._expect_within_budget("check-rows")

    def test_catalogue_maintain_finishes_on_kilocode_page(self):
        self._expect_within_budget("maintain-kilo")

    def test_fetched_kilocode_page_is_parsed(self):
        self._expect_within_budget("fetch-kilo")

    def test_fetched_commandcode_page_is_parsed(self):
        self._expect_within_budget("fetch-command")

    def test_fetched_opencode_go_page_is_parsed(self):
        self._expect_within_budget("fetch-go")

    def test_large_closed_table_still_parses(self):
        self._expect_within_budget("closed-cells")

    def test_closed_cells_keep_their_text(self):
        rows = html_rows(
            "<table><tr><th>Plan</th><th>Price</th></tr>"
            "<tr><td class='x'>Go</td><td>$10</td></tr></table>")
        self.assertEqual(rows, [["Plan", "Price"], ["Go", "$10"]])
        upper = html_rows("<TABLE><TR><TH>Plan</TH><TD>Go</TD></TR></TABLE>")
        self.assertEqual(upper, [["Plan", "Go"]])

    def test_nested_table_rows_stay_separate_from_outer_cells(self):
        html = ("<table><tr><th>Plan</th><th>Price</th></tr>"
                "<tr><td>Go <b>monthly</b><table><tr><td>Sponsored</td></tr></table>"
                "</td><td>$10</td></tr></table>")
        self.assertEqual(html_rows(html), [
            ["Plan", "Price"], ["Go monthly", "$10"], ["Sponsored"],
        ])
        self.assertEqual(table_by_headers(html, ["Plan", "Price"]),
                         [["Plan", "Price"], ["Go monthly", "$10"]])

    def test_table_by_headers_does_not_append_unrelated_table_rows(self):
        html = ("<table><tr><th>Plan</th><th>Price</th></tr></table>"
                "<table><tr><td>Fake Pro</td><td>$900</td></tr></table>")
        self.assertEqual(table_by_headers(html, ["Plan", "Price"]), [["Plan", "Price"]])

    def test_a_new_row_implicitly_finishes_the_previous_row(self):
        html = ("<table><tr><th>Plan</th><th>Price</th></tr>"
                "<tr><td>Go</td><td>$10</td>"
                "<tr><td>Pro</td><td>$20</td></tr></table>")
        self.assertEqual(html_rows(html), [["Plan", "Price"], ["Go", "$10"], ["Pro", "$20"]])
        parsed = parse_commandcode(html)
        self.assertTrue(parsed["complete"])
        self.assertEqual([plan["name"] for plan in parsed["plans"]], ["Go", "Pro"])

    def test_script_and_style_content_never_becomes_cell_text(self):
        html = ("<table><tr><td>Go</td><td><script>inject <tr><td>$900</td></script>"
                "<style>.price { content: '$800'; }</style>$10</td></tr></table>")
        self.assertEqual(html_rows(html), [["Go", "$10"]])
        self.assertEqual(text_of("<script>secret $900 <img src=x>"), "")
        self.assertEqual(text_of("<style>.price { content: '$800' }</style><b>Go</b>"), "Go")

    def test_malformed_incomplete_rows_are_discarded_without_losing_later_tables(self):
        html = ("<table><tr><td>Plan</td><td>Price</td></tr><tr><td>incomplete</table>"
                "<table><tr><td><b>Go</b></td><td><span>$10</span></td></tr></table>")
        self.assertEqual(html_rows(html), [["Plan", "Price"], ["Go", "$10"]])

    def test_html_input_larger_than_the_parser_bound_is_rejected(self):
        from wolfmark_ledger.catalogue_money import MAX_HTML_CHARS
        self.assertEqual(html_rows(" " * (MAX_HTML_CHARS + 1)), [])
        self.assertEqual(text_of("x" * (MAX_HTML_CHARS + 1)), "")

    def test_kilocode_platform_row_still_parses(self):
        parsed = parse_kilocode(_KILO_PAGE)
        teams = next(plan for plan in parsed["plans"] if plan["id"] == "kilocode.teams")
        self.assertEqual(teams["price"]["amount"], 15.0)
        self.assertEqual(teams["price"]["per_unit"], "user")
        self.assertTrue(parsed["complete"])

    def test_commandcode_plan_table_still_parses(self):
        parsed = parse_commandcode(_COMMAND_PAGE)
        self.assertEqual(parsed["plans"][0]["id"], "commandcode.go")
        self.assertEqual(parsed["plans"][0]["price"]["amount"], 10.0)
        self.assertTrue(parsed["complete"])

    def test_opencode_go_plan_table_still_parses(self):
        parsed = parse_opencode_go(_GO_PAGE)
        self.assertEqual(parsed["plans"][0]["id"], "opencode-go.go")
        self.assertEqual(parsed["plans"][0]["price"]["amount"], 10.0)
        self.assertEqual(parsed["plans"][0]["name"], "Go")
        self.assertTrue(parsed["complete"])


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        _worker(sys.argv[2])
    else:
        unittest.main()
