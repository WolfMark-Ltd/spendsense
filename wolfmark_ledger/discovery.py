"""Provider and account discovery for the membership layer.

Two sources, in this order:

1. **Hermes-native configuration** — the host's secret-free inventory of
   persisted route IDs and slot counts for the active profile.
2. **Hermes-native account usage** — ``hermes usage --provider <slug> --json``,
   the same interface the CLI exposes. A provider without a credential, without
   an endpoint or with a failed fetch exits non-zero; that is a state
   (``unavailable``), not an exception.

Nothing here polls. Every call is made on behalf of an explicit user action, is
cached briefly so a burst of clicks resolves to one subprocess, and degrades to
"slot present, usage unknown" rather than inventing a reading.
"""

from __future__ import annotations

import json
import math
import os
import re
import signal
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from . import membership as mem

#: Provider aliases that resolve to one canonical family. Mirrors how Hermes
#: registers `-chat` / `-claude` wire variants of the same endpoint.
PROVIDER_ALIASES = {
    "commandcode-chat": "commandcode",
    "commandcode-claude": "commandcode-anthropic",
}

#: Connector credentials that are not inference providers.
CONNECTOR_SLOTS = ("photon", "photon_project", "photon_user")

_CACHE: dict[str, tuple[float, Any]] = {}
CACHE_SECONDS = 60.0

#: How long a usage-capability verdict stands without re-verification. The
#: fetcher set only changes with Hermes itself, which restarts the backend;
#: the TTL bounds the skew when it does not.
SUPPORT_CACHE_SECONDS = 6 * 3600.0
_SUPPORT_CACHE: dict[tuple[Path, str], tuple[float, str]] = {}


def hermes_home(home: Optional[Path | str] = None) -> Path:
    if home:
        return Path(home)
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def canonical_provider(name: str) -> str:
    key = str(name or "").strip().lower()
    return PROVIDER_ALIASES.get(key, key)


class CredentialInventoryUnavailable(RuntimeError):
    """Hermes could not provide its profile's credential slot metadata."""


#: ``hermes auth list`` provider headers look like ``openai-codex (2
#: credentials):``. Only headers are ever parsed: entry lines carry labels
#: and ids the plugin must not ingest, so they are ignored entirely.
_CLI_SLOT_HEADER = re.compile(r"^(.+?) \((\d+) credentials\):$")
#: A line that talks about credential counts but is not a strict header
#: (singular "credential", non-numeric or negative count, empty slug)
#: means the format drifted: fail closed rather than certify the rest.
_CLI_SLOT_MALFORMED = re.compile(r"\(\s*[^()\n]{0,60}credential")

#: Brief CLI inventory cache by resolved home: one bounded subprocess per
#: burst of discovery/ranking calls, same TTL as usage snapshots.
_CLI_CACHE: dict[str, tuple[float, Mapping[str, int]]] = {}
CLI_CACHE_SECONDS = 60.0


