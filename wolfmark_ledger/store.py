"""Plugin-owned per-call usage store.

The collector writes one row per provider attempt into
``<hermes home>/plugin-data/spendsense/usage.db`` using Hermes'
supported ``plugin_db`` helper (WAL, profile-scoped, survives plugin updates).
The dashboard opens the same file read-only.

Only accounting metadata is stored: identifiers, route/model, token buckets,
outcome and timestamps. No prompts, responses, credentials or request bodies.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

try:
    from .atomic_file import atomic_writer
    from .db import LedgerUnavailable, default_db_path
except ImportError:  # isolated capability probe loads store as top-level
    from atomic_file import atomic_writer  # type: ignore
    from db import LedgerUnavailable, default_db_path  # type: ignore

log = logging.getLogger(__name__)

PLUGIN_NAME = "spendsense"
#: Pre-unification namespace. Retained only so erase_ledger can also erase
#: the legacy copy a migrated install still holds; nothing reads it.
LEGACY_PLUGIN_NAME = "spend-sense"
DB_FILENAME = "usage.db"
RETENTION_DAYS = 180
PRUNE_EVERY = 500
ERASE_CONFIRMATION = "ERASE_CAPTURED_USAGE"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    event_id            TEXT PRIMARY KEY,
    ts                  REAL NOT NULL,
    started_at          REAL,
    ended_at            REAL,
    session_id          TEXT NOT NULL DEFAULT '',
    task_id             TEXT NOT NULL DEFAULT '',
    turn_id             TEXT NOT NULL DEFAULT '',
    platform            TEXT NOT NULL DEFAULT '',
    model               TEXT NOT NULL DEFAULT '',
    provider            TEXT NOT NULL DEFAULT '',
    api_mode            TEXT NOT NULL DEFAULT '',
    aux_task            TEXT NOT NULL DEFAULT '',
    streaming           INTEGER NOT NULL DEFAULT 0,
    outcome             TEXT NOT NULL,
    api_call_count      INTEGER NOT NULL DEFAULT 0,
    input_tokens        INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens    INTEGER NOT NULL DEFAULT 0,
    prompt_tokens       INTEGER NOT NULL DEFAULT 0,
    total_tokens        INTEGER NOT NULL DEFAULT 0,
    error_type          TEXT NOT NULL DEFAULT '',
    status_code         INTEGER,
    recorded_at         REAL NOT NULL,
    cache_read_reported  INTEGER,
    cache_write_reported INTEGER,
    call_class           TEXT,
    usage_reported       INTEGER
);
CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts);
CREATE INDEX IF NOT EXISTS calls_session ON calls(session_id, ts);
CREATE INDEX IF NOT EXISTS calls_moa_scope
    ON calls(session_id, task_id, turn_id, aux_task, ts, event_id)
    WHERE aux_task IN ('moa_reference', 'moa_aggregator');

CREATE TABLE IF NOT EXISTS baseline (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    captured_at   REAL NOT NULL,
    total_tokens  INTEGER NOT NULL,
    main_tokens   INTEGER NOT NULL,
    aux_tokens    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS auxiliary_call_matches (
    summary_event_id  TEXT PRIMARY KEY NOT NULL,
    physical_event_id TEXT NOT NULL UNIQUE,
    aux_task          TEXT NOT NULL CHECK (aux_task IN ('moa_reference', 'moa_aggregator')),
    matched_at        REAL NOT NULL,
    transferred_funding    TEXT,
    transferred_debit_usd  REAL,
    prior_funding          TEXT,
    prior_debit_usd        REAL
);
"""

# Columns the readers require. The writer and reader ship together, so a
# store missing any canonical column was not produced by this writer and
# must fail clearly: the report builders treat absent keys as zero/blank.
# Extra columns are tolerated (a newer writer's additive change).
_REQUIRED_COLUMNS = {
    "calls": frozenset({
        "event_id", "ts", "started_at", "ended_at", "session_id",
        "task_id", "turn_id", "platform", "model", "provider",
        "api_mode", "aux_task", "streaming", "outcome",
        "api_call_count", "input_tokens", "output_tokens",
        "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
        "prompt_tokens", "total_tokens", "error_type", "status_code",
        "recorded_at",
    }),
    "baseline": frozenset({
        "id", "captured_at", "total_tokens", "main_tokens", "aux_tokens",
    }),
}

_WRITE_LOCK = threading.Lock()
_WRITER: Optional[sqlite3.Connection] = None
_WRITER_PATH: Optional[str] = None
_WRITER_GENERATION: Optional[int] = None
_INSERTS_SINCE_PRUNE = 0


class WriteContended(Exception):
    """Another thread holds the store lock; the write was dropped, not queued."""


@contextlib.contextmanager
def _exclusive() -> Iterator[None]:
    """Non-blocking write lock for the hook path.

    Hook callbacks run on API dispatch: waiting for another thread's write
    would stall the request, so contention drops this call instead. The
    collector already treats a failed write as fail-open.
    """
    if not _WRITE_LOCK.acquire(blocking=False):
        log.debug("spendsense: usage write dropped: store lock contended")
        raise WriteContended("store lock contended")
    try:
        yield
    finally:
        _WRITE_LOCK.release()


def _tri_value(value: Any) -> Optional[int]:
    """1/0/NULL for a reported flag. None means "not recorded", never False."""
    if value is None:
        return None
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes"):
            return 1
        if lowered in ("0", "false", "no"):
            return 0
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)) and value in (0, 1):
        return int(value)
    return None


#: Public within the package: the collector and the store share one coercion.
tri_flag = _tri_value


def event_db_path() -> Path:
    """Profile-scoped plugin data path, following Hermes' storage convention."""
    try:
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir(PLUGIN_NAME) / DB_FILENAME
    except Exception:
        # Never fall back to a fixed ~/.hermes path: that would write the launch
        # profile's data into the wrong profile when HERMES_HOME is set.
        try:
            from hermes_constants import get_hermes_home

            base = Path(get_hermes_home())
        except Exception:
            base = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
        return base / "plugin-data" / PLUGIN_NAME / DB_FILENAME


#: Columns added after the first release. ``NULL`` is the only correct value
#: for a row written before the column existed: it means "provenance was not
#: recorded", never "the provider reported zero" or "this was a main-loop call".
_ADDITIVE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("cache_read_reported", "INTEGER"),
    ("cache_write_reported", "INTEGER"),
    ("call_class", "TEXT"),
    ("usage_reported", "INTEGER"),
    ("response_model", "TEXT"),
    ("funding", "TEXT"),
    ("debit_usd", "REAL"),
    ("project_path", "TEXT"),
    ("project_kind", "TEXT"),
)


