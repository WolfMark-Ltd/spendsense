"""Offline benchmark: python test/bench/bench_hermes_resolver.py SOURCE_ROOT HERMES_SOURCE.

Uses Hermes cached-only pricing with synthetic seeded rows and profile.
The Hermes models module is stubbed for provider normalisation and profile
identity; no network, host data, or real credentials are accessed.
"""

import hashlib
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path

root = Path(sys.argv[1])
sys.path[:0] = [str(root), str(root / "test" / "bench"), sys.argv[2]]
import hermes_cli.models_pricing as hp
import perf_fixture as pf
from hermes_constants import hermes_home_key

from wolfmark_ledger import analytics, economics, provider_native

# Enforce cache-only access even if the throttle key changes again. Check
# outside the resolver too, since the adapter catches resolver exceptions.
native_pricing = hp.get_native_model_pricing
fetch_attempts = []
cache_hits = []


def offline_pricing(provider, *, cached_only):
    if not cached_only:
        fetch_attempts.append(provider)
        return {}
    rows = native_pricing(provider, cached_only=True)
    if rows:
        cache_hits.append(provider)
    return rows


hp.get_native_model_pricing = offline_pricing
stub = types.ModuleType("hermes_cli.models")
stub.normalize_provider = lambda p: (p or "openrouter").strip().lower()
stub._pricing_profile_key = hermes_home_key
stub._deepinfra_catalog_cache = {}
stub._deepinfra_catalog_url = lambda: ("", "")
sys.modules["hermes_cli.models"] = stub
pf.PROVIDERS = ("test", "other", "nous", "nous")
pf.MODELS["nous"] = ("n0", "g0")
with tempfile.TemporaryDirectory() as tmp:
    os.environ["HERMES_HOME"] = tmp
    fx = pf.build_fixture(Path(tmp) / "fx", 50000)
    profile = hermes_home_key()
    hp._pricing_provider_cache_keys[(profile, "nous")] = "synthetic"
    hp._pricing_cache["synthetic"] = pf.native_rows()["nouslike"]
    book = pf.fixture_catalogue()
    plans = pf.build_plans()
    for rep in range(3):
        provider_native.reset_for_tests()
        provider_native._last_fetch_attempt[(provider_native.hermes_home(), "nous")] = time.monotonic()
        for name, fn in [
            (
                "analytics",
                lambda: analytics.build_analytics_report(
                    fx["events"],
                    state_db_path=fx["state"],
                    now=pf.NOW,
                    catalogue=book,
                    days=30,
                ),
            ),
            (
                "economics",
                lambda: economics.build_economics_report(
                    now=pf.NOW,
                    event_db_path=fx["events"],
                    state_db_path=fx["state"],
                    membership_path=fx["memberships"],
                    fx_file=fx["fx"],
                    catalogue=book,
                    plans=plans,
                ),
            ),
        ]:
            cache_hits.clear()
            t = time.perf_counter()
            c = time.process_time()
            out = fn()
            wall = time.perf_counter() - t
            cpu = time.process_time() - c
            if fetch_attempts or "nous" not in cache_hits:
                raise AssertionError("expected synthetic cached Nous pricing without any fetch")
            print(
                json.dumps(
                    {
                        "rep": rep,
                        "kind": name,
                        "wall": round(wall, 4),
                        "cpu": round(cpu, 4),
                        "hash": hashlib.sha256(
                            json.dumps(out, sort_keys=True).encode()
                        ).hexdigest(),
                    }
                ),
                flush=True,
            )
