#!/usr/bin/env python3
"""Regenerate the FALLBACK_RATES table inlined in desktop/plugin.js.

Source: ~/.hermes/models_dev_cache.json (the models.dev catalog Hermes already
keeps on disk). Run after switching to a provider whose model is missing:

    python3 scripts/gen-rates.py

The desktop plugin loader rejects relative imports, so the table cannot live in
its own module — this script rewrites the `const FALLBACK_RATES = ...` literal
in place.
"""
import argparse
import json
import math
import os
import re
import stat
import sys

PLUGIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "desktop", "plugin.js")
CACHE = os.path.expanduser("~/.hermes/models_dev_cache.json")

# Providers worth shipping. models.dev has 200+; most are resellers whose rows
# would triple the file for models nobody here routes to.
KEEP = None  # every provider in the catalog; exact rates first


def build(catalog):
    """Build compact rates while retaining explicit cache prices and tier evidence."""
    out = {}
    providers = sorted(catalog) if KEEP is None else KEEP
    for provider in providers:
        entry = catalog.get(provider)
        if not entry:
            continue
        models = {}
        for model_id, model in (entry.get("models") or {}).items():
            cost = model.get("cost") or {}
            inp, outp = cost.get("input"), cost.get("output")
            if inp is None or outp is None:
                continue
            inp = float(inp)
            outp = float(outp)
            if not all(math.isfinite(value) and value >= 0 for value in (inp, outp)):
                continue
            # Keep explicit zero prices, missing cache prices and unresolved
            # context tiers distinct. Bits: flat tier evidence / read / write.
            def known(value):
                """Recognise explicit finite, non-negative prices, including zero."""
                return type(value) in (int, float) and math.isfinite(value) and value >= 0
            cache, write = cost.get("cache_read"), cost.get("cache_write")
            flags = int(not cost.get("tiers") and not cost.get("context_over_200k"))
            flags |= 2 if known(cache) else 0
            flags |= 4 if known(write) else 0
            row = [inp, outp, float(cache) if known(cache) else inp,
                   float(write) if known(write) else None, flags]
            models[str(model_id).lower()] = row
        if models:
            out[provider] = models
    return out


def open_bundle(path):
    """Open the bundle for read/write without following symlinks anywhere below its grandparent.

    The returned descriptor is the only handle used for both the read and the
    rewrite, so a checked-out or swapped-in symlink can never redirect the write.
    """
    parent, name = os.path.split(os.path.abspath(path))
    grandparent, parent_name = os.path.split(parent)
    nofollow = os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    root_fd = os.open(grandparent, os.O_RDONLY | os.O_DIRECTORY | nofollow)
    try:
        dir_fd = os.open(parent_name, os.O_RDONLY | os.O_DIRECTORY | nofollow, dir_fd=root_fd)
    finally:
        os.close(root_fd)
    try:
        fd = os.open(path, os.O_RDWR | nofollow)
        try:
            opened = os.fstat(fd)
            entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if not stat.S_ISREG(opened.st_mode):
                raise OSError(f"{path} is not a regular file")
            if (opened.st_dev, opened.st_ino) != (entry.st_dev, entry.st_ino):
                raise OSError(f"{path} changed while it was being opened")
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(dir_fd)
    return fd


def main():
    """Regenerate the inline rate table from the selected catalogue or Hermes cache."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalogue', default=CACHE, help='explicit offline catalogue, or the Hermes cache')
    args = parser.parse_args()
    source_path = args.catalogue
    if not os.path.exists(source_path):
        sys.exit(f"missing {source_path} — run Hermes once so it fetches models.dev")
    catalog = json.load(open(source_path))
    catalog = catalog.get("data", catalog.get("providers", catalog))
    table = build(catalog)
    literal = json.dumps(table, sort_keys=True, separators=(",", ":"))

    try:
        fd = open_bundle(PLUGIN)
    except OSError as exc:
        sys.exit(f"refusing to rewrite {PLUGIN}: it must be a regular file, not a symlink ({exc})")
    with os.fdopen(fd, "r+", encoding="utf-8", newline="") as bundle:
        source = bundle.read()
        pattern = re.compile(r"(const FALLBACK_RATES = /\* @generated \*/ )(\{.*?\})\n", re.S)
        if not pattern.search(source):
            sys.exit("could not find the FALLBACK_RATES literal in plugin.js")
        source = pattern.sub(lambda m: m.group(1) + literal + "\n", source, count=1)
        bundle.seek(0)
        bundle.truncate()
        bundle.write(source)

    print(f"wrote FALLBACK_RATES in desktop/plugin.js: {sum(len(v) for v in table.values())} models "
          f"across {len(table)} providers ({len(literal)} bytes)")


if __name__ == "__main__":
    main()