def _ensure_schema(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        existed = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='calls'").fetchone()
        trigger_existed = conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' "
                                       "AND name='calls_retention_reconciliation'").fetchone()
        statement = ""
        for line in _SCHEMA.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                conn.execute(statement)
                statement = ""
        if statement.strip():
            raise sqlite3.OperationalError("incomplete usage store schema")
        _add_missing_columns(conn)
        match_columns = {row[1] for row in conn.execute(
            'PRAGMA table_info("auxiliary_call_matches")').fetchall()}
        for name, decl in (("transferred_funding", "TEXT"),
                           ("transferred_debit_usd", "REAL"),
                           ("prior_funding", "TEXT"),
                           ("prior_debit_usd", "REAL")):
            if name not in match_columns:
                conn.execute(f'ALTER TABLE auxiliary_call_matches ADD COLUMN "{name}" {decl}')
        conn.execute("CREATE INDEX IF NOT EXISTS calls_class ON calls(session_id, call_class)")
        conn.execute("CREATE TABLE IF NOT EXISTS retention_reconciliation "
                     "(id INTEGER PRIMARY KEY CHECK(id=1), history_complete INTEGER NOT NULL, "
                     "recording_since REAL)")
        retention_columns = {row[1] for row in conn.execute(
            'PRAGMA table_info("retention_reconciliation")').fetchall()}
        if "recording_since" not in retention_columns:
            conn.execute("ALTER TABLE retention_reconciliation ADD COLUMN recording_since REAL")
        conn.execute("INSERT OR IGNORE INTO retention_reconciliation(id, history_complete) VALUES (1, ?)",
                     (0 if existed else 1,))
        conn.execute("UPDATE retention_reconciliation SET recording_since = "
                     "(SELECT MIN(ts) FROM calls) "
                     "WHERE id=1 AND recording_since IS NULL")
        if existed and not trigger_existed:
            conn.execute("UPDATE retention_reconciliation SET history_complete=0 WHERE id=1")
        conn.execute("CREATE TRIGGER IF NOT EXISTS calls_recording_start "
                     "AFTER INSERT ON calls BEGIN "
                     "UPDATE retention_reconciliation SET recording_since = NEW.ts "
                     "WHERE id=1 AND (recording_since IS NULL OR NEW.ts < recording_since); END")
        conn.execute("CREATE TRIGGER IF NOT EXISTS calls_recording_start_update "
                     "AFTER UPDATE OF ts ON calls WHEN OLD.ts IS NOT NEW.ts BEGIN "
                     "UPDATE retention_reconciliation SET recording_since = CASE "
                     "WHEN OLD.ts = recording_since THEN (SELECT MIN(ts) FROM calls) "
                     "ELSE NEW.ts END WHERE id=1 AND "
                     "(OLD.ts = recording_since OR recording_since IS NULL OR NEW.ts < recording_since); END")
        conn.execute("DROP TRIGGER IF EXISTS calls_retention_reconciliation")
        conn.execute("""
            CREATE TRIGGER calls_retention_reconciliation
            AFTER DELETE ON calls
            WHEN (SELECT history_complete FROM retention_reconciliation WHERE id=1) = 1
             AND (NOT EXISTS (SELECT 1 FROM baseline WHERE id=1)
                  OR EXISTS (SELECT 1 FROM baseline WHERE id=1 AND OLD.recorded_at >= captured_at - 2.0))
             AND NOT EXISTS (
                 SELECT 1 FROM auxiliary_call_matches WHERE summary_event_id=OLD.event_id
             )
            BEGIN
                UPDATE retention_reconciliation SET history_complete=0 WHERE id=1;
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS calls_auxiliary_match_cleanup
            AFTER DELETE ON calls
            WHEN EXISTS (
                SELECT 1 FROM auxiliary_call_matches WHERE physical_event_id=OLD.event_id
            )
            BEGIN
                DELETE FROM auxiliary_call_matches WHERE physical_event_id=OLD.event_id;
            END
        """)


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """Idempotent additive migration; never rewrites or backfills a row."""
    have = {row[1] for row in conn.execute('PRAGMA table_info("calls")').fetchall()}
    for name, decl in _ADDITIVE_COLUMNS:
        if name not in have:
            conn.execute(f'ALTER TABLE calls ADD COLUMN "{name}" {decl}')


def _secure_paths(target: Path) -> None:
    """Owner-only permissions for the store, its sidecars and its directory.

    POSIX only; Windows ACLs are out of scope and the call is a no-op there.
    Never raises: a hook-path write must not fail over a chmod. Runs on
    every writer connect (healing stores created 0644) and after every
    record commit (SQLite recreates sidecars with default permissions).
    """
    if os.name == "nt":
        return
    try:
        parent = target.parent
        if parent.is_dir():
            os.chmod(parent, 0o700)
        for candidate in (target, Path(str(target) + "-wal"),
                          Path(str(target) + "-shm"), Path(str(target) + "-journal")):
            if candidate.is_file():
                os.chmod(candidate, 0o600)
    except OSError:
        log.debug("spendsense: could not restrict usage store permissions")


def _generation_path(target: Path) -> Path:
    return target.parent / (target.name + ".generation")