def _slot_counts_from_cli(home: Optional[Path | str]) -> Mapping[str, int]:
    """Persisted slot counts via ``hermes auth list`` for hosts without the
    metadata API. Runs through the same bounded runner as usage probes
    (byte cap, discarded stderr, timeout, full process-tree cleanup) and
    parses only provider header lines. Anything unexpected — no binary,
    nonzero exit, unparseable non-empty output — raises instead of guessing.
    """
    binary = _hermes_binary()
    if not binary:
        raise CredentialInventoryUnavailable("Hermes account discovery is unavailable")
    target = hermes_home(home)
    try:
        resolved = str(Path(target).resolve())
    except OSError:
        raise CredentialInventoryUnavailable("Hermes account discovery is unavailable") from None
    now = time.time()
    cached = _CLI_CACHE.get(resolved)
    if cached and now - cached[0] < CLI_CACHE_SECONDS:
        return cached[1]
    env = {**os.environ, "HERMES_HOME": str(target), "NO_COLOR": "1"}
    try:
        proc = _run_usage([binary, "auth", "list"], timeout=PROBE_TIMEOUT, env=env)
    except Exception:
        raise CredentialInventoryUnavailable("Hermes account discovery is unavailable") from None
    if proc.returncode != 0:
        raise CredentialInventoryUnavailable("Hermes account discovery is unavailable")
    body = proc.stdout or ""
    counts: dict[str, int] = {}
    for line in body.splitlines():
        match = _CLI_SLOT_HEADER.match(line)
        if not match:
            if _CLI_SLOT_MALFORMED.search(line):
                raise CredentialInventoryUnavailable("Hermes account discovery is unavailable")
            continue
        slug = match.group(1).strip().lower()
        if not slug or any(char.isspace() or ord(char) < 32 for char in slug):
            raise CredentialInventoryUnavailable("Hermes account discovery is unavailable")
        try:
            total = int(match.group(2))
        except ValueError:
            continue
        if total <= 0:
            continue
        if slug in counts:
            # Hermes lists each provider once: a repeated header means a
            # format this build does not understand, not twice the slots.
            raise CredentialInventoryUnavailable("Hermes account discovery is unavailable")
        counts[slug] = total
    if not counts and body.strip():
        # Non-empty output with no parseable headers: either a format this
        # build does not understand, or notices around an empty pool (fresh
        # profile). Both degrade to unknown rather than verified-empty;
        # the API path reports fresh profiles exactly once Hermes ships it.
        raise CredentialInventoryUnavailable("Hermes account discovery is unavailable")
    _CLI_CACHE[resolved] = (now, counts)
    return counts


def _slot_counts(home: Optional[Path | str]) -> Mapping[str, int]:
    if home is not None:
        try:
            same_home = Path(home).resolve() == hermes_home().resolve()
        except OSError:
            same_home = False
        if not same_home:
            # Neither the active-profile API nor a foreign-home CLI read is
            # offered: callers scope multi-profile work explicitly instead.
            raise CredentialInventoryUnavailable("Hermes account discovery is unavailable")
    try:
        from hermes_cli.auth import configured_credential_slot_counts
    except Exception:
        # Old host: fall back to the CLI surface, which carries no secrets.
        return _slot_counts_from_cli(home)
    try:
        return configured_credential_slot_counts()
    except Exception:
        # Even exception text from the host's auth layer may contain private
        # data. Distinguish an unknown inventory from a verified empty one.
        # No CLI fallback here: the API exists, so its failure describes the
        # store rather than the host generation.
        raise CredentialInventoryUnavailable("Hermes account discovery is unavailable") from None


def credential_slots(home: Optional[Path | str] = None) -> dict[str, dict[str, Any]]:
    """Group exact persisted slot counts by family, retaining each route ID."""
    counts = _slot_counts(home)
    if not isinstance(counts, Mapping):
        raise CredentialInventoryUnavailable("Hermes account discovery is unavailable")
    out: dict[str, dict[str, Any]] = {}
    for raw, count in counts.items():
        if not isinstance(raw, str) or type(count) is not int:
            # A malformed entry (including booleans, which are not genuine
            # counts) means the inventory itself is unverified: raising
            # keeps unknown unknown instead of reporting the family absent.
            raise CredentialInventoryUnavailable("Hermes account discovery is unavailable")
        if count <= 0:
            continue
        slug = raw.strip().lower()
        if not slug or slug in CONNECTOR_SLOTS:
            continue
        family = canonical_provider(slug)
        block = out.setdefault(family, {"slots": 0, "route_slugs": []})
        block["slots"] += count
        if slug not in block["route_slugs"]:
            block["route_slugs"].append(slug)
    return out


def _hermes_binary() -> Optional[str]:
    found = shutil.which("hermes")
    if found:
        return found
    candidate = hermes_home() / "hermes-agent" / "hermes"
    return str(candidate) if Path(candidate).exists() else None


#: Per-provider budget for one ``hermes usage`` read. The Desktop transport gives
#: an ``ctx.rest`` call 15 s, so a probe that ran longer would surface as a
#: transport timeout and read like a missing route. Eight seconds leaves room for
#: the rest of the request and is reported as "unavailable", not "missing".
PROBE_TIMEOUT = 8.0

