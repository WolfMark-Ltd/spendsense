"""Build the project-report payload the desktop export actually renders.

Runs the collector snapshot and the session-workspace fallback, then the
analytics report those rows feed. Prints one JSON object on stdout.
"""
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wolfmark_ledger import collector, store
from wolfmark_ledger.analytics import build_analytics_report
from wolfmark_ledger.digest import _escape
from wolfmark_ledger.pricing import Catalogue, Rate

# Directory names cannot contain '/'. These are legal Linux directory names
# and are also active GitHub-flavored Markdown when left unescaped.
IMAGE = "![track](https:evil.example)"
LINK = "[Pay invoice](https:evil.example)"
HTML = '<img src="https:evil.example">'
# Backslash, pipe, newline and HTML in one workspace path. Escape order
# matters: a backslash is escaped before the characters that follow it.
MIXED = "a\\!*_[x]`~|line\r\n<b>"
# Provider ids are not filenames, so a normal https URL fits in the 80-character column.
PROVIDER = "![track](https://evil.example/a.png)"
AUTOLINK_SAMPLES = [
    "https://model.example/phish",
    "www.model.example",
    "owner@model.example",
    "/home/victim/notes/owner@workspace.example",
    "![x](https://attacker.example/view.png)",
    "http\u017f://model.example/phish",
    "owner/model-v2",
]


def project_name(row: dict) -> str:
    """Same composition as desktop/plugin.js projectName for English labels."""
    path = str(row.get("path") or "")
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    leaf = parts[-1] if parts else path
    kind = "Repository" if row.get("kind") == "repository" else "Directory"
    return f"{leaf} · {path} ({kind})"


def main() -> None:
    repo = f"/home/victim/src/{IMAGE}"
    directory = f"/home/victim/notes/{LINK}"
    html_dir = f"/tmp/{HTML}"
    mixed = f"/tmp/{MIXED}"
    now = time.time()
    fixture_root = Path(os.environ["SPENDSENSE_MARKDOWN_FIXTURE_ROOT"])
    with TemporaryDirectory(prefix="data-", dir=fixture_root) as directory_name:
        state = Path(directory_name) / "state.db"
        events = Path(directory_name) / "usage.db"
        with closing(sqlite3.connect(state)) as conn, conn:
            conn.execute("CREATE TABLE sessions (id TEXT, cwd TEXT, git_repo_root TEXT)")
            conn.execute("INSERT INTO sessions VALUES (?,?,?)", ("s-repo", repo, repo))
            conn.execute("INSERT INTO sessions VALUES (?,?,?)", ("s-dir", directory, None))
            conn.execute("INSERT INTO sessions VALUES (?,?,?)", ("s-html", html_dir, None))
            conn.execute("INSERT INTO sessions VALUES (?,?,?)", ("s-mixed", mixed, mixed))
        book = Catalogue({"test": {"plain": Rate(2, 4)}}, "fixture", "test", "", "1")
        try:
            with patch("wolfmark_ledger.db.default_db_path", return_value=state):
                recorded = collector._base_record("main", {
                    "session_id": "s-repo",
                    "api_request_id": "repo",
                    "model": IMAGE,
                    "provider": PROVIDER,
                    "aux_task": "",
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 1,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                        "cache_read_reported": 1,
                        "cache_write_reported": 1,
                    },
                })
                recorded["outcome"] = "ok"
                if recorded["project_path"] != repo or recorded["project_kind"] != "repository":
                    raise SystemExit("collector snapshot did not keep the repository path")
                store.record(recorded, path=events, state_db_path=state)
                for session_id, event_id in (("s-dir", "dir"), ("s-html", "html"), ("s-mixed", "mixed")):
                    row = dict(recorded)
                    row["event_id"] = event_id
                    row["session_id"] = session_id
                    row["project_path"] = None
                    row["project_kind"] = None
                    row["model"] = "plain"
                    row["provider"] = "test"
                    store.record(row, path=events, state_db_path=state)
        finally:
            writer = store._WRITER
            store._WRITER = store._WRITER_PATH = store._WRITER_GENERATION = None
            if writer is not None:
                writer.close()
        report = build_analytics_report(
            events, state_db_path=state, project_data=True, days=30, now=now + 1,
            catalogue=book, include_previous=False)
    names = [project_name(row) for row in report["projects"]]
    if not any(IMAGE in name and "(Repository)" in name for name in names):
        raise SystemExit("repository image path did not reach the report")
    if not any(LINK in name and "(Directory)" in name for name in names):
        raise SystemExit("directory link path did not reach the report")
    if not any(HTML in name for name in names):
        raise SystemExit("html path did not reach the report")
    if not any(MIXED in name for name in names):
        raise SystemExit("mixed path did not reach the report")
    models = report["by_model"]
    if not any(row["model"] == IMAGE and row["provider"] == PROVIDER for row in models):
        raise SystemExit("model and provider were rewritten before the report")
    print(json.dumps({
        "report": report,
        "project_cells": names,
        "model": IMAGE,
        "provider": PROVIDER,
        "escaped_project_cells": [_escape(name) for name in names],
        "autolink_samples": AUTOLINK_SAMPLES,
        "escaped_autolink_samples": [_escape(value) for value in AUTOLINK_SAMPLES],
        "raw_active": [IMAGE, LINK, HTML, PROVIDER, MIXED],
    }))


if __name__ == "__main__":
    main()
