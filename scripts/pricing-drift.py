#!/usr/bin/env python3
"""Compare the bundled rate snapshot with the current models.dev catalogue.

Outputs a reviewable report (markdown + JSON). Never edits the snapshot.
Exit 1 with --fail-on-change, for CI to open a review.
"""
from __future__ import annotations

import argparse
import http.client
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from wolfmark_ledger.atomic_file import UnsafeOutputPath, replace_regular_file  # noqa: E402
from wolfmark_ledger.pricing import _parse_catalogue  # noqa: E402
from wolfmark_ledger.pinned_http import open_pinned, read_limited  # noqa: E402

CATALOGUE_MAX_BYTES = 16 * 1024 * 1024
JSON_MAX_DEPTH = 64


def _code_span(value: str, *, table_cell: bool = False) -> str:
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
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


def _validate_json_depth(text: str) -> None:
    depth = 0
    quoted = False
    escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > JSON_MAX_DEPTH:
                raise ValueError("catalogue JSON nesting exceeds the limit")
        elif char in "]}":
            depth -= 1
            if depth < 0:
                raise ValueError("catalogue JSON is malformed")


def _decode_json(raw: bytes):
    try:
        text = raw.decode("utf-8-sig")
        _validate_json_depth(text)
        return json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("catalogue JSON is invalid or too deeply nested") from exc


def _validate_catalogue_shape(raw: object) -> None:
    """Reject malformed provider/model/tier containers before diffing prices.

    ``providers`` entries may use the models.dev ``{"models": {...}}``
    shape or the legacy flat provider-to-model map accepted by the shared
    parser. A models.dev ``data`` envelope always requires its ``models`` map.
    """
    if not isinstance(raw, dict):
        raise ValueError("catalogue must be an object")
    models_dev_envelope = "data" in raw and "providers" not in raw
    if "providers" in raw:
        providers = raw["providers"]
        if not isinstance(providers, dict):
            raise ValueError("catalogue providers must be an object")
    else:
        providers = raw.get("data", raw)
        if not isinstance(providers, dict):
            raise ValueError("catalogue data must be an object")

    for provider, entry in providers.items():
        if not isinstance(provider, str) or not isinstance(entry, dict):
            raise ValueError("catalogue provider entries must be objects")
        if "models" in entry:
            models = entry["models"]
            if not isinstance(models, dict):
                raise ValueError("catalogue provider models must be an object")
        elif models_dev_envelope:
            raise ValueError("models.dev provider is missing its models object")
        else:
            models = entry

        for model, record in models.items():
            if not isinstance(model, str) or not isinstance(record, dict):
                raise ValueError("catalogue model entries must be objects")
            cost = record.get("cost")
            if cost is not None and not isinstance(cost, dict):
                raise ValueError("catalogue model cost must be an object")
            if cost is None and any(key in record for key in ("input", "output")):
                cost = record
            if isinstance(cost, dict) and "tiers" in cost:
                tiers = cost["tiers"]
                if not isinstance(tiers, list) or any(not isinstance(tier, dict) for tier in tiers):
                    raise ValueError("catalogue model tiers must be an array of objects")


def _load_file(target: Path):
    with target.open("rb") as handle:
        raw = handle.read(CATALOGUE_MAX_BYTES + 1)
    if len(raw) > CATALOGUE_MAX_BYTES:
        raise ValueError("catalogue file exceeds the size limit")
    return _decode_json(raw)


def load(target: Path | None, url: str | None, timeout: float = 20):
    if target:
        return _load_file(target)
    req = urllib.request.Request(url, headers={"User-Agent": "spend-sense-drift"})
    with open_pinned(req, timeout=timeout) as response:
        raw = read_limited(response, CATALOGUE_MAX_BYTES)
    return _decode_json(raw)