def _read_generation(target: Path) -> int:
    try:
        return int(_generation_path(target).read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def _write_generation(target: Path, generation: int) -> None:
    with atomic_writer(_generation_path(target)) as handle:
        handle.write(str(generation))


def connect_writer(path: Optional[Path | str] = None) -> sqlite3.Connection:
    """Shared writer connection. Caller must hold ``_WRITE_LOCK`` for writes.

    Cross-process safe against erasure: every acquisition compares the
    store generation marker, and a mismatch drops the cached handle (which
    may point at an unlinked inode) and reopens, so no row is ever
    written where it cannot be read back.
    """
    global _WRITER, _WRITER_PATH, _WRITER_GENERATION
    target = Path(path) if path else event_db_path()
    key = str(target)
    generation = _read_generation(target)
    if _WRITER is not None and _WRITER_PATH == key and _WRITER_GENERATION == generation:
        return _WRITER

    if _WRITER is not None:
        try:
            _WRITER.close()
        except Exception:
            pass
        _WRITER = None
        _WRITER_PATH = None
        _WRITER_GENERATION = None

    conn: Optional[sqlite3.Connection] = None
    if path is None:
        try:
            from plugins.plugin_storage import plugin_db

            conn = plugin_db(PLUGIN_NAME, DB_FILENAME)
        except Exception:
            conn = None
    if conn is None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt" and not target.exists():
            # Pre-create owner-only so the file never exists 0644, even
            # briefly; SQLite then opens the existing file as-is.
            try:
                fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass  # another process won the race; open below
            else:
                os.close(fd)
        # Fail fast (no busy wait): this connection serves hook callbacks on
        # API dispatch, where stalling for another process's lock is worse
        # than dropping one accounting row. The collector is fail-open.
        conn = sqlite3.connect(target, timeout=0, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except Exception:
            conn.close()
            raise
    else:
        # The storage helper may have created the file with default
        # permissions; tighten before any schema or data lands in it.
        _secure_paths(target)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=0")
        _ensure_schema(conn)
        _secure_paths(target)
    except Exception:
        conn.close()
        raise
    _WRITER, _WRITER_PATH, _WRITER_GENERATION = conn, key, generation
    return conn


def connect_reader(path: Optional[Path | str] = None) -> Optional[sqlite3.Connection]:
    """Read-only connection, or None when the collector has never run.

    A missing file is a valid empty state. An existing file that cannot be
    opened or lacks the required tables or columns raises
    LedgerUnavailable: callers must report unavailable data, never silent
    zeros. Nothing is created, migrated or repaired here.
    """
    target = Path(path) if path else event_db_path()
    try:
        target.stat()
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        return None
    except OSError as exc:
        # stat() raises where exists() merely returns False: a missing
        # file is empty, but an inaccessible one is an unreadable store.
        raise LedgerUnavailable(f"could not access usage database: {exc}") from exc
    try:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as exc:
        raise LedgerUnavailable(f"could not open usage database read-only: {exc}") from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        present = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('calls', 'baseline')"
        ).fetchall()}
    except sqlite3.Error as exc:
        conn.close()
        raise LedgerUnavailable(f"could not read usage database: {exc}") from exc
    missing = {"calls", "baseline"} - present
    if missing:
        conn.close()
        raise LedgerUnavailable(
            "usage database is missing required tables: "
            + ", ".join(sorted(missing))
        )
    try:
        for table in ("calls", "baseline"):
            have = {row[1] for row in
                    conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
            absent = _REQUIRED_COLUMNS[table] - have
            if absent:
                conn.close()
                raise LedgerUnavailable(
                    f"usage database {table} table is missing required columns: "
                    + ", ".join(sorted(absent))
                )
    except LedgerUnavailable:
        raise
    except sqlite3.Error as exc:
        conn.close()
        raise LedgerUnavailable(f"could not read usage database: {exc}") from exc
    return conn


def capture_baseline(conn: sqlite3.Connection, state_db_path: Optional[Path | str] = None) -> Optional[dict[str, Any]]:
    """Record the cumulative state.db token total once, for later reconciliation."""
    row = conn.execute("SELECT * FROM baseline WHERE id=1").fetchone()
    if row is not None:
        return dict(row)

    state_path = Path(state_db_path) if state_db_path else default_db_path()
    if not state_path.exists():
        return None
    try:
        state = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True, timeout=5)
        try:
            total, main, aux = state.execute(
                """
                SELECT COALESCE(SUM(input_tokens+output_tokens+cache_read_tokens+cache_write_tokens), 0),
                       COALESCE(SUM(CASE WHEN task='' THEN
                           input_tokens+output_tokens+cache_read_tokens+cache_write_tokens ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN task!='' THEN
                           input_tokens+output_tokens+cache_read_tokens+cache_write_tokens ELSE 0 END), 0)
                  FROM session_model_usage
                """
            ).fetchone()
        finally:
            state.close()
    except sqlite3.Error:
        return None

    conn.execute(
        "INSERT OR IGNORE INTO baseline(id, captured_at, total_tokens, main_tokens, aux_tokens) "
        "VALUES (1, ?, ?, ?, ?)",
        (time.time(), int(total or 0), int(main or 0), int(aux or 0)),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM baseline WHERE id=1").fetchone()
    return dict(row) if row else None


def bootstrap(state_db_path: Optional[Path | str] = None, path: Optional[Path | str] = None) -> None:
    """Create the schema and capture the baseline. Safe to call repeatedly."""
    with _WRITE_LOCK:
        conn = connect_writer(path)
        capture_baseline(conn, state_db_path)


def _retention_cutoff(now: float) -> float:
    return now - RETENTION_DAYS * 86_400


def _oldest_predates_retention(conn: sqlite3.Connection, now: float) -> bool:
    try:
        oldest = conn.execute("SELECT MIN(ts) FROM calls").fetchone()[0]
    except sqlite3.Error:
        return False
    return oldest is not None and float(oldest) < _retention_cutoff(now)


def _prune_locked(conn: sqlite3.Connection, now: Optional[float] = None) -> int:
    cutoff = _retention_cutoff(now if now is not None else time.time())
    cur = conn.execute("DELETE FROM calls WHERE ts < ?", (cutoff,))
    conn.commit()
    return int(cur.rowcount or 0)


def prune(conn: sqlite3.Connection, *, now: Optional[float] = None) -> int:
    with _WRITE_LOCK:
        return _prune_locked(conn, now)


def prune_existing(
    path: Optional[Path | str] = None,
    *,
    now: Optional[float] = None,
    batch_size: int = 1_000,
    max_seconds: float = 3.0,
) -> int:
    target = Path(path) if path is not None else event_db_path()
    try:
        if target.is_symlink():
            raise OSError("cannot safely prune a symbolic-link usage store")
        if not target.is_file():
            return 0
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise LedgerUnavailable(f"could not access usage database: {exc}") from exc

    try:
        budget = float(max_seconds)
    except (TypeError, ValueError):
        raise ValueError("max_seconds must be a finite positive number") from None
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError("max_seconds must be a finite positive number")
    budget = min(budget, 10.0)
    try:
        limit = min(max(1, int(batch_size)), 1_000)
    except (TypeError, ValueError):
        raise ValueError("batch_size must be a positive integer") from None

    generation = _read_generation(target)
    try:
        initial_stat = target.stat()
    except FileNotFoundError:
        return 0
    uri = target.resolve().as_uri() + "?mode=rw"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0)
    except sqlite3.Error as exc:
        if not target.exists():
            return 0
        raise LedgerUnavailable("could not open usage database for retention maintenance") from exc

    deleted = 0
    cutoff = _retention_cutoff(now if now is not None else time.time())
    deadline = time.monotonic() + budget
    try:
        tables = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='calls'"
        ).fetchone()
        if tables is None:
            return 0
        columns = {row[1] for row in conn.execute('PRAGMA table_info("calls")').fetchall()}
        if not {"event_id", "ts"}.issubset(columns):
            return 0

        while time.monotonic() < deadline:
            if not _WRITE_LOCK.acquire(blocking=False):
                break
            try:
                try:
                    current_stat = target.stat()
                except FileNotFoundError:
                    break
                if ((current_stat.st_dev, current_stat.st_ino) !=
                        (initial_stat.st_dev, initial_stat.st_ino) or
                        _read_generation(target) != generation):
                    break
                conn.execute("BEGIN IMMEDIATE")
                result = conn.execute(
                    "DELETE FROM calls WHERE event_id IN ("
                    "SELECT event_id FROM calls WHERE ts < ? ORDER BY ts LIMIT ?)",
                    (cutoff, limit),
                )
                batch_deleted = int(result.rowcount or 0)
                conn.commit()
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    conn.rollback()
                message = str(exc).lower()
                if "locked" in message or "busy" in message:
                    break
                raise
            finally:
                _WRITE_LOCK.release()
            if batch_deleted == 0:
                break
            deleted += batch_deleted
            if batch_deleted < limit:
                break
    finally:
        conn.close()

    if deleted and target.exists():
        _secure_paths(target)
    return deleted