#: Most bytes one ``hermes usage --json`` read may print. Hermes' own document
#: is a few kilobytes; the cap matches the news and plans feeds. Past it the
#: child is stopped and the reading discarded unparsed.
USAGE_MAX_BYTES = 256 * 1024
#: Most JSON values, and the deepest nesting, one reading may carry. A real
#: reading holds a few dozen values two or three levels deep.
USAGE_MAX_VALUES = 4096
USAGE_MAX_DEPTH = 32
#: Longest integer literal a reading may carry; a usage figure is never longer.
USAGE_MAX_INT_DIGITS = 64
OVERSIZE_REASON = "usage output exceeded the size limit"
INVALID_USAGE_REASON = "usage output could not be read safely"


class UsageOutputTooLarge(Exception):
    """``hermes usage`` printed more than :data:`USAGE_MAX_BYTES`."""


class UsageProcessCleanupError(subprocess.SubprocessError):
    pass


class _WindowsProcessJob:
    def __init__(self) -> None:
        import ctypes as c
        from ctypes import wintypes as w

        kernel = c.WinDLL("kernel32", use_last_error=True)

        def api(name: str, result: Any, *args: Any) -> Any:
            function = getattr(kernel, name)
            function.restype = result
            function.argtypes = args
            return function

        self._close = api("CloseHandle", w.BOOL, w.HANDLE)
        self._open_process = api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self._assign = api("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
        self._set_info = api("SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int,
                             c.c_void_p, w.DWORD)
        def checked(result: Any) -> Any:
            if not result:
                raise c.WinError(c.get_last_error())
            return result

        self._checked = checked
        self.handle = self._checked(api("CreateJobObjectW", w.HANDLE, c.c_void_p,
                                        w.LPCWSTR)(None, None))

        class BasicLimits(c.Structure):
            _fields_ = [("process_time", c.c_int64), ("job_time", c.c_int64),
                        ("flags", w.DWORD), ("min_ws", c.c_size_t), ("max_ws", c.c_size_t),
                        ("process_limit", w.DWORD), ("affinity", c.c_size_t),
                        ("priority", w.DWORD), ("scheduling", w.DWORD)]

        class IoCounters(c.Structure):
            _fields_ = [("values", c.c_uint64 * 6)]

        class ExtendedLimits(c.Structure):
            _fields_ = [("basic", BasicLimits), ("io_counters", IoCounters),
                        ("memory", c.c_size_t * 4)]

        limits = ExtendedLimits()
        limits.basic.flags = 0x2000
        try:
            self._checked(self._set_info(self.handle, 9, c.byref(limits), c.sizeof(limits)))
        except Exception:
            self.close()
            raise

    def assign(self, pid: int) -> None:
        process = self._checked(self._open_process(0x101, False, pid))
        try:
            self._checked(self._assign(self.handle, process))
        finally:
            self._close(process)

    def close(self) -> None:
        if self.handle:
            self._close(self.handle)
            self.handle = None


def _run_usage(argv: list[str], *, timeout: float, env: Mapping[str, str]) -> subprocess.CompletedProcess:
    """Run ``hermes usage`` keeping at most ``USAGE_MAX_BYTES`` of its output.

    Stderr is discarded rather than buffered. Raises ``TimeoutExpired`` when
    the read outlasts ``timeout`` and :class:`UsageOutputTooLarge` as soon as
    stdout passes the cap; the child is killed on every exit path.
    """
    deadline = time.monotonic() + timeout
    job = _WindowsProcessJob() if os.name == "nt" else None
    job_assigned = False
    proc: subprocess.Popen | None = None
    chunks: list[bytes] = []
    reader: threading.Thread | None = None
    reader_started = False
    body = b""
    returncode = -1

    try:
        popen_argv = argv
        popen_stdin = subprocess.DEVNULL
        if job is not None:
            popen_argv = [sys.executable, "-I", "-c",
                          "import json, subprocess, sys; "
                          "sys.stdin.buffer.read(1) == b'1' or sys.exit(1); "
                          "raise SystemExit(subprocess.call(json.loads(sys.argv[1]), "
                          "stdin=subprocess.DEVNULL))", json.dumps(argv)]
            popen_stdin = subprocess.PIPE
        proc = subprocess.Popen(popen_argv, stdin=popen_stdin, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=dict(env),
                                start_new_session=(os.name == "posix"))
        if job is not None:
            job.assign(proc.pid)
            job_assigned = True
            assert proc.stdin is not None
            proc.stdin.write(b"1")
            proc.stdin.close()

        def pump() -> None:
            try:
                assert proc is not None and proc.stdout is not None
                chunks.append(proc.stdout.read(USAGE_MAX_BYTES + 1))
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=pump, name="hermes-usage-read", daemon=True)
        reader.start()
        reader_started = True
        reader.join(max(0.0, deadline - time.monotonic()))
        if reader.is_alive():
            raise subprocess.TimeoutExpired(argv, timeout)
        body = chunks[0] if chunks else b""
        if len(body) > USAGE_MAX_BYTES:
            raise UsageOutputTooLarge(f"usage output exceeded {USAGE_MAX_BYTES} bytes")
        try:
            returncode = proc.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as exc:
            raise subprocess.TimeoutExpired(argv, timeout) from exc
    finally:
        cleanup_error: BaseException | None = None
        if proc is not None:
            if job is not None:
                if not job_assigned and proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError as exc:
                        cleanup_error = exc
                job.close()
            elif os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    cleanup_error = exc
                    if proc.poll() is None:
                        try:
                            proc.kill()
                        except OSError:
                            pass
            elif proc.poll() is None:
                try:
                    proc.kill()
                except OSError as exc:
                    cleanup_error = exc

            if proc.poll() is None:
                try:
                    proc.wait(1.0)
                except subprocess.TimeoutExpired as exc:
                    cleanup_error = cleanup_error or exc
                    try:
                        proc.kill()
                        proc.wait(1.0)
                    except (OSError, subprocess.TimeoutExpired) as kill_exc:
                        cleanup_error = cleanup_error or kill_exc

            if reader_started and reader is not None:
                reader.join(1.0)
                if reader.is_alive():
                    cleanup_error = cleanup_error or RuntimeError("stdout reader remained blocked")
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
            if proc.stdout is not None and (reader is None or not reader.is_alive()):
                proc.stdout.close()
        elif job is not None:
            job.close()
        if cleanup_error is not None:
            raise UsageProcessCleanupError("usage subprocess cleanup failed") from cleanup_error
    return subprocess.CompletedProcess(argv, returncode, body.decode("utf-8"), None)


