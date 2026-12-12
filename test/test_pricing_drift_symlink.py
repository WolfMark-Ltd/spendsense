"""Pricing-drift report writes must not follow a symlink at the output path.

A checkout can carry ``pricing-drift.md`` or its ``.json`` sidecar as a symlink
to a file outside the repository. Publishing the report has to refuse those
paths before it creates, truncates, or replaces anything. Replacing the path
after a separate ``lstat`` is not enough: the open that publishes the bytes
has to tolerate the path becoming a symlink in between.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from symlink_targets import link_target


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pricing-drift.py"
SENTINEL = b"PRICING-DRIFT-SENTINEL-DO-NOT-CLOBBER\n"
CATALOGUE = json.dumps({
    "providers": {
        "probe-provider": {
            "models": {
                "probe-model": {"cost": {"input": 1, "output": 2}},
            },
        },
    },
})

# Loaded into the child interpreter before the script. On a write open of a
# watched path, the hook replaces that directory entry with a symlink to the
# sentinel and then lets the open proceed. A following open truncates the
# sentinel; an open that refuses to follow leaves the sentinel alone.
_HOOK_SOURCE = r"""
import json
import os
import sys

_spec = json.loads(os.environ.get("PRICING_DRIFT_FOLLOW_PROBE") or "null")
if _spec:
    _watched = {}
    for _item in _spec["swaps"]:
        _watched[os.path.abspath(_item["path"])] = os.path.abspath(_item["sentinel"])
    _basenames = {}
    for _path, _sentinel in _watched.items():
        _basenames.setdefault(os.path.basename(_path), []).append((_path, _sentinel))
    _done = set()
    _busy = False
    _nofollow = getattr(os, "O_NOFOLLOW", 0)
    _write_bits = os.O_WRONLY | os.O_RDWR
    _log_path = _spec.get("log")

    def _record(message):
        if not _log_path:
            return
        with open(_log_path, "a", encoding="utf-8") as handle:
            handle.write(message + "\n")

    def _hook(event, args):
        global _busy
        if _busy or event != "open" or len(args) < 3:
            return
        raw, mode, flags = args[0], args[1], args[2]
        if isinstance(raw, bytes):
            try:
                raw = os.fsdecode(raw)
            except (UnicodeDecodeError, ValueError):
                return
        if not isinstance(raw, str):
            return
        try:
            key = os.path.abspath(raw)
        except (OSError, ValueError):
            return
        sentinel = _watched.get(key)
        if sentinel is None:
            matches = _basenames.get(os.path.basename(key), [])
            if len(matches) == 1:
                key, sentinel = matches[0]
            else:
                return
        if key in _done:
            return
        flags = flags if isinstance(flags, int) else 0
        writing = isinstance(mode, str) and (mode[:1] in "wax")
        if flags & _write_bits:
            writing = True
        if flags & os.O_CREAT or flags & os.O_TRUNC:
            writing = True
        if not writing:
            return
        _busy = True
        try:
            link = key + ".probe-link"
            try:
                os.unlink(link)
            except FileNotFoundError:
                pass
            os.symlink(sentinel, link)
            os.replace(link, key)
            _done.add(key)
            followed = "nofollow" if flags & _nofollow else "follow"
            _record(f"{followed} {key}")
        finally:
            _busy = False

    sys.addaudithook(_hook)
