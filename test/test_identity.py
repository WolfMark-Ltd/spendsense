"""WP70/F15: unified `spendsense` identity and safe legacy-data migration.

Pins the backend/installer/Desktop identities to `spendsense` (display
`SpendSense`, route `/spendsense`), proves every backend store resolves
under the new namespace, and rehearses the documented copy migration —
including its refusals — on disposable homes only.
"""

import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_migrate_module():
    path = ROOT / "scripts" / "migrate-identity.py"
    spec = importlib.util.spec_from_file_location("migrate_identity", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_legacy_home(home: Path) -> Path:
    legacy = home / "plugin-data" / "spend-sense"
    legacy.mkdir(parents=True)
    conn = sqlite3.connect(legacy / "usage.db")
    conn.execute("CREATE TABLE calls (event_id TEXT PRIMARY KEY, ts REAL NOT NULL)")
    conn.executemany("INSERT INTO calls VALUES (?, ?)", [(f"ev-{i}", float(i)) for i in range(5)])
    conn.commit()
    conn.close()
    (legacy / "memberships.json").write_text(
        json.dumps({"version": 1, "accounts": [{"id": "acct-fixture", "fee": "12.00"}]}), encoding="utf-8")
    (legacy / "billing-profiles.json").write_text(
        json.dumps({"version": 1, "profiles": [{"id": "rule-1"}]}), encoding="utf-8")
    (legacy / "fx-rates.json").write_text(json.dumps({"rates": {"EUR": {"rate": 0.92}}}), encoding="utf-8")
    return legacy


class DeclaredIdentityTests(unittest.TestCase):
    def test_backend_and_desktop_ids_are_spendsense(self):
        plugin_yaml = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertRegex(plugin_yaml, r"(?m)^name:\s*spendsense\s*$")
        manifest = json.loads((ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "spendsense")
        self.assertEqual(manifest["label"], "SpendSense")
        self.assertEqual(manifest["tab"]["path"], "/spendsense")
        entry = (ROOT / "dashboard" / "entry.js").read_text(encoding="utf-8")
        self.assertIn("registry.register('spendsense'", entry)
        plugin_js = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
        self.assertIn("const ID = 'spendsense'", plugin_js)
        self.assertIn("const LEDGER_ROUTE = '/spendsense'", plugin_js)
        self.assertIn("name: 'SpendSense',", plugin_js)

    def test_legacy_references_are_confined_to_compatibility_code(self):
        # The pre-unification spelling may survive only where migration and
        # compatibility need it: the two legacy constants (and comments) in
        # the Desktop bundle, the migration helper, the test-build needles,
        # the deliberate legacy fixture, migration documentation, and tests.
        allowed = (
            "desktop/plugin.js",
            "wolfmark_ledger/store.py",
            "scripts/migrate-identity.py",
            "scripts/build-test-plugin.py",
            "test/fixtures/legacy_060/membership_store.py",
            "README.md",
            "RELEASING.md",
            "docs/quickstart.md",
            "docs/troubleshooting.md",
            "docs/release-verification.md",
        )
        offenders = []
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "node_modules" in path.parts:
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel in allowed or rel.startswith(("test/test_identity.py", "test/test_test_build.py", "test/identity.test.mjs")):
                continue
            if path.suffix not in ("", ".py", ".js", ".mjs", ".jsx", ".json", ".md", ".yaml", ".yml", ".svg", ".sh"):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if "spend-sense" in text or "Spend Sense" in text:
                offenders.append(rel)
        self.assertEqual(offenders, [], "legacy identity spellings leaked outside compatibility code")
        # The display spelling must be gone everywhere, compatibility included.
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "node_modules" in path.parts:
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel.startswith("test/test_identity.py"):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            self.assertNotIn("Spend Sense", text, f"display name drift in {rel}")

    def test_backend_stores_resolve_under_spendsense(self):
        program = r"""
import os, sqlite3, sys, types
from pathlib import Path
root, home = map(Path, sys.argv[1:])
os.environ['HERMES_HOME'] = str(home)
sys.path.insert(0, str(root))
plugins = types.ModuleType('plugins'); plugins.__path__ = []
ps = types.ModuleType('plugins.plugin_storage')
ps.plugin_data_dir = lambda name: home / 'plugin-data' / name
ps.plugin_db = lambda name, filename: sqlite3.connect(':memory:')
sys.modules['plugins'] = plugins; sys.modules['plugins.plugin_storage'] = ps
from wolfmark_ledger import store, membership_store, billing, news
assert store.PLUGIN_NAME == 'spendsense', store.PLUGIN_NAME
assert store.event_db_path().parent.name == 'spendsense'
assert membership_store.store_path().parent.name == 'spendsense'
assert billing.profiles_path().parent.name == 'spendsense'
assert news.settings_path().parent.name == 'spendsense'
assert news.items_path().parent.name == 'spendsense'
print('ok')
"""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "hermes-home"
            result = subprocess.run(
                [sys.executable, "-c", program, str(ROOT), str(home)],
                capture_output=True, text=True, timeout=120, cwd=ROOT,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ok", result.stdout)


class EraseLegacyTests(unittest.TestCase):
    def test_erase_ledger_also_erases_the_retained_legacy_copy(self):
        program = r"""
import sqlite3, sys
from pathlib import Path
root, home = map(Path, sys.argv[1:])
sys.path.insert(0, str(root))
from wolfmark_ledger import store
current_dir = home / 'plugin-data' / 'spendsense'
legacy_dir = home / 'plugin-data' / 'spend-sense'
for directory, rows in ((current_dir, 2), (legacy_dir, 3)):
    directory.mkdir(parents=True)
    conn = sqlite3.connect(directory / 'usage.db')
    conn.execute("CREATE TABLE calls (event_id TEXT PRIMARY KEY, ts REAL NOT NULL)")
    conn.executemany("INSERT INTO calls VALUES (?, ?)", [(f"ev-{i}", float(i)) for i in range(rows)])
    conn.commit(); conn.close()
    (directory / 'usage.db-wal').write_text('residue')
result = store.erase_ledger(current_dir / 'usage.db')
assert result['calls_deleted'] == 5, result
assert not (current_dir / 'usage.db').exists(), result
assert not (legacy_dir / 'usage.db').exists(), result
assert not (legacy_dir / 'usage.db-wal').exists(), result
assert 'spend-sense/usage.db' in result['removed'], result
print('ok')
"""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "hermes-home"
            result = subprocess.run(
                [sys.executable, "-c", program, str(ROOT), str(home)],
                capture_output=True, text=True, timeout=120, cwd=ROOT,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ok", result.stdout)

    @unittest.skipIf(os.name == "nt", "directory write bits are POSIX-specific")
    def test_failed_legacy_deletion_still_invalidates_current_writer(self):
        # If the retained legacy copy cannot be removed, EraseBusy must not
        # be raised before the current generation bump: other processes
        # holding the cached writer must reopen instead of appending to the
        # unlinked current database.
        program = r"""
import os, sqlite3, sys
from pathlib import Path
root, home = map(Path, sys.argv[1:])
sys.path.insert(0, str(root))
from wolfmark_ledger import store
current_dir = home / 'plugin-data' / 'spendsense'
legacy_dir = home / 'plugin-data' / 'spend-sense'
for directory in (current_dir, legacy_dir):
    directory.mkdir(parents=True)
    conn = sqlite3.connect(directory / 'usage.db')
    conn.execute("CREATE TABLE calls (event_id TEXT PRIMARY KEY, ts REAL NOT NULL)")
    conn.execute("INSERT INTO calls VALUES ('ev-0', 0)")
    conn.commit(); conn.close()
os.chmod(legacy_dir, 0o500)
try:
    store.erase_ledger(current_dir / 'usage.db')
    raise AssertionError('erase unexpectedly succeeded')
except store.EraseBusy:
    pass
finally:
    os.chmod(legacy_dir, 0o700)
assert not (current_dir / 'usage.db').exists()
marker = current_dir / 'usage.db.generation'
assert marker.is_file() and marker.read_text().strip() == '1', marker
assert (legacy_dir / 'usage.db').exists()
print('ok')
"""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "hermes-home"
            result = subprocess.run(
                [sys.executable, "-c", program, str(ROOT), str(home)],
                capture_output=True, text=True, timeout=120, cwd=ROOT,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ok", result.stdout)


class MigrateIdentityTests(unittest.TestCase):
    def setUp(self):
        self.module = _load_migrate_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "hermes-home"
        self.legacy = _seed_legacy_home(self.home)
        self.current = self.home / "plugin-data" / "spendsense"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, apply: bool) -> tuple[int, str]:
        out = io.StringIO()
        code = self.module.migrate(self.home, apply, out)
        return code, out.getvalue()

    def test_dry_run_copies_nothing(self):
        code, output = self._run(apply=False)
        self.assertEqual(code, 0)
        self.assertIn("dry-run", output)
        self.assertFalse(self.current.exists())

    def test_apply_copies_verifies_and_keeps_legacy(self):
        before = {p.name: _sha256(p) for p in self.legacy.iterdir()}
        code, output = self._run(apply=True)
        self.assertEqual(code, 0, output)
        self.assertTrue(self.current.is_dir())
        for name, digest in before.items():
            self.assertEqual(_sha256(self.current / name), digest, name)
            self.assertEqual(_sha256(self.legacy / name), digest, f"legacy mutated: {name}")
        conn = sqlite3.connect(f"file:{self.current / 'usage.db'}?mode=ro", uri=True)
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 5)
        conn.close()
        memberships = json.loads((self.current / "memberships.json").read_text(encoding="utf-8"))
        self.assertEqual(memberships["accounts"][0]["fee"], "12.00")

    def test_second_apply_refuses_and_changes_nothing(self):
        code, _ = self._run(apply=True)
        self.assertEqual(code, 0)
        snapshot = {p.name: _sha256(p) for p in self.current.iterdir()}
        with self.assertRaises(SystemExit):
            self._run(apply=True)
        self.assertEqual({p.name: _sha256(p) for p in self.current.iterdir()}, snapshot)

    def test_nonempty_destination_is_refused_and_preserved(self):
        self.current.mkdir(parents=True)
        sentinel = self.current / "sentinel.txt"
        sentinel.write_text("do not touch", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self._run(apply=True)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "do not touch")
        self.assertFalse((self.current / "usage.db").exists())

    def test_missing_legacy_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "empty-home"
            home.mkdir()
            out = io.StringIO()
            with self.assertRaises(SystemExit):
                self.module.migrate(home, True, out)

    def test_migration_verifies_databases_under_special_character_paths(self):
        # A '#' in --home must not corrupt the SQLite URI used for
        # verification (the copied database is fingerprinted, not skipped).
        # ('?' would exercise the same encoding but is illegal in Windows
        # filenames, so '#' carries the case on every platform.)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "ho#me"
            _seed_legacy_home(home)
            out = io.StringIO()
            self.assertEqual(self.module.migrate(home, True, out), 0, out.getvalue())
            current = home / "plugin-data" / "spendsense"
            conn = sqlite3.connect(current / "usage.db")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 5)
            conn.close()

    @unittest.skipIf(os.name == "nt", "POSIX permission bits do not apply on Windows")
    def test_migrated_directories_and_files_are_owner_only_on_posix(self):
        nested = self.legacy / "sub"
        nested.mkdir()
        (nested / "note.json").write_text('{"fixture": true}', encoding="utf-8")
        self.current.mkdir(parents=True)
        os.chmod(self.current, 0o755)  # pre-existing empty destination is healed too
        # A looser legacy file mode must not survive the copy.
        os.chmod(self.legacy / "memberships.json", 0o644)
        code, _ = self._run(apply=True)
        self.assertEqual(code, 0)
        mode = lambda p: stat.S_IMODE(p.stat().st_mode)  # noqa: E731
        self.assertEqual(mode(self.current), 0o700)
        self.assertEqual(mode(self.current / "sub"), 0o700)
        self.assertEqual(mode(self.current / "usage.db"), 0o600)
        self.assertEqual(mode(self.current / "memberships.json"), 0o600)
        self.assertEqual(mode(self.current / "sub" / "note.json"), 0o600)

    def test_cli_exit_codes(self):
        script = str(ROOT / "scripts" / "migrate-identity.py")
        dry = subprocess.run([sys.executable, script, "--home", str(self.home)],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse(self.current.exists())
        applied = subprocess.run([sys.executable, script, "--home", str(self.home), "--apply"],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        refused = subprocess.run([sys.executable, script, "--home", str(self.home), "--apply"],
                                 capture_output=True, text=True, timeout=60)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("refusing to overwrite", refused.stdout + refused.stderr)


if __name__ == "__main__":
    unittest.main()