def table(cat):
    if cat is None:
        return {}
    return {p: {m: (r.input, r.output, r.cache_read, r.cache_write) for m, r in models.items()}
            for p, models in cat.providers.items()}

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", type=Path)
    ap.add_argument("--url", default="https://models.dev/api.json")
    ap.add_argument("--bundled", type=Path, default=ROOT / "catalogue" / "rates.json")
    ap.add_argument("--out", type=Path, default=ROOT / "pricing-drift.md")
    ap.add_argument("--fail-on-change", action="store_true")
    args = ap.parse_args()

    try:
        current_raw = load(args.cache, None if args.cache else args.url)
        bundled_raw = _load_file(args.bundled)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        print(f"pricing-drift: {type(exc).__name__}; no report written", file=sys.stderr)
        return 1
    try:
        _validate_catalogue_shape(current_raw)
        _validate_catalogue_shape(bundled_raw)
        current = _parse_catalogue(current_raw, source="live", confidence="aggregator", as_of="", version="live")
        bundled = _parse_catalogue(bundled_raw, source="bundled", confidence="bundled", as_of="", version="bundled")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        print(f"pricing-drift: catalogue shape is invalid ({type(exc).__name__}); no report written",
              file=sys.stderr)
        return 1
    if current is None or bundled is None:
        print("pricing-drift: current or bundled catalogue is unusable; no report written",
              file=sys.stderr)
        return 1
    now, old = table(current), table(bundled)
    added_p = sorted(set(now) - set(old)); removed_p = sorted(set(old) - set(now))
    added_m, removed_m, changed = [], [], []
    for provider in sorted(set(now) & set(old)):
        for model in sorted(set(now[provider]) - set(old[provider])):
            added_m.append((provider, model))
        for model in sorted(set(old[provider]) - set(now[provider])):
            removed_m.append((provider, model))
        for model in sorted(set(now[provider]) & set(old[provider])):
            if now[provider][model] != old[provider][model]:
                changed.append((provider, model, old[provider][model], now[provider][model]))

    lines = ["# Pricing drift — bundled snapshot vs live models.dev", "",
             f"Providers: +{len(added_p)} / -{len(removed_p)} · Models: +{len(added_m)} / -{len(removed_m)} · "
             f"Rate changes: {len(changed)}", ""]
    if added_p: lines += ["## New providers", *[f"- {_code_span(p)}" for p in added_p], ""]
    if removed_p: lines += ["## Removed providers", *[f"- {_code_span(p)}" for p in removed_p], ""]
    if added_m: lines += ["## New models", *[f"- {_code_span(p + '/' + m)}" for p, m in added_m[:200]], ""]
    if removed_m: lines += ["## Removed models", *[f"- {_code_span(p + '/' + m)}" for p, m in removed_m[:200]], ""]
    if changed:
        lines += ["## Rate changes", "| Provider | Model | Bundled in/out/cr/cw | Live |", "|---|---|---|---|"]
        for p, m, before, after in changed[:300]:
            lines.append(
                f"| {_code_span(p, table_cell=True)} | {_code_span(m, table_cell=True)} "
                f"| {before} | {after} |")
    document = json.dumps(
        {"added_providers": added_p, "removed_providers": removed_p,
         "added_models": added_m[:500], "removed_models": removed_m[:500],
         "rate_changes": [{"provider": p, "model": m, "bundled": b, "live": a} for p, m, b, a in changed[:500]],
         "counts": {"providers": len(now), "models": sum(len(v) for v in now.values())}}, indent=2) + "\n"
    try:
        replace_regular_file(args.out, "\n".join(lines) + "\n", root=ROOT)
        replace_regular_file(args.out.with_suffix(".json"), document, root=ROOT)
    except UnsafeOutputPath as exc:
        print(f"pricing-drift: {exc}; report not written", file=sys.stderr)
        return 1
    print(f"wrote {args.out}: +{len(added_m)} models, -{len(removed_m)}, {len(changed)} rate changes")
    return 1 if args.fail_on_change and (added_p or removed_p or added_m or removed_m or changed) else 0

if __name__ == "__main__":
    raise SystemExit(main())