class EraseBusy(Exception):
    """The store is busy; the caller should ask the user to retry."""


def erase_ledger(path: Optional[Path | str] = None) -> dict[str, Any]:
    """Delete the captured usage ledger and its baseline (F122).

    Removes usage.db plus WAL/SHM/journal sidecars, so neither rows nor WAL
    residue survive, then bumps the store generation marker. Any other
    process holding the old file open reopens on its next write instead of
    recording into an unlinked inode. The next write recreates a fresh
    store and recaptures the baseline from that moment on; reconciliation
    restarts there. Idempotent: a missing store erases to an empty success,
    and a busy store raises EraseBusy (loudly retried, never silently
    partial). Never touches Hermes state, credentials or any other profile
    data.

    A migrated install may still hold the pre-unification copy under
    ``plugin-data/spend-sense/``; erasing usage erases that copy too (its
    rows count towards ``calls_deleted``), so a later rollback cannot
    resurrect history the user deliberately erased.
    """
    global _WRITER, _WRITER_PATH, _WRITER_GENERATION, _INSERTS_SINCE_PRUNE
    target = Path(path) if path else event_db_path()

    def _files_for(db_path: Path) -> list[Path]:
        return [db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm"),
                Path(str(db_path) + "-journal")]

    legacy_target = None
    if target.parent.name == PLUGIN_NAME:
        candidate = target.parent.parent / LEGACY_PLUGIN_NAME / DB_FILENAME
        if candidate != target:
            legacy_target = candidate
    targets = [target] + ([legacy_target] if legacy_target is not None else [])
    for db_path in targets:
        if db_path.is_symlink():
            raise OSError("cannot safely erase a symbolic-link usage store")

    def _count_rows(db_path: Path) -> int:
        try:
            conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        except sqlite3.Error:
            return 0
        try:
            return int(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] or 0)
        except sqlite3.Error:
            return 0
        finally:
            conn.close()

    calls_deleted = 0
    for db_path in targets:
        try:
            present = any(p.is_file() for p in _files_for(db_path))
        except OSError:
            present = False
        if present:
            calls_deleted += _count_rows(db_path)
    # Brief bounded wait for in-flight hook writes; never hang the request.
    acquired = False
    for _ in range(20):
        if _WRITE_LOCK.acquire(blocking=False):
            acquired = True
            break
        time.sleep(0.05)
    if not acquired:
        raise EraseBusy("usage store is busy; retry the erasure")
    try:
        if _WRITER is not None and _WRITER_PATH == str(target):
            try:
                _WRITER.close()
            except Exception:
                pass
            _WRITER = None
            _WRITER_PATH = None
            _WRITER_GENERATION = None
        removed: list[str] = []

        def _remove_all(db_path: Path) -> None:
            for victim in _files_for(db_path):
                try:
                    victim.unlink()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise EraseBusy(f"could not remove {victim.name}: {exc}") from exc
                removed.append(victim.name if db_path == target
                               else f"{LEGACY_PLUGIN_NAME}/{victim.name}")

        # Current store first, its generation bumped immediately after its
        # files are gone (and even when nothing was removed: a process could
        # still hold an unlinked handle from an earlier erase whose marker
        # write failed). Other processes sharing the cached writer reopen on
        # the generation mismatch instead of writing into the unlinked
        # inode — including when erasing the legacy copy below then fails.
        # An OSError from the marker write propagates (→ erase_uncertain):
        # claiming success while other processes cannot see the erasure
        # would be a lie.
        _remove_all(target)
        _write_generation(target, _read_generation(target) + 1)
        if legacy_target is not None:
            _remove_all(legacy_target)
            if legacy_target.parent.is_dir():
                _write_generation(legacy_target, _read_generation(legacy_target) + 1)
        _INSERTS_SINCE_PRUNE = 0
    finally:
        _WRITE_LOCK.release()
    return {"calls_deleted": calls_deleted, "removed": removed}


def _merge_billing(previous, incoming):
    """A zero or included callback alone cannot reverse a recorded charge."""
    debit = incoming.get("debit_usd")
    funding = incoming.get("funding")
    if (previous["debit_usd"] or 0) > 0 and not debit:
        debit = previous["debit_usd"]
        if funding == "included":
            funding = None
    return {"funding": funding if funding is not None else previous["funding"],
            "debit_usd": debit if debit is not None else previous["debit_usd"]}


def _match_billing(physical, relation, incoming, *, physical_update=False):
    # Keep each side independently reversible, even when one reports zero.
    transferred, prior = {}, {}
    for field in ("funding", "debit_usd"):
        value = relation[f"transferred_{field}"] if relation is not None else None
        transferred[field] = value
        prior[field] = relation[f"prior_{field}"] if value is not None else physical[field]
    if physical_update:
        prior = _merge_billing(prior, incoming)
    else:
        transferred = _merge_billing(transferred, incoming)
    return transferred, prior, _merge_billing(prior, transferred)


