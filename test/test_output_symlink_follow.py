"""Generated reports must not follow a symbolic link at their output path.

A checkout can replace a report path with a symlink to a file outside the
repository. Running the generator must leave that file untouched, must not
create it when it is missing, and must not remove the symlink. The same rule
applies to every generator that writes a fixed path inside the tree.

The swap test replaces a regular output file with a symlink after any earlier
lookup and before the write is allowed to run. A check that looks the path up
and then opens it again still fails that test.

These generators are not covered here because they do not write a fixed
repository path an untrusted checkout can replace:

- ``scripts/catalogue-maintain.py`` writes only an operator-supplied ``--out``.
- ``wolfmark_ledger/source_check.py`` ``write_report`` writes only an
  operator-supplied ``--out`` (there is no default path).
- ``scripts/build-test-plugin.py`` refuses an output directory that already
  exists, then creates the files it writes inside that new directory.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from symlink_targets import link_target

ROOT = Path(__file__).resolve().parents[1]
KEEP = "echo KEEP\n"
PAYLOAD = '$(printf symlink-overwrite)\n'

WATCHER = textwrap.dedent(
    r"""
    import os, sys, runpy
    mode, secret, root, outside, script, swaps = sys.argv[1:7]
    root = os.path.abspath(root)
    outside = os.path.abspath(outside)
    pairs = {}
    for line in swaps.splitlines():
        if not line:
            continue
        output, target = line.split("\t", 1)
        pairs[os.path.abspath(output)] = target
    created = []
    swapped = set()
    busy = False

    def watch(event, args):
        global busy
        if busy or event != "open" or not isinstance(args, tuple) or len(args) < 3:
            return
        name, _mode, flags = args[0], args[1], args[2]
        if not isinstance(flags, int):
            return
        busy = True
        try:
            if isinstance(name, int):
                return
            path = os.fspath(name)
            absolute = os.path.abspath(path)
            watched = (
                absolute == os.path.abspath(secret)
                or absolute.startswith(root + os.sep)
                or absolute.startswith(outside + os.sep)
            )
            writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND))
            # Also inject at staging, before the final destination recheck.
            for output in pairs:
                if os.path.basename(path).startswith("." + os.path.basename(output) + "."):
                    absolute = output
            if mode == "swap" and writing and absolute in pairs and absolute not in swapped:
                swapped.add(absolute)
                temporary = absolute + ".incoming-link"
                if os.path.lexists(temporary):
                    os.unlink(temporary)
                os.symlink(pairs[absolute], temporary)
                os.replace(temporary, absolute)
            # A path that does not exist yet is a new file. Recording it here,
            # before the open returns, still counts if the writer deletes it
            # after refusing. An open of a path that already exists is not a
            # create; truncating a symlink target is caught by the sentinel.
            if mode != "swap" and watched and flags & os.O_CREAT and not os.path.lexists(path):
                created.append(absolute)
        finally:
            busy = False

    sys.addaudithook(watch)
    sys.argv = [script, *sys.argv[7:]]
    try:
        runpy.run_path(script, run_name="__main__")
    finally:
        report = os.environ["SYMLINK_WATCH_REPORT"]
        busy = True
        with open(report, "w", encoding="utf-8") as handle:
            handle.write("\n".join(swapped if mode == "swap" else created))
    """
)


class OutputSymlinkFollowTests(unittest.TestCase):
    """Fail while a generator follows a symlink planted at its output path."""

    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="symlink-follow-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.base)
        try:
            (cls.base / "probe").symlink_to("missing")
        except OSError as exc:
            raise unittest.SkipTest(str(exc))
        cls.repo = cls.base / "repo"
        cls.outside = cls.base / "outside"
        cls.outside.mkdir()
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        for name in ("scripts", "wolfmark_ledger", "catalogue"):
            shutil.copytree(ROOT / name, cls.repo / name, ignore=ignore)
        shutil.copytree(
            ROOT / "test" / "fixtures" / "news",
            cls.repo / "test" / "fixtures" / "news",
            ignore=ignore,
        )
        cls.rates_backup = (cls.repo / "catalogue" / "rates.json").read_bytes()
        cls.sources_backup = (cls.repo / "catalogue" / "sources.json").read_bytes()
        cls.golden_backup = (
            cls.repo / "test" / "fixtures" / "news" / "editorial-golden.json"
        ).read_bytes()

    def setUp(self):
        self._restore(self.repo / "catalogue" / "rates.json", self.rates_backup)
        self._restore(self.repo / "catalogue" / "sources.json", self.sources_backup)
        self._restore(
            self.repo / "test" / "fixtures" / "news" / "editorial-golden.json",
            self.golden_backup,
        )
        for relative in (
            "PROVIDER-COVERAGE.md",
            "pricing-drift.md",
            "pricing-drift.json",
            "desktop/plugin.js",
        ):
            path = self.repo / relative
            if path.is_symlink() or path.exists():
                path.unlink()
        plugin_dir = self.repo / "desktop"
        if plugin_dir.exists():
            shutil.rmtree(plugin_dir)

    @staticmethod
    def _restore(path: Path, payload: bytes) -> None:
        if path.is_symlink() or path.exists():
            path.unlink()
        path.write_bytes(payload)

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["HERMES_HOME"] = str(self.outside / "hermes-home")
        env["HERMES_MODELS_DEV_CACHE"] = str(self.outside / "missing-models-cache.json")
        return env

    def _sentinel(self, name: str) -> Path:
        path = self.outside / name
        path.write_text(KEEP, encoding="utf-8")
        return path

    def _plant(self, relative: str, link_text: str) -> Path:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.exists():
            path.unlink()
        path.symlink_to(link_text)
        return path

    def _run(self, script: str, args: list[str] | None = None, *,
             swaps: dict[Path, Path] | None = None,
             secret: Path | None = None) -> subprocess.CompletedProcess[str]:
        report = self.base / f"watch-{script.replace('/', '-')}.txt"
        if report.exists():
            report.unlink()
        watcher = self.base / "watch_open.py"
        watcher.write_text(WATCHER, encoding="utf-8")
        mode = "swap" if swaps else "watch"
        encoded = "\n".join(f"{output}\t{target}" for output, target in (swaps or {}).items())
        command = [
            sys.executable,
            str(watcher),
            mode,
            str(secret or self.outside / "unused-sentinel"),
            str(self.repo),
            str(self.outside),
            str(self.repo / script),
            encoded,
            *(args or []),
        ]
        env = self._env()
        env["SYMLINK_WATCH_REPORT"] = str(report)
        completed = subprocess.run(
            command,
            cwd=self.repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        completed.created = report.read_text(encoding="utf-8").splitlines() if report.exists() else []  # type: ignore[attr-defined]
        self.assertTrue(report.exists(), completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)
        if swaps:
            self.assertEqual(set(completed.created), {str(path) for path in swaps}, completed.stderr)
            self.assertNotEqual(completed.returncode, 0)
            for path in swaps:
                self.assertTrue(path.is_symlink())
        return completed

    def _assert_refused(self, completed: subprocess.CompletedProcess[str], link: Path,
                        link_text: str, target: Path | None, expected=KEEP) -> None:
        self.assertNotEqual(
            completed.returncode, 0,
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
        )
        self.assertTrue(link.is_symlink(), f"{link} is no longer a symlink")
        self.assertEqual(link_target(os.readlink(link)),
                         link_target(link_text))
        self.assertEqual(getattr(completed, "created", []), [])
        if target is None:
            return
        if target.exists():
            self.assertEqual(target.read_text(encoding="utf-8"), expected)
        else:
            self.fail(f"{target} was created through the symlink")

    def test_provider_coverage_refuses_symlink_to_existing_file(self):
        target = self._sentinel("startup.sh")
        link_text = os.path.relpath(target, self.repo)
        link = self._plant("PROVIDER-COVERAGE.md", link_text)
        completed = self._run("scripts/provider-coverage.py")
        self._assert_refused(completed, link, link_text, target)
        self.assertNotIn("Provider pricing coverage", target.read_text(encoding="utf-8"))

    def test_provider_coverage_refuses_absolute_symlink(self):
        target = self._sentinel("absolute.sh")
        link = self._plant("PROVIDER-COVERAGE.md", str(target))
        completed = self._run("scripts/provider-coverage.py")
        self._assert_refused(completed, link, str(target), target)

    def test_provider_coverage_refuses_chained_symlink(self):
        target = self._sentinel("chained.sh")
        hop = self.outside / "hop"
        hop.symlink_to(target)
        link = self._plant("PROVIDER-COVERAGE.md", str(hop))
        completed = self._run("scripts/provider-coverage.py")
        self._assert_refused(completed, link, str(hop), target)

    def test_provider_coverage_does_not_create_missing_symlink_target(self):
        target = self.outside / "missing.sh"
        if target.exists():
            target.unlink()
        link_text = str(target)
        link = self._plant("PROVIDER-COVERAGE.md", link_text)
        completed = self._run("scripts/provider-coverage.py")
        self.assertNotEqual(completed.returncode, 0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(link_target(os.readlink(link)),
                         link_target(link_text))
        self.assertFalse(target.exists(), "write created the symlink target")
        self.assertEqual(getattr(completed, "created", []), [])

    def test_provider_coverage_catalogue_text_does_not_reach_symlink_target(self):
        target = self._sentinel("catalogue.sh")
        rates = self.repo / "catalogue" / "rates.json"
        rates.write_text(json.dumps({
            "version": "attacker",
            "generated_at": PAYLOAD,
            "providers": {
                "demo": {"models": {"m": {"cost": {"input": 1, "output": 2}}}},
            },
        }), encoding="utf-8")
        link_text = str(target)
        link = self._plant("PROVIDER-COVERAGE.md", link_text)
        completed = self._run("scripts/provider-coverage.py")
        self._assert_refused(completed, link, link_text, target)
        self.assertNotIn("printf", target.read_text(encoding="utf-8"))

    def test_provider_coverage_writes_regular_file(self):
        completed = self._run("scripts/provider-coverage.py")
        self.assertEqual(
            completed.returncode, 0,
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
        )
        output = self.repo / "PROVIDER-COVERAGE.md"
        self.assertTrue(output.is_file())
        self.assertFalse(output.is_symlink())
        self.assertIn("# Provider pricing coverage", output.read_text(encoding="utf-8"))

    def test_provider_coverage_replaces_regular_file(self):
        output = self.repo / "PROVIDER-COVERAGE.md"
        output.write_text("previous\n", encoding="utf-8")
        completed = self._run("scripts/provider-coverage.py")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(output.is_symlink())
        self.assertIn("# Provider pricing coverage", output.read_text(encoding="utf-8"))

    def test_provider_coverage_swap_before_write_does_not_follow_symlink(self):
        target = self._sentinel("swapped.sh")
        output = self.repo / "PROVIDER-COVERAGE.md"
        output.write_text("regular\n", encoding="utf-8")
        completed = self._run(
            "scripts/provider-coverage.py",
            swaps={output: target},
        )
        self.assertEqual(target.read_text(encoding="utf-8"), KEEP, completed.stderr)
        self.assertFalse(target.is_symlink())

    def _assert_swaps_do_not_follow(self, completed: subprocess.CompletedProcess[str],
                                    swaps: dict[Path, Path]) -> None:
        for target in swaps.values():
            self.assertEqual(
                target.read_text(encoding="utf-8"), KEEP,
                f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
            )
            self.assertFalse(target.is_symlink())

    def test_pricing_drift_refuses_symlinks_at_both_outputs(self):
        markdown = self._sentinel("drift.md")
        document = self._sentinel("drift.json")
        catalogue = self.outside / "drift-catalogue.json"
        catalogue.write_text(json.dumps({
            "providers": {"openai": {"models": {"m": {"cost": {"input": 1, "output": 2}}}}},
        }), encoding="utf-8")
        md_link = self._plant("pricing-drift.md", str(markdown))
        json_link = self._plant("pricing-drift.json", str(document))
        completed = self._run("scripts/pricing-drift.py", [
            "--cache", str(catalogue),
            "--bundled", str(catalogue),
        ])
        self._assert_refused(completed, md_link, str(markdown), markdown)
        self._assert_refused(completed, json_link, str(document), document)

    def test_pricing_drift_swap_before_write_does_not_follow_symlink(self):
        markdown = self._sentinel("drift-swap.md")
        document = self._sentinel("drift-swap.json")
        catalogue = self.outside / "drift-swap-catalogue.json"
        catalogue.write_text(json.dumps({
            "providers": {"openai": {"models": {"m": {"cost": {"input": 1, "output": 2}}}}},
        }), encoding="utf-8")
        md_path = self.repo / "pricing-drift.md"
        json_path = self.repo / "pricing-drift.json"
        md_path.write_text("regular\n", encoding="utf-8")
        json_path.write_text("{}\n", encoding="utf-8")
        swaps = {md_path: markdown, json_path: document}
        completed = self._run("scripts/pricing-drift.py", [
            "--cache", str(catalogue),
            "--bundled", str(catalogue),
        ], swaps=swaps)
        self._assert_swaps_do_not_follow(completed, swaps)

    def test_news_editorial_golden_refuses_output_symlink(self):
        target = self._sentinel("editorial.json")
        relative = "test/fixtures/news/editorial-golden.json"
        link = self._plant(relative, str(target))
        completed = self._run("scripts/news-editorial-golden.py")
        self._assert_refused(completed, link, str(target), target)

    def test_news_editorial_golden_swap_before_write_does_not_follow_symlink(self):
        target = self._sentinel("editorial-swap.json")
        output = self.repo / "test" / "fixtures" / "news" / "editorial-golden.json"
        swaps = {output: target}
        completed = self._run("scripts/news-editorial-golden.py", swaps=swaps)
        self._assert_swaps_do_not_follow(completed, swaps)

    def test_register_sources_refuses_output_symlink(self):
        target = self._sentinel("sources.json")
        link = self._plant("catalogue/sources.json", str(target))
        completed = self._run("scripts/register-sources.py", ["--write"])
        self._assert_refused(completed, link, str(target), target)

    def test_register_sources_swap_before_write_does_not_follow_symlink(self):
        target = self._sentinel("sources-swap.json")
        output = self.repo / "catalogue" / "sources.json"
        swaps = {output: target}
        completed = self._run("scripts/register-sources.py", ["--write"], swaps=swaps)
        self._assert_swaps_do_not_follow(completed, swaps)

    def test_relative_chain_and_dangling_outputs(self):
        cache = self.outside / "models.json"
        cache.write_text("{}", encoding="utf-8")
        for script, args, name in (
            ("gen-catalogue", ["--input", str(cache)], "catalogue/rates.json"),
            ("register-sources", ["--write"], "catalogue/sources.json"),
            ("news-editorial-golden", [], "test/fixtures/news/editorial-golden.json"),
        ):
            for dangling in (False, True):
                with self.subTest(script=script, dangling=dangling):
                    target = self.outside / (script + str(dangling))
                    if not dangling:
                        target.write_text(KEEP, encoding="utf-8")
                    chain = target.with_suffix(".link")
                    chain.symlink_to(target)
                    relative = os.path.relpath(chain, (self.repo / name).parent)
                    link = self._plant(name, relative)
                    result = self._run("scripts/" + script + ".py", args)
                    self._assert_refused(result, link, relative, None if dangling else target)
                    if dangling:
                        self.assertFalse(target.exists())

    def test_gen_catalogue_refuses_output_symlink(self):
        target = self._sentinel("rates.json")
        cache = self.outside / "models.json"
        cache.write_text(json.dumps({
            "data": {"openai": {"models": {"m": {"cost": {"input": 1, "output": 2}}}}},
        }), encoding="utf-8")
        link = self._plant("catalogue/rates.json", str(target))
        completed = self._run("scripts/gen-catalogue.py", ["--input", str(cache)])
        self._assert_refused(completed, link, str(target), target)

    def test_gen_catalogue_swap_before_write_does_not_follow_symlink(self):
        target = self._sentinel("rates-swap.json")
        cache = self.outside / "models-swap.json"
        cache.write_text(json.dumps({
            "data": {"openai": {"models": {"m": {"cost": {"input": 1, "output": 2}}}}},
        }), encoding="utf-8")
        output = self.repo / "catalogue" / "rates.json"
        swaps = {output: target}
        completed = self._run("scripts/gen-catalogue.py", ["--input", str(cache)], swaps=swaps)
        self._assert_swaps_do_not_follow(completed, swaps)

    def test_gen_rates_refuses_symlink_when_target_has_rate_marker(self):
        target = self._sentinel("plugin.js")
        target.write_text(
            "const FALLBACK_RATES = /* @generated */ {\"openai\":{}}\n",
            encoding="utf-8",
        )
        catalogue = self.outside / "gen-rates.json"
        catalogue.write_text(json.dumps({
            "openai": {"models": {"m": {"cost": {"input": 1, "output": 2}}}},
        }), encoding="utf-8")
        expected = target.read_text(encoding="utf-8")
        link = self._plant("desktop/plugin.js", str(target))
        completed = self._run("scripts/gen-rates.py", ["--catalogue", str(catalogue)])
        self._assert_refused(completed, link, str(target), target, expected)
        self.assertIn("FALLBACK_RATES", target.read_text(encoding="utf-8"))
        self.assertNotIn('"m"', target.read_text(encoding="utf-8"))

    def test_gen_rates_swap_before_write_does_not_follow_symlink(self):
        target = self._sentinel("plugin-swap.js")
        output = self.repo / "desktop" / "plugin.js"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            "const FALLBACK_RATES = /* @generated */ {\"openai\":{}}\n",
            encoding="utf-8",
        )
        catalogue = self.outside / "gen-rates-swap.json"
        catalogue.write_text(json.dumps({
            "openai": {"models": {"m": {"cost": {"input": 1, "output": 2}}}},
        }), encoding="utf-8")
        swaps = {output: target}
        completed = self._run(
            "scripts/gen-rates.py",
            ["--catalogue", str(catalogue)],
            swaps=swaps,
        )
        self._assert_swaps_do_not_follow(completed, swaps)


if __name__ == "__main__":
    unittest.main()
