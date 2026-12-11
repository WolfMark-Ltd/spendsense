#!/usr/bin/env python3
"""Generate the Model News editorial golden fixture.

The Desktop plugin carries a JavaScript port of the deterministic briefing in
``wolfmark_ledger/news_briefing.py`` so the headline surface works before a
publisher emits ``central.briefing``. Both implementations must agree on the
facts a headline prints — event type, headline code and parameters, family
identity, magnitude and event links — so this script records the Python
builder's answer for the committed Model News fixture and
``test/news-editorial.test.mjs`` asserts the JavaScript port reproduces it.

Usage (from the repository root)::

    python3 scripts/news-editorial-golden.py

Writes ``test/fixtures/news/editorial-golden.json``. Only ``family_label`` is
excluded from the comparison: it is cosmetic presentation and may be improved
without changing any published claim.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wolfmark_ledger import news_briefing as nb  # noqa: E402

FIXTURE = ROOT / "test" / "fixtures" / "news" / "realistic.json"
OUTPUT = ROOT / "test" / "fixtures" / "news" / "editorial-golden.json"


def _open_output_dir(output: Path) -> int:
    """Open ``output``'s directory without following symlinks below ROOT.

    A checkout controls every path component under ROOT, so each one is
    opened relative to its parent with ``O_NOFOLLOW``.
    """
    parts = output.parent.relative_to(ROOT).parts
    flags = os.O_RDONLY | os.O_DIRECTORY
    fd = os.open(ROOT, flags)
    try:
        for part in parts:
            child = os.open(part, flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_output(output: Path, text: str) -> None:
    """Replace ``output`` with ``text`` without writing through a symlink.

    The data goes to a new file in the bound directory and is renamed over
    the final name; rename replaces a symlink itself, never its target.
    """
    dir_fd = _open_output_dir(output)
    try:
        tmp_name = f".{output.name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp_name,
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o666, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(tmp_name, output.name,
                       src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(dir_fd)


def main() -> int:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    items = list(payload.get("local", {}).get("items") or [])
    items.extend(payload.get("central", {}).get("items") or [])
    generated_at = str(payload.get("central", {}).get("fetched_at") or "")

    briefing = nb.build_briefing(items, generated_at=generated_at)
    document = {
        "source": "wolfmark_ledger.news_briefing.build_briefing",
        "fixture": FIXTURE.name,
        "generated_at": generated_at,
        "sections": [
            {
                "id": section["id"],
                "total": section["total"],
                "entries": [
                    {
                        "event_type": entry.get("event_type"),
                        "headline_code": entry.get("headline_code"),
                        "headline_params": entry.get("headline_params"),
                        "provider": entry.get("provider"),
                        "model": entry.get("model"),
                        "model_family": entry.get("model_family"),
                        "observed_at": entry.get("observed_at"),
                        "confidence": entry.get("confidence"),
                        "event_ids": entry.get("event_ids"),
                        "magnitude": {
                            "max_abs_pct": entry.get("magnitude", {}).get("max_abs_pct"),
                            "dominant_pct": entry.get("magnitude", {}).get("dominant_pct"),
                            "max_abs_delta": entry.get("magnitude", {}).get("max_abs_delta"),
                            "rate": entry.get("magnitude", {}).get("rate"),
                            "direction": entry.get("magnitude", {}).get("direction"),
                            "zero_baseline": entry.get("magnitude", {}).get("zero_baseline"),
                        },
                        "variants": [
                            {
                                "event_type": variant.get("event_type"),
                                "headline_code": variant.get("headline_code"),
                                "headline_params": variant.get("headline_params"),
                                "provider": variant.get("provider"),
                                "model": variant.get("model"),
                                "observed_at": variant.get("observed_at"),
                                "source_url": variant.get("source_url"),
                                "provenance": variant.get("provenance"),
                                "confidence": variant.get("confidence"),
                                "event_ids": variant.get("event_ids"),
                            }
                            for variant in entry.get("variants") or []
                        ],
                    }
                    for entry in section["entries"]
                ],
            }
            for section in briefing["sections"]
        ],
        "counts": briefing["counts"],
        "unsupported": briefing["unsupported"],
        "all_updates": briefing["all_updates"],
    }
    _write_output(OUTPUT, json.dumps(document, indent=2, sort_keys=False) + "\n")
    print(f"wrote {OUTPUT.relative_to(ROOT)} "
          f"({len(document['sections'])} sections, "
          f"{sum(len(section['entries']) for section in document['sections'])} entries)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