def _late_billing(conn, record):
    """Update evidence independently of any upgrade to the usage counters."""
    row = conn.execute("""
        SELECT p.funding, p.debit_usd, m.summary_event_id,
               m.transferred_funding, m.transferred_debit_usd,
               m.prior_funding, m.prior_debit_usd
          FROM calls p LEFT JOIN auxiliary_call_matches m ON m.physical_event_id=p.event_id
         WHERE p.event_id=?1 AND p.session_id=?2
           AND (p.task_id=?3 OR p.task_id='' OR ?3='')
           AND (p.turn_id=?4 OR p.turn_id='' OR ?4='')
    """, (record["event_id"], record.get("session_id", ""), record.get("task_id", ""),
          record.get("turn_id", ""))).fetchone()
    if row is None:
        return
    if row["summary_event_id"] is not None:
        _, prior, merged = _match_billing(row, row, record, physical_update=True)
        conn.execute("UPDATE auxiliary_call_matches SET prior_funding=?, prior_debit_usd=? "
                     "WHERE summary_event_id=?",
                     (prior["funding"], prior["debit_usd"], row["summary_event_id"]))
    else:
        merged = _merge_billing(row, record)
    # Retain newly learned scope so a later conflicting callback cannot
    # reuse the same empty fields. Never replace an established identity.
    conn.execute("""UPDATE calls SET funding=?, debit_usd=?,
                    task_id=CASE WHEN task_id='' THEN ? ELSE task_id END,
                    turn_id=CASE WHEN turn_id='' THEN ? ELSE turn_id END
                    WHERE event_id=?""",
                 (merged["funding"], merged["debit_usd"], record.get("task_id") or "",
                  record.get("turn_id") or "", record["event_id"]))