def _bounded_int(literal: str) -> int:
    if len(literal) > USAGE_MAX_INT_DIGITS:
        raise ValueError("integer literal too long")
    return int(literal)


def _parse_reading(body: str) -> Optional[dict[str, Any]]:
    """Parse one usage document; None when it exceeds the reading bounds.

    Raises ValueError (or RecursionError) when the body is not JSON.
    """
    # Counted before parsing: a document of many tiny values stays under the
    # byte cap yet would allocate an object for each one.
    if body.count(",") + body.count("[") + body.count("{") > USAGE_MAX_VALUES:
        return None
    return _bounded_reading(json.loads(body, parse_int=_bounded_int))


def _bounded_reading(snapshot: Any) -> Optional[dict[str, Any]]:
    if not isinstance(snapshot, dict):
        return None

    raw_windows = snapshot.get("windows")
    if raw_windows is None:
        raw_windows = []
    elif not isinstance(raw_windows, list):
        return None
    windows = []
    malformed_windows = False
    for raw in raw_windows[:mem.NATIVE_MAX_WINDOWS]:
        if not isinstance(raw, dict):
            malformed_windows = True
            continue
        invalid = False
        for field in ("label", "detail", "reset_at", "resets_at"):
            value = raw.get(field)
            if value is not None and (not isinstance(value, str) or len(value) > mem.NATIVE_MAX_TEXT):
                invalid = True
        if invalid:
            malformed_windows = True
            continue
        scope = raw.get("scope")
        if scope is not None and (not isinstance(scope, str) or len(scope) > mem.NATIVE_MAX_TEXT):
            raw["scope"] = None
        used = raw.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            if used is not None:
                raw["used_percent"] = None
        else:
            try:
                if not math.isfinite(float(used)):
                    raw["used_percent"] = None
            except (OverflowError, ValueError):
                raw["used_percent"] = None
        if ("reset_at" not in raw or raw.get("reset_at") is None) and "resets_at" in raw:
            raw["reset_at"] = raw.get("resets_at")
        windows.append(raw)
    if malformed_windows and raw_windows and not windows:
        return None
    snapshot["windows"] = windows

    raw_details = snapshot.get("details")
    if raw_details is None:
        raw_details = []
    elif not isinstance(raw_details, list):
        return None
    snapshot["details"] = [item for item in raw_details[:mem.NATIVE_MAX_DETAILS]
                           if isinstance(item, str) and len(item) <= mem.NATIVE_MAX_TEXT]

    for field in ("provider", "source", "title", "plan", "identity", "fetched_at"):
        value = snapshot.get(field)
        if value is not None and (not isinstance(value, str) or len(value) > mem.NATIVE_MAX_TEXT):
            snapshot[field] = None
    reason = snapshot.get("unavailable_reason")
    if reason is not None and not isinstance(reason, str):
        return None
    if isinstance(reason, str) and len(reason) > mem.NATIVE_MAX_TEXT:
        snapshot["unavailable_reason"] = "usage is unavailable"

    seen = 0
    stack: list[tuple[Any, int]] = [(snapshot, 0)]
    while stack:
        value, depth = stack.pop()
        seen += 1
        if seen > USAGE_MAX_VALUES or depth > USAGE_MAX_DEPTH:
            return None
        if isinstance(value, str):
            if len(value) > mem.NATIVE_MAX_TEXT:
                return None
        elif isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str) or len(key) > mem.NATIVE_MAX_TEXT:
                    return None
                stack.append((item, depth + 1))
        elif isinstance(value, list):
            stack.extend((item, depth + 1) for item in value)
    return snapshot


