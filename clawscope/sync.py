"""
clawscope/sync.py — Cloud sync daemon for clawscope connect.

Reads local OpenClaw sessions/logs, encrypts with AES-256-GCM (E2E),
and writes it to the local DuckDB store (local-only).
"""

from __future__ import annotations
import json
import os
import random
import sys
import tempfile
import time
import glob
import base64
import secrets
import logging
import platform
import threading
import subprocess
import urllib.request
import urllib.error
import uuid
from pathlib import Path
from datetime import datetime, timezone
from itertools import islice

# Leaf module (typing-only deps) — safe to import at package load, no cycle.
from clawscope import error_signal as _error_signal


def _get_openclaw_dir():
    """Return the OpenClaw config directory, respecting CLAWSCOPE_OPENCLAW_DIR env var."""
    return os.environ.get("CLAWSCOPE_OPENCLAW_DIR", os.path.expanduser("~/.openclaw"))


# ── Single-instance PID lock ──────────────────────────────────────────────────
def _pid_file() -> Path:
    return Path(os.path.expanduser("~/.clawscope/sync.pid"))


def _acquire_pid_lock() -> bool:
    """Atomically claim the PID file. Return False if another instance is
    already running. Uses ``O_CREAT|O_EXCL`` to win the create race when
    two daemons start simultaneously — the previous ``exists()`` then
    ``write_text()`` pattern had a TOCTOU window where both processes
    could pass the check and both write their PIDs.

    Identified by @dumko2001 in #512.
    """
    pid_path = _pid_file()
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_str = str(os.getpid()).encode()
    while True:
        try:
            fd = os.open(str(pid_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, pid_str)
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            try:
                existing_pid = int(pid_path.read_text().strip())
            except (ValueError, OSError):
                try:
                    pid_path.unlink()
                except OSError:
                    return False
                continue
            try:
                os.kill(existing_pid, 0)
                return False
            except ProcessLookupError:
                try:
                    pid_path.unlink()
                except OSError:
                    pass
                continue


def _release_pid_lock() -> None:
    try:
        _pid_file().unlink(missing_ok=True)
    except Exception:
        pass


# ── Graceful shutdown — drain ring buffer on SIGTERM/SIGINT/atexit (#1593) ──
#
# Without this, any events queued in the LocalStore ring buffer but not yet
# flushed by the 2s flusher tick are dropped on `kill -TERM`, launchctl
# bootout, systemctl restart, or any clean shutdown. Bounded data loss of
# ≤ FLUSH_INTERVAL_SECS × event-rate per shutdown — silent and frequent on
# macOS where every install.sh upgrade triggers a launchctl bootout/load.
#
# Three entry points cover the full exit surface:
#   1. SIGTERM   — what launchctl/systemctl/`kill` send by default
#   2. SIGINT    — Ctrl+C in foreground (`clawscope sync --foreground`)
#   3. atexit    — belt-and-suspenders for `sys.exit(0)`, uncaught exceptions,
#                  normal interpreter teardown. atexit is NOT guaranteed to
#                  run on SIGTERM (Python's default SIGTERM handler bypasses
#                  it), which is why we need the explicit signal handler too.
#
# Re-entrancy guard: signal then atexit, or two signals in a row, both
# end up here. The flag ensures we drain exactly once.
#
# Timeout: a hung DuckDB lock (e.g. another process briefly holding the
# writer) must not block shutdown indefinitely. Spawn the flush on a
# background thread, join with a hard 5s budget, then os._exit(0) to
# force-exit if the flush is still in flight. The events stay in the
# ring file-of-record (PR #1608 + DuckDB INSERT OR IGNORE make the next
# start replay idempotent — see `_flush_now_locked` docstring).

_SHUTDOWN_FLUSH_TIMEOUT_SECS = 5.0
_shutdown_flushed = threading.Event()
_shutdown_lock = threading.Lock()

# sb_name → Popen handle for long-lived `openshell logs --tail` processes
_ocsf_tail_procs: dict = {}
_OCSF_TAIL_DRAIN_LIMIT = 200  # max lines drained per sync tick


def _ocsf_tail_shutdown() -> None:
    """Terminate all held openshell sandbox tail processes on daemon exit."""
    for proc in list(_ocsf_tail_procs.values()):
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            pass
    _ocsf_tail_procs.clear()


def _drain_local_store_now() -> tuple[int, float]:
    """Synchronously drain the LocalStore ring → DuckDB. Returns
    (rows_written, elapsed_seconds). Safe to call multiple times — the
    second call is a no-op (the ring is empty after the first commit).

    Pairs with PR #1608's ``_flush_lock`` (issue #1590): ``store.flush()``
    serialises against any concurrent flusher tick, so we never race the
    snapshot-then-pop window."""
    t0 = time.monotonic()
    try:
        from clawscope import local_store as _ls
        store = _ls.get_store(read_only=False)
        rows = store.flush()
    except Exception:
        log.exception("graceful shutdown: local store flush raised")
        return (0, time.monotonic() - t0)
    return (rows, time.monotonic() - t0)


def _graceful_shutdown(reason: str, *, force_exit: bool) -> None:
    """Drain the ring buffer with a hard timeout, then optionally hard-exit.

    ``force_exit=True`` is used by the signal handlers — once we've
    drained (or timed out), we call ``os._exit(0)`` so the interpreter
    tears down without re-running other handlers (atexit already
    skipped, daemon threads die at process exit anyway).

    ``force_exit=False`` is used by the atexit path — the interpreter
    is already exiting; we just need to drain before it tears down.
    """
    # Re-entrancy guard. The first caller wins; subsequent callers
    # (e.g. atexit firing after a signal handler already drained) see
    # the flag set and skip.
    with _shutdown_lock:
        if _shutdown_flushed.is_set():
            if force_exit:
                os._exit(0)
            return
        _shutdown_flushed.set()

    log.info("graceful shutdown: %s — draining local store ring", reason)

    # Run the flush on a background thread so we can enforce a wall-clock
    # timeout. A blocked DuckDB write must not hang launchctl/systemctl
    # for >5s — the orchestrator will SIGKILL us anyway after its own
    # grace period (30s on launchd, 90s default on systemd).
    result: dict[str, object] = {}

    def _runner() -> None:
        try:
            result["rows"], result["elapsed"] = _drain_local_store_now()
        except Exception as e:
            result["error"] = e

    t = threading.Thread(target=_runner, name="clawscope-shutdown-flush", daemon=True)
    t.start()
    t.join(timeout=_SHUTDOWN_FLUSH_TIMEOUT_SECS)

    if t.is_alive():
        log.warning(
            "graceful shutdown: local store flush exceeded %.1fs timeout — "
            "abandoning; events stay in ring for next start to replay "
            "(INSERT OR IGNORE makes it idempotent)",
            _SHUTDOWN_FLUSH_TIMEOUT_SECS,
        )
    elif "error" in result:
        log.warning("graceful shutdown: flush raised: %s", result["error"])
    else:
        rows = result.get("rows", 0)
        elapsed = result.get("elapsed", 0.0)
        log.info(
            "graceful shutdown: flushed %s row(s) in %.3fs", rows, elapsed
        )

    _ocsf_tail_shutdown()

    if force_exit:
        # sys.exit raises SystemExit which other threads can swallow;
        # os._exit terminates the process immediately. atexit has
        # already been bypassed (we set the guard above).
        os._exit(0)


def _signal_handler(signum, frame):  # noqa: ARG001 — signal handler signature
    try:
        import signal as _signal
        name = _signal.Signals(signum).name
    except Exception:
        name = f"signal {signum}"
    _graceful_shutdown(name, force_exit=True)


def _atexit_handler() -> None:
    _graceful_shutdown("atexit", force_exit=False)


def _install_shutdown_handlers() -> None:
    """Wire SIGTERM/SIGINT/atexit → graceful drain. Idempotent.

    Skipped when not running on the main thread (signal.signal() raises
    ValueError off-main) — tests that import sync.py from a worker
    thread get the atexit hook only, which is enough for `sys.exit()`
    paths.
    """
    import atexit
    import signal as _signal
    atexit.register(_atexit_handler)
    try:
        _signal.signal(_signal.SIGTERM, _signal_handler)
        _signal.signal(_signal.SIGINT, _signal_handler)
    except (ValueError, OSError) as e:
        # ValueError: not main thread. OSError: SIGTERM/SIGINT not
        # supported on this platform (some Windows configurations).
        log.warning(
            "graceful shutdown: signal handlers not installed (%s) — "
            "atexit-only fallback (SIGTERM may still drop ring events)",
            e,
        )


def _validate_log_offsets(state: dict, paths: dict) -> None:
    """Validate stored log offsets on startup.

    Prevents silent data gaps caused by log rotation or file truncation:
    after a restart the stored offset may be beyond the current file end, or
    the file may have shrunk and grown back past the offset (so offset < size
    but the bytes there are new content, not what was originally at that
    position).  We reset any offset >= current file size to 0 so the daemon
    re-reads from the start and catches up on missed events.
    """
    offsets = state.get("last_log_offsets", {})
    if not offsets:
        return
    log_dir = paths.get("log_dir", "")
    if not log_dir:
        return
    for fname in list(offsets.keys()):
        fpath = os.path.join(log_dir, fname)
        try:
            size = os.path.getsize(fpath)
            if offsets[fname] > size:
                log.warning(
                    f"Stale log offset for {fname}: stored={offsets[fname]}, "
                    f"file size={size}. Resetting to 0 to catch up on missed events."
                )
                offsets[fname] = 0
        except FileNotFoundError:
            log.warning(f"Log file {fname} gone — removing stale offset entry.")
            del offsets[fname]
        except Exception as e:
            log.warning(f"Could not validate offset for {fname}: {e}")


CONFIG_DIR = Path.home() / ".clawscope"
CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_FILE = CONFIG_DIR / "sync-state.json"
LOG_FILE = CONFIG_DIR / "sync.log"

CONFIG_DIR.mkdir(parents=True, exist_ok=True)
log = logging.getLogger("clawscope-sync")
log.setLevel(logging.INFO)
if not log.handlers:
    _fmt = logging.Formatter("%(asctime)s [clawscope-sync] %(levelname)s %(message)s")
    _sh = logging.StreamHandler(sys.stdout)
    _sh.setFormatter(_fmt)
    log.addHandler(_sh)
    # If stdout is already redirected to LOG_FILE (e.g. launchd), skip the
    # FileHandler to avoid duplicate lines.
    _stdout_is_log = False
    try:
        if hasattr(sys.stdout, "fileno"):
            _stdout_stat = os.fstat(sys.stdout.fileno())
            _log_stat = os.stat(str(LOG_FILE))
            _stdout_is_log = (
                _stdout_stat.st_dev == _log_stat.st_dev
                and _stdout_stat.st_ino == _log_stat.st_ino
            )
    except Exception:
        pass
    if not _stdout_is_log:
        try:
            _fh = logging.FileHandler(str(LOG_FILE), encoding="utf-8")
            _fh.setFormatter(_fmt)
            log.addHandler(_fh)
        except Exception:
            pass
    log.propagate = False

# ── Daemon-error → DuckDB event handler constants (PRD #1133 layer 4) ──
_DAEMON_ERROR_AGENT_ID = "clawscope-daemon"
_DAEMON_ERROR_AGENT_TYPE = "clawscope"
_DAEMON_ERROR_EVENT_TYPE = "daemon.error"
_DAEMON_ERROR_DEDUP_PREFIX_LEN = 80
_DAEMON_ERROR_DEDUP_BUCKET_SEC = 60

# ── Gateway process metric capture (issue #852 follow-up) ──
GATEWAY_METRIC_INTERVAL_SEC = 30
GATEWAY_METRIC_DEDUP_WINDOW_SEC = 300        # 5 min
GATEWAY_METRIC_DEDUP_RSS_TOLERANCE_MB = 5.0  # don't re-write within ±5 MB
GATEWAY_METRIC_DEDUP_CPU_TOLERANCE_PCT = 2.0  # don't re-write within ±2% CPU
_LAST_GATEWAY_METRIC_TS: float | None = None
_LAST_GATEWAY_METRIC: dict | None = None

POLL_INTERVAL = 15  # seconds between sync cycles
STREAM_INTERVAL = 2  # seconds between real-time stream pushes

# Adaptive heartbeat cadence (epic #775 — adaptive sync, PR 2/3).
# When a viewer has the cloud dashboard open, the cloud sets `viewer_active:
# true` on the heartbeat response and we tighten the loop so Telegram /
# tool / brain events appear in the cloud Brain tab in ~3s instead of up to
# 60s. When nobody is watching we drop back to the default 60s cadence to
# keep idle bandwidth + Cloud Run cost flat. Back-compat: a cloud that
# hasn't deployed PR 1 of the epic yet won't return the field, and the
# missing-field branch falls through to SLOW.
HEARTBEAT_INTERVAL_FAST = 3
HEARTBEAT_INTERVAL_SLOW = 60
BATCH_SIZE = (
    200  # events per encrypted POST (was 10; fewer HTTP requests = faster sync)
)
MAX_EVENTS_PER_CYCLE = (
    5000  # cap per sync cycle so initial sync doesn't block the main loop
)
# How many sessions per family runtime (Claude Code / Codex / Cursor / …) to
# ingest — the MOST-RECENT N. Default 50 keeps storage + initial-sync payload
# bounded (a machine with 1000s of historical Claude Code sessions would
# otherwise push a huge one-time ingest). Power users who want deeper history
# can raise it via CLAWSCOPE_FAMILY_SESSION_LIMIT. Floored at 1, never crashes
# on a bad value.
class _DaemonErrorDuckDBHandler(logging.Handler):
    """Logging handler that mirrors ERROR records into DuckDB ``events``.

    One row per (message-prefix, 60-second-bucket) — repeated identical
    errors within the bucket are dropped so a 4×/min NameError doesn't
    flood the table. The cap is enforced in-memory; we don't query
    DuckDB to dedup (would defeat the point).
    """

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        # Map[prefix → last-emitted-bucket]. Single-process daemon, so a
        # plain dict guarded by a Lock is fine. Bounded eviction below
        # keeps memory flat under pathological churn.
        self._last_emit: dict[str, int] = {}
        self._lock = threading.Lock()
        self._dropped = 0
        self._emitted = 0
        self._node_id_cache: str | None = None

    def _node_id(self) -> str:
        if self._node_id_cache:
            return self._node_id_cache
        try:
            cfg = load_config()
            nid = cfg.get("node_id") or _socket.gethostname() or "unknown"
        except Exception:
            nid = _socket.gethostname() or "unknown"
        self._node_id_cache = str(nid)
        return self._node_id_cache

    def _should_emit(self, msg: str, now_ts: float) -> bool:
        """Return True iff this prefix hasn't been emitted in the current
        60-second bucket. Updates the bookkeeping atomically."""
        prefix = (msg or "")[:_DAEMON_ERROR_DEDUP_PREFIX_LEN]
        bucket = int(now_ts // _DAEMON_ERROR_DEDUP_BUCKET_SEC)
        with self._lock:
            last = self._last_emit.get(prefix)
            if last == bucket:
                self._dropped += 1
                return False
            self._last_emit[prefix] = bucket
            # Bounded eviction — keep the table from growing unbounded if
            # a misbehaving caller logs millions of unique error messages.
            if len(self._last_emit) > 1024:
                # Drop entries older than 2 buckets (~120s).
                stale_cutoff = bucket - 2
                for k in [k for k, v in self._last_emit.items() if v < stale_cutoff]:
                    del self._last_emit[k]
            return True

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D401
        try:
            if record.levelno < logging.ERROR:
                return
            try:
                msg = record.getMessage()
            except Exception:
                msg = str(getattr(record, "msg", ""))
            now_ts = time.time()
            if not self._should_emit(msg, now_ts):
                return

            exc_str: str | None = None
            if record.exc_info:
                try:
                    exc_str = logging.Formatter().formatException(record.exc_info)
                except Exception:
                    exc_str = None

            from clawscope import local_store as _ls
            store = _ls.get_store()
            event = {
                "id": _uuid.uuid4().hex,
                "agent_id": _DAEMON_ERROR_AGENT_ID,
                "agent_type": _DAEMON_ERROR_AGENT_TYPE,
                "node_id": self._node_id(),
                "event_type": _DAEMON_ERROR_EVENT_TYPE,
                "ts": datetime.now(timezone.utc).isoformat(),
                "data": {
                    "message": (msg or "")[:1000],
                    "exception": (exc_str or "")[:2000] if exc_str else None,
                    "logger": record.name,
                },
            }
            store.ingest(event)
            self._emitted += 1
        except Exception:
            # Never raise from a logging handler — would break the daemon's
            # own error logging.
            try:
                self._dropped += 1
            except Exception:
                pass


def install_daemon_error_event_handler(logger: logging.Logger | None = None) -> _DaemonErrorDuckDBHandler | None:
    """Attach the DuckDB-mirroring handler to the daemon logger.

    Idempotent: re-running won't add a second handler. Returns the handler
    instance (so tests can introspect ``_emitted`` / ``_dropped``) or None
    when installation fails — the daemon should keep running either way.
    """
    target = logger if logger is not None else log
    for h in target.handlers:
        if isinstance(h, _DaemonErrorDuckDBHandler):
            return h  # type: ignore[return-value]
    try:
        h = _DaemonErrorDuckDBHandler()
        target.addHandler(h)
        return h
    except Exception as e:  # pragma: no cover — defensive
        try:
            log.warning("install_daemon_error_event_handler failed: %s", e)
        except Exception:
            pass
        return None


# ── Encryption (AES-256-GCM) ─────────────────────────────────────────────────


def generate_encryption_key() -> str:
    """Generate a new 256-bit key. Returns base64url string."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(f"No config at {CONFIG_FILE}. Run: clawscope connect")
    data = json.loads(CONFIG_FILE.read_text())
    # Local-only installs (clawscope onboard -> [1] Local only, #3281) write a
    # config with no api_key, but the daemon startup path subscripts
    # config["api_key"] (start_log_streamer + ~12 other call sites). Normalize
    # so a missing key degrades to "" instead of KeyError-crashing the daemon
    # on every boot (which leaves the local store empty). Cloud egress is
    # independently gated by is_cloud_disabled(), so an empty api_key is never
    # used for a real cloud call. node_id is likewise required by the start
    # banner; default it to the hostname to match the daemon's own fallback.
    if isinstance(data, dict):
        data.setdefault("api_key", "")
        if not data.get("node_id"):
            import socket as _sock
            data["node_id"] = _sock.gethostname() or "local"
    return data


def save_config(data: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    content = json.dumps(data, indent=2).encode()
    # Write to a temp file with 0o600 mode first, then atomically replace to
    # avoid a window where the file exists but is world-readable (the race
    # between write_text() and chmod()).
    tmp_fd, tmp_path = tempfile.mkstemp(dir=CONFIG_DIR, prefix=".config.tmp.")
    try:
        os.write(tmp_fd, content)
        os.fchmod(tmp_fd, 0o600)
    finally:
        os.close(tmp_fd)
    os.replace(tmp_path, CONFIG_FILE)


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"last_event_ids": {}, "last_log_offsets": {}, "last_sync": None}


def save_state(state: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ── Initial-sync progress (vivekchand/clawscope#748) ─────────────────────────
# Tracks per-phase progress to ~/.clawscope/sync_progress.json so the local
# dashboard can show a "syncing…" banner on fresh installs instead of empty
# tabs. Written atomically (tmp + rename) because the dashboard reads this
# file on every banner poll.
SYNC_PROGRESS_FILE = CONFIG_DIR / "sync_progress.json"
_sync_progress_started_at: str | None = None
# Flipped True once the initial sync reaches "complete". After that, the
# steady-state main-loop phase calls (sync_crons et al. run every tick) must NOT
# re-open the "syncing…" banner, or it sticks forever on whatever phase ran last
# (typically "crons", which early-returns when there is no cron jobs.json and so
# never records a terminal state). The banner is a fresh-install affordance; a
# daemon restart resets this to False so the initial sync shows again.
_sync_progress_done: bool = False


def _record_sync_progress(
    phase: str, done: int, total: int = 0, status: str = "running"
) -> None:
    global _sync_progress_started_at, _sync_progress_done
    # Suppress steady-state churn: once the first sync completed, only a
    # terminal "complete" is allowed through (idempotent); ignore the per-tick
    # "running" updates that would otherwise re-trigger the banner indefinitely.
    if _sync_progress_done and status != "complete":
        return
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat()
        if _sync_progress_started_at is None:
            _sync_progress_started_at = now
        try:
            cfg = load_config()
            node_id = cfg.get("node_id", "")
        except Exception:
            node_id = ""
        payload = {
            "node_id": node_id,
            "phase": phase,
            "done": int(done),
            "total": int(total),
            "status": status,
            "started_at": _sync_progress_started_at,
            "updated_at": now,
        }
        tmp = SYNC_PROGRESS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        os.replace(tmp, SYNC_PROGRESS_FILE)
        if status == "complete":
            _sync_progress_done = True
    except Exception as e:
        log.debug(f"Could not record sync progress ({phase}): {e}")


def _build_first_run() -> dict:
    """Snapshot key for the activation first-run UX (#1189 P0.1).

    Pure passthrough of ``sync_progress.json`` + the in-process
    ``_sync_progress_done`` flag. The cloud ``cm-cloud-firstrun``
    interceptor derives the 4-state UI from this:

      0  Connecting     no progress file yet
      1  Syncing        progress file exists, ``done`` is false
      2  First value    first session present in the snapshot
      3  Activated      done AND at least one session

    Keeping the state machine client-side avoids coupling the daemon
    to UI semantics — the cloud can adjust state derivation without an
    OSS release.

    Safe to call frequently: just a file read and a couple of in-process
    globals. Never raises (graceful fallbacks per CLAUDE.md).
    """
    out = {
        "done": bool(_sync_progress_done),
        "started_at": _sync_progress_started_at,
        "phase": None,
        "phase_done": 0,
        "phase_total": 0,
        "status": None,
        "updated_at": None,
    }
    try:
        if SYNC_PROGRESS_FILE.exists():
            p = json.loads(SYNC_PROGRESS_FILE.read_text())
            out["phase"] = p.get("phase")
            try:
                out["phase_done"] = int(p.get("done") or 0)
            except (TypeError, ValueError):
                pass
            try:
                out["phase_total"] = int(p.get("total") or 0)
            except (TypeError, ValueError):
                pass
            out["status"] = p.get("status")
            out["updated_at"] = p.get("updated_at")
            if p.get("started_at"):
                out["started_at"] = p["started_at"]
    except Exception as e:
        log.debug(f"_build_first_run: progress read failed: {e}")
    return out


# ── HTTP ──────────────────────────────────────────────────────────────────────


# ── HTTP retry policy (MOAT robustness, 2026-05-19) ──────────────────────────
# All retryable failures (network flap, Cloud Run cold start, PgBouncer
# restart returning 5xx, transient 429) are retried up to 4 times with
# exponential backoff + jitter. Total worst-case wait: ~12s. After that the
# caller's exception handler parks the payload in sync_dlq for the next tick.
#
# Retry budget (seconds, with ~25% jitter):
#   attempt 1 fail -> sleep ~1s
#   attempt 2 fail -> sleep ~2s
#   attempt 3 fail -> sleep ~4s
#   attempt 4 fail -> sleep ~8s
#   attempt 5 fail -> raise (caller parks in DLQ)
#
# Retryable status codes:
#   401 - cloud cold start (auth lookup races deploy)
#   408 - request timeout
#   425 - too early (very rare)
#   429 - rate limit (honors Retry-After header up to 60s cap)
#   500, 502, 503, 504 - cloud transient (PgBouncer restart, cold start)
#
# Non-retryable: 400, 403, 404, 409, 410, 413, 422 (client error, bad payload,
# unknown endpoint). Raising immediately surfaces the bug rather than burning
# the retry budget on a permanently-broken request.
#
# Network errors (URLError, socket.timeout, ConnectionResetError) are always
# retryable; they're indistinguishable from a transient cloud hiccup.

_HTTP_RETRYABLE_CODES = frozenset({401, 408, 425, 429, 500, 502, 503, 504})
_HTTP_MAX_ATTEMPTS = int(os.environ.get("CLAWSCOPE_SYNC_HTTP_MAX_ATTEMPTS", "5"))
_HTTP_BASE_BACKOFF_S = float(os.environ.get("CLAWSCOPE_SYNC_HTTP_BASE_BACKOFF_S", "1.0"))
_HTTP_MAX_BACKOFF_S = float(os.environ.get("CLAWSCOPE_SYNC_HTTP_MAX_BACKOFF_S", "30.0"))
_HTTP_RETRY_AFTER_CAP_S = 60.0


def _compute_backoff(attempt: int, retry_after_hdr: str | None = None) -> float:
    """Exponential backoff with ~25% jitter; honors Retry-After header.

    ``attempt`` is 1-indexed (first failed attempt = 1). Returns the
    number of seconds to sleep before the next retry. Capped at
    ``_HTTP_MAX_BACKOFF_S`` so a server with a 24h Retry-After hint
    doesn't stall the daemon for a day.
    """
    if retry_after_hdr:
        try:
            # RFC 7231 lets Retry-After be either a delta in seconds or an
            # HTTP-date. We only honor the seconds form; daemons should not
            # block waiting for an absolute timestamp.
            ra = float(retry_after_hdr.strip())
            return min(max(0.0, ra), _HTTP_RETRY_AFTER_CAP_S)
        except (ValueError, TypeError):
            pass
    # 2^(attempt-1) * base, jittered by [-25%, +25%].
    base = _HTTP_BASE_BACKOFF_S * (2 ** max(0, attempt - 1))
    jitter = base * 0.25 * (2 * random.random() - 1)
    return max(0.1, min(_HTTP_MAX_BACKOFF_S, base + jitter))


def _post(path: str, payload: dict, api_key: str, timeout: int = 45) -> dict:
    """Local-only build: no cloud ingest endpoint. Always no-op."""
    return {"_cloud_disabled": True, "sync_allowed": True}


def _sync_allowed() -> bool:
    """Local-only build: local ingest is always allowed."""
    return True


def encrypt_payload(data: dict, key_b64: str) -> str:
    """Local-only build: no E2E cloud encryption. Returns an empty blob."""
    return ""


def decrypt_payload(blob: str, key_b64: str) -> dict:
    """Local-only build: no E2E cloud encryption."""
    return {}


def _dlq_enqueue_encryption_failure(**kwargs) -> None:
    """Local-only build: no cloud DLQ. No-op."""
    return None


def _dlq_replay(api_key: str, enc_key: str | None) -> int:
    """Local-only build: no cloud DLQ. No-op."""
    return 0


def get_machine_id() -> str:
    """Generate a stable hardware fingerprint for this machine."""
    import hashlib, platform

    mid = ""
    # macOS: IOPlatformUUID (stable across reboots/reinstalls)
    if platform.system() == "Darwin":
        try:
            import subprocess

            out = subprocess.check_output(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                timeout=5,
                stderr=subprocess.DEVNULL,
            ).decode()
            for line in out.splitlines():
                if "IOPlatformUUID" in line:
                    mid = line.split('"')[-2]
                    break
        except Exception:
            pass
    # Linux: /etc/machine-id
    if not mid:
        # In Docker containers, /etc/machine-id is identical across clones
        # Use cgroup inode as container-specific fallback
        if _is_running_in_container():
            try:
                import stat

                st = os.stat("/proc/1")
                mid = f"container-{st.st_ino}"
            except Exception:
                pass
        if not mid:
            for path in ["/etc/machine-id", "/var/lib/dbus/machine-id"]:
                try:
                    with open(path) as f:
                        mid = f.read().strip()
                        if mid:
                            break
                except Exception:
                    pass
    # Windows: WMIC
    if not mid and platform.system() == "Windows":
        try:
            import subprocess

            out = subprocess.check_output(
                ["wmic", "csproduct", "get", "uuid"],
                timeout=5,
                stderr=subprocess.DEVNULL,
            ).decode()
            lines = [
                l.strip() for l in out.splitlines() if l.strip() and l.strip() != "UUID"
            ]
            if lines:
                mid = lines[0]
        except Exception:
            pass
    # Fallback: MAC address (less stable but better than nothing)
    if not mid:
        import uuid as _uuid_mod

        mid = str(_uuid_mod.getnode())
    return hashlib.sha256(mid.encode()).hexdigest()[:32]


def validate_key(
    api_key: str, hostname: str = "", existing_node_id: str = "", **kwargs
) -> dict:
    payload = {"api_key": api_key}
    if hostname:
        payload["hostname"] = hostname
    if existing_node_id:
        payload["existing_node_id"] = existing_node_id
    payload["machine_id"] = get_machine_id()
    return _post("/auth", payload, api_key)


# ── Path detection ─────────────────────────────────────────────────────────────


def _find_openclaw_dirs(root, max_depth=4):
    """Search a directory tree for OpenClaw sessions and workspace dirs."""
    sessions_dir = None
    workspace_dir = None
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath.replace(root, "").count(os.sep)
            if depth > max_depth:
                dirnames.clear()
                continue
            # Skip noisy dirs
            base = os.path.basename(dirpath)
            if base in ("node_modules", ".git", "__pycache__", "venv", ".venv"):
                dirnames.clear()
                continue
            if dirpath.endswith(
                os.sep + "agents" + os.sep + "main" + os.sep + "sessions"
            ) or dirpath.endswith("/agents/main/sessions"):
                if not sessions_dir:
                    sessions_dir = dirpath
                    log.info(f"  Found sessions: {dirpath}")
            if os.path.basename(dirpath) == "workspace" and os.path.isfile(
                os.path.join(dirpath, "AGENTS.md")
            ):
                if not workspace_dir:
                    workspace_dir = dirpath
                    log.info(f"  Found workspace: {dirpath}")
            if sessions_dir and workspace_dir:
                break
    except PermissionError:
        pass
    return sessions_dir, workspace_dir


def _is_running_in_container() -> bool:
    """Detect whether ClawScope itself is running inside a Docker/OpenShell container."""
    # Check for /.dockerenv (present in Docker containers)
    if os.path.exists("/.dockerenv"):
        return True
    # Check cgroup for container indicators
    try:
        with open("/proc/1/cgroup", "r") as f:
            cgroup = f.read()
        if any(
            k in cgroup
            for k in ("docker", "kubepods", "containerd", "lxc", "opencontainer")
        ):
            return True
    except Exception:
        pass
    return False


def _detect_docker_openclaw() -> dict:
    """Auto-detect OpenClaw running in Docker and find its data paths on the host.

    Detects both standard OpenClaw containers and NemoClaw/OpenShell sandboxes
    (ghcr.io/nvidia/openshell-community/* images).
    """
    import subprocess, json as _json

    result = {}
    try:
        # Find containers with openclaw/clawd/nemoclaw/openshell/nvidia in name or image
        out = subprocess.run(
            [
                "docker",
                "ps",
                "--format",
                "{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.Mounts}}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode != 0:
            return {}
        for line in out.stdout.strip().splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            cid, name, image = parts[0], parts[1], parts[2]
            if not any(
                k in (name + image).lower()
                for k in [
                    "openclaw",
                    "clawd",
                    "claw",
                    "nemoclaw",
                    "openshell",
                    "nvidia",
                ]
            ):
                continue

            # Determine runtime: nemoclaw/openshell vs plain docker
            is_nemoclaw = any(
                k in (name + image).lower() for k in ("nemoclaw", "openshell", "nvidia")
            )
            runtime_tag = "nemoclaw" if is_nemoclaw else "docker"
            log.info(f"Found {runtime_tag} container: {name} ({image}) id={cid}")

            # NemoClaw sessions live at /sandbox/.openclaw/ inside the container
            # Plain OpenClaw containers use /root/.openclaw or /data
            nemoclaw_paths = ["/sandbox/.openclaw", "/sandbox/agents/main/sessions"]
            standard_paths = ["/root/.openclaw", "/data", "/app"]
            preferred_paths = (
                (nemoclaw_paths + standard_paths) if is_nemoclaw else standard_paths
            )

            # Get volume mounts via docker inspect
            try:
                insp = subprocess.run(
                    ["docker", "inspect", "--format", "{{json .Mounts}}", cid],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                mounts = (
                    _json.loads(insp.stdout.strip()) if insp.returncode == 0 else []
                )
                for m in mounts:
                    src = m.get("Source", "")
                    dst = m.get("Destination", "")
                    # Look for data/workspace/sessions mounts
                    if (
                        "agents" in dst
                        or "sessions" in dst
                        or "/data" == dst
                        or "openclaw" in dst.lower()
                        or "/sandbox" in dst
                    ):
                        log.info(f"  Mount: {src} -> {dst}")
                        if "sessions" in dst:
                            result["sessions_dir"] = src
                        elif "agents" in dst:
                            result["sessions_dir"] = os.path.join(
                                src, "main", "sessions"
                            )
                        elif dst in (
                            "/data",
                            "/app",
                            "/home",
                            "/root",
                            "/opt",
                            "/sandbox",
                        ):
                            # Search mount point for sessions + workspace (up to 3 levels deep)
                            _found_s, _found_w = _find_openclaw_dirs(src)
                            if _found_s:
                                result["sessions_dir"] = _found_s
                            if _found_w:
                                result["workspace"] = _found_w
                    if "workspace" in dst:
                        result["workspace"] = src
                    if "logs" in dst or "tmp" in dst:
                        result["log_dir"] = src
            except Exception as e:
                log.debug(f"Docker inspect error: {e}")
            # If no volume mounts found, try docker exec to find paths
            if not result:
                try:
                    for check_path in preferred_paths:
                        sessions_path = (
                            f"{check_path}/agents/main/sessions"
                            if not check_path.endswith("sessions")
                            else check_path
                        )
                        chk = subprocess.run(
                            ["docker", "exec", cid, "ls", sessions_path],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        if chk.returncode == 0 and chk.stdout.strip():
                            log.info(
                                f"  Found sessions inside container at {check_path}"
                            )
                            # Copy files out to host
                            mirror_subdir = (
                                "nemoclaw-mirror" if is_nemoclaw else "docker-mirror"
                            )
                            host_dir = Path.home() / ".clawscope" / mirror_subdir
                            host_dir.mkdir(parents=True, exist_ok=True)
                            sessions_mirror = host_dir / "sessions"
                            workspace_mirror = host_dir / "workspace"
                            sessions_mirror.mkdir(exist_ok=True)
                            workspace_mirror.mkdir(exist_ok=True)
                            # rsync from container
                            subprocess.run(
                                [
                                    "docker",
                                    "cp",
                                    f"{cid}:{sessions_path}/.",
                                    str(sessions_mirror),
                                ],
                                capture_output=True,
                                timeout=30,
                            )
                            workspace_root = (
                                check_path
                                if check_path.endswith(".openclaw")
                                else os.path.dirname(check_path)
                            )
                            subprocess.run(
                                [
                                    "docker",
                                    "cp",
                                    f"{cid}:{workspace_root}/workspace/.",
                                    str(workspace_mirror),
                                ],
                                capture_output=True,
                                timeout=30,
                            )
                            # Copy logs
                            for log_path in ["/tmp/openclaw", f"{check_path}/logs"]:
                                subprocess.run(
                                    [
                                        "docker",
                                        "cp",
                                        f"{cid}:{log_path}/.",
                                        str(host_dir / "logs"),
                                    ],
                                    capture_output=True,
                                    timeout=15,
                                )
                            result["sessions_dir"] = str(sessions_mirror)
                            result["workspace"] = str(workspace_mirror)
                            result["log_dir"] = str(host_dir / "logs")
                            result["docker_container"] = cid
                            result["docker_path"] = check_path
                            result["container_id"] = cid
                            result["runtime"] = runtime_tag
                            log.info(f"  Mirrored {runtime_tag} data to {host_dir}")
                            break
                except Exception as e:
                    log.debug(f"Docker exec fallback error: {e}")
            if result:
                return result
    except FileNotFoundError:
        log.debug("Docker not installed or not in PATH")
    except Exception as e:
        log.debug(f"Docker detection error: {e}")
    return {}


def detect_paths() -> dict:
    Path.home()
    # Try Docker/NemoClaw container detection first
    docker_paths = _detect_docker_openclaw()
    if docker_paths.get("sessions_dir"):
        log.info(f"Using container-detected paths: {docker_paths}")

    sessions_candidates = [
        Path(_get_openclaw_dir()) / "agents" / "main" / "sessions",
        Path("/data/agents/main/sessions"),
        Path("/app/agents/main/sessions"),
        Path("/root/.openclaw/agents/main/sessions"),
        Path("/opt/openclaw/agents/main/sessions"),
        # NemoClaw/OpenShell sandbox paths (sessions live inside /sandbox)
        Path("/sandbox/.openclaw/agents/main/sessions"),
        Path("/sandbox/agents/main/sessions"),
    ]
    oc_home = os.environ.get("OPENCLAW_HOME", "")
    if oc_home:
        sessions_candidates.insert(0, Path(oc_home) / "agents" / "main" / "sessions")
    # Support explicit NemoClaw sandbox name via env var
    nemoclaw_sandbox = os.environ.get("NEMOCLAW_SANDBOX", "")
    if nemoclaw_sandbox:
        sessions_candidates.insert(
            0, Path(f"/sandbox/{nemoclaw_sandbox}/.openclaw/agents/main/sessions")
        )
        sessions_candidates.insert(
            1,
            Path(
                f"/var/lib/openshell/sandboxes/{nemoclaw_sandbox}/.openclaw/agents/main/sessions"
            ),
        )
    def _safe_exists(p):
        try:
            return p.exists()
        except (PermissionError, OSError):
            return False

    found_sessions = docker_paths.get("sessions_dir") or next(
        (str(p) for p in sessions_candidates if _safe_exists(p)), None
    )
    sessions_dir = found_sessions or str(sessions_candidates[0])

    if not found_sessions:
        log.warning("OpenClaw not detected — no session directories found.")
        log.warning("  Install: npm install -g openclaw  (https://openclaw.ai/docs)")
        log.warning("  Daemon will keep retrying every 60s.")
    else:
        # Warn if running inside a container sandbox.
        if _is_running_in_container():
            log.warning(
                "⚠️  Container detected: ClawScope sync daemon appears to be running INSIDE a sandbox."
            )
            log.warning(
                "   Recommended: run the sync daemon on the HOST for unrestricted access."
            )

    log_candidates = [
        Path("/tmp/openclaw"),
        Path(_get_openclaw_dir()) / "logs",
        Path("/data/logs"),
    ]
    log_dir = docker_paths.get("log_dir") or next(
        (str(p) for p in log_candidates if p.exists()), "/tmp/openclaw"
    )

    workspace_candidates = [
        Path(_get_openclaw_dir()) / "workspace",
        Path("/data/workspace"),
        Path("/app/workspace"),
    ]
    workspace = docker_paths.get("workspace") or next(
        (str(p) for p in workspace_candidates if p.exists()),
        str(workspace_candidates[0]),
    )

    log.info(f"Paths: sessions={sessions_dir} logs={log_dir} workspace={workspace}")
    return {"sessions_dir": sessions_dir, "log_dir": log_dir, "workspace": workspace}


def discover_workspaces(home: Path | None = None) -> list[dict]:
    """Discover all OpenClaw workspace profiles on this machine.

    Power users sometimes keep multiple OpenClaw workspaces (work / personal /
    experiments). Today ClawScope auto-detects a single ``~/.openclaw`` dir;
    this helper scans for the common multi-profile patterns so the dashboard
    can offer a switcher.

    Discovery paths (all safe, no symlink-following, read-only):
      1. ``~/.openclaw`` — the canonical single-workspace location.
      2. ``~/.openclaw-*`` — suffix-style profiles (e.g. ``~/.openclaw-work``).
      3. ``~/.openclaw/profiles/<name>`` — explicit profiles convention.
      4. ``~/.clawscope/workspaces.json`` — user-curated list (highest trust).

    A path is treated as a workspace when it contains an ``agents/`` or
    ``workspace/`` subdir or one of the conventional context files
    (``SOUL.md`` / ``AGENTS.md`` / ``MEMORY.md``). The check tolerates
    ``PermissionError`` and never crashes.

    Returns a list of ``{name, path, agent_count, last_active_ts}`` dicts,
    sorted by ``last_active_ts`` desc. The single-workspace zero-config
    case still works — it just returns a one-element list.
    """
    home = home or Path.home()
    discovered: dict[str, dict] = {}  # path -> entry (de-dup by abs path)

    def _is_workspace_like(p: Path) -> bool:
        try:
            if not p.is_dir() or p.is_symlink():
                return False
            # Strong signal: agents/ subdir (OpenClaw's standard layout)
            if (p / "agents").is_dir():
                return True
            if (p / "workspace").is_dir():
                return True
            for marker in ("SOUL.md", "AGENTS.md", "MEMORY.md"):
                if (p / marker).exists():
                    return True
        except (PermissionError, OSError):
            return False
        return False

    def _agent_count(p: Path) -> int:
        try:
            agents_dir = p / "agents"
            if not agents_dir.is_dir():
                return 0
            return sum(
                1
                for child in agents_dir.iterdir()
                if child.is_dir() and not child.is_symlink()
            )
        except (PermissionError, OSError):
            return 0

    def _last_active(p: Path) -> float:
        """Most-recent mtime across sessions/logs as a rough activity timestamp."""
        latest = 0.0
        try:
            sessions = p / "agents" / "main" / "sessions"
            if sessions.is_dir():
                for f in sessions.iterdir():
                    if f.is_symlink():
                        continue
                    try:
                        m = f.stat().st_mtime
                        if m > latest:
                            latest = m
                    except (PermissionError, OSError):
                        continue
            # Fallback: dir mtime
            if latest == 0.0:
                latest = p.stat().st_mtime
        except (PermissionError, OSError):
            pass
        return latest

    def _add(name: str, path: Path) -> None:
        try:
            abs_path = path.resolve(strict=False)
        except (OSError, RuntimeError):
            abs_path = path
        key = str(abs_path)
        if key in discovered:
            return
        if not _is_workspace_like(path):
            return
        discovered[key] = {
            "name": name,
            "path": key,
            "agent_count": _agent_count(path),
            "last_active_ts": _last_active(path),
        }

    # 1. Canonical ~/.openclaw
    default = home / ".openclaw"
    _add("default", default)

    # 2. Suffix-style profiles: ~/.openclaw-<name>
    try:
        for entry in home.iterdir():
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
            except (PermissionError, OSError):
                continue
            name = entry.name
            if not name.startswith(".openclaw-"):
                continue
            profile = name[len(".openclaw-"):]
            if profile:
                _add(profile, entry)
    except (PermissionError, OSError, FileNotFoundError):
        pass

    # 3. ~/.openclaw/profiles/<name> convention
    profiles_dir = default / "profiles"
    try:
        if profiles_dir.is_dir() and not profiles_dir.is_symlink():
            for entry in profiles_dir.iterdir():
                try:
                    if entry.is_symlink() or not entry.is_dir():
                        continue
                except (PermissionError, OSError):
                    continue
                _add(entry.name, entry)
    except (PermissionError, OSError):
        pass

    # 4. User-curated ~/.clawscope/workspaces.json
    cfg_path = home / ".clawscope" / "workspaces.json"
    try:
        if cfg_path.is_file() and not cfg_path.is_symlink():
            with open(cfg_path) as f:
                cfg = json.load(f)
            entries = cfg.get("workspaces") if isinstance(cfg, dict) else cfg
            if isinstance(entries, list):
                for item in entries:
                    if not isinstance(item, dict):
                        continue
                    raw_path = item.get("path")
                    name = item.get("name") or ""
                    if not raw_path or not isinstance(raw_path, str):
                        continue
                    p = Path(os.path.expanduser(raw_path))
                    # Stay within the user's home dir as a safety boundary
                    # (don't follow paths outside ~ that the JSON might point at).
                    try:
                        rp = p.resolve(strict=False)
                    except (OSError, RuntimeError):
                        continue
                    try:
                        rp.relative_to(home.resolve(strict=False))
                    except ValueError:
                        # Allow explicit absolute paths outside home only when
                        # they exist & are not symlinks — power-user override.
                        if p.is_symlink():
                            continue
                    _add(name or p.name or "workspace", p)
    except (PermissionError, OSError, json.JSONDecodeError, ValueError):
        pass

    out = sorted(
        discovered.values(),
        key=lambda d: d.get("last_active_ts", 0.0),
        reverse=True,
    )
    return out


# ── Sync: session events (full content, encrypted) ────────────────────────────


def _list_session_jsonls(sessions_dir) -> list[str]:
    """Return all session transcript paths in sessions_dir.

    Includes both live `*.jsonl` and archived `*.jsonl.reset.<ts>` files.
    OpenClaw renames a session jsonl with a `.reset.<iso-ts>` suffix when
    the session is reset; the archive still holds real token usage and
    transcript content. Filtering by `endswith('.jsonl')` alone (the old
    behaviour) silently dropped every archived day's data from cloud,
    making the per-day Tokens chart pile every session onto today.
    """
    sessions_dir = str(sessions_dir)
    out: list[str] = []
    try:
        for fname in os.listdir(sessions_dir):
            if fname.endswith(".jsonl") or ".jsonl.reset." in fname:
                # Skip OpenClaw trace-artifact sidecars that live next to
                # real session files. Without this filter the daemon
                # ingests <sid>.trajectory.jsonl etc., and
                # _canonical_session_file() splits at the first `.jsonl`
                # producing phantom session_ids like '<uuid>.trajectory'
                # that pollute DuckDB and downstream APIs. The dashboard
                # read-path applies the same exclusion (dashboard.py,
                # routes/sessions.py, routes/brain.py, routes/usage.py).
                if (
                    ".trajectory." in fname
                    or ".checkpoint." in fname
                    or ".deleted." in fname
                ):
                    continue
                out.append(os.path.join(sessions_dir, fname))
    except OSError:
        pass
    return out


def _canonical_session_file(name: str) -> str:
    """Return the canonical `<session_id>.jsonl` form for a session path.

    `name` may be a basename (`<uuid>.jsonl` or `<uuid>.jsonl.reset.<ts>`)
    or a full path. Cloud keys session rows on this string -- for an
    archived reset, we want events to land under the same session_id as
    the original live session, not a per-archive ghost row.
    """
    base = os.path.basename(name)
    sid = base.split(".jsonl", 1)[0]
    return sid + ".jsonl"


def sync_sessions(config: dict, state: dict, paths: dict) -> int:
    # Skipped when sync is paused (expired trial). The state dict still
    # tracks last_event_ids so when the user upgrades, we resume from
    # exactly where we paused -- no event loss, no double-send.
    _record_sync_progress("sessions", 0)
    sessions_dir = paths["sessions_dir"]
    api_key = config["api_key"]
    enc_key = config.get("encryption_key")
    node_id = config["node_id"]
    last_ids: dict = state.setdefault("last_event_ids", {})
    total = 0

    # Build file-basename → subagent_id map from sessions.json index.
    # Each sub-agent session has a *different* UUID as its key vs. its .jsonl filename.
    # Without this mapping the cloud UI cannot correlate blobs → sub-agent sessions.
    file_to_subagent_id: dict[str, str] = {}
    index_path = os.path.join(sessions_dir, "sessions.json")
    if os.path.isfile(index_path):
        try:
            with open(index_path) as _fi:
                _idx = json.load(_fi)
            for _k, _meta in _idx.items():
                if ":subagent:" in _k and isinstance(_meta, dict):
                    _sf = _meta.get("sessionFile", "")
                    if _sf:
                        _fn = os.path.basename(_sf)  # e.g. "00b5b41b-…jsonl"
                        file_to_subagent_id[_fn] = _k.split(":")[
                            -1
                        ]  # e.g. "317db68b-…"
        except Exception:
            pass

    jsonl_files = _list_session_jsonls(sessions_dir)
    # Sort newest-first so recent sessions sync before old ones
    jsonl_files.sort(key=lambda p: os.path.getmtime(p), reverse=True)

    for fpath in jsonl_files:
        if total >= MAX_EVENTS_PER_CYCLE:
            break  # continue next cycle; progress is saved per-file

        fname = os.path.basename(fpath)
        # Cloud keys session rows on the canonical `<uuid>.jsonl`. For an
        # archived `<uuid>.jsonl.reset.<ts>` we want events to land under
        # the same session row, not spawn a per-archive ghost.
        cloud_fname = _canonical_session_file(fname)
        last_line = last_ids.get(fname, 0)
        batch: list[dict] = []
        subagent_id = file_to_subagent_id.get(cloud_fname) or file_to_subagent_id.get(fname)

        try:
            with open(fpath, "r", errors="replace") as f:
                new_lines = list(islice(f, last_line, None))

            line_cursor = last_line
            for i, raw in enumerate(new_lines, start=last_line):
                raw = raw.strip()
                if not raw:
                    line_cursor = i + 1
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    line_cursor = i + 1
                    continue

                # Full content — encrypted before leaving machine
                batch.append(obj)
                line_cursor = i + 1

                if len(batch) >= BATCH_SIZE:
                    _flush_session_batch(
                        batch, cloud_fname, api_key, enc_key, node_id, subagent_id
                    )
                    total += len(batch)
                    batch = []
                    # Save progress after each batch so restarts don't re-upload
                    last_ids[fname] = line_cursor
                    if total >= MAX_EVENTS_PER_CYCLE:
                        break

            if batch:
                _flush_session_batch(
                    batch, cloud_fname, api_key, enc_key, node_id, subagent_id
                )
                total += len(batch)

            # line_cursor tracks our furthest position in the file (inclusive
            # of lines we skipped as blank/malformed), so it is always the
            # correct "next start offset". The previous `len(all_lines)` ref
            # was stale from a pre-islice implementation that read the whole
            # file — it raised NameError on every call, spamming warnings
            # and preventing the cursor from advancing past the last BATCH_SIZE
            # flush.
            last_ids[fname] = line_cursor

        except Exception as e:
            log.warning(f"Session sync error ({fname}): {e}")

    _record_sync_progress("sessions", total, total)
    return total


def _flush_session_batch(
    batch: list,
    fname: str,
    api_key: str,
    enc_key: str | None,
    node_id: str,
    subagent_id: str | None = None,
    agent_type: str = "openclaw",
) -> None:
    # Write-through to local DuckDB FIRST (epic #964 / phase 1 / issue #958),
    # then synchronously flush so the rows are durable BEFORE the caller
    # advances its in-memory JSONL line cursor. Local is the durable store;
    # cloud is a hot cache. If the cloud POST fails below, the events are
    # still recorded locally.
    #
    # Write-then-ack ordering (audit fix, 2026-05-17):
    #   The caller (sync_sessions / sync_sessions_recent / …) advances
    #   ``state["last_event_ids"][fname]`` right after we return, and
    #   ``save_state(state)`` writes that cursor to disk at the end of the
    #   tick. ``_local_ingest_session_batch`` only ENQUEUES rows into the
    #   local-store ring buffer; the background flusher commits them ~2s
    #   later. If the daemon crashed between enqueue and the next flusher
    #   tick, the cursor would be durable on disk while the events were lost
    #   to volatile memory — silent ingest gap until the user manually
    #   rewound state.json. Calling ``flush()`` here makes the DuckDB COMMIT a
    #   precondition for the caller's offset advance, so a kill -9 anywhere
    #   in the path leaves the cursor pointing at lines that are either
    #   (a) already durable or (b) re-read on restart and idempotently
    #   collapsed by INSERT OR IGNORE on the canonical event id.
    #
    # Cloud-sync independence: local ingest+flush failures are logged but do
    # not block the cloud POST below. The MOAT mandate is local-first, but
    # cloud-first behaviour is preserved for users on read-only ~/.clawscope/
    # or partial installs without DuckDB. The next flusher tick (or daemon
    # restart) will retry the local write; INSERT OR IGNORE makes it safe.
    try:
        _local_ingest_session_batch(batch, fname, node_id, subagent_id, agent_type)
        from clawscope import local_store as _ls
        _ls.get_store().flush()
    except Exception as _e:
        log.warning("local-store ingest/flush failed (cloud sync continues): %s", _e)

def _extract_cost_tokens_model(obj: dict) -> tuple:
    """Pull (cost_usd, token_count, model) out of a raw OpenClaw transcript event.

    Real OpenClaw events nest these under ``obj["message"]["usage"]``:

        {
          "type": "message",
          "message": {
            "model": "claude-opus-4-7",
            "usage": {
              "totalTokens": 162,
              "cost": {"total": 0.00495, ...}
            }
          }
        }

    Older / synthesised events sometimes carry top-level ``cost_usd`` /
    ``tokens`` / ``model``. We accept either shape so tests, sub-agent
    adapters, and the real OpenClaw harness all populate the columns
    (previously the nested shape silently became NULL — see MOAT_E2E_REPORT
    2026-05-13 root-cause #4)."""
    cost_usd = obj.get("cost_usd")
    if cost_usd is None:
        cost_usd = obj.get("costUsd")
    token_count = obj.get("token_count")
    if token_count is None:
        token_count = obj.get("tokens")
    model = obj.get("model")

    msg = obj.get("message")
    if isinstance(msg, dict):
        if model is None:
            model = msg.get("model")
        usage = msg.get("usage")
        if isinstance(usage, dict):
            if token_count is None:
                tt = usage.get("totalTokens")
                if tt is None:
                    tt = usage.get("total_tokens")
                if tt is not None:
                    try:
                        token_count = int(tt)
                    except (TypeError, ValueError):
                        token_count = None
            if cost_usd is None:
                cost = usage.get("cost")
                if isinstance(cost, dict):
                    cv = cost.get("total")
                    if cv is None:
                        cv = cost.get("total_usd")
                else:
                    cv = cost  # rare: cost itself is a number
                if cv is not None:
                    try:
                        cost_usd = float(cv)
                    except (TypeError, ValueError):
                        cost_usd = None
    else:
        # Compaction events (harness fix #93084) and other non-message events
        # carry usage at the top level, not nested under message.usage (#3199).
        top_usage = obj.get("usage")
        if isinstance(top_usage, dict):
            if token_count is None:
                tt = top_usage.get("totalTokens") or top_usage.get("total_tokens")
                if tt is not None:
                    try:
                        token_count = int(tt)
                    except (TypeError, ValueError):
                        pass
            if cost_usd is None:
                cost = top_usage.get("cost")
                if isinstance(cost, dict):
                    cv = cost.get("total") or cost.get("total_usd")
                else:
                    cv = cost if isinstance(cost, (int, float)) else None
                if cv is not None:
                    try:
                        cost_usd = float(cv)
                    except (TypeError, ValueError):
                        pass

    # #2049: derive cost when the provider didn't report it. OpenClaw / OAuth
    # events carry tokens + model but no cost_usd, so the Cost tab showed ~$0
    # for heavy usage (1.5M tokens -> $0.008). Compute the API-equivalent cost
    # from this event's own token split x model pricing (cache-aware) and store
    # it — chosen semantics: derive-at-ingest, store-as-cost, so aggregates,
    # budgets and per-session costs all see a real number. Local/self-hosted
    # models resolve to 0 (no per-token charge). Best-effort, never raises.
    if cost_usd is None and model:
        u = usage if (isinstance(msg, dict) and isinstance(usage, dict)) else {}
        if not u and isinstance(obj.get("usage"), dict):
            u = obj["usage"]

        def _utok(*keys):
            for _k in keys:
                _v = u.get(_k)
                if _v is not None:
                    try:
                        return int(_v)
                    except (TypeError, ValueError):
                        pass
            return 0

        _in = _utok("input_tokens", "inputTokens", "prompt_tokens", "promptTokens")
        _out = _utok("output_tokens", "outputTokens", "completion_tokens", "completionTokens")
        _cr = _utok("cache_read_input_tokens", "cacheReadInputTokens", "cache_read_tokens")
        _cw = _utok("cache_creation_input_tokens", "cacheCreationInputTokens", "cache_write_tokens")
        if _in or _out or _cr or _cw:
            try:
                from clawscope.providers_pricing import estimate_event_cost_usd
                _derived = estimate_event_cost_usd(model, _in, _out, _cr, _cw)
                if _derived and _derived > 0:
                    cost_usd = _derived
            except Exception:
                pass

    return cost_usd, token_count, model


def _extract_channel_message(
    obj: dict,
    *,
    session_id: str,
) -> dict | None:
    """Best-effort projection of a transcript event into a
    ``channel_messages`` row.

    Issue #1088 Phase 4. Returns ``None`` when the event is not a chat
    message OR carries no recoverable channel signal — the daemon then
    just records the event in ``events`` and moves on.

    Two recognition paths:

    1. **Inbound** — a ``user``-role message whose text starts with one of
       the known adapter wrappers (e.g. ``[Telegram Alice id:123]…``,
       ``[iMessage +14155551234]…``). The Connector layer prefixes every
       inbound channel message with this bracket-tag so downstream
       routing / observability can attribute it without scanning the
       gateway log. We mirror that parser here so the local DuckDB has a
       single canonical row per inbound message — the same key the
       dashboard uses for dedupe.
    2. **Outbound** — an ``assistant``-role message in a session whose
       session_id was previously seen carrying an inbound channel
       message. The session_id is the join key so we don't have to
       re-parse the session metadata blob — the inbound path stamps
       the channel and chat-id on a sentinel row this code reads
       opportunistically (a future PR can plumb the session→channel
       index more directly).

    The shape is intentionally narrow: ``provider``, ``channel_id``,
    ``sender_*``, ``body``, ``ts``, ``direction``. Per-provider extras
    (attachments, reactions, message_id) ride along in ``raw_blob`` so
    we don't widen the schema for adapter-specific fields.
    """
    import re as _re
    if not isinstance(obj, dict):
        return None
    if obj.get("type") != "message":
        return None
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return None
    content = msg.get("content")
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and c.get("type") == "text":
                text = c.get("text", "") or ""
                if text:
                    break
    if not text:
        return None
    # Skip system/heartbeat noise — these aren't user-facing channel msgs.
    stripped = text.strip()
    if stripped.startswith("System:") or "HEARTBEAT" in stripped:
        return None
    ts = obj.get("timestamp") or obj.get("ts") or ""
    if not ts:
        return None
    eid = (
        obj.get("id")
        or obj.get("eventId")
        or obj.get("messageId")
        or f"{session_id}:{ts}:{role}"
    )
    if role == "user":
        # Recognised inbound formats — the Connector layer tags every
        # inbound message with one of these prefixes. We try Telegram /
        # iMessage / WhatsApp / Signal / Discord / Slack first because
        # those cover ~95% of installed adapters; the rest fall through
        # to the generic ``[Provider …]`` matcher.
        m = _re.match(
            r"\[(?P<prov>Telegram|iMessage|WhatsApp|Signal|Discord|Slack|"
            r"IRC|WebChat|GoogleChat|MSTeams|BlueBubbles|Matrix|Mattermost|"
            r"LINE|Nostr|Twitch|Feishu|Zalo|Tlon|SynologyChat|NextcloudTalk)"
            r"\s+(?P<sender>.+?)\s+id:(?P<sid>[^\]]+?)\]\s*(?P<body>.*)",
            stripped,
            flags=_re.IGNORECASE | _re.DOTALL,
        )
        if not m:
            return None
        provider = m.group("prov").lower()
        sender_name = m.group("sender").strip()
        chan_id = m.group("sid").strip()
        body = m.group("body").strip() or stripped
        return {
            "id":          str(eid),
            "agent_id":    "main",
            "provider":    provider,
            "channel_id":  chan_id,
            "sender_id":   chan_id,
            "sender_name": sender_name,
            "body":        body[:4000],
            "ts":          str(ts),
            "direction":   "in",
            "session_key": session_id,
            "raw_blob":    None,
        }
    # Assistant turn — outbound. We don't know the channel from the
    # event alone (the session-metadata blob carries it, processed in
    # _local_ingest_sessions_batch). Skip here; the per-session metadata
    # writer takes care of attribution via the ``openclaw_channels``
    # table. The summary endpoint joins on session_key so outbound
    # counts populate from a follow-up adapter PR. Returning None here
    # keeps this PR's footprint minimal and avoids stamping the wrong
    # provider on assistant turns from sessions we haven't classified.
    return None


# ── v3 underscore-schema parser (#1135) ───────────────────────────────────────
#
# OpenClaw writes TWO different jsonl shapes per session:
#
#   1. ``<sid>.trajectory.jsonl`` — runtime debug trace sidecar.
#      Dot.separated event types (``trace.artifacts``, ``model.completed``,
#      ``prompt.submitted``, ``session.ended``…) with content under
#      ``data.*``. The trajectory parser path (``_local_ingest_session_batch``
#      below) was originally written for this shape.
#
#   2. ``<sid>.jsonl`` — the canonical user-facing transcript ("v3" schema,
#      tagged by the leading ``{"type": "session", "version": 3, ...}`` line).
#      Underscore_separated event types (``message``, ``model_change``,
#      ``thinking_level_change``, ``tool_use_result``…) with the LLM payload
#      nested under ``message.{role,content,usage,model}``. Until #1135 the
#      ingest path stamped ``event_type="message"`` onto these rows AND left
#      the data shape un-translated, so the dashboard's transcript expander
#      (designed for the dot.separated shape from PR #1132) saw none of the
#      content.
#
# ``_parse_v3_event`` maps a v3 underscore event to the SAME row shape that
# the trajectory path produces — same dot-separated ``event_type`` values,
# same ``data.{finalPromptText,completionText,toolMetas,promptCache.…}``
# nested keys — so the read-side handlers in PR #1132 work unchanged. It
# returns ``None`` for plumbing types we deliberately drop
# (``thinking_level_change``, ``cwd_change``, …) and unknown types.

# Top-level v3 event types we recognise. Anything else falls through to the
# trajectory parser, which itself drops unknowns. Keep this set narrow to
# avoid mis-routing trajectory events that happen to have a synonym name.
_V3_KNOWN_TYPES = frozenset({
    "session",
    "model_change",
    "thinking_level_change",
    "cwd_change",
    "message",
    "tool_use",
    "tool_use_result",
})

# Plumbing event types that carry no transcript-visible content. Returning
# None here is intentional — the dashboard's brain feed and transcript view
# are noisier, not richer, when these are surfaced.
_V3_SKIP_TYPES = frozenset({
    "thinking_level_change",
    "cwd_change",
})


def _is_v3_event(obj: dict) -> bool:
    """Sniff a single parsed JSONL event for the v3 underscore schema.

    The first line of a v3 file is always ``{"type": "session", "version": N,
    ...}`` — that's the strongest signal. For subsequent lines we look for
    type-name + structural cues that only the v3 shape carries:

    * ``model_change``, ``thinking_level_change``, ``cwd_change``,
      ``tool_use``, ``tool_use_result`` — these names are NEW in v3 and
      never appear in trajectory or legacy synthesised events.
    * ``message`` is overloaded: legacy synthesised events use
      ``{"type":"message","role":"user","text":"…"}`` (top-level fields)
      while v3 nests under ``{"type":"message","message":{role,content,…}}``.
      We require the nested ``message`` dict to disambiguate; without it
      the line is treated as legacy and falls through to the trajectory
      parser (which preserves the existing event_type and data).
    """
    if not isinstance(obj, dict):
        return False
    t = obj.get("type")
    if not isinstance(t, str):
        return False
    if t == "session" and obj.get("version") is not None:
        return True
    if t == "message":
        # Disambiguate v3 (nested message dict) from legacy synthesised
        # events that ALSO use type=message but with top-level role/text.
        return isinstance(obj.get("message"), dict)
    return t in _V3_KNOWN_TYPES


def _v3_content_to_text(content) -> str:
    """Flatten a v3 ``message.content`` (string OR list of typed blocks)
    into a single plain-text string. Tool-use blocks and other non-text
    blocks are preserved separately by the caller — this helper deliberately
    drops them so the resulting text mirrors what the trajectory schema
    stored in ``finalPromptText``/``completionText`` (the printable bit)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                txt = block.get("text") or ""
                if txt:
                    parts.append(txt)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _v3_extract_tool_metas(content) -> list[dict]:
    """Pull tool_use blocks out of an assistant ``message.content`` array
    and project them onto the ``toolMetas`` shape PR #1132's expander reads
    (``{name, input}``). Returns [] when there are no tool calls."""
    out: list[dict] = []
    if not isinstance(content, list):
        return out
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") != "tool_use":
            continue
        out.append({
            "id": block.get("id"),
            "name": block.get("name") or "tool",
            "input": block.get("input") or {},
        })
    return out


def _parse_v3_event(
    obj: dict,
    session_id: str,
    node_id: str,
) -> dict | None:
    """Map ONE v3 underscore-schema event to a normalised local-store row.

    Returns ``None`` for plumbing events we deliberately skip
    (``thinking_level_change``, ``cwd_change``) and for anything unrecognised
    inside the v3 namespace — the caller treats ``None`` as "drop this row"
    rather than re-routing through the trajectory path (the v3 sniff already
    classified it).

    The output row carries the dot.separated ``event_type`` values and the
    nested ``data.*`` key paths the trajectory parser produces, so the read
    side (``_try_local_store_transcript`` / ``_try_local_store_transcript_events``
    in routes/sessions.py) works unchanged on both shapes.
    """
    t = obj.get("type")
    if not isinstance(t, str):
        return None
    if t in _V3_SKIP_TYPES:
        return None

    ts = obj.get("timestamp") or obj.get("ts") or ""
    if not ts:
        # The local store indexes on ts; without it we cannot place the
        # event on the timeline. Safer to drop than to fabricate.
        return None

    eid = obj.get("id") or obj.get("eventId") or f"{session_id}:{ts}:{t}"

    # Defaults; overridden per type below.
    event_type = "unknown"
    # ``data`` mirrors the TRAJECTORY shape that routes/sessions.py expects:
    # top-level ``type`` + ``timestamp`` + sometimes ``modelId`` for the
    # discriminator / model picker, and a NESTED ``data`` sub-dict carrying
    # the content fields (``finalPromptText``, ``completionText``,
    # ``promptCache``, ``toolMetas`` …) that ``_expand_openclaw_event`` and
    # ``_openclaw_event_tokens`` read. The legacy flat keys that #1135's
    # parser stored at the top level are kept alongside the nested copy so
    # existing brain-feed / debug consumers keep working.
    data: dict = {"_v3_type": t}  # preserve the original tag for debugging
    inner: dict = {}  # nested ``data.data`` payload — matches trajectory shape
    cost_usd: float | None = None
    token_count: int | None = None
    model: str | None = None

    if t == "session":
        # First line of every v3 file. Project onto session.started so the
        # brain feed and per-session sidebar see a session-creation marker.
        event_type = "session.started"
        data.update({
            "id": obj.get("id"),
            "version": obj.get("version"),
            "cwd": obj.get("cwd"),
            "timestamp": ts,
        })
        inner.update({
            "id": obj.get("id"),
            "version": obj.get("version"),
            "cwd": obj.get("cwd"),
        })

    elif t == "model_change":
        event_type = "model.changed"
        model = obj.get("modelId") or obj.get("model")
        data.update({
            "modelId": model,
            "provider": obj.get("provider"),
            "timestamp": ts,
        })
        inner.update({
            "modelId": model,
            "provider": obj.get("provider"),
        })

    elif t == "message":
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        role = msg.get("role")
        content = msg.get("content")
        text = _v3_content_to_text(content)
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        # v3 uses Anthropic-style camelCase keys: input / output / totalTokens.
        # PR #1132's _openclaw_event_tokens reads
        # data.promptCache.lastCallUsage.{total,input,output}, so we project
        # there. Cost lives under usage.cost.{total,input,output}.
        last_call_usage: dict = {}
        if usage:
            inp = usage.get("input") or usage.get("input_tokens")
            outp = usage.get("output") or usage.get("output_tokens")
            tot = (
                usage.get("totalTokens")
                or usage.get("total_tokens")
                or usage.get("total")
            )
            if inp is not None:
                last_call_usage["input"] = int(inp)
            if outp is not None:
                last_call_usage["output"] = int(outp)
            if tot is not None:
                try:
                    last_call_usage["total"] = int(tot)
                    token_count = int(tot)
                except (TypeError, ValueError):
                    pass
            elif inp is not None and outp is not None:
                token_count = int(inp) + int(outp)

            cost = usage.get("cost")
            if isinstance(cost, dict):
                cv = cost.get("total")
                if cv is None and cost.get("input") is not None and cost.get("output") is not None:
                    try:
                        cv = float(cost["input"]) + float(cost["output"])
                    except (TypeError, ValueError):
                        cv = None
                if cv is not None:
                    try:
                        cost_usd = float(cv)
                    except (TypeError, ValueError):
                        cost_usd = None

        if role == "user":
            event_type = "prompt.submitted"
            data.update({
                "finalPromptText": text,
                "timestamp": ts,
            })
            inner["finalPromptText"] = text
            if last_call_usage:
                data["promptCache"] = {"lastCallUsage": last_call_usage}
                inner["promptCache"] = {"lastCallUsage": last_call_usage}
        elif role == "assistant":
            event_type = "model.completed"
            model = msg.get("model") or model
            tool_metas = _v3_extract_tool_metas(content)
            data.update({
                "completionText": text,
                "assistantTexts": [text] if text else [],
                "modelId": model,
                "provider": msg.get("provider"),
                "timestamp": ts,
                "stopReason": msg.get("stopReason"),
            })
            inner.update({
                "completionText": text,
                "assistantTexts": [text] if text else [],
                "modelId": model,
                "provider": msg.get("provider"),
                "stopReason": msg.get("stopReason"),
            })
            if tool_metas:
                data["toolMetas"] = tool_metas
                inner["toolMetas"] = tool_metas
            if last_call_usage:
                data["promptCache"] = {"lastCallUsage": last_call_usage}
                inner["promptCache"] = {"lastCallUsage": last_call_usage}
        else:
            # Unknown role — be conservative, drop rather than mis-classify.
            return None

    elif t == "tool_use":
        # Top-level tool_use is rare in v3 (most tool calls live inside
        # assistant message.content), but if/when one does appear, project
        # it onto the dot.separated tool.call shape.
        event_type = "tool.call"
        data.update({
            "name": obj.get("name") or "tool",
            "input": obj.get("input") or {},
            "id": obj.get("id"),
            "timestamp": ts,
        })
        inner.update({
            "name": obj.get("name") or "tool",
            "input": obj.get("input") or {},
            "id": obj.get("id"),
        })

    elif t == "tool_use_result":
        event_type = "tool.result"
        # ``content`` is typically a list of {type:"text",text:"..."} blocks
        # or a plain string; flatten so PR #1132's expander finds it under
        # ``data.output`` / ``data.result``.
        result_text = _v3_content_to_text(obj.get("content"))
        # Filter benign read-guards / transient timeouts so they don't inflate
        # error counts everywhere downstream (readers + snapshot read this
        # stored flag). See clawscope.error_signal.
        raw_is_error = obj.get("is_error")
        is_error = _error_signal.corrected_is_error(raw_is_error, result_text)
        data.update({
            "tool_use_id": obj.get("tool_use_id"),
            "output": result_text,
            "result": result_text,
            "is_error": is_error,
            "timestamp": ts,
        })
        inner.update({
            "tool_use_id": obj.get("tool_use_id"),
            "output": result_text,
            "result": result_text,
            "is_error": is_error,
        })
        if raw_is_error and not is_error:
            data["benign_error"] = True
            inner["benign_error"] = True

    else:
        # Unknown v3 event — log + drop so future schema additions don't
        # silently land as event_type="unknown" rows that pollute analytics.
        log.debug("unknown v3 event type %r — skipping (session=%s)", t, session_id)
        return None

    # MOAT fix: stamp the dot.separated event_type onto data.type so
    # routes/sessions.py::_is_openclaw_event (PR #1132) recognises this
    # row as an OpenClaw event. Without this the discriminator sees
    # data.type == None, falls back to the Anthropic shape, and
    # /api/transcript/<sid> renders 0 messages even though brain-history
    # (which reads the event_type column directly) works fine.
    data["type"] = event_type
    # MOAT fix part 2: attach the nested ``data`` payload that the
    # trajectory parser produces (``data: obj`` of the raw event line) so
    # ``_expand_openclaw_event`` / ``_openclaw_event_tokens`` find the
    # content + usage at the same key paths as for trajectory events.
    data["data"] = inner

    return {
        "id": str(eid),
        "agent_type": "openclaw",
        "node_id": node_id,
        "agent_id": obj.get("agent_id") or "main",
        "session_id": session_id,
        "workspace_id": None,
        "event_type": event_type,
        "ts": str(ts),
        "data": data,
        "cost_usd": cost_usd,
        "token_count": token_count,
        "model": model,
    }


def _local_ingest_session_batch(
    batch: list,
    session_file: str,
    node_id: str,
    subagent_id: str | None,
    agent_type: str = "openclaw",
) -> None:
    """Translate a batch of raw OpenClaw transcript events into the local
    store's normalised shape and queue them for write. Idempotent at the
    store level — INSERT OR IGNORE on event id.

    Schema-aware: events that carry the v3 underscore schema (see
    ``_is_v3_event`` / ``_parse_v3_event``) are routed through the v3 mapper,
    which projects them onto the SAME dot.separated event_types and nested
    data shape that the trajectory parser produces. Everything else falls
    through to the legacy trajectory path. This per-event sniff (vs. a
    per-batch one) keeps the code correct when a single batch happens to
    mix shapes — e.g. the streaming reader hands us tail-of-file v3 lines
    after a checkpoint switchover.
    """
    from clawscope import local_store  # local import: keeps cli/sync importable on Pythons missing sqlite3

    store = local_store.get_store()
    rows: list[dict] = []
    # session_file is like '<uuid>.jsonl' — use the uuid as the canonical
    # session_id so the dashboard's per-session views can correlate.
    session_id = subagent_id or session_file.split(".jsonl", 1)[0]
    for obj in batch:
        if not isinstance(obj, dict):
            continue
        # Issue #1088 Phase 4: opportunistically project inbound channel
        # messages into the channel_messages table. Best-effort — never
        # blocks the events ingest below on a per-row failure. The channel
        # extractor reads ``message.{role,content}``, which is the v3 shape,
        # so it works regardless of which parser branch we take next.
        try:
            ch_row = _extract_channel_message(obj, session_id=session_id)
            if ch_row is not None:
                store.ingest_channel_message(ch_row)
        except Exception as _e:
            log.debug("channel_message extract failed (continuing): %s", _e)

        # v3 underscore schema (#1135) — translate onto the trajectory shape
        # so the read path works unchanged. ``_parse_v3_event`` returns None
        # for plumbing/unknown types; we drop those rather than fall back to
        # the trajectory parser (which would stamp event_type="message"
        # etc. and re-introduce the bug).
        if _is_v3_event(obj):
            row = _parse_v3_event(obj, session_id, node_id)
            if row is not None:
                rows.append(row)
            continue

        # Stable per-event id. For Claude Code-sourced events (legacy
        # ``sync_claude_cli_sessions`` path #1) we route through the unified
        # ``_canonical_event_id`` helper so the id is identical to whatever
        # paths #2 and #3 would compute for the same source line — that's
        # the dedup contract that lets ``INSERT OR IGNORE`` collapse the
        # 2x/3x duplicate writes the user reported (#1232). For non-CC
        # events we keep the legacy composition (eventId / messageId / fallback)
        # which was already stable per source.
        if obj.get("_cc_source"):
            eid = _canonical_event_id(obj, session_id=session_id)
        else:
            eid = (
                obj.get("id")
                or obj.get("eventId")
                or obj.get("messageId")
                or f"{session_id}:{obj.get('timestamp','?')}:{obj.get('type','?')}"
            )
        ts = obj.get("timestamp") or obj.get("ts") or ""
        if not ts:
            # Skip events with no timestamp — the local store's index assumes
            # ts is set, and filtering them out is safer than synthesising one.
            continue
        # Cost / token / model live UNDER ``message.usage`` in OpenClaw's real
        # transcript shape (verified 2026-05-13 against
        # ~/.openclaw/agents/main/sessions/*.jsonl). Top-level ``cost_usd`` /
        # ``tokens`` only appear in synthesised events (e.g. our own tests).
        # See MOAT_E2E_REPORT_2026-05-13 root-cause #4.
        cost_usd, token_count, model = _extract_cost_tokens_model(obj)
        # Strip the internal _cc_source marker so it never reaches the
        # stored ``data`` BLOB (it's a routing hint, not part of the event).
        if obj.get("_cc_source"):
            data_payload = {k: v for k, v in obj.items() if k != "_cc_source"}
        else:
            data_payload = obj
        rows.append({
            "id": str(eid),
            "agent_type": agent_type,
            "node_id": node_id,
            "agent_id": obj.get("agent_id") or "main",
            "session_id": session_id,
            "workspace_id": obj.get("workspace") or obj.get("workspace_id"),
            "event_type": str(obj.get("type") or obj.get("event_type") or "unknown"),
            "ts": str(ts),
            "data": data_payload,
            "cost_usd": cost_usd,
            "token_count": token_count,
            "model": model,
        })
    if rows:
        store.ingest_many(rows)
    # Reconstruct OTel-compatible spans from this batch (issue #1010 / Trace 4).
    # Non-fatal: span failures never block event ingest.
    try:
        from clawscope.adapters.openclaw import OpenClawAdapter
        for sp in OpenClawAdapter._build_spans_from_events(batch, session_id):
            store.ingest_span(sp)
    except Exception as _e:
        log.debug("span reconstruction skipped (non-fatal): %s", _e)


def _local_ingest_sessions_batch(rows: list, node_id: str) -> None:
    """Mirror a batch of session rows (the same dicts we push to /ingest/sessions)
    into the local DuckDB ``sessions`` table. One upsert per row; safe to call
    on a store that already has these sessions (ON CONFLICT DO UPDATE)."""
    if not rows:
        return
    from clawscope import local_store

    store = local_store.get_store()
    for s in rows:
        sid = s.get("session_id") or s.get("session_key") or s.get("id")
        if not sid:
            continue
        # Cost field has been called several things in different code paths
        # (total_cost, cost_usd, totalCostUsd). Take the first non-None.
        cost = s.get("cost_usd")
        if cost is None:
            cost = s.get("total_cost") or s.get("totalCostUsd") or 0
        # Channel/chat_type/subject move into a separate metadata blob —
        # they're OpenClaw-specific and (per the multi-agent design) will get
        # promoted into the openclaw_channels extension table later.
        meta_extras = {
            k: v for k, v in s.items()
            if k in ("channel", "chat_type", "subject", "recent_model",
                     "session_key", "end_reason")
            and v
        }
        store.ingest_session({
            "agent_type": s.get("agent_type") or "openclaw",
            "session_id": sid,
            "node_id": node_id,
            "agent_id": s.get("agent_id") or "main",
            "title": s.get("subject") or s.get("title"),
            "started_at": s.get("started_at"),
            "last_active_at": s.get("updated_at") or s.get("last_active_at"),
            "ended_at": s.get("ended_at"),
            "status": s.get("status"),
            "total_tokens": s.get("total_tokens") or 0,
            "cost_usd": cost,
            "message_count": s.get("message_count") or 0,
            "metadata": meta_extras or None,
        })


def _local_ingest_memory_files(all_files: list, changed_paths: list) -> None:
    """Persist plaintext memory blobs to local DuckDB. ``all_files`` is the
    full list of (name, content) tuples; ``changed_paths`` is the subset
    that changed since last sync. We only write the changed ones — the
    store's sha256 dedup means it's a no-op anyway, but skipping the
    encode round-trip is cheaper."""
    if not changed_paths:
        return
    from clawscope import local_store

    store = local_store.get_store()
    changed_set = set(changed_paths)
    now_iso = datetime.now(timezone.utc).isoformat()
    for name, content in all_files:
        if name not in changed_set:
            continue
        store.ingest_memory_blob({
            "agent_type": "openclaw",  # OpenClaw harness writes these files
            "agent_id": "main",
            "path": name,
            "ts": now_iso,
            "blob": content,
        })


_sessions_json_cache: dict = {"ts": 0.0, "data": None, "mtime": 0.0}


def sync_sessions_recent(
    config: dict, state: dict, paths: dict, minutes: int = 60
) -> int:
    """Sync only events from the last N minutes, reading files from the tail.

    This gives the dashboard immediate visibility into *current* activity.
    The normal ``sync_sessions`` loop then backfills older events in the
    background without blocking the Brain feed.

    Strategy:
      1. For each session file (newest-modified first), binary-search for the
         first line whose timestamp falls within the window.
      2. Sync from that line to EOF.
      3. Advance ``last_event_ids`` so the normal loop skips already-synced
         recent lines and continues backfilling from where it left off.
    """
    _record_sync_progress("sessions_recent", 0)
    from datetime import timedelta

    sessions_dir = paths["sessions_dir"]
    api_key = config["api_key"]
    enc_key = config.get("encryption_key")
    node_id = config["node_id"]
    last_ids: dict = state.setdefault("last_event_ids", {})
    total = 0

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    cutoff_iso = cutoff.isoformat()

    # Build subagent map (same logic as sync_sessions)
    # Cache sessions.json for 60 seconds to avoid re-parsing every call
    global _sessions_json_cache
    file_to_subagent_id: dict[str, str] = {}
    index_path = os.path.join(sessions_dir, "sessions.json")
    if os.path.isfile(index_path):
        try:
            current_mtime = os.path.getmtime(index_path)
            if _sessions_json_cache["data"] is not None and _sessions_json_cache["mtime"] == current_mtime:
                file_to_subagent_id = _sessions_json_cache["data"]
            else:
                with open(index_path) as _fi:
                    _idx = json.load(_fi)
                for _k, _meta in _idx.items():
                    if ":subagent:" in _k and isinstance(_meta, dict):
                        _sf = _meta.get("sessionFile", "")
                        if _sf:
                            file_to_subagent_id[os.path.basename(_sf)] = _k.split(":")[-1]
                _sessions_json_cache = {"ts": time.time(), "data": file_to_subagent_id.copy(), "mtime": current_mtime}
        except Exception:
            pass

    jsonl_files = _list_session_jsonls(sessions_dir)
    jsonl_files.sort(key=lambda p: os.path.getmtime(p), reverse=True)

    for fpath in jsonl_files:
        if total >= MAX_EVENTS_PER_CYCLE:
            break

        fname = os.path.basename(fpath)
        cloud_fname = _canonical_session_file(fname)
        subagent_id = file_to_subagent_id.get(cloud_fname) or file_to_subagent_id.get(fname)

        try:
            with open(fpath, "r", errors="replace") as f:
                all_lines = list(islice(f, None))  # read all for backwards scan

            n = len(all_lines)
            if n == 0:
                continue

            # Find the first line >= cutoff by scanning backwards.
            # Most lines have a "timestamp" field we can compare lexicographically.
            start_idx = n  # default: nothing recent
            for idx in range(n - 1, -1, -1):
                raw = all_lines[idx].strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                    ts = obj.get("timestamp", "")
                    if ts and ts < cutoff_iso:
                        start_idx = idx + 1
                        break
                except Exception:
                    continue
            else:
                # All lines are within the window (or no timestamps found)
                start_idx = 0

            if start_idx >= n:
                continue  # nothing recent in this file

            # Only sync lines that haven't been synced yet
            already_synced = last_ids.get(fname, 0)
            effective_start = max(start_idx, already_synced)
            if effective_start >= n:
                continue

            batch: list[dict] = []
            for i in range(effective_start, n):
                raw = all_lines[i].strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                batch.append(obj)
                if len(batch) >= BATCH_SIZE:
                    _flush_session_batch(
                        batch, cloud_fname, api_key, enc_key, node_id, subagent_id
                    )
                    total += len(batch)
                    batch = []
                    if total >= MAX_EVENTS_PER_CYCLE:
                        break

            if batch:
                _flush_session_batch(
                    batch, cloud_fname, api_key, enc_key, node_id, subagent_id
                )
                total += len(batch)

            # Advance cursor to EOF so backfill loop doesn't re-send these.
            # But DON'T advance past what the normal loop would have started at
            # — keep the old cursor so it backfills the gap between old cursor
            # and start_idx.
            last_ids[fname] = max(last_ids.get(fname, 0), n)

        except Exception as e:
            log.warning(f"Recent sync error ({fname}): {e}")

    _record_sync_progress("sessions_recent", total, total)
    return total


# ── Sync: claude-cli backend transcripts ──────────────────────────────────────
# OpenClaw routes most chat (TUI, Telegram, etc.) through the agent/cli-backend
# plugin, which delegates to the Claude Code CLI. Claude CLI writes the actual
# transcript to ~/.claude/projects/<cwd-slug>/<cli-session-id>.jsonl -- keyed on
# the agent process CWD, which is usually *not* the OpenClaw workspace. Without
# this adapter the cloud Brain feed stays frozen at the last bootstrap event
# and misses every real message.


# Directory names under ``~/.openclaw/<channel>/`` that hold conversation
# transcripts, keyed by channel provider. The sync daemon tails any of these
# that are present; a missing one is silently skipped.
_CHANNEL_DIRS: tuple[str, ...] = (
    "telegram",
    "signal",
    "whatsapp",
    "discord",
    "slack",
    "irc",
    "imessage",
    "webchat",
    "googlechat",
    "msteams",
    "bluebubbles",
    "matrix",
    "mattermost",
    "line",
    "nostr",
    "twitch",
    "feishu",
    "zalo",
    "tlon",
    "synologychat",
    "nextcloudtalk",
    "clickclack",
    "buzz",
)

# Filenames inside ``~/.openclaw/<channel>/`` that are NOT conversation
# transcripts — they're per-adapter bookkeeping (offset trackers, schema
# manifests, etc.). Skip them so we don't crash on JSON-object-per-file
# layouts and don't pollute ``events`` with daemon plumbing.
_CHANNEL_NON_TRANSCRIPT_BASENAMES: frozenset[str] = frozenset({
    "update-offset-default.json",
    "schema.json",
    "manifest.json",
})


def _list_channel_transcripts(channel_dir: str) -> list[str]:
    """Return paths to all *transcript* files under a single channel dir.

    A "transcript" is any ``*.jsonl`` (live or archived ``.jsonl.reset.<ts>``);
    we explicitly skip the per-adapter bookkeeping files listed in
    ``_CHANNEL_NON_TRANSCRIPT_BASENAMES``. The dashboard read path applies
    the same exclusion via ``routes/channels.py``.
    """
    out: list[str] = []
    try:
        for fname in os.listdir(channel_dir):
            if fname in _CHANNEL_NON_TRANSCRIPT_BASENAMES:
                continue
            # We accept .jsonl (live) and .jsonl.reset.<ts> (archived).
            if fname.endswith(".jsonl") or ".jsonl.reset." in fname:
                out.append(os.path.join(channel_dir, fname))
    except OSError:
        pass
    return out


def _parse_channel_event(
    obj: dict, *, provider: str, channel_id: str
) -> dict | None:
    """Project one channel-jsonl line into a ``channel_messages`` row dict
    (issue #1220: single chokepoint).

    The provider/channel-id are taken from the file path (cheap, robust),
    and the per-event fields are read from a deliberately permissive set
    of keys so we accept whatever shape the adapter writes:

    * direction   — ``direction`` | ``"in"`` if a ``from``/``sender`` block
                    is present | ``"out"`` if an ``assistant`` role / ``to``
                    block is present. Defaults to ``"in"`` (most adapter
                    jsonls record inbound first).
    * body        — first present of ``text`` | ``body`` | ``message`` |
                    ``content`` (string form) | content[0].text.
    * sender_id   — ``sender_id`` | ``from.id`` | ``user.id`` | ``user_id``.
    * sender_name — ``sender_name`` | ``from.username`` | ``from.first_name`` |
                    ``user.name``.
    * ts          — ``ts`` | ``timestamp`` | ``date`` (epoch-secs → ISO).
    * id          — ``id`` | ``message_id`` | ``update_id`` (uniqueness key).

    Returns ``None`` for lines we can't pin to a timestamp — those are
    usually heartbeat/keepalive plumbing the adapter writes between real
    messages. The caller passes the returned dict to
    ``LocalStore.ingest_channel_event`` which fans it out onto BOTH the
    ``channel_messages`` and ``events`` tables in one shot.
    """
    if not isinstance(obj, dict):
        return None

    # ── ts ───────────────────────────────────────────────────────────────
    raw_ts = obj.get("ts") or obj.get("timestamp") or obj.get("date")
    if not raw_ts:
        return None
    if isinstance(raw_ts, (int, float)):
        # Telegram/WhatsApp encode date as epoch seconds; coerce so all
        # downstream sorts work on ISO strings.
        try:
            raw_ts = datetime.fromtimestamp(
                float(raw_ts), tz=timezone.utc
            ).isoformat()
        except (ValueError, OSError, OverflowError):
            return None
    ts = str(raw_ts)

    # ── id (stable across re-ingest) ─────────────────────────────────────
    raw_id = (
        obj.get("id")
        or obj.get("message_id")
        or obj.get("messageId")
        or obj.get("update_id")
        or obj.get("updateId")
    )
    if raw_id is None:
        raw_id = f"{provider}:{channel_id}:{ts}"
    eid = f"{provider}:{channel_id}:{raw_id}"

    # ── direction ────────────────────────────────────────────────────────
    direction = obj.get("direction")
    if direction not in ("in", "out"):
        if obj.get("role") == "assistant" or obj.get("from_bot") is True:
            direction = "out"
        elif obj.get("from") or obj.get("sender") or obj.get("user"):
            direction = "in"
        else:
            direction = "in"

    # ── body ─────────────────────────────────────────────────────────────
    body = obj.get("text") or obj.get("body") or obj.get("message")
    if body is None:
        content = obj.get("content")
        if isinstance(content, str):
            body = content
        elif isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "text":
                    body = c.get("text") or ""
                    if body:
                        break
    if body is not None:
        body = str(body)

    # ── sender ───────────────────────────────────────────────────────────
    sender_block = obj.get("from") or obj.get("sender") or obj.get("user") or {}
    if not isinstance(sender_block, dict):
        sender_block = {}
    sender_id = (
        obj.get("sender_id")
        or sender_block.get("id")
        or obj.get("user_id")
        or channel_id
    )
    sender_name = (
        obj.get("sender_name")
        or sender_block.get("username")
        or sender_block.get("first_name")
        or sender_block.get("name")
    )

    return {
        "id": eid,
        "agent_id": "main",
        "provider": provider,
        "channel_id": str(channel_id),
        "sender_id": str(sender_id) if sender_id is not None else None,
        "sender_name": sender_name,
        "body": (body[:4000] if body else None),
        "ts": ts,
        "direction": direction,
        "session_key": obj.get("session_id") or obj.get("session_key"),
        # raw_blob carries the full source line. ``ingest_channel_event``
        # flattens this dict into the events-table ``data`` blob so the
        # Brain feed renders the same fields the per-channel detail view
        # has — single source of truth, no drift.
        "raw_blob": obj,
    }


def sync_channel_messages(config: dict, state: dict, paths: dict) -> int:
    """Tail each ``~/.openclaw/<channel>/*.jsonl`` and ingest both events
    + channel_messages rows into local DuckDB.

    Returns the number of NEW rows ingested this cycle. Idempotent — the
    PRIMARY KEY on each table absorbs replays. Per-file offsets live in
    ``state["last_channel_offsets"]`` so we don't re-scan from byte zero
    on every cycle.
    """
    _record_sync_progress("channel_messages", 0)
    from clawscope import local_store

    openclaw_root = Path(_get_openclaw_dir())
    offsets: dict = state.setdefault("last_channel_offsets", {})
    store = local_store.get_store()
    node_id = config["node_id"]
    total = 0

    for provider in _CHANNEL_DIRS:
        if total >= MAX_EVENTS_PER_CYCLE:
            break
        channel_dir = openclaw_root / provider
        if not channel_dir.is_dir():
            continue
        for fpath in _list_channel_transcripts(str(channel_dir)):
            if total >= MAX_EVENTS_PER_CYCLE:
                break
            fname = os.path.basename(fpath)
            # Strip both .jsonl and any .reset.<ts> suffix to get the
            # canonical chat_id (== filename stem). Telegram writes
            # ``<chat_id>.jsonl``; archived resets share the same chat_id.
            channel_id = fname.split(".jsonl", 1)[0]
            offset_key = f"{provider}/{fname}"
            offset = int(offsets.get(offset_key, 0))
            channel_batch: list[dict] = []

            try:
                with open(fpath, "r", errors="replace") as f:
                    f.seek(0, 2)
                    size = f.tell()
                    if offset > size:
                        # File was rotated/truncated — restart from byte 0
                        # rather than skip silently. DuckDB PK dedupes
                        # any replayed messages on the upstream id.
                        offset = 0
                    f.seek(offset)
                    for raw in f:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            obj = json.loads(raw)
                        except Exception:
                            continue
                        ch = _parse_channel_event(
                            obj, provider=provider, channel_id=channel_id
                        )
                        if ch is None:
                            continue
                        channel_batch.append(ch)
                        if len(channel_batch) >= BATCH_SIZE:
                            break
                    offsets[offset_key] = f.tell()
            except OSError as e:
                log.warning(
                    "channel sync error (%s/%s): %s", provider, fname, e
                )
                continue

            # Issue #1220: single chokepoint writes channel_messages +
            # events atomically per row. Replaces the prior split-write
            # that batched events through ingest_many() and then looped
            # ingest_channel_message() afterward — the two writers used
            # to drift any time the projection logic was touched on one
            # side and not the other (#1212 P0). Per-row try/except so
            # a single malformed row can't take down the whole batch.
            ingested = 0
            for ch in channel_batch:
                try:
                    store.ingest_channel_event(ch, node_id=node_id)
                    ingested += 1
                except Exception as e:
                    log.debug(
                        "channel_event ingest skipped (%s/%s): %s",
                        provider, fname, e,
                    )
            total += ingested

    _record_sync_progress("channel_messages", total, total)
    return total


# ── Sync: logs (full lines, encrypted) ────────────────────────────────────────


def sync_logs(config: dict, state: dict, paths: dict) -> int:
    # Skipped when sync is paused (expired trial). Offsets persist so
    # nothing is lost on resume.
    log_dir = paths["log_dir"]
    api_key = config["api_key"]
    enc_key = config.get("encryption_key")
    node_id = config["node_id"]
    offsets: dict = state.setdefault("last_log_offsets", {})
    total = 0

    log_files = sorted(glob.glob(os.path.join(log_dir, "openclaw-*.log")))[-5:]
    for fpath in log_files:
        fname = os.path.basename(fpath)
        offset = offsets.get(fname, 0)
        entries: list[dict] = []

        try:
            with open(fpath, "r", errors="replace") as f:
                f.seek(0, 2)
                size = f.tell()
                if offset > size:
                    offset = 0
                f.seek(offset)
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        obj = {"raw": raw}
                    entries.append(obj)
                    # Gap #2680: project session-correlatable gateway LOG
                    # records into the local DuckDB events table so the
                    # structured log fields (hostname / agent_id / channel)
                    # are queryable per-session. This is OPPORTUNISTIC and
                    # MUST NOT change the cloud-stream path below (entries /
                    # _flush_log_batch stay as-is) and MUST never raise — the
                    # store may be read-only / _ProxyStore in some daemon
                    # states, hence the broad try/except.
                    try:
                        sid = (
                            obj.get("session_id")
                            if isinstance(obj, dict)
                            else None
                        )
                        if sid:
                            from clawscope import local_store as _ls
                            store = _ls.get_store()
                            ev_ts = (
                                obj.get("time")
                                or obj.get("ts")
                                or datetime.now(timezone.utc).isoformat()
                            )
                            meta = obj.get("_meta")
                            level = (
                                meta.get("logLevelName")
                                if isinstance(meta, dict)
                                else None
                            )
                            eid = "openclaw-log:%s:%s:%s" % (
                                fname, offset, len(entries),
                            )
                            store.ingest({
                                "id": eid,
                                "node_id": node_id,
                                "agent_type": "openclaw",
                                "agent_id": obj.get("agent_id") or "main",
                                "session_id": str(sid),
                                "event_type": "log",
                                "ts": str(ev_ts),
                                "data": {
                                    "kind": "gateway_log",
                                    "hostname": obj.get("hostname"),
                                    "agent_id": obj.get("agent_id"),
                                    "channel": obj.get("channel"),
                                    "message": obj.get("message"),
                                    "level": level,
                                },
                            })
                    except Exception as _le:
                        log.debug(
                            "sync_logs local event ingest (non-fatal): %s",
                            _le,
                        )
                    if len(entries) >= BATCH_SIZE:
                        total += len(entries)
                        entries = []
                offsets[fname] = f.tell()

            if entries:
                total += len(entries)

        except Exception as e:
            log.warning(f"Log sync error ({fname}): {e}")

    return total


# ── Voice/realtime lifecycle event ingest from gateway logs ──────────────────
#
# OpenClaw emits structured JSONL lifecycle records for Talk, realtime voice,
# and managed-room activity through the standard gateway log pipeline.  The
# records carry event_type, mode, transport, provider, and size/timing fields.
# sync_logs() already reads the same files for cloud-sync but never writes them
# to local DuckDB.  This function runs without _sync_allowed() so voice events
# land locally even when cloud sync is paused or the user is on the free tier.
# Ref: docs/logging.md §"File logs (JSONL)" — Talk/realtime/managed-room records.

_VOICE_EVENT_TYPE_PREFIXES = ("talk.", "realtime.", "voice.", "managed_room.")


def _is_voice_lifecycle_record(obj: dict) -> bool:
    et = obj.get("event_type") or obj.get("type")
    return isinstance(et, str) and any(
        et.startswith(p) for p in _VOICE_EVENT_TYPE_PREFIXES
    )


def sync_voice_log_events(config: dict, state: dict, paths: dict) -> int:
    """Tail gateway log files for voice/realtime lifecycle records and ingest
    them into the local DuckDB events table.

    Uses 'last_voice_log_offsets' in state as its own byte-offset cursor,
    independent of sync_logs.  Returns the count of rows ingested.
    """
    import hashlib as _hashlib

    log_dir = paths.get("log_dir", "")
    if not log_dir:
        return 0
    node_id = config.get("node_id", "")
    if not node_id:
        return 0
    offsets: dict = state.setdefault("last_voice_log_offsets", {})

    rows: list[dict] = []
    log_files = sorted(glob.glob(os.path.join(log_dir, "openclaw-*.log")))[-5:]
    for fpath in log_files:
        fname = os.path.basename(fpath)
        offset = offsets.get(fname, 0)
        try:
            with open(fpath, "r", errors="replace") as f:
                f.seek(0, 2)
                size = f.tell()
                if offset > size:
                    offset = 0
                f.seek(offset)
                for raw in f:
                    stripped = raw.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except Exception:
                        continue
                    if not _is_voice_lifecycle_record(obj):
                        continue
                    et = obj.get("event_type") or obj.get("type") or "voice.unknown"
                    ts = (
                        obj.get("timestamp")
                        or obj.get("ts")
                        or obj.get("time")
                        or ""
                    )
                    if not ts:
                        continue
                    session_id = obj.get("session_id") or obj.get("session") or None
                    raw_id = ":".join(
                        [node_id, fname, str(ts), str(et), str(session_id or "")]
                    )
                    row_id = _hashlib.sha256(raw_id.encode()).hexdigest()[:32]
                    rows.append({
                        "id":         row_id,
                        "node_id":    node_id,
                        "agent_type": "openclaw",
                        "agent_id":   obj.get("agent_id") or "main",
                        "session_id": session_id,
                        "event_type": et,
                        "ts":         ts,
                        "data":       json.dumps({
                            "mode":        obj.get("mode"),
                            "transport":   obj.get("transport"),
                            "provider":    obj.get("provider"),
                            "duration_ms": obj.get("duration_ms"),
                            "size_bytes":  obj.get("size_bytes") or obj.get("size"),
                        }, separators=(",", ":")),
                    })
                offsets[fname] = f.tell()
        except Exception as _e:
            log.debug("sync_voice_log_events read error (%s): %s", fname, _e)

    if not rows:
        return 0
    try:
        from clawscope import local_store as _ls
        _ls.get_store().ingest_many(rows)
    except Exception as _e:
        log.debug("sync_voice_log_events local ingest failed (non-fatal): %s", _e)
        return 0
    return len(rows)


def sync_intercepted_events(config: dict, state: dict, paths: dict) -> int:
    """Tail ~/.openclaw/clawscope-intercepted.jsonl and ingest external_api_call
    rows into the local DuckDB store. Uses a byte-offset cursor in state so
    only new lines are read each tick. Returns the number of rows ingested."""
    openclaw_dir = paths.get("openclaw_dir", str(Path.home() / ".openclaw"))
    fpath = Path(openclaw_dir) / "clawscope-intercepted.jsonl"
    if not fpath.exists():
        return 0
    node_id = config.get("node_id", "")
    offset_key = "last_intercepted_offset"
    offset = state.get(offset_key, 0)
    ingested = 0
    try:
        from clawscope import local_store as _ls
        store = _ls.get_store()
        with open(fpath, "r", errors="replace") as f:
            f.seek(0, 2)
            size = f.tell()
            if offset > size:
                offset = 0
            f.seek(offset)
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except Exception:
                    continue
                _evt = ev.get("type")
                if _evt in ("external_api_call", "llm_call"):
                    # llm_call carries cost/tokens/model + provider; normalise
                    # provider→host so both event types share external_api_calls
                    # (the out-loop card then shows real per-source $ spend).
                    if _evt == "llm_call" and not ev.get("host"):
                        ev["host"] = ev.get("provider") or ""
                    try:
                        store.ingest_external_call(ev, node_id)
                        ingested += 1
                    except Exception as _ie:
                        log.debug("ingest_external_call failed: %s", _ie)
            state[offset_key] = f.tell()
    except Exception as e:
        log.warning("sync_intercepted_events error: %s", e)
    return ingested


def _flush_log_batch(
    entries: list, fname: str, api_key: str, enc_key: str | None, node_id: str
) -> None:
    payload = {"log_file": fname, "node_id": node_id, "lines": entries}
    if enc_key:
        _post(
            "/ingest/logs",
            {
                "node_id": node_id,
                "encrypted": True,
                "blob": encrypt_payload(payload, enc_key),
            },
            api_key,
        )
    else:
        _post("/ingest/logs", payload, api_key)


# ── Heartbeat ─────────────────────────────────────────────────────────────────


# Agent-install detection (cloud bug fix 2026-05-18). Cloud Run pods can't
# stat the user's home directory to decide whether OpenClaw / NemoClaw exists
# — they were hard-coding `no_agent=True` in a shim, which made the cloud
# "no agent detected" empty-state lie for every user. The daemon already
# knows (install.sh writes the same paths it checks), so we ride the answer
# up on the heartbeat envelope and the cloud aggregates across the user's
# fleet (ANY node with openclaw_detected → user has openclaw).
#
# Mirrors ``dashboard.detect_agent_install`` deliberately rather than
# importing dashboard.py: the daemon process must stay lean (importing
# dashboard pulls in Flask + 15k LOC) and these are cheap stat-only checks.
# Cached for ``_AGENT_INSTALL_TTL_SEC`` (60s) — heartbeats fire every 30s
# (FAST) or 60s (SLOW) so a 60s cache halves the syscalls without making
# the signal stale.
_AGENT_INSTALL_TTL_SEC = 60
_agent_install_cache: dict = {"ts": 0.0, "value": None}


# ClawScope creates ~/.openclaw/workspace as a scratch dir on startup (it drops
# .clawmetry-fleet.db / .clawmetry-metrics.json there), so the mere existence of
# ~/.openclaw is NOT evidence OpenClaw is installed — that bare-dir heuristic
# false-positived "openclaw_detected" on a machine where OpenClaw was uninstalled
# (verified 2026-05-30). These markers are ClawScope's own; never count them.
_CLAWSCOPE_OWN_FILES = frozenset({".clawmetry-fleet.db", ".clawmetry-metrics.json"})


def _openclaw_gateway_running() -> bool:
    """True only if the OpenClaw gateway is actually live (pid alive or the
    JSON-RPC port is listening). Stat + a 200ms localhost probe; never raises."""
    home = os.environ.get("OPENCLAW_HOME") or os.path.expanduser("~/.openclaw")
    pid_file = os.path.join(home, "gateway", "gateway.pid")
    try:
        if os.path.exists(pid_file):
            with open(pid_file) as fh:
                pid = int((fh.read() or "0").strip())
            if pid > 0:
                os.kill(pid, 0)  # raises if the process is gone
                return True
    except (OSError, ValueError):
        pass
    try:
        import socket as _sock
        s = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        s.settimeout(0.2)
        rc = s.connect_ex(("127.0.0.1", 18789))
        s.close()
        if rc == 0:
            return True
    except Exception:
        pass
    return False


def _should_dedupe_gateway_metric(prev: dict | None, curr: dict) -> bool:
    """Return True when *curr* is close enough to *prev* that we should skip
    the write. The five-minute time window is enforced by the caller — this
    helper just answers the value-similarity question.
    """
    if not isinstance(prev, dict):
        return False
    # PID changed → gateway restarted; always write.
    if prev.get("pid") != curr.get("pid"):
        return False
    prev_rss = prev.get("rss_mb")
    curr_rss = curr.get("rss_mb")
    if prev_rss is None or curr_rss is None:
        # Vitals went missing/recovered → write so the gap is visible.
        return prev_rss == curr_rss
    if abs(float(curr_rss) - float(prev_rss)) > GATEWAY_METRIC_DEDUP_RSS_TOLERANCE_MB:
        return False
    prev_cpu = prev.get("cpu_pct") or 0.0
    curr_cpu = curr.get("cpu_pct") or 0.0
    if abs(float(curr_cpu) - float(prev_cpu)) > GATEWAY_METRIC_DEDUP_CPU_TOLERANCE_PCT:
        return False
    return True


def capture_gateway_metric(config: dict) -> bool:
    """Capture one ``gateway.metric`` event into local DuckDB.

    Returns True when a row was written, False when skipped (rate-capped,
    deduped, gateway not running, or any failure).

    Imports ``routes.health.compute_gateway_health`` lazily so the daemon
    doesn't pull the dashboard module graph at import time (the daemon is
    optional; ``routes/`` is a peer of ``clawscope/`` at the repo root).
    """
    global _LAST_GATEWAY_METRIC_TS, _LAST_GATEWAY_METRIC
    now_mono = time.monotonic()
    if (
        _LAST_GATEWAY_METRIC_TS is not None
        and (now_mono - _LAST_GATEWAY_METRIC_TS) < GATEWAY_METRIC_INTERVAL_SEC
    ):
        return False

    try:
        import routes.health as _rh  # late import — daemon is optional
    except Exception as _e:
        log.debug("gateway.metric: cannot import routes.health (%s)", _e)
        return False

    try:
        # Attribute lookup (NOT a bound reference) so tests + future
        # hot-reloads pick up monkeypatched implementations.
        snap = _rh.compute_gateway_health()
    except Exception as _e:
        log.debug("gateway.metric: compute_gateway_health failed (%s)", _e)
        return False

    if not snap or snap.get("status") == "not_running":
        # Skip noise when the gateway isn't found at all.
        _LAST_GATEWAY_METRIC_TS = now_mono
        return False

    curr = {
        "rss_mb":         snap.get("rss_mb"),
        "cpu_pct":        snap.get("cpu_pct"),
        "pid":            snap.get("pid"),
        "uptime_seconds": snap.get("uptime_seconds"),
    }

    # Dedupe within DEDUP_WINDOW: if this sample looks like the last one and
    # we wrote that one less than 5 min ago, skip the write.
    if _LAST_GATEWAY_METRIC is not None:
        elapsed = now_mono - _LAST_GATEWAY_METRIC_TS
        if elapsed < GATEWAY_METRIC_DEDUP_WINDOW_SEC and _should_dedupe_gateway_metric(
            _LAST_GATEWAY_METRIC, curr
        ):
            return False

    try:
        from clawscope import local_store as _ls
        store = _ls.get_store()
        store.ingest({
            "id":         uuid.uuid4().hex,
            "node_id":    config.get("node_id") or "unknown",
            "agent_id":   "openclaw-gateway",
            "agent_type": "openclaw",
            "event_type": "gateway.metric",
            "ts":         datetime.now(timezone.utc).isoformat(),
            "data":       curr,
        })
    except Exception as _e:
        log.debug("gateway.metric: ingest failed (%s)", _e)
        return False

    _LAST_GATEWAY_METRIC_TS = now_mono
    _LAST_GATEWAY_METRIC = curr
    return True


# ── Daemon-collected snapshots ────────────────────────────────────────────────
# Cloud's tabs (Security, Models, Upgrades, Clusters, …) need data the OSS
# routes/* endpoints derive from local state — host filesystem checks,
# `openclaw --version` output, gateway WebSocket, etc. None of that exists
# on Cloud Run. The daemon collects locally and pushes on the heartbeat;
# cloud stores the latest blob per node and serves it via cloud-side
# `/api/<feature>` handlers that mirror the OSS shape.
#
# Each collector caches its result in `_snapshot_cache` so we don't
# recompute every heartbeat (most of these are ~100ms-1s and don't change
# minute-to-minute). Re-collected at the interval below or when missing.

_snapshot_cache: dict = {}            # name → (value, computed_at_unix_ts)
_SNAPSHOT_TTL_SEC = 300               # 5 min — security posture etc.


def _collect_security_posture() -> dict | None:
    """Run OSS `_scan_security_posture()` locally and return its result.

    Imports OSS dashboard.py via importlib so we don't pull the whole Flask
    app into the daemon process. Cached for 5 min — the underlying checks
    are filesystem reads (~50 ms total) but we don't need fresher data than
    that for a posture overview.
    """
    cached = _snapshot_cache.get("security_posture")
    if cached and (time.time() - cached[1]) < _SNAPSHOT_TTL_SEC:
        return cached[0]
    try:
        # Resolve OSS dashboard.py from the installed clawscope package
        # (parent dir holds dashboard.py per setup.py's `py_modules`).
        import clawscope as _cm_pkg
        import importlib.util as _ilu
        oss_dashboard_path = os.path.join(
            os.path.dirname(os.path.dirname(_cm_pkg.__file__)),
            "dashboard.py",
        )
        if not os.path.isfile(oss_dashboard_path):
            return None
        spec = _ilu.spec_from_file_location("_oss_dashboard_for_snapshot", oss_dashboard_path)
        mod = _ilu.module_from_spec(spec)
        # OSS dashboard.py uses sys.modules.setdefault("dashboard", ...) at
        # load — register first so it doesn't KeyError.
        import sys as _sys
        _sys.modules.setdefault("_oss_dashboard_for_snapshot", mod)
        spec.loader.exec_module(mod)
        scan = getattr(mod, "_scan_security_posture", None)
        if not scan:
            return None
        result = scan()
        _snapshot_cache["security_posture"] = (result, time.time())
        return result
    except Exception as e:
        log.warning(f"_collect_security_posture failed: {e}")
        return None


# Tool-name classifiers for `_collect_activity_counters_today` (issue #1652).
# Mirrors the lower-cased substring match used by `routes/brain.py::tool_to_type`
# so the heartbeat counters line up with the same buckets the OSS Brain page
# would show. Centralised here so the daemon doesn't have to import routes.
def _classify_tool_name(name: str) -> str:
    """Return the activity bucket for a tool ``name``. One of:
    ``exec``, ``browser``, ``other``. Lower-cased before matching."""
    tn = (name or "").lower()
    if not tn:
        return "other"
    if tn in ("exec", "process") or "shell" in tn or "bash" in tn:
        return "exec"
    if "browser" in tn:
        return "browser"
    return "other"


# Plaintext message-class events (issue #1652). These are the v3 + legacy
# event types that count as "the agent did one round-trip with the user or
# the model". Match the dedup set in `local_store.query_aggregates`.
_MESSAGE_EVENT_TYPES_TODAY = (
    "message", "prompt.submitted", "model.completed",
)


def _today_start_iso_utc() -> str:
    """Midnight-UTC of the current day as ISO-8601, suitable for the
    ``events.ts`` VARCHAR column's lexical ordering (UTC ISO sorts correctly
    as strings)."""
    now = datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.isoformat()


def _outcomes_slice_for_snapshot(runtime: str | None = None) -> dict:
    """Outcome roll-up (1d) for the Overview tile on the hosted dashboard.

    Mirrors ``routes/sessions.api_outcomes`` (``query_outcomes`` then
    ``aggregate_outcomes``) so the cloud can render the tile from the snapshot
    instead of an empty /api/outcomes. ``runtime`` scopes to one runtime
    (session_id prefix) for the per-runtime breakdown. Best-effort; ``{}`` on
    any error so the snapshot never fails.
    """
    try:
        from clawscope import local_store as _ls_oc
        from clawscope.outcome_classifier import aggregate_outcomes
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        since = (_dt.now(_tz.utc) - _td(days=1)).isoformat().replace("+00:00", "Z")
        rows = _ls_oc.get_store().query_outcomes(
            agent_type="openclaw", since=since, runtime=runtime, limit=1000) or []
        agg = aggregate_outcomes(rows)
        agg["window"] = "1d"
        return agg
    except Exception as e:
        log.debug("snapshot: outcomes slice failed: %s", e)
        return {}


def _collect_activity_counters_today(runtime: str | None = None) -> dict | None:
    """Plaintext activity counters for the heartbeat envelope (issue #1652).

    ``runtime`` (optional): scope the counts to one runtime (session_id prefix,
    e.g. "openclaw", "codex"). None / "all" = node-wide. Used to build the
    per-runtime breakdown so the Overview cards re-scope with the runtime switcher.

    Cloud has no plaintext source for real exec/tool-call activity counts —
    sessions + nodes.metadata carry version/health bits but no per-day
    counters, and the brain cache push is encrypted (cloud can't read it).
    This helper aggregates COUNTS (not session content) from the local
    DuckDB events table for today UTC, so cloud's Flow Exec modal (#953)
    and adjacent surfaces (#967 messages, #968 browser) can swap from the
    session-liveness proxy to real numbers in their next iteration.

    Returns a dict with five integer fields (all >= 0):

      * ``tool_calls_today`` — every tool invocation (exec + browser + other)
      * ``exec_calls_today`` — subset whose name classifies as shell/bash/exec
      * ``browser_actions_today`` — subset whose name contains ``browser``
      * ``unique_tools_today`` — count of distinct tool names invoked today
      * ``messages_today`` — count of ``message`` / ``prompt.submitted`` /
        ``model.completed`` events today

    Best-effort: returns ``None`` if local_store isn't importable or the
    underlying read raises — heartbeat MUST succeed even if counters fail.
    Why plaintext is OK: these are aggregates, not session content.
    No PII risk — same trust model as the existing `local_store_size_mb`.
    """
    try:
        from clawscope import local_store
        store = local_store.get_store()
    except Exception:
        return None

    try:
        since = _today_start_iso_utc()

        # Tool calls: re-use the per-invocation reader so we count once
        # per ACTUAL tool call, not once per row (an assistant message
        # carrying 3 toolMetas yields 3 invocations, not 1).
        try:
            invs = store.query_tool_call_invocations(
                since=since, runtime=runtime, limit=200_000)
        except Exception:
            invs = []
        tool_calls = 0
        exec_calls = 0
        browser_actions = 0
        unique_names: set[str] = set()
        for row in invs:
            name = row.get("name") if isinstance(row, dict) else None
            if not isinstance(name, str) or not name:
                continue
            tool_calls += 1
            unique_names.add(name.lower())
            bucket = _classify_tool_name(name)
            if bucket == "exec":
                exec_calls += 1
            elif bucket == "browser":
                browser_actions += 1

        # Messages: count rows directly via query_events. We don't dedup the
        # assistant/model.completed twin here — message counts are a coarse
        # "did the agent talk today" signal and the dedupe would obscure
        # legitimately distinct prompt.submitted rows. Cloud uses this as a
        # heartbeat liveness proxy, not a billing aggregate.
        messages_today = 0
        for et in _MESSAGE_EVENT_TYPES_TODAY:
            try:
                rows = store.query_events(
                    event_type=et, since=since, runtime=runtime, limit=100_000,
                )
            except Exception:
                continue
            messages_today += len(rows)

        return {
            "tool_calls_today":      int(tool_calls),
            "exec_calls_today":      int(exec_calls),
            "browser_actions_today": int(browser_actions),
            "unique_tools_today":    int(len(unique_names)),
            "messages_today":        int(messages_today),
        }
    except Exception as e:
        log.debug("_collect_activity_counters_today failed: %s", e)
        return None


# Adaptive heartbeat: the most recent /ingest/heartbeat response body so the
# main loop (and tests) can derive the next sleep interval without changing
# `send_heartbeat`'s `bool` return type (callers in tests assert `is True`).
# `None` when no successful heartbeat has been received yet OR after a 5xx.
_LAST_HEARTBEAT_RESPONSE: dict | None = None


def cron_schedule_to_cli_args(schedule):
    """Translate a schedule dict into ``openclaw cron add/edit`` flags.

    Canonical home for the translation so both the daemon relay action
    (``_action_cron_create``) and the local HTTP handlers (routes/crons.py)
    share one implementation. Accepts the on-disk shapes:
      {"kind":"cron","expr":"37 9-21 * * *","tz":"Europe/Berlin"}
      {"kind":"every","everyMs":3600000} | {"kind":"interval","interval":"1h"}
      {"kind":"at","atMs":...} | {"kind":"at","at":"2026-01-01T09:00:00Z"}
    Returns (args_list, error_str); error_str non-empty on unsupported input.
    """
    if not isinstance(schedule, dict):
        return [], "schedule must be an object"
    kind = schedule.get("kind", "")
    if kind == "cron":
        expr = schedule.get("expr") or schedule.get("cron") or ""
        if not expr:
            return [], "cron schedule missing 'expr'"
        args = ["--cron", str(expr)]
        if schedule.get("tz"):
            args += ["--tz", str(schedule["tz"])]
        return args, ""
    if kind in ("every", "interval"):
        if schedule.get("interval"):
            return ["--every", str(schedule["interval"])], ""
        ms = schedule.get("everyMs")
        if ms:
            try:
                mins = int(ms) // 60000
                if mins >= 60 and mins % 60 == 0:
                    return ["--every", "%dh" % (mins // 60)], ""
                return ["--every", "%dm" % max(1, mins)], ""
            except (TypeError, ValueError):
                pass
        return [], "interval schedule missing 'interval'/'everyMs'"
    if kind == "at":
        when = schedule.get("at")
        if not when and schedule.get("atMs"):
            try:
                when = datetime.fromtimestamp(
                    int(schedule["atMs"]) / 1000, tz=timezone.utc
                ).isoformat()
            except Exception:
                when = None
        if not when:
            return [], "at schedule missing 'at'/'atMs'"
        args = ["--at", str(when)]
        if schedule.get("tz"):
            args += ["--tz", str(schedule["tz"])]
        return args, ""
    return [], "unsupported schedule kind: %r" % kind


CRON_STATE_HEARTBEAT_SEC = 300  # 5 minutes


def _openclaw_state_sqlite() -> Path:
    """Path to OpenClaw v2026.6.5+ consolidated state DB."""
    return Path(_get_openclaw_dir()) / "state" / "openclaw.sqlite"


def _load_jobs_from_state_sqlite() -> list | None:
    """Read cron job definitions from OpenClaw v2026.6.5+ state/openclaw.sqlite.

    Returns a list of job dicts in the same shape as the legacy jobs.json
    ``jobs`` array, or None when the DB is absent or unreadable.
    """
    db = _openclaw_state_sqlite()
    if not db.exists():
        return None
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute("SELECT job_json, state_json FROM cron_jobs").fetchall()
        finally:
            conn.close()
        jobs: list = []
        for job_json_str, state_json_str in rows:
            try:
                j = json.loads(job_json_str) if job_json_str else {}
            except Exception:
                continue
            if not isinstance(j, dict):
                continue
            try:
                j_state = json.loads(state_json_str) if state_json_str else {}
            except Exception:
                j_state = {}
            # Merge runtime state into top-level dict to match flat-file shape
            if isinstance(j_state, dict) and j_state and "state" not in j:
                j["state"] = j_state
            jobs.append(j)
        return jobs
    except Exception as e:
        log.debug("sync_crons: SQLite fallback load error: %s", e)
        return None


def sync_crons(config: dict, state: dict, paths: dict) -> int:
    """Sync cron job definitions to cloud.

    Skipped when the cloud has flagged this account's sync as paused (e.g.
    expired trial). Heartbeats keep firing so we detect upgrade.

    Dedup strategy (issue #599): emit a cron_state event per job only when the
    per-job state hash differs from the last emission, OR when the heartbeat
    interval (CRON_STATE_HEARTBEAT_SEC) has elapsed since the last emission
    for that job. Dedup tracking is persisted in the sync state dict so it
    survives daemon restarts.
    """
    _record_sync_progress("crons", 0)
    api_key = config["api_key"]
    node_id = config["node_id"]
    last_hash = state.get("cron_hash", "")
    # Per-job dedup tracking: job_id -> [sha1_hash, last_emit_unix_ts]
    # Stored as list (not tuple) because JSON round-trip turns tuples into lists.
    job_dedup: dict = state.setdefault("cron_state_dedup", {})

    # Find cron jobs.json; fall back to state/openclaw.sqlite for OpenClaw v2026.6.5+
    Path.home()
    cron_candidates = [
        Path(_get_openclaw_dir()) / "cron" / "jobs.json",
        Path(_get_openclaw_dir()) / "agents" / "main" / "cron" / "jobs.json",
    ]
    cron_file = next((str(p) for p in cron_candidates if p.exists()), None)
    _sqlite_jobs: list | None = None
    if not cron_file:
        _sqlite_jobs = _load_jobs_from_state_sqlite()
        if _sqlite_jobs is None:
            _record_sync_progress("crons", 0, 0)  # terminal: no cron file, nothing to sync
            return 0

    try:
        import hashlib

        if _sqlite_jobs is not None:
            jobs = _sqlite_jobs
            h, file_unchanged = "", False
        else:
            raw = open(cron_file, "rb").read()
            h = hashlib.md5(raw).hexdigest()
            file_unchanged = h == last_hash
            data = json.loads(raw)
            jobs = data.get("jobs", []) if isinstance(data, dict) else data

        now_ts = time.time()
        events = []
        emitted_job_ids: list = []
        for j in jobs:
            sched = j.get("schedule", {}) or {}
            kind = sched.get("kind", "")
            # OpenClaw's on-disk schedule shapes:
            #   {"kind":"cron","expr":"37 9-21 * * *","tz":"..."}
            #   {"kind":"every","everyMs":3600000} | {"kind":"interval","interval":"1h"}
            #   {"kind":"at","atMs":...} | {"kind":"at","at":"..."}
            # The cron field is `expr`, NOT `cron` -- reading the wrong name
            # produced an empty string that collapsed to `{}` in the UI.
            if kind == "cron":
                expr = sched.get("expr") or sched.get("cron") or ""
            elif kind in ("interval", "every"):
                expr = str(sched.get("interval") or sched.get("everyMs") or "")
            elif kind == "at":
                expr = f"at {sched.get('at') or sched.get('atMs') or ''}"
            else:
                expr = ""
            job_state = j.get("state", {})
            job_id = j.get("id", "")
            event_data = {
                "job_id": job_id,
                "name": j.get("name", ""),
                "enabled": j.get("enabled", True),
                "expr": expr,
                "schedule": sched,
                "task": (j.get("task") or "")[:200],
                "state": {
                    "lastStatus": job_state.get("lastStatus"),
                    "lastRunAtMs": job_state.get("lastRunAtMs"),
                    "nextRunAtMs": job_state.get("nextRunAtMs"),
                    "lastDurationMs": job_state.get("lastDurationMs"),
                    "lastError": job_state.get("lastError"),
                    "consecutiveFailures": job_state.get("consecutiveFailures"),
                },
            }

            # Dedup: sha1 over the full event payload with sorted keys so the
            # hash is stable across poll iterations when nothing changed.
            job_hash = hashlib.sha1(
                json.dumps(event_data, sort_keys=True).encode("utf-8")
            ).hexdigest()
            prev = job_dedup.get(job_id) or [None, 0.0]
            prev_hash = prev[0] if len(prev) >= 1 else None
            prev_ts = prev[1] if len(prev) >= 2 else 0.0
            changed = job_hash != prev_hash
            stale = (now_ts - float(prev_ts or 0.0)) >= CRON_STATE_HEARTBEAT_SEC
            if not changed and not stale:
                continue

            events.append(
                {
                    "type": "cron_state",
                    "session_id": "",
                    "data": event_data,
                }
            )
            emitted_job_ids.append((job_id, job_hash))

            # Local-store write-through (epic #964 / DuckDB MOAT). Mirrors
            # what we just emitted to cloud — the dashboard's
            # /api/local/* path reads from `crons` table directly so this
            # has to land BEFORE cloud sync acks. Failures are logged
            # but non-fatal: legacy gateway-fetch path still works.
            try:
                from clawscope import local_store as _ls
                _ls.get_store().ingest_cron({
                    "cron_id":     job_id,
                    "agent_type":  "openclaw",
                    "name":        j.get("name", ""),
                    # Persist the FULL structured schedule (not the lossy
                    # flattened expr) so the dashboard's formatSchedule +
                    # next-fire predictor get {kind,expr,tz} back. Readers
                    # (_row_to_cron_job / _build_crons_cache_pushes) json.loads
                    # it to a dict. A bare expr string here is what made the
                    # schedule render as `{}`.
                    "schedule":    json.dumps(sched) if sched else "",
                    "enabled":     bool(j.get("enabled", True)),
                    "last_run_at": str(job_state.get("lastRunAtMs") or ""),
                    "last_status": str(job_state.get("lastStatus") or ""),
                    "next_run_at": str(job_state.get("nextRunAtMs") or ""),
                    # All other freeform fields go into the BLOB
                    "task":        (j.get("task") or "")[:500],
                    "lastDurationMs":      job_state.get("lastDurationMs"),
                    "lastError":           job_state.get("lastError"),
                    "consecutiveFailures": job_state.get("consecutiveFailures"),
                })
            except Exception as _e:
                log.debug("local_store: ingest_cron failed for %s: %s",
                          job_id, _e)

        if events:
            _post("/api/ingest", {"events": events, "node_id": node_id}, api_key)
            # Only record new hashes/timestamps after the POST succeeds so a
            # transient ingest failure re-emits next cycle.
            for job_id, job_hash in emitted_job_ids:
                job_dedup[job_id] = [job_hash, now_ts]
            state["cron_hash"] = h
            _record_sync_progress("crons", len(events), len(events))
            return len(events)
        elif not file_unchanged:
            # File mtime/content changed but every job was deduped — still
            # record the new file hash so we don't re-parse it next tick.
            state["cron_hash"] = h
    except Exception as e:
        log.warning(f"Cron sync error: {e}")
    _record_sync_progress("crons", 0, 0)
    return 0


# ── Cron-run JSONL → DuckDB ingest (issue #605 DuckDB follow-up) ─────────
#
# OpenClaw's cron writer appends one JSON record per run to
# ``~/.openclaw/cron/runs/<jobId>.jsonl``. PR #1147 had the dashboard route
# parse those files on every request; this helper moves the parse into the
# sync daemon so the API can read from columnar DuckDB instead.
#
# Per-file offset tracking lives under ``state["cron_run_offsets"]`` so the
# daemon only re-reads new bytes each cycle. Offsets that point past the
# current file size (post-rotation, truncation) reset to 0 — the
# ``INSERT OR IGNORE`` on the cron_runs table makes the catch-up scan a
# no-op for already-stored rows.
#
# The function is deliberately resilient: any per-file or per-line failure
# is logged at debug level and skipped, never raised. ClawScope is
# read-only-by-default; a malformed cron jsonl line must not break the
# rest of the sync cycle.


def _cron_run_dirs() -> list[Path]:
    """Candidate ``cron/runs`` directories, in resolution order. Mirrors
    ``routes/crons.py:_resolve_cron_runs_jsonl`` so the daemon picks up the
    same files the API would have read.
    """
    roots: list[str] = []
    data_dir = os.environ.get("OPENCLAW_DATA_DIR", "").strip()
    if data_dir:
        roots.append(os.path.expanduser(data_dir))
    home = os.environ.get("OPENCLAW_HOME", "").strip()
    if home:
        roots.append(os.path.expanduser(home))
    roots.append(_get_openclaw_dir())
    roots.append(os.path.expanduser("~/.clawdbot"))
    out: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        p = Path(r) / "cron" / "runs"
        rp = str(p)
        if rp in seen:
            continue
        seen.add(rp)
        if p.exists() and p.is_dir():
            out.append(p)
    return out


def _parse_cron_run_line(line: str, job_id: str, node_id: str) -> dict | None:
    """Parse one JSONL line into the ``LocalStore.ingest_cron_run`` shape.

    Returns ``None`` on malformed JSON or non-dict payloads. The local
    store dedups by ``id``; when the writer didn't supply one we
    synthesise it from ``job_id`` + ``started_at`` so re-reads remain
    idempotent.
    """
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    # Field-name normalisation matches the older
    # ``routes/crons.py:_read_cron_run_lines`` so OpenClaw writers shipped
    # by every gateway version round-trip cleanly.
    started_at = (
        obj.get("started_at")
        or obj.get("startedAt")
        or obj.get("ts")
        or obj.get("timestamp")
    )
    ended_at = obj.get("ended_at") or obj.get("endedAt")
    duration_ms = obj.get("duration_ms") or obj.get("durationMs") or obj.get("duration")
    status = obj.get("status") or obj.get("result") or "unknown"
    err = obj.get("error") or obj.get("err") or obj.get("error_message") or ""
    if err and not isinstance(err, str):
        err = str(err)
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    token_count = (
        obj.get("token_count")
        or obj.get("tokens")
        or (usage.get("total_tokens") if isinstance(usage, dict) else None)
        or (usage.get("totalTokens") if isinstance(usage, dict) else None)
    )
    cost_usd = obj.get("cost_usd") or obj.get("costUsd")
    delivered_at = obj.get("delivered_at") or obj.get("deliveredAt")
    if not delivered_at and isinstance(obj.get("deliveryStatus"), dict):
        delivered_at = obj["deliveryStatus"].get("deliveredAt")
    next_run_at = (
        obj.get("next_run_at")
        or obj.get("nextRunAt")
        or obj.get("nextRunAtMs")
    )
    # Coerce timestamps to ISO strings — the DuckDB column is VARCHAR
    # because the gateway writer hasn't been consistent about epoch-ms
    # vs ISO-8601 (issue #605 has examples of both). Keeping the column
    # opaque lets us re-parse on read without a schema change.
    def _norm_ts(v: Any) -> str | None:
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return str(int(v))
        return str(v)
    rid = obj.get("id") or obj.get("run_id") or obj.get("runId")
    if not rid:
        rid = f"{job_id}:{_norm_ts(started_at) or ''}"
    run = {
        "id": str(rid),
        "node_id": node_id,
        "job_id": job_id,
        "agent_type": "openclaw",
        "started_at": _norm_ts(started_at),
        "ended_at": _norm_ts(ended_at),
        "duration_ms": duration_ms,
        "status": str(status) if status is not None else None,
        "error_message": err,
        "token_count": token_count,
        "cost_usd": cost_usd,
        "delivered_at": _norm_ts(delivered_at),
        "next_run_at": _norm_ts(next_run_at),
        "raw_jsonl_line": line[:8000],
        # Preserve the freeform payload (usage dict, gateway extras) so
        # ``query_cron_runs`` callers can introspect input/output token
        # splits without losing fidelity.
        "usage": usage,
    }
    return run


def _sync_cron_runs_from_state_sqlite(config: dict, state: dict, store) -> int:
    """Ingest new cron_run_logs rows from OpenClaw v2026.6.5+ state/openclaw.sqlite.

    Uses rowid as an append-only cursor (persisted in
    state["cron_sqlite_run_last_rowid"]) so each daemon cycle only processes
    rows it hasn't seen yet. Returns the count of newly ingested rows.
    """
    db = _openclaw_state_sqlite()
    if not db.exists():
        return 0
    node_id = config.get("node_id", "") if isinstance(config, dict) else ""
    last_rowid = int(state.get("cron_sqlite_run_last_rowid", 0))
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                "SELECT rowid, entry_json FROM cron_run_logs"
                " WHERE rowid > ? ORDER BY rowid",
                (last_rowid,),
            ).fetchall()
        finally:
            conn.close()
    except Exception as e:
        log.debug("sync_cron_runs: SQLite fallback error: %s", e)
        return 0
    n_ingested = 0
    max_rowid = last_rowid
    for rowid, entry_json_str in rows:
        max_rowid = max(max_rowid, rowid)
        try:
            entry = json.loads(entry_json_str) if entry_json_str else {}
        except Exception:
            continue
        if not isinstance(entry, dict):
            continue
        job_id = str(
            entry.get("job_id") or entry.get("jobId")
            or entry.get("cron_job_id") or entry.get("cronJobId")
            or ""
        )
        run = _parse_cron_run_line(json.dumps(entry), job_id, node_id)
        if run is None:
            continue
        try:
            store.ingest_cron_run(run)
            n_ingested += 1
        except Exception as e_in:
            log.debug(
                "sync_cron_runs: sqlite ingest failed for rowid %d: %s", rowid, e_in
            )
    if max_rowid > last_rowid:
        state["cron_sqlite_run_last_rowid"] = max_rowid
    if n_ingested:
        log.debug("sync_cron_runs: SQLite fallback ingested %d rows", n_ingested)
    return n_ingested


def sync_cron_runs(config: dict, state: dict, paths: dict) -> int:
    """Ingest new lines from ``~/.openclaw/cron/runs/*.jsonl`` into
    ``cron_runs`` in the local DuckDB store.

    Returns the number of rows newly ingested. Idempotent: lines already
    in the table (matched on the synthesised ``id``) are skipped by the
    ``ON CONFLICT DO NOTHING`` clause in ``LocalStore.ingest_cron_run``.
    Per-file byte offsets are persisted in ``state["cron_run_offsets"]``
    so subsequent cycles only read appended bytes.

    Failure modes (all degrade silently):
      * ``local_store`` not importable → return 0, no state mutation.
      * ``~/.openclaw/cron/runs`` missing → return 0.
      * Single file unreadable / line malformed → skip that file/line,
        keep going.
    """
    try:
        from clawscope import local_store as _ls
    except Exception as e:
        log.debug("sync_cron_runs: local_store unavailable: %s", e)
        return 0

    node_id = config.get("node_id", "") if isinstance(config, dict) else ""
    offsets: dict = state.setdefault("cron_run_offsets", {})
    runs_dirs = _cron_run_dirs()
    if not runs_dirs:
        # OpenClaw v2026.6.5+ stores run logs in state/openclaw.sqlite
        try:
            store = _ls.get_store()
        except Exception as e:
            log.debug("sync_cron_runs: get_store failed: %s", e)
            return 0
        return _sync_cron_runs_from_state_sqlite(config, state, store)

    try:
        store = _ls.get_store()
    except Exception as e:
        log.debug("sync_cron_runs: get_store failed: %s", e)
        return 0

    n_ingested = 0
    found_jsonl = False
    for runs_dir in runs_dirs:
        try:
            jsonl_files = sorted(runs_dir.glob("*.jsonl"))
        except OSError:
            continue
        if jsonl_files:
            found_jsonl = True
        for fpath in jsonl_files:
            try:
                job_id = fpath.stem  # filename without ``.jsonl``
                if not job_id:
                    continue
                # Per-file offset key includes the parent dir so two
                # candidate roots don't collide on the same jobId.
                key = f"{runs_dir}/{fpath.name}"
                last_offset = int(offsets.get(key, 0))
                try:
                    size = fpath.stat().st_size
                except OSError:
                    continue
                # Truncation / rotation guard: an offset past EOF means
                # the file was rewritten — reset to 0 and rely on
                # INSERT OR IGNORE for dedup.
                if last_offset > size:
                    last_offset = 0
                if last_offset == size:
                    continue
                with open(fpath, "r", errors="replace") as fh:
                    fh.seek(last_offset)
                    for line in fh:
                        run = _parse_cron_run_line(line, job_id, node_id)
                        if run is None:
                            continue
                        try:
                            store.ingest_cron_run(run)
                            n_ingested += 1
                        except Exception as e_in:
                            log.debug(
                                "sync_cron_runs: ingest failed for %s: %s",
                                job_id, e_in,
                            )
                    new_offset = fh.tell()
                offsets[key] = new_offset
            except Exception as e_f:
                log.debug("sync_cron_runs: file %s failed: %s", fpath, e_f)
                continue
    # OpenClaw v2026.6.5+ stores run logs in state/openclaw.sqlite; if the
    # legacy jsonl dirs exist but contain no transcripts, ingest from the
    # consolidated state DB instead.
    if not found_jsonl:
        n_ingested += _sync_cron_runs_from_state_sqlite(config, state, store)
    if n_ingested:
        log.debug("sync_cron_runs: ingested %d new rows", n_ingested)
    return n_ingested


_RUN_LEDGER_SRC_COLS = (
    "task_id", "runtime", "task_kind", "source_id", "requester_session_key",
    "owner_key", "scope_kind", "child_session_key", "parent_flow_id",
    "parent_task_id", "agent_id", "run_id", "label", "task", "status",
    "delivery_status", "notify_policy", "created_at", "started_at", "ended_at",
    "last_event_at", "cleanup_after", "error", "progress_summary",
    "terminal_summary", "terminal_outcome",
)


def _openclaw_task_ledger_paths() -> list[Path]:
    """Candidate locations of OpenClaw's run ledger SQLite, newest layout
    first. OpenClaw v2026.6.5+ stores the task ledger in the consolidated
    ``state/openclaw.sqlite`` (``task_runs`` table); older releases used
    ``~/.openclaw/tasks/runs.sqlite``."""
    oc = Path(_get_openclaw_dir())
    return [
        oc / "state" / "openclaw.sqlite",
        oc / "tasks" / "runs.sqlite",
        Path("/root/.openclaw/tasks/runs.sqlite"),
        Path("/sandbox/.openclaw/tasks/runs.sqlite"),
    ]


def sync_run_ledger(config: dict, state: dict, paths: dict) -> int:
    """Mirror OpenClaw's background-run ledger (``tasks/runs.sqlite``) into
    the local DuckDB ``run_ledger`` table.

    This is the authoritative record of every background run — sub-agents
    (``runtime='subagent'``), cron jobs (``runtime='cron'``) and inline
    CLI/agent turns (``runtime='cli'``) — and is the shared source for the
    Scheduler lane monitor, the sub-agent fan-out tree and the cron run log.

    Idempotent + incremental: we keep a ``last_event_at`` watermark in
    ``state['run_ledger_watermark']`` and only re-read rows that advanced
    since the last cycle (status moves ``running`` -> terminal, so the
    watermark catches updates as well as inserts). Returns rows ingested.

    Degrades silently: missing ledger, locked DB, or malformed row each
    return 0 / skip rather than raising (read-only-by-default contract).
    """
    try:
        from clawscope import local_store as _ls
    except Exception as e:  # noqa: BLE001
        log.debug("sync_run_ledger: local_store unavailable: %s", e)
        return 0

    src = next((p for p in _openclaw_task_ledger_paths() if p.exists()), None)
    if src is None:
        return 0

    node_id = config.get("node_id", "") if isinstance(config, dict) else ""
    watermark = int(state.get("run_ledger_watermark", 0) or 0)

    import sqlite3
    rows: list[dict] = []
    try:
        # Read-only URI open so we never contend with OpenClaw's writer.
        conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=2.0)
        try:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                f"SELECT {', '.join(_RUN_LEDGER_SRC_COLS)} FROM task_runs "
                "WHERE COALESCE(last_event_at, ended_at, created_at, 0) >= ? "
                "ORDER BY COALESCE(last_event_at, ended_at, created_at, 0) ASC "
                "LIMIT 5000",
                [watermark],
            )
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — locked / corrupt / schema drift
        log.debug("sync_run_ledger: read failed (%s)", e)
        return 0

    if not rows:
        return 0

    try:
        store = _ls.get_store()
    except Exception as e:  # noqa: BLE001
        log.debug("sync_run_ledger: get_store failed: %s", e)
        return 0

    n = 0
    new_watermark = watermark
    for r in rows:
        try:
            store.ingest_run_ledger_row(r, node_id=node_id)
            n += 1
            wm = r.get("last_event_at") or r.get("ended_at") or r.get("created_at") or 0
            try:
                new_watermark = max(new_watermark, int(wm))
            except (TypeError, ValueError):
                pass
        except Exception as e_in:  # noqa: BLE001
            log.debug("sync_run_ledger: ingest skipped for %s: %s",
                      r.get("task_id"), e_in)
    state["run_ledger_watermark"] = new_watermark
    if n:
        log.debug("sync_run_ledger: ingested %d rows (watermark=%d)",
                  n, new_watermark)
    return n


def _openclaw_agent_ids() -> list[str]:
    """Enumerate OpenClaw agent ids to inspect for tool policy.

    Each agent has a dir under ``~/.openclaw/agents/<id>/``. ``main`` always
    exists; we read the directory so multi-agent installs are covered. Falls
    back to ``["main"]`` if the dir is missing/unreadable (read-only contract:
    never crash, always return at least the default agent)."""
    ids: list[str] = []
    try:
        agents_dir = Path(_get_openclaw_dir()) / "agents"
        if agents_dir.is_dir():
            for p in sorted(agents_dir.iterdir()):
                if p.is_dir() and not p.name.startswith("."):
                    ids.append(p.name)
    except Exception as e:  # noqa: BLE001
        log.debug("_openclaw_agent_ids: enumerate failed: %s", e)
    if "main" not in ids:
        ids.insert(0, "main")
    return ids[:25]  # bound the fan-out — pathological installs only


def _flatten_sandbox_explain(d: dict, agent_id: str) -> dict | None:
    """Flatten one ``openclaw sandbox explain --json`` payload into the row
    shape ``LocalStore.ingest_tool_policy_row`` expects. Returns None if the
    payload has no ``sandbox`` block (nothing useful to store)."""
    if not isinstance(d, dict):
        return None
    sb = d.get("sandbox")
    if not isinstance(sb, dict):
        return None
    tools = sb.get("tools") if isinstance(sb.get("tools"), dict) else {}
    elev = d.get("elevated") if isinstance(d.get("elevated"), dict) else {}
    allow = tools.get("allow") if isinstance(tools.get("allow"), list) else []
    deny = tools.get("deny") if isinstance(tools.get("deny"), list) else []
    return {
        "agent_id": d.get("agentId") or agent_id,
        "session_key": d.get("sessionKey"),
        "sandbox_mode": sb.get("mode"),
        "sandbox_scope": sb.get("scope"),
        "workspace_access": sb.get("workspaceAccess"),
        "workspace_root": sb.get("workspaceRoot"),
        "session_is_sandboxed": sb.get("sessionIsSandboxed"),
        "allow": allow,
        "deny": deny,
        "sources": tools.get("sources") if isinstance(tools.get("sources"), dict) else {},
        "elevated_enabled": elev.get("enabled"),
        "elevated_channel": elev.get("channel"),
        "elevated_allowed": elev.get("allowedByConfig"),
        "observed_at": int(time.time() * 1000),
    }


def sync_tool_policy(config: dict, state: dict, paths: dict) -> int:
    """Mirror OpenClaw's effective sandbox + tool policy into the DuckDB
    ``tool_policy`` table (PRD P1-1 governance).

    For each agent we shell out to ``openclaw sandbox explain --agent <id>
    --json`` — OpenClaw's own CLI, which works on its OWN credentials and so
    does NOT need the (scope-less) ClawScope gateway token. The daemon's
    launchd PATH lacks ``node``, so we augment PATH with the usual Homebrew /
    local install dirs (same escape hatch as ``run_openclaw_cron`` /
    Self-Evolve). One row per agent, upserted on ``agent_id``.

    Degrades silently: CLI missing, timeout, non-zero exit, or malformed JSON
    each skip that agent rather than raising (read-only-by-default). Returns
    the number of agent rows ingested."""
    binp = _resolve_openclaw_bin()
    if not binp:
        log.debug("sync_tool_policy: openclaw CLI not found; skipping")
        return 0
    try:
        from clawscope import local_store as _ls
    except Exception as e:  # noqa: BLE001
        log.debug("sync_tool_policy: local_store unavailable: %s", e)
        return 0

    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([
        os.path.dirname(binp), "/opt/homebrew/bin", "/usr/local/bin",
        os.path.expanduser("~/.local/bin"),
        env.get("PATH", "/usr/bin:/bin"),
    ])
    node_id = config.get("node_id", "") if isinstance(config, dict) else ""

    try:
        store = _ls.get_store()
    except Exception as e:  # noqa: BLE001
        log.debug("sync_tool_policy: get_store failed: %s", e)
        return 0

    n = 0
    for aid in _openclaw_agent_ids():
        try:
            proc = subprocess.run(
                [binp, "sandbox", "explain", "--agent", aid, "--json"],
                capture_output=True, text=True, timeout=20, env=env,
            )
        except subprocess.TimeoutExpired:
            log.debug("sync_tool_policy: explain %s timed out", aid)
            continue
        except Exception as e:  # noqa: BLE001
            log.debug("sync_tool_policy: explain %s failed: %s", aid, e)
            continue
        if proc.returncode != 0:
            log.debug("sync_tool_policy: explain %s rc=%s", aid, proc.returncode)
            continue
        try:
            payload = json.loads(proc.stdout.strip())
        except Exception:
            import re as _re
            m = _re.search(r"\{.*\}", proc.stdout, _re.DOTALL)
            if not m:
                continue
            try:
                payload = json.loads(m.group(0))
            except Exception:
                continue
        row = _flatten_sandbox_explain(payload, aid)
        if not row:
            continue
        try:
            store.ingest_tool_policy_row(row, node_id=node_id)
            n += 1
        except Exception as e_in:  # noqa: BLE001
            log.debug("sync_tool_policy: ingest skipped for %s: %s", aid, e_in)
    if n:
        log.debug("sync_tool_policy: ingested %d agent rows", n)
    return n


def sync_session_metadata(config: dict, state: dict = None) -> int:
    """Sync OpenClaw session metadata rows to cloud sessions table.

    Skipped when the cloud has flagged sync as paused (expired trial).
    Heartbeats continue so the daemon detects the moment the user upgrades.

    Uses mtime tracking to only re-parse files that changed since last sync.
    Reads JSONL session files directly (HTTP API returns HTML, not JSON).
    Extracts session_id, model, timestamps from the event stream.
    """
    _record_sync_progress("session_metadata", 0)
    api_key = config["api_key"]
    node_id = config["node_id"]
    if state is None:
        state = {}
    last_mtimes: dict = state.setdefault("session_mtimes", {})
    try:
        Path.home()
        sessions_candidates = [
            Path(_get_openclaw_dir()) / "agents" / "main" / "sessions",
            Path("/data/agents/main/sessions"),
        ]
        sessions_dir = next((p for p in sessions_candidates if p.exists()), None)
        if not sessions_dir:
            return 0

        # Sort by mtime descending so the newest files are processed and
        # uploaded first — the user sees today's sessions in the cloud
        # dashboard within seconds, and older history backfills over the
        # rest of the cycle. Previously a lexical sort + [-100:] slice
        # gave a non-deterministic sample of files and silently dropped
        # the rest. mtime-skip below keeps subsequent syncs cheap.
        jsonl_files = []
        for fpath_str in _list_session_jsonls(sessions_dir):
            fpath = Path(fpath_str)
            try:
                jsonl_files.append((fpath, fpath.stat().st_mtime))
            except OSError:
                continue
        jsonl_files.sort(key=lambda pair: pair[1], reverse=True)

        # Resolve a default model up front from sessions.json (the
        # canonical source). If absent we fall back to a running mode of
        # models actually seen during the parse — the count is updated
        # as batches flush, so later batches benefit from a stronger
        # signal at the cost of slightly less consistent fallback.
        _default_model = ""
        _sid_to_key: dict[str, str] = {}  # sessionId → session key (for channel info)
        _sid_to_meta: dict[str, dict] = {}  # sessionId → {provider, chatType, subject}
        _idx_path = sessions_dir / "sessions.json"
        if _idx_path.exists():
            try:
                with open(_idx_path) as _fi:
                    _idx = json.load(_fi)
                for _k, _meta in _idx.items():
                    if isinstance(_meta, dict):
                        _sid = _meta.get("sessionId", "")
                        if _sid:
                            _sid_to_key[_sid] = _k
                            _sid_to_meta[_sid] = {
                                "provider": _meta.get("provider", ""),
                                "chatType": _meta.get("chatType", ""),
                                "subject": _meta.get("subject") or _meta.get("displayName") or "",
                            }
                        if "subagent" not in _k:
                            _m = (_meta.get("model") or "").strip()
                            if _m and not _default_model:
                                _default_model = _m
            except Exception:
                pass
        model_counts: dict = {}

        def _flush(rows):
            if not rows:
                return 0
            fallback = _default_model
            if not fallback and model_counts:
                fallback = max(model_counts.items(), key=lambda kv: kv[1])[0]
            if fallback:
                for s in rows:
                    if not s.get("model"):
                        s["model"] = fallback
            # Local-first: write through to ~/.clawscope/events.duckdb FIRST.
            # Best-effort — never blocks cloud sync on a local-store failure.
            try:
                _local_ingest_sessions_batch(rows, node_id)
            except Exception as _e:
                log.warning("local-store sessions ingest failed (cloud sync continues): %s", _e)
            # Bridge cost/tokens from the events table before pushing to cloud.
            # The JSONL ``message.usage`` fields above are EMPTY for OpenClaw
            # sessions driven by the Claude CLI (no assistant-usage in the
            # gateway transcript), so ``total_cost``/``total_tokens`` were pushed
            # as 0 even though the events table (daemon-stamped at ingest) has the
            # real figures — the cloud "Your agents" / Usage views then showed
            # $0 (#web-accuracy). GREATEST(JSONL-derived, SUM(events)) mirrors
            # query_sessions_table's bridge: only ever raises a stale-low value,
            # never lowers a JSONL value that's already correct.
            try:
                from clawscope import local_store as _ls
                _store = _ls.get_store()
                if _store is not None:
                    _ev_totals = _store.query_event_totals_by_session(
                        [s.get("session_id") for s in rows]
                    )
                    for s in rows:
                        _t = _ev_totals.get(s.get("session_id"))
                        if not _t:
                            continue
                        s["total_tokens"] = max(int(s.get("total_tokens") or 0),
                                                int(_t.get("tokens") or 0))
                        s["total_cost"] = max(float(s.get("total_cost") or 0.0),
                                              float(_t.get("cost_usd") or 0.0))
            except Exception as _e:
                log.debug("event-cost bridge skipped (push uses JSONL value): %s", _e)
            _post("/ingest/sessions", {"node_id": node_id, "sessions": rows}, api_key)
            return len(rows)

        batch: list = []
        total_uploaded = 0
        BATCH_SIZE = 50
        # jsonl_files is sorted mtime-desc. ALWAYS re-process the most-recent
        # _ALWAYS_RESYNC_RECENT sessions, even when their JSONL mtime is unchanged
        # — OpenClaw's Claude-CLI JSONL doesn't bump mtime on append AND carries
        # no usage, so a session's REAL cost/tokens only land via the events
        # bridge in _flush(). Without this, the bridge never re-reaches Postgres
        # for an already-synced session and the cloud "Your agents" / device-
        # summary cost stayed $0 forever (#web-accuracy / audit FIX 7). Bounded
        # so steady-state cost stays tiny (re-parse a handful of small JSONLs).
        _ALWAYS_RESYNC_RECENT = int(
            os.environ.get("CLAWSCOPE_RESYNC_RECENT_SESSIONS", "30") or "30")
        for _idx, (fpath, current_mtime) in enumerate(jsonl_files):
            if _idx >= _ALWAYS_RESYNC_RECENT and \
                    last_mtimes.get(fpath.name) == current_mtime:
                continue
            try:
                # `<uuid>.jsonl` -> stem is `<uuid>`. For an archived
                # `<uuid>.jsonl.reset.<ts>` Path.stem only strips the last
                # extension (.<ts>), leaving `<uuid>.jsonl.reset`. Split on
                # the first `.jsonl` instead so live and reset archives
                # both map to the same canonical session_id.
                sid = fpath.name.split(".jsonl", 1)[0]
                started_at = ""
                updated_at = ""
                total_tokens = 0
                total_cost = 0.0
                label = ""
                end_reason = ""
                # Aggregate model usage across the session — a single session
                # can span several models (model_change mid-conversation, or
                # an orchestrator that routes to different backends). Previously
                # we stored "last model seen," which was arbitrary for multi-
                # model sessions. Now we keep the per-model token count and
                # pick the dominant one as the primary.
                model_tokens: dict = {}
                last_seen_model = ""
                # event_count (= JSONL line count) is the "messages" badge
                # the Embodied tab renders. The cloud Postgres copy of the
                # sessions table was previously plaintext-blank for this
                # column because the daemon never uploaded it, so every
                # cloud row showed "0 messages" even on actively chatting
                # sessions (cloud fix/embodied-tab-zeros). Counting bytes
                # too lets the cloud render "8.4 KB" rather than "0 B".
                event_count = 0
                size_bytes = 0
                try:
                    size_bytes = int(fpath.stat().st_size)
                except Exception:
                    pass

                # Scan session file for metadata, tokens, cost, model
                # Read head for start info, scan all for usage, tail for end
                with open(fpath, "r", errors="replace") as f:
                    for raw in f:
                        raw = raw.strip()
                        if not raw:
                            continue
                        event_count += 1
                        try:
                            ev = json.loads(raw)
                        except Exception:
                            continue
                        ts = ev.get("timestamp", "")
                        if not started_at and ts:
                            started_at = ts
                        if ts:
                            updated_at = ts
                        etype = ev.get("type", "")
                        if etype == "model_change" and ev.get("modelId"):
                            last_seen_model = ev["modelId"]
                        elif etype == "session":
                            if ev.get("label"):
                                label = ev["label"]
                            _er = ev.get("endReason") or ev.get("end_reason")
                            if _er:
                                end_reason = _er
                        elif etype == "message":
                            msg = ev.get("message", {})
                            msg_model = msg.get("model", "") or last_seen_model
                            usage = msg.get("usage", {})
                            if usage:
                                tks = int(usage.get("totalTokens", 0))
                                total_tokens += tks
                                if msg_model and tks:
                                    model_tokens[msg_model] = model_tokens.get(msg_model, 0) + tks
                                cost_obj = usage.get("cost", {})
                                if isinstance(cost_obj, dict):
                                    total_cost += float(cost_obj.get("total", 0))
                                elif isinstance(cost_obj, (int, float)):
                                    total_cost += float(cost_obj)
                            if msg_model:
                                last_seen_model = msg_model

                # Primary = model that consumed the most tokens in this session,
                # with last_seen_model as a tiebreaker for sessions that had a
                # model_change but no message-level usage yet.
                if model_tokens:
                    model = max(model_tokens.items(), key=lambda kv: kv[1])[0]
                else:
                    model = last_seen_model

                if model:
                    model_counts[model] = model_counts.get(model, 0) + 1
                # Resolve display name from session key when available
                _sk = _sid_to_key.get(sid, "")
                _sm = _sid_to_meta.get(sid, {})
                _dn = label or _sm.get("subject") or _sk or sid[:8]
                batch.append(
                    {
                        "session_id": sid,
                        "display_name": _dn,
                        "session_key": _sk,
                        "channel": _sm.get("provider", ""),
                        "chat_type": _sm.get("chatType", ""),
                        "status": "completed",
                        "end_reason": end_reason,
                        "model": model,
                        "recent_model": last_seen_model or model,
                        "total_tokens": total_tokens,
                        "total_cost": total_cost,
                        "started_at": started_at,
                        "updated_at": updated_at,
                        # Plaintext aggregates so the cloud Embodied tab can
                        # render real "55 messages, 8.4 KB" rows instead of
                        # zeros. Older cloud servers ignore unknown keys.
                        "event_count": event_count,
                        "size_bytes": size_bytes,
                    }
                )
                last_mtimes[fpath.name] = current_mtime
                if len(batch) >= BATCH_SIZE:
                    total_uploaded += _flush(batch)
                    batch = []
            except Exception as e:
                log.debug(f"Session parse error ({fpath.name}): {e}")

        total_uploaded += _flush(batch)
        _record_sync_progress("session_metadata", total_uploaded, total_uploaded)
        return total_uploaded
    except Exception as e:
        log.warning(f"Session metadata sync failed: {e}")
        _record_sync_progress("session_metadata", 0, 0)
        return 0


def sync_memory(config: dict, state: dict, paths: dict) -> int:
    """Sync memory files (MEMORY.md + memory/*.md) to cloud.

    Skipped when sync is paused (expired trial)."""
    _record_sync_progress("memory", 0)
    workspace = paths.get("workspace", "")
    api_key = config["api_key"]
    enc_key = config.get("encryption_key")
    node_id = config["node_id"]
    last_hashes: dict = state.setdefault("memory_hashes", {})
    synced = 0

    # Collect all workspace memory files (same list as OSS dashboard)
    memory_files = []
    for name in [
        "MEMORY.md",
        "SOUL.md",
        "IDENTITY.md",
        "USER.md",
        "AGENTS.md",
        "TOOLS.md",
        "HEARTBEAT.md",
    ]:
        fpath = os.path.join(workspace, name)
        if os.path.isfile(fpath):
            memory_files.append((name, fpath))
    mem_dir = os.path.join(workspace, "memory")
    if os.path.isdir(mem_dir):
        for f in sorted(os.listdir(mem_dir)):
            if f.endswith(".md"):
                memory_files.append((f"memory/{f}", os.path.join(mem_dir, f)))

    if not memory_files:
        _record_sync_progress("memory", 0, 0)
        return 0

    # Check for changes via content hash; always send all file contents so the
    # Memory tab can display any file, not just files changed in the last cycle.
    import hashlib

    changed_files = []
    all_file_contents = []
    file_list = []
    for name, path in memory_files:
        try:
            content_bytes = open(path, "rb").read()
            h = hashlib.md5(content_bytes).hexdigest()
            text = content_bytes.decode("utf-8", errors="replace")
            file_list.append(
                {
                    "name": name,
                    "size": len(content_bytes),
                    "modified": os.path.getmtime(path),
                }
            )
            all_file_contents.append((name, text))
            if h != last_hashes.get(name):
                changed_files.append(name)
                last_hashes[name] = h
        except Exception as e:
            log.debug(f"Memory file read error ({name}): {e}")

    if not changed_files:
        _record_sync_progress("memory", len(memory_files), len(memory_files))
        return 0

    # Push memory files as encrypted blob (like session events).
    # Always include ALL file contents so the Memory tab can render any file.
    payload = {
        "node_id": node_id,
        "memory_state": {"files": file_list},
        "memory_content": [
            {"path": name, "content": content[:100000]}
            for name, content in all_file_contents
        ],
    }
    try:
        # Local-first: write changed memory files to local DuckDB BEFORE cloud.
        # The local store gets PLAINTEXT (it's the user's own machine); cloud
        # gets ciphertext when E2E is on. Best-effort.
        try:
            _local_ingest_memory_files(all_file_contents, changed_files)
        except Exception as _le:
            log.warning("local-store memory ingest failed (cloud sync continues): %s", _le)

        synced = len(changed_files)
    except Exception as e:
        log.warning(f"Memory sync error: {e}")

    _record_sync_progress("memory", synced, len(memory_files))
    return synced

    # ── Real-time log streaming ────────────────────────────────────────────────────

    """Build memory file list for the Memory popup."""


# ── BOOTSTRAP.md "First Contact" capture (issue #690) ─────────────────────────
#
# OpenClaw's BOOTSTRAP.md runs once at first startup to negotiate agent identity
# and then SELF-DELETES. We watch for it on every daemon tick and snapshot the
# file (plus the session id active when we saw it) into the local DuckDB
# `bootstrap_archive` table BEFORE OpenClaw removes it. The store is the
# authority — once captured, the artifact is read-only and survives any
# subsequent re-init / workspace move.
#
# Idempotent: `local_store.ingest_bootstrap_archive` dedups on
# (node_id, agent_id, content_sha256), so re-running the capture on an
# unchanged file is a no-op. If OpenClaw rewrites BOOTSTRAP.md with new content
# (re-negotiated identity), a fresh row is inserted, preserving the full
# first-contact history.

_BOOTSTRAP_CANDIDATE_PATHS = (
    # Documented spec location.
    ("agents", "main", "memory", "BOOTSTRAP.md"),
    # Some OpenClaw builds keep the file at the workspace root.
    ("agents", "main", "BOOTSTRAP.md"),
    ("BOOTSTRAP.md",),
)


def _find_bootstrap_file(workspace: str | None = None) -> Path | None:
    """Return the path to a present BOOTSTRAP.md, or None when absent.

    Checks the documented location first, then a couple of fallbacks that
    have been observed in the wild. Returns the first hit — bootstrap files
    don't coexist."""
    bases: list[Path] = [Path(_get_openclaw_dir())]
    if workspace:
        try:
            bases.append(Path(workspace))
        except Exception:
            pass
    for base in bases:
        for parts in _BOOTSTRAP_CANDIDATE_PATHS:
            candidate = base.joinpath(*parts)
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue
    return None


def _latest_session_id(workspace: str | None = None) -> str | None:
    """Best-effort: return the session id of the most-recently-modified
    JSONL transcript when the bootstrap was captured. We link the artifact
    to it so the dashboard can show "First Contact ⇄ first session" together.
    None when no session transcripts exist (bootstrap captured before any
    session, which is the normal first-boot case)."""
    candidates: list[Path] = [
        Path(_get_openclaw_dir()) / "agents" / "main" / "sessions",
    ]
    if workspace:
        try:
            candidates.append(Path(workspace) / "agents" / "main" / "sessions")
        except Exception:
            pass
    for sessions_dir in candidates:
        try:
            if not sessions_dir.is_dir():
                continue
        except OSError:
            continue
        newest_mtime = -1.0
        newest: Path | None = None
        try:
            for p in sessions_dir.iterdir():
                if p.suffix != ".jsonl":
                    continue
                try:
                    mt = p.stat().st_mtime
                except OSError:
                    continue
                if mt > newest_mtime:
                    newest_mtime = mt
                    newest = p
        except OSError:
            continue
        if newest is not None:
            # File name is the session id; strip the suffix.
            return newest.stem
    return None


def capture_bootstrap_if_present(
    config: dict | None = None,
    paths: dict | None = None,
    *,
    store=None,
) -> bool:
    """Daemon tick hook: snapshot BOOTSTRAP.md to the local store when
    present. Returns True when a NEW row was written, False otherwise
    (file absent, unchanged, or write failure — failure is logged but
    never raised, the daemon must keep ticking).

    ``store`` is overridable for tests; defaults to the process-wide
    LocalStore singleton."""
    try:
        config = config or {}
        node_id = config.get("node_id") or ""
        if not node_id:
            # Defensive — run_daemon backfills this on startup. Without it
            # we can't dedup, so skip silently.
            return False
        workspace = ""
        if paths:
            workspace = paths.get("workspace") or ""
        bootstrap_path = _find_bootstrap_file(workspace=workspace)
        if bootstrap_path is None:
            return False
        try:
            content_bytes = bootstrap_path.read_bytes()
        except OSError as e:
            log.warning("bootstrap capture: read failed for %s: %s",
                        bootstrap_path, e)
            return False
        try:
            content = content_bytes.decode("utf-8", errors="replace")
        except Exception:
            content = content_bytes.decode("latin-1", errors="replace")
        if not content.strip():
            # Empty BOOTSTRAP.md is meaningless — wait until OpenClaw fills it.
            return False
        import hashlib
        from datetime import datetime, timezone

        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        try:
            mtime_iso = datetime.fromtimestamp(
                bootstrap_path.stat().st_mtime, tz=timezone.utc
            ).isoformat()
        except OSError:
            mtime_iso = None

        # Defer the import so a missing duckdb dep (older installs) doesn't
        # take the daemon down — bootstrap capture is best-effort.
        if store is None:
            try:
                from clawscope import local_store as _ls
                store = _ls.get_store()
            except Exception as e:
                log.warning("bootstrap capture: local_store unavailable: %s", e)
                return False

        first_session = _latest_session_id(workspace=workspace)
        try:
            wrote = store.ingest_bootstrap_archive({
                "node_id": node_id,
                "agent_id": "main",
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "file_mtime": mtime_iso,
                "content": content,
                "content_sha256": sha,
                "first_session_id": first_session,
                "size_bytes": len(content_bytes),
                "source_path": str(bootstrap_path),
            })
        except Exception as e:
            log.warning("bootstrap capture: ingest failed: %s", e)
            return False
        if wrote:
            log.info(
                "bootstrap capture: archived %s (sha=%s, session=%s)",
                bootstrap_path, sha[:12], first_session or "n/a",
            )
        return wrote
    except Exception as e:
        # Catch-all so a bug in this helper never crashes the daemon loop.
        log.warning("bootstrap capture: unexpected error: %s", e)
        return False


def _build_machine_info():
    """Build machine hardware info for the Machine popup."""
    try:
        import platform, subprocess, socket

        items = []
        items.append(
            {"label": "Hostname", "value": socket.gethostname(), "status": "ok"}
        )
        # IP
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            items.append({"label": "IP", "value": ip, "status": "ok"})
        except Exception:
            items.append({"label": "IP", "value": "unknown", "status": "warning"})
        # CPU
        items.append({"label": "CPU", "value": platform.machine(), "status": "ok"})
        # CPU Cores
        try:
            import multiprocessing

            items.append(
                {
                    "label": "CPU Cores",
                    "value": str(multiprocessing.cpu_count()),
                    "status": "ok",
                }
            )
        except Exception:
            pass
        # Load average
        try:
            load = os.getloadavg()
            items.append(
                {
                    "label": "Load (1/5/15m)",
                    "value": f"{load[0]:.2f} / {load[1]:.2f} / {load[2]:.2f}",
                    "status": "ok",
                }
            )
        except Exception:
            pass
        # GPU
        try:
            gpu = (
                subprocess.check_output(
                    ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                    timeout=5,
                )
                .decode()
                .strip()
            )
            items.append({"label": "GPU", "value": gpu, "status": "ok"})
        except Exception:
            items.append(
                {"label": "GPU", "value": "N/A (no nvidia-smi)", "status": "ok"}
            )
        # Kernel
        items.append({"label": "Kernel", "value": platform.release(), "status": "ok"})
        # RAM + all local IPs. These moved here from the plaintext heartbeat's
        # node_meta: the machine fingerprint is now E2E-encrypted in the snapshot
        # and never sent in cleartext. The "Local IPs" label contains "IP" so the
        # cloud Network-modal interceptor picks it up too.
        try:
            _ramgb = ""
            if platform.system() == "Linux":
                with open("/proc/meminfo") as _mf:
                    for _line in _mf:
                        if _line.startswith("MemTotal:"):
                            _ramgb = str(round(int(_line.split()[1]) / 1024 / 1024, 1))
                            break
            elif platform.system() == "Darwin":
                _mem = subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=2)
                _ramgb = str(round(int(_mem.strip()) / 1024 / 1024 / 1024, 1))
            if _ramgb:
                items.append({"label": "RAM", "value": _ramgb + " GB", "status": "ok"})
        except Exception:
            pass
        try:
            _ips = set()
            for _info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                _ip = _info[4][0]
                if _ip and not _ip.startswith("127."):
                    _ips.add(_ip)
            if _ips:
                items.append({"label": "Local IPs",
                              "value": ", ".join(sorted(_ips)[:8]), "status": "ok"})
        except Exception:
            pass
        return {"items": items}
    except Exception as e:
        log.warning(f"Machine info error: {e}")
        return {"items": []}


# Non-OpenClaw runtime adapters removed (local-only OpenClaw build).


def _epoch_to_iso(epoch) -> str | None:
    """Convert a float/int epoch-seconds timestamp to an ISO-8601 UTC string.

    The family adapters return ``started_at`` / ``ended_at`` / event ``ts`` as
    float epoch seconds, but every DuckDB ``ts`` / ``started_at`` column is an
    ISO string (OpenClaw stamps ISO, and ``query_sessions`` does
    ``CAST(ts AS TIMESTAMP)`` + string ``ts >= ?`` comparisons). Returns None on
    anything unparseable so a bad timestamp never crashes ingest or breaks sort.
    """
    if not epoch:
        return None
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError, TypeError):
        return None


def _session_cost_intel(s) -> dict:
    """Per-session cost-intelligence foundation: the token split + the derived
    reasoning-tax $ and cache-hit %, computed from the adapter Session.

    The split (input/output/cache/reasoning) is dropped at event ingest (family
    events carry only a total) and the ``sessions`` table doesn't store it — so
    this is the single place every adapter's authoritative split is available.
    We stash it on the session metadata here so the cost-intelligence chip and
    the context graph can read it. Reasoning bills at the OUTPUT rate (there is
    no separate reasoning rate). Best-effort: a field is OMITTED (honest
    "unknown") when its source data is absent. Never raises.
    """
    out: dict = {}
    try:
        in_t = int(getattr(s, "input_tokens", 0) or 0)
        out_t = int(getattr(s, "output_tokens", 0) or 0)
        cr = int(getattr(s, "cache_read_tokens", 0) or 0)
        cw = int(getattr(s, "cache_write_tokens", 0) or 0)
        rt = int(getattr(s, "reasoning_tokens", 0) or 0)
        model = getattr(s, "model", "") or ""
        out["tokenSplit"] = {
            "input": in_t, "output": out_t,
            "cacheRead": cr, "cacheWrite": cw, "reasoning": rt,
        }
        # Cache-hit %: share of read context served from cache (cheaper).
        if (in_t + cr) > 0:
            out["cacheHitPct"] = round(cr / (in_t + cr) * 100, 1)
        # Reasoning-tax $: reasoning tokens priced at the model's output rate.
        if model and rt > 0:
            try:
                from clawscope.providers_pricing import estimate_event_cost_usd
                _rc = estimate_event_cost_usd(model, output_tokens=rt)
                if _rc is not None:
                    out["reasoningCostUsd"] = round(float(_rc), 6)
            except Exception:
                pass
        # Cache re-read tax: Anthropic's prompt cache has a 5-minute TTL, so a
        # session that idles past it re-derives context it already had — paying
        # to REBUILD the cache (cache writes bill ~1.25x input) instead of
        # reading it cheaply (~0.1x). Surface what was paid to (re)build the
        # cache vs what reuse actually saved; a churny session (high write, low
        # read / low cacheHitPct) is paying the re-read tax. Anthropic-style
        # cache split only — omitted (honest "unknown") for other providers.
        if model and (cw > 0 or cr > 0):
            try:
                from clawscope.providers_pricing import estimate_event_cost_usd as _ec
                _wc = _ec(model, cache_write_tokens=cw)
                if _wc and _wc > 0:
                    out["cacheWriteCostUsd"] = round(float(_wc), 6)
                if cr > 0:
                    _full = _ec(model, input_tokens=cr) or 0.0
                    _read = _ec(model, cache_read_tokens=cr) or 0.0
                    if (_full - _read) > 0:
                        out["cacheSavedUsd"] = round(float(_full - _read), 6)
            except Exception:
                pass
    except Exception:
        pass
    return out


def _session_tool_health(events) -> dict:
    """Per-session tool failure-rate from the adapter events: how many tool
    results came back as a REAL (non-benign) error. A tool that keeps failing
    (e.g. "browser fails 40%") is invisible to the user, who just sees the agent
    "thinking". Benign read-guards / transient gateway timeouts are filtered out
    (mirrors the transcript-ingest benign filter) so the rate is actionable, not
    alarmist. Returns {} when there are no tool results. Never raises.
    """
    try:
        from clawscope import error_signal as _es
    except Exception:
        _es = None
    results = 0
    errors = 0
    try:
        for e in events:
            et = (getattr(e, "type", "") or "").lower()
            if "result" not in et and not getattr(e, "tool_name", ""):
                continue
            results += 1
            extra = getattr(e, "extra", None)
            extra = extra if isinstance(extra, dict) else {}
            if not (extra.get("isError") or extra.get("is_error")):
                continue
            if _es is not None:
                try:
                    txt = _es.extract_tool_result_text(
                        {"content": getattr(e, "content", ""), "extra": extra}
                    ) or (getattr(e, "content", "") or "")
                except Exception:
                    txt = getattr(e, "content", "") or ""
                if _es.is_benign_tool_error(txt):
                    continue
            errors += 1
    except Exception:
        return {}
    if results <= 0:
        return {}
    return {
        "toolResults": results,
        "toolErrors": errors,
        "toolErrorPct": round(errors / results * 100, 1),
    }


# Compression-potential heuristics (Headroom-inspired, #2838). These are the
# rough share of a content type that is recoverable without changing answers
# (repeated JSON keys, log boilerplate, diff context). Measurement only; the
# actual compression is a separate, optional layer we never run here.
_COMPRESS_RATIO = {"json": 0.85, "log": 0.90, "diff": 0.65, "text": 0.0}


def _classify_compressible(text: str) -> str:
    """Cheap content-type guess for the compression-potential meter. No parsing
    of secrets, no storage of content — just a label. Never raises."""
    try:
        t = (text or "").lstrip()
        if not t:
            return "text"
        if t[0] in "[{":
            return "json"
        if t.startswith(("diff --git", "@@ ", "--- ", "+++ ", "Index: ")):
            return "diff"
        lines = t.split("\n")
        if len(lines) >= 8:
            import re as _re
            hits = 0
            for ln in lines[:60]:
                if _re.search(r"\b(INFO|WARN|WARNING|ERROR|DEBUG|TRACE)\b", ln) or \
                   _re.match(r"\s*\d{4}-\d\d-\d\d[ T]\d\d:\d\d", ln):
                    hits += 1
            if hits >= 3:
                return "log"
    except Exception:
        return "text"
    return "text"


def _session_compression_potential(events, model: str = "", min_chars: int = 400) -> dict:
    """Estimate how much of this session's TOOL-OUTPUT context is compressible
    without changing answers (JSON arrays, logs, diffs). The meter for
    recoverable token waste (Headroom-inspired, #2838): scan tool-result text at
    ingest, classify by cheap heuristics, and store ONLY aggregate token
    estimates + a percentage + a $ figure — never the raw content. Compressible
    tool output re-enters context as INPUT tokens, so the $ uses the input rate.
    Returns {} when there is no sizeable tool output. Never raises."""
    try:
        from clawscope import error_signal as _es
    except Exception:
        _es = None
    by_type: dict = {}
    total_tok = 0
    comp_tok = 0.0
    try:
        for e in events or []:
            et = (getattr(e, "type", "") or "").lower()
            if "result" not in et and not getattr(e, "tool_name", ""):
                continue
            extra = getattr(e, "extra", None)
            extra = extra if isinstance(extra, dict) else {}
            txt = ""
            if _es is not None:
                try:
                    txt = _es.extract_tool_result_text(
                        {"content": getattr(e, "content", ""), "extra": extra}
                    ) or ""
                except Exception:
                    txt = ""
            if not txt:
                txt = getattr(e, "content", "") or ""
            if not isinstance(txt, str) or len(txt) < min_chars:
                continue
            ctype = _classify_compressible(txt)
            tok = max(1, len(txt) // 4)  # rough chars -> tokens
            total_tok += tok
            ratio = _COMPRESS_RATIO.get(ctype, 0.0)
            ct = tok * ratio
            comp_tok += ct
            d = by_type.setdefault(ctype, {"tokens": 0, "compressible": 0.0})
            d["tokens"] += tok
            d["compressible"] += ct
    except Exception:
        return {}
    if total_tok <= 0 or comp_tok < 1:
        return {}
    out: dict = {
        "toolOutputTokens": total_tok,
        "compressibleToolTokens": int(round(comp_tok)),
        "compressionPotentialPct": round(comp_tok / total_tok * 100, 1),
        "compressionByType": {
            k: int(round(v["compressible"]))
            for k, v in by_type.items() if v["compressible"] >= 1
        },
    }
    if model:
        try:
            from clawscope.providers_pricing import estimate_event_cost_usd as _ec
            _rc = _ec(model, input_tokens=int(round(comp_tok)))
            if _rc and _rc > 0:
                out["compressionRecoverableUsd"] = round(float(_rc), 6)
        except Exception:
            pass
    return out


def _session_idle_gaps(events, ttl_sec: int = 300) -> dict:
    """Count idle gaps that crossed the prompt-cache TTL. Anthropic's cache
    expires after ~5 minutes, so every consecutive-event gap longer than that
    forced the next call to RE-READ (re-derive) context it already had — a
    direct, timestamp-only count of the re-read tax events (no per-event cache
    split needed, which family events drop at ingest). Returns {} for <2 events.
    Never raises."""
    ts: list[float] = []
    try:
        for e in events or []:
            t = getattr(e, "ts", None)
            if t is None:
                continue
            try:
                ts.append(float(t))
            except (TypeError, ValueError):
                try:
                    ts.append(datetime.fromisoformat(
                        str(t).replace("Z", "+00:00")).timestamp())
                except Exception:
                    continue
    except Exception:
        return {}
    if len(ts) < 2:
        return {}
    ts.sort()
    expiries = 0
    max_gap = 0.0
    for a, b in zip(ts, ts[1:]):
        gap = b - a
        if gap > max_gap:
            max_gap = gap
        if gap > ttl_sec:
            expiries += 1
    out: dict = {}
    if expiries:
        out["cacheExpiryCount"] = expiries
    if max_gap > 0:
        out["maxIdleGapSec"] = round(max_gap, 1)
    return out


def _build_runtime_info():
    """Build runtime environment info for the Runtime popup."""
    try:
        import platform, subprocess

        items = []
        items.append(
            {"label": "Python", "value": platform.python_version(), "status": "ok"}
        )
        items.append(
            {
                "label": "OS",
                "value": f"{platform.system()} {platform.release()}",
                "status": "ok",
            }
        )
        items.append(
            {"label": "Architecture", "value": platform.machine(), "status": "ok"}
        )
        # OpenClaw version
        try:
            oc_ver = (
                subprocess.check_output(
                    ["openclaw", "--version"], stderr=subprocess.STDOUT, timeout=5
                )
                .decode()
                .strip()
            )
            items.append({"label": "OpenClaw", "value": oc_ver, "status": "ok"})
        except Exception:
            items.append({"label": "OpenClaw", "value": "unknown", "status": "warning"})
        # Disk /
        try:
            df = (
                subprocess.check_output(["df", "-h", "/"], timeout=5)
                .decode()
                .strip()
                .split("\n")
            )
            if len(df) >= 2:
                parts = df[1].split()
                pct = int(parts[4].replace("%", ""))
                st = "critical" if pct > 90 else "warning" if pct > 80 else "ok"
                items.append(
                    {
                        "label": "Disk /",
                        "value": f"{parts[2]} / {parts[1]} ({parts[4]} used)",
                        "status": st,
                    }
                )
        except Exception:
            pass
        # Node.js
        try:
            nv = (
                subprocess.check_output(["node", "--version"], timeout=5)
                .decode()
                .strip()
            )
            items.append({"label": "Node.js", "value": nv, "status": "ok"})
        except Exception:
            pass
        # Local-only build: no family runtimes (only OpenClaw).
        for rt in []:
            n = rt.get("sessionCount") or 0
            items.append(
                {
                    "label": rt.get("displayName") or rt.get("name") or "Runtime",
                    "value": f"detected ({n} session{'s' if n != 1 else ''})",
                    "status": "ok",
                }
            )
        return {"items": items}
    except Exception as e:
        log.warning(f"Runtime info error: {e}")
        return {"items": []}


def _build_diagnostics(workspace=None):
    """Build the Diagnostics snapshot (detected config) for the cloud panel.

    Mirrors the OSS ``/api/diagnostics`` endpoint (routes/health.py) so cloud
    users see the same detected-config view the host shows, instead of the old
    "Diagnostics are local-only" dead-end. The auth-token VALUE is never
    included — only whether one is present. Best-effort: any failure yields an
    empty dict and the cloud falls back to its hint copy. Late-imports
    ``dashboard`` (the daemon can already import it for capture_gateway_metric).
    """
    try:
        import dashboard as _d

        gw_port = _d._detect_gateway_port()
        gw_url = _d.GATEWAY_URL or f"http://localhost:{gw_port}"
        auto_detected = []
        if not _d.GATEWAY_URL:
            auto_detected.append("gateway_port")
        ws = _d.WORKSPACE or workspace or os.getcwd()
        if _d.WORKSPACE or workspace:
            auto_detected.append("workspace")
        token = _d.GATEWAY_TOKEN or os.environ.get("OPENCLAW_GATEWAY_TOKEN", "").strip()
        # The daemon process never runs the dashboard's startup token detection,
        # so _d.GATEWAY_TOKEN is None here and (under launchd) the env var is
        # unset — auth_token_status was wrongly "missing" in the snapshot even
        # when openclaw.json has a gateway token. Fall back to the same detector
        # the dashboard and security posture use (reads gateway.auth.token).
        if not token:
            try:
                token = _d._detect_gateway_token() or ""
            except Exception:
                token = ""
        auth_token_status = "present" if token else "missing"
        openclaw_flags = {}
        flag_map = {
            "OPENCLAW_MODEL": "model",
            "OPENCLAW_REASONING": "reasoning",
            "OPENCLAW_THINKING": "thinking",
            "OPENCLAW_MAX_TOKENS": "max_tokens",
        }
        for env_key, flag_name in flag_map.items():
            val = os.environ.get(env_key, "").strip()
            if val:
                openclaw_flags[flag_name] = val
        try:
            warnings_list, _tips = _d.validate_configuration()
        except Exception:
            warnings_list = []
        return {
            "gateway_url": gw_url,
            "gateway_port": gw_port,
            "workspace_path": ws,
            "auth_token_status": auth_token_status,
            "openclaw_flags": openclaw_flags,
            "warnings": warnings_list,
            "auto_detected": auto_detected,
        }
    except Exception as _e:
        log.debug("diagnostics snapshot build failed: %s", _e)
        return {}


def _build_model_attribution():
    """Per-turn model attribution for the cloud Models tab.

    Mirrors the OSS ``/api/model-attribution`` shape (``{models:[{model,turns,
    sessions,share_pct}], switches, total_turns, primary_model}``) so cloud
    renders the exact data OSS shows. The Models tab needs PER-TURN
    attribution, which only lives in the local DuckDB (the cloud sessions
    table only has per-session primary model).

    Computed on the daemon's OWN store handle (the DuckDB writer connection),
    NOT routes.usage._try_local_store_model_attribution() — that does a
    read-only re-open which conflicts with the daemon's write lock (DuckDB
    locks at the process level) and silently returns empty inside the daemon.
    Best-effort: any failure yields {} (cloud falls back to its empty state).
    """
    try:
        from clawscope import local_store as _ls

        store = _ls.get_store()
        if store is None:
            return {}
        # Uncapped SQL rollup over the FULL events table (was a most-recent-20k
        # event scan that starved every runtime once claude_code passed ~20k
        # events — #web-accuracy). One GROUP BY, tiny output.
        rollup = store.query_model_rollup() or {}
        by_rtm = rollup.get("by_runtime_model") or []
        if not by_rtm:
            return {}
        # Global per-model totals = sum across runtimes (a session belongs to
        # exactly one runtime by session-id prefix, so distinct-session counts
        # don't double-count when summed).
        model_turns: dict = {}
        model_sessions: dict = {}
        for r in by_rtm:
            m = (r.get("model") or "").strip()
            if not m:
                continue
            model_turns[m] = model_turns.get(m, 0) + int(r.get("turns") or 0)
            model_sessions[m] = model_sessions.get(m, 0) + int(r.get("sessions") or 0)
        if not model_turns:
            return {}
        switches = [
            {"session": s.get("session", ""), "from_model": s.get("from_model", ""),
             "to_model": s.get("to_model", "")}
            for s in (rollup.get("switches") or [])
        ]
        total_turns = sum(model_turns.values())
        sorted_models = sorted(model_turns.items(), key=lambda x: -x[1])
        primary_model = sorted_models[0][0] if sorted_models else ""
        models_out = [{
            "model": m, "turns": t, "sessions": model_sessions.get(m, 0),
            "share_pct": round(t / total_turns * 100, 2) if total_turns else 0,
        } for m, t in sorted_models]
        return {"models": models_out, "switches": switches,
                "total_turns": total_turns, "primary_model": primary_model}
    except Exception as _e:
        log.debug("model attribution snapshot build failed: %s", _e)
        return {}


# Cross-runtime builtin/runtime prefixes — mirrors the frontend `_cmRuntimeOf`
# and `_CM_RT_LABEL` keys (agent_type is always "openclaw"; the runtime is the
# session-id prefix). Keep in sync with clawscope/static/js/app.js.
_RUNTIME_PREFIXES = frozenset({
    "picoclaw", "nanoclaw", "hermes", "claude_code", "codex", "cursor",
    "aider", "goose", "opencode", "qwen_code",
})


def _runtime_of_session(sid: str) -> str:
    """Runtime for a session id = its prefix before ':' if it's a known
    non-OpenClaw runtime, else 'openclaw'. Mirrors frontend `_cmRuntimeOf`."""
    sid = sid or ""
    i = sid.find(":")
    if i > 0:
        p = sid[:i].lower()
        if p in _RUNTIME_PREFIXES:
            return p
    return "openclaw"


def _build_runtime_summary(limit: int = 20000):
    """Per-runtime rollup so the cloud Models / Cost / Overview tabs can scope
    aggregates to the selected runtime for real (not just show a note).

    Buckets the DuckDB events by runtime (session-id prefix) on the daemon's
    OWN store handle. Each runtime gets a per-turn model-attribution block in
    the SAME shape as ``_build_model_attribution`` (``models``/``total_turns``/
    ``primary_model``) plus ``tokens``/``cost_usd``/``sessions``, so the cloud
    Models interceptor can return ``runtimeSummary[rt]`` verbatim and the
    Overview headline can read the per-runtime totals. Bounded (≈10 runtimes ×
    a 15-model list) so it stays tiny in the shared snapshot. Best-effort: any
    failure yields ``{}``.
    """
    try:
        from collections import defaultdict
        from clawscope import local_store as _ls

        store = _ls.get_store()
        if store is None:
            return {}
        # Uncapped SQL rollup over the FULL events table. The previous
        # query_events(limit=20000) scan returned only the 20k most-recent events
        # GLOBALLY, so a high-volume runtime (claude_code at 100k+ events)
        # consumed the entire budget — smaller runtimes (goose/hermes/opencode/
        # qwen_code) dropped out of the snapshot entirely and the big runtime was
        # undercounted ~5× (#web-accuracy). The ``limit`` kwarg is retained for
        # signature compatibility but no longer caps the aggregate.
        rollup = store.query_model_rollup() or {}
        by_runtime = rollup.get("by_runtime") or {}
        by_rtm = rollup.get("by_runtime_model") or []
        # NOTE: we no longer early-return on empty events — a node that ONLY ever
        # sent OTLP traces (a pure OpenLLMetry app, no OpenClaw sessions) has no
        # events but DOES have foreign-app spans to surface below.
        rt_models: dict = defaultdict(dict)  # rt -> {model: {turns, sessions}}
        for r in by_rtm:
            rt = r.get("runtime") or "openclaw"
            m = (r.get("model") or "").strip()
            if not m:
                continue
            rt_models[rt][m] = {
                "turns": int(r.get("turns") or 0),
                "sessions": int(r.get("sessions") or 0),
            }
        rt_switches: dict = defaultdict(int)
        for s in (rollup.get("switches") or []):
            rt_switches[s.get("runtime") or "openclaw"] += 1
        # Per-runtime rolling 7-day + 30-day token/cost windows (#3004) so the
        # cloud Cost cards can show REAL week/month per-runtime numbers instead
        # of standing in lifetime. Sourced from the materialized
        # ``rollup_runtime_daily`` table (#2988): one cheap read, no event scan
        # (FLYWHEEL 1e). Naming mirrors the existing ``tokens_24h`` /
        # ``cost_24h_usd`` rolling fields. ``rt -> {tokens_7d, cost_7d,
        # tokens_30d, cost_30d}``.
        rt_windows: dict = {}
        try:
            from datetime import datetime as _dt, timedelta as _td
            _now = _dt.now()
            _d7 = (_now - _td(days=6)).strftime("%Y-%m-%d")
            _d30 = (_now - _td(days=29)).strftime("%Y-%m-%d")
            for r in (store.query_rollup_runtime_daily(
                since=_d30, limit=10000,
            ) or []):
                d = str(r.get("day") or "")[:10]
                if not d:
                    continue
                rt = (r.get("runtime") or "").strip() or "openclaw"
                w = rt_windows.setdefault(rt, {
                    "tokens_7d": 0, "cost_7d": 0.0,
                    "tokens_30d": 0, "cost_30d": 0.0,
                })
                tk = int(r.get("tokens") or 0)
                ct = float(r.get("cost_usd") or 0.0)
                w["tokens_30d"] += tk
                w["cost_30d"] += ct
                if d >= _d7:
                    w["tokens_7d"] += tk
                    w["cost_7d"] += ct
        except Exception as _e_w:
            log.debug("runtime summary 7d/30d window build failed: %s", _e_w)
            rt_windows = {}
        out: dict = {}
        # Union of runtimes seen in the per-runtime totals, the per-model rows,
        # and the rolling-window rollup (a runtime with only model-less events,
        # or one present only in rollup_runtime_daily, still gets a card).
        for rt in set(by_runtime) | set(rt_models) | set(rt_windows):
            totals = by_runtime.get(rt) or {}
            models = rt_models.get(rt) or {}
            total = sum(mm["turns"] for mm in models.values())
            sorted_models = sorted(models.items(), key=lambda x: -x[1]["turns"])
            models_out = [{
                "model": m, "turns": mm["turns"],
                "sessions": mm["sessions"],
                "share_pct": round(mm["turns"] / total * 100, 2) if total else 0,
            } for m, mm in sorted_models[:15]]
            _w = rt_windows.get(rt) or {}
            out[rt] = {
                "sessions": int(totals.get("sessions") or 0),
                "turns": total,
                "tokens": int(totals.get("tokens") or 0),
                "cost_usd": round(float(totals.get("cost_usd") or 0.0), 4),
                # LIFETIME cost_usd above; rolling last-24h slice for the
                # dual-column UI.
                "cost_24h_usd": round(float(totals.get("cost_24h_usd") or 0.0), 4),
                "tokens_24h": int(totals.get("tokens_24h") or 0),
                # Rolling 7-day + 30-day windows (#3004) for the cloud Cost
                # week/month cards; sourced from rollup_runtime_daily.
                "tokens_7d": int(_w.get("tokens_7d") or 0),
                "cost_7d_usd": round(float(_w.get("cost_7d") or 0.0), 4),
                "tokens_30d": int(_w.get("tokens_30d") or 0),
                "cost_30d_usd": round(float(_w.get("cost_30d") or 0.0), 4),
                "primary_model": sorted_models[0][0] if sorted_models else "",
                "total_turns": total,
                "models": models_out,
                "switch_count": rt_switches.get(rt, 0),
            }
        # Fold in foreign OTLP / OpenLLMetry apps (#2822/#2853 follow-up). These
        # derive ``agent_type`` from the resource ``service.name`` and have NO
        # session-id prefix, so they appear in NONE of the buckets above. One
        # cheap GROUP BY agent_type over the spans table (daemon snapshot timer,
        # NOT per request — FLYWHEEL 1e) surfaces them as first-class runtimes so
        # the switcher dropdown + the inventory roster can scope to them.
        try:
            _merge_otlp_apps_into_summary(out, store)
        except Exception as _eo:
            log.debug("otlp app summary merge failed: %s", _eo)
        return out
    except Exception as _e:
        log.debug("runtime summary snapshot build failed: %s", _e)
        return {}


# Defensive cap on how many distinct OTLP/custom apps we surface in the shared
# snapshot (top-N by recent activity). A misconfigured fleet could otherwise emit
# hundreds of service.names; we keep the snapshot tiny and log when we truncate
# (no SILENT cap — FLYWHEEL). Override with CLAWSCOPE_OTLP_APP_CAP.
_OTLP_APP_CAP = int(os.environ.get("CLAWSCOPE_OTLP_APP_CAP", "50") or "50")


def _humanize_service_name(service_name: str, agent_type: str) -> str:
    """Friendly display label for a foreign OTLP app row.

    ``agent_type`` is the slugified service.name (#2822: lowercased, non-alnum
    -> '_'); the original ``service.name`` is the better label when present.
    'custom' (the #2822 fallback when service.name was absent) reads as
    'Custom (OTel)' so it never looks like a real product name. Otherwise we
    title-case the slug ('my_app' -> 'My App'). Always tagged '(OTel)' so a
    bring-your-own-agent app is visibly distinct from a native runtime.
    """
    at = (agent_type or "").strip().lower()
    if at == "custom":
        return "Custom (OTel)"
    base = (service_name or "").strip()
    if not base:
        base = (agent_type or "").replace("_", " ").replace("-", " ").strip()
        base = " ".join(w.capitalize() for w in base.split()) or (agent_type or "app")
    return f"{base} (OTel)"


def _merge_otlp_apps_into_summary(out: dict, store) -> None:
    """Add one ``runtimeSummary`` entry per foreign OTLP/custom app.

    Mutates ``out`` in place. Each entry mirrors the session-prefix runtime
    shape (so every existing consumer — Models interceptor, inventory builder,
    Overview headline — reads it verbatim) PLUS:
      - ``otlp = True`` so the frontend knows this runtime is filtered by
        ``agent_type`` (no session-id prefix) rather than the prefix path.
      - ``display_name`` (a humanized service name) so the dropdown/roster reads
        'My App (OTel)', never the raw slug.
    Excludes the 12 known session-prefix runtimes + ``openclaw`` so a native
    runtime can NEVER be re-bucketed here (the pre-#2822 mis-bucket bug).
    """
    if store is None:
        return
    exclude = set(_RUNTIME_PREFIXES) | {"openclaw", "nemoclaw"}
    rows = store.query_otlp_app_rollup(
        exclude_agent_types=exclude, limit=_OTLP_APP_CAP + 1,
    )
    if not rows:
        return
    if len(rows) > _OTLP_APP_CAP:
        log.warning(
            "otlp app rollup truncated: %d apps observed, surfacing top %d by "
            "recent activity (raise CLAWSCOPE_OTLP_APP_CAP)",
            len(rows), _OTLP_APP_CAP,
        )
        rows = rows[:_OTLP_APP_CAP]
    for r in rows:
        at = (r.get("agent_type") or "").strip()
        if not at:
            continue
        # Never clobber a real session-prefix runtime that happens to share a key
        # (belt-and-braces; the query already excludes them).
        if at.lower() in exclude or at in out:
            continue
        primary = r.get("primary_model") or ""
        out[at] = {
            "sessions": int(r.get("sessions") or 0),
            "turns": int(r.get("turns") or 0),
            "tokens": int(r.get("tokens") or 0),
            "cost_usd": round(float(r.get("cost_usd") or 0.0), 4),
            "primary_model": primary,
            "total_turns": int(r.get("turns") or 0),
            "models": (
                [{"model": primary, "turns": int(r.get("turns") or 0),
                  "sessions": int(r.get("sessions") or 0), "share_pct": 100}]
                if primary else []
            ),
            "switch_count": 0,
            # Markers the inventory builder + frontend use to treat this as an
            # OTLP app (agent_type filter, not session-prefix).
            "otlp": True,
            "display_name": _humanize_service_name(r.get("service_name") or "", at),
            "traces": int(r.get("traces") or 0),
            "spans": int(r.get("spans") or 0),
        }


# Friendly per-runtime label map for the Agent Inventory roster. Local-only
# build: OpenClaw is the only runtime.
_INV_RT_LABELS = {"openclaw": "OpenClaw"}


def _build_agent_inventory(
    runtime_summary,
    outcomes_by_rt,
    activity_by_rt,
    tool_groups,
    eval_summary,
    detected_runtimes,
    agent_meta,
    node_id,
):
    """Compose the Agent-Inventory roster from ALREADY-computed rollups.

    Authoritative roster source = ``runtime_summary`` KEYS (each is a
    ``_runtime_of_session`` prefix; ``openclaw`` is always present as the
    default bucket). Each key becomes ONE row, enriched with ``detectedRuntimes``
    (display name / running / workspace) and the local ``agent_meta`` owner
    label. This is the inverse of joining on detect_all() adapter names, which
    would orphan OpenClaw (not a family adapter) and any bare-UUID session.

    Returns ``(node_wide, by_runtime)``:
    - ``node_wide``: ``{nodeId, agents:[...], nodeWideToolGroups, nodeWideEval,
      total}`` — the whole roster (the cloud serves this when no runtime is
      selected).
    - ``by_runtime``: ``{rt: {nodeId, agents:[<single row>], total:1}}`` — one
      slice per runtime so the cloud interceptor can answer ``?runtime=<rt>``
      with ONLY that runtime's row (the per-runtime no-leak contract). An absent
      runtime is simply not a key, so the interceptor returns ZERO for it.

    Foreign OTLP / OpenLLMetry apps (post #2822) derive ``agent_type`` from the
    resource ``service.name`` with NO session-id prefix. ``_build_runtime_summary``
    now folds them in (one cheap GROUP BY agent_type on the daemon snapshot timer,
    NOT a request-path scan — FLYWHEEL 1e), tagged ``otlp=True`` + ``display_name``.
    They flow through here automatically and get their own roster row, identified
    by ``agent_type`` (the per-runtime no-leak slice scopes them by agent_type,
    not session prefix). The 12 session-prefix runtimes are unaffected.

    Best-effort: never raises (any failure yields empty slices).
    """
    try:
        rs = runtime_summary if isinstance(runtime_summary, dict) else {}
        det = detected_runtimes if isinstance(detected_runtimes, list) else []
        det_by_name = {d.get("name"): d for d in det if isinstance(d, dict) and d.get("name")}
        meta = agent_meta if isinstance(agent_meta, dict) else {}

        # OpenClaw is the default bucket: present whenever it has data, even
        # though _detect_family_runtimes never returns it (family-only).
        oc_present = "openclaw" in rs

        agents = []
        for rt, summ in rs.items():
            if not isinstance(summ, dict):
                continue
            d = det_by_name.get(rt) or {}
            is_otlp = bool(summ.get("otlp"))
            label = (
                # OTLP apps carry their own humanized 'My App (OTel)' label;
                # they have no _INV_RT_LABELS / detected-runtime entry.
                (summ.get("display_name") if is_otlp else None)
                or _INV_RT_LABELS.get(rt)
                or d.get("displayName")
                or rt
            )
            if rt == "openclaw":
                detected = bool(oc_present)
            elif is_otlp:
                # An OTLP app is "detected" iff it has emitted spans (it has, or
                # it wouldn't be in runtime_summary). It is not a local process
                # we can heartbeat, so ``running`` stays False, labeled honestly.
                detected = True
            else:
                detected = rt in det_by_name
            mrow = meta.get(rt) or {}
            agents.append({
                "agentKey": rt,
                "displayName": label,
                "detected": detected,
                # Foreign OpenLLMetry/OTLP app (no session-id prefix): the
                # frontend scopes it by agent_type, not the prefix path, and the
                # roster labels it as a bring-your-own-agent app.
                "otlp": is_otlp,
                # process-presence for family runtimes (only OpenClaw/NemoClaw
                # emit a real heartbeat); labeled honestly in the UI tooltip.
                "running": bool(d.get("running", False)),
                "workspace": d.get("workspace", "") or "",
                "sessions": summ.get("sessions", 0),
                "turns": summ.get("turns", 0),
                "tokens": summ.get("tokens", 0),
                "costUsd": round(float(summ.get("cost_usd", 0.0) or 0.0), 4),
                # LIFETIME (costUsd) vs rolling-24h split for the dual-column roster.
                "cost24hUsd": round(float(summ.get("cost_24h_usd", 0.0) or 0.0), 4),
                "tokens24h": summ.get("tokens_24h", 0),
                "primaryModel": summ.get("primary_model", "") or "",
                # already bounded to 15 in runtime_summary; trim to 5 for size.
                "models": (summ.get("models") or [])[:5],
                "switchCount": summ.get("switch_count", 0),
                "outcome": (outcomes_by_rt or {}).get(rt),
                "activityToday": (activity_by_rt or {}).get(rt),
                "owner": mrow.get("owner"),
                "notes": mrow.get("notes"),
                "ownerUpdatedAt": mrow.get("updated_at"),
            })

        # Stable order: openclaw first, then by cost desc, then name.
        agents.sort(key=lambda a: (
            0 if a["agentKey"] == "openclaw" else 1,
            -float(a.get("costUsd") or 0.0),
            a.get("displayName") or "",
        ))

        node_wide = {
            "nodeId": node_id,
            "agents": agents,
            # NODE-WIDE (not per-agent): tool provenance counts + eval summary
            # are cross-runtime (query_eval_summary has no runtime param; the
            # tool_catalog groups are cross-runtime). They live in the header
            # strip labeled "node tools" / "node eval", never as a per-row
            # column that would imply a per-agent number it cannot back.
            "nodeWideToolGroups": tool_groups if isinstance(tool_groups, dict) else {},
            "nodeWideEval": eval_summary if isinstance(eval_summary, dict) else {},
            "total": len(agents),
        }
        by_runtime = {}
        for a in agents:
            rt = a["agentKey"]
            by_runtime[rt] = {
                "nodeId": node_id,
                "agents": [a],
                "total": 1,
            }
        return node_wide, by_runtime
    except Exception as _e:
        log.debug("agent inventory snapshot build failed: %s", _e)
        return {"nodeId": node_id, "agents": [], "nodeWideToolGroups": {},
                "nodeWideEval": {}, "total": 0}, {}


# #1911: bound the tool deep-dive detail before it rides the shared ~170 KB
# encrypted snapshot. The local dashboard keeps the full input/output
# (``_TOOL_DETAIL_CAP`` in routes/sessions.py); the cloud Embodied tab gets a
# preview within a per-transcript budget and an "open locally" hint.
_SNAP_TOOL_FIELD_CAP = 600   # per tool input/output preview
_SNAP_TOOL_BUDGET = 8000     # per-transcript total tool-detail budget


def _project_snapshot_messages(msgs):
    """Strip the raw payload (#1895, ~12 KB each) and trim each tool turn's
    input/output to a budgeted preview so the Embodied transcripts stay small in
    the shared snapshot. Tool *names* are always kept — they're the headline of
    the deep-dive and cost nothing."""
    out = []
    spent = 0
    for m in msgs:
        if not isinstance(m, dict):
            out.append(m)
            continue
        m = {k: v for k, v in m.items() if k != "raw"}
        tool = m.get("tool")
        if isinstance(tool, dict):
            tool = dict(tool)
            for fld in ("input", "output"):
                v = tool.get(fld)
                if not isinstance(v, str) or not v:
                    continue
                if spent >= _SNAP_TOOL_BUDGET:
                    tool[fld] = "… (open locally for full tool detail)"
                    continue
                cap = min(_SNAP_TOOL_FIELD_CAP, _SNAP_TOOL_BUDGET - spent)
                if len(v) > cap:
                    tool[fld] = v[:cap] + f"\n… (truncated, {len(v)} chars; open locally)"
                spent += min(len(v), cap)
            m["tool"] = tool
        out.append(m)
    return out


_TITLE_MAX_CHARS = 80


def _derive_transcript_title(msgs):
    """Return a ChatGPT-style title for the session from the first user message.

    The transcript dict produced by ``_try_local_store_transcript`` normalises
    both Anthropic-shape (``role: user``, ``content`` str or block list) and
    OpenClaw v3 (``prompt.submitted`` events surfaced with ``role: user``).
    We just need the first text we can extract from those user turns; anything
    else (system/assistant/tool/error) is skipped. Stripped of leading/trailing
    whitespace, collapsed-newlines, capped to ``_TITLE_MAX_CHARS`` with an
    ellipsis when truncated. Returns ``""`` when nothing usable is found — the
    renderer falls back to the legacy display label.
    """
    if not isinstance(msgs, (list, tuple)):
        return ""
    for m in msgs:
        if not isinstance(m, dict):
            continue
        if m.get("role") != "user":
            continue
        c = m.get("content")
        text = ""
        if isinstance(c, str):
            text = c
        elif isinstance(c, list):
            for block in c:
                if isinstance(block, dict) and block.get("type") == "text":
                    t = block.get("text")
                    if isinstance(t, str) and t.strip():
                        text = t
                        break
                elif isinstance(block, str) and block.strip():
                    text = block
                    break
        if not text:
            # Some adapters write the prompt under a sibling key.
            for fld in ("text", "prompt", "finalPromptText"):
                v = m.get(fld)
                if isinstance(v, str) and v.strip():
                    text = v
                    break
        text = " ".join((text or "").split())  # collapse all whitespace runs
        if not text:
            continue
        if len(text) > _TITLE_MAX_CHARS:
            return text[: _TITLE_MAX_CHARS - 1].rstrip() + "…"
        return text
    return ""


def _build_transcripts(limit_sessions=8, msg_cap=80, extra_sids=None):
    """Recent per-session transcripts for the cloud Embodied tab.

    Built on the daemon's OWN store handle (a read-only re-open deadlocks the
    write lock — same trap as model attribution). Returns ``{session_id:
    <transcript dict>}`` for the most-recent sessions, message-capped to bound
    the encrypted snapshot size. The transcript dict matches what
    ``/api/transcript/<id>`` returns, so the cloud just hands it to the
    existing Embodied renderer.

    ``extra_sids`` are session ids that MUST be included even if they fall
    outside the most-recent-N window — e.g. ACTIVE sub-agents, so the cloud
    Active Tasks click-through ("see what this sub-agent is doing") has a
    transcript to render. Best-effort -> {}.
    """
    try:
        from clawscope import local_store as _ls
        import routes.sessions as _s

        store = _ls.get_store()
        if store is None:
            return {}
        from clawscope.config import hide_clawscope_session
        evs = store.query_events(limit=5000)  # DESC by ts (most recent first)
        recent_sids = []
        for e in (evs or []):
            sid = (e.get("session_id") or "").strip()
            # Hide ClawScope's own helper sessions (clawscope-*) from the cloud
            # snapshot too — they're plumbing, not the user's agent activity.
            if sid and not hide_clawscope_session(sid) and sid not in recent_sids:
                recent_sids.append(sid)
            if len(recent_sids) >= limit_sessions:
                break
        # Always include explicitly-requested sessions (active sub-agents).
        for sid in (extra_sids or []):
            sid = (sid or "").strip()
            if sid and sid not in recent_sids:
                recent_sids.append(sid)
        if not recent_sids:
            return {}
        out = {}
        for sid in recent_sids:
            try:
                rows = store.query_events(session_id=sid, limit=10000)
                t = _s._try_local_store_transcript(sid, _events=rows)
            except Exception:
                t = None
            if t and t.get("messages"):
                msgs = t["messages"]
                # ChatGPT-style title: derive from the first user message on the
                # FULL message list (before we cap to the last msg_cap turns —
                # otherwise long sessions lose their title because the opening
                # prompt got dropped). +~60 bytes per session in the snapshot;
                # well under the field-bloat budget, see
                # feedback_snapshot_transcript_field_bloat.md. Frontend falls
                # back to t.name/sid when absent (old daemons / old snapshots).
                try:
                    title = _derive_transcript_title(msgs)
                except Exception:
                    title = ""
                if len(msgs) > msg_cap:
                    t = dict(t)
                    msgs = msgs[-msg_cap:]
                    t["messages"] = msgs
                    t["_truncated"] = True
                # Perf: the per-message `raw` payload (#1895) can be ~12 KB each
                # and the tool deep-dive (#1911) carries input/output; shipping
                # them in full for 8 sessions × 80 msgs would bloat the shared
                # snapshot from ~170 KB to multiple MB. Strip raw and trim tool
                # detail to a budgeted preview; the full detail stays on the
                # local dashboard.
                t["messages"] = _project_snapshot_messages(msgs)
                if title:
                    t["title"] = title
                # Trial-bug fix: stamp the runtime so the cloud transcripts tab
                # can filter by runtime (was unset -> every session looked like
                # openclaw, so "Claude Code" filter showed "no sessions").
                t["runtime"] = _runtime_of_session(sid)
                out[sid] = t
        return out
    except Exception as _e:
        log.debug("transcripts snapshot build failed: %s", _e)
        return {}


def _build_autonomy_snapshot():
    """Autonomy block for the cloud snapshot (same shape as /api/autonomy).

    Trial-bug fix: the Overview "How independent is your agent?" card fetches
    /api/autonomy, which is empty on the hosted dashboard (no DuckDB) because no
    snapshot slice carried it -> the card was stuck on "Just getting started".
    Reuses the store-backed compute from routes.autonomy (best-effort -> empty).
    """
    try:
        from routes.autonomy import _try_local_store_autonomy, _empty_response
        try:
            r = _try_local_store_autonomy()
        except Exception:
            r = None
        return r if r is not None else _empty_response()
    except Exception:
        return {}


def _build_usage_snapshot():
    """Usage tab slices (anomalies, cost-comparison, cache-trends, cost-breakdown,
    spend-optimization, forecast). Trial-bug #12: these Usage cards were blank on
    the hosted dashboard (the /api/usage/* + /api/sessions/cost-breakdown routes
    return empty without DuckDB and had no interceptor). Reuses the store-backed
    fast-paths; each returns {} when the builder defers."""
    out = {}
    def _safe(fn):
        try:
            r = fn()
            return r if r is not None else {}
        except Exception:
            return {}
    try:
        from routes.usage import (
            _try_local_store_anomalies, _try_local_store_cost_comparison,
            _try_local_store_cache_trends, _try_local_store_spend_optimization,
            _try_local_store_usage_forecast,
        )
        out["anomalies"] = _safe(_try_local_store_anomalies)
        out["costComparison"] = _safe(_try_local_store_cost_comparison)
        out["cacheTrends"] = _safe(lambda: _try_local_store_cache_trends(30))
        out["spendOptimization"] = _safe(_try_local_store_spend_optimization)
        out["forecast"] = _safe(_try_local_store_usage_forecast)
    except Exception:
        pass
    try:
        from routes.sessions import _try_local_store_cost_breakdown
        out["costBreakdown"] = _safe(_try_local_store_cost_breakdown)
    except Exception:
        out["costBreakdown"] = {}
    return out


def _build_approvals_audit_snapshot():
    """Approvals audit slice (mirrors /api/approvals-audit). Trial-bug #22: the
    Policy tab's exec-approval audit was blank on the hosted dashboard."""
    try:
        from routes.policy import _approvals_audit_payload
        return _approvals_audit_payload(limit=100)
    except Exception:
        return {}


def _build_security_integrity_snapshot():
    """Tamper-evident hash-chain verify slice (mirrors /api/security/integrity).

    Cloud has no local DuckDB, so without this slice the Security tab's
    Integrity card would render blank on the hosted dashboard. Built on the
    daemon's OWN store handle (the daemon owns the writer lock; never re-open
    read_only here — that bricks the writer). Returns the same
    ``{ok, status, chain_length, pre_chain, first_break}`` shape the route
    serves. Never raises."""
    try:
        from clawscope import local_store
        raw = local_store.get_store().verify_integrity()
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    status = raw.get("status") or "unknown"
    return {
        "ok": True if status == "valid" else (False if status == "invalid" else None),
        "status": status,
        "chain_length": int(raw.get("checked") or 0),
        "pre_chain": int(raw.get("pre_chain") or 0),
        "first_break": raw.get("broken_at"),
    }


def _build_audit_log_snapshot(limit=25):
    """Recent Enterprise audit-log slice (mirrors /api/security/audit).

    The append-only audit store is SQLite at ``~/.clawscope/audit.db`` on the
    local node; cloud can't read it, so it ships here for the Security tab's
    recent-activity feed on the hosted dashboard. Never raises."""
    try:
        from clawscope import audit as _audit
        entries = _audit.read_audit_log(limit=limit)
        return {
            "entries": entries,
            "event_types": _audit.event_types(),
            "count": len(entries),
        }
    except Exception:
        return {"entries": [], "event_types": [], "count": 0}


def _build_harness_snapshot():
    """Harness tab slice: templates + per-runtime data blobs. Trial-bug #10:
    the Harness tab was blank ("Loading harness view...") on the hosted
    dashboard (no slice + no interceptor)."""
    out = {"templates": {}, "runtimes": [], "dataByRuntime": {}}
    try:
        from clawscope import harness_templates as _ht
        tmpls = _ht.all_templates()
        out["templates"] = tmpls
        out["runtimes"] = sorted(tmpls.keys())
        from routes.harness import _harness_data_for
        for _rt in out["runtimes"]:
            try:
                out["dataByRuntime"][_rt] = _harness_data_for(_rt)
            except Exception:
                pass
    except Exception:
        pass
    return out


def _build_cron_health_summary_snapshot():
    """Cron health summary slice (mirrors /api/cron/health-summary). Trial-bug
    fix: the "Cron Health Monitor" card was blank on the hosted dashboard."""
    try:
        from routes.crons import _try_local_store_cron_health_summary
        r = _try_local_store_cron_health_summary()
        return r if r is not None else {}
    except Exception:
        return {}


def _build_flow_runs_snapshot(limit=60):
    """Flow runs slice (mirrors /api/flow/runs). Trial-bug fix: the Flow "Runs"
    subtab was blank on the hosted dashboard (no interceptor + no slice)."""
    try:
        from clawscope import local_store as _ls
        runs = _ls.get_store().query_flow_runs(limit=limit) or []
        return {
            "runs": runs, "count": len(runs),
            "_source": "local_store" if runs else "empty",
            "capped_at_24h": False,
        }
    except Exception:
        return {"runs": [], "count": 0, "_source": "empty", "capped_at_24h": False}


def _build_flow_lanes_snapshot():
    """Active session lanes slice (mirrors /api/flow/lanes): sessions touched in
    the last 30 minutes. Trial-bug fix: "Active Session Lanes" was blank."""
    try:
        from datetime import datetime as _D, timezone as _TZ, timedelta as _TD
        active_since = (_D.now(_TZ.utc) - _TD(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        from clawscope import local_store as _ls
        runs = _ls.get_store().query_flow_runs(since=active_since, limit=50) or []
        lanes = [{
            "session_id":    r.get("session_id") or "",
            "session_short": (r.get("session_id") or "")[:8],
            "channel":       r.get("channel") or "cli",
            "event_count":   int(r.get("event_count") or 0),
            "started_at":    r.get("started_at") or "",
            "updated_at":    r.get("updated_at") or "",
            "status":        "failed" if r.get("has_error") else "active",
        } for r in runs]
        return {"lanes": lanes, "_source": "local_store" if lanes else "empty"}
    except Exception:
        return {"lanes": [], "_source": "empty"}


def _build_memory_access(limit=200):
    """Memory access log for the cloud Memory tab (issue #1896).

    Built on the daemon's OWN store handle. Mirrors the OSS /api/memory-access
    endpoint by reusing routes.infra._extract_memory_accesses, so the cloud
    cm-cloud-memory-access interceptor can serve the same shape. Best-effort -> [].
    """
    try:
        from clawscope import local_store as _ls
        import routes.infra as _inf
        store = _ls.get_store()
        if store is None:
            return []
        rows = store.query_events(limit=12000)
        return _inf._extract_memory_accesses(rows, limit=limit)
    except Exception as _e:
        log.debug("memory-access snapshot build failed: %s", _e)
        return []


def _build_skills(file_cap=40000, total_cap=400000):
    """Skills list + per-skill file contents for the cloud Skills tab.

    Reuses routes.skills.compute_skills_payload() (single source of truth) for
    the list/summary, then attaches a file tree + capped file contents per skill
    so the cloud cm-cloud-skills interceptor can render the browser. Built in the
    daemon, where get_store(read_only=True) returns the writer handle (no
    brick-lock). Best-effort -> {}.
    """
    try:
        import routes.skills as _sk
        payload = _sk.compute_skills_payload()
    except Exception as _e:
        log.debug("skills snapshot build failed: %s", _e)
        return {}
    _lang = {"py": "python", "sh": "bash", "js": "javascript", "ts": "typescript",
             "json": "json", "yaml": "yaml", "yml": "yaml", "md": "markdown",
             "toml": "toml"}
    detail = {}
    total = 0
    for s in (payload.get("skills") or []):
        name = s.get("name")
        if not name:
            continue
        try:
            sdir = _sk._find_skill_dir(name)
        except Exception:
            sdir = None
        if not sdir:
            continue
        files, contents = [], {}
        try:
            for root, _dirs, fnames in os.walk(sdir):
                rel = os.path.relpath(root, sdir)
                depth = 0 if rel == "." else rel.count(os.sep) + 1
                for fn in sorted(fnames):
                    fp = os.path.join(root, fn)
                    frel = os.path.relpath(fp, sdir)
                    try:
                        fsize = os.path.getsize(fp)
                    except OSError:
                        fsize = 0
                    files.append({"path": frel, "size": fsize, "depth": depth})
                    if total < total_cap and 0 < fsize <= file_cap:
                        try:
                            with open(fp, "r", errors="replace") as fh:
                                txt = fh.read(file_cap)
                            ext = os.path.splitext(frel)[1].lstrip(".").lower()
                            contents[frel] = {"path": frel, "content": txt,
                                              "language": _lang.get(ext, "text"),
                                              "size": len(txt)}
                            total += len(txt)
                        except OSError:
                            pass
        except Exception:
            pass
        detail[name] = {
            "name": name, "description": s.get("description", ""),
            "skill_dir": sdir, "header_tokens": s.get("header_tokens", 0),
            "has_body": s.get("has_body"), "has_linked_files": s.get("has_linked_files"),
            "body_fetch_count_7d": s.get("body_fetch_count_7d", 0),
            "linked_file_read_count_7d": s.get("linked_file_read_count_7d", 0),
            "last_used_ts": s.get("last_used_ts"), "status": s.get("status"),
            "files": files, "fileContents": contents,
        }
    return {"list": payload, "detail": detail}


def _build_traces(limit_traces=5, span_cap=100):
    """Trace list + capped per-trace details for the cloud Tracing tab (#1903).

    Built on the daemon's OWN store handle. Reuses routes.tracing helpers so the
    cloud cm-cloud-tracing interceptor serves the same shape as /api/traces and
    /api/trace/<id>. Per-trace spans are capped to bound the encrypted snapshot.
    Returns {"list": [...], "detail": {trace_id: {...}}}. Best-effort -> empty.
    """
    try:
        from clawscope import local_store as _ls
        from clawscope.config import hide_clawscope_session
        import routes.tracing as _tr
        store = _ls.get_store()
        if store is None:
            return {"list": [], "detail": {}}
        rows = store.query_events(limit=14000)
        by_sid = {}
        for e in (rows or []):
            sid = (e.get("session_id") or "").strip()
            if not sid or hide_clawscope_session(sid):
                continue
            by_sid.setdefault(sid, []).append(e)
        summaries = [_tr._summarize_trace(s, ev) for s, ev in by_sid.items()]
        summaries = [t for t in summaries if t["span_count"] > 0]
        summaries.sort(key=lambda t: (t.get("start_ms") or 0), reverse=True)
        summaries = summaries[:limit_traces]
        detail = {}
        for t in summaries:
            sid = t["trace_id"]
            spans, roots = _tr._build_spans(by_sid.get(sid, []))
            truncated = len(spans) > span_cap
            if truncated:
                spans = spans[:span_cap]
                ids = {s["span_id"] for s in spans}
                for s in spans:
                    if s["parent_span_id"] and s["parent_span_id"] not in ids:
                        s["parent_span_id"] = None
                roots = [s["span_id"] for s in spans if not s["parent_span_id"]]
            # Keep a TRUNCATED per-span text in the snapshot so the cloud
            # Tracing Chat tab can show the conversation (user prompt +
            # assistant reply), not just the waterfall metadata. Previously we
            # popped `detail` entirely to save size, which left the cloud Chat
            # tab showing only the trace-title prompt and never the reply
            # (user-reported 2026-05-31). Cap each field so the bulk-text bloat
            # the pop was guarding against stays bounded: 400 chars/span ×
            # span_cap(100) × limit_traces(5) ≈ 200KB worst case.
            for s in spans:
                if s.get("detail"):
                    s["detail"] = s["detail"][:400]
                if s.get("output"):
                    s["output"] = s["output"][:400]
            detail[sid] = {
                "trace_id": sid,
                "summary": t,
                "spans": spans,
                "root_span_ids": roots,
                "agent_graph": _tr._build_agent_graph(spans),
                "_truncated": truncated,
            }
        return {"list": summaries, "detail": detail}
    except Exception as _e:
        log.debug("traces snapshot build failed: %s", _e)
        return {"list": [], "detail": {}}


def _build_turn_anatomy(limit_sessions=8, turn_cap=60):
    """Per-session turn-anatomy 'turns' for the cloud Turn-anatomy detail view.

    The cloud container has no local event store, so /api/turn-anatomy?session_id
    returns ``available: false`` there and the detail view showed "Event store
    not available here" (user-reported 2026-05-31). Ship a compact per-session
    ``turns`` slice the cm-cloud-turn-anatomy interceptor serves — built daemon
    -side from the same events as the trace slice, via the real
    ``routes.turn_anatomy._build_turns`` so the shape matches the OSS endpoint.
    Bounded: turns are short label/duration rows; limit_sessions × turn_cap.
    Returns {"detail": {session_id: {available, session_id, turns}}}.
    """
    try:
        from clawscope import local_store as _ls
        from clawscope.config import hide_clawscope_session
        import routes.turn_anatomy as _ta
        store = _ls.get_store()
        if store is None:
            return {"detail": {}}
        rows = store.query_events(limit=14000)
        by_sid = {}
        for e in (rows or []):
            sid = (e.get("session_id") or "").strip()
            if not sid or hide_clawscope_session(sid):
                continue
            by_sid.setdefault(sid, []).append(e)
        # Most-recent sessions first (by latest event ms), bounded.
        def _latest(evs):
            ms = [_ta._ts_ms(_ta._data(x).get("timestamp") or x.get("ts"))
                  for x in evs]
            return max((m for m in ms if m is not None), default=0)
        ordered = sorted(by_sid.items(), key=lambda kv: _latest(kv[1]), reverse=True)
        detail = {}
        for sid, evs in ordered[:limit_sessions]:
            turns = _ta._build_turns(evs)
            if not turns:
                continue
            detail[sid] = {"available": True, "session_id": sid,
                           "turns": turns[:turn_cap]}
        return {"detail": detail}
    except Exception as _e:
        log.debug("turn-anatomy snapshot build failed: %s", _e)
        return {"detail": {}}


# ── Self-Evolve: delegate the review to OpenClaw itself ──────────────────────
# The cloud server has no model credential, and ClawScope's gateway token is
# read-only (operator.read) — so neither can run the Self-Evolve LLM review.
# OpenClaw can: the daemon shells out to ``openclaw agent`` (a real, isolated
# session on OpenClaw's OWN credentials), parses the findings, and ships them
# in the snapshot. The session transcript also lands on disk -> DuckDB, so the
# whole thing flows local -> Redis -> cloud while ClawScope stays read-only on
# the gateway (it only invokes OpenClaw's own owner-access CLI, never opens a
# write connection). Refresh is gated + backgrounded so we never re-bill on
# every heartbeat or block the snapshot loop.

_SE_SESSION_ID = "clawscope-selfevolve"
_SE_REFRESH_SEC = 6 * 3600
_SE_LOCK = threading.Lock()
_SE_STATE = {"payload": None, "computed_at": 0.0, "running": False}


def _build_waste_flags(session_limit: int = 60, events_per_session: int = 500):
    """Per-session waste flags (#2196 item #3).

    Returns ``{session_id: [{type, severity, msg}, …]}`` for the most recent
    sessions that have any flags. Sessions with no flags are omitted so the
    snapshot only carries the signal (saves bytes; "no entry" is read as
    "clean run"). Built on the daemon's own store handle, bounded so a busy
    store can't bloat the encrypted snapshot. Never raises."""
    try:
        from clawscope import local_store as _ls
        from clawscope import waste_flags as _wf
    except Exception:
        return {}
    try:
        store = _ls.get_store()
        if store is None:
            return {}
        sessions = store.query_sessions(limit=int(session_limit))
    except Exception:
        return {}
    out: dict[str, list] = {}
    for s in sessions:
        sid = s.get("session_id")
        if not sid:
            continue
        try:
            events = store.query_events(session_id=sid, limit=int(events_per_session))
        except Exception:
            continue
        try:
            signals = _wf.compute_signals_from_events(events)
            flags = _wf.compute_flags(signals)
        except Exception:
            continue
        if flags:
            out[str(sid)] = flags
    return out


def _build_health_timeline(session_limit: int = 60, events_per_session: int = 500,
                           dots_per_runtime: int = 30):
    """Per-runtime sparkline of recent runs (#2196 item #4).

    Returns ``{"runtimes": [{"runtime": str, "dots": [...]}, …]}`` where each
    dot summarises one session — severity is ``red`` for any real error
    (post #2202 benign-error filtering), ``yellow`` for any waste flag
    (#2215), ``green`` otherwise. Runtimes are derived from the session-id
    prefix (cf. ``waste_flags.runtime_from_session_id``); openclaw sessions
    (raw UUIDs) bucket under ``"openclaw"``.

    Daemon-only (uses the writer-owned store handle). Best-effort + bounded
    so a busy store can't bloat the encrypted snapshot.
    """
    try:
        from clawscope import local_store as _ls
        from clawscope import waste_flags as _wf
    except Exception:
        return {"runtimes": []}
    try:
        store = _ls.get_store()
        if store is None:
            return {"runtimes": []}
        sessions = store.query_sessions(limit=int(session_limit))
    except Exception:
        return {"runtimes": []}

    buckets: dict[str, list] = {}
    for s in sessions:
        sid = s.get("session_id")
        if not sid:
            continue
        try:
            events = store.query_events(session_id=sid, limit=int(events_per_session))
        except Exception:
            continue
        try:
            signals = _wf.compute_signals_from_events(events)
            flags = _wf.compute_flags(signals)
            error_count = sum(1 for e in events if _wf.event_is_real_error(e))
        except Exception:
            continue
        try:
            cost = float(s.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
        runtime = _wf.runtime_from_session_id(sid)
        buckets.setdefault(runtime, []).append({
            "session_id": str(sid),
            "started_at": s.get("started_at"),
            "updated_at": s.get("updated_at"),
            "severity": _wf.severity_from_counts(error_count, len(flags)),
            "error_count": error_count,
            "flag_count": len(flags),
            "flag_types": [f.get("type") for f in flags],
            "cost_usd": cost,
        })

    runtimes_out = []
    for runtime, dots in buckets.items():
        # most-recent-first within each runtime, then cap so the slice stays
        # small enough to fit comfortably in the encrypted snapshot.
        dots.sort(key=lambda d: (d.get("started_at") or ""), reverse=True)
        runtimes_out.append({"runtime": runtime, "dots": dots[: int(dots_per_runtime)]})
    # Sort runtimes by their freshest dot so the dashboard shows active ones
    # first (deterministic for empty buckets via runtime name fallback).
    runtimes_out.sort(
        key=lambda r: (
            (r["dots"][0].get("started_at") if r["dots"] else "") or "",
            r["runtime"],
        ),
        reverse=True,
    )
    return {"runtimes": runtimes_out}


def _build_resolved_errors(limit: int = 5000):
    """Per-event resolved-error markers (#2196 item #5).

    Returns ``{event_id: {resolved_at, note}}`` for every entry currently in
    the ``resolved_errors`` table. Built on the daemon's own store handle.
    Best-effort; an empty map is returned on any failure or when the table is
    empty (== nothing resolved)."""
    try:
        from clawscope import local_store as _ls
        store = _ls.get_store()
        if store is None:
            return {}
        return store.query_resolved_errors(limit=int(limit)) or {}
    except Exception:
        return {}


def _resolve_openclaw_bin():
    """Find the ``openclaw`` binary. The daemon runs under launchd with a
    minimal PATH, so ``shutil.which`` alone often misses Homebrew installs."""
    import shutil

    found = shutil.which("openclaw")
    if found:
        return found
    for cand in (
        "/opt/homebrew/bin/openclaw",
        "/usr/local/bin/openclaw",
        os.path.expanduser("~/.local/bin/openclaw"),
        "/usr/bin/openclaw",
    ):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def run_openclaw_cron(subcmd, extra_args=None, timeout=40):
    """Run ``openclaw cron <subcmd> [args] --json`` and parse the result.

    This is the v3-correct way to MUTATE crons. OpenClaw v3 removed the
    ``cron`` tool from the gateway's ``/tools/invoke`` surface (it returns
    ``Tool not available: cron``), and ClawScope's gateway token is
    ``operator.read`` only, so the legacy ``_gw_invoke("cron", {...})`` path
    in routes/crons.py is dead for every write. The official CLI talks to the
    Gateway scheduler with OpenClaw's OWN credentials — same escape hatch the
    Self-Evolve "Fix" feature uses for ``openclaw agent``.

    ``openclaw`` is a Node script; under the daemon's launchd PATH ``node``
    isn't found, so we augment PATH with the bin's dir + the usual install
    locations (mirrors ``_action_selfevolve_fix``).

    Returns a dict::

        {ok: bool, result: <parsed JSON | None>, error: str,
         scope_pending: bool, raw: str}

    ``scope_pending`` is True when the gateway rejects the write because the
    device needs a scope upgrade approved (``pairing required`` /
    ``scope upgrade pending approval``) — the caller surfaces an actionable
    "approve the device pairing" message instead of a generic failure.
    """
    binp = _resolve_openclaw_bin()
    if not binp:
        return {"ok": False, "result": None, "scope_pending": False,
                "error": "openclaw CLI not found on this machine", "raw": ""}
    env = dict(os.environ)
    node_dirs = [
        os.path.dirname(binp),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.expanduser("~/.local/bin"),
    ]
    env["PATH"] = os.pathsep.join(node_dirs + [env.get("PATH", "/usr/bin:/bin")])
    # Only some subcommands accept --json (add/rm + the read commands); enable/
    # disable/run/edit reject it with "unknown option '--json'". Append it only
    # where supported so writes don't fail on an unrecognised flag.
    _JSON_OK = {"add", "create", "rm", "list", "status", "runs", "show"}
    cmd = [binp, "cron", subcmd] + list(extra_args or [])
    if subcmd in _JSON_OK:
        cmd.append("--json")
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "result": None, "scope_pending": False,
                "error": "openclaw cron %s timed out" % subcmd, "raw": ""}
    except Exception as e:
        return {"ok": False, "result": None, "scope_pending": False,
                "error": str(e)[:400], "raw": ""}

    blob = (proc.stdout or "") + "\n" + (proc.stderr or "")
    low = blob.lower()
    scope_pending = (
        "pairing required" in low
        or "scope upgrade" in low
        or "more scopes than currently approved" in low
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "exit %d" % proc.returncode).strip()
        if scope_pending:
            err = ("Cron write needs a one-time gateway approval. On the host "
                   "run `openclaw devices list` then `openclaw devices approve "
                   "<id>` (or approve the pairing prompt), then retry.")
        return {"ok": False, "result": None, "scope_pending": scope_pending,
                "error": err[:500], "raw": blob[:1000]}
    # Success: parse the JSON the CLI emitted (best-effort — some subcommands
    # print a human line before/after the JSON object).
    parsed = None
    try:
        parsed = json.loads(proc.stdout.strip())
    except Exception:
        import re as _re
        m = _re.search(r"(\{.*\}|\[.*\])", proc.stdout, _re.DOTALL)
        if m:
            try:
                parsed = json.loads(m.group(1))
            except Exception:
                parsed = None
    return {"ok": True, "result": parsed, "scope_pending": False,
            "error": "", "raw": blob[:1000]}


def _backfill_event_costs_once(store) -> None:
    """#2049: drain the cost_usd backfill once per daemon process. Bounded
    batches with a hard iteration cap so a huge store can't stall the snapshot
    build; remaining rows get picked up on the next process start. Never
    raises."""
    global _cost_backfill_done
    if _cost_backfill_done:
        return
    _cost_backfill_done = True  # set first: a failure shouldn't retry-loop
    try:
        total = 0
        for _ in range(40):  # cap: 40 x 5000 = up to 200k rows / process
            n = store.backfill_event_costs(batch=5000)
            total += n
            if n < 5000:
                break
        if total:
            log.info("cost backfill: populated cost_usd for %d events (#2049)", total)
    except Exception as _e:
        log.debug("cost backfill failed: %s", _e)


_benign_backfill_done = False


def _backfill_benign_errors_once(store) -> None:
    """#2196: drain the benign-error backfill once per daemon process. Pages
    tool-result events by an ``id`` cursor (forward progress guaranteed), with a
    hard iteration cap so a huge store can't stall the snapshot build; remaining
    rows get picked up on the next process start. Never raises."""
    global _benign_backfill_done
    if _benign_backfill_done:
        return
    _benign_backfill_done = True  # set first: a failure shouldn't retry-loop
    try:
        after, total = "", 0
        for _ in range(200):  # cap: 200 x 5000 = up to 1M tool-result rows
            max_id, updated, scanned = store.backfill_benign_errors(after_id=after, batch=5000)
            total += updated
            if scanned == 0:
                break
            after = max_id
        if total:
            log.info("benign-error backfill: cleared %d flagged-but-benign tool errors (#2196)", total)
    except Exception as _e:
        log.debug("benign-error backfill failed: %s", _e)


def _build_daily_usage(days=14):
    """14-day token/cost history for the cloud Cost tab.

    Sourced from DuckDB ``query_aggregates`` (events bucketed by their OWN ts =
    the correct historical truth). The cloud Cost tab previously rendered a
    today-collapsed approximation (all tokens looked like they happened today);
    shipping the real per-day rollup here -> snapshot -> Redis -> cloud fixes
    that. Shape matches ``/api/usage`` so the cloud just hands it to the
    existing renderer. Built on the daemon's OWN store handle. Best-effort
    -> {}."""
    try:
        from datetime import datetime, timedelta

        from clawscope import local_store as _ls

        store = _ls.get_store()
        if store is None:
            return {}
        # #2049: one-time backfill of cost_usd for events ingested before the
        # derive-at-ingest fix (they carry tokens+model but no provider cost,
        # so the Cost tab showed ~$0). Runs once per process, on the daemon's
        # writer handle, draining in bounded batches before we read costs.
        _backfill_event_costs_once(store)
        # #2196: one-time backfill to clear flagged-but-benign tool errors
        # (read-guards / transient timeouts) on history, so error counts match
        # the at-ingest correction. Same writer handle, bounded batches.
        _backfill_benign_errors_once(store)
        daily_tok: dict = {}
        daily_cost: dict = {}
        for r in (store.query_aggregates() or []):
            d = r.get("day") or ""
            if not d:
                continue
            daily_tok[d] = daily_tok.get(d, 0) + int(r.get("token_count") or 0)
            daily_cost[d] = daily_cost.get(d, 0.0) + float(r.get("cost_usd") or 0.0)
        di: dict = {}
        do: dict = {}
        dcr: dict = {}
        dcw: dict = {}
        try:
            for s in (store.query_daily_usage_splits() or []):
                d = s.get("day")
                if not d:
                    continue
                di[d] = int(s.get("input_tokens") or 0)
                do[d] = int(s.get("output_tokens") or 0)
                dcr[d] = int(s.get("cache_read_tokens") or 0)
                dcw[d] = int(s.get("cache_write_tokens") or 0)
                if daily_cost.get(d, 0.0) <= 0 and float(s.get("cost_usd") or 0) > 0:
                    daily_cost[d] = float(s.get("cost_usd"))
        except Exception:
            pass
        now = datetime.now()
        out_days = []
        for i in range(days - 1, -1, -1):
            ds = (now - timedelta(days=i)).strftime("%Y-%m-%d")
            out_days.append({
                "date": ds,
                "tokens": int(daily_tok.get(ds, 0)),
                "cost": round(float(daily_cost.get(ds, 0.0)), 6),
                "inputTokens": di.get(ds, 0),
                "outputTokens": do.get(ds, 0),
                "cacheReadTokens": dcr.get(ds, 0),
                "cacheWriteTokens": dcw.get(ds, 0),
            })
        tstr = now.strftime("%Y-%m-%d")
        wk = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
        mo = now.strftime("%Y-%m-01")
        # Per-runtime daily series (#3004) so the cloud Cost 14-day chart can
        # render purely from the encrypted snapshot when scoped to a runtime,
        # instead of falling back to the scoped server path. Sourced from the
        # materialized ``rollup_runtime_daily`` table (#2988) -> cheap read, no
        # full event scan (FLYWHEEL 1e). Additive: node-wide ``days``/``today``/
        # ``week``/``month`` above are unchanged. Shape per runtime is a list of
        # ``{day, tokens, cost_usd}`` over the same ``days``-day window, oldest
        # first, with a zero-filled point for every day so the chart axis lines
        # up across runtimes. Empty {} when the rollup is unavailable.
        by_runtime: dict = {}
        try:
            window = [
                (now - timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(days - 1, -1, -1)
            ]
            window_set = set(window)
            since = window[0]
            # rt -> {day: {"tokens": int, "cost_usd": float}}
            rt_days: dict = {}
            for r in (store.query_rollup_runtime_daily(
                since=since, limit=10000,
            ) or []):
                d = str(r.get("day") or "")[:10]
                if not d or d not in window_set:
                    continue
                rt = (r.get("runtime") or "").strip() or "openclaw"
                slot = rt_days.setdefault(rt, {})
                cell = slot.setdefault(d, {"tokens": 0, "cost_usd": 0.0})
                cell["tokens"] += int(r.get("tokens") or 0)
                cell["cost_usd"] += float(r.get("cost_usd") or 0.0)
            for rt, slot in rt_days.items():
                by_runtime[rt] = [
                    {
                        "day": d,
                        "tokens": int(slot.get(d, {}).get("tokens", 0)),
                        "cost_usd": round(
                            float(slot.get(d, {}).get("cost_usd", 0.0)), 6
                        ),
                    }
                    for d in window
                ]
        except Exception as _e_rt:
            log.debug("daily usage byRuntime build failed: %s", _e_rt)
            by_runtime = {}
        return {
            "days": out_days,
            "today": int(daily_tok.get(tstr, 0)),
            "week": int(sum(v for k, v in daily_tok.items() if k >= wk)),
            "month": int(sum(v for k, v in daily_tok.items() if k >= mo)),
            "todayCost": round(float(daily_cost.get(tstr, 0.0)), 6),
            "weekCost": round(sum(v for k, v in daily_cost.items() if k >= wk), 6),
            "monthCost": round(sum(v for k, v in daily_cost.items() if k >= mo), 6),
            "byRuntime": by_runtime,
        }
    except Exception as _e:
        log.debug("daily usage snapshot build failed: %s", _e)
        return {}


def _reliability_score_session(events):
    """ClawBench-style deterministic trace checks for ONE session.

    Returns (checks, signals). ``checks`` maps a check name to True/False/None
    (None = not applicable to this session). Walks the Claude-format message
    blocks (``data.message.content``) for tool_use / tool_result, plus
    ``model.completed.stopReason``. See PRD-cloud-pro-agent-reliability.md.
    """
    from collections import Counter

    tool_uses = []      # (name, input_signature)
    tool_results = 0
    tool_errors = 0
    bad_stop = 0
    completed = False
    for e in events:
        d = e.get("data") or {}
        et = (e.get("event_type") or "").lower()
        if et == "model.completed":
            completed = True
            sr = str(d.get("stopReason") or "").lower()
            if sr in ("error", "max_tokens", "content_filter", "refusal"):
                bad_stop += 1
        msg = d.get("message")
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "tool_use":
                        nm = str(b.get("name") or "").lower()
                        try:
                            sig = json.dumps(b.get("input") or {}, sort_keys=True)[:160]
                        except Exception:
                            sig = ""
                        tool_uses.append((nm, sig))
                    elif bt == "tool_result":
                        tool_results += 1
                        if b.get("is_error"):
                            tool_errors += 1

    READ = {"read", "grep", "glob", "ls", "cat", "search", "web_search",
            "web_fetch", "memory_search"}
    WRITE = {"write", "edit", "multiedit", "str_replace", "str_replace_editor",
             "apply_patch"}
    names = [n for n, _ in tool_uses]
    errored = tool_errors > 0 or bad_stop > 0
    looped = any(c >= 4 for c in Counter(tool_uses).values())

    checks = {}
    # acted: the agent actually did work, not just talk.
    checks["acted"] = len(tool_uses) > 0
    # read_before_write: never wrote/edited before reading first.
    wrote = any(n in WRITE for n in names)
    if wrote:
        seen_read = False
        ok = True
        for n in names:
            if n in READ:
                seen_read = True
            if n in WRITE and not seen_read:
                ok = False
                break
        checks["read_before_write"] = ok
    else:
        checks["read_before_write"] = None
    # tool_success: tool calls returned without error.
    checks["tool_success"] = (tool_errors == 0) if tool_results > 0 else None
    # recovered: hit an error but still finished cleanly.
    checks["recovered"] = (completed and bad_stop == 0) if errored else None
    # no_loop: didn't repeat the same tool call 4+ times.
    checks["no_loop"] = (not looped)

    signals = {
        "tool_uses": len(tool_uses),
        "tool_results": tool_results,
        "tool_errors": tool_errors,
        "errored": errored,
        "looped": looped,
        "completed": completed,
    }
    return checks, signals


# Display weights for the aggregate Reliability Score (0-100).
_RELIABILITY_WEIGHTS = {
    "tool_success": 0.30,
    "recovered": 0.20,
    "read_before_write": 0.20,
    "no_loop": 0.20,
    "acted": 0.10,
}
# Human-readable failure-mode labels (the ClawBench-style taxonomy, P1 subset).
_RELIABILITY_FAILURE_LABELS = {
    "tool_success": "Tool calls errored",
    "recovered": "Errored without recovering",
    "read_before_write": "Wrote before reading",
    "no_loop": "Repeated the same action (loop)",
    "acted": "All talk, no action",
}


def _build_reliability(limit_sessions=25, min_sessions=4):
    """Agent Reliability score for the cloud Pro Reliability tab (P1).

    Deterministic, trace-based score over recent sessions — no LLM, cheap
    enough to run every snapshot. Built on the daemon's OWN store handle.
    Returns {score, grade, confidence, sessions_scored, checks[], taxonomy[]}.
    Best-effort -> {}.  See PRD-cloud-pro-agent-reliability.md (P1).
    """
    try:
        from clawscope import local_store as _ls

        store = _ls.get_store()
        if store is None:
            return {}
        evs = store.query_events(limit=8000)  # DESC by ts
        if not evs:
            return {}
        # Group most-recent sessions (skip the ClawScope helper sessions so we
        # score the user's real agent, not our own selfevolve/probe runs).
        order = []
        by_sid = {}
        from clawscope.config import is_clawscope_internal_session
        for e in evs:
            sid = (e.get("session_id") or "").strip()
            # #2019: skip ClawScope's own helper sessions from reliability
            # scoring. is_clawscope_internal_session matches both the bare id
            # and the full OpenClaw form (agent:main:explicit:clawscope-*);
            # the old startswith("clawscope-") missed the latter and let our
            # selfevolve/probe runs pollute the user's real-agent score.
            if not sid or is_clawscope_internal_session(sid):
                continue
            if sid not in by_sid:
                by_sid[sid] = []
                order.append(sid)
            by_sid[sid].append(e)
            if len(order) > limit_sessions and sid not in order[:limit_sessions]:
                pass
        sids = order[:limit_sessions]

        # pass/applicable tallies per check + per-check failing-session count.
        passes = {k: 0 for k in _RELIABILITY_WEIGHTS}
        applic = {k: 0 for k in _RELIABILITY_WEIGHTS}
        fails = {k: 0 for k in _RELIABILITY_WEIGHTS}
        scored = 0
        for sid in sids:
            sess = list(reversed(by_sid[sid]))  # chronological
            checks, _sig = _reliability_score_session(sess)
            # Only count a session that did SOMETHING (has tool activity or a
            # completion) so empty/queue-only sessions don't dilute the score.
            if not (checks.get("acted") or _sig.get("completed")):
                continue
            scored += 1
            for k in _RELIABILITY_WEIGHTS:
                v = checks.get(k)
                if v is None:
                    continue
                applic[k] += 1
                if v:
                    passes[k] += 1
                else:
                    fails[k] += 1

        if scored == 0:
            return {
                "score": None,
                "grade": "—",
                "confidence": "no_data",
                "sessions_scored": 0,
                "checks": [],
                "taxonomy": [],
            }

        # Weighted score across checks that were applicable at least once.
        num = 0.0
        den = 0.0
        checks_out = []
        for k, w in _RELIABILITY_WEIGHTS.items():
            if applic[k] == 0:
                continue
            rate = passes[k] / applic[k]
            num += w * rate
            den += w
            checks_out.append({
                "key": k,
                "label": _RELIABILITY_FAILURE_LABELS.get(k, k),
                "pass_pct": round(rate * 100, 1),
                "applicable": applic[k],
            })
        score = round((num / den) * 100) if den > 0 else None

        def _grade(s):
            if s is None:
                return "—"
            return ("A" if s >= 90 else "B" if s >= 80 else "C" if s >= 70
                    else "D" if s >= 60 else "F")

        taxonomy = sorted(
            [
                {"key": k, "label": _RELIABILITY_FAILURE_LABELS[k], "count": c}
                for k, c in fails.items() if c > 0
            ],
            key=lambda x: -x["count"],
        )
        return {
            "score": score,
            "grade": _grade(score),
            # Honest about seed noise: a handful of sessions can't be trusted.
            "confidence": "low" if scored < min_sessions else "ok",
            "sessions_scored": scored,
            "checks": checks_out,
            "taxonomy": taxonomy,
        }
    except Exception as _e:
        log.debug("reliability snapshot build failed: %s", _e)
        return {}


def _build_memory_files(workspace):
    """Build memory file list for the Memory popup."""
    if not workspace or not os.path.isdir(workspace):
        return []
    files = []
    for name in [
        "MEMORY.md",
        "SOUL.md",
        "IDENTITY.md",
        "USER.md",
        "AGENTS.md",
        "TOOLS.md",
        "HEARTBEAT.md",
    ]:
        fpath = os.path.join(workspace, name)
        if os.path.isfile(fpath):
            try:
                st = os.stat(fpath)
                files.append(
                    {"name": name, "size": st.st_size, "modified": st.st_mtime}
                )
            except Exception:
                pass
    mem_dir = os.path.join(workspace, "memory")
    if os.path.isdir(mem_dir):
        for f in sorted(os.listdir(mem_dir)):
            if f.endswith(".md"):
                fpath = os.path.join(mem_dir, f)
                try:
                    st = os.stat(fpath)
                    files.append(
                        {
                            "name": f"memory/{f}",
                            "size": st.st_size,
                            "modified": st.st_mtime,
                        }
                    )
                except Exception:
                    pass
    return files


def _build_brain_data():
    """Build LLM call data for the Brain/AI Model popup."""
    try:
        import collections

        home = str(Path.home())
        session_dir = os.path.join(_get_openclaw_dir(), "agents", "main", "sessions")
        if not os.path.isdir(session_dir):
            return {"stats": {}, "calls": []}

        calls = []
        total_cost = 0.0
        total_tokens_in = 0
        total_tokens_out = 0
        total_cache_read = 0
        total_cache_write = 0
        total_duration = 0
        thinking_calls = 0
        cache_hit_calls = 0
        model_name = "unknown"

        today = datetime.now().strftime("%Y-%m-%d")

        files = sorted(
            glob.glob(os.path.join(session_dir, "*.jsonl")),
            key=os.path.getmtime,
            reverse=True,
        )[:20]

        for fp in files:
            try:
                session_name = os.path.basename(fp).split(".")[0][:12]
                prev_user_ts = None  # for duration calculation
                for line_raw in open(fp, errors="ignore"):
                    try:
                        ev = json.loads(line_raw)

                        # Track user message timestamps for duration calc
                        if ev.get("type") == "message":
                            msg_role = (ev.get("message") or {}).get("role", "")
                            if msg_role == "user":
                                prev_user_ts = ev.get("timestamp")

                        if ev.get("type") != "message":
                            continue
                        msg = ev.get("message", {})
                        role = msg.get("role", "")
                        if role != "assistant":
                            continue

                        usage = msg.get("usage") or ev.get("usage") or {}
                        if not usage:
                            continue

                        ts = ev.get("timestamp", "")
                        if not ts or today not in ts[:10]:
                            continue

                        # OpenClaw JSONL format uses: input/output/cacheRead/cacheWrite/cost.total
                        tok_in = (
                            usage.get("input")
                            or usage.get("inputTokens")
                            or usage.get("input_tokens")
                            or 0
                        )
                        tok_out = (
                            usage.get("output")
                            or usage.get("outputTokens")
                            or usage.get("output_tokens")
                            or 0
                        )
                        cr = (
                            usage.get("cacheRead")
                            or usage.get("cacheReadInputTokens")
                            or usage.get("cache_read_input_tokens")
                            or 0
                        )
                        cw = (
                            usage.get("cacheWrite")
                            or usage.get("cacheCreationInputTokens")
                            or usage.get("cache_creation_input_tokens")
                            or 0
                        )

                        # Use actual cost from usage.cost.total if available, else estimate
                        cost_obj = usage.get("cost", {})
                        if isinstance(cost_obj, dict) and cost_obj.get("total"):
                            cost = float(cost_obj["total"])
                        else:
                            cost = (
                                tok_in * 3 + tok_out * 15 + cr * 0.3 + cw * 3.75
                            ) / 1_000_000

                        # Duration: compute from prev user msg timestamp (durationMs rarely stored)
                        dur_ms = int(
                            ev.get("durationMs", 0) or ev.get("duration_ms", 0) or 0
                        )
                        if not dur_ms and prev_user_ts and ts:
                            try:
                                from datetime import timezone

                                t1 = datetime.fromisoformat(
                                    prev_user_ts.replace("Z", "+00:00")
                                )
                                t2 = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                                d = int((t2 - t1).total_seconds() * 1000)
                                if 0 < d < 300000:
                                    dur_ms = d
                            except Exception:
                                pass

                        has_thinking = False
                        tools_used = []
                        if isinstance(msg.get("content"), list):
                            for c in msg["content"]:
                                if c.get("type") == "thinking":
                                    has_thinking = True
                                elif c.get("type") == "toolCall":
                                    tn = c.get("name", "")
                                    if tn and tn not in tools_used:
                                        tools_used.append(tn)

                        m = msg.get("model") or ev.get("model") or ""
                        if m and m != "unknown":
                            model_name = m.split("/")[-1] if "/" in m else m

                        total_tokens_in += tok_in
                        total_tokens_out += tok_out
                        total_cache_read += cr
                        total_cache_write += cw
                        total_cost += cost
                        total_duration += dur_ms
                        if has_thinking:
                            thinking_calls += 1
                        if cr > 0:
                            cache_hit_calls += 1

                        calls.append(
                            {
                                "timestamp": ts,
                                "session": session_name,
                                "tokens_in": tok_in,
                                "tokens_out": tok_out,
                                "cost": "$" + format(cost, ".4f"),
                                "duration_ms": dur_ms,
                                "thinking": has_thinking,
                                "cache_read": cr,
                                "tools_used": tools_used[:5],
                            }
                        )
                    except Exception:
                        continue
            except Exception:
                continue

        calls.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
        calls = calls[:100]

        n = len(calls)
        avg_ms = int(total_duration / n) if n > 0 else 0

        stats = {
            "model": model_name,
            "today_calls": n,
            "today_cost": "$" + format(total_cost, ".2f"),
            "avg_response_ms": avg_ms,
            "thinking_calls": thinking_calls,
            "cache_hits": cache_hit_calls,
            "today_tokens": {
                "input": total_tokens_in,
                "output": total_tokens_out,
                "cache_read": total_cache_read,
                "cache_write": total_cache_write,
            },
        }

        return {"stats": stats, "calls": calls, "total": n}
    except Exception as e:
        log.warning(f"Brain data error: {e}")
        return {"stats": {}, "calls": [], "total": 0}


def _build_tool_catalog_slice(limit: int = 5000, top: int = 60) -> dict:
    """Per-tool call count + p50/p95 latency + error rate grouped by provenance
    (PRD P1-3), derived from the DuckDB ``events`` table.

    Mirrors the OSS ``routes/tool_catalog.py`` aggregation so the cloud Tool
    Catalog tab shows the same rollup: each ``tool_call`` event is matched to
    its closing ``tool_result`` by tool_use id (the ``turn_anatomy`` join),
    duration = ``result_ts - call_ts``. Provenance: a name with ``__`` is MCP,
    a name in the sandbox ``tool_policy`` allow set is builtin, else plugin.

    Bounded to the ``top`` busiest tools so the slice stays tiny in the shared
    snapshot. Returns ``{"tools": [...], "groups": {...}}``; degrades to an
    empty catalog (never raises) when the store is unavailable."""
    out = {"tools": [], "groups": {"builtin": 0, "mcp": 0, "plugin": 0}}
    try:
        from clawscope import local_store as _ls_tc
        store = _ls_tc.get_store()
    except Exception:
        return out
    if store is None:
        return out

    try:
        rows = store.query_events(limit=int(limit)) or []
    except Exception:
        return out

    # Builtin universe: the mirrored OpenClaw sandbox tool policy unioned with
    # the cross-runtime builtin names (Claude Code / Codex have no sandbox
    # policy on disk, so without this their builtins mislabel as "plugin").
    try:
        from routes.tool_catalog import RUNTIME_BUILTINS as _rt_builtins
        builtin: set = set(_rt_builtins)
    except Exception:
        builtin = set()
    try:
        for r in (store.query_tool_policy(limit=25) or []):
            allow = r.get("allow")
            if isinstance(allow, list):
                for n in allow:
                    if n:
                        builtin.add(str(n).replace("mcp__openclaw__", ""))
    except Exception:
        pass

    def _d(e):
        d = e.get("data")
        return d if isinstance(d, dict) else {}

    def _ms(ts):
        if ts is None:
            return None
        if isinstance(ts, (int, float)):
            return int(ts * 1000) if ts < 1e12 else int(ts)
        try:
            return int(datetime.fromisoformat(
                str(ts).replace("Z", "+00:00")).timestamp() * 1000)
        except Exception:
            return None

    def _name(e):
        d = _d(e)
        n = d.get("tool_name")
        if n:
            return str(n).replace("mcp__openclaw__", "")
        tcs = d.get("tool_calls")
        if isinstance(tcs, list) and tcs and isinstance(tcs[0], dict):
            nn = tcs[0].get("name") or (tcs[0].get("function") or {}).get("name")
            if nn:
                return str(nn).replace("mcp__openclaw__", "")
        return ""

    def _err(e):
        d = _d(e)
        ex = d.get("extra") if isinstance(d.get("extra"), dict) else {}
        return bool(ex.get("isError") or d.get("isError") or d.get("is_error")
                    or (e.get("event_type") or "").endswith("error"))

    def _is_result(e):
        et = (e.get("event_type") or "").lower()
        if "tool_result" in et or "tool_use_result" in et:
            return True
        return (_d(e).get("role") or "").lower() == "tool"

    def _is_call(e):
        et = (e.get("event_type") or "").lower()
        if "tool_result" in et or "tool_use_result" in et:
            return False
        d = _d(e)
        if (d.get("role") or "").lower() == "tool":
            return False
        return bool("tool_call" in et or "tool.call" in et
                    or d.get("tool_name") or d.get("tool_calls"))

    # Index results by the tool_use id they close.
    res_idx: dict = {}
    for e in rows:
        if not _is_result(e):
            continue
        d = _d(e)
        ex = d.get("extra") if isinstance(d.get("extra"), dict) else {}
        rid = ex.get("toolUseId") or ex.get("tool_use_id") or d.get("tool_use_id")
        if rid is not None:
            res_idx[str(rid)] = {"ts": _ms(e.get("ts")), "error": _err(e)}

    def _accum(store, name, dur, err, detail):
        a = store.setdefault(name, {"calls": 0, "durs": [], "errs": 0, "recent": []})
        a["calls"] += 1
        if dur is not None:
            a["durs"].append(dur)
        if err:
            a["errs"] += 1
        a["recent"].append(detail)

    agg: dict = {}
    # Per-runtime aggregation so the Tool-catalog tab can scope to the selected
    # runtime (founder 2026-06-03: opencode/codex showed Claude Code's tools).
    # runtime -> name -> counts; the cloud interceptor picks byRuntime[<rt>].
    agg_rt: dict = {}
    for e in rows:
        if not _is_call(e):
            continue
        name = _name(e)
        if not name:
            continue
        start = _ms(e.get("ts"))
        dur = None
        err = _err(e)
        d = _d(e)
        tcs = d.get("tool_calls")
        ids = [str(tc["id"]) for tc in tcs
               if isinstance(tc, dict) and tc.get("id")] if isinstance(tcs, list) else []
        for tuid in ids:
            m = res_idx.get(tuid)
            if m:
                if m["error"]:
                    err = True
                if m["ts"] is not None and start is not None:
                    dur = max(0, m["ts"] - start)
                break
        # Per-call detail for the cloud drill-down (#tool-catalog calls). The
        # OSS /api/tool-catalog/<name>/calls reads DuckDB live; the cloud
        # container has none, so the cm-cloud-tool-catalog interceptor reads
        # toolCatalog.calls[name] from the snapshot instead. Mirror its field
        # shape: {ts_ms, duration_ms, status, session_id}.
        detail = {
            "ts_ms": start,
            "duration_ms": dur,
            "status": "error" if err else "ok",
            "session_id": (e.get("session_id") or None),
        }
        _accum(agg, name, dur, err, detail)
        _rt = _runtime_of_session(e.get("session_id") or "")
        _accum(agg_rt.setdefault(_rt, {}), name, dur, err, detail)

    def _pct(vals, p):
        if not vals:
            return None
        if len(vals) == 1:
            return int(vals[0])
        k = (len(vals) - 1) * (p / 100.0)
        f = int(k)
        if f + 1 < len(vals):
            return int(vals[f] + (vals[f + 1] - vals[f]) * (k - f))
        return int(vals[f])

    def _classify(name):
        if "__" in name:
            parts = [p for p in name.split("__") if p]
            if name.startswith("mcp__"):
                provider = parts[1] if len(parts) > 1 else "mcp"
            else:
                provider = parts[0] if parts else "mcp"
            return ("mcp", provider)
        if name in builtin:
            return ("builtin", "")
        return ("plugin", "")

    def _tools_from_agg(a_dict, n):
        groups = {"builtin": 0, "mcp": 0, "plugin": 0}
        tl = []
        for name, a in a_dict.items():
            prov, provider = _classify(name)
            durs = sorted(a["durs"])
            calls = a["calls"]
            tl.append({
                "name": name,
                "provenance": prov,
                "provider": provider or None,
                "calls": calls,
                "p50_ms": _pct(durs, 50),
                "p95_ms": _pct(durs, 95),
                "error_rate": round(a["errs"] / calls, 4) if calls else 0.0,
                "errors": a["errs"],
            })
            groups[prov] = groups.get(prov, 0) + 1
        tl.sort(key=lambda t: (-t["calls"], -(t["p95_ms"] or 0), t["name"]))
        return tl[:int(n)], groups

    out["tools"], out["groups"] = _tools_from_agg(agg, top)
    # Per-runtime catalogs for the runtime filter. Only runtimes that actually
    # invoked a tool appear; the cloud interceptor falls back to the aggregate
    # for the all-runtimes view. Tiny for a single-runtime user.
    out["byRuntime"] = {}
    for _rt, _a in agg_rt.items():
        _tl, _gr = _tools_from_agg(_a, top)
        out["byRuntime"][_rt] = {
            "tools": _tl,
            "groups": _gr,
            "totals": {"tool_count": len(_tl), "total_calls": sum(t["calls"] for t in _tl)},
        }

    # Per-tool recent calls for the cloud drill-down — only for the tools we
    # actually ship (top N), newest first, capped per tool so a hot tool can't
    # bloat the shared snapshot (#1895 lesson). Keyed by tool name to match the
    # cloud interceptor's toolCatalog.calls[name] lookup.
    recent_cap = 15
    calls_map: dict = {}
    for t in out["tools"]:
        recent = agg.get(t["name"], {}).get("recent", [])
        recent.sort(key=lambda c: c.get("ts_ms") or 0, reverse=True)
        calls_map[t["name"]] = recent[:recent_cap]
    out["calls"] = calls_map
    return out


def _session_chips_from_utilization(utilization):
    """Distinct-session chips from a utilization series, most-recent first, each
    ``{session_id, peak_pct, ts}``. Mirrors the route builder in
    ``routes/context_economics.py`` so the snapshot ships the same shape the
    cloud Context-economics interceptor expects."""
    chips: dict = {}
    for u in (utilization or []):
        sid = str((u or {}).get("session_id") or "")
        if not sid:
            continue
        entry = chips.setdefault(sid, {"session_id": sid, "peak_pct": 0.0, "ts": ""})
        try:
            entry["peak_pct"] = max(entry["peak_pct"], float(u.get("pct") or 0))
        except (TypeError, ValueError):
            pass
        ts = str(u.get("ts") or "")
        if ts > entry["ts"]:
            entry["ts"] = ts
    return sorted(chips.values(), key=lambda c: c["ts"], reverse=True)


def _context_econ_by_runtime(compactions, overflow_sessions, base_summary,
                             utilization=None):
    """Group context-economics compactions + overflow sessions per runtime
    (session_id prefix) for the Context-economics runtime filter. Returns
    ``{runtime: {compactions, overflow_sessions, summary, utilization,
    session_chips}}``; a runtime that never compacted AND has no utilization
    readings is absent (the cloud interceptor then serves an empty slice).

    The per-turn ``utilization`` series and the derived ``session_chips`` ARE
    bucketed per runtime (#3004) by each point's ``session_id`` prefix, so the
    cloud context-window gauge + session picker can scope to the selected
    runtime instead of returning empty. ``peak_pct`` is recomputed from the
    runtime's own utilization points (falling back to the node-wide value when
    a runtime has compactions but no readings); the node-wide slice is
    unchanged."""
    # Bucket utilization points by runtime first so a runtime with readings but
    # no compactions still gets a slice (its gauge + chips populate).
    util_by_rt: dict = {}
    for u in (utilization or []):
        rt = _runtime_of_session((u or {}).get("session_id") or "")
        util_by_rt.setdefault(rt, []).append(u)
    by: dict = {}
    for c in (compactions or []):
        rt = _runtime_of_session((c or {}).get("session_id") or "")
        by.setdefault(rt, []).append(c)
    base = base_summary or {}
    out: dict = {}
    for rt in set(by) | set(util_by_rt):
        comps = by.get(rt, [])
        rt_util = util_by_rt.get(rt, [])
        ovn = sum(1 for c in comps if c.get("trigger") == "overflow")
        rt_ovf = [s for s in (overflow_sessions or [])
                  if _runtime_of_session(
                      (s.get("session_id") if isinstance(s, dict) else s) or "") == rt]
        rt_chips = _session_chips_from_utilization(rt_util)
        rt_peak = max((float(u.get("pct") or 0) for u in rt_util),
                      default=base.get("peak_pct", 0))
        out[rt] = {
            "compactions": comps,
            "overflow_sessions": rt_ovf,
            "utilization": rt_util,
            "session_chips": rt_chips,
            "summary": {
                "compaction_count": len(comps),
                "overflow_count": ovn,
                "proactive_count": len(comps) - ovn,
                "total_reclaimed": sum(int(c.get("reclaimed") or 0) for c in comps),
                "peak_pct": round(float(rt_peak), 2),
                "overflow_sessions": len(rt_ovf),
                "utilization_points": len(rt_util),
            },
        }
    return out


def _build_external_calls():
    """Snapshot slice for the out-loop sources card — source-tagged external
    API calls only (clawscope.track.set_source()). Capped + field-trimmed so
    the cloud lights up the per-source attribution card the same as local,
    without bloating the snapshot for users who don't use the out-loop SDK.
    Returns ``[]`` when nothing is tagged (the card self-removes)."""
    try:
        from clawscope import local_store as _ls
        store = _ls.get_store(read_only=True)
        rows = store.query_external_calls(limit=2000) or []
        out = []
        for c in rows:
            src = (c or {}).get("source")
            if not src:
                continue
            out.append({
                "source":      str(src)[:80],
                "host":        (c.get("host") or "")[:120],
                "method":      (c.get("method") or "")[:10],
                "status_code": c.get("status_code"),
                "latency_ms":  c.get("latency_ms"),
                "cost_usd":    c.get("cost_usd") or 0,
                "input_tokens":  c.get("input_tokens") or 0,
                "output_tokens": c.get("output_tokens") or 0,
                "model":       (c.get("model") or "")[:60],
            })
            if len(out) >= 500:
                break
        return out
    except Exception as _e_ext:
        log.debug("snapshot: external_calls slice failed: %s", _e_ext)
        return []


def _build_tool_stats():
    """Build tool usage stats from recent session logs."""
    try:
        import collections, glob

        home = str(Path.home())
        session_dir = os.path.join(_get_openclaw_dir(), "agents", "main", "sessions")
        if not os.path.isdir(session_dir):
            return {}

        tool_counts = collections.Counter()
        tool_recent = {}  # tool_name -> last few entries
        channel_msgs = collections.defaultdict(
            lambda: {"in": 0, "out": 0, "messages": []}
        )

        today = datetime.now().strftime("%Y-%m-%d")

        # Read last 20 active sessions
        files = sorted(
            glob.glob(os.path.join(session_dir, "*.jsonl")),
            key=os.path.getmtime,
            reverse=True,
        )[:20]

        # Pre-load session-level channel info from sessions.json
        _session_channels = {}
        _sessions_json = os.path.join(session_dir, "sessions.json")
        try:
            with open(_sessions_json) as _sjf:
                _sj = json.load(_sjf)
            for _sk, _sv in _sj.items():
                _sf = os.path.basename(_sv.get("sessionFile", ""))
                _dc = _sv.get("deliveryContext", {}) or {}
                _ori = _sv.get("origin", {}) or {}
                _ch = (
                    _dc.get("channel", "")
                    or _ori.get("provider", "")
                    or _ori.get("surface", "")
                )
                if _sf and _ch:
                    _session_channels[_sf] = _ch
        except Exception:
            pass

        for fp in files:
            _file_channel = _session_channels.get(os.path.basename(fp), "")
            try:
                for line in open(fp, errors="ignore"):
                    try:
                        ev = json.loads(line)
                        if ev.get("type") != "message":
                            continue
                        msg = ev.get("message", {})
                        ts = ev.get("timestamp", "")
                        role = msg.get("role", "")

                        if isinstance(msg.get("content"), list):
                            for c in msg["content"]:
                                if c.get("type") == "toolCall":
                                    name = c.get("name", "?")
                                    tool_counts[name] += 1
                                    args = (
                                        c.get("arguments", {})
                                        or c.get("input", {})
                                        or c.get("args", {})
                                        or {}
                                    )
                                    if isinstance(args, str):
                                        try:
                                            args = json.loads(args)
                                        except:
                                            args = {}

                                    # Track recent entries for specific tools
                                    if name == "web_search":
                                        q = args.get("query", "")
                                        if q and name not in tool_recent:
                                            tool_recent[name] = []
                                        if q:
                                            tool_recent.setdefault(name, []).append(
                                                {"query": q[:200], "ts": ts}
                                            )
                                    elif name == "web_fetch":
                                        url = args.get("url", "")
                                        if url:
                                            tool_recent.setdefault(name, []).append(
                                                {"url": url[:200], "ts": ts}
                                            )
                                    elif name == "browser":
                                        action = args.get("action", "")
                                        url = args.get("url", "")
                                        tool_recent.setdefault(name, []).append(
                                            {
                                                "action": action,
                                                "url": url[:200] if url else "",
                                                "ts": ts,
                                            }
                                        )
                                    elif name == "exec":
                                        cmd = args.get("command", "")
                                        if cmd:
                                            tool_recent.setdefault(name, []).append(
                                                {"command": cmd[:300], "ts": ts}
                                            )
                                    elif name == "message":
                                        target = args.get("target", "") or args.get(
                                            "channel", ""
                                        )
                                        tool_recent.setdefault(name, []).append(
                                            {"target": target, "ts": ts}
                                        )

                        # Track channel messages (inbound + outbound)
                        if role in ("user", "assistant"):
                            text = ""
                            if isinstance(msg.get("content"), str):
                                text = msg["content"][:300]
                            elif isinstance(msg.get("content"), list):
                                for c in msg["content"]:
                                    if c.get("type") == "text":
                                        text = c.get("text", "")[:300]
                                        break

                            # Try to detect channel from metadata, fall back to session-level channel
                            meta = ev.get("metadata", {}) or {}
                            channel = (
                                meta.get("channel", "")
                                or meta.get("surface", "")
                                or _file_channel
                            )
                            if channel and text:
                                direction = "in" if role == "user" else "out"
                                channel_msgs[channel][direction] += 1
                                channel_msgs[channel]["messages"].append(
                                    {
                                        "direction": direction,
                                        "content": text[:200],
                                        "timestamp": ts,
                                        "sender": meta.get("sender", "User")
                                        if role == "user"
                                        else "Agent",
                                    }
                                )
                    except Exception:
                        continue
            except Exception:
                continue

        # Cap recent entries
        for name in tool_recent:
            tool_recent[name] = tool_recent[name][-30:]
            tool_recent[name].reverse()

        for ch in channel_msgs:
            channel_msgs[ch]["messages"] = channel_msgs[ch]["messages"][-30:]
            channel_msgs[ch]["messages"].reverse()

        return {
            "counts": dict(tool_counts.most_common(30)),
            "recent": {k: v for k, v in tool_recent.items()},
            "channelMsgs": dict(channel_msgs),
        }
    except Exception as e:
        log.warning(f"Tool stats error: {e}")
        return {}


def _build_channel_list(config):
    """Build list of configured channels."""
    try:
        str(Path.home())
        oc_config = os.path.join(_get_openclaw_dir(), "openclaw.json")
        if not os.path.isfile(oc_config):
            return []
        data = json.load(open(oc_config))
        channels = []
        ch_section = data.get("channels", {})
        if isinstance(ch_section, dict):
            for key in ch_section:
                channels.append({"name": key, "enabled": True})
        # Also check top-level channel keys
        for key in (
            "telegram",
            "discord",
            "slack",
            "whatsapp",
            "signal",
            "irc",
            "webchat",
            "imessage",
        ):
            if key in data and key not in [c["name"] for c in channels]:
                cfg = data[key]
                if isinstance(cfg, dict):
                    channels.append({"name": key, "enabled": cfg.get("enabled", True)})
        return channels
    except Exception:
        return []


def _build_channel_data(config):
    """Build channel message data from gateway.log (outgoing) + session files (incoming)."""
    import re as _re

    try:
        str(Path.home())
        today = datetime.now().strftime("%Y-%m-%d")
        gw_log = os.path.join(_get_openclaw_dir(), "logs", "gateway.log")
        session_dir = os.path.join(_get_openclaw_dir(), "agents", "main", "sessions")
        channels = {}

        known_channels = {
            "telegram",
            "imessage",
            "whatsapp",
            "signal",
            "discord",
            "slack",
            "webchat",
            "irc",
            "googlechat",
            "msteams",
        }

        # ── Outgoing: parse gateway.log ──────────────────────────────────────
        if os.path.exists(gw_log):
            with open(gw_log, errors="ignore") as f:
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    ts_match = _re.match(r"(\d{4}-\d{2}-\d{2}T[\d:.]+Z)", raw)
                    if not ts_match or today not in ts_match.group(1):
                        continue
                    ts = ts_match.group(1)
                    ch_match = _re.search(r"\[(\w+)\]", raw)
                    if not ch_match:
                        continue
                    ch_name = ch_match.group(1).lower()
                    if ch_name not in known_channels:
                        continue
                    if ch_name not in channels:
                        channels[ch_name] = {
                            "messages": [],
                            "todayIn": 0,
                            "todayOut": 0,
                            "total": 0,
                        }
                    rest = raw[ts_match.end() :].strip()
                    if any(
                        x in rest
                        for x in (
                            "sendMessage ok",
                            "send ok",
                            "delivered",
                            "sendPhoto ok",
                            "sendAudio ok",
                            "sendDocument ok",
                        )
                    ):
                        channels[ch_name]["todayOut"] += 1
                        channels[ch_name]["total"] += 1
                        channels[ch_name]["messages"].append(
                            {
                                "direction": "out",
                                "content": "",
                                "timestamp": ts,
                                "sender": "Diya",
                            }
                        )

        # ── Incoming: parse session JSONL files ──────────────────────────────
        # Telegram sessions contain "message_id" in first user message
        # iMessage sessions contain media paths or iMessage-specific metadata
        if os.path.isdir(session_dir):
            for fname in sorted(os.listdir(session_dir)):
                if not fname.endswith(".jsonl"):
                    continue
                fpath = os.path.join(session_dir, fname)
                try:
                    mtime = datetime.fromtimestamp(os.path.getmtime(fpath)).strftime(
                        "%Y-%m-%d"
                    )
                    if mtime != today:
                        continue
                    detected_ch = None
                    first_user_ts = None
                    first_user_text = ""
                    with open(fpath, errors="ignore") as f2:
                        for line in f2:
                            try:
                                obj = json.loads(line)
                                if (
                                    obj.get("type") == "message"
                                    and obj.get("message", {}).get("role") == "user"
                                ):
                                    content = obj["message"].get("content", "")
                                    text = (
                                        content
                                        if isinstance(content, str)
                                        else " ".join(
                                            c.get("text", "")
                                            for c in content
                                            if isinstance(c, dict)
                                        )
                                    )
                                    if "message_id" in text and "sender_id" in text:
                                        if "imessage" in text.lower() or "+" in text:
                                            detected_ch = "imessage"
                                        else:
                                            detected_ch = "telegram"
                                        first_user_ts = obj.get("timestamp", "")
                                        first_user_text = text[:100]
                                    break
                            except Exception:
                                continue
                    if detected_ch and first_user_ts:
                        if detected_ch not in channels:
                            channels[detected_ch] = {
                                "messages": [],
                                "todayIn": 0,
                                "todayOut": 0,
                                "total": 0,
                            }
                        channels[detected_ch]["todayIn"] += 1
                        channels[detected_ch]["total"] += 1
                        channels[detected_ch]["messages"].append(
                            {
                                "direction": "in",
                                "content": first_user_text,
                                "timestamp": first_user_ts,
                                "sender": "User",
                            }
                        )
                except Exception:
                    continue

        # Cap and reverse (newest first)
        for ch in channels.values():
            ch["messages"] = ch["messages"][-50:]
            ch["messages"].sort(key=lambda x: x.get("timestamp", ""), reverse=True)

        return channels
    except Exception as e:
        log.warning(f"Channel data error: {e}")
        return {}


def _build_cron_jobs(paths):
    """Build cron jobs list for snapshot."""
    import json as _j2

    home = str(Path.home())
    cron_candidates = [
        os.path.join(_get_openclaw_dir(), "cron", "jobs.json"),
        os.path.join(_get_openclaw_dir(), "agents", "main", "cron", "jobs.json"),
    ]
    cron_file = next((p for p in cron_candidates if os.path.isfile(p)), None)
    if not cron_file:
        return []
    try:
        data = _j2.load(open(cron_file))
        jobs = data.get("jobs", []) if isinstance(data, dict) else data
        result = []
        for j in jobs:
            sched_obj = j.get("schedule", {})
            result.append(
                {
                    "id": j.get("id", ""),
                    "name": j.get("name", ""),
                    "enabled": j.get("enabled", True),
                    "schedule": sched_obj,
                    "task": j.get("task", "")[:200],
                    "state": j.get("state", {}),
                    "lastRun": None,
                    "lastStatus": None,
                }
            )
        return result
    except Exception:
        return []


def _seconds_since(ts) -> int:
    """Seconds elapsed since an ISO-ish timestamp string (the store writes naive
    local wall-clock), clamped to >= 0; returns 0 on any parse failure. Used so
    the device's approval ``waiting_seconds`` is a real value, not always 0."""
    if not ts:
        return 0
    try:
        from datetime import datetime
        s = str(ts).strip().replace("Z", "")
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            dt = datetime.fromisoformat(s.split(".")[0].split("+")[0])
        ref = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
        return max(0, int((ref - dt).total_seconds()))
    except Exception:
        return 0


# ── Daemon-side STUCK-agent detection (issue clawscope-hardware#15) ──────────
# The desk device promises a "<runtime> stuck: N tool calls, no progress"
# banner. Until now the ONLY stuck/loop signal came from the enforcement PROXY
# (clawscope.proxy.LoopDetector.ingest_loop_signal), so anyone NOT running the
# proxy never saw it. This detector reconstructs the same signal from the event
# stream the daemon already ingests into DuckDB, so it works for EVERYONE,
# proxy-independent. It is strictly read-only (it only READS events and WRITES a
# loop_signals row — it never touches the agent), so it can default ON.
#
# Definition of "stuck": a recently-active, non-ended session whose newest
# events are a long CONSECUTIVE run of tool activity with NO progress marker
# since the streak began. A progress marker is what a healthy agent emits
# between tool batches: an assistant message carrying TEXT content (a reply /
# reasoning, not just tool_use), a user message, or a session end. A normal
# agent doing real work breaks its tool streak with text replies and hits
# results, so only a true no-progress streak that is BOTH long (>= threshold
# tool calls) AND slow (spanning >= min-seconds wall-clock) trips it. Both
# bounds must hold so a fast burst of tool calls (legitimate parallel work)
# and a small streak are both excused.
STUCK_TOOL_THRESHOLD = int(os.environ.get("CLAWSCOPE_STUCK_TOOLS", "25"))
STUCK_MIN_SECONDS = int(os.environ.get("CLAWSCOPE_STUCK_SECONDS", "180"))
# How recently a session must have been active to be a candidate. A truly idle
# session (last active hours ago) is not "stuck right now" — it just stopped.
STUCK_RECENT_MINUTES = int(os.environ.get("CLAWSCOPE_STUCK_RECENT_MINUTES", "15"))

# Latest stuck-detection result, cached so the (plaintext, self-clearing)
# HEARTBEAT can carry it to the cloud's device_summary — the WiFi desk device
# fetches the CLOUD summary (built from Postgres), NOT the local dashboard or
# the legacy E2E snapshot, so loop_signals alone never reached it. ``ts`` is the
# wall-clock the result was last refreshed; ``items`` is the (possibly empty)
# top-few stuck list, each already carrying the built banner ``message``. An
# EMPTY items with a fresh ts means "checked, none stuck" → the device self-
# clears. The heartbeat treats a STALE ts (>5 min) as "no signal" so a wedged
# detector can't pin a banner forever.
_LATEST_STUCK: dict = {"ts": 0.0, "items": []}
# Heartbeat only trusts a stuck cache refreshed within this window (seconds).
_STUCK_HEARTBEAT_FRESH_SECONDS = 300
# Cap how much stuck rides each heartbeat (keep the plaintext payload tiny).
_STUCK_HEARTBEAT_MAX_ITEMS = 5
_STUCK_HEARTBEAT_MAX_MSG = 200
# How many newest events to inspect per candidate session. 120 comfortably
# covers a streak well past the threshold plus the preceding progress marker.
_STUCK_EVENT_WINDOW = 120
# ── n-gram circular-loop detector constants ───────────────────────────────
NGRAM_MIN_TOOL_CALLS = int(os.environ.get("CLAWSCOPE_NGRAM_MIN_TOOLS", "6"))
NGRAM_MIN_REPEATS    = int(os.environ.get("CLAWSCOPE_NGRAM_MIN_REPEATS", "3"))
_NGRAM_EVENT_WINDOW  = 80  # newest-first events to inspect per session

# Event types that count as a TOOL action in the streak. Covers every ingest
# variant (Anthropic-style, OpenClaw v3 dotted, camelCase, hyphenated) so the
# streak counts the same tool turns the transcript renders. Mirrors
# local_store._TOOL_CALL_TOPLEVEL_EVENT_TYPES + the result/dotted forms.
# Top-level tool-CALL events (family adapters emit these directly). Tool RESULT
# events are deliberately EXCLUDED — a result is not a new invocation, and
# counting it double-counts each round-trip (~2x inflation).
_STUCK_TOPLEVEL_TOOL_CALL_TYPES = frozenset({
    "tool_call", "tool_use", "toolcall", "tool.call", "tool.invoked",
})
# Assistant/model turn envelopes that may HOST tool calls inside the message
# (OpenClaw v3 ``model.completed`` + ``data.toolMetas``; Claude Code ``assistant``
# + ``message.content`` tool_use blocks). Counted via the canonical
# ``_iter_tool_invocation_names`` so the streak counts the same tool turns the
# rest of the app counts — top-level ``tool_call`` is rare on the real runtimes.
_STUCK_ASSISTANT_EVENT_TYPES = frozenset({
    "assistant", "message", "model.completed", "subagent:assistant",
})
# Event types that are unambiguously a PROGRESS marker on their own (no need to
# inspect content). A user prompt or a session end breaks any streak.
_STUCK_PROGRESS_EVENT_TYPES = frozenset({
    "user", "prompt.submitted",
    "session.ended", "session.end", "session.completed", "session.stopped",
})


def _stuck_tool_call_count(et: str, data: Any) -> int:
    """Number of tool CALLS an event represents (0 if none). Handles all three
    real shapes: a top-level ``tool_call``/``tool_use`` event (1), OpenClaw v3
    ``model.completed`` with ``data.toolMetas`` (N), and Claude Code ``assistant``
    with ``message.content`` tool_use blocks (N). Mirrors the app-wide
    ``_iter_tool_invocation_names`` so the streak counts what everything else
    counts — and counts CALLS only, never tool_result. Never raises."""
    if et in _STUCK_TOPLEVEL_TOOL_CALL_TYPES:
        return 1
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return 0
    if not isinstance(data, dict):
        return 0
    try:
        from clawscope.local_store import _iter_tool_invocation_names
        return sum(1 for _ in _iter_tool_invocation_names(et, data))
    except Exception:
        return 0


def _stuck_event_role(data: Any) -> str:
    """Best-effort role for an event payload. ``data`` may be a dict, a JSON
    string, or junk — mirror _row_to_event/_brain_row_renderable defensiveness
    and never raise. Returns a lowercase role ('assistant'/'user'/'system'/…)
    or '' when none is discernible."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return ""
    if not isinstance(data, dict):
        return ""
    role = data.get("role")
    if not role and isinstance(data.get("message"), dict):
        role = data["message"].get("role")
    return str(role or "").strip().lower()


def _stuck_assistant_has_text(data: Any) -> bool:
    """True if an assistant event carries real TEXT content (a reply / visible
    reasoning), as opposed to a tool-call-only turn. Walks the common content
    shapes: a plain string, or a list of blocks where a ``text`` block has
    non-empty text. ``tool_use``/``toolCall`` blocks do NOT count as text —
    those ARE the streak. Never raises."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            # A non-JSON string body is itself text content.
            return bool(data.strip())
    if not isinstance(data, dict):
        return False
    msg = data.get("message") if isinstance(data.get("message"), dict) else data
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        for blk in content:
            if not isinstance(blk, dict):
                # A bare string block counts as text.
                if isinstance(blk, str) and blk.strip():
                    return True
                continue
            btype = str(blk.get("type") or "").lower()
            if btype in ("text", "output_text") and str(blk.get("text") or "").strip():
                return True
            # Some shapes omit ``type`` but carry ``text`` directly.
            if not btype and str(blk.get("text") or "").strip():
                return True
    # Anthropic SDK also surfaces a top-level ``text`` on some assistant rows.
    if isinstance(msg.get("text"), str) and msg["text"].strip():
        return True
    # OpenClaw v3 ``model.completed`` turns carry the reply under different keys
    # (a string ``completionText``/``completion`` or a list ``assistantTexts``);
    # a real text reply there is progress too, so a v3 narration breaks the streak.
    for k in ("completionText", "completion"):
        if isinstance(data.get(k), str) and data[k].strip():
            return True
    at = data.get("assistantTexts")
    if isinstance(at, list) and any(isinstance(t, str) and t.strip() for t in at):
        return True
    return False


def _detect_stuck_sessions(store) -> list[dict]:
    """Reconstruct the proxy's stuck/loop signal from the DuckDB event stream.

    For each recently-active, NON-ended session, walk its newest events
    newest->older counting the CONSECUTIVE tool streak since the last progress
    marker. A streak that is BOTH long (>= STUCK_TOOL_THRESHOLD tool calls) AND
    slow (>= STUCK_MIN_SECONDS wall-clock span) marks the session STUCK.

    Returns a list of ``{session_id, runtime, tool_calls, since_seconds}``,
    most-stuck (longest streak) first. Read-only and never raises — any store
    error logs a warning and yields ``[]`` so the daemon loop is never taken
    down by detection.
    """
    try:
        from clawscope import waste_flags as _wf
    except Exception:
        _wf = None

    try:
        sessions = store.query_sessions_table(limit=300) or []
    except Exception as e:  # noqa: BLE001
        log.warning("stuck-detect: query_sessions_table failed: %s", e)
        return []

    out: list[dict] = []
    for s in sessions:
        if not isinstance(s, dict):
            continue
        # Skip ended sessions outright — a finished agent is not "stuck".
        if s.get("ended_at"):
            continue
        status = str(s.get("status") or "").lower()
        if status in ("ended", "completed", "stopped", "failed"):
            continue
        sid = s.get("session_id") or ""
        if not sid:
            continue
        # Recency gate: only sessions active in the last STUCK_RECENT_MINUTES
        # are candidates. query_sessions_table is ordered most-recent-active
        # first, so the first stale row lets us stop scanning the tail.
        last_active = s.get("last_active_at") or s.get("started_at")
        idle_s = _seconds_since(last_active)
        if last_active and idle_s > STUCK_RECENT_MINUTES * 60:
            break

        try:
            events = store.query_events(
                session_id=sid, limit=_STUCK_EVENT_WINDOW,
            ) or []
        except Exception as e:  # noqa: BLE001
            log.warning("stuck-detect: query_events failed for %s: %s", sid, e)
            continue
        # query_events returns newest-first (ORDER BY ts DESC). Walk it in that
        # order, counting the consecutive tool streak until the first progress
        # marker. ``newest_ts``/``oldest_ts`` bound the streak's wall-clock span.
        tool_calls = 0
        newest_ts = None
        oldest_ts = None
        for ev in events:
            if not isinstance(ev, dict):
                continue
            et = str(ev.get("event_type") or "").strip().lower()
            data = ev.get("data")
            ts = ev.get("ts")

            if et in _STUCK_PROGRESS_EVENT_TYPES:
                break  # user prompt / session end → progress, streak ends.
            # An assistant / model.completed turn carrying TEXT is a reply →
            # progress. A user message is progress regardless of et. A tool-only
            # assistant/model turn is NOT progress — its hosted tools are counted.
            role = _stuck_event_role(data)
            if role == "user":
                break
            if et in _STUCK_ASSISTANT_EVENT_TYPES or role == "assistant":
                if _stuck_assistant_has_text(data):
                    break  # text reply → progress.

            # Count tool CALLS for this event — top-level tool_call OR tool calls
            # hosted inside an assistant/model envelope (toolMetas / content
            # blocks). Counts calls only (never tool_result), so the threshold +
            # the reported number mean real invocations.
            n = _stuck_tool_call_count(et, data)
            if n:
                tool_calls += n
                if newest_ts is None:
                    newest_ts = ts
                oldest_ts = ts
            # Any other event (tool_result, heartbeat, model.changed, system, …)
            # is neither a new tool call nor progress — skip without breaking.
            continue

        if tool_calls < STUCK_TOOL_THRESHOLD:
            continue
        # Wall-clock span of the streak (oldest..newest tool call). _seconds_since
        # on the OLDEST streak event is the streak duration only if the newest
        # is ~now; compute the explicit span instead to be precise.
        span = _stuck_streak_span_seconds(oldest_ts, newest_ts)
        if span < STUCK_MIN_SECONDS:
            continue
        runtime = "openclaw"
        if _wf is not None:
            try:
                runtime = _wf.runtime_from_session_id(sid) or "openclaw"
            except Exception:
                runtime = "openclaw"
        out.append({
            "session_id": sid,
            "runtime": runtime,
            "tool_calls": tool_calls,
            "since_seconds": span,
        })

    out.sort(key=lambda r: r.get("tool_calls", 0), reverse=True)
    return out


def _stuck_streak_span_seconds(oldest_ts, newest_ts) -> int:
    """Wall-clock seconds between the oldest and newest tool-call in a streak.
    Both are ISO-ish naive local strings (the store's convention). Falls back to
    'seconds since oldest' when newest is unparseable, and 0 on total failure."""
    try:
        from datetime import datetime as _dt

        def _parse(x):
            s = str(x).strip().replace("Z", "")
            try:
                return _dt.fromisoformat(s)
            except ValueError:
                return _dt.fromisoformat(s.split(".")[0].split("+")[0])

        if oldest_ts and newest_ts:
            o, n = _parse(oldest_ts), _parse(newest_ts)
            return max(0, int((n - o).total_seconds()))
    except Exception:
        pass
    # Fallback: treat the streak as running until now.
    return _seconds_since(oldest_ts)


def _extract_tool_signatures(et: str, data: Any) -> list[tuple[str, str]]:
    """(tool_name, input_fingerprint) pairs for one event.

    Fingerprint is a short prefix of sorted-JSON input — stable key for
    identical-call detection without expensive hashing. Returns [] for
    non-tool events. Handles all three on-wire shapes. Never raises."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return []
    if not isinstance(data, dict):
        return []
    et_l = et.lower()

    def _fp(inp: Any) -> str:
        try:
            return json.dumps(inp, sort_keys=True, default=str)[:80]
        except Exception:
            return repr(inp)[:80]

    # Shape 1: top-level tool_call / tool_use / tool.call
    if et_l in _STUCK_TOPLEVEL_TOOL_CALL_TYPES:
        name = data.get("name") or data.get("tool") or ""
        return [(str(name), _fp(data.get("input") or data.get("params") or {}))] if name else []

    # Shape 2: toolMetas projection (OpenClaw v3 model.completed)
    metas = data.get("toolMetas")
    if isinstance(metas, list):
        return [
            (str(m.get("name") or m.get("tool")), _fp(m.get("input") or {}))
            for m in metas
            if isinstance(m, dict) and (m.get("name") or m.get("tool"))
        ]

    # Shape 3: message.content tool blocks (Claude Code assistant events)
    msg = data.get("message")
    if isinstance(msg, dict):
        blks = msg.get("content") or []
        if isinstance(blks, list):
            return [
                (str(b.get("name") or b.get("tool")), _fp(b.get("input") or {}))
                for b in blks
                if isinstance(b, dict)
                and b.get("type") in ("toolCall", "tool_use")
                and (b.get("name") or b.get("tool"))
            ]
    return []


def _ngram_runtime(sid: str) -> str:
    """Best-effort runtime string for a session_id. Never raises."""
    try:
        from clawscope import waste_flags as _wf
        return _wf.runtime_from_session_id(sid) or "openclaw"
    except Exception:
        return "openclaw"


def _detect_ngram_loop_sessions(store) -> list[dict]:
    """Detect circular tool-call patterns via unigram / bigram repetition.

    Walks each recently-active session's tool-call sequence (oldest→newest),
    flagging when a single (tool, input) pair repeats >= NGRAM_MIN_REPEATS
    times (unigram) or a two-call sequence repeats >= NGRAM_MIN_REPEATS times
    (bigram). Returns [{session_id, runtime, loop_pattern, repeat_count,
    tool_calls, since_seconds}] most-repeated first. Read-only; never raises.
    Complements _detect_stuck_sessions (which only measures streak length) by
    catching low-volume circular loops that stay under STUCK_TOOL_THRESHOLD."""
    try:
        sessions = store.query_sessions_table(limit=300) or []
    except Exception as e:  # noqa: BLE001
        log.warning("ngram-detect: sessions query failed: %s", e)
        return []

    out: list[dict] = []
    for s in sessions:
        if not isinstance(s, dict):
            continue
        if s.get("ended_at"):
            continue
        status = str(s.get("status") or "").lower()
        if status in ("ended", "completed", "stopped", "failed"):
            continue
        sid = s.get("session_id") or ""
        if not sid:
            continue
        last_active = s.get("last_active_at") or s.get("started_at")
        if last_active and _seconds_since(last_active) > STUCK_RECENT_MINUTES * 60:
            break
        try:
            events = store.query_events(session_id=sid, limit=_NGRAM_EVENT_WINDOW) or []
        except Exception as e:  # noqa: BLE001
            log.debug("ngram-detect: events(%s) failed: %s", sid, e)
            continue

        # query_events returns newest-first; reverse to get oldest-first for
        # chronological sequence analysis.
        sigs: list[tuple[str, str]] = []
        ts_first = None
        ts_last = None
        for ev in reversed(events):
            if not isinstance(ev, dict):
                continue
            pairs = _extract_tool_signatures(
                str(ev.get("event_type") or "").strip().lower(), ev.get("data")
            )
            if pairs:
                sigs.extend(pairs)
                ts = ev.get("ts")
                if ts_first is None:
                    ts_first = ts
                ts_last = ts

        if len(sigs) < NGRAM_MIN_TOOL_CALLS:
            continue

        from collections import Counter
        span = _stuck_streak_span_seconds(ts_first, ts_last)
        rt = _ngram_runtime(sid)

        # Unigram check: same (tool, input) pair repeated
        ug = Counter(sigs).most_common(1)
        if ug and ug[0][1] >= NGRAM_MIN_REPEATS:
            out.append({
                "session_id": sid,
                "runtime": rt,
                "loop_pattern": f"{ug[0][0][0]}(…) ×{ug[0][1]}",
                "repeat_count": ug[0][1],
                "tool_calls": len(sigs),
                "since_seconds": span,
            })
            continue

        # Bigram check: same two-call sequence repeated
        if len(sigs) >= 4:
            bg = Counter(zip(sigs, sigs[1:])).most_common(1)
            if bg and bg[0][1] >= NGRAM_MIN_REPEATS:
                n1, n2 = bg[0][0][0][0], bg[0][0][1][0]
                out.append({
                    "session_id": sid,
                    "runtime": rt,
                    "loop_pattern": f"{n1}→{n2} ×{bg[0][1]}",
                    "repeat_count": bg[0][1],
                    "tool_calls": len(sigs),
                    "since_seconds": span,
                })

    out.sort(key=lambda r: r.get("repeat_count", 0), reverse=True)
    return out


def _emit_stuck_signals(store, state: dict) -> int:
    """Run stuck detection and emit each as a loop_signals row so the EXISTING
    device-alert path (``_build_device_summary`` → ``query_recent_loop_signals``)
    fires the "<runtime> stuck" banner WITHOUT a new alert source. Dedupes per
    session within STUCK_REEMIT_SECONDS so we don't re-write every tick; the
    30-minute ``last_seen`` window in the snapshot auto-clears the banner once a
    session stops being stuck (we simply stop re-emitting). Returns the count of
    sessions detected as stuck this tick. Never raises into the daemon loop."""
    try:
        stuck = _detect_stuck_sessions(store)
    except Exception as e:  # noqa: BLE001
        log.warning("stuck-detect: detector errored: %s", e)
        # Detector errored — do NOT touch _LATEST_STUCK here: leaving the old
        # value is harmless because the heartbeat staleness gate (5 min) will
        # drop it; clearing it on a transient error would suppress a real,
        # still-stuck banner mid-incident. (When detection SUCCEEDS with no
        # stuck below, we DO refresh ts with items=[] to self-clear.)
        return 0

    # Refresh the heartbeat cache every tick the detector RAN — including the
    # no-stuck case (items=[], fresh ts) so the cloud/device self-clears. Build
    # the same banner messages the loop_signals path emits, capped tiny for the
    # plaintext heartbeat. Never let cache bookkeeping take down the loop.
    try:
        items = []
        for st in stuck[:_STUCK_HEARTBEAT_MAX_ITEMS]:
            n = int(st.get("tool_calls") or 0)
            mins = max(1, int(st.get("since_seconds") or 0) // 60)
            rt = str(st.get("runtime") or "openclaw")
            msg = f"{rt} stuck: {n} tool calls, no progress for {mins}m"
            items.append({
                "runtime": rt,
                "tool_calls": n,
                "since_seconds": int(st.get("since_seconds") or 0),
                "message": msg[:_STUCK_HEARTBEAT_MAX_MSG],
            })
        _LATEST_STUCK["items"] = items
        _LATEST_STUCK["ts"] = time.time()
    except Exception as _ce:  # noqa: BLE001
        log.debug("stuck-detect: cache refresh failed (continuing): %s", _ce)

    memo = state.setdefault("stuck_emit_memo", {})
    if not isinstance(memo, dict):
        memo = {}
        state["stuck_emit_memo"] = memo
    now = time.time()
    # Don't re-write a session's signal more than once per re-emit window, but
    # DO re-emit periodically so ``last_seen`` stays fresh inside the snapshot's
    # 30-min window while the session remains stuck.
    reemit = max(30, STUCK_MIN_SECONDS // 2)

    emitted = 0
    for st in stuck:
        sid = st["session_id"]
        last = memo.get(sid)
        if isinstance(last, (int, float)) and (now - last) < reemit:
            continue
        n = int(st["tool_calls"])
        mins = max(1, st["since_seconds"] // 60)
        rt = st["runtime"]
        msg = f"{rt} stuck: {n} tool calls, no progress for {mins}m"
        try:
            store.ingest_loop_signal(
                session_id=sid,
                # Stable signature per session so a re-emit UPSERTs the same row
                # (GREATEST bumps repeat_count, refreshes last_seen) instead of
                # piling up rows — matches the proxy's (session_id, signature) PK.
                signature="daemon_stuck",
                repeat_count=n,
                severity="warning",
                agent_type=rt,
                details={
                    "source": "daemon_stuck_detector",
                    "message": msg,
                    "tool_calls": n,
                    "since_seconds": st["since_seconds"],
                },
            )
            memo[sid] = now
            emitted += 1
            log.info("stuck-detect: %s", msg)
        except Exception as e:  # noqa: BLE001
            log.warning("stuck-detect: ingest_loop_signal failed for %s: %s",
                        sid, e)
            continue
    # ── n-gram circular-loop detector ────────────────────────────────────
    try:
        ngram = _detect_ngram_loop_sessions(store)
    except Exception as _ne:  # noqa: BLE001
        log.warning("ngram-detect: detector errored: %s", _ne)
        ngram = []
    for nl in ngram:
        sid = nl["session_id"]
        k = f"{sid}|ngram"
        last = memo.get(k)
        if isinstance(last, (int, float)) and (now - last) < reemit:
            continue
        rt = nl["runtime"]
        pattern = nl.get("loop_pattern", "?")
        n_calls = nl.get("tool_calls", 0)
        msg = f"{rt}: circular loop — {pattern} ({n_calls} calls)"
        try:
            store.ingest_loop_signal(
                session_id=sid,
                signature="daemon_ngram_loop",
                repeat_count=nl.get("repeat_count", 0),
                severity="warning",
                agent_type=rt,
                details={
                    "source": "daemon_ngram_detector",
                    "message": msg,
                    "loop_pattern": pattern,
                    "tool_calls": n_calls,
                    "since_seconds": nl.get("since_seconds", 0),
                },
            )
            memo[k] = now
            emitted += 1
            log.info("ngram-detect: %s", msg)
        except Exception as _ee:  # noqa: BLE001
            log.warning("ngram-detect: ingest failed for %s: %s", sid, _ee)

    # Bound memo growth: drop entries we haven't touched in an hour.
    try:
        for k in [k for k, v in memo.items()
                  if not (isinstance(v, (int, float)) and (now - v) < 3600)]:
            memo.pop(k, None)
    except Exception:
        pass
    return emitted


# ── Daemon-side trajectory detectors (issue #2999) ──────────────────────────
# The stuck detector above catches ONE failure class (long no-progress tool
# streak). ``clawscope.detectors`` adds the rest of the honest landing-page
# promise — circular loops, no-progress-with-no-writes, repeated tool failures,
# and the NARROW "agent continued after a failed command" discrepancy — as small
# judge-free heuristics over the SAME DuckDB trajectories (the artifact-reading
# moat; works for ALL runtimes, proxy-independent). It rides the EXACT same
# surfacing as the stuck detector: a ``loop_signals`` row (so the device alert
# fires) + a fold into ``_LATEST_STUCK`` (the plaintext, self-clearing heartbeat
# slice -> cloud device_summary.alert), so it lands on the device + cloud with
# ZERO cloud/firmware changes. Detection only — never a kill; the incident text
# tells the human they can Stop/Pause from the dashboard or device.
DETECT_EVAL_INTERVAL_SEC = int(os.environ.get("CLAWSCOPE_DETECT_INTERVAL", "60"))
# loop_signals' device-alert gate is repeat_count>=5 (see _build_device_summary).
# Map detector severity to a count that clears that gate so an incident actually
# surfaces; the count is illustrative (it is the alert's "how loud", not a tool
# tally for the discrepancy/failure kinds).
_DETECT_SEVERITY_COUNT = {"warning": 8, "info": 5}


def _candidate_active_sessions(store) -> list[dict]:
    """Recently-active, non-ended sessions — the same candidate set the stuck
    detector walks. Read-only, never raises (returns [] on any store error)."""
    try:
        sessions = store.query_sessions_table(limit=300) or []
    except Exception as e:  # noqa: BLE001
        log.warning("detectors: query_sessions_table failed: %s", e)
        return []
    out: list[dict] = []
    for s in sessions:
        if not isinstance(s, dict):
            continue
        if s.get("ended_at"):
            continue
        status = str(s.get("status") or "").lower()
        if status in ("ended", "completed", "stopped", "failed"):
            continue
        if not (s.get("session_id") or ""):
            continue
        last_active = s.get("last_active_at") or s.get("started_at")
        if last_active and _seconds_since(last_active) > STUCK_RECENT_MINUTES * 60:
            break  # ordered most-recent-active first -> tail is all stale
        out.append(s)
    return out


def _emit_detector_incidents(store, state: dict) -> int:
    """Run ``clawscope.detectors`` over each active session, emit each incident
    as a ``loop_signals`` row (reusing the stuck detector's device-alert path)
    and fold the highest-severity incident per session into ``_LATEST_STUCK``
    so the plaintext heartbeat carries it to cloud/device. Deduped per
    (session, kind) within a re-emit window; self-clears when the behavior stops
    (we simply stop re-emitting and the 30-min loop_signals window ages out).
    Never raises into the daemon loop. Returns the number of incidents emitted.
    """
    try:
        from clawscope import detectors as _det
    except Exception as e:  # noqa: BLE001
        log.warning("detectors: import failed: %s", e)
        return 0

    candidates = _candidate_active_sessions(store)
    if not candidates:
        return 0

    memo = state.setdefault("detector_emit_memo", {})
    if not isinstance(memo, dict):
        memo = {}
        state["detector_emit_memo"] = memo
    now = time.time()
    reemit = max(30, STUCK_MIN_SECONDS // 2)

    heartbeat_items: list[dict] = []
    emitted = 0
    for s in candidates:
        sid = s.get("session_id") or ""
        try:
            events = store.query_events(
                session_id=sid, limit=_det.DETECT_EVENT_WINDOW,
            ) or []
        except Exception as e:  # noqa: BLE001
            log.warning("detectors: query_events failed for %s: %s", sid, e)
            continue
        try:
            incidents = _det.run_all(events, sid) or []
        except Exception as e:  # noqa: BLE001
            log.warning("detectors: run_all errored for %s: %s", sid, e)
            continue
        if not incidents:
            continue

        # Fold the highest-severity incident (run_all sorts warning-first) into
        # the heartbeat slice so the device alert shows the loudest one.
        top = incidents[0]
        heartbeat_items.append({
            "runtime": str(top.get("runtime") or "openclaw"),
            "kind": top.get("kind"),
            "tool_calls": int((top.get("evidence") or {}).get("total_tool_calls")
                              or (top.get("evidence") or {}).get("tool_calls") or 0),
            "since_seconds": 0,
            "message": str(top.get("title") or "")[:_STUCK_HEARTBEAT_MAX_MSG],
        })

        for inc in incidents:
            kind = inc.get("kind")
            memo_key = f"{sid}::{kind}"
            last = memo.get(memo_key)
            if isinstance(last, (int, float)) and (now - last) < reemit:
                continue
            sev = str(inc.get("severity") or "warning")
            count = _DETECT_SEVERITY_COUNT.get(sev, 5)
            try:
                store.ingest_loop_signal(
                    session_id=sid,
                    # Stable per-kind signature so a re-emit UPSERTs the same row
                    # (matches the (session_id, signature) PK) instead of piling
                    # up; distinct from the stuck detector's "daemon_stuck".
                    signature=f"daemon_detect_{kind}",
                    repeat_count=count,
                    severity="warning" if sev == "warning" else "info",
                    agent_type=str(inc.get("runtime") or "openclaw"),
                    details={
                        "source": "daemon_detector",
                        "kind": kind,
                        "message": inc.get("title"),
                        "detail": inc.get("detail"),
                        "evidence": inc.get("evidence"),
                        "first_bad_step": inc.get("first_bad_step"),
                    },
                )
                memo[memo_key] = now
                emitted += 1
                log.info("detectors: %s", inc.get("title"))
            except Exception as e:  # noqa: BLE001
                log.warning("detectors: ingest_loop_signal failed for %s: %s",
                            sid, e)
                continue

    # Fold detector incidents into the heartbeat slice WITHOUT clobbering a
    # fresh stuck-detector result: only append (the stuck detector owns the
    # self-clear refresh). When the stuck cache is stale, replace it.
    try:
        if heartbeat_items:
            if (now - float(_LATEST_STUCK.get("ts") or 0)) < _STUCK_HEARTBEAT_FRESH_SECONDS:
                existing = list(_LATEST_STUCK.get("items") or [])
                existing.extend(heartbeat_items)
                _LATEST_STUCK["items"] = existing[:_STUCK_HEARTBEAT_MAX_ITEMS]
            else:
                _LATEST_STUCK["items"] = heartbeat_items[:_STUCK_HEARTBEAT_MAX_ITEMS]
            _LATEST_STUCK["ts"] = now
    except Exception as _ce:  # noqa: BLE001
        log.debug("detectors: heartbeat fold failed (continuing): %s", _ce)

    # Bound memo growth: drop entries not touched in an hour.
    try:
        for k in [k for k, v in memo.items()
                  if not (isinstance(v, (int, float)) and (now - v) < 3600)]:
            memo.pop(k, None)
    except Exception:
        pass
    return emitted


# ── Per-session loops slice (Command River Phase-2) ─────────────────────────
# The desk device's deviceSummary.alert (and the heartbeat `stuck` payload)
# carries the loudest single incident's *banner text* but STRIPS the
# session_id, so the cloud Command River cannot bind a red "whirlpool" + the
# Kill/Pause alarm to the EXACT looping sub-agent lane. This slice fixes that:
# a small, bounded, plaintext `loops[]` array where every entry CARRIES the
# canonical session_id the river keys lanes on. It is sourced for free from
# the loop_signals rows the detector/stuck pass already wrote (no recompute,
# no extra DuckDB scan beyond one indexed read) and is self-clearing: a
# session that stops looping simply ages out of the 30-min loop_signals window
# and drops from the slice (mirrors the device alert's self-clear).
#
# Trust class: this is the SAME exposure as the already-shipped
# deviceSummary.alert — aggregate metadata (session id + a short plain-words
# title + counts). Titles are the detector's plain-words summary (e.g.
# "codex looping: 6x identical Bash calls"); the per-session encrypted brain
# feed carries the real content. Honesty: only rows a detector GENUINELY
# wrote appear here — never synthesized.
_LOOPS_SLICE_MAX = int(os.environ.get("CLAWSCOPE_LOOPS_SLICE_MAX", "12"))
# loop_signals signatures whose details.kind we trust as a real loop/stuck
# incident. Detector rows are "daemon_detect_<kind>"; the no-progress stuck
# detector writes "daemon_stuck"; the proxy LoopDetector writes a request-hash
# signature (a genuine loop too). We surface all of them.
_LOOPS_KIND_BY_SIGNATURE = {
    "daemon_stuck": "stuck_loop",
    "daemon_detect_stuck_loop": "stuck_loop",
    "daemon_detect_no_progress": "no_progress",
    "daemon_detect_repeated_tool_failure": "repeated_tool_failure",
    "daemon_detect_action_discrepancy": "action_discrepancy",
}
_LOOPS_VALID_KINDS = frozenset(_LOOPS_KIND_BY_SIGNATURE.values())


def _build_loops_slice(store):
    """Build the bounded, plaintext ``loops[]`` snapshot slice from the loop
    signals the detector/stuck pass already wrote.

    Each entry carries the CANONICAL ``session_id`` (exactly the id the
    detector ran on, which is the id ``query_sessions_table`` reports and the
    same form the river's ``subagents[].parent`` ids take) so the cloud
    Command River can bind a whirlpool + Kill/Pause alarm to the exact lane.

    Shape per entry::

        {
          "session_id":       str,   # canonical bare-or-prefixed id
          "kind":             "stuck_loop"|"no_progress"|
                              "repeated_tool_failure"|"action_discrepancy",
          "title":            str,   # plain-words incident text (device-equiv)
          "count":            int,   # loop repeat / tool-call / failure count
          "first_bad_step_ts": str|None,  # ISO ts the loop began (first_seen)
          "since":            str|None,    # alias of first_bad_step_ts
          "severity":         "warning"|"info",
          "runtime":          str,
        }

    Sourced from ``query_recent_loop_signals`` (one indexed read, 30-min
    self-clearing window) — NO recompute. Returns a list capped at
    ``_LOOPS_SLICE_MAX``, newest-loop first, deduped per session (highest
    repeat_count wins). Never raises — returns ``[]`` on any error so the
    river falls back to its honest no-whirlpool default.
    """
    try:
        sigs = store.query_recent_loop_signals(limit=50, since_minutes=30) or []
    except Exception as e:  # noqa: BLE001
        log.debug("loops-slice: query_recent_loop_signals failed: %s", e)
        return []

    out: list[dict] = []
    seen: dict[str, int] = {}  # session_id -> index in `out` (dedupe)
    for s in sigs:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("session_id") or "").strip()
        if not sid:
            continue  # CRITICAL: a loop with no session id cannot bind a lane.
        signature = str(s.get("signature") or "")
        det = s.get("details")
        if isinstance(det, str):
            try:
                det = json.loads(det)
            except Exception:
                det = None
        det = det if isinstance(det, dict) else {}

        # Resolve the kind: trust details.kind when it names a known detector
        # class, else map by signature, else (proxy request-hash signature)
        # fall back to the generic loop class. Skip anything we can't classify
        # as a real loop/stuck incident — never synthesize.
        kind = str(det.get("kind") or "").strip()
        if kind not in _LOOPS_VALID_KINDS:
            kind = _LOOPS_KIND_BY_SIGNATURE.get(signature, "")
        if not kind:
            # Proxy LoopDetector rows carry a request-hash signature (not in the
            # map) but are a genuine loop — classify as stuck_loop.
            kind = "stuck_loop" if signature else ""
        if kind not in _LOOPS_VALID_KINDS:
            continue

        try:
            count = int(s.get("repeat_count") or 0)
        except (TypeError, ValueError):
            count = 0

        # Title: prefer the detector's plain-words message (device-equivalent
        # exposure); else a generic kind+count line (keeps content out when we
        # are unsure — honesty invariant #3).
        title = str(det.get("message") or "").strip()
        runtime = str(s.get("agent_type") or det.get("runtime") or "").strip()
        if not title:
            rt = runtime or "an agent"
            if kind == "no_progress":
                title = f"{rt}: {count} tool calls, not advancing"
            elif kind == "repeated_tool_failure":
                title = f"{rt}: a tool failed {count} times"
            elif kind == "action_discrepancy":
                title = f"{rt} continued after a failed command"
            else:
                title = f"{rt} looping, {count} repeats, no progress"
        title = title[:160]

        first_seen = s.get("first_seen")
        first_bad = first_seen if isinstance(first_seen, str) and first_seen else None

        entry = {
            "session_id": sid,
            "kind": kind,
            "title": title,
            "count": count,
            "first_bad_step_ts": first_bad,
            "since": first_bad,
            "severity": str(s.get("severity") or "warning"),
            "runtime": runtime or "openclaw",
        }

        prev = seen.get(sid)
        if prev is not None:
            # One whirlpool per session: keep the loudest (highest count).
            if count > int(out[prev].get("count") or 0):
                out[prev] = entry
            continue
        seen[sid] = len(out)
        out.append(entry)
        if len(out) >= _LOOPS_SLICE_MAX:
            break
    return out


def _build_device_summary(spending, daily_usage, efficiency=None):
    """Compact, all-runtime payload for a WiFi hardware companion.

    Mirrors ``routes/device.py``'s ``/api/device/snapshot`` but built on the
    daemon's OWN store handle (never a ``read_only`` re-open — FLYWHEEL §1) so
    it rides the E2E-encrypted snapshot to cloud. The device GETs the snapshot,
    decrypts with the user's key, and reads this one small slice — the cloud
    never sees plaintext (E2E invariant preserved). Approve/Deny is wired (the
    daemon owns the approvals queue), ``alert`` is sourced from the daemon's
    loop-detection signals, and ``approval.waiting_seconds`` from the approval's
    ``created_at`` -- the device reads all three, so they must be populated here.

    Schema 2 adds a per-runtime ``runtimes`` array (cost / tokens / session
    count per active runtime, costliest first) alongside the names-only
    ``runtimes_active``; every schema-1 field is preserved (additive only).

    Never raises — every read degrades to a safe default so the device always
    gets a valid shape.
    """
    summary = {
        # schema 2 adds the per-runtime ``runtimes`` array (cost/tokens/
        # sessions per active runtime). Every schema-1 field is kept
        # unchanged for back-compat -- the addition is purely additive and
        # the firmware tolerates unknown fields, so an older device that
        # only reads schema-1 keys keeps working.
        "schema": 2,
        "cost_today_usd": round(float((spending or {}).get("today") or 0.0), 4),
        "tokens_today": int((daily_usage or {}).get("today") or 0),
        "active_sessions": 0,
        "runtimes_active": [],
        "runtimes": [],
        "health": "green",
        "alert": None,
        "approval": None,
    }
    try:
        from clawscope import local_store as _ls
        store = _ls.get_store()
    except Exception:
        return summary
    try:
        from clawscope import waste_flags as _wf
        rows = store.query_sessions_table(limit=300) or []
        active = [s for s in rows
                  if isinstance(s, dict) and s.get("status") == "active"]
        summary["active_sessions"] = len(active)
        summary["runtimes_active"] = sorted({
            (_wf.runtime_from_session_id(s.get("session_id") or "") or "openclaw")
            for s in active
        })
        # schema 2: per-runtime spend/tokens/session-count. Group the same
        # active rows by runtime (session_id prefix) and sum the cost_usd +
        # total_tokens that query_sessions_table already resolves (it
        # GREATEST()s the stored column with the events SUM). Guarded
        # separately so a grouping error degrades to the names-only
        # ``runtimes_active`` above rather than dropping the whole slice.
        try:
            agg: dict = {}
            for s in active:
                name = (
                    _wf.runtime_from_session_id(s.get("session_id") or "")
                    or "openclaw"
                )
                bucket = agg.setdefault(
                    name, {"cost": 0.0, "tokens": 0, "sessions": 0}
                )
                try:
                    bucket["cost"] += float(s.get("cost_usd") or 0.0)
                except (TypeError, ValueError):
                    pass
                try:
                    bucket["tokens"] += int(s.get("total_tokens") or 0)
                except (TypeError, ValueError):
                    pass
                bucket["sessions"] += 1
            summary["runtimes"] = [
                {
                    "name": name,
                    "cost_today_usd": round(b["cost"], 4),
                    "tokens_today": b["tokens"],
                    "sessions": b["sessions"],
                    # An active runtime is healthy here; a stuck approval is
                    # surfaced separately on the top-level ``health`` field.
                    "health": "green",
                }
                # Highest spend first so the device shows the costliest
                # runtime at the top.
                for name, b in sorted(
                    agg.items(),
                    key=lambda kv: (-kv[1]["cost"], kv[0]),
                )
            ]
        except Exception:
            pass
        # schema 2 (additive): per-runtime tools for the LEGACY encrypted
        # slice path (the live device path is the heartbeat -> cloud
        # device_summary; see _runtime_tools_payload).
        try:
            _rtt = _runtime_tools_payload(store)
            if _rtt:
                summary["runtime_tools"] = _rtt
        except Exception:
            pass
        # schema 2: per-session titles for the device's runtime-detail recent
        # -sessions rows. The title is the session's FIRST USER MESSAGE (real
        # content, e.g. "read flywheel.md ..."), so it rides the ENCRYPTED
        # deviceSummary (decrypted on-device) and NEVER the plaintext
        # device-agent endpoint -- raw content never leaves the daemon in the
        # clear (the cloud only ever stores an empty display_name for these).
        # The firmware looks each recent-session row up here by its BARE session
        # id (post-':' so it matches the device-agent rows) and falls back to a
        # short id when absent. Keyed by bare id, capped + truncated to keep the
        # ~8s-polled summary small. ``rows`` is already last_active DESC.
        try:
            titles: dict = {}
            for s in rows:
                if not isinstance(s, dict):
                    continue
                t = (s.get("title") or "").strip()
                if not t:
                    continue
                bare = str(s.get("session_id") or "").rsplit(":", 1)[-1]
                if bare and bare not in titles:
                    titles[bare] = t[:56]
                if len(titles) >= 40:
                    break
            if titles:
                summary["sessionTitles"] = titles
        except Exception:
            pass
    except Exception:
        pass
    try:
        from clawscope import waste_flags as _wf
        ap = [r for r in (store.query_approvals(status="pending", limit=200) or [])
              if isinstance(r, dict)]
        if ap:
            oldest = min(ap, key=lambda r: (r.get("created_at") or ""))
            sid = oldest.get("requestor_session_id") or ""
            summary["approval"] = {
                "id": oldest.get("id"),
                "action": oldest.get("action") or "tool call",
                "runtime": _wf.runtime_from_session_id(sid) or "openclaw",
                "session_id": sid,
                # The device renders a live "waiting Ns" timer; it read this
                # field and got 0 every time because we never sent it (#contract).
                "waiting_seconds": _seconds_since(oldest.get("created_at")),
            }
    except Exception:
        pass
    # Surface a "something is stuck" alert from the daemon's loop-detection
    # signals so the device alert card can fire. It was always null while the
    # alert source lived only in the dashboard process (#contract-drift). The
    # signals come from BOTH the enforcement proxy's LoopDetector AND (issue
    # clawscope-hardware#15) the daemon's proxy-independent _emit_stuck_signals,
    # so the banner now fires for everyone, not just proxy users.
    try:
        from clawscope import waste_flags as _wf
        sigs = store.query_recent_loop_signals(limit=5, since_minutes=30) or []
        hot = next((s for s in sigs if isinstance(s, dict)
                    and int(s.get("repeat_count") or 0) >= 5), None)
        if hot:
            # Prefer the precise message the daemon stuck-detector stashed in
            # ``details`` ("<rt> stuck: N tool calls, no progress for Mm");
            # fall back to the generic looping wording for proxy-only signals.
            det = hot.get("details")
            if isinstance(det, str):
                try:
                    det = json.loads(det)
                except Exception:
                    det = None
            msg = det.get("message") if isinstance(det, dict) else None
            if not msg:
                rt = (_wf.runtime_from_session_id(hot.get("session_id") or "")
                      or hot.get("agent_type") or "an agent")
                n = int(hot.get("repeat_count") or 0)
                msg = f"{rt} looping, {n} repeats, no progress"
            summary["alert"] = {"message": str(msg)[:200]}
    except Exception:
        pass
    # Efficiency grade + monthly savings hint (schema 2, additive). One letter
    # plus one dollar figure for the glance hero sub-line; the full ranked plan
    # lives on the web Cost tab. `efficiency` is the slice sync_system_snapshot
    # already computed this cycle (shared, never recomputed here — CPU budget).
    # Omitted entirely (older firmware tolerates unknown/missing fields) rather
    # than faked when the window is thin or the engine failed.
    try:
        if (isinstance(efficiency, dict) and efficiency.get("grade")
                and not efficiency.get("insufficient_data")):
            _save = 0.0
            for _a in (efficiency.get("actions") or []):
                try:
                    _save += float(_a.get("savings_monthly_usd") or 0.0)
                except (TypeError, ValueError):
                    pass
            summary["efficiency"] = {
                "grade": str(efficiency["grade"])[:1],
                "save_monthly_usd": round(_save, 2),
            }
    except Exception:
        pass
    # A waiting approval or a stuck/looping agent is what needs a human.
    if summary["approval"] or summary["alert"]:
        summary["health"] = "amber"
    return summary


def sync_system_snapshot(config: dict, state: dict, paths: dict) -> int:
    """Push system info + subagent data as encrypted snapshot.

    Skipped when sync is paused (expired trial), or when the user has opted
    out of cloud entirely (#1937, local-only mode) -- snapshot construction
    is expensive (multi-hundred-KB AES-encrypted blob) and pointless in
    local mode since nothing reads it."""
    try:
        from clawscope.config import is_cloud_disabled
        if is_cloud_disabled():
            return 0
    except Exception:
        pass
    import subprocess, platform, json as _json

    api_key = config["api_key"]
    enc_key = config.get("encryption_key")
    node_id = config["node_id"]
    if not enc_key:
        return 0

    # System info
    system = []
    try:
        disk = (
            subprocess.run(["df", "-h", "/"], capture_output=True, text=True, timeout=5)
            .stdout.strip()
            .split("\n")[-1]
            .split()
        )
        disk_pct = int(disk[4].replace("%", "")) if len(disk) > 4 else 0
        disk_color = (
            "green" if disk_pct < 80 else ("yellow" if disk_pct < 90 else "red")
        )
        system.append(["Disk /", f"{disk[2]} / {disk[1]} ({disk[4]})", disk_color])
    except Exception:
        system.append(["Disk /", "--", ""])
    # Check for additional data drives
    for extra_mount in ["/mnt/data-drive", "/data", "/mnt/data", "/home"]:
        try:
            ed = (
                subprocess.run(
                    ["df", "-h", extra_mount], capture_output=True, text=True, timeout=3
                )
                .stdout.strip()
                .split("\n")[-1]
                .split()
            )
            if len(ed) > 4 and ed[5] != "/":
                ep = int(ed[4].replace("%", ""))
                ec = "green" if ep < 80 else ("yellow" if ep < 90 else "red")
                system.append([f"Disk {ed[5]}", f"{ed[2]} / {ed[1]} ({ed[4]})", ec])
        except Exception:
            pass

    try:
        if sys.platform == "darwin":
            import re as _re

            vm = subprocess.run(
                ["vm_stat"], capture_output=True, text=True, timeout=5
            ).stdout
            pages = {
                m.group(1): int(m.group(2))
                for m in _re.finditer(r'"(.+?)"\s*:\s*(\d+)', vm)
            }
            page_size = 16384
            used = (
                pages.get("Pages active", 0) + pages.get("Pages wired down", 0)
            ) * page_size
            total_raw = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
            total = int(total_raw) if total_raw else 0
            system.append(["RAM", f"{used // (1024**3)}G / {total // (1024**3)}G", ""])
        else:
            mem = (
                subprocess.run(
                    ["free", "-h"], capture_output=True, text=True, timeout=5
                )
                .stdout.strip()
                .split("\n")[1]
                .split()
            )
            system.append(["RAM", f"{mem[2]} / {mem[1]}", ""])
    except Exception:
        system.append(["RAM", "--", ""])

    # Portable uptime: stdlib-only (no `uptime -p` — missing on macOS/BSD).
    try:
        boot_ts = None
        try:
            import psutil  # type: ignore

            boot_ts = float(psutil.boot_time())
        except Exception:
            if sys.platform.startswith("linux"):
                try:
                    with open("/proc/uptime") as _uf:
                        boot_ts = time.time() - float(_uf.read().split()[0])
                except Exception:
                    pass
            elif sys.platform == "darwin" or "bsd" in sys.platform:
                try:
                    import re as _re

                    _out = subprocess.run(
                        ["sysctl", "-n", "kern.boottime"],
                        capture_output=True,
                        text=True,
                        timeout=2,
                    ).stdout
                    _m = _re.search(r"sec\s*=\s*(\d+)", _out)
                    if _m:
                        boot_ts = float(_m.group(1))
                except Exception:
                    pass
        if boot_ts is not None:
            secs = max(0, int(time.time() - boot_ts))
            days, rem = divmod(secs, 86400)
            hours, rem = divmod(rem, 3600)
            minutes = rem // 60
            parts = []
            if days:
                parts.append(f"{days}d")
            if hours:
                parts.append(f"{hours}h")
            if minutes or not parts:
                parts.append(f"{minutes}m")
            system.append(["Uptime", " ".join(parts), ""])
        else:
            system.append(["Uptime", "--", ""])
    except Exception:
        system.append(["Uptime", "--", ""])

    # Gateway status
    try:
        gw = subprocess.run(
            ["pgrep", "-f", "openclaw"], capture_output=True, text=True, timeout=5
        )
        gw_running = gw.returncode == 0
        system.append(
            [
                "Gateway",
                "Running" if gw_running else "Stopped",
                "green" if gw_running else "red",
            ]
        )
    except Exception:
        system.append(["Gateway", "--", ""])

    # Infra
    uname = platform.uname()
    infra = {
        "machine": uname.node,
        "runtime": f"Node.js - {uname.system} {uname.release.split('-')[0]}",
        "storage": system[0][1] if system else "--",
        "python_version": platform.python_version(),
        "os_name": uname.system,
        "os_release": uname.release,
        "arch": uname.machine,
    }
    try:
        infra["node_version"] = subprocess.run(
            ["node", "--version"], capture_output=True, text=True, timeout=3
        ).stdout.strip()
    except Exception:
        pass
    try:
        infra["openclaw_version"] = subprocess.run(
            ["openclaw", "--version"], capture_output=True, text=True, timeout=3
        ).stdout.strip()
    except Exception:
        pass

    # Session info
    sessions_dir = paths.get("sessions_dir", "")
    session_count = 0
    model_name = ""
    main_tokens = 0
    subagents_list = []
    active_count = 0

    index_path = os.path.join(sessions_dir, "sessions.json") if sessions_dir else ""
    if index_path and os.path.isfile(index_path):
        try:
            with open(index_path) as f:
                index = _json.load(f)
            now_ms = time.time() * 1000
            from clawscope.config import hide_clawscope_session
            for key, meta in index.items():
                if not isinstance(meta, dict):
                    continue
                # Skip ClawScope's own helper sessions (clawscope-*) so they
                # don't inflate counts/tokens or surface as activity in cloud.
                if hide_clawscope_session(key.split(":")[-1]) or "clawscope-" in key:
                    continue
                session_count += 1
                if ":subagent:" in key:
                    age_ms = now_ms - meta.get("updatedAt", 0)
                    status = (
                        "active"
                        if age_ms < 120000
                        else ("idle" if age_ms < 3600000 else "stale")
                    )
                    if status == "active":
                        active_count += 1
                    subagents_list.append(
                        {
                            "label": meta.get("label", key.split(":")[-1][:12]),
                            "status": status,
                            "model": meta.get("model", ""),
                            "task": meta.get("task", "")[:100],
                            "tokens": meta.get("totalTokens", 0),
                            "sessionId": key.split(":")[-1],
                            "key": key,
                            # sessionFile basename lets the cloud map file-UUID → subagent-UUID
                            # for brain blobs that were synced before subagent_id was added.
                            "sessionFile": os.path.basename(
                                meta.get("sessionFile", "")
                            ),
                            "displayName": meta.get(
                                "label", meta.get("task", key.split(":")[-1][:12])
                            )[:80],
                            "updatedAt": meta.get("updatedAt", 0),
                            "runtimeMs": int(
                                now_ms
                                - meta.get("createdAt", meta.get("updatedAt", now_ms))
                            ),
                        }
                    )
                elif "subagent" not in key:
                    if not model_name:
                        model_name = meta.get("model", "")
                    main_tokens = max(main_tokens, meta.get("totalTokens", 0))
        except Exception as e:
            log.debug(f"Session index read error: {e}")

    # jsonl -> DuckDB -> snapshot. Write each sub-agent into the local store,
    # then read them BACK from DuckDB so the cloud snapshot and the OSS
    # /api/subagents fast path share ONE source (query_subagents). Previously
    # the snapshot shipped the filesystem-built list directly, bypassing
    # DuckDB — the data path is now jsonl -> duckdb -> redis -> cloud,
    # identical in OSS and cloud.
    try:
        from clawscope import local_store as _ls_sa

        _sa_store = _ls_sa.get_store()
        for _sa in subagents_list:
            _sid = _sa.get("sessionId") or _sa.get("key")
            if not _sid:
                continue
            _sa_store.ingest_subagent(
                {
                    "subagent_id": _sid,
                    "agent_type": "openclaw",
                    "task": _sa.get("task", ""),
                    "status": _sa.get("status", ""),
                    "token_count": _sa.get("tokens", 0),
                    "model": _sa.get("model", ""),
                    "label": _sa.get("label", ""),
                    "displayName": _sa.get("displayName", ""),
                    "session_file": _sa.get("sessionFile", ""),
                    "updated_at_ms": _sa.get("updatedAt", 0),
                    "runtime_ms": _sa.get("runtimeMs", 0),
                }
            )
    except Exception as _e:
        log.debug("local_store: subagent ingest failed: %s", _e)
    try:
        import routes.sessions as _sa_routes
        from clawscope import local_store as _ls_rb

        # Pass rows from the daemon's OWN store handle — the cross-process
        # _ls_call proxy is unreliable when called from inside the daemon.
        _duck_rows = _ls_rb.get_store().query_subagents(limit=500)
        _duck = _sa_routes._try_local_store_subagents(_rows=_duck_rows)
        if _duck and isinstance(_duck.get("subagents"), list):
            # Keep the filesystem list only if the DuckDB read came back empty
            # while the FS had rows (defensive — never blank a live workforce).
            if _duck["subagents"] or not subagents_list:
                subagents_list = _duck["subagents"]
                _dc = _duck.get("counts") or {}
                active_count = _dc.get("active", active_count)
    except Exception as _e:
        log.debug("subagents read-back from DuckDB failed: %s", _e)

    # Crons
    cron_enabled = 0
    cron_disabled = 0
    try:
        os.path.expanduser("~")
        cron_candidates = [
            os.path.join(_get_openclaw_dir(), "cron", "jobs.json"),
            os.path.join(_get_openclaw_dir(), "agents", "main", "cron", "jobs.json"),
            os.path.join(paths.get("workspace", ""), "..", "crons.json"),
        ]
        cron_path = next((p for p in cron_candidates if os.path.isfile(p)), None)
        if cron_path:
            cron_data = _json.load(open(cron_path))
            crons = (
                cron_data.get("jobs", cron_data)
                if isinstance(cron_data, dict)
                else cron_data
            )
            if isinstance(crons, list):
                for c in crons:
                    if c.get("enabled", True):
                        cron_enabled += 1
                    else:
                        cron_disabled += 1
    except Exception:
        pass

    # Memory files
    _mem_files = _build_memory_files(paths.get("workspace", ""))

    # Spending (#2142): derive from the same live source as `dailyUsage` so
    # both cost surfaces agree. Pre-fix this read from the daemon's
    # `state.json`, which is almost always stale (often {0, 0, 0} on fresh
    # nodes) — meanwhile `dailyUsage.monthCost` was correctly derived live
    # from DuckDB events × model pricing (#2058). The cloud Spending hero
    # card reads `snap.spending` and rendered $0 while the Cost tab showed
    # the real four-figure month — trust-destroying. Computing dailyUsage
    # once here and reusing it bounds the cost.
    _du = _build_daily_usage()
    spending = {
        "today": float(_du.get("todayCost") or state.get("spending", {}).get("today") or 0),
        "week":  float(_du.get("weekCost")  or state.get("spending", {}).get("week")  or 0),
        "month": float(_du.get("monthCost") or state.get("spending", {}).get("month") or 0),
    }

    # LLM Context Inspector parity (2026-05-23): expose the SAME fields
    # the OSS /api/overview now adds so the Context tab reads one value
    # on both sides instead of computing different numbers locally vs
    # cloud. Both built on the daemon's OWN store handle (no read-only
    # re-open → no writer-lock brick; see FLYWHEEL.md §1).
    current_context_tokens = 0
    context_window = 200000
    try:
        from clawscope import local_store as _ls_ctx
        _ctx_store = _ls_ctx.get_store()
        if _ctx_store is not None:
            _peek = _ctx_store.query_context_window_peek(
                scan_sessions=5, exclude_clawscope=True,
            ) or {}
            current_context_tokens = int(_peek.get("input_tokens") or 0)
            # Size the window from the peeked turn's model + observed size so
            # the gauge stays coherent (1M for [1m]/large-context sessions).
            context_window = int(_peek.get("context_window") or 0) or 200000
    except Exception as _e:
        log.debug("snapshot: query_context_window_peek failed: %s", _e)

    skill_header_tokens = 0
    try:
        from routes.skills import compute_skills_payload as _csp
        _sk = _csp() or {}
        skill_header_tokens = int(
            (_sk.get("summary") or {}).get("total_header_tokens") or 0
        )
    except Exception as _e:
        log.debug("snapshot: compute_skills_payload failed: %s", _e)

    # OpenClaw run ledger (tasks/runs.sqlite mirror) → bounded snapshot slice
    # for the cloud Scheduler lane monitor + sub-agent fan-out tree. We ship
    # the lane rollup (tiny) plus the most-recent runs only, and trim the
    # free-text fields to short prefixes so a long task description can't
    # bloat the shared snapshot (the #1895 / 0.12.278 bloat lesson).
    run_ledger_slice = {"lanes": [], "runs": []}
    try:
        from clawscope import local_store as _ls_rl
        _rl_store = _ls_rl.get_store()
        if _rl_store is not None:
            run_ledger_slice["lanes"] = _rl_store.query_run_ledger_lanes() or []
            _RL_KEEP = (
                "task_id", "runtime", "task_kind", "scope_kind", "agent_id",
                "run_id", "label", "status", "delivery_status",
                "terminal_outcome", "child_session_key", "parent_task_id",
                "requester_session_key", "created_at", "started_at",
                "ended_at", "last_event_at",
            )
            _runs = _rl_store.query_run_ledger(limit=120) or []
            run_ledger_slice["runs"] = [
                {
                    **{k: r.get(k) for k in _RL_KEEP},
                    # short prefixes only — never the full task/error body
                    "label": (str(r.get("label") or r.get("task") or "")[:80]),
                    "error": (str(r.get("error"))[:160] if r.get("error") else None),
                }
                for r in _runs
            ]
    except Exception as _e_rl:
        log.debug("snapshot: run_ledger slice failed: %s", _e_rl)

    # Effective sandbox + tool policy per agent (PRD P1-1 governance) →
    # bounded snapshot slice for the cloud Tool Policy tab. One small row per
    # agent (allow/deny lists are short tool-name arrays, capped here so a
    # pathological config can't bloat the shared snapshot).
    tool_policy_slice: list[dict] = []
    try:
        from clawscope import local_store as _ls_tp
        _tp_store = _ls_tp.get_store()
        if _tp_store is not None:
            for r in (_tp_store.query_tool_policy(limit=25) or []):
                allow = r.get("allow") if isinstance(r.get("allow"), list) else []
                deny = r.get("deny") if isinstance(r.get("deny"), list) else []
                tool_policy_slice.append({
                    "agent_id": r.get("agent_id"),
                    "sandbox_mode": r.get("sandbox_mode"),
                    "sandbox_scope": r.get("sandbox_scope"),
                    "workspace_access": r.get("workspace_access"),
                    "session_is_sandboxed": r.get("session_is_sandboxed"),
                    "allow": allow[:80],
                    "deny": deny[:80],
                    "allow_count": r.get("allow_count"),
                    "deny_count": r.get("deny_count"),
                    "elevated_enabled": r.get("elevated_enabled"),
                    "elevated_channel": r.get("elevated_channel"),
                    "elevated_allowed": r.get("elevated_allowed"),
                    "observed_at": r.get("observed_at"),
                })
    except Exception as _e_tp:
        log.debug("snapshot: tool_policy slice failed: %s", _e_tp)

    # Tool catalog (PRD P1-3): per-tool call count + p50/p95 latency + error
    # rate grouped by provenance, derived from the DuckDB events table
    # (tool_call → tool_result join). Bounded to the top tools by call count so
    # the slice stays tiny in the shared snapshot. Mirrors the OSS
    # ``/api/tool-catalog`` aggregation so the cloud tab shows the same rollup.
    tool_catalog_slice: dict = {"tools": [], "groups": {}}
    try:
        tool_catalog_slice = _build_tool_catalog_slice()
    except Exception as _e_tc:
        log.debug("snapshot: tool_catalog slice failed: %s", _e_tc)
    # Per-MCP-server cost & latency rollup (#2007): the same tool_call→tool_result
    # join as the tool catalog, re-aggregated by MCP server (the provider segment
    # of mcp__<server>__<tool>). Built on the daemon's OWN store handle (never a
    # read_only=True re-open — #1771) and bounded to the top servers so the slice
    # stays tiny in the shared snapshot. Reuses the OSS route's rollup so the
    # cloud MCP-servers card shows the identical numbers.
    mcp_servers_slice: dict = {"servers": [], "totals": {}}
    try:
        from clawscope import local_store as _ls_mcp
        _mcp_store = _ls_mcp.get_store()
        if _mcp_store is not None:
            _mcp_rows = _mcp_store.query_events(limit=5000) or []
            _mcp_builtin: set = set()
            try:
                for _r in (_mcp_store.query_tool_policy(limit=25) or []):
                    _allow = _r.get("allow")
                    if isinstance(_allow, list):
                        for _n in _allow:
                            if _n:
                                _mcp_builtin.add(str(_n).replace("mcp__openclaw__", ""))
            except Exception:
                pass
            from routes.tool_catalog import _mcp_servers_rollup as _mcp_roll
            mcp_servers_slice = _mcp_roll(_mcp_rows, builtin=_mcp_builtin)
            # Bound to the 12 busiest servers; trim each server's top_tools to 5.
            mcp_servers_slice["servers"] = mcp_servers_slice.get("servers", [])[:12]
    except Exception as _e_mcp:
        log.debug("snapshot: mcp_servers slice failed: %s", _e_mcp)
    # Context-window economics (PRD P1-2) → bounded snapshot slice for the
    # cloud Context Economics tab. Ships the compaction log (trigger + before/
    # after + reclaimed) and the overflow-session flags, plus a small summary,
    # but caps rows and truncates the free-text compaction summary so a long
    # transcript summary can't bloat the shared snapshot (#1895 / 0.12.278
    # bloat lesson). The full per-turn utilization series is intentionally
    # NOT shipped — it can be hundreds of points per session; the cloud can
    # re-derive a coarse view from the summary + compactions, and the OSS tab
    # reads the live series directly.
    context_economics_slice: dict = {
        "compactions": [], "overflow_sessions": [], "summary": {}, "utilization": [],
    }
    try:
        from clawscope import local_store as _ls_ce
        _ce_store = _ls_ce.get_store()
        if _ce_store is not None:
            _ce = _ce_store.query_context_economics(
                util_limit=400, compaction_limit=80,
            ) or {}
            _ce_comps = _ce.get("compactions") or []
            context_economics_slice["compactions"] = [
                {
                    "session_id":    c.get("session_id"),
                    "ts":            c.get("ts"),
                    "trigger":       c.get("trigger"),
                    "tokens_before": c.get("tokens_before"),
                    "tokens_after":  c.get("tokens_after"),
                    "reclaimed":     c.get("reclaimed"),
                    "from_hook":     c.get("from_hook"),
                    # short prefix only — never the full compaction summary
                    "summary":       (str(c.get("summary") or "")[:280]),
                }
                for c in _ce_comps[:80]
            ]
            context_economics_slice["overflow_sessions"] = (
                _ce.get("overflow_sessions") or []
            )[:50]
            _ce_util = _ce.get("utilization") or []
            _peak = max((float(u.get("pct") or 0) for u in _ce_util), default=0.0)
            _overflow_n = sum(
                1 for c in _ce_comps if c.get("trigger") == "overflow"
            )
            context_economics_slice["summary"] = {
                "compaction_count":   len(_ce_comps),
                "overflow_count":     _overflow_n,
                "proactive_count":    len(_ce_comps) - _overflow_n,
                "total_reclaimed":    sum(int(c.get("reclaimed") or 0) for c in _ce_comps),
                "peak_pct":           round(_peak, 2),
                "overflow_sessions":  len(_ce.get("overflow_sessions") or []),
                "utilization_points": len(_ce_util),
            }
            # Trial-bug fix: ship the utilization time-series so the cloud
            # context-window gauge has readings (it was computing _ce_util but
            # never storing it -> "No readings" on the hosted dashboard).
            context_economics_slice["utilization"] = _ce_util
            # Per-runtime context-economics for the runtime filter (founder
            # 2026-06-03: opencode/codex showed Claude Code's compactions). The
            # cloud interceptor picks byRuntime[<rt>]; empty for a runtime that
            # never compacted.
            context_economics_slice["byRuntime"] = _context_econ_by_runtime(
                context_economics_slice["compactions"],
                context_economics_slice["overflow_sessions"],
                context_economics_slice["summary"],
                utilization=_ce_util,
            )
    except Exception as _e_ce:
        log.debug("snapshot: context_economics slice failed: %s", _e_ce)

    # Eval (LLM-judge) scores, so the hosted dashboard's Eval card populates from
    # the encrypted snapshot (cloud stays blind; E2E preserved). Built on the
    # daemon's own store handle. Best-effort; empty until evals run (needs a
    # judge key), which the card then reads as "scoring paused".
    evals_slice = {"summary": {}, "recent": []}
    try:
        from clawscope import local_store as _ls_ev
        _ev_store = _ls_ev.get_store()
        evals_slice["summary"] = _ev_store.query_eval_summary(window_hours=24) or {}
        evals_slice["recent"] = _ev_store.query_recent_evals(limit=10) or []
    except Exception as _e_ev:
        log.debug("snapshot: evals slice failed: %s", _e_ev)

    # Per-runtime breakdowns so the Overview cards (outcome tile + activity
    # strip) re-scope with the runtime switcher on the hosted dashboard. Keyed
    # by the runtimes that actually have data (runtimeSummary keys), so cost is
    # bounded. The cloud cm-cloud-outcomes / cm-cloud-activity interceptors read
    # ?runtime= and serve byRuntime[rt], falling back to the node-wide slice.
    _runtime_summary = _build_runtime_summary()
    _outcomes_by_rt: dict = {}
    _activity_by_rt: dict = {}
    try:
        _rt_keys = list(_runtime_summary.keys()) if isinstance(_runtime_summary, dict) else []
        for _rtk in _rt_keys:
            try:
                _o = _outcomes_slice_for_snapshot(runtime=_rtk)
                if _o:
                    _outcomes_by_rt[_rtk] = _o
                _a = _collect_activity_counters_today(runtime=_rtk)
                if _a:
                    _activity_by_rt[_rtk] = _a
            except Exception:
                continue
    except Exception as _e_rtb:
        log.debug("snapshot: per-runtime breakdown failed: %s", _e_rtb)

    # Agent Inventory roster (single-pane control-tower view). Built ENTIRELY
    # from rollups already computed above (runtime_summary / outcomes / activity
    # / tool-catalog groups / eval summary / detectedRuntimes) plus ONE cheap
    # ``query_agent_meta`` read for the owner labels — NO new request-path full
    # scan (FLYWHEEL 1e CPU budget). ``query_agent_meta`` is called standalone
    # (NOT inside any lock — _fetch self-locks, memory
    # feedback_local_store_fetch_takes_writelock).
    # Agent Inventory roster (single-pane control-tower view). Local-only
    # build: no family runtimes to detect (OpenClaw only).
    _detected_runtimes = []
    _agent_meta = {}
    _inv_node_id = ""
    try:
        from clawscope import local_store as _ls_am
        _am_store = _ls_am.get_store()
        if _am_store is not None:
            _agent_meta = _am_store.query_agent_meta() or {}
            try:
                _inv_node_id = _am_store._node_id()
            except Exception:
                _inv_node_id = ""
    except Exception as _e_am:
        log.debug("snapshot: agent_meta read failed: %s", _e_am)
    _inv_node_wide, _inv_by_rt = _build_agent_inventory(
        _runtime_summary,
        _outcomes_by_rt,
        _activity_by_rt,
        (tool_catalog_slice or {}).get("groups", {}),
        (evals_slice or {}).get("summary", {}),
        _detected_runtimes,
        _agent_meta,
        _inv_node_id,
    )

    # Efficiency grade + measured savings, computed ONCE per cycle on the
    # daemon's OWN store handle (never a read_only re-open — FLYWHEEL §1) and
    # shared by BOTH the top-level `efficiency` snapshot slice (hosted Cost
    # tab) and `deviceSummary.efficiency` (the desk-device glance sub-line).
    # Best-effort: None on any failure, both consumers omit honestly.
    _eff_slice = None
    try:
        from clawscope import local_store as _ls_eff
        from clawscope.efficiency import build_efficiency_slice as _build_eff
        _eff_store = _ls_eff.get_store()
        if _eff_store is not None:
            _eff_slice = _build_eff(
                _eff_store.query_efficiency_rollup(days=30) or [], days=30
            )
    except Exception as _e_eff:
        log.debug("snapshot: efficiency slice failed: %s", _e_eff)

    # Per-session loops slice (Command River Phase-2). Built on the daemon's
    # OWN store handle (never a read_only re-open — FLYWHEEL §1) from the
    # loop_signals rows the detector/stuck pass already wrote (no recompute).
    # Carries the canonical session_id so the cloud can bind a whirlpool +
    # Kill/Pause alarm to the exact looping lane. Self-clearing (30-min
    # window). Empty list == honestly nothing looping right now.
    _loops_slice: list = []
    try:
        from clawscope import local_store as _ls_loops
        _loops_store = _ls_loops.get_store()
        if _loops_store is not None:
            _loops_slice = _build_loops_slice(_loops_store)
    except Exception as _e_loops:
        log.debug("snapshot: loops slice failed: %s", _e_loops)

    from clawscope.providers_pricing import provider_for_model as _pfm
    payload = {
        "system": system,
        "infra": infra,
        "model": model_name or "unknown",
        "provider": _pfm(model_name or ""),
        "sessionCount": session_count,
        "mainTokens": main_tokens,
        "currentContextTokens": current_context_tokens,
        "skillHeaderTokens": skill_header_tokens,
        "contextWindow": context_window,
        "cronCount": cron_enabled + cron_disabled,
        "cronEnabled": cron_enabled,
        "cronDisabled": cron_disabled,
        "memoryCount": len(_mem_files),
        "memorySize": sum(f.get("size", 0) for f in _mem_files),
        "memoryFiles": _mem_files,
        "subagents": subagents_list,
        # Command River Phase-2: per-session loop/stuck incidents, each
        # carrying the canonical session_id so the cloud binds a red whirlpool
        # + Kill/Pause alarm to the EXACT looping lane (the deviceSummary.alert
        # path strips the id). Self-clearing 30-min window; empty == nothing
        # looping. Sourced from the detector pass's loop_signals (no recompute).
        "loops": _loops_slice,
        "subagentCounts": {
            "active": active_count,
            "idle": len([s for s in subagents_list if s["status"] == "idle"]),
            "stale": len([s for s in subagents_list if s["status"] == "stale"]),
            "total": len(subagents_list),
        },
        "totalActive": active_count,
        "runLedger": run_ledger_slice,
        "toolPolicy": tool_policy_slice,
        "toolCatalog": tool_catalog_slice,
        "mcpServers": mcp_servers_slice,
        "contextEconomics": context_economics_slice,
        "autonomy": _build_autonomy_snapshot(),
        "flowRuns": _build_flow_runs_snapshot(),
        "flowLanes": _build_flow_lanes_snapshot(),
        "evals": evals_slice,
        "activityToday": _collect_activity_counters_today() or {},
        "activityTodayByRuntime": _activity_by_rt,
        "outcomes": _outcomes_slice_for_snapshot(),
        "outcomesByRuntime": _outcomes_by_rt,
        # Agent Inventory roster: node-wide roster (one row per runtime) + a
        # per-runtime slice the cloud cm-cloud-inventory interceptor returns for
        # ?runtime=<rt> (only that runtime's row — the no-leak contract).
        "agentInventory": _inv_node_wide,
        "agentInventoryByRuntime": _inv_by_rt,
        "spending": spending,
        # Compact all-runtime slice a WiFi hardware companion decrypts + renders
        # (the device GETs the snapshot, decrypts with the user's key, reads
        # this). Cloud stays blind; E2E preserved.
        "deviceSummary": _build_device_summary(spending, _du,
                                               efficiency=_eff_slice),
        "cronJobs": _build_cron_jobs(paths),
        "cronHealthSummary": _build_cron_health_summary_snapshot(),
        "harness": _build_harness_snapshot(),
        "usage": _build_usage_snapshot(),
        "approvalsAudit": _build_approvals_audit_snapshot(),
        # Security tab: tamper-evident hash-chain verify + Enterprise audit
        # feed. Both are local-only data (DuckDB chain / SQLite audit.db) so
        # they ride the snapshot for cloud parity; a follow-up cm-cloud
        # interceptor serves /api/security/integrity + /api/security/audit
        # from these slices.
        "securityIntegrity": _build_security_integrity_snapshot(),
        "auditLog": _build_audit_log_snapshot(),
        "channels": _build_channel_data(config),
        "toolStats": _build_tool_stats(),
        "externalCalls": _build_external_calls(),
        "brainData": _build_brain_data(),
        "gateway": {},
        "runtimeInfo": _build_runtime_info(),
        # OpenClaw-family runtimes (PicoClaw, NanoClaw) detected on this host,
        # tiny by design ({name, displayName, sessionCount, workspace}) so the
        # cloud can show a runtime chip without bloating the snapshot.
        "detectedRuntimes": _detected_runtimes,
        "machineInfo": _build_machine_info(),
        # Security posture (a scan of the user's machine) rides the ENCRYPTED
        # snapshot, never the plaintext heartbeat — the cloud stores only this
        # opaque blob and the Security tab decrypts it client-side.
        "securityPosture": _collect_security_posture(),
        "channelList": _build_channel_list(config),
        "ollamaInfo": _detect_ollama_for_heartbeat(),
        "firstRun": _build_first_run(),
        "diagnostics": _build_diagnostics(paths.get("workspace")),
        "modelAttribution": _build_model_attribution(),
        "runtimeSummary": _runtime_summary,
        "transcripts": _build_transcripts(
            extra_sids=[
                s["sessionId"]
                for s in subagents_list
                if s.get("status") in ("active", "idle") and s.get("sessionId")
            ]
        ),
        "dailyUsage": _du,  # #2142: computed once above, shared with `spending`
        "reliability": _build_reliability(),
        "memoryAccess": _build_memory_access(),
        "traces": _build_traces(),
        "turnAnatomy": _build_turn_anatomy(),
        "skills": _build_skills(),
        # Connector liveness (incident: a channel went deaf ~37h, no alarm).
        # Lets the cloud dashboard flag a 'down' inbound channel just like the
        # local dashboard's /api/system-health does.
        "connectorLiveness": _build_connector_liveness(config),
        # Per-session waste flags (#2196 item #3): runaway / cold-cache /
        # unscoped-result / bloated-context. Sessions without flags are
        # omitted so this slice stays tiny — empty == clean.
        "wasteFlags": _build_waste_flags(),
        # Per-runtime sparkline of recent runs (#2196 item #4). Each dot is
        # a session summary; severity = red (real error, post #2202 benign
        # filter), yellow (waste flag, #2215), green (clean).
        "healthTimeline": _build_health_timeline(),
        # Per-event resolved-error markers (#2196 item #5). UIs render the
        # corresponding rows in a muted state and may exclude them from
        # error counts. Map keyed by event_id; empty == nothing resolved.
        "resolvedErrors": _build_resolved_errors(),
    }

    # Efficiency grade + measured savings (node-wide + byRuntime), so the
    # hosted dashboard can serve /api/efficiency from the encrypted snapshot.
    # Computed ONCE per cycle (above, before the payload dict) and shared with
    # the deviceSummary builder — the CPU budget forbids running the rollup
    # aggregate twice per push. Best-effort: omitted on failure (cloud falls
    # back to its honest empty state).
    if _eff_slice is not None:
        payload["efficiency"] = _eff_slice

    # ── Container enrichment (local-only: no NemoClaw) ────────────────────
    if _is_running_in_container():
        payload["sandbox"] = {
            "sandbox.name": "",
            "sandbox.status": "running",
            "sandbox.type": "docker",
            "security.sandbox_enabled": True,
            "security.network_policy": False,
        }

    # Propagate container_id + runtime tag from path detection
    docker_meta = _detect_docker_openclaw()
    if docker_meta.get("container_id") or docker_meta.get("runtime"):
        payload.setdefault("sandbox", {})
        if docker_meta.get("container_id"):
            payload["sandbox"]["container_id"] = docker_meta["container_id"]
        if docker_meta.get("runtime"):
            payload["sandbox"]["runtime"] = docker_meta["runtime"]

    log.info(
        f"System snapshot: {len(subagents_list)} subagents ({active_count} active)"
    )

    # Local-store write-through (epic #964 / DuckDB MOAT). The dashboard
    # reads system + subagent state from these tables — without this
    # write, /api/local/system-snapshot + /api/local/subagents return
    # empty even though the cloud has the data. Failures non-fatal:
    # cloud sync still proceeds.
    try:
        from clawscope import local_store as _ls
        _store = _ls.get_store()
        ts_iso = datetime.now(timezone.utc).isoformat()

        # One snapshot row per "kind" so the dashboard can query just the
        # part it needs (cpu / mem / disk / system) without loading the
        # full payload every time.
        _store.ingest_system_snapshot({
            "node_id":    node_id,
            "ts":         ts_iso,
            "kind":       "system",
            "rows":       payload.get("system", []),
            "infra":      payload.get("infra", {}),
            "session_count":     payload.get("sessionCount", 0),
            "model":             payload.get("model", ""),
            "main_tokens":       payload.get("mainTokens", 0),
            "subagent_count":    len(subagents_list),
            "active_subagents":  active_count,
        })

        # Sub-agent ingest moved EARLIER (right after the session-index read)
        # so the snapshot reads sub-agents back from DuckDB. Re-ingesting here
        # would corrupt the rows — subagents_list now carries the DuckDB shape
        # (displayName/totalTokens), not the filesystem shape (label/tokens).
    except Exception as _e:
        log.debug("local_store: snapshot/subagent write-through failed: %s", _e)

    # Split encryption from POST so the two failure modes have distinct
    # diagnostics + dispositions (sibling of #1601 / PR #1624).
    #   - Encryption failure → park in sync_dlq (corrupt/rotated key, payload
    #     containing non-JSON-serialisable bytes, missing cryptography wheel).
    #     The next sync tick's _dlq_replay picks it up automatically — the
    #     drainer is kind-agnostic and uses each row's stored endpoint.
    #   - POST failure → existing log.warning + drop. Lower severity than the
    #     session-batch path because the snapshot is re-emitted every cycle
    #     (no cumulative loss); cloud catches up on the next heartbeat.
    blob: str | None = None
    try:
        blob = encrypt_payload(payload, enc_key)
    except Exception as _enc_e:
        try:
            _dlq_enqueue_encryption_failure(
                kind="system_snapshot",
                endpoint="/ingest/system-snapshot",
                payload=payload,
                node_id=node_id,
                error=str(_enc_e),
            )
        except Exception as _dlq_e:
            log.exception(
                "E2E encryption AND DLQ persist both failed for "
                "system_snapshot (snapshot dropped from cloud; next cycle "
                "will re-emit): enc=%s dlq=%s",
                _enc_e, _dlq_e,
            )
        else:
            log.error(
                "E2E encryption failed for system_snapshot — parked in "
                "sync_dlq for replay (key rotation? corrupt key?): %s",
                _enc_e,
            )
        return 0
    try:
        _post(
            "/ingest/system-snapshot",
            {"node_id": node_id, "encrypted": True, "blob": blob},
            api_key,
        )
        return 1
    except Exception as e:
        log.warning(f"System snapshot sync error: {e}")
        return 0


# ── Real-time log streaming ────────────────────────────────────────────────────


def start_log_streamer(config: dict, paths: dict) -> threading.Thread:
    """Start a background thread that tails the local log file and POSTs lines to cloud in real-time."""


def start_log_streamer(config: dict, paths: dict) -> threading.Thread:
    """Start a background thread that tails the local log file and POSTs lines to cloud in real-time."""
    api_key = config["api_key"]
    node_id = config["node_id"]
    log_dir = paths.get("log_dir", "")

    def _find_latest_log():
        if not log_dir or not os.path.isdir(log_dir):
            return None
        today = datetime.now().strftime("%Y-%m-%d")
        candidates = sorted(
            glob.glob(os.path.join(log_dir, f"*{today}*")), reverse=True
        )
        if candidates:
            return candidates[0]
        # Fallback: most recent log file
        all_logs = sorted(
            glob.glob(os.path.join(log_dir, "*.log")),
            key=os.path.getmtime,
            reverse=True,
        )
        return all_logs[0] if all_logs else None

    def _stream_worker():
        log.info(f"Log streamer started — watching {log_dir}")
        current_file = None
        proc = None
        batch = []
        last_push = time.time()

        while True:
            try:
                # Find/rotate to latest log file
                latest = _find_latest_log()
                if latest != current_file:
                    if proc:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    current_file = latest
                    if not current_file:
                        time.sleep(5)
                        continue
                    proc = subprocess.Popen(
                        ["tail", "-f", "-n", "0", current_file],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    log.info(f"Tailing {current_file}")

                if not proc or not proc.stdout:
                    time.sleep(2)
                    continue

                # Non-blocking read with select
                import select

                ready, _, _ = select.select([proc.stdout], [], [], STREAM_INTERVAL)
                if ready:
                    line = proc.stdout.readline()
                    if line:
                        batch.append(line.rstrip())

                # Push batch every STREAM_INTERVAL seconds
                now = time.time()
                if batch and (now - last_push >= STREAM_INTERVAL or len(batch) >= 50):
                    try:
                        _post(
                            "/ingest/stream",
                            {"node_id": node_id, "lines": batch},
                            api_key,
                        )
                    except Exception as e:
                        log.debug(f"Stream push error: {e}")
                    batch = []
                    last_push = now

            except Exception as e:
                log.debug(f"Stream worker error: {e}")
                time.sleep(5)
                if proc:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    proc = None
                    current_file = None

    t = threading.Thread(target=_stream_worker, daemon=True, name="log-streamer")
    t.start()
    return t


def start_event_streamer(config: dict, state: dict, paths: dict) -> threading.Thread:
    """Real-time session event streamer — watches JSONL files for changes
    and pushes new events immediately (like Dropbox file sync).

    Only makes API calls when new data appears. Tracks file sizes locally
    to detect changes without polling the server.
    """
    api_key = config["api_key"]
    enc_key = config.get("encryption_key")
    node_id = config["node_id"]
    sessions_dir = paths["sessions_dir"]

    # Track file sizes to detect changes
    _file_sizes: dict[str, int] = {}
    _file_offsets: dict[str, int] = {}  # line offsets per file

    def _scan_and_push():
        """Check all JSONL files for new content. Push immediately if found."""
        if not os.path.isdir(sessions_dir):
            return 0
        total_pushed = 0
        jsonl_files = _list_session_jsonls(sessions_dir)
        # Only check recently modified files (last 2 hours) to avoid scanning stale ones
        cutoff = time.time() - 7200
        active = [f for f in jsonl_files if os.path.getmtime(f) > cutoff]

        # Build subagent map (reuse sync_sessions logic)
        file_to_subagent: dict[str, str] = {}
        idx_path = os.path.join(sessions_dir, "sessions.json")
        if os.path.isfile(idx_path):
            try:
                with open(idx_path) as _fi:
                    _idx = json.load(_fi)
                for _k, _meta in _idx.items():
                    if ":subagent:" in _k and isinstance(_meta, dict):
                        _sf = _meta.get("sessionFile", "")
                        if _sf:
                            file_to_subagent[os.path.basename(_sf)] = _k.split(":")[-1]
            except Exception:
                pass

        for fpath in active:
            fname = os.path.basename(fpath)
            try:
                cur_size = os.path.getsize(fpath)
            except OSError:
                continue
            prev_size = _file_sizes.get(fname, 0)
            if cur_size <= prev_size:
                # No change — skip (no API call)
                _file_sizes[fname] = cur_size
                continue

            # File grew — read only the new lines
            _file_sizes[fname] = cur_size
            offset = _file_offsets.get(fname, state.get("last_event_ids", {}).get(fname, 0))
            batch: list[dict] = []
            new_offset = offset
            try:
                with open(fpath, "r", errors="replace") as f:
                    for i, raw in enumerate(f):
                        if i < offset:
                            continue
                        raw = raw.strip()
                        new_offset = i + 1
                        if not raw:
                            continue
                        try:
                            batch.append(json.loads(raw))
                        except Exception:
                            continue
            except Exception as e:
                log.debug(f"Event streamer read error ({fname}): {e}")
                continue

            if batch:
                cloud_fname = _canonical_session_file(fname)
                subagent_id = file_to_subagent.get(cloud_fname) or file_to_subagent.get(fname)
                try:
                    _flush_session_batch(batch, cloud_fname, api_key, enc_key, node_id, subagent_id)
                    total_pushed += len(batch)
                    _file_offsets[fname] = new_offset
                    # Update shared state so main loop doesn't re-push
                    state.setdefault("last_event_ids", {})[fname] = new_offset
                except Exception as e:
                    log.debug(f"Event streamer push error ({fname}): {e}")
            else:
                _file_offsets[fname] = new_offset

        return total_pushed

    def _streamer_loop():
        log.info(f"Event streamer started — watching {sessions_dir}")
        # Initialize sizes so we don't re-push old data
        if os.path.isdir(sessions_dir):
            for f in _list_session_jsonls(sessions_dir):
                fname = os.path.basename(f)
                _file_sizes[fname] = os.path.getsize(f)
                _file_offsets[fname] = state.get("last_event_ids", {}).get(fname, 0)

        while True:
            try:
                pushed = _scan_and_push()
                if pushed:
                    log.debug(f"Event streamer pushed {pushed} events")
                    # Save state after each push so main loop stays in sync
                    save_state(state)
            except Exception as e:
                log.debug(f"Event streamer error: {e}")
            # Fast check — only sleeps 1s between scans (stat() is cheap)
            time.sleep(1)

    t = threading.Thread(target=_streamer_loop, daemon=True, name="event-streamer")
    t.start()
    return t




def run_daemon() -> None:
    if not _acquire_pid_lock():
        print(
            "[clawscope-sync] Another instance is already running. Exiting.", flush=True
        )
        sys.exit(0)
    import atexit

    atexit.register(_release_pid_lock)
    # Issue #1593 — wire SIGTERM/SIGINT/atexit to drain the LocalStore ring
    # before exit. Without this, `launchctl bootout`, `systemctl stop`,
    # `kill <pid>`, and Ctrl+C all drop any events buffered in the 2s
    # flusher window. Register AFTER the PID-lock atexit so the LIFO
    # ordering drains events first, then releases the lock — that way a
    # racing supervisor restart sees the lock held until the flush is
    # done, instead of starting a second daemon mid-drain.
    _install_shutdown_handlers()

    config = load_config()
    # If node_id looks like email prefix (contains + or @), use hostname instead
    nid = config.get("node_id", "")
    if not nid:
        import socket

        config["node_id"] = socket.gethostname() or platform.node() or "unknown"
        save_config(config)
        log.info(f"Auto-set node_id:  → {config['node_id']!r}")
    paths = detect_paths()
    log.info(
        f"Starting sync daemon — node={config['node_id']} "
        f"(local-only: ingesting into local DuckDB)"
    )

    # ── Install daemon-error → DuckDB tee (PRD #1133 layer 4, daemon side) ──
    # Must happen AFTER the start-banner so we don't tee that line as an
    # event. Failure here is non-fatal — the read side keeps its sync.log
    # fallback.
    try:
        install_daemon_error_event_handler()
    except Exception as _e:
        log.warning("daemon-error event handler: failed to install: %s", _e)

    # ── Eagerly take the DuckDB writer lock BEFORE any read-only opener ──
    # DuckDB enforces a PROCESS-level lock on the file. Two failure modes
    # this warm-up addresses:
    #
    # 1. INTRA-process (the original bug): once a RO handle exists in THIS
    #    process, no RW handle can be opened (the singleton in
    #    ``local_store.get_store`` raises "cannot open writer — read-only
    #    handle already exists in this process"). Several startup paths
    #    request a RO store (heartbeat agent-install detection, cache push
    #    builders), and the main loop later tries to flush via the writer.
    #    Opening the writer FIRST means ``get_store(read_only=True)`` callers
    #    in this process transparently share the writer connection (see
    #    ``local_store.get_store`` lines 960-963) and no path is blocked.
    #
    # 2. INTER-process: a stray dashboard / second daemon / orphaned worktree
    #    can still own the writer lock. DuckDB then raises ``IO Error: Could
    #    not set lock on file ... Conflicting lock is held in <path> (PID
    #    <pid>) ...``. We surface that as an ERROR (not WARNING) with
    #    triage breadcrumbs because EVERY downstream writer call will fail
    #    until the offender exits, and the cascade of generic warnings
    #    elsewhere ("channel sync error", "telegram-gw-log unavailable",
    #    "pre-checkpoint flush failed") doesn't name the offending PID.
    try:
        from clawscope import local_store as _ls_warmup
        _ls_warmup.get_store(read_only=False)
        log.info("local_store writer warm-up: owned (intra-process RO upgrades will share this handle)")
    except Exception as _ws_e:
        _msg = str(_ws_e)
        if "Conflicting lock" in _msg or "Could not set lock" in _msg:
            log.error(
                "local_store writer warm-up: ANOTHER PROCESS HOLDS THE "
                "DUCKDB WRITER LOCK. ALL writes will fail until it exits. "
                "Check the offending PID in: %s",
                _msg,
            )
        else:
            log.warning("local_store writer warm-up failed (continuing): %s", _ws_e)

    # ── Local query HTTP server (cross-process DuckDB read fix) ────────
    # Daemon owns the DuckDB writer lock; the dashboard process can't
    # open the same file (DuckDB exclusive lock blocks RO too). We host
    # the same routes/local_query.py shapes on a localhost port; the
    # dashboard's /api/local/* proxies through. Discovery+auth via
    # ~/.clawscope/local_query.json. Failure here is non-fatal — the
    # dashboard falls back to direct DuckDB access (works in
    # single-process mode).
    #
    try:
        from clawscope import local_server as _local_server
        _ls_port = _local_server.start()
        if _ls_port:
            log.info("local query server: listening on 127.0.0.1:%d", _ls_port)
    except Exception as _e:
        log.warning("local query server: failed to start: %s", _e)

    # ── Startup sync: recent-first so Brain feed shows current activity ──

    # ── Live gateway WS tap (capture in-memory channel messages) ────────
    # OpenClaw stores Telegram + sibling-channel chats entirely in
    # memory; gateway.log only carries outbound ACKs (no body), and no
    # JSONL is written for inbound. Without this tap, ClawScope can
    # NEVER show real Telegram conversations on the Brain tab.
    # Default-ON; opt out via CLAWSCOPE_ENABLE_WS_TAP=0.
    try:
        from clawscope import gateway_tap as _gw_tap
        _gw_tap.start(config)
    except Exception as _e:
        log.warning("gateway WS tap: failed to start: %s", _e)

    state = load_state()

    # Always sync recent events first (last hour) — makes the dashboard
    # immediately useful even when there's a large backlog of old events.
    log.info("Syncing recent activity (last 60 min) first...")
    # Snapshot BOOTSTRAP.md immediately at startup — it may self-delete before
    # the first poll cycle on a fast-init OpenClaw. Idempotent; no-op when
    # the file isn't present (issue #690).
    try:
        if capture_bootstrap_if_present(config, paths):
            log.info("  Bootstrap: archived first-contact snapshot")
    except Exception as e:
        log.warning(f"  Bootstrap capture error: {e}")
    try:
        mem = sync_memory(config, state, paths)
        if mem:
            log.info(f"  Memory: {mem} files synced")
    except Exception as e:
        log.warning(f"  Memory sync error: {e}")
    try:
        recent_ev = sync_sessions_recent(config, state, paths, minutes=60)
        save_state(state)
        log.info(f"  Recent sessions: {recent_ev} events synced")
    except Exception as e:
        log.warning(f"  Recent session sync error: {e}")
    try:
        sm = sync_session_metadata(config, state)
        if sm:
            log.info(f"  Session metadata: {sm} rows synced")
    except Exception as e:
        log.warning(f"  Session metadata error: {e}")
    try:
        cr = sync_crons(config, state, paths)
        if cr:
            log.info(f"  Crons: {cr} synced")
    except Exception as e:
        log.warning(f"  Cron sync error: {e}")
    # Issue #605 DuckDB follow-up: ingest cron-run JSONL files so the
    # ``/api/crons/<jobId>/runs`` endpoint can read from DuckDB instead of
    # re-parsing JSONL on every request.
    try:
        crr = sync_cron_runs(config, state, paths)
        if crr:
            log.info(f"  Cron runs: {crr} rows ingested")
    except Exception as e:
        log.warning(f"  Cron-run ingest error: {e}")
    # OpenClaw 2026.5.x run ledger (tasks/runs.sqlite) → DuckDB run_ledger.
    # Feeds the Scheduler lane monitor + sub-agent fan-out tree.
    try:
        rl = sync_run_ledger(config, state, paths)
        if rl:
            log.info(f"  Run ledger: {rl} rows ingested")
    except Exception as e:
        log.warning(f"  Run-ledger ingest error: {e}")
    # Effective sandbox + tool policy per agent (PRD P1-1 governance) →
    # DuckDB tool_policy. Feeds the Tool Policy tab. Near-static config;
    # re-synced on a slow cadence in the steady-state loop below.
    try:
        tp = sync_tool_policy(config, state, paths)
        if tp:
            log.info(f"  Tool policy: {tp} agent rows ingested")
    except Exception as e:
        log.warning(f"  Tool-policy ingest error: {e}")
    # Sync today's log lines immediately so Brain tab shows the most recent
    # activity right away — older log history is backfilled later
    try:
        lg = sync_logs(config, state, paths)
        if lg:
            log.info(f"  Recent logs: {lg} lines synced")
    except Exception as e:
        log.warning(f"  Recent log sync error: {e}")
    try:
        vl = sync_voice_log_events(config, state, paths)
        if vl:
            log.info(f"  Voice/realtime events: {vl} rows ingested")
    except Exception as e:
        log.warning(f"  Voice-event ingest error: {e}")
    try:
        ie = sync_intercepted_events(config, state, paths)
        if ie:
            log.info(f"  External API calls: {ie} rows ingested")
    except Exception as e:
        log.warning(f"  Intercepted-events sync error: {e}")

    state["last_sync"] = datetime.now(timezone.utc).isoformat()
    # Force a sync local-store flush before persisting the startup cursor.
    # Same rationale as the per-tick checkpoint inside the main loop: never
    # commit an offset to disk while the events it represents are still in
    # volatile ring memory. INSERT OR IGNORE makes any replay a no-op.
    try:
        from clawscope import local_store as _ls
        _ls.get_store().flush()
    except Exception as _flush_e:
        log.warning(
            "startup pre-checkpoint local-store flush failed (continuing): %s",
            _flush_e,
        )
    save_state(state)
    _record_sync_progress("complete", 0, 0, status="complete")
    log.info("Recent sync complete — Brain feed should show current activity")

    # Validate stored log offsets on startup — prevents silent gaps
    # after log rotation, file truncation, or daemon restarts
    _validate_log_offsets(state, paths)
    save_state(state)

    # Start real-time streamers in background
    start_log_streamer(config, paths)
    start_event_streamer(config, state, paths)

    # Backfill older sessions in a background thread so the main loop
    # (and Brain tab) shows current activity immediately. The backfill
    # thread waits for the first main-loop cycle to complete before
    # sending historical data — recent events always reach the cloud first.
    first_run = not state.get("initial_backfill_done")
    _backfill_done = threading.Event()
    if first_run:

        def _backfill_worker():
            # Give the main loop one full cycle (≈15s) to post recent events
            time.sleep(20)
            log.info("Background backfill starting — syncing older sessions...")
            try:
                bf_state = load_state()
                ev = sync_sessions(config, bf_state, paths)
                bf_state["initial_backfill_done"] = True
                bf_state["last_sync"] = datetime.now(timezone.utc).isoformat()
                save_state(bf_state)
                log.info(f"Background backfill: {ev} older events synced")
            except Exception as e:
                log.warning(f"Background backfill error: {e}")
            try:
                bf_state = load_state()
                lg = sync_logs(config, bf_state, paths)
                save_state(bf_state)
                log.info(f"Background backfill: {lg} log lines synced")
            except Exception as e:
                log.warning(f"Background backfill log error: {e}")
            try:
                bf_state = load_state()
                vl = sync_voice_log_events(config, bf_state, paths)
                save_state(bf_state)
                if vl:
                    log.info(f"Background backfill: {vl} voice events ingested")
            except Exception as e:
                log.warning(f"Background backfill voice error: {e}")
            _backfill_done.set()
            log.info("Background backfill complete")

        t = threading.Thread(target=_backfill_worker, daemon=True, name="backfill")
        t.start()

    # ── Cloud-mediated approvals watcher (vivekchand/clawscope#667) ──
    # Background thread that tails session JSONLs for risky toolCalls and
    # blocks the agent (via gateway sessions_kill) when a human denies in
    # the cloud. No-op when ~/.clawscope/policies.yml is empty/missing,
    # so this is a non-breaking default-off feature for OSS users.
    try:
        from clawscope import approvals as _approvals
        _approvals_stop = threading.Event()
        # Route the approvals logger through the same handlers as our sync
        # logger so watcher activity (policy fires, decisions, kills) shows
        # up in ~/.clawscope/sync.log alongside the sync line items.
        try:
            _ap_log = logging.getLogger("clawscope-approvals")
            _ap_log.setLevel(logging.INFO)
            _ap_log.propagate = False
            for _h in list(log.handlers):
                if _h not in _ap_log.handlers:
                    _ap_log.addHandler(_h)
        except Exception:
            pass

        def _approvals_worker():
            try:
                _approvals.watcher_loop(
                    api_key=config["api_key"],
                    node_id=config["node_id"],
                    interval_sec=2.0,
                    stop_event=_approvals_stop,
                )
            except Exception as _ape:
                log.warning(f"approvals watcher exited: {_ape}")

        t_app = threading.Thread(
            target=_approvals_worker, daemon=True, name="approvals-watcher"
        )
        t_app.start()
        log.info("approvals watcher thread started "
                 f"(policies: {_approvals.POLICIES_PATH})")
    except Exception as _e:
        log.warning(f"approvals watcher failed to start: {_e}")

    # ── Decision-sampling cron (issue #1615) ──────────────────────────
    # Daily-at-midnight thread that picks N random sessions from yesterday
    # per agent_id and inserts them into the review_queue. Idempotent —
    # ingest_review_sample short-circuits on duplicate session_id, so a
    # restart mid-day re-runs without churning the queue. Default N=10
    # (CLAWSCOPE_REVIEW_SAMPLE_SIZE env override).
    try:
        _review_stop = threading.Event()

        def _review_sampler_worker():
            from routes.review import sample_yesterday_for_review
            from datetime import datetime as _r_dt, timedelta as _r_td
            # Initial delay: let backfill finish so query_sessions_table
            # returns the full yesterday set, not an empty one.
            time.sleep(45)
            while not _review_stop.is_set():
                try:
                    result = sample_yesterday_for_review()
                    log.info(
                        "review sampler: %d sampled, %d skipped, %d agents",
                        result.get("sampled", 0),
                        result.get("skipped", 0),
                        result.get("agents", 0),
                    )
                except Exception as _re:
                    log.warning(f"review sampler tick failed: {_re}")
                # Sleep until next local midnight. 24h is the natural cadence;
                # we use a coarse compute (seconds-until-tomorrow-midnight)
                # rather than scheduling 1AM cron-style so the math stays in
                # one place. Daemon restart between ticks is harmless thanks
                # to ingest idempotency.
                now_local = _r_dt.now()
                tomorrow = now_local.date() + _r_td(days=1)
                next_midnight = _r_dt.combine(tomorrow, _r_dt.min.time())
                sleep_s = max(60.0, (next_midnight - now_local).total_seconds())
                _review_stop.wait(timeout=sleep_s)

        t_review = threading.Thread(
            target=_review_sampler_worker, daemon=True, name="review-sampler"
        )
        t_review.start()
        log.info("review sampler thread started (issue #1615)")
    except Exception as _e:
        log.warning(f"review sampler failed to start: {_e}")

    # Local-only build: fixed ingest cadence (no cloud heartbeat).
    heartbeat_interval = POLL_INTERVAL
    snapshot_interval = 60  # system snapshot (subagents, flow metrics) every 60s
    log_sync_interval = 60  # log lines are low-priority; streamer covers real-time
    tool_policy_interval = 300  # sandbox/tool policy is near-static; refresh slowly
    last_tool_policy = (
        time.time()
    )  # already synced at startup; next run after tool_policy_interval
    last_snapshot = 0  # force first snapshot immediately
    last_log_sync = (
        time.time()
    )  # already synced at startup; next run after log_sync_interval
    # Alerts evaluator (PRD #779 PR-D pt2). 0 = fire on first cycle so we
    # exercise the dispatch path immediately if rules + matching events are
    # already present from startup backfill.
    last_alerts_eval = 0.0
    # Issue #1619 Phase 1 — LLM-as-judge scheduler. Sister cadence to the
    # alerts evaluator; 5-minute tick picks up to EVAL_BATCH unscored
    # completed sessions and persists scores in-process via the user's
    # existing API key (no cloud roundtrip). Default-on; CLAWSCOPE_EVALS_
    # ENABLED=0 disables cleanly. 0 = fire on first cycle so a daemon
    # restart scores the backlog without waiting 5 min.
    last_evals_run = 0.0
    # Stuck-agent detector (issue clawscope-hardware#15). Proxy-independent;
    # reads the event stream and emits a loop_signals row that the device-alert
    # path already reads. 0 = run on first cycle so a stuck agent at daemon
    # start surfaces immediately.
    last_stuck_eval = 0.0
    last_detect_eval = 0.0

    while True:
        try:
            state = load_state()

            # ── BOOTSTRAP.md "First Contact" capture (issue #690) ─────────
            # Best-effort; runs early in the tick so we snapshot the file
            # BEFORE any other helper notices OpenClaw has self-deleted it.
            # Idempotent — duplicate captures dedup at the local-store layer.
            try:
                capture_bootstrap_if_present(config, paths)
            except Exception as _be:
                log.warning("bootstrap capture failed: %s", _be)

            # ── High-priority: memory, flow metrics, subagents, recent sessions ──
            mem = sync_memory(config, state, paths)
            snap = 0
            now_snap = time.time()
            if now_snap - last_snapshot > snapshot_interval:
                snap = sync_system_snapshot(config, state, paths)  # subagents + flow
                last_snapshot = now_snap

            # ── Gateway process metric capture (#852 follow-up) ──
            # Persists RSS/CPU into DuckDB every 30s (rate-capped + deduped
            # inside the helper) so the dashboard can render a 24h sparkline
            # of memory pressure, not just a live snapshot. Best-effort.
            try:
                capture_gateway_metric(config)
            except Exception as _gm_e:
                log.debug("gateway.metric capture failed (continuing): %s", _gm_e)

            # Tail ~/.openclaw/<channel>/*.jsonl (Telegram, Signal, WhatsApp,
            # Discord, Slack, …). Until 2026-05-13 this watch path was missing
            # entirely — the user observed "I message Diya on Telegram and
            # ClawScope shows nothing in Brain." Failure is non-fatal: the
            # next cycle will retry from the saved offset.
            ev = 0
            try:
                ev += sync_channel_messages(config, state, paths)
            except Exception as _ce:
                log.warning(f"channel sync error (non-fatal): {_ce}")
            sm = sync_session_metadata(config, state)
            crons = sync_crons(config, state, paths)
            # Issue #605 DuckDB follow-up: tail cron-run JSONL files into
            # DuckDB so the dashboard's per-job timeline reads from the
            # columnar store. Failure is non-fatal — the legacy JSONL-read
            # fallback in routes/crons.py still works.
            try:
                cron_runs = sync_cron_runs(config, state, paths)
            except Exception as _e_cr:
                log.debug("sync_cron_runs error (non-fatal): %s", _e_cr)
                cron_runs = 0
            # OpenClaw run ledger (tasks/runs.sqlite) → DuckDB run_ledger.
            try:
                sync_run_ledger(config, state, paths)
            except Exception as _e_rl:
                log.debug("sync_run_ledger error (non-fatal): %s", _e_rl)

            # Effective sandbox + tool policy per agent (PRD P1-1) → DuckDB
            # tool_policy. Throttled — config is near-static and each agent is
            # a CLI shell-out, so we refresh every tool_policy_interval, not
            # every loop tick.
            now_tp = time.time()
            if now_tp - last_tool_policy > tool_policy_interval:
                try:
                    sync_tool_policy(config, state, paths)
                except Exception as _e_tp:
                    log.debug("sync_tool_policy error (non-fatal): %s", _e_tp)
                last_tool_policy = now_tp

            # ── Low-priority: log lines (real-time covered by streamer) ──
            lg = 0
            now_log = time.time()
            if now_log - last_log_sync > log_sync_interval:
                lg = sync_logs(config, state, paths)
                last_log_sync = now_log
            try:
                sync_voice_log_events(config, state, paths)
            except Exception as _ve:
                log.debug("sync_voice_log_events tick error (non-fatal): %s", _ve)

            # ── External API call tracing (issue #883) ──────────────────
            try:
                sync_intercepted_events(config, state, paths)
            except Exception as _ie:
                log.debug("sync_intercepted_events tick error (non-fatal): %s", _ie)

            # ── Telegram outbound from gateway.log (#1192 follow-up) ──
            # OpenClaw stores Telegram chats in memory only — no JSONL is
            # written for them. The only on-disk evidence is the
            # ``[telegram] sendMessage ok ...`` ACKs in gateway.log. This
            # parser tails those into ``channel_messages`` so the Brain
            # / Channels tabs render at least the outbound side. Cheap
            # (byte-tail), idempotent (PRIMARY KEY on id), best-effort.
            try:
                tg = sync_telegram_from_gateway_log(config, state, paths)
            except Exception as _e_tg:
                log.debug(
                    "telegram-gw-log tick error (non-fatal): %s", _e_tg,
                )
                tg = 0

            # ── Connector liveness (incident: node deaf ~37h, no alarm) ──
            # Tail both gateway logs for inbound-poll stall/disconnect/wedge
            # signals so health.py can flag a channel that stopped receiving.
            try:
                sync_connector_health_from_logs(config, state, paths)
            except Exception as _e_ch:
                log.debug("connector-health tick error (non-fatal): %s", _e_ch)

            # ── Talk / realtime voice lifecycle (gap #2604) ──
            # Tail the file logs for subsystem="talk" lifecycle records and
            # ingest them as talk.lifecycle events so the dashboard can
            # surface per-session voice activity. Best-effort, never fatal.
            try:
                sync_talk_lifecycle_from_logs(config, state, paths)
            except Exception as _e_tk:
                log.debug("talk-lifecycle tick error (non-fatal): %s", _e_tk)

            state["last_sync"] = datetime.now(timezone.utc).isoformat()
            # Audit fix (2026-05-17): force a synchronous local-store flush
            # BEFORE persisting the cursor state. Belt-and-suspenders to
            # ``_flush_session_batch``'s own per-batch flush — covers any
            # ingest path (channels, logs, telegram, …) that mutated state
            # but routed its DuckDB writes through the ring buffer. If this
            # fails the cursor still advances (preserves legacy non-fatal
            # contract), but the next flusher tick + INSERT OR IGNORE keep
            # the events from being silently dropped.
            try:
                from clawscope import local_store as _ls
                _ls.get_store().flush()
            except Exception as _flush_e:
                log.warning(
                    "pre-checkpoint local-store flush failed (continuing): %s",
                    _flush_e,
                )
            save_state(state)
            if ev or lg or mem or crons or sm or snap or cron_runs or tg:
                log.info(
                    f"Synced {ev} events, {lg} log lines, {mem} memory files, {crons} crons, {cron_runs} cron-runs, {sm} session rows, {tg} telegram-out"
                )

            # ── Alerts evaluator (PRD #779 PR-D pt2, audit P0 #1 + #2) ──
            # Reads cached rules + recent events from the local DuckDB and
            # POSTs each match to the cloud's /api/cloud/alerts/dispatch
            # endpoint for notification fan-out. Throttled to
            # ALERTS_EVAL_INTERVAL_SEC. Failure is logged but never raises
            # into the sync cycle — alerts are best-effort relative to the
            # ingest path.
            now_alerts = time.time()
            if (now_alerts - last_alerts_eval) >= ALERTS_EVAL_INTERVAL_SEC:
                try:
                    n_alerts = evaluate_alerts(config, state)
                    if n_alerts:
                        log.info(
                            f"alerts: dispatched {n_alerts} match(es)"
                        )
                except Exception as _ae:
                    log.warning(f"alerts: evaluator tick errored: {_ae}")
                last_alerts_eval = now_alerts
                # Persist the eval state (last_eval_ts, cooldown memo) so
                # cooldown survives a daemon restart.
                try:
                    save_state(state)
                except Exception:
                    pass

            # ── Stuck-agent detector (issue clawscope-hardware#15) ──
            # Proxy-independent: reads the event stream from DuckDB, finds
            # sessions in a long no-progress tool streak, and emits a
            # loop_signals row so the device's "<runtime> stuck" banner fires
            # for EVERYONE (not just users running the enforcement proxy).
            # Strictly read-only w.r.t. the agent, throttled, and best-effort —
            # a failure logs but never raises into the sync cycle.
            if os.environ.get("CLAWSCOPE_STUCK_DETECT", "1") != "0":
                now_stuck = time.time()
                if (now_stuck - last_stuck_eval) >= STUCK_EVAL_INTERVAL_SEC:
                    try:
                        from clawscope import local_store as _ls_stuck
                        store_for_stuck = _ls_stuck.get_store()
                        n_stuck = _emit_stuck_signals(store_for_stuck, state)
                        if n_stuck:
                            log.info(
                                f"stuck-detect: {n_stuck} stuck session(s)"
                            )
                    except Exception as _se:
                        log.warning(
                            f"stuck-detect: tick errored: {_se}"
                        )
                    last_stuck_eval = now_stuck
                    try:
                        save_state(state)
                    except Exception:
                        pass

            # ── Trajectory detectors (issue #2999) ──
            # Sibling of the stuck detector: loops / no-progress / repeated tool
            # failure / action-discrepancy over the SAME DuckDB trajectories,
            # surfaced via the SAME loop_signals -> device_summary.alert path.
            # Detection only, read-only, proxy-independent, all runtimes. Shares
            # the stuck detector's on/off env (CLAWSCOPE_STUCK_DETECT) plus its
            # own opt-out (CLAWSCOPE_DETECTORS=0). Best-effort; never raises into
            # the sync cycle.
            if (os.environ.get("CLAWSCOPE_STUCK_DETECT", "1") != "0"
                    and os.environ.get("CLAWSCOPE_DETECTORS", "1") != "0"):
                now_detect = time.time()
                if (now_detect - last_detect_eval) >= DETECT_EVAL_INTERVAL_SEC:
                    try:
                        from clawscope import local_store as _ls_det
                        store_for_det = _ls_det.get_store()
                        n_det = _emit_detector_incidents(store_for_det, state)
                        if n_det:
                            log.info(
                                f"detectors: {n_det} incident(s) emitted"
                            )
                    except Exception as _de:
                        log.warning(
                            f"detectors: tick errored: {_de}"
                        )
                    last_detect_eval = now_detect
                    try:
                        save_state(state)
                    except Exception:
                        pass

            # ── Eval scheduler (issue #1619 Phase 1) ──
            # Sister of the alerts evaluator. Picks unscored completed
            # sessions from DuckDB and runs them through the LLM-as-
            # judge runner. Failure swallowed so a judge outage can't
            # take down the sync cycle.
            now_evals = time.time()
            if (now_evals - last_evals_run) >= EVAL_INTERVAL_SEC:
                try:
                    from clawscope import eval_runner as _eval_runner
                    if _eval_runner.is_enabled():
                        n_scored = _eval_runner.score_pending_sessions(
                            batch_size=EVAL_BATCH,
                        )
                        if n_scored:
                            log.info(
                                "evals: scored %d session(s)", n_scored
                            )
                except Exception as _ee:
                    log.warning("evals: scheduler tick errored: %s", _ee)
                last_evals_run = now_evals

            # Re-mirror Docker data if running in Docker mode
            if hasattr(detect_paths, "_docker_cid") or any(
                "docker-mirror" in str(v) for v in paths.values()
            ):
                try:
                    fresh = _detect_docker_openclaw()
                    if fresh.get("sessions_dir"):
                        paths.update({k: v for k, v in fresh.items() if k in paths})
                except Exception:
                    pass


        except Exception as e:
            # #2073: self-heal DuckDB ART-index corruption from a prior
            # kill-during-write (SIGKILL / OOM / reboot). The whole DB is
            # invalidated for this connection — every subsequent op fails
            # and the daemon crash-loops without this. Drop+recreate the
            # explicit indexes on a fresh connection and continue; the next
            # cycle runs on the healed DB. Data is intact (#2073;
            # [[feedback_no_sigkill_daemon_duckdb_writes]]).
            try:
                from clawscope import local_store as _ls
                if _ls.is_index_corruption_error(e):
                    n = _ls.heal_index_corruption()
                    if n >= 0:
                        log.warning(
                            "Sync cycle hit DuckDB index corruption — "
                            "self-healed (%d indexes rebuilt); next cycle "
                            "will run on the recovered store.", n,
                        )
                    else:
                        log.error("Sync cycle hit DuckDB index corruption "
                                  "and self-heal failed; will retry next cycle")
                else:
                    log.error(f"Sync cycle error: {e}")
            except Exception:
                log.error(f"Sync cycle error: {e}")

        # Adaptive cycle sleep (P0 real-time MOAT, 2026-05-13). The
        # original `time.sleep(POLL_INTERVAL=15)` floored the heartbeat
        # latency at 15s even when `heartbeat_interval` had dropped to
        # FAST (3s) on viewer_active. That hard-capped Brain-tab
        # freshness at ~15s instead of the target 1-2s. We now sleep at
        # most `heartbeat_interval` so the next cycle (and its
        # heartbeat-piggyback brain push) fires on the FAST cadence
        # whenever a viewer is active. When idle (SLOW=60s),
        # POLL_INTERVAL still rules, so bandwidth + Cloud Run cost stay
        # flat.
        time.sleep(max(1, min(POLL_INTERVAL, heartbeat_interval)))


# ── Telegram gateway-log ingest (#1192 follow-up) ──────────────────────────
# DEPRECATED WHEN OPENCLAW PERSISTS: Remove this entire block (down through
# sync_telegram_from_gateway_log and its helpers) once OpenClaw writes Telegram
# sessions to disk like every other channel. The ``_CHANNEL_DIRS`` directory
# watcher in sync.py already covers that future path — on the day OpenClaw
# persists, this log parser becomes redundant and should be deleted.
#
# Why this exists
# ---------------
# OpenClaw runs Telegram direct-chat sessions ENTIRELY IN MEMORY. No per-
# session JSONL is ever written under ``~/.openclaw/agents/main/sessions/``
# or ``~/.openclaw/telegram/`` for inbound or outbound Telegram traffic
# (see memory ``reference_openclaw_telegram_inmemory.md``). PR #1192 wired
# up watching ``~/.openclaw/telegram/`` defensively for the day OpenClaw
# starts persisting, but until that upstream change lands the only on-disk
# evidence of Telegram activity is regex-recoverable from
# ``~/.openclaw/logs/gateway.log``.
#
# What gets captured
# ------------------
# Outbound ACK lines, e.g.
#
#   2026-05-13T22:54:19.865+02:00 [telegram] sendMessage ok chat=1532693273 message=8491
#   2026-05-13T06:00:56.332+02:00 [telegram] sendPhoto ok chat=1532693273 message=8480
#
# We synthesize a ``channel_messages`` row with ``direction="out"`` and
# ``body=None`` (the log only carries the ACK, never the message body).
# A breadcrumb is left in ``raw_blob`` so the dashboard can flag this row
# as "ack-only — body not captured" if it wants to.
#
# What is NOT captured
# --------------------
# * Outbound message bodies — the log never logs the text payload, only
#   the API ACK. The body lives only in OpenClaw's in-memory session
#   state.
# * Inbound messages — the production log emits ONLY long-poll
#   diagnostics for inbound (``[telegram] Polling stall detected``,
#   ``[diag] polling cycle finished``). Message bodies are not logged at
#   any verbosity setting we observed (2026-05-13). If a future OpenClaw
#   release adds an inbound trace line we can extend the parser, but
#   today there is nothing to parse.
#
# Long-term fix path
# ------------------
# 1. OpenClaw upstream change: persist inbound Telegram updates to a
#    session JSONL like every other channel does. Right thing, out of
#    ClawScope's direct control.
# 2. Live gateway WebSocket tap on ``ws://localhost:18789`` — real-time,
#    no log parsing, but only catches messages received while the
#    ClawScope daemon is running (no historical backfill).
# This log parser is the only path that works today without an OpenClaw
# upstream change AND backfills history on first install.

# Outbound API methods we currently parse. ``sendMessage`` covers the
# common case; the others appear in real production logs and trivially
# fit the same pattern.
_TELEGRAM_OUTBOUND_METHODS = (
    "sendMessage",
    "sendPhoto",
    "sendAudio",
    "sendDocument",
    "sendVideo",
    "sendVoice",
    "sendSticker",
    "sendAnimation",
    "sendLocation",
)

_TELEGRAM_PROVIDER = "telegram"
_TELEGRAM_OUTBOUND_PATTERN = None  # lazy compile; see helper below


def _telegram_outbound_pattern():
    """Lazily-compiled regex for one outbound telegram ACK line.

    Capture groups:
      1. ISO-8601 timestamp (with optional Z or +HH:MM offset, optional
         fractional seconds)
      2. API method (``sendMessage`` / ``sendPhoto`` / etc.)
      3. chat id (digits, may be negative for group chats)
      4. message id (digits)
    """
    import re as _re_local
    global _TELEGRAM_OUTBOUND_PATTERN
    if _TELEGRAM_OUTBOUND_PATTERN is None:
        methods = "|".join(_TELEGRAM_OUTBOUND_METHODS)
        _TELEGRAM_OUTBOUND_PATTERN = _re_local.compile(
            r"^(\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d{2}:?\d{2}))\s+"
            r"\[telegram\]\s+"
            r"(" + methods + r")\s+ok\s+"
            r"chat=(-?\d+)\s+"
            r"message=(\d+)"
        )
    return _TELEGRAM_OUTBOUND_PATTERN


def parse_telegram_outbound_line(line: str) -> dict | None:
    """Parse one gateway.log line into a ``channel_messages`` row dict.

    Returns ``None`` if the line is not an outbound Telegram ACK we
    recognise (the daemon will then leave the line alone — other parsers
    may still match it).

    The returned dict is shaped for ``LocalStore.ingest_channel_message()``.
    Importantly the ``id`` is ``"telegram:<chat>:<message>"`` so re-ingest
    is a primary-key no-op (idempotent if the byte-offset state is lost).
    """
    pat = _telegram_outbound_pattern()
    m = pat.match(line.strip())
    if not m:
        return None
    ts_iso, method, chat_id, message_id = (
        m.group(1), m.group(2), m.group(3), m.group(4),
    )
    return {
        "id": f"telegram:{chat_id}:{message_id}",
        "provider": _TELEGRAM_PROVIDER,
        "channel_id": f"telegram:{chat_id}",
        "ts": ts_iso,
        "direction": "out",
        # The log carries an ACK, not the message body. We deliberately
        # set body=None (rather than a placeholder string) so the read
        # side can render an "(no body captured)" affordance and isn't
        # tricked into showing literal placeholder text as content.
        "body": None,
        "raw_blob": {
            "source": "gateway.log",
            "method": method,
            "message_id": message_id,
            "chat_id": chat_id,
            # Breadcrumb for the dashboard / debug:
            "body_capture": "ack_only",
            "note": (
                "OpenClaw stores Telegram chats in memory; "
                "gateway.log only records the API ACK, not the body."
            ),
        },
    }


def _telegram_log_offset_key(log_path: str) -> str:
    """Per-log-path key under ``state['last_log_offsets']``.

    Keying by absolute path means a workspace switch (different
    ``CLAWSCOPE_OPENCLAW_DIR``) starts a fresh tail rather than skipping
    forward in the new file.
    """
    return f"telegram_gw_log::{os.path.abspath(log_path)}"


def sync_telegram_from_gateway_log(
    config: dict | None,
    state: dict,
    paths: dict | None = None,
) -> int:
    """Tail the OpenClaw gateway.log for new Telegram outbound ACKs and
    ingest them into BOTH the local DuckDB ``channel_messages`` table
    (channel detail view) AND the ``events`` table (Brain feed).

    Returns the number of messages ingested this call. Designed to be
    called once per daemon sync cycle. All failure modes are swallowed
    (the daemon must never crash because telemetry plumbing broke); a
    warning is logged and ``0`` is returned.

    Why two writes
    --------------
    The Brain tab reads from ``LocalStore.query_events`` (the ``events``
    table) and renders any row whose ``event_type`` starts with
    ``CHANNEL.``. Until this dual-write was added, telegram outbound
    rows landed ONLY in ``channel_messages`` and Brain showed an empty
    Telegram channel — exactly the P0 user-visible bug this helper was
    meant to prevent. ``sync_channel_messages`` already dual-writes for
    JSONL-backed channels (see L2771-L2789); this brings the gateway-log
    parser into the same contract.

    Tail-and-resume contract
    ------------------------
    The last successfully-read byte offset is persisted in
    ``state['last_log_offsets'][_telegram_log_offset_key(log_path)]``.
    The caller is responsible for calling ``save_state(state)`` (the
    main loop already does this every cycle).

    Log rotation / truncation handling: if the file is shorter than the
    stored offset we reset to ``0`` and re-scan from the top. The
    ``ingest_channel_message`` PRIMARY KEY (and ``events`` ``INSERT OR
    IGNORE``) makes the re-scan idempotent.
    """
    try:
        if paths and isinstance(paths, dict) and paths.get("logs_dir"):
            log_path = os.path.join(str(paths["logs_dir"]), "gateway.log")
        else:
            log_path = os.path.join(_get_openclaw_dir(), "logs", "gateway.log")
        if not os.path.exists(log_path):
            return 0

        offsets = state.setdefault("last_log_offsets", {})
        key = _telegram_log_offset_key(log_path)
        prev_offset = int(offsets.get(key, 0) or 0)

        try:
            size = os.path.getsize(log_path)
        except OSError:
            return 0
        if size < prev_offset:
            # Log was rotated or truncated. Re-scan from the top; the
            # PRIMARY KEY on channel_messages.id keeps re-ingest a no-op.
            log.info(
                "telegram-gw-log: file shrank (size=%d < offset=%d); "
                "restarting tail from byte 0",
                size, prev_offset,
            )
            prev_offset = 0
        if size == prev_offset:
            return 0

        try:
            from clawscope import local_store as _ls
            store = _ls.get_store()
        except Exception as e:
            log.warning("telegram-gw-log: local_store unavailable: %s", e)
            return 0

        try:
            with open(log_path, "rb") as fh:
                fh.seek(prev_offset)
                # Read in binary so the byte offset we persist is correct
                # for the next call regardless of multibyte characters in
                # the log (Telegram bodies aren't logged today, but other
                # entries do contain unicode).
                buf = fh.read()
        except OSError as e:
            log.warning("telegram-gw-log: read failed: %s", e)
            return 0

        try:
            text = buf.decode("utf-8", errors="ignore")
        except Exception:
            text = ""

        # Ensure we only consume complete lines this cycle. Anything
        # after the last newline is a partial line still being written;
        # leave the offset alone for that fragment so we re-read it next
        # cycle.
        last_nl = text.rfind("\n")
        if last_nl < 0:
            return 0
        complete = text[: last_nl + 1]
        new_offset = prev_offset + len(complete.encode("utf-8", errors="ignore"))

        # Resolve node_id ONCE per cycle (cheap dict lookup; the daemon
        # caches it for the life of the process). The events table needs
        # it on every row.
        node_id = (
            (config or {}).get("node_id")
            or os.environ.get("CLAWSCOPE_NODE_ID")
            or "local"
        )

        ingested = 0
        for raw_line in complete.splitlines():
            if "[telegram]" not in raw_line:
                # Cheap pre-filter — only ~0.005% of gateway.log lines
                # are Telegram, and the regex match is non-trivial.
                continue
            row = parse_telegram_outbound_line(raw_line)
            if not row:
                continue
            try:
                # Issue #1220: single chokepoint writes channel_messages +
                # events atomically. Replaces the prior dual-write that
                # hand-rolled an events projection here (the original
                # P0 #1212 bug was forgetting to add that projection at
                # all; the chokepoint makes it structurally impossible).
                store.ingest_channel_event(row, node_id=node_id)
            except Exception as e:
                # One malformed row must not poison the rest of the tail.
                log.debug(
                    "telegram-gw-log: ingest_channel_event failed for "
                    "%s: %s", row.get("id"), e,
                )
                continue
            ingested += 1

        offsets[key] = new_offset
        if ingested:
            log.info(
                "telegram-gw-log: ingested %d outbound message(s) "
                "(offset %d → %d)",
                ingested, prev_offset, new_offset,
            )
        return ingested
    except Exception as e:
        log.warning("telegram-gw-log: cycle failed: %s", e)
        return 0


# ── Connector liveness: detect a channel going deaf ──────────────────────────
# Incident 2026-05-24: a Telegram inbound long-poll wedged (network stall →
# aborted shutdown that timed out) and never restarted. The agent kept SENDING
# (scheduled crons fired fine) but silently stopped RECEIVING for ~37h, and
# nothing flagged it. The evidence was always there, split across two logs:
#   gateway.log      [telegram] [default] starting provider            (healthy)
#                    [health-monitor] [telegram:default] … (reason: disconnected)
#   gateway.err.log  [telegram] Polling stall detected …               (unhealthy)
#                    [telegram] [default] channel stop exceeded … abort (wedged)
# We tail both and record each signal as a connector.health event so
# routes/health.py can raise a real "inbound silent for Nh" alarm.
_CONNECTOR_PROVIDERS = {
    "telegram", "signal", "whatsapp", "discord", "slack", "irc", "imessage",
    "webchat", "googlechat", "msteams", "matrix", "mattermost", "line",
    "nostr", "twitch", "bluebubbles",
}


def parse_connector_health_line(line: str):
    """Map one gateway-log line to ``(provider, kind, ts_utc_iso)`` or None.

    ``kind`` ∈ healthy {``started``} / unhealthy {``stall``, ``wedged``,
    ``disconnect``}. Cheap substring pre-filter first — only a handful of
    lines per day match, so we skip the regex/parse for the other 99.99%.
    """
    if not line:
        return None
    if (
        "starting provider" not in line
        and "Polling stall detected" not in line
        and "channel stop exceeded" not in line
        and "(reason: disconnected)" not in line
    ):
        return None
    import re as _re
    mts = _re.match(r"(\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d{2}:?\d{2}))", line)
    if not mts:
        return None
    try:
        from datetime import datetime as _dt, timezone as _tz
        ts_utc = (
            _dt.fromisoformat(mts.group(1).replace("Z", "+00:00"))
            .astimezone(_tz.utc)
            .isoformat()
        )
    except Exception:
        return None
    # Provider lives in a bracket token: [telegram] or [telegram:default] or
    # (for health-monitor lines) the SECOND bracket [telegram:default].
    prov = None
    for tok in _re.findall(r"\[([a-z0-9_]+)(?::[^\]]*)?\]", line.lower()):
        if tok in _CONNECTOR_PROVIDERS:
            prov = tok
            break
    if not prov:
        return None
    if "Polling stall detected" in line:
        kind = "stall"
    elif "channel stop exceeded" in line:
        kind = "wedged"
    elif "(reason: disconnected)" in line:
        kind = "disconnect"
    elif "starting provider" in line:
        kind = "started"
    else:
        return None
    return (prov, kind, ts_utc)


def _connector_health_offset_key(log_path: str) -> str:
    return f"connector_health::{os.path.abspath(log_path)}"


def sync_connector_health_from_logs(
    config: dict | None,
    state: dict,
    paths: dict | None = None,
) -> int:
    """Tail gateway.log + gateway.err.log for channel inbound-poll lifecycle
    signals and ingest them as connector.health events. Byte-offset resume
    per file (mirrors sync_telegram_from_gateway_log); idempotent ingest.
    Best-effort — returns the number of signals ingested this cycle, 0 on any
    failure (the daemon must never crash on telemetry plumbing).
    """
    try:
        if paths and isinstance(paths, dict) and paths.get("logs_dir"):
            logs_dir = str(paths["logs_dir"])
        else:
            logs_dir = os.path.join(_get_openclaw_dir(), "logs")
        log_paths = [
            os.path.join(logs_dir, "gateway.log"),
            os.path.join(logs_dir, "gateway.err.log"),
        ]
        try:
            from clawscope import local_store as _ls
            store = _ls.get_store()
        except Exception as e:
            log.warning("connector-health: local_store unavailable: %s", e)
            return 0
        node_id = (
            (config or {}).get("node_id")
            or os.environ.get("CLAWSCOPE_NODE_ID")
            or "local"
        )
        offsets = state.setdefault("last_log_offsets", {})
        total = 0
        for log_path in log_paths:
            if not os.path.exists(log_path):
                continue
            key = _connector_health_offset_key(log_path)
            prev_offset = int(offsets.get(key, 0) or 0)
            try:
                size = os.path.getsize(log_path)
            except OSError:
                continue
            if size < prev_offset:
                prev_offset = 0  # rotated/truncated — rescan (ingest idempotent)
            if size == prev_offset:
                continue
            try:
                with open(log_path, "rb") as fh:
                    fh.seek(prev_offset)
                    buf = fh.read()
            except OSError as e:
                log.warning("connector-health: read failed (%s): %s", log_path, e)
                continue
            text = buf.decode("utf-8", errors="ignore")
            last_nl = text.rfind("\n")
            if last_nl < 0:
                continue
            complete = text[: last_nl + 1]
            new_offset = prev_offset + len(complete.encode("utf-8", errors="ignore"))
            for raw_line in complete.splitlines():
                parsed = parse_connector_health_line(raw_line)
                if not parsed:
                    continue
                prov, kind, ts_utc = parsed
                try:
                    store.ingest_connector_health(
                        node_id=node_id, provider=prov, kind=kind,
                        ts_iso=ts_utc, raw=raw_line.strip(),
                    )
                except Exception as e:
                    log.debug("connector-health: ingest failed: %s", e)
                    continue
                total += 1
            offsets[key] = new_offset
        if total:
            log.info("connector-health: ingested %d signal(s)", total)
        return total
    except Exception as e:
        log.warning("connector-health: cycle failed: %s", e)
        return 0


def parse_talk_lifecycle_line(raw_line: str) -> dict | None:
    """Parse one structured JSONL log line and return a Talk/voice lifecycle
    record dict, or None when the line is not a Talk record.

    Gap #2604. OpenClaw's Talk subsystem
    (harness/openclaw/src/talk/logging.ts ``recordTalkLogEvent``) logs an
    attributes object ``{sessionId, talkEventType, talkMode, talkTransport,
    talkBrain, talkProvider, talkFinal, talkDurationMs, talkByteLength}`` via a
    child logger bound with ``subsystem:"talk"``. tslog does NOT flatten that
    object to the top level of the file-log record — it lands as a *positional*
    argument under a numeric string key (``o["1"]``; ``o["0"]`` is the binding
    prefix), the same way ``buildStructuredFileLogFields`` reads ``args[0]``
    (logger.ts). So we scan the numeric-keyed positional args (and decode any
    that are JSON strings) for the dict carrying ``talkEventType`` — robust to
    whichever position tslog uses. Detection also accepts ``subsystem == "talk"``
    in ``_meta.name`` / a positional binding. Best-effort: returns None on any
    malformed/non-Talk line, never raises.
    """
    try:
        line = (raw_line or "").strip()
        if not line or not line.startswith("{"):
            return None
        # Cheap pre-filter to avoid json.loads on every gateway log line.
        if "talk" not in line:
            return None
        o = json.loads(line)
        if not isinstance(o, dict):
            return None

        # Collect candidate attribute dicts: the record itself + every
        # positional numeric-keyed value (dict, or a JSON-string that decodes
        # to a dict). tslog nests the logged attributes object here.
        candidates: list[dict] = [o]
        for k, v in o.items():
            if not (isinstance(k, str) and k.isdigit()):
                continue
            if isinstance(v, dict):
                candidates.append(v)
            elif isinstance(v, str) and v.startswith("{"):
                try:
                    dv = json.loads(v)
                    if isinstance(dv, dict):
                        candidates.append(dv)
                except (ValueError, TypeError):
                    pass

        attrs = next((c for c in candidates if c.get("talkEventType")), None)
        if attrs is None:
            # No talk attrs found — only ingest if it's clearly a talk-subsystem
            # record (avoids dropping a future shape), else skip.
            sub = None
            meta = o.get("_meta")
            if isinstance(meta, dict) and isinstance(meta.get("name"), str):
                nm = meta["name"]
                if nm.startswith("{"):
                    try:
                        sub = json.loads(nm).get("subsystem")
                    except (ValueError, TypeError):
                        sub = None
                elif nm == "talk":
                    sub = "talk"
            if not (isinstance(sub, str) and sub == "talk"):
                sub = next((c.get("subsystem") for c in candidates
                            if c.get("subsystem") == "talk"), None)
            if not (isinstance(sub, str) and sub == "talk"):
                return None
            return None  # talk-subsystem but no parseable attrs → nothing to ingest

        event_type = attrs.get("talkEventType") or ""
        if not event_type:
            return None
        ts = (o.get("time") or o.get("ts")
              or (o.get("_meta") or {}).get("date") if isinstance(o.get("_meta"), dict) else "") or ""
        return {
            "session_id": attrs.get("sessionId") or attrs.get("session_id")
            or o.get("session_id") or o.get("sessionId") or "",
            "event_type": str(event_type),
            "mode": attrs.get("talkMode") or "",
            "transport": attrs.get("talkTransport") or "",
            "brain": attrs.get("talkBrain") or "",
            "provider": attrs.get("talkProvider") or "",
            "final": attrs.get("talkFinal"),
            "duration_ms": attrs.get("talkDurationMs"),
            "byte_length": attrs.get("talkByteLength"),
            "ts": str(ts),
        }
    except Exception:
        return None


def _talk_lifecycle_offset_key(log_path: str) -> str:
    return f"talk_lifecycle::{os.path.abspath(log_path)}"


def sync_talk_lifecycle_from_logs(
    config: dict | None,
    state: dict,
    paths: dict | None = None,
) -> int:
    """Tail the OpenClaw file logs for Talk/voice lifecycle records and ingest
    them as talk.lifecycle events. Byte-offset resume per file (mirrors
    sync_connector_health_from_logs); idempotent ingest. Best-effort — returns
    the number of signals ingested this cycle, 0 on any failure (the daemon
    must never crash on telemetry plumbing).

    Gap #2604.
    """
    try:
        # Talk records ride both the gateway logs and the structured
        # ~/.openclaw/logs/openclaw-*.log file logs, so tail both candidate
        # sets (same resolution the cloud log-stream already uses).
        if paths and isinstance(paths, dict) and paths.get("logs_dir"):
            logs_dir = str(paths["logs_dir"])
        else:
            logs_dir = os.path.join(_get_openclaw_dir(), "logs")
        log_paths = [
            os.path.join(logs_dir, "gateway.log"),
            os.path.join(logs_dir, "gateway.err.log"),
        ]
        try:
            log_paths += sorted(
                glob.glob(os.path.join(logs_dir, "openclaw-*.log"))
            )[-5:]
        except Exception:
            pass
        try:
            from clawscope import local_store as _ls
            store = _ls.get_store()
        except Exception as e:
            log.warning("talk-lifecycle: local_store unavailable: %s", e)
            return 0
        node_id = (
            (config or {}).get("node_id")
            or os.environ.get("CLAWSCOPE_NODE_ID")
            or "local"
        )
        offsets = state.setdefault("last_log_offsets", {})
        total = 0
        for log_path in log_paths:
            if not os.path.exists(log_path):
                continue
            key = _talk_lifecycle_offset_key(log_path)
            prev_offset = int(offsets.get(key, 0) or 0)
            try:
                size = os.path.getsize(log_path)
            except OSError:
                continue
            if size < prev_offset:
                prev_offset = 0  # rotated/truncated — rescan (idempotent)
            if size == prev_offset:
                continue
            try:
                with open(log_path, "rb") as fh:
                    fh.seek(prev_offset)
                    buf = fh.read()
            except OSError as e:
                log.warning("talk-lifecycle: read failed (%s): %s", log_path, e)
                continue
            text = buf.decode("utf-8", errors="ignore")
            last_nl = text.rfind("\n")
            if last_nl < 0:
                continue
            complete = text[: last_nl + 1]
            new_offset = prev_offset + len(complete.encode("utf-8", errors="ignore"))
            for raw_line in complete.splitlines():
                rec = parse_talk_lifecycle_line(raw_line)
                if not rec:
                    continue
                try:
                    store.ingest_talk_lifecycle(
                        node_id=node_id,
                        session_id=rec.get("session_id") or "",
                        event_type=rec["event_type"],
                        mode=rec.get("mode") or "",
                        transport=rec.get("transport") or "",
                        brain=rec.get("brain") or "",
                        provider=rec.get("provider") or "",
                        final=rec.get("final"),
                        duration_ms=rec.get("duration_ms"),
                        byte_length=rec.get("byte_length"),
                        ts_iso=rec.get("ts") or "",
                        raw=raw_line.strip(),
                    )
                except Exception as e:
                    log.debug("talk-lifecycle: ingest failed: %s", e)
                    continue
                total += 1
            offsets[key] = new_offset
        if total:
            log.info("talk-lifecycle: ingested %d signal(s)", total)
        return total
    except Exception as e:
        log.warning("talk-lifecycle: cycle failed: %s", e)
        return 0


def _build_connector_liveness(config: dict | None = None) -> list:
    """Per-channel inbound-poll verdict for the cloud snapshot, computed with
    the SAME classifier the local dashboard uses (clawscope.connector_health)
    so the cloud and local UIs never disagree on whether a channel is down.
    Best-effort; [] on any failure (never block the snapshot)."""
    try:
        from clawscope.connector_health import (
            enabled_channels_from_config, classify_connector_liveness,
        )
        enabled = enabled_channels_from_config()
        if not enabled:
            return []
        from clawscope import local_store as _ls
        rows = _ls.get_store().query_connector_health(since_hours=24)
        return classify_connector_liveness(enabled, rows)
    except Exception as e:
        log.debug("connector-liveness snapshot build failed (non-fatal): %s", e)
        return []


def _build_gateway_data(paths: dict = None) -> dict:
    """Parse gateway.log (plain text) for routing events."""
    import re

    try:
        from datetime import datetime as _dt

        today = _dt.now().strftime("%Y-%m-%d")
        gw_log = os.path.join(_get_openclaw_dir(), "logs", "gateway.log")

        routes = []
        stats = {
            "today_messages": 0,
            "today_heartbeats": 0,
            "today_crons": 0,
            "today_errors": 0,
            "active_sessions": 0,
        }

        _KNOWN_CHANNELS = {
            "telegram",
            "imessage",
            "whatsapp",
            "signal",
            "discord",
            "slack",
            "irc",
            "webchat",
            "googlechat",
            "msteams",
        }

        if os.path.exists(gw_log):
            with open(gw_log, errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line or not line.startswith(today):
                        continue
                    # Format: 2026-03-10T10:00:59.952Z [channel] rest...
                    m = re.match(r"(\S+Z)\s+\[(\w+)\]\s+(.*)", line)
                    if not m:
                        continue
                    ts, tag, rest = m.group(1), m.group(2), m.group(3)
                    route = {
                        "timestamp": ts,
                        "from": tag,
                        "to": "brain",
                        "session": "",
                        "type": "message",
                        "status": "ok",
                    }
                    if tag == "heartbeat":
                        route["type"] = "heartbeat"
                        stats["today_heartbeats"] += 1
                        routes.append(route)
                    elif tag == "cron":
                        route["type"] = "cron"
                        stats["today_crons"] += 1
                        routes.append(route)
                    elif tag in _KNOWN_CHANNELS:
                        if (
                            "sendMessage ok" in rest
                            or "send ok" in rest
                            or "delivered" in rest.lower()
                        ):
                            # Extract message_id for display
                            m_id = re.search(r"message=(\d+)", rest)
                            if m_id:
                                route["session"] = m_id.group(1)
                            route["to"] = "user"
                            stats["today_messages"] += 1
                            routes.append(route)
                    elif tag in ("warn", "error") or "error" in rest.lower()[:30]:
                        stats["today_errors"] += 1

        routes.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
        return {
            "stats": stats,
            "routes": routes[:100],
            "total": len(routes),
            "status": "running",
            "port": 18789,
        }
    except Exception as e:
        return {
            "stats": {
                "today_messages": 0,
                "today_heartbeats": 0,
                "today_crons": 0,
                "today_errors": 0,
                "active_sessions": 0,
            },
            "routes": [],
            "total": 0,
            "status": "running",
            "port": 18789,
        }


def _compute_autonomy_daily_series(sessions_dir, days=90):
    """
    Compute per-day autonomy aggregates from local session transcripts.

    Returns a list of ``{day, median_gap_sec, autonomy_ratio, sample_count}``
    covering the last ``days`` days (UTC). Days with no user activity are
    skipped — we don't send empty days to cloud.

    The heavy lifting happens **here, on the user's machine**. Only the tiny
    aggregate leaves the box. See memory note ``local_compute_cloud_display``.
    """
    from collections import defaultdict
    from datetime import datetime as _dt_ad, timedelta as _td_ad, timezone as _tz_ad

    if not sessions_dir or not os.path.isdir(sessions_dir):
        return []

    now_utc = _dt_ad.now(tz=_tz_ad.utc)
    cutoff_ts = now_utc.timestamp() - days * 86400

    try:
        files = [
            f for f in os.listdir(sessions_dir)
            if f.endswith(".jsonl") and ".deleted." not in f and ".reset." not in f
        ]
    except OSError:
        return []

    daily = defaultdict(lambda: {"gaps": [], "no_nudge_sessions": 0, "sessions": 0, "user_msgs": 0})

    def _ts_of(msg_or_ev, fallback):
        for key in ("timestamp", "ts", "created_at", "time"):
            val = msg_or_ev.get(key)
            if val is None:
                continue
            if isinstance(val, (int, float)):
                return float(val) / (1000.0 if val > 10**12 else 1.0)
            if isinstance(val, str):
                try:
                    if val.endswith("Z"):
                        val = val[:-1] + "+00:00"
                    return _dt_ad.fromisoformat(val).timestamp()
                except (ValueError, TypeError):
                    continue
        return fallback

    for fname in files:
        fpath = os.path.join(sessions_dir, fname)
        try:
            file_mtime = os.path.getmtime(fpath)
        except OSError:
            file_mtime = now_utc.timestamp()
        if file_mtime < cutoff_ts:
            continue

        user_timestamps = []
        try:
            with open(fpath, "r", errors="replace") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if not isinstance(ev, dict):
                        continue
                    msg = ev.get("message") if ev.get("type") == "message" else ev
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("role") != "user":
                        continue
                    ts = _ts_of(msg, file_mtime)
                    if ts == file_mtime and ev.get("type") == "message":
                        ts = _ts_of(ev, file_mtime)
                    if ts < cutoff_ts:
                        continue
                    user_timestamps.append(ts)
        except OSError:
            continue

        if not user_timestamps:
            continue
        user_timestamps.sort()

        # Gaps between consecutive user messages in this session.
        session_gaps = [
            user_timestamps[i + 1] - user_timestamps[i]
            for i in range(len(user_timestamps) - 1)
            if user_timestamps[i + 1] - user_timestamps[i] > 0
        ]
        is_no_nudge = len(user_timestamps) <= 1

        day_key = _dt_ad.fromtimestamp(user_timestamps[0], tz=_tz_ad.utc).strftime("%Y-%m-%d")
        daily[day_key]["gaps"].extend(session_gaps)
        daily[day_key]["sessions"] += 1
        daily[day_key]["user_msgs"] += len(user_timestamps)
        if is_no_nudge:
            daily[day_key]["no_nudge_sessions"] += 1

    def _median(xs):
        xs = [x for x in xs if x is not None]
        if not xs:
            return None
        xs.sort()
        n = len(xs)
        m = n // 2
        return float(xs[m]) if n % 2 else (xs[m - 1] + xs[m]) / 2.0

    series = []
    # Build trailing 7-day slopes so cloud can see "improving/declining" hint.
    day_keys_sorted = sorted(daily.keys())
    for day_key in day_keys_sorted:
        bucket = daily[day_key]
        if bucket["sessions"] <= 0:
            continue
        series.append({
            "day": day_key,
            "median_gap_sec": _median(bucket["gaps"]),
            "autonomy_ratio": bucket["no_nudge_sessions"] / bucket["sessions"],
            "sample_count": bucket["user_msgs"],
            "trend_slope": None,  # filled in below if we can
        })

    # Rolling 7-day slope (normalized by running median).
    for i, entry in enumerate(series):
        window = series[max(0, i - 6): i + 1]
        if len(window) < 2:
            continue
        gaps = [w["median_gap_sec"] for w in window if w["median_gap_sec"] is not None]
        if len(gaps) < 2:
            continue
        xs = list(range(len(gaps)))
        n = len(xs)
        mean_x = sum(xs) / n
        mean_y = sum(gaps) / n
        num = sum((xs[k] - mean_x) * (gaps[k] - mean_y) for k in range(n))
        den = sum((xs[k] - mean_x) ** 2 for k in range(n))
        raw = num / den if den else 0.0
        med = _median(gaps)
        entry["trend_slope"] = round(raw / med, 6) if med else 0.0

    return series


def sync_autonomy(config, state, paths):
    """
    Push a daily autonomy aggregate to cloud (if opted in).

    Runs at most once per local-day: we record the last pushed UTC day in
    ``state['autonomy_last_day']`` and skip until that rolls over. On first
    run, pushes up to 90 days of history. Each subsequent run pushes
    whatever has changed.

    Skipped when sync is paused (expired trial).
    """
    api_key = config.get("api_key") or ""
    if not api_key:
        return 0
    # User can opt out of sending analytics even if cloud sync is on.
    if config.get("cloud_autonomy_sync") is False:
        return 0

    from datetime import datetime as _dt_as, timezone as _tz_as
    today = _dt_as.now(tz=_tz_as.utc).strftime("%Y-%m-%d")
    last_pushed = state.get("autonomy_last_day", "")
    # Skip if we already pushed today, unless we've never pushed anything.
    if last_pushed == today and state.get("autonomy_pushed_any"):
        return 0

    sessions_dir = paths.get("sessions_dir") or paths.get("sessions")
    series = _compute_autonomy_daily_series(sessions_dir, days=90)
    if not series:
        return 0

    # Only send days we haven't pushed yet — or all of them on first run.
    if state.get("autonomy_pushed_any"):
        series = [s for s in series if s["day"] >= last_pushed]
    if not series:
        state["autonomy_last_day"] = today
        return 0

    node_id = config.get("node_id") or get_machine_id()
    payload = {"node_id": node_id, "snapshots": series}
    try:
        _post("/ingest/autonomy", payload, api_key, timeout=30)
        state["autonomy_last_day"] = today
        state["autonomy_pushed_any"] = True
        return len(series)
    except Exception as e:
        log.warning(f"sync_autonomy failed: {e}")
        return 0


ALERTS_EVAL_INTERVAL_SEC = 60  # Re-evaluate alerts every 60s (PRD #779)

# Stuck-agent detector cadence (issue clawscope-hardware#15). 60s keeps the
# device banner fresh without re-scanning every tight sync tick; env override
# for tests / tuning.
STUCK_EVAL_INTERVAL_SEC = int(os.environ.get("CLAWSCOPE_STUCK_INTERVAL_SEC", "60"))

# Issue #1619 Phase 1 — LLM-as-judge eval scheduler cadence. 300s (5 min)
# matches the PRD: every 5 min, pick up to EVAL_BATCH unscored completed
# sessions and persist their scores. Lower bound is the rate limiter
# (100/hour cap in clawscope/eval_runner.py), so a chatty workspace
# self-throttles regardless of interval.
EVAL_INTERVAL_SEC = int(os.environ.get("CLAWSCOPE_EVALS_INTERVAL_SEC", "300"))
EVAL_BATCH = int(os.environ.get("CLAWSCOPE_EVALS_BATCH", "10"))
# Window for the events read from DuckDB on each tick. Wider than the
# evaluation interval so a slow tick doesn't drop events on the floor.
_ALERTS_EVENT_LOOKBACK_SEC = 600
# Cap rows fetched per tick. Generous for a single-node alert evaluator;
# rolling-window math is O(N²) in the worst case but N is small.
_ALERTS_EVENT_LIMIT = 2000


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso_now_minus(seconds: int) -> str:
    from datetime import timedelta as _td
    return (datetime.now(timezone.utc) - _td(seconds=seconds)).isoformat()


def _alerts_quality_window_minutes(rules: list) -> int:
    """Return the widest window (minutes) any enabled quality rule needs, or 0
    when no quality rule (eval_score_below / outcome_failure_rate) is present.

    Lets ``evaluate_alerts`` skip the per-session quality query entirely on
    the common case where the user only has cost/error rules. Reads the rule
    body the same way ``alert_evaluator._normalise_rule`` does (``type`` or
    legacy ``alert_type``)."""
    try:
        from clawscope import alert_evaluator
    except Exception:
        return 0
    quality_types = getattr(alert_evaluator, "QUALITY_RULE_TYPES", frozenset())
    default_window = getattr(
        alert_evaluator, "DEFAULT_QUALITY_WINDOW_MINUTES", 60,
    )
    widest = 0
    for raw in (rules or []):
        try:
            cond = raw.get("condition_json")
            if isinstance(cond, str):
                import json as _json
                cond = _json.loads(cond)
            if not isinstance(cond, dict):
                continue
            rtype = cond.get("type") or cond.get("alert_type")
            if rtype not in quality_types:
                continue
            wm = cond.get("window_minutes")
            if wm is None and cond.get("window_sec") is not None:
                wm = int(cond.get("window_sec")) // 60
            try:
                wm = int(wm) if wm is not None else default_window
            except (TypeError, ValueError):
                wm = default_window
            widest = max(widest, max(1, wm))
        except Exception:
            continue
    return widest


def evaluate_alerts(config: dict, state: dict) -> int:
    """Local DuckDB evaluation -> cloud dispatch on match (PRD #779 PR-D pt2).

    Closes the architectural inversion called out in the 2026-05-13 audit
    (P0 #1 + P0 #2): the daemon now reads the events it just wrote to
    DuckDB, walks the cloud-cached alert rules locally via
    ``clawscope.alert_evaluator``, and POSTs each match to the cloud's
    ``/api/cloud/alerts/dispatch`` endpoint (which fans out to Slack/email/
    PagerDuty). Cloud no longer evaluates rules — it just dispatches
    notifications for matches the local node certifies.

    Returns the count of dispatched matches. Persists ``alerts_last_eval_ts``
    + ``alerts_eval_memo`` into ``state`` so cooldown survives daemon
    restart. Skipped silently when:
      * the user is OSS-only (no ``cm_`` api key) — alerts is Cloud-Pro only,
      * no rules are cached locally (cloud hasn't authored or pushed any),
      * the local store is unreachable (the function never raises into the
        daemon loop — at most logs a WARNING and returns 0).

    See PRD ``clawscope-cloud#779`` and the cloud endpoint shipped in
    ``clawscope-cloud#785`` for the dispatch payload contract.
    """
    api_key = config.get("api_key", "")
    node_id = config.get("node_id", "")
    if not api_key or not api_key.startswith("cm_") or not node_id:
        return 0  # OSS / unconfigured node: nothing to dispatch.

    try:
        from clawscope import local_store, alert_evaluator
    except Exception as e:
        log.warning("alerts: local_store/alert_evaluator import failed: %s", e)
        return 0

    try:
        store = local_store.get_store()
    except Exception as e:
        log.warning("alerts: local store unavailable: %s", e)
        return 0

    # Scope to rules owned by this token. Same hash the cloud uses, so a
    # multi-tenant local store (rare today) only fires this token's rules.
    try:
        owner_hash = _owner_hash_for_token(api_key)
    except Exception:
        owner_hash = None
    try:
        rules = store.query_alert_rules(
            owner_hash=owner_hash,
            enabled_only=True,
            limit=200,
        )
    except Exception as e:
        log.warning("alerts: query_alert_rules failed: %s", e)
        return 0
    if not rules:
        return 0

    # Read the recent slice of events. ``since`` is whichever is more recent
    # of (last successful eval ts) or (now - lookback) — bounds the window
    # so a daemon restart doesn't replay the entire DuckDB history.
    last_eval_ts = state.get("alerts_last_eval_ts")
    since = last_eval_ts or _iso_now_minus(_ALERTS_EVENT_LOOKBACK_SEC)
    try:
        events = store.query_events(since=since, limit=_ALERTS_EVENT_LIMIT)
    except Exception as e:
        log.warning("alerts: query_events failed: %s", e)
        return 0

    last_eval_state = state.setdefault("alerts_eval_memo", {})
    if not isinstance(last_eval_state, dict):
        last_eval_state = {}
        state["alerts_eval_memo"] = last_eval_state

    # Eval->monitor loop: the quality rule types (eval_score_below,
    # outcome_failure_rate) read the per-session eval-score / outcome slice,
    # not the event stream. Only pay for that DuckDB query when at least one
    # such rule is enabled (otherwise it's wasted work every tick).
    quality = None
    try:
        quality_window = _alerts_quality_window_minutes(rules)
    except Exception:
        quality_window = 0
    if quality_window > 0:
        try:
            quality = store.query_session_quality_window(
                window_minutes=quality_window,
            )
        except Exception as e:
            log.warning("alerts: query_session_quality_window failed: %s", e)
            quality = None

    try:
        matches = alert_evaluator.evaluate(rules, events, last_eval_state, quality)
    except Exception as e:
        log.warning("alerts: evaluator errored: %s", e)
        state["alerts_last_eval_ts"] = _iso_now()
        return 0

    dispatched = 0
    for m in matches:
        rule = m.get("rule") or {}
        evt = m.get("event") or {}
        try:
            resp = _post(
                "/api/cloud/alerts/dispatch",
                {
                    "rule_id":       rule.get("id"),
                    "rule_name":     rule.get("name") or "",
                    "node_id":       node_id,
                    "event_id":      evt.get("id"),
                    "event_summary": (m.get("summary") or "")[:500],
                    "evaluated_at":  _iso_now(),
                    "metadata":      m.get("metadata") or {},
                },
                api_key,
                timeout=10,
            )
        except Exception as e:
            log.warning("alerts: dispatch failed (rule=%s): %s",
                        rule.get("id"), e)
            continue
        if isinstance(resp, dict) and resp.get("ok"):
            dispatched += 1
            if resp.get("deduped"):
                log.debug("alerts: rule=%s dispatched (cloud deduped)",
                          rule.get("id"))
            else:
                log.info("alerts: rule=%s dispatched -> %s",
                         rule.get("id"), resp.get("dispatched") or [])

    state["alerts_last_eval_ts"] = _iso_now()
    return dispatched


if __name__ == "__main__":
    while True:
        try:
            run_daemon()
            break  # clean exit
        except KeyboardInterrupt:
            break
        except Exception as e:
            import traceback

            log.error(f"Daemon crashed: {e}")
            log.error(traceback.format_exc())
            log.info("Restarting in 15 seconds...")
            time.sleep(15)