def record(record: dict[str, Any], path: Optional[Path | str] = None,
           state_db_path: Optional[Path | str] = None) -> bool:
    """Insert one call. Duplicates can enrich billing evidence or upgrade a usage gap.

    Raises :class:`WriteContended` instead of waiting when another thread
    holds the lock, and the writer takes no SQLite busy wait either, so hook
    callbacks never stall API dispatch.
    """
    global _INSERTS_SINCE_PRUNE
    with _exclusive():
        conn = connect_writer(path)
        if conn.execute("SELECT 1 FROM baseline WHERE id=1").fetchone() is None:
            capture_baseline(conn, state_db_path)
        if not record.get("aux_task"):
            matched = conn.execute(
                """
                SELECT m.physical_event_id, p.cache_read_reported, p.cache_write_reported,
                       p.input_tokens, p.output_tokens, p.cache_read_tokens,
                       p.cache_write_tokens, p.reasoning_tokens, p.prompt_tokens, p.total_tokens,
                       m.transferred_funding, m.transferred_debit_usd,
                       m.prior_funding, m.prior_debit_usd, p.funding, p.debit_usd
                  FROM auxiliary_call_matches AS m
                  JOIN calls AS p ON p.event_id=m.physical_event_id
                 WHERE m.summary_event_id=? AND p.session_id=? AND p.task_id=? AND p.turn_id=?
                   AND m.aux_task=p.aux_task AND p.outcome='ok'
                """,
                (
                    str(record.get("event_id") or ""), str(record.get("session_id") or ""),
                    str(record.get("task_id") or ""), str(record.get("turn_id") or ""),
                ),
            ).fetchone()
            if matched is not None:
                missing = record.get("outcome") == "missing_usage"
                if not missing and (record.get("outcome") != "ok"
                                    or int(record.get("total_tokens") or 0) <= 0):
                    conn.commit()
                    _secure_paths(Path(path) if path else event_db_path())
                    return False
                match_usage = tuple(
                    max(0, int(record.get(field) or 0)) for field in _MATCH_USAGE_FIELDS
                )
                saved_usage = tuple(int(matched[field] or 0) for field in _MATCH_USAGE_FIELDS)
                if not missing and saved_usage != match_usage:
                    # Reopening undoes the billing transfer the match made:
                    # restore the physical row's prior values for the fields
                    # it transferred (never nulling independently recorded
                    # evidence), and hand the transferred values to the
                    # corrected summary when it carries none, so the debit
                    # stays on exactly one row.
                    summary, restored, _ = _match_billing(matched, matched, record)
                    record = {**record, **summary}
                    conn.execute(
                        "UPDATE calls SET funding=?, debit_usd=? WHERE event_id=?",
                        (restored["funding"], restored["debit_usd"],
                         matched["physical_event_id"]),
                    )
                    conn.execute(
                        "DELETE FROM auxiliary_call_matches "
                        "WHERE summary_event_id=? AND physical_event_id=?",
                        (str(record.get("event_id") or ""), matched["physical_event_id"]),
                    )
                    matched = None
            if matched is not None:
                merged_flags: dict[str, int | None] = {}
                for field in ("cache_read_reported", "cache_write_reported"):
                    known_values = {
                        int(value) for value in (
                            matched[field], _tri_value(record.get(field)),
                        ) if value is not None
                    }
                    merged_flags[field] = next(iter(known_values)) if len(known_values) == 1 else None
                # A repeated callback can also carry late billing evidence
                # (the collector reaches this branch when its auxiliary
                # lookup failed): merge it into the physical row and refresh
                # the match's transfer metadata, keeping the priors from
                # before the first transfer so a reopen stays correct.
                transferred_values, prior_values, merged = _match_billing(matched, matched, record)
                conn.execute(
                    "UPDATE calls SET cache_read_reported=?, cache_write_reported=?, "
                    "funding=COALESCE(?, funding), debit_usd=COALESCE(?, debit_usd) "
                    "WHERE event_id=?",
                    (
                        merged_flags["cache_read_reported"], merged_flags["cache_write_reported"],
                        merged["funding"], merged["debit_usd"],
                        matched["physical_event_id"],
                    ),
                )
                conn.execute(
                    "UPDATE auxiliary_call_matches SET transferred_funding=?, "
                    "transferred_debit_usd=?, prior_funding=?, prior_debit_usd=? "
                    "WHERE summary_event_id=? AND physical_event_id=?",
                    (
                        transferred_values["funding"], transferred_values["debit_usd"],
                        prior_values["funding"], prior_values["debit_usd"],
                        str(record.get("event_id") or ""), matched["physical_event_id"],
                    ),
                )
                conn.commit()
                _secure_paths(Path(path) if path else event_db_path())
                return False
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO calls (
                event_id, ts, started_at, ended_at, session_id, task_id, turn_id,
                platform, model, provider, response_model, api_mode, aux_task, streaming, outcome,
                api_call_count, input_tokens, output_tokens, cache_read_tokens,
                cache_write_tokens, reasoning_tokens, prompt_tokens, total_tokens,
                error_type, status_code, recorded_at,
                cache_read_reported, cache_write_reported, call_class, usage_reported,
                project_path, project_kind, funding, debit_usd
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                record["event_id"], record["ts"], record.get("started_at"),
                record.get("ended_at"), record.get("session_id", ""),
                record.get("task_id", ""), record.get("turn_id", ""),
                record.get("platform", ""), record.get("model", ""),
                record.get("provider", ""), record.get("response_model"),
                record.get("api_mode", ""),
                record.get("aux_task", ""), int(bool(record.get("streaming"))),
                record.get("outcome", "ok"), int(record.get("api_call_count") or 0),
                int(record.get("input_tokens") or 0), int(record.get("output_tokens") or 0),
                int(record.get("cache_read_tokens") or 0), int(record.get("cache_write_tokens") or 0),
                int(record.get("reasoning_tokens") or 0), int(record.get("prompt_tokens") or 0),
                int(record.get("total_tokens") or 0), record.get("error_type", ""),
                record.get("status_code"), record.get("recorded_at", time.time()),
                _tri_value(record.get("cache_read_reported")),
                _tri_value(record.get("cache_write_reported")),
                record.get("call_class"), _tri_value(record.get("usage_reported")),
                record.get("project_path"), record.get("project_kind"),
                record.get("funding"), record.get("debit_usd"),
            ),
        )
        inserted = cur.rowcount > 0
        if not inserted and record.get("outcome") == "ok" and int(record.get("total_tokens") or 0) > 0:
            # A duplicate callback may carry the final usage after an earlier
            # missing-usage/error attempt with the same request id. F131: the
            # overwrite is lossless for accounting because Hermes error hooks
            # carry no usage (verified against the installed dispatcher), so
            # the replaced row held zero tokens. If Hermes ever reports
            # partial usage on errors, revisit: error tokens would need
            # adding, not replacing. Billing evidence is merged below.
            conn.execute(
                """
                UPDATE calls SET
                    ts=?, started_at=?, ended_at=?, session_id=?, task_id=?, turn_id=?,
                    platform=?, model=?, provider=?, response_model=?, api_mode=?, aux_task=?, streaming=?,
                    outcome=?, api_call_count=?,
                    input_tokens=?, output_tokens=?, cache_read_tokens=?,
                    cache_write_tokens=?, reasoning_tokens=?, prompt_tokens=?,
                    total_tokens=?, error_type='', status_code=NULL, recorded_at=?,
                    cache_read_reported=?, cache_write_reported=?, call_class=?, usage_reported=?,
                    project_path=COALESCE(project_path, ?), project_kind=COALESCE(project_kind, ?)
                 WHERE event_id=? AND outcome!='ok'
                """,
                (
                    record["ts"], record.get("started_at"), record.get("ended_at"),
                    record.get("session_id", ""), record.get("task_id", ""),
                    record.get("turn_id", ""), record.get("platform", ""),
                    record.get("model", ""), record.get("provider", ""),
                    record.get("response_model"),
                    record.get("api_mode", ""), record.get("aux_task", ""),
                    int(bool(record.get("streaming"))),
                    record.get("outcome", "ok"), int(record.get("api_call_count") or 0),
                    int(record.get("input_tokens") or 0), int(record.get("output_tokens") or 0),
                    int(record.get("cache_read_tokens") or 0), int(record.get("cache_write_tokens") or 0),
                    int(record.get("reasoning_tokens") or 0), int(record.get("prompt_tokens") or 0),
                    int(record.get("total_tokens") or 0), record.get("recorded_at", time.time()),
                    _tri_value(record.get("cache_read_reported")),
                    _tri_value(record.get("cache_write_reported")),
                    record.get("call_class"), _tri_value(record.get("usage_reported")),
                    record.get("project_path"), record.get("project_kind"),
                    record["event_id"],
                ),
            )
        elif not inserted and record.get("outcome") != "ok":
            conn.execute(
                """
                UPDATE calls SET
                    ts=?, started_at=?, ended_at=?, session_id=?, task_id=?, turn_id=?,
                    platform=?, model=?, provider=?, response_model=?, api_mode=?, aux_task=?, streaming=?,
                    outcome=?, api_call_count=?, error_type=?, status_code=?, recorded_at=?, call_class=?,
                    project_path=COALESCE(project_path, ?), project_kind=COALESCE(project_kind, ?)
                 WHERE event_id=? AND outcome!='ok' AND api_call_count<?
                """,
                (
                    record["ts"], record.get("started_at"), record.get("ended_at"),
                    record.get("session_id", ""), record.get("task_id", ""),
                    record.get("turn_id", ""), record.get("platform", ""),
                    record.get("model", ""), record.get("provider", ""),
                    record.get("response_model"), record.get("api_mode", ""),
                    record.get("aux_task", ""), int(bool(record.get("streaming"))),
                    record.get("outcome", "error"), int(record.get("api_call_count") or 0),
                    record.get("error_type", ""), record.get("status_code"),
                    record.get("recorded_at", time.time()), record.get("call_class"),
                    record.get("project_path"), record.get("project_kind"), record["event_id"],
                    int(record.get("api_call_count") or 0),
                ),
            )

        # Upgrade the scope first, then merge against the accepted identity
        # in this same transaction. Successful rows retain their scope guard.
        if not inserted and (record.get("funding") is not None or record.get("debit_usd") is not None):
            _late_billing(conn, record)
        conn.commit()

        _INSERTS_SINCE_PRUNE += 1
        if _INSERTS_SINCE_PRUNE >= PRUNE_EVERY:
            _INSERTS_SINCE_PRUNE = 0
            _prune_locked(conn)
        elif _oldest_predates_retention(conn, time.time()):
            # Retention is time-based, not insert-count-based: a single new
            # call prunes rows past RETENTION_DAYS — no 500-insert wait.
            _prune_locked(conn)
        _secure_paths(Path(path) if path else event_db_path())
        return inserted


_MATCH_USAGE_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens", "prompt_tokens", "total_tokens",
)
_MATCH_TASKS = frozenset({"moa_reference", "moa_aggregator"})