def usage_support(provider: str, home: Optional[Path | str] = None) -> str:
    """Return the profile's capability, or unknown on older hosts.

    The capability API only sees the active profile, so an explicit
    foreign home answers unknown (its probes run fail-open) rather than
    inheriting another profile's unsupported verdict and skipping reads
    that might succeed.
    """
    slug = str(provider or "").strip().lower()
    try:
        same_home = home is None or Path(home).resolve() == hermes_home().resolve()
    except OSError:
        same_home = False
    target = hermes_home() if same_home else hermes_home(home)
    key = (target, slug)
    now = time.time()
    cached = _SUPPORT_CACHE.get(key)
    if cached and now - cached[0] < SUPPORT_CACHE_SECONDS:
        return cached[1]
    if not same_home:
        _SUPPORT_CACHE[key] = (now, "unknown")
        return "unknown"
    try:
        from agent.account_usage import supports_account_usage

        supported = supports_account_usage(slug)
    except Exception:
        supported = None
    verdict = "unknown"
    if isinstance(supported, bool):
        verdict = "supported" if supported else "unsupported"
    _SUPPORT_CACHE[key] = (now, verdict)
    return verdict


def native_snapshot(provider: str, *, home: Optional[Path | str] = None,
                    timeout: float = PROBE_TIMEOUT, cache_seconds: float = CACHE_SECONDS) -> dict[str, Any]:
    """One bounded ``hermes usage`` read for ``provider``.

    Returns ``{"state": "ok"|"unavailable"|"unsupported"|"error", "snapshot",
    "reason"}``. The snapshot is normalised to the shape ``native_usage``
    expects (``resets_at`` → ``reset_at``).
    """
    binary = _hermes_binary()
    if not binary:
        return {"state": "unsupported", "snapshot": None, "reason": "the hermes CLI is not on PATH"}
    family = str(provider or "")
    if not family or len(family) > 128 or any(ord(char) < 32 or char == "\x7f" for char in family):
        # F127: a malformed family (notably an embedded NUL) must fail this
        # probe, never the whole page. Control bytes cannot be a provider.
        return {"state": "error", "snapshot": None, "reason": "invalid provider family"}
    # Keyed by the resolved home as well as the provider: two profiles share a
    # process, and a cache hit across homes reports the wrong account's usage.
    key = f"usage:{hermes_home(home)}:{provider}"
    now = time.time()
    cached = _CACHE.get(key)
    if cached and now - cached[0] < cache_seconds:
        return cached[1]
    if usage_support(provider, home=home) == "unsupported":
        # No subprocess: Hermes has no usage endpoint for this family, so a
        # probe would only burn seconds (and discovery budget) relearning
        # that. The verdict itself re-verifies when its own TTL expires.
        result = {"state": "unsupported", "snapshot": None,
                  "reason": "Hermes has no usage endpoint for this provider"}
        _CACHE[key] = (now, result)
        return result
    env = {**os.environ, "HERMES_HOME": str(hermes_home(home)), "NO_COLOR": "1"}
    try:
        proc = _run_usage([binary, "usage", "--provider", provider, "--json"],
                          timeout=timeout, env=env)
    except UsageOutputTooLarge:
        result = {"state": "error", "snapshot": None, "reason": OVERSIZE_REASON}
        _CACHE[key] = (now, result)
        return result
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        # ValueError is the NUL-byte shape subprocess raises for a bad
        # argument; validation above should have caught it, but a probe
        # must never take down the whole refresh either way.
        result = {"state": "error", "snapshot": None, "reason": f"usage read failed: {type(exc).__name__}"}
        _CACHE[key] = (now, result)
        return result
    body = (proc.stdout or "").strip()
    if proc.returncode != 0 or not body.startswith("{"):
        reason = "no credential configured, no usage endpoint, or the fetch failed"
        result = {"state": "unavailable", "snapshot": None, "reason": reason}
        _CACHE[key] = (now, result)
        return result
    try:
        snapshot = _parse_reading(body)
    except (ValueError, RecursionError):
        result = {"state": "error", "snapshot": None, "reason": "usage output was not JSON"}
        _CACHE[key] = (now, result)
        return result
    if snapshot is None:
        result = {"state": "error", "snapshot": None, "reason": INVALID_USAGE_REASON}
        _CACHE[key] = (now, result)
        return result
    if not isinstance(snapshot.get("provider"), str) or not snapshot["provider"].strip():
        snapshot["provider"] = provider
    for window in snapshot.get("windows") or []:
        if isinstance(window, dict) and "reset_at" not in window and "resets_at" in window:
            window["reset_at"] = window["resets_at"]
    result = {"state": "ok", "snapshot": snapshot, "reason": ""}
    _CACHE[key] = (now, result)
    return result