"""


def _symlink_supported() -> bool:
    try:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "target"
            target.write_bytes(b"x")
            link = Path(folder) / "link"
            link.symlink_to(target)
            return link.is_symlink()
    except (OSError, NotImplementedError):
        return False


SYMLINK_SUPPORTED = _symlink_supported()
SYMLINK_REQUIRED = unittest.skipUnless(
    SYMLINK_SUPPORTED, "symlink creation is unavailable")


class PricingDriftSymlinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.cache = self.root / "cache.json"
        self.bundled = self.root / "bundled.json"
        self.cache.write_text(CATALOGUE, encoding="utf-8")
        self.bundled.write_text(CATALOGUE, encoding="utf-8")
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.reports = self.root / "reports"
        self.reports.mkdir()

    def _sentinel(self, name: str) -> Path:
        path = self.outside / name
        path.write_bytes(SENTINEL)
        return path

    def _run(self, out: Path, swaps: list[tuple[Path, Path]] | None = None,
             ) -> subprocess.CompletedProcess[bytes]:
        env = os.environ.copy()
        for name in ("http_proxy", "https_proxy", "all_proxy",
                     "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            env.pop(name, None)
        if swaps:
            hook_dir = self.root / "hook"
            hook_dir.mkdir(exist_ok=True)
            (hook_dir / "sitecustomize.py").write_text(_HOOK_SOURCE, encoding="utf-8")
            log_path = self.root / "follow-probe.log"
            payload = {
                "log": str(log_path),
                "swaps": [{"path": str(path), "sentinel": str(sentinel)}
                          for path, sentinel in swaps],
            }
            env["PRICING_DRIFT_FOLLOW_PROBE"] = json.dumps(payload)
            previous = env.get("PYTHONPATH")
            env["PYTHONPATH"] = (str(hook_dir) if not previous
                                 else str(hook_dir) + os.pathsep + previous)
        return subprocess.run(
            [sys.executable, str(SCRIPT),
             "--cache", str(self.cache),
             "--bundled", str(self.bundled),
             "--out", str(out)],
            cwd=ROOT,
            capture_output=True,
            timeout=30,
            env=env,
            check=False,
        )

    def _assert_untouched(self, path: Path, proc: subprocess.CompletedProcess[bytes]) -> None:
        detail = proc.stderr.decode("utf-8", errors="replace")[-400:]
        self.assertTrue(path.is_file(), detail)
        self.assertFalse(path.is_symlink(), detail)
        self.assertEqual(path.read_bytes(), SENTINEL, detail)

    def _assert_refused(self, link: Path, target: str,
                        proc: subprocess.CompletedProcess[bytes]) -> None:
        detail = proc.stderr.decode("utf-8", errors="replace")[-400:]
        self.assertNotEqual(proc.returncode, 0, detail)
        self.assertTrue(link.is_symlink(), detail)
        self.assertEqual(link_target(os.readlink(link)),
                         link_target(target), detail)

    def _names(self, path: Path) -> list[str]:
        return sorted(child.name for child in path.iterdir())

    def _prove_hook_follows(self) -> None:
        """The swap hook itself follows a normal write open.

        Without this, a hook that never loaded would leave the sentinel
        untouched and the race tests would pass while the script still
        truncates through a symlink.
        """
        sentinel = self._sentinel("hook-proof")
        victim = self.reports / "hook-proof-target"
        victim.write_text("regular", encoding="utf-8")
        env = os.environ.copy()
        hook_dir = self.root / "hook-proof"
        hook_dir.mkdir()
        (hook_dir / "sitecustomize.py").write_text(_HOOK_SOURCE, encoding="utf-8")
        env["PRICING_DRIFT_FOLLOW_PROBE"] = json.dumps({
            "swaps": [{"path": str(victim), "sentinel": str(sentinel)}],
        })
        env["PYTHONPATH"] = str(hook_dir)
        proc = subprocess.run(
            [sys.executable, "-c",
             "open(r'''%s''', 'w', encoding='utf-8').write('clobber\\n')" % victim],
            cwd=self.root,
            capture_output=True,
            timeout=30,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        self.assertNotEqual(sentinel.read_bytes(), SENTINEL)
        self.assertTrue(victim.is_symlink())

    def test_regular_report_and_sidecar_are_written(self) -> None:
        out = self.reports / "pricing-drift.md"
        proc = self._run(out)
        detail = proc.stderr.decode("utf-8", errors="replace")[-400:]
        self.assertEqual(proc.returncode, 0, detail)
        self.assertTrue(out.is_file(), detail)
        self.assertFalse(out.is_symlink())
        report = out.read_text(encoding="utf-8")
        self.assertIn("Pricing drift", report)
        sidecar = out.with_suffix(".json")
        self.assertTrue(sidecar.is_file(), detail)
        self.assertFalse(sidecar.is_symlink())
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertIn("counts", payload)
        self.assertEqual(payload["counts"]["models"], 1)

    @SYMLINK_REQUIRED
    def test_report_symlink_is_not_followed(self) -> None:
        sentinel = self._sentinel("report-target")
        out = self.reports / "pricing-drift.md"
        out.symlink_to(sentinel)
        reports, outside = self._names(self.reports), self._names(self.outside)
        proc = self._run(out)
        self._assert_untouched(sentinel, proc)
        self._assert_refused(out, str(sentinel), proc)
        self.assertEqual(self._names(self.reports), reports)
        self.assertEqual(self._names(self.outside), outside)

    @SYMLINK_REQUIRED
    def test_relative_report_symlink_is_not_followed(self) -> None:
        sentinel = self._sentinel("relative-target")
        out = self.reports / "pricing-drift.md"
        relative = os.path.relpath(sentinel, out.parent)
        out.symlink_to(relative)
        reports, outside = self._names(self.reports), self._names(self.outside)
        proc = self._run(out)
        self._assert_untouched(sentinel, proc)
        self._assert_refused(out, relative, proc)
        self.assertEqual(self._names(self.reports), reports)
        self.assertEqual(self._names(self.outside), outside)

    @SYMLINK_REQUIRED
    def test_dangling_report_symlink_creates_nothing(self) -> None:
        missing = self.outside / "created-through-report-symlink"
        out = self.reports / "pricing-drift.md"
        out.symlink_to(missing)
        reports, outside = self._names(self.reports), self._names(self.outside)
        proc = self._run(out)
        self.assertFalse(missing.exists())
        self._assert_refused(out, str(missing), proc)
        self.assertEqual(self._names(self.reports), reports)
        self.assertEqual(self._names(self.outside), outside)

    @SYMLINK_REQUIRED
    def test_json_sidecar_symlink_is_not_followed(self) -> None:
        sentinel = self._sentinel("sidecar-target")
        out = self.reports / "pricing-drift.md"
        sidecar = out.with_suffix(".json")
        sidecar.symlink_to(sentinel)
        reports, outside = self._names(self.reports), self._names(self.outside)
        proc = self._run(out)
        self._assert_untouched(sentinel, proc)
        self._assert_refused(sidecar, str(sentinel), proc)
        self.assertEqual(self._names(self.reports), reports)
        self.assertEqual(self._names(self.outside), outside)

    @SYMLINK_REQUIRED
    def test_dangling_json_sidecar_symlink_creates_nothing(self) -> None:
        missing = self.outside / "created-through-sidecar-symlink"
        out = self.reports / "pricing-drift.md"
        sidecar = out.with_suffix(".json")
        sidecar.symlink_to(missing)
        reports, outside = self._names(self.reports), self._names(self.outside)
        proc = self._run(out)
        self.assertFalse(missing.exists())
        self._assert_refused(sidecar, str(missing), proc)
        self.assertEqual(self._names(self.reports), reports)
        self.assertEqual(self._names(self.outside), outside)

    @SYMLINK_REQUIRED
    def test_checked_out_report_and_sidecar_symlinks_are_not_followed(self) -> None:
        """A commit that records the default names as symlinks survives clone."""
        report_target = self._sentinel("checked-out-report")
        sidecar_target = self._sentinel("checked-out-sidecar")
        source = self.root / "source"
        source.mkdir()
        self._git(source, "init", "-q")
        self._git(source, "config", "user.email", "pricing-drift-test@example.com")
        self._git(source, "config", "user.name", "pricing-drift-test")
        self._git(source, "config", "commit.gpgsign", "false")
        self._git(source, "config", "core.symlinks", "true")
        (source / "README").write_text("anchor\n", encoding="utf-8")
        report_link = source / "pricing-drift.md"
        sidecar_link = source / "pricing-drift.json"
        report_link.symlink_to(os.path.relpath(report_target, source))
        sidecar_link.symlink_to(os.path.relpath(sidecar_target, source))
        self._git(source, "add", "README", "pricing-drift.md", "pricing-drift.json")
        listed = self._git(source, "ls-files", "-s", "pricing-drift.md", "pricing-drift.json")
        self.assertIn("120000", listed)
        self._git(source, "commit", "-qm", "plant report symlinks")
        clone = self.root / "clone"
        self._git(self.root, "clone", "-q", str(source), str(clone))
        cloned_report = clone / "pricing-drift.md"
        cloned_sidecar = clone / "pricing-drift.json"
        self.assertTrue(cloned_report.is_symlink())
        self.assertTrue(cloned_sidecar.is_symlink())
        cloned_names = self._names(clone)
        outside = self._names(self.outside)
        proc = self._run(cloned_report)
        self._assert_untouched(report_target, proc)
        self._assert_untouched(sidecar_target, proc)
        self._assert_refused(cloned_report, os.path.relpath(report_target, clone), proc)
        self.assertTrue(cloned_sidecar.is_symlink())
        self.assertEqual(link_target(os.readlink(cloned_sidecar)),
                         link_target(os.path.relpath(sidecar_target, clone)))
        self.assertEqual(self._names(clone), cloned_names)
        self.assertEqual(self._names(self.outside), outside)

    @SYMLINK_REQUIRED
    def test_report_symlink_swapped_before_open_is_not_followed(self) -> None:
        self._prove_hook_follows()
        sentinel = self._sentinel("race-report")
        out = self.reports / "race-report.md"
        out.write_text("regular report path\n", encoding="utf-8")
        outside = self._names(self.outside)
        proc = self._run(out, swaps=[(out, sentinel)])
        self._assert_untouched(sentinel, proc)
        self.assertEqual(self._names(self.outside), outside)

    @SYMLINK_REQUIRED
    def test_json_symlink_swapped_before_open_is_not_followed(self) -> None:
        self._prove_hook_follows()
        sentinel = self._sentinel("race-sidecar")
        out = self.reports / "race-report.md"
        sidecar = out.with_suffix(".json")
        sidecar.write_text("regular sidecar path\n", encoding="utf-8")
        outside = self._names(self.outside)
        proc = self._run(out, swaps=[(sidecar, sentinel)])
        self._assert_untouched(sentinel, proc)
        self.assertEqual(self._names(self.outside), outside)

    def _git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            cwd=cwd,
            capture_output=True,
            timeout=30,
            check=False,
            text=True,
        )
        detail = proc.stderr[-400:]
        self.assertEqual(proc.returncode, 0, detail)
        return proc.stdout