def reconcile_auxiliary_match(
    physical_event_id: str,
    summary: dict[str, Any],
    aux_task: str,
    path: Path | str | None = None,
) -> bool:
    """Atomically deduplicate one scoped summary against delivered usage."""
    summary_id = str(summary.get("event_id") or "")
    physical_id = str(physical_event_id or "")
    scope = tuple(str(summary.get(key) or "") for key in ("session_id", "task_id", "turn_id"))
    if (not summary_id or not physical_id or not all(scope) or aux_task not in _MATCH_TASKS
            or summary.get("outcome") != "ok"):
        return False
    try:
        usage = tuple(max(0, int(summary.get(key) or 0)) for key in _MATCH_USAGE_FIELDS)
    except (TypeError, ValueError):
        return False
    if usage[-1] <= 0:
        return False

    plain_exact = " AND ".join(f"{field}=?" for field in _MATCH_USAGE_FIELDS)
    with _exclusive():
        conn = connect_writer(path)
        conn.execute("BEGIN IMMEDIATE")
        try:
            physical = conn.execute(
                f"""
                SELECT cache_read_reported, cache_write_reported, funding, debit_usd
                  FROM calls
                 WHERE event_id=? AND session_id=? AND task_id=? AND turn_id=?
                   AND aux_task=? AND outcome='ok' AND ({plain_exact})
                """,
                (physical_id, *scope, aux_task, *usage),
            ).fetchone()
            if physical is None:
                conn.rollback()
                return False

            saved = conn.execute(
                """
                SELECT session_id, task_id, turn_id, model, provider, aux_task, outcome,
                       input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                       reasoning_tokens, prompt_tokens, total_tokens,
                       cache_read_reported, cache_write_reported, funding, debit_usd
                  FROM calls WHERE event_id=?
                """,
                (summary_id,),
            ).fetchone()
            if saved is not None:
                saved_usage = tuple(int(saved[field] or 0) for field in _MATCH_USAGE_FIELDS)
                saved_zero = not any(saved_usage)
                valid_saved = (
                    (saved["session_id"], saved["task_id"], saved["turn_id"])
                    == scope
                    and saved["model"] == str(summary.get("model") or "")
                    and saved["provider"] == str(summary.get("provider") or "")
                    and saved["aux_task"] == ""
                    and (
                        (saved["outcome"] == "ok" and (saved_zero or saved_usage == usage))
                        or (saved["outcome"] in {"error", "missing_usage"} and saved_zero)
                    )
                )
                if not valid_saved:
                    conn.rollback()
                    return False

            # Combine summary callbacks before transferring their evidence
            # to the physical call and removing the saved summary.
            billing_values = _merge_billing(saved, summary) if saved is not None else summary

            known_values: dict[str, int | None] = {}
            for field in ("cache_read_reported", "cache_write_reported"):
                values = {
                    int(value) for value in (
                        physical[field], _tri_value(summary.get(field)),
                        saved[field] if saved is not None else None,
                    ) if value is not None
                }
                known_values[field] = next(iter(values)) if len(values) == 1 else None

            relation = conn.execute(
                "SELECT physical_event_id, aux_task, transferred_funding, "
                "transferred_debit_usd, prior_funding, prior_debit_usd "
                "FROM auxiliary_call_matches WHERE summary_event_id=?",
                (summary_id,),
            ).fetchone()
            if relation is not None and (
                    relation["physical_event_id"] != physical_id
                    or relation["aux_task"] != aux_task):
                conn.rollback()
                return False
            transferred_values, prior_values, billing_values = _match_billing(
                physical, relation, billing_values)
            if relation is None:
                # OR IGNORE: another summary may already own this physical
                # call (physical_event_id is unique); the ownership check
                # below then returns False instead of raising here.
                conn.execute(
                    """
                    INSERT OR IGNORE INTO auxiliary_call_matches (
                        summary_event_id, physical_event_id, aux_task, matched_at,
                        transferred_funding, transferred_debit_usd,
                        prior_funding, prior_debit_usd
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (summary_id, physical_id, aux_task, time.time(),
                     transferred_values["funding"], transferred_values["debit_usd"],
                     prior_values["funding"], prior_values["debit_usd"]),
                )
            else:
                conn.execute(
                    """
                    UPDATE auxiliary_call_matches
                       SET transferred_funding=?, transferred_debit_usd=?,
                           prior_funding=?, prior_debit_usd=?
                     WHERE summary_event_id=?
                    """,
                    (transferred_values["funding"], transferred_values["debit_usd"],
                     prior_values["funding"], prior_values["debit_usd"], summary_id),
                )
            relation = conn.execute(
                "SELECT summary_event_id, aux_task FROM auxiliary_call_matches "
                "WHERE physical_event_id=?",
                (physical_id,),
            ).fetchone()
            if relation is None or relation["summary_event_id"] != summary_id or relation["aux_task"] != aux_task:
                conn.rollback()
                return False

            updated = conn.execute(
                f"""
                UPDATE calls SET cache_read_reported=?, cache_write_reported=?,
                    funding=COALESCE(?, funding), debit_usd=COALESCE(?, debit_usd)
                 WHERE event_id=? AND session_id=? AND task_id=? AND turn_id=?
                   AND aux_task=? AND outcome='ok' AND ({plain_exact})
                """,
                (
                    known_values["cache_read_reported"], known_values["cache_write_reported"],
                    billing_values["funding"], billing_values["debit_usd"],
                    physical_id, *scope, aux_task, *usage,
                ),
            )
            if updated.rowcount != 1:
                conn.rollback()
                return False

            if saved is not None:
                removed = conn.execute(
                    """
                    DELETE FROM calls
                     WHERE event_id=? AND session_id=? AND task_id=? AND turn_id=?
                       AND model=? AND provider=? AND aux_task=?
                    """,
                    (summary_id, *scope, str(summary.get("model") or ""),
                     str(summary.get("provider") or ""), ""),
                )
                if removed.rowcount != 1:
                    conn.rollback()
                    return False

            conn.commit()
            _secure_paths(Path(path) if path else event_db_path())
            return True
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise


def query_calls(
    conn: sqlite3.Connection,
    *,
    since: float,
    until: float,
    now: Optional[float] = None,
    accounts: Optional[list] = None,
) -> list[dict[str, Any]]:
    retained_since = max(float(since), _retention_cutoff(time.time() if now is None else float(now)))
    if retained_since >= until:
        return []
    try:
        rows = conn.execute(
            "SELECT * FROM calls WHERE ts >= ? AND ts < ? ORDER BY ts ASC",
            (retained_since, until),
        ).fetchall()
    except sqlite3.Error as exc:
        raise LedgerUnavailable(f"could not query usage calls: {exc}") from exc
    calls = [dict(row) for row in rows]
    if calls and __package__:
        from .gateway import annotate
        annotate(conn, calls, retained_since, _retention_cutoff(time.time() if now is None else now),
                 accounts=accounts)
    return calls


def recording_info(conn: Optional[sqlite3.Connection], *, now: Optional[float] = None) -> dict[str, Any]:
    if conn is None:
        return {"calls": 0, "since": None, "retained_since": None,
                "last": None, "baseline_at": None}
    cutoff = _retention_cutoff(time.time() if now is None else float(now))
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS calls, MIN(ts) AS since, MAX(ts) AS last FROM calls WHERE ts >= ?",
            (cutoff,),
        ).fetchone()
        first_seen = conn.execute("SELECT MIN(ts) FROM calls").fetchone()[0]
        base = conn.execute("SELECT captured_at FROM baseline WHERE id=1").fetchone()
        try:
            original = conn.execute(
                "SELECT recording_since FROM retention_reconciliation WHERE id=1").fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc) and "no such column" not in str(exc):
                raise
            original = None
    except sqlite3.Error as exc:
        raise LedgerUnavailable(f"could not read usage recording state: {exc}") from exc
    first_seen = original["recording_since"] if original and original["recording_since"] is not None \
        else first_seen
    baseline_at = base["captured_at"] if base else None
    recording_start = float(first_seen) if first_seen is not None else None
    if baseline_at is not None:
        recording_start = (min(recording_start, float(baseline_at))
                           if recording_start is not None else float(baseline_at))
    retained_since = max(recording_start, cutoff) if recording_start is not None else None
    return {
        "calls": int(row["calls"] or 0),
        "since": first_seen,
        "retained_since": retained_since,
        "last": row["last"],
        "baseline_at": baseline_at,
    }


def reconciliation(conn: Optional[sqlite3.Connection],
                   state_db_path: Optional[Path | str] = None,
                   *, now: Optional[float] = None) -> dict[str, Any]:
    """Compare state.db's growth since baseline with captured call tokens.

    This is a diagnostic only. Period costs come from call rows; the baseline
    is never added to them.
    """
    if conn is None:
        return _empty_reconciliation()
    owns_snapshot = not conn.in_transaction
    if owns_snapshot:
        try:
            conn.execute("BEGIN")
        except sqlite3.Error as exc:
            raise LedgerUnavailable("could not start usage reconciliation snapshot") from exc
    try:
        return _reconciliation_snapshot(conn, state_db_path, now=now)
    finally:
        if owns_snapshot and conn.in_transaction:
            conn.rollback()


def _empty_reconciliation() -> dict[str, Any]:
    return {
        "status": "no_baseline",
        "baseline_at": None,
        "baseline_tokens": None,
        "current_tokens": None,
        "delta_tokens": None,
        "captured_tokens": None,
        "gap_tokens": None,
        "captured_ratio": None,
        "captured_calls": None,
    }


def _reconciliation_snapshot(conn: sqlite3.Connection,
                             state_db_path: Optional[Path | str],
                             *, now: Optional[float] = None) -> dict[str, Any]:
    empty = _empty_reconciliation()
    try:
        base = conn.execute("SELECT * FROM baseline WHERE id=1").fetchone()
    except sqlite3.Error as exc:
        raise LedgerUnavailable(f"could not read usage baseline: {exc}") from exc
    if base is None:
        return empty

    state_path = Path(state_db_path) if state_db_path else default_db_path()
    if not state_path.exists():
        return {**empty, "status": "state_db_unavailable",
                "baseline_at": base["captured_at"], "baseline_tokens": int(base["total_tokens"])}
    try:
        state = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True, timeout=5)
        try:
            current = state.execute(
                "SELECT COALESCE(SUM(input_tokens+output_tokens+cache_read_tokens+cache_write_tokens), 0) "
                "FROM session_model_usage"
            ).fetchone()[0]
        finally:
            state.close()
    except sqlite3.Error:
        return {**empty, "status": "state_db_unavailable",
                "baseline_at": base["captured_at"], "baseline_tokens": int(base["total_tokens"])}

    moment = time.time() if now is None else float(now)
    cutoff = _retention_cutoff(moment)
    try:
        captured_row = conn.execute(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens "
            "FROM calls WHERE recorded_at >= ? AND ts >= ?",
            # The first callback can be recorded a moment before the baseline
            # insert completes; a 2s tolerance keeps that first call in the count.
            (base["captured_at"] - 2.0, cutoff),
        ).fetchone()
    except sqlite3.Error as exc:
        raise LedgerUnavailable(f"could not read captured usage: {exc}") from exc
    delta = int(current or 0) - int(base["total_tokens"] or 0)
    captured = int(captured_row["tokens"] or 0)
    gap = delta - captured
    try:
        evidence = conn.execute("SELECT history_complete FROM retention_reconciliation WHERE id=1").fetchone()
        trigger = conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' "
                               "AND name='calls_retention_reconciliation'").fetchone()
        history_complete = bool(evidence and evidence[0] == 1 and trigger)
        expired_captured = conn.execute(
            "SELECT 1 FROM calls WHERE ts < ? AND recorded_at >= ? LIMIT 1",
            (cutoff, base["captured_at"] - 2.0),
        ).fetchone()
        if expired_captured:
            history_complete = False
    except sqlite3.OperationalError as exc:
        if "no such table: retention_reconciliation" not in str(exc):
            raise LedgerUnavailable(f"could not read retention evidence: {exc}") from exc
        history_complete = False
    status = ("retention_limited" if not history_complete else
              "ok" if gap == 0 else "gap" if gap > 0 else "overcount")
    return {
        "status": status,
        "baseline_at": base["captured_at"],
        "baseline_tokens": int(base["total_tokens"]),
        "current_tokens": int(current or 0),
        "delta_tokens": delta if history_complete else None,
        "captured_tokens": captured,
        "gap_tokens": gap if history_complete else None,
        "captured_ratio": round(captured / delta, 4) if history_complete and delta > 0 else None,
        "captured_calls": int(captured_row["calls"] or 0),
    }