def _slot_only(family: str, slots: Mapping[str, Any], catalogue: Mapping[str, Any] | None,
               *, now: Optional[float] = None) -> dict[str, Any]:
    """An account we can see but cannot read usage for."""
    plans = mem.plans_for_family(catalogue, family)
    return {
        "id": mem.account_key(family, None),
        "family": family,
        "label": family,
        "route_slugs": list(slots.get("route_slugs") or [family]),
        "credential_present": True,
        "identity": None,
        "identity_source": "provider_default_slot",
        "discovered_at": mem._iso(mem._now(now)),
        "plan_id": None,
        "plan_hint": None,
        "fee_overrides": [],
        "manual_exhaustions": [],
        "advanced": {"model_mapping": {}, "rate_override": {}},
        "catalogue_plans": len(plans),
        "usage_source": "none",
    }


#: Whole-request probe budget. Twelve seconds stays inside the 15 s
#: transport call; `discover` deducts the inventory read first so a slow
#: inventory cannot push slow-but-working probes past the transport limit.
PROBE_BUDGET_SECONDS = 12.0


def probe_providers(providers: Iterable[str], *, home: Optional[Path | str] = None,
                    budget_seconds: float = PROBE_BUDGET_SECONDS) -> dict[str, dict[str, Any]]:
    """Bound the whole Desktop request and retain per-provider partial results.

    The budget gives the (usually two or three) eligible families room for
    slow-but-working reads; unsupported families never consume it at all.
    """
    deadline = time.monotonic() + budget_seconds
    results = {}
    for provider in providers:
        remaining = deadline - time.monotonic()
        if remaining <= 0 and usage_support(provider, home=home) != "unsupported":
            results[provider] = {"state": "unavailable", "snapshot": None,
                                 "reason": "discovery time budget exhausted"}
        else:
            # Unsupported families cost nothing (no subprocess), so they
            # report their true state even after the budget is gone; only
            # families worth probing can exhaust it.
            results[provider] = native_snapshot(provider, home=home,
                                                 timeout=min(PROBE_TIMEOUT, remaining))
    return results


