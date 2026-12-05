#!/usr/bin/env python3
"""Compare the bundled rate snapshot with the current models.dev catalogue.

Outputs a reviewable report (markdown + JSON). Never edits the snapshot.
Exit 1 with --fail-on-change, for CI to open a review.
"""
from __future__ import annotations

import argparse, json, sys, urllib.error, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from wolfmark_ledger.pricing import _parse_catalogue  # noqa: E402

#: Same order of cap as the news and plans feeds (``FEED_MAX_BYTES``).
CATALOGUE_MAX_BYTES = 256 * 1024


class CatalogueError(Exception):
    pass


class _DiscardRedirectBody(urllib.request.HTTPRedirectHandler):
    # The stock handler reads a redirect's whole entity before following it.
    def http_error_302(self, req, fp, code, msg, headers):
        fp.close()
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _decode(body: bytes):
    try:
        return json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise CatalogueError(f"catalogue is not usable JSON ({type(exc).__name__})") from None


def load(target: Path | None, url: str | None, timeout: float = 20,
         max_bytes: int = CATALOGUE_MAX_BYTES):
    if target:
        return _decode(target.read_bytes())
    req = urllib.request.Request(url, headers={"User-Agent": "spend-sense-drift"})
    opener = urllib.request.build_opener(_DiscardRedirectBody)
    try:
        with opener.open(req, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
    except (urllib.error.URLError, OSError) as exc:
        raise CatalogueError(f"catalogue download failed ({type(exc).__name__}: {exc})") from None
    if len(body) > max_bytes:
        raise CatalogueError(f"catalogue exceeds {max_bytes} bytes; raise --max-bytes "
                             "if the live catalogue has legitimately grown")
    return _decode(body)


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive number of bytes")
    return number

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
    ap.add_argument("--max-bytes", type=_positive_int, default=CATALOGUE_MAX_BYTES,
                    help=f"largest catalogue download accepted (default {CATALOGUE_MAX_BYTES})")
    args = ap.parse_args()

    try:
        raw = load(args.cache, None if args.cache else args.url, max_bytes=args.max_bytes)
    except CatalogueError as exc:
        print(f"pricing-drift: {exc}; no report written", file=sys.stderr)
        return 1
    current = _parse_catalogue(raw, source="live", confidence="aggregator", as_of="", version="live")
    bundled = _parse_catalogue(json.loads(args.bundled.read_text(encoding="utf-8")),
                               source="bundled", confidence="bundled", as_of="", version="bundled")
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
    if added_p: lines += ["## New providers", *[f"- `{p}`" for p in added_p], ""]
    if removed_p: lines += ["## Removed providers", *[f"- `{p}`" for p in removed_p], ""]
    if added_m: lines += ["## New models", *[f"- `{p}/{m}`" for p, m in added_m[:200]], ""]
    if removed_m: lines += ["## Removed models", *[f"- `{p}/{m}`" for p, m in removed_m[:200]], ""]
    if changed:
        lines += ["## Rate changes", "| Provider | Model | Bundled in/out/cr/cw | Live |", "|---|---|---|---|"]
        for p, m, before, after in changed[:300]:
            lines.append(f"| `{p}` | `{m}` | {before} | {after} |")
    args.out.write_text("\n".join(lines) + "\n")
    args.out.with_suffix(".json").write_text(json.dumps(
        {"added_providers": added_p, "removed_providers": removed_p,
         "added_models": added_m[:500], "removed_models": removed_m[:500],
         "rate_changes": [{"provider": p, "model": m, "bundled": b, "live": a} for p, m, b, a in changed[:500]],
         "counts": {"providers": len(now), "models": sum(len(v) for v in now.values())}}, indent=2) + "\n")
    print(f"wrote {args.out}: +{len(added_m)} models, -{len(removed_m)}, {len(changed)} rate changes")
    return 1 if args.fail_on_change and (added_p or removed_p or added_m or removed_m or changed) else 0

if __name__ == "__main__":
    raise SystemExit(main())
