"""Job-summary Markdown from pricing-page plan names.

The daily source check fetches a vendor page, copies a Kilo table header into
the plan name, and the workflow writes that name into the Actions job summary.
GitHub renders that file as GitHub-flavored Markdown. A header that is also
image or link syntax must not stay an active image or link there.

These tests follow the workflow script that appends to ``GITHUB_STEP_SUMMARY``.
They fail while a parsed header is still rendered as an image, a link, or an
extended autolink, including when the same summary is carried forward from the
previous report.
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
import unittest
from pathlib import Path
from urllib.parse import urlparse

from wolfmark_ledger import source_check as C
from wolfmark_ledger.catalogue_money import slug

ROOT = Path(__file__).resolve().parent.parent
CATALOGUE = ROOT / "catalogue"
WORKFLOW = ROOT / ".github" / "workflows" / "source-check.yml"

IMAGE_URL = "https://attacker.example/view.png"
LINK_URL = "https://attacker.example/phish"
ATTACK_HOST = "attacker.example"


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
    """Run the workflow's summary step the way the shell redirect does.

    The step is ``python3 - >> "$GITHUB_STEP_SUMMARY"``. Anything the script
    writes to that file is kept, and its stdout is appended afterwards.
    """
    run = directory / "run"
    target = run / "source-check"
    target.mkdir(parents=True, exist_ok=True)
    (target / "report.json").write_text(json.dumps(report), encoding="utf-8")
    summary = run / "step-summary.md"
    summary.write_text("", encoding="utf-8")
    env = os.environ.copy()
    env["GITHUB_STEP_SUMMARY"] = str(summary)
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(
        [sys.executable, "-c", workflow_summary_source()],
        cwd=run,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    with summary.open("a", encoding="utf-8") as handle:
        handle.write(completed.stdout)
    return summary.read_text(encoding="utf-8")


def _mask_fenced_code(text: str) -> str:
    """Drop fenced code. GFM treats the contents as literal text."""
    lines = text.split("\n")
    masked = []
    fence: tuple[str, int] | None = None
    for line in lines:
        body = line.lstrip(" ")
        indent = len(line) - len(body)
        if fence is not None:
            marker, length = fence
            if indent <= 3 and len(body) >= length and set(body) == {marker}:
                fence = None
            masked.append("")
            continue
        match = re.match(r"(`{3,}|~{3,})", body)
        if indent <= 3 and match:
            token = match.group(1)
            info = body[len(token):]
            if not (token[0] == "`" and "`" in info):
                fence = (token[0], len(token))
                masked.append("")
                continue
        masked.append(line)
    return "\n".join(masked)


def _mask_code_spans(text: str) -> str:
    """Drop inline code spans. An unmatched backtick does not start a span."""
    chars = list(text)
    index = 0
    while index < len(chars):
        if chars[index] != "`":
            index += 1
            continue
        end = index
        while end < len(chars) and chars[end] == "`":
            end += 1
        length = end - index
        cursor = end
        closer = None
        while cursor < len(chars):
            if chars[cursor] != "`":
                cursor += 1
                continue
            stop = cursor
            while stop < len(chars) and chars[stop] == "`":
                stop += 1
            if stop - cursor == length:
                closer = stop
                break
            cursor = stop
        if closer is None:
            index = end
            continue
        for pos in range(index, closer):
            chars[pos] = " "
        index = closer
    return "".join(chars)


def _trim_autolink(url: str) -> str:
    """Trailing punctuation GFM does not treat as part of an extended autolink."""
    while url and url[-1] in "?!.,:*_~":
        url = url[:-1]
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1]
    return url


def _balanced_destination(text: str, start: int) -> str | None:
    """Destination after ``](``, honoring backslash escapes and ``<...>``."""
    index = start
    while index < len(text) and text[index] in " \t":
        index += 1
    if index >= len(text):
        return None
    if text[index] == "<":
        end = text.find(">", index + 1)
        if end == -1:
            return None
        return text[index + 1:end]
    depth = 0
    pos = index
    while pos < len(text) and text[pos] not in " \t\n":
        char = text[pos]
        if char == "\\" and pos + 1 < len(text):
            pos += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return text[index:pos]
            depth -= 1
        pos += 1
    return None


def _inline_destinations(text: str) -> list[str]:
    """Image and link destinations whose opening markers are not escaped."""
    found = []
    index = 0
    while index < len(text):
        if text[index] == "\\" and index + 1 < len(text):
            index += 2
            continue
        image = text.startswith("![", index)
        link = text.startswith("[", index)
        if not image and not link:
            index += 1
            continue
        label = index + (2 if image else 1)
        close = label
        depth = 1
        while close < len(text) and depth:
            if text[close] == "\\" and close + 1 < len(text):
                close += 2
                continue
            if text[close] == "[":
                depth += 1
            elif text[close] == "]":
                depth -= 1
            close += 1
        if depth or close >= len(text) or text[close - 1] != "]" or text[close] != "(":
            index += 2 if image else 1
            continue
        destination = _balanced_destination(text, close + 1)
        if destination:
            found.append(destination)
        index = close + 1
    return found


def active_destination_hosts(text: str) -> set[str]:
    """Hosts a GFM job summary would request or link to outside code."""
    visible = _mask_code_spans(_mask_fenced_code(text))
    urls = list(_inline_destinations(visible))
    for match in re.finditer(r"<(https?://[^>\s]+)>", visible):
        urls.append(match.group(1))
    for match in re.finditer(r"(?:^|[\s*_~(])(https?://[^\s<]+)", visible):
        urls.append(_trim_autolink(match.group(1)))
    hosts = set()
    for url in urls:
        host = urlparse(url).hostname
        if host:
            hosts.add(host.lower().rstrip("."))
    return hosts


def _page(headers: list[str], cells: list[str]) -> str:
    head = "".join(f"<th>{cell}</th>" for cell in headers)
    body = "".join(f"<td>{cell}</td>" for cell in cells)
    return f"<html><body><table><tr>{head}</tr><tr>{body}</tr></table></body></html>"


class SummaryMarkdownOracleTests(unittest.TestCase):
    """The oracle matches the GFM rules the job summary is documented to use."""

    def test_a_raw_image_and_link_are_active(self):
        text = f"New plan Enterprise ![x]({IMAGE_URL}) and [billing]({LINK_URL})"
        self.assertEqual(active_destination_hosts(text), {ATTACK_HOST})

    def test_a_bare_url_is_an_extended_autolink(self):
        self.assertEqual(active_destination_hosts(f"see {IMAGE_URL} today"), {ATTACK_HOST})

    def test_a_fence_or_a_matched_code_span_is_literal(self):
        fenced = f"```\nNew plan ![x]({IMAGE_URL})\n```\n"
        spanned = f"New plan `` ![x]({IMAGE_URL}) ``"
        self.assertEqual(active_destination_hosts(fenced), set())
        self.assertEqual(active_destination_hosts(spanned), set())

    def test_one_backtick_does_not_hide_a_later_image(self):
        text = f"Enterprise` ![x]({IMAGE_URL}) at 40"
        self.assertEqual(active_destination_hosts(text), {ATTACK_HOST})

    def test_escaped_delimiters_do_not_hide_a_bare_url(self):
        text = f"Enterprise \\!\\[x\\]\\({IMAGE_URL}\\)"
        self.assertEqual(active_destination_hosts(text), {ATTACK_HOST})


class JobSummaryMarkdownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "catalogue"
        shutil.copytree(CATALOGUE, self.dir,
                        ignore=shutil.ignore_patterns("revisions", "history", "__pycache__"))
        self.offline = Path(self.tmp.name) / "offline"
        self.render_dir = Path(self.tmp.name) / "render"

    def tearDown(self):
        self.tmp.cleanup()

    def _fixture(self, html: str) -> None:
        sources = self.offline / "sources"
        sources.mkdir(parents=True, exist_ok=True)
        (sources / "kilocode-pricing.html").write_text(html, encoding="utf-8")

    def _check(self, **kwargs):
        return C.check(self.dir, offline_dir=self.offline,
                       source_ids=["kilocode-pricing"], **kwargs)

    def _entry(self, report: dict) -> dict:
        return next(row for row in report["sources"] if row["source_id"] == "kilocode-pricing")

    def _assert_live_teams_page(self, report: dict) -> None:
        entry = self._entry(report)
        self.assertTrue(entry["usable"])
        self.assertGreaterEqual(entry["plans_observed"], 1)
        plans = report["candidates"]["kilocode-pricing"]["plans"]
        self.assertIn("kilocode.teams", {plan["id"] for plan in plans})
        self.assertTrue(report["changes"])

    def _assert_rendered_safe(self, report: dict) -> None:
        text = render_job_summary(report, self.render_dir)
        hosts = active_destination_hosts(text)
        self.assertNotIn(ATTACK_HOST, hosts, text)
        self.assertIn("changes:", text)
        for change in report["changes"]:
            self.assertIn(change["key"], text)

    def test_a_priced_header_image_is_not_requested_from_the_job_summary(self):
        label = f"Enterprise ![x]({IMAGE_URL})"
        self._fixture(_page(
            ["Feature", "Individual", "Teams", label],
            ["Platform plan", "$0", "$15/user/month", "$40/user/month"],
        ))
        report = self._check()
        self._assert_live_teams_page(report)
        self._assert_rendered_safe(report)

    def test_a_priced_header_link_is_not_shown_in_the_job_summary(self):
        label = f"Enterprise [billing]({LINK_URL})"
        self._fixture(_page(
            ["Feature", "Individual", "Teams", label],
            ["Platform plan", "$0", "$15/user/month", "$40/user/month"],
        ))
        report = self._check()
        self._assert_live_teams_page(report)
        self._assert_rendered_safe(report)

    def test_a_backtick_in_the_header_does_not_keep_the_image_active(self):
        label = f"Enterprise` ![x]({IMAGE_URL})"
        self._fixture(_page(
            ["Feature", "Individual", "Teams", label],
            ["Platform plan", "$0", "$15/user/month", "$40/user/month"],
        ))
        report = self._check()
        self._assert_live_teams_page(report)
        self._assert_rendered_safe(report)

    def test_a_renamed_plan_keeps_the_header_out_of_the_job_summary(self):
        label = f"Kilo Teams ![x]({IMAGE_URL})"
        plan_id = f"kilocode.{slug(label)}"
        baseline_path = self.dir / "baselines" / "kilocode-pricing.json"
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        baseline["plans"][0]["id"] = plan_id
        baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
        self._fixture(_page(
            ["Feature", "Individual", label, "Enterprise"],
            ["Platform plan", "$0", "$15/user/month", "Contact us"],
        ))
        report = self._check()
        entry = self._entry(report)
        self.assertTrue(entry["usable"])
        self.assertGreaterEqual(entry["plans_observed"], 1)
        self.assertTrue(report["changes"])
        # The baseline id is the slug of this header, so the unfixed parser
        # reports a rename whose summary contains the image. A fix may instead
        # keep a short label and a different id; either way the summary that
        # is rendered must not request the image.
        self._assert_rendered_safe(report)

    def test_a_carried_forward_summary_is_not_an_active_image(self):
        key = "plan_added:kilocode.enterprise-x-https-attacker-example-view-png"
        prior = {"changes": [{
            "key": key,
            "plan_id": "kilocode.enterprise-x-https-attacker-example-view-png",
            "family": "kilocode",
            "action": "plan_added",
            "materiality": "review",
            "before": None,
            "after": {"name": f"Enterprise ![x]({IMAGE_URL})"},
            "evidence": {"source_id": "kilocode-pricing"},
            "summary": f"New plan Enterprise ```\n![x]({IMAGE_URL})\n```` at 40 USD/month",
        }]}
        report = self._check(prior=prior)
        self.assertFalse(self._entry(report)["usable"])
        carried = [change for change in report["changes"] if change.get("carried_forward")]
        self.assertEqual([change["key"] for change in carried], [key])
        self._assert_rendered_safe(report)