def discover(catalogue: Mapping[str, Any] | None, *, include_native: bool = True,
             home: Optional[Path | str] = None, now: Optional[float] = None,
             providers: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """Build the discovered-account list plus the reasons some accounts are thin.

    ``include_native`` asks Hermes for account usage where Hermes supports it.
    It is off by default at the API boundary: a discovery call is a user action,
    and a caller that only wants the slot inventory should not trigger network
    reads.

    When the host has no credential-slot metadata API, discovery degrades
    instead of failing: no native families are reported (unknown, never
    zero-confirmed), saved accounts still refresh, and per-family usage
    probes keep working wherever the caller already knows the family. The
    payload carries ``native_inventory`` (``"ok"`` or ``"unavailable"``) so
    callers can tell an empty inventory from an unreadable one without
    parsing notes.
    """
    started = time.monotonic()
    try:
        slots = credential_slots(home)
    except CredentialInventoryUnavailable:
        slots = {}
        native_inventory = "unavailable"
    else:
        native_inventory = "ok"
    wanted = {canonical_provider(p) for p in providers} if providers else None
    accounts: list[dict[str, Any]] = []
    notes: list[str] = []
    if native_inventory == "unavailable":
        notes.append("Hermes account discovery is unavailable on this host; "
                     "saved accounts are unaffected.")

    families = [family for family in sorted(slots) if wanted is None or family in wanted]
    probe_budget = max(0.0, PROBE_BUDGET_SECONDS - (time.monotonic() - started))
    probes = probe_providers(families, home=home,
                             budget_seconds=probe_budget) if include_native else {}
    snapshots: dict[str, Any] = {}
    for family in families:
        snapshot = None
        usage_source = "none"
        if include_native:
            probe = probes[family]
            if probe["state"] == "ok" and probe["snapshot"]:
                snapshot = probe["snapshot"]
                usage_source = str(snapshot.get("source") or "usage_api")
                if usage_source not in mem.USAGE_SOURCES:
                    usage_source = "usage_api"
            elif probe["state"] == "unavailable":
                notes.append(f"{family}: Hermes reported no account usage ({probe['reason']}).")
            elif probe["state"] == "error":
                notes.append(f"{family}: account usage could not be read ({probe['reason']}).")
            elif probe["state"] == "unsupported":
                notes.append(f"{family}: {probe['reason']}.")
        if snapshot:
            account = mem.member_from_native(snapshot, label=snapshot.get("title") or family,
                                             route_slugs=slots[family]["route_slugs"], discovered_at=now)
            account["usage_source"] = usage_source
            if slots[family]["slots"] > 1 and not snapshot.get("identity"):
                notes.append(f"{family}: {slots[family]['slots']} credentials are configured but Hermes "
                             "did not say which account this reading came from, so it is kept on the "
                             "default slot and not attributed to a named account.")
        else:
            account = _slot_only(family, slots[family], catalogue, now=now)
        snapshots[family] = snapshot
        account["catalogue_plans"] = len(mem.plans_for_family(catalogue, family))
        accounts.append(account)

    catalogued = {str(p.get("provider_family")) for p in (catalogue or {}).get("plans") or []}
    matched = {mem.PLAN_FAMILY_ALIASES.get(family, family) for family in slots}
    # Unknown inventory is not proof of absence: report no families as
    # credential-less when the host could not be inventoried at all.
    absent = sorted(catalogued - matched) if native_inventory == "ok" else []
    # The probe outcome per family, without the snapshot (already in
    # ``snapshots``): a caller composing account cards needs to say *why* a
    # route has no reading, and re-probing to find out would double the read.
    probe_states = {family: {"state": str(probe.get("state") or ""),
                             "reason": str(probe.get("reason") or "")}
                    for family, probe in probes.items()} if include_native else {}
    return {
        "accounts": accounts,
        "probes": probe_states,
        "slots": {f: {"slots": v["slots"], "route_slugs": v["route_slugs"]} for f, v in slots.items()},
        "catalogued_without_credential": absent,
        "notes": notes,
        "native_probe": bool(include_native),
        "native_inventory": native_inventory,
        "snapshots": snapshots,
    }
