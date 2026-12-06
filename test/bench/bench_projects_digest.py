"""Synthetic projects and digest benchmark: python test/bench/bench_projects_digest.py SOURCE_ROOT.

Output includes wall and CPU time, peak process RSS and hashes of the entire
normalised reports for before/after comparison.
"""

import hashlib
import json
import resource
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

root = Path(sys.argv[1])
sys.path[:0] = [str(root), str(root / "test" / "bench")]
import bench_reports as br
import perf_fixture as pf

from wolfmark_ledger import analytics, digest

for n in (10000, 50000, 100000):
    with tempfile.TemporaryDirectory() as tmp:
        fx = pf.build_fixture(tmp, n)
        with sqlite3.connect(fx["events"]) as con:
            con.execute("ALTER TABLE calls ADD COLUMN project_path TEXT")
            con.execute("ALTER TABLE calls ADD COLUMN project_kind TEXT")
            con.execute(
                "UPDATE calls SET project_path = CASE WHEN rowid % 4 = 0 THEN '/synthetic/repo-a' WHEN rowid % 4 = 1 THEN '/synthetic/repo-b' ELSE NULL END, project_kind = CASE WHEN rowid % 4 < 2 THEN 'repository' ELSE NULL END"
            )
        book = pf.fixture_catalogue()
        plans = pf.build_plans()
        counter = br.Counters()
        with br.counting(counter, pf.native_rows()):
            for name, fn in [
                (
                    "projects",
                    lambda fx=fx, book=book: analytics.build_analytics_report(
                        fx["events"],
                        state_db_path=fx["state"],
                        now=pf.NOW,
                        catalogue=book,
                        days=30,
                        project_data=True,
                    ),
                ),
                (
                    "digest",
                    lambda fx=fx, book=book, plans=plans: digest.build_digest(
                        days=30,
                        now=pf.NOW,
                        event_db_path=fx["events"],
                        state_db_path=fx["state"],
                        membership_path=fx["memberships"],
                        plans=plans,
                        catalogue=book,
                        fx_file=fx["fx"],
                        native_snapshots={},
                    ),
                ),
            ]:
                counter.reset()
                t = time.perf_counter()
                cpu = time.process_time()
                out = br.normalize(fn())
                elapsed = time.perf_counter() - t
                cp = time.process_time() - cpu
                h = hashlib.sha256(
                    json.dumps(out, sort_keys=True, default=str).encode()
                ).hexdigest()
                print(
                    json.dumps(
                        {
                            "events": n,
                            "report": name,
                            "wall": round(elapsed, 3),
                            "cpu": round(cp, 3),
                            "digest": h,
                            "counts": vars(counter),
                            "maxrss": resource.getrusage(
                                resource.RUSAGE_SELF
                            ).ru_maxrss,
                        }
                    ),
                    flush=True,
                )
