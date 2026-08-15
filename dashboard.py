"""
ClawScope - See your agent think 🦞

Real-time observability dashboard for your AI agents (OpenClaw, NVIDIA NemoClaw, Claude Code, Codex + 8 more runtimes).
Single-file Flask app with zero config - auto-detects your setup.

Usage:
    clawscope                             # Auto-detect everything
    clawscope --port 9000                 # Custom port
    clawscope --workspace ~/bot           # Custom workspace
    OPENCLAW_HOME=~/bot clawscope

https://github.com/vivekchand/clawscope
MIT License
"""

import hmac
import os
import sys

# When run as `python dashboard.py`, this module is registered as `__main__`,
# not `dashboard`. Route blueprints in routes/ do `import dashboard as _d` at
# call time — without this alias, that import re-executes all 33k lines as a
# second `dashboard` module on first request, causing 10s+ timeouts on Windows
# CI (issue surfaced by the bp_sessions refactor).
sys.modules.setdefault("dashboard", sys.modules[__name__])

# Force UTF-8 output on Windows (emoji in BANNER would crash with cp1252)
if sys.platform == "win32":
    import io

    try:
        sys.stdout = io.TextIOWrapper(
            sys.stdout.buffer, encoding="utf-8", errors="replace"
        )
        sys.stderr = io.TextIOWrapper(
            sys.stderr.buffer, encoding="utf-8", errors="replace"
        )
    except Exception:
        pass

import glob
import json
import socket
from collections import deque, defaultdict

# In-process ring-buffer for quick action history (last 50 entries)
_quick_action_log = deque(maxlen=50)

import argparse
import subprocess
import time
import threading
import select
from datetime import datetime, timezone, timedelta
from flask import (
    Flask,
    render_template_string,
    request,
    jsonify,
    Response,
    make_response,
)

# Route blueprints extracted from this file (Phase 5 modularisation).
# Late-imports inside each handler keep dashboard.py as the single source of
# truth for module-level helpers — see routes/sessions.py for the pattern.
from routes.sessions import bp_sessions
from routes.tracing import bp_tracing
from routes.brain import bp_brain

# Module-level helpers extracted to helpers/*.py (Phase 6 modularisation).
# Re-exported here so existing `_d.<name>` references in routes/*.py keep
# working without code changes. Over time, route modules will import from
# helpers/ directly and these re-exports will be retired.
from helpers.pricing import (  # noqa: F401 — re-export for routes/
    _provider_from_model,
    _infer_provider_from_model,
)
from helpers.logs import (  # noqa: F401 — re-export for routes/
    _grep_log_file,
    _tail_lines,
    _get_log_dirs,
    _find_log_file,
)
from helpers.streams import (  # noqa: F401 — re-export for routes/
    SSE_MAX_SECONDS,
    _acquire_stream_slot,
    _release_stream_slot,
)
from helpers.hardware import _detect_host_hardware  # noqa: F401 — re-export for routes/
from helpers.gateway import (  # noqa: F401 — re-export for routes/
    _gw_invoke,
    _gw_invoke_docker,
    _gw_ws_rpc,
)
from routes.usage import bp_usage
from routes.crons import bp_crons
from routes.harness import bp_harness
from routes.health import bp_health
from routes.alerts import bp_alerts, bp_budget
from routes.channels import bp_channels
from routes.overview import bp_overview
from routes.components import bp_components
from routes.infra import bp_logs, bp_memory, bp_security, bp_config
from routes.meta import bp_auth, bp_gateway, bp_otel, bp_otlp_traces, bp_version, bp_version_impact
from routes.skills import bp_skills
from routes.heartbeat import bp_heartbeat
from routes.autonomy import bp_autonomy
from routes.selfconfig import bp_selfconfig
from routes.agents import bp_agents
from routes.inventory import bp_inventory
from routes.reasoning import bp_reasoning
from routes.plugins import bp_plugins
from routes.local_query import bp_local_query
from routes.workspaces import bp_workspaces
from routes.bootstrap import bp_bootstrap
from routes.insights import bp_insights
from routes.review import bp_review
from routes.evals import bp_evals
from routes.dives import bp_dives
from routes.scheduler import bp_scheduler
from routes.policy import bp_policy
from routes.turn_anatomy import bp_turn_anatomy
from routes.tool_catalog import bp_tool_catalog
from routes.context_economics import bp_context_economics
from routes.device import bp_device
from routes.sla import bp_sla
from routes.hitl import bp_hitl
from helpers.openapi import bp_openapi

# History / time-series module
try:
    from history import HistoryDB, HistoryCollector, AgentReliabilityScorer

    _HAS_HISTORY = True
except ImportError:
    _HAS_HISTORY = False
    HistoryDB = None
    HistoryCollector = None
    AgentReliabilityScorer = None

_history_db = None
_history_collector = None

# Optional: OpenTelemetry protobuf support for OTLP receiver
_HAS_OTEL_PROTO = False
try:
    from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2
    from opentelemetry.proto.collector.trace.v1 import trace_service_pb2
    from opentelemetry.proto.collector.logs.v1 import logs_service_pb2

    _HAS_OTEL_PROTO = True
except ImportError:
    metrics_service_pb2 = None
    trace_service_pb2 = None
    logs_service_pb2 = None


# Hard ceiling on a gzip-decompressed OTLP body. A few-KB gzip bomb can expand
# to many GB and OOM the daemon (never-crash / never-hang). Cap the output and
# reject anything larger. Override via CLAWSCOPE_OTLP_MAX_DECOMPRESSED_MB.
try:
    _OTLP_MAX_DECOMPRESSED = int(os.environ.get("CLAWSCOPE_OTLP_MAX_DECOMPRESSED_MB", "64")) * 1024 * 1024
except (TypeError, ValueError):
    _OTLP_MAX_DECOMPRESSED = 64 * 1024 * 1024


def _gunzip_bounded(pb_data, limit=None):
    """gzip-decompress with a hard output cap. Reads at most ``limit``+1 bytes
    so a gzip bomb can never inflate into memory. Raises ValueError past the cap."""
    import gzip as _gzip
    import io as _io
    limit = _OTLP_MAX_DECOMPRESSED if limit is None else limit
    with _gzip.GzipFile(fileobj=_io.BytesIO(pb_data)) as gf:
        out = gf.read(limit + 1)
    if len(out) > limit:
        raise ValueError("gzip body exceeds decompressed size limit")
    return out


def _otlp_decode(pb_data, proto_msg, content_encoding=None, content_type=None):
    """Decode an OTLP/HTTP request body into ``proto_msg`` and return it.

    OpenLLMetry / traceloop-sdk and the OTel SDKs can export over three
    on-the-wire encodings that all map onto the same proto message:

      * ``application/x-protobuf``                 → ``ParseFromString`` (binary);
      * ``application/json``                       → ``json_format.Parse`` (OTLP/JSON);
      * any of the above wrapped in ``Content-Encoding: gzip``.

    We normalise here so the downstream ``_process_otlp_*`` mappers stay
    encoding-agnostic. Raises on malformed input (the caller turns that into a
    400, never a 500 stacktrace leak)."""
    ce = (content_encoding or "").lower()
    if "gzip" in ce:
        pb_data = _gunzip_bounded(pb_data)
    ct = (content_type or "").lower()
    if "application/json" in ct or "application/x-ndjson" in ct:
        from google.protobuf import json_format as _json_format
        # ignore_unknown_fields: OTLP/JSON producers occasionally add
        # forward-compat keys; tolerate them rather than 400 the whole batch.
        _json_format.Parse(
            pb_data.decode("utf-8") if isinstance(pb_data, (bytes, bytearray)) else pb_data,
            proto_msg,
            ignore_unknown_fields=True,
        )
    else:
        proto_msg.ParseFromString(pb_data)
    return proto_msg


def _otlp_service_name_to_agent_type(service_name):
    """Map an OTLP resource ``service.name`` onto a ClawScope ``agent_type``.

    OpenLLMetry-instrumented apps ("bring your own agent") set
    ``service.name`` to their app name (the traceloop-sdk default is
    ``"unknown_service"`` but most apps override it, e.g.
    ``"my-langchain-app"``). Without this every foreign span defaulted to
    ``agent_type="openclaw"`` and mis-bucketed under the OpenClaw runtime
    filter. We instead:

      * keep ``"openclaw"`` for OpenClaw / ClawScope-known emitters (so existing
        OpenClaw OTLP flows are unchanged);
      * slugify any other name to ``[a-z0-9_]`` (``"my-langchain-app"`` →
        ``"my_langchain_app"``) so the app shows up as its OWN runtime/agent in
        the spans + ``/api/v1/*?runtime=`` (agent_type) views;
      * fall back to ``"custom"`` when ``service.name`` is absent or empty.

    Returns ``None`` to signal "no opinion" (caller keeps its own default) only
    when the input is not a string."""
    if service_name is None:
        return "custom"
    if not isinstance(service_name, str):
        return None
    raw = service_name.strip()
    if not raw:
        return "custom"
    low = raw.lower()
    # OpenClaw / ClawScope-known emitters stay 'openclaw' so we don't break the
    # existing OpenClaw OTLP path or leak it out of the OpenClaw runtime view.
    if low in ("openclaw", "clawscope", "clawscope-sync", "clawscope_sync",
               "openclaw-gateway", "openclaw_gateway", "unknown_service"):
        return "openclaw"
    import re as _re
    slug = _re.sub(r"[^a-z0-9_]+", "_", low).strip("_")
    return slug or "custom"


__version__ = "0.12.535"

# Extensions plugin host removed (local-only build): keep a no-op emit
# helper so any remaining call sites are harmless.
def _ext_emit(event, payload=None):
    pass  # noqa


app = Flask(
    __name__,
    static_folder=os.path.join(os.path.dirname(__file__), 'clawscope', 'static'),
    template_folder=os.path.join(os.path.dirname(__file__), 'clawscope', 'templates'),
)

# ── Cross-platform helpers ──────────────────────────────────────────────
import re as _re
import tempfile as _tempfile
import platform as _platform


# _grep_log_file, _tail_lines, _get_log_dirs moved to helpers/logs.py (re-exported above)


# _detect_host_hardware moved to helpers/hardware.py (re-exported above)


_CURRENT_PLATFORM = _platform.system().lower()
# ── End cross-platform helpers ──────────────────────────────────────────

# ── Configuration (auto-detected, overridable via CLI/env) ──────────────
MC_URL = os.environ.get("MC_URL", "")  # Optional Mission Control URL, empty = disabled
WORKSPACE = None
MEMORY_DIR = None
LOG_DIR = None
SESSIONS_DIR = None
USER_NAME = None
GATEWAY_URL = None  # e.g. http://localhost:18789
GATEWAY_TOKEN = None  # Bearer token for /tools/invoke
CET = timezone(timedelta(hours=1))
# SSE_MAX_SECONDS moved to helpers/streams.py (re-exported above)
# Stream-slot caps + state moved to helpers/streams.py (re-exported above)
# _active_brain_stream_clients moved to helpers/streams.py
EXTRA_SERVICES = []  # List of {'name': str, 'port': int} from --monitor-service flags

# ── Multi-Node Fleet Configuration ─────────────────────────────────────
FLEET_API_KEY = os.environ.get("CLAWSCOPE_FLEET_KEY", "")
FLEET_DB_PATH = None  # Set via CLI or auto-detected
FLEET_NODE_TIMEOUT = 300  # seconds before node is considered offline

# ── Budget & Alert Configuration ───────────────────────────────────────
_budget_paused = False
_budget_paused_at = 0
_budget_paused_reason = ""
_budget_alert_cooldowns = {}  # rule_id -> last_fired_timestamp
_AGENT_DOWN_SECONDS = 300  # 5 min with no OTLP data = agent down alert
_ALERTS_CONFIG_FILE = os.path.expanduser("~/.openclaw/clawscope-alerts.json")
_security_posture_hash = ""
# Token velocity alert thresholds (GH#313)
_VELOCITY_TOKENS_PER_2MIN = 10000  # tokens in any 2-minute window
_VELOCITY_CONSECUTIVE_TOOLS = 20  # consecutive tool calls without human turn
_VELOCITY_COST_PER_MIN = 0.10  # USD/min cost rate
# Error-spike alert thresholds (GH#954)
_ERROR_SPIKE_THRESHOLD = int(os.environ.get("ERROR_SPIKE_THRESHOLD", "3"))
_ERROR_SPIKE_WINDOW_SEC = int(os.environ.get("ERROR_SPIKE_WINDOW_SEC", "60"))

# ── OTLP Metrics Store ─────────────────────────────────────────────────
METRICS_FILE = None  # Set via CLI/env, defaults to {WORKSPACE}/.clawmetry-metrics.json
_metrics_lock = threading.Lock()
_otel_last_received = 0  # timestamp of last OTLP data received

metrics_store = {
    "tokens": [],  # [{timestamp, input, output, total, model, channel, provider}]
    "cost": [],  # [{timestamp, usd, model, channel, provider}]
    "runs": [],  # [{timestamp, duration_ms, model, channel}]
    "messages": [],  # [{timestamp, channel, outcome, duration_ms}]
    "webhooks": [],  # [{timestamp, channel, type}]
    "queues": [],  # [{timestamp, channel, depth}]
}
MAX_STORE_ENTRIES = 10_000
STORE_RETENTION_DAYS = 14


def _metrics_file_path():
    """Get the path to the metrics persistence file."""
    if METRICS_FILE:
        return METRICS_FILE
    if WORKSPACE:
        return os.path.join(WORKSPACE, ".clawmetry-metrics.json")
    return os.path.expanduser("~/.clawmetry-metrics.json")


def _load_metrics_from_disk():
    """Load persisted metrics on startup."""
    global metrics_store, _otel_last_received
    path = _metrics_file_path()
    if not os.path.exists(path):
        return
    try:
        with open(path, "r") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in metrics_store:
                if key in data and isinstance(data[key], list):
                    metrics_store[key] = data[key][-MAX_STORE_ENTRIES:]
            _otel_last_received = data.get("_last_received", 0)
        _expire_old_entries()
    except json.JSONDecodeError as e:
        print(f"[warn]  Warning: Failed to parse metrics file {path}: {e}")
        # Create backup of corrupted file
        backup_path = f"{path}.corrupted.{int(time.time())}"
        try:
            os.rename(path, backup_path)
            print(f"💾 Corrupted file backed up to {backup_path}")
        except OSError:
            pass
    except (IOError, OSError) as e:
        print(f"[warn]  Warning: Failed to read metrics file {path}: {e}")
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error loading metrics: {e}")


def _save_metrics_to_disk():
    """Persist metrics store to JSON file."""
    path = _metrics_file_path()
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        data = {}
        with _metrics_lock:
            for k in metrics_store:
                data[k] = list(metrics_store[k])
        data["_last_received"] = _otel_last_received
        data["_saved_at"] = time.time()
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[warn]  Warning: Failed to save metrics to {path}: {e}")
        if "No space left on device" in str(e):
            print("💾 Disk full! Consider cleaning up old files or expanding storage.")
    except json.JSONEncodeError as e:
        print(f"[warn]  Warning: Failed to serialize metrics data: {e}")
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error saving metrics: {e}")


def _expire_old_entries():
    """Remove entries older than STORE_RETENTION_DAYS."""
    cutoff = time.time() - (STORE_RETENTION_DAYS * 86400)
    with _metrics_lock:
        for key in metrics_store:
            metrics_store[key] = [
                e for e in metrics_store[key] if e.get("timestamp", 0) > cutoff
            ][-MAX_STORE_ENTRIES:]


def _add_metric(category, entry):
    """Add an entry to the metrics store (thread-safe)."""
    global _otel_last_received
    with _metrics_lock:
        metrics_store[category].append(entry)
        if len(metrics_store[category]) > MAX_STORE_ENTRIES:
            metrics_store[category] = metrics_store[category][-MAX_STORE_ENTRIES:]
        _otel_last_received = time.time()
    # Check budget on cost entries
    if category == "cost":
        try:
            _budget_check()
        except Exception:
            pass


def _metrics_flush_loop():
    """Background thread: save metrics to disk every 60 seconds."""
    while True:
        time.sleep(60)
        try:
            _expire_old_entries()
            _save_metrics_to_disk()
        except KeyboardInterrupt:
            print("📊 Metrics flush loop shutting down...")
            break
        except Exception as e:
            print(f"[warn]  Warning: Error in metrics flush loop: {e}")
            # Continue running despite errors


def _start_metrics_flush_thread():
    """Start the background metrics flush thread."""
    t = threading.Thread(target=_metrics_flush_loop, daemon=True)
    t.start()


def _has_otel_data():
    """Check if we have any OTLP metrics data."""
    return any(len(metrics_store[k]) > 0 for k in metrics_store)


# ── Multi-Node Fleet Database ───────────────────────────────────────────
import sqlite3 as _sqlite3

_fleet_db_lock = threading.Lock()


def _fleet_db_path():
    """Get path to the fleet SQLite database.

    Always uses ~/.clawscope/fleet.db, creating the directory if needed.
    The curl installer creates ~/.clawscope/ but we must not rely on that --
    this function is the authoritative path and ensures the dir exists.

    Falls back to a workspace-relative path when WORKSPACE is set (dev mode).
    """
    if FLEET_DB_PATH:
        return FLEET_DB_PATH
    if WORKSPACE:
        return os.path.join(WORKSPACE, ".clawmetry-fleet.db")
    # Always use ~/.clawscope/fleet.db -- create the dir if the installer
    # has not run yet or this is a fresh pip install without curl | bash.
    preferred_dir = os.path.expanduser("~/.clawscope")
    try:
        os.makedirs(preferred_dir, exist_ok=True)
    except OSError:
        pass  # makedirs failed (permissions?), fall through to legacy path
    if os.path.isdir(preferred_dir):
        return os.path.join(preferred_dir, "fleet.db")
    # Last resort: legacy flat file in home dir (pre-installer environments)
    return os.path.expanduser("~/.clawmetry-fleet.db")


def _fleet_db():
    """Get a SQLite connection to the fleet database."""
    path = _fleet_db_path()
    # Ensure parent directory exists (defence-in-depth: guards against callers
    # that bypass _fleet_init_db, and older code paths that skipped makedirs).
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    db = _sqlite3.connect(path, timeout=10)
    db.row_factory = _sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    return db


def _fleet_init_db():
    """Initialize fleet database tables."""
    path = _fleet_db_path()
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    db = _fleet_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS nodes (
            node_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            hostname TEXT,
            tags TEXT,
            api_key_hash TEXT,
            version TEXT,
            registered_at REAL,
            last_seen_at REAL,
            status TEXT DEFAULT 'unknown'
        );
        CREATE TABLE IF NOT EXISTS node_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL,
            timestamp REAL NOT NULL,
            metrics_json TEXT NOT NULL,
            FOREIGN KEY (node_id) REFERENCES nodes(node_id)
        );
        CREATE INDEX IF NOT EXISTS idx_node_metrics_node_ts
            ON node_metrics(node_id, timestamp DESC);
    """)
    db.close()


def _fleet_check_key(req):
    """Validate fleet API key from request header. Returns True if valid."""
    if not FLEET_API_KEY:
        return True  # No key configured = open (for dev/testing)
    key = req.headers.get("X-Fleet-Key", "")
    return hmac.compare_digest(key, FLEET_API_KEY)


def _fleet_update_statuses():
    """Update node statuses based on last_seen_at."""
    cutoff = time.time() - FLEET_NODE_TIMEOUT
    with _fleet_db_lock:
        db = _fleet_db()
        db.execute(
            "UPDATE nodes SET status = 'offline' WHERE last_seen_at < ? AND status != 'offline'",
            (cutoff,),
        )
        db.commit()
        db.close()


def _fleet_prune_metrics():
    """Remove metrics older than 7 days."""
    cutoff = time.time() - (7 * 86400)
    with _fleet_db_lock:
        db = _fleet_db()
        db.execute("DELETE FROM node_metrics WHERE timestamp < ?", (cutoff,))
        db.commit()
        db.close()


def _fleet_maintenance_loop():
    """Background thread: update statuses and prune old metrics."""
    while True:
        time.sleep(300)  # every 5 minutes
        try:
            _fleet_update_statuses()
            _fleet_prune_metrics()
        except Exception as e:
            print(f"Warning: Fleet maintenance error: {e}")


def _start_fleet_maintenance_thread():
    """Start the background fleet maintenance thread."""
    t = threading.Thread(target=_fleet_maintenance_loop, daemon=True)
    t.start()


# ── Budget & Alert Database ────────────────────────────────────────────


def _budget_init_db():
    """Initialize budget and alert tables in the fleet database."""
    db = _fleet_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS budget_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alert_rules (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            threshold REAL NOT NULL,
            channels TEXT NOT NULL,
            cooldown_min INTEGER DEFAULT 30,
            enabled INTEGER DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alert_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT,
            type TEXT NOT NULL,
            message TEXT NOT NULL,
            channel TEXT NOT NULL,
            fired_at REAL NOT NULL,
            acknowledged INTEGER DEFAULT 0,
            ack_at REAL,
            FOREIGN KEY (rule_id) REFERENCES alert_rules(id)
        );
        CREATE INDEX IF NOT EXISTS idx_alert_history_fired
            ON alert_history(fired_at DESC);
        CREATE INDEX IF NOT EXISTS idx_alert_history_rule
            ON alert_history(rule_id, fired_at DESC);
    """)
    db.close()


def _get_budget_config():
    """Get all budget config as a dict."""
    defaults = {
        "daily_limit": 0,
        "weekly_limit": 0,
        "monthly_limit": 0,
        "auto_pause_enabled": False,
        "auto_pause_threshold_pct": 100,
        "auto_pause_threshold_usd": 0,
        "auto_pause_action": "pause",
        "warning_threshold_pct": 80,
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        # Issue #555 Phase 1 — hard budget cap. Distinct from
        # ``*_limit`` (soft, warning-thresholded). When ``*_cap_usd`` is
        # > 0 and current spend meets/exceeds it, ``_is_over_cap()``
        # returns True and the dashboard banner shows the resume CTA.
        # ``session_cap_usd`` is accepted now and consumed by per-session
        # accounting in Phase 2.
        "daily_cap_usd": 0.0,
        "monthly_cap_usd": 0.0,
        "session_cap_usd": 0.0,
    }
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute("SELECT key, value FROM budget_config").fetchall()
            db.close()
        for row in rows:
            k = row["key"]
            v = row["value"]
            if k in defaults:
                if isinstance(defaults[k], bool):
                    defaults[k] = v.lower() in ("true", "1", "yes")
                elif isinstance(defaults[k], (int, float)):
                    try:
                        defaults[k] = float(v)
                    except ValueError:
                        pass
                else:
                    defaults[k] = v
    except Exception:
        pass
    return defaults


def _set_budget_config(updates):
    """Update budget config keys."""
    now = time.time()
    with _fleet_db_lock:
        db = _fleet_db()
        for k, v in updates.items():
            db.execute(
                "INSERT OR REPLACE INTO budget_config (key, value, updated_at) VALUES (?, ?, ?)",
                (k, str(v), now),
            )
        db.commit()
        db.close()


def _default_alerts_webhook_config():
    return {
        "webhook_url": "",
        "slack_webhook_url": "",
        "discord_webhook_url": "",
        "cost_spike_alerts": True,
        "agent_error_rate_alerts": True,
        "security_posture_changes": True,
    }


def _load_alerts_webhook_config():
    cfg = _default_alerts_webhook_config()
    try:
        if os.path.exists(_ALERTS_CONFIG_FILE):
            with open(_ALERTS_CONFIG_FILE, "r") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in cfg:
                    if k in data:
                        cfg[k] = data[k]
    except Exception:
        pass
    return cfg


def _save_alerts_webhook_config(updates):
    cfg = _load_alerts_webhook_config()
    for k in cfg:
        if k in updates:
            cfg[k] = updates[k]
    try:
        os.makedirs(os.path.dirname(_ALERTS_CONFIG_FILE), exist_ok=True)
        with open(_ALERTS_CONFIG_FILE, "w") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass
    return cfg


def _should_send_webhook_for_type(alert_type):
    cfg = _load_alerts_webhook_config()
    if alert_type in (
        "cost_spike",
        "daily_threshold_breached",
        "weekly_threshold_breached",
    ):
        return bool(cfg.get("cost_spike_alerts", True))
    if alert_type == "agent_error_rate":
        return bool(cfg.get("agent_error_rate_alerts", True))
    if alert_type == "security_posture_change":
        return bool(cfg.get("security_posture_changes", True))
    return True


def _dispatch_configured_webhooks(alert_type, payload):
    if not _should_send_webhook_for_type(alert_type):
        return
    cfg = _load_alerts_webhook_config()
    generic_url = str(cfg.get("webhook_url", "")).strip()
    slack_url = str(cfg.get("slack_webhook_url", "")).strip()
    discord_url = str(cfg.get("discord_webhook_url", "")).strip()
    if generic_url:
        _send_webhook_alert(generic_url, payload, payload_type="generic")
    if slack_url:
        _send_webhook_alert(slack_url, payload, payload_type="slack")
    if discord_url:
        _send_webhook_alert(discord_url, payload, payload_type="discord")


# ── DuckDB cost fallback (issue #1404) ────────────────────────────────
# OTLP is the *cheap* aggregation path: ``metrics_store["cost"]`` is a
# pre-summed in-process buffer the evaluator reads in O(N) without touching
# DuckDB. But the typical OSS install never wires an OTLP exporter (it's
# explicitly optional — ``pip install clawscope[otel]`` is opt-in), so on
# the vast majority of nodes that buffer stays empty and threshold rules
# silently never fire on real spend.
#
# This helper recomputes daily/weekly/monthly spend by aggregating the
# billable-turn rows the sync daemon already persists into DuckDB. We only
# invoke it when OTLP is empty/stale (see ``_otel_cost_is_fresh``) so
# OTLP-fed installs keep their fast path.
_OTLP_FRESH_WINDOW_SEC = 300  # 5 min — matches AGENT_DOWN threshold


def _otel_cost_is_fresh(since_ts: float) -> bool:
    """True iff ``metrics_store['cost']`` has at least one entry timestamped
    within the last ``_OTLP_FRESH_WINDOW_SEC`` seconds (i.e. an OTLP exporter
    is actively pushing cost data). When False, the evaluator falls back to
    DuckDB so threshold rules can still fire on real OpenClaw spend.

    ``since_ts`` is the earliest period start we care about (e.g. today_start
    for daily rules). Even one fresh OTLP row covering the period means the
    in-memory buffer is the source of truth — DuckDB fallback is unnecessary.
    """
    cutoff = time.time() - _OTLP_FRESH_WINDOW_SEC
    with _metrics_lock:
        for entry in metrics_store["cost"]:
            ts = entry.get("timestamp", 0)
            if ts >= cutoff and ts >= since_ts:
                return True
    return False


def _duckdb_cost_since(since_iso: str) -> float:
    """Sum billable-turn USD over the ``events`` table since ``since_iso``.

    Reuses the v3-aware helpers from ``clawscope.local_store`` so every
    OpenClaw envelope shape (Anthropic-SDK ``message``, v3 ``assistant``,
    ``subagent:assistant``, slim ``model.completed``) is covered. Never
    raises — returns 0.0 on any error so the evaluator still gets a number.

    Issue #1404: without this, ~99% of OSS installs see a zero spend metric
    inside the alert evaluator and no real-spend rule ever fires.

    Issue #1453: route through the daemon-proxy (memory
    ``feedback_daemon_proxy_pattern.md``) so /api/budget/status doesn't
    block on the daemon's exclusive DuckDB writer lock under the standard
    launchd/systemd install. Direct ``get_store()`` was taking 2.5 s per
    call on a real install with sync daemon writing — three calls (daily /
    weekly / monthly) compounded to 7-10 s p50 for the endpoint, stalling
    the Budget panel on every dashboard load. Fall back to a read-only
    direct open for single-process boots (tests, dev mode) where the
    daemon proxy isn't running.
    """
    # 1. Daemon-proxy fast path — cross-process HTTP call into the sync
    #    daemon's local_server, which holds the DuckDB writer lock. Returns
    #    None when the daemon isn't discoverable (single-process boot).
    rows = None
    try:
        from routes.local_query import local_store_via_daemon
        rows = local_store_via_daemon("query_aggregates", since=since_iso)
    except Exception:
        rows = None
    # 2. Read-only direct fallback — tests, dev mode, daemon-down boots.
    if rows is None:
        try:
            from clawscope import local_store
            store = local_store.get_store(read_only=True)
            rows = store.query_aggregates(since=since_iso)
        except Exception:
            return 0.0
    total = 0.0
    for r in rows or []:
        try:
            total += float(r.get("cost_usd") or 0)
        except (TypeError, ValueError):
            continue
    return total


def _get_budget_status():
    """Calculate current spending vs budget limits.

    Priority order (issue #1404 fix):
      1. If OTLP cost is fresh (any entry within the last 5 min that also
         falls inside the daily window), use ``metrics_store['cost']``.
      2. Else, fall back to a DuckDB aggregate over ``events.cost_usd`` for
         the same time windows. Installs without an OTLP exporter (the
         common case) finally get a real ``daily_spent`` number — threshold
         rules can fire on real spend instead of silently never tripping.
    """
    global _budget_paused, _budget_paused_at, _budget_paused_reason
    config = _get_budget_config()
    now = time.time()
    today_start = (
        datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )
    week_start = (
        (datetime.now() - timedelta(days=datetime.now().weekday()))
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    month_start = (
        datetime.now()
        .replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )

    daily_spent = 0.0
    weekly_spent = 0.0
    monthly_spent = 0.0
    cost_source = "otlp"

    with _metrics_lock:
        for entry in metrics_store["cost"]:
            ts = entry.get("timestamp", 0)
            usd = entry.get("usd", 0)
            if ts >= month_start:
                monthly_spent += usd
                if ts >= week_start:
                    weekly_spent += usd
                    if ts >= today_start:
                        daily_spent += usd

    # Issue #1404: when no OTLP exporter is wired (the common OSS case), the
    # in-memory buffer above stays empty and ``daily_spent`` is locked at 0
    # — alert threshold rules then NEVER fire on real spend. Detect that
    # state (no fresh OTLP row covering the daily window) and recompute
    # from DuckDB, which the sync daemon populates for every OpenClaw turn
    # regardless of OTLP configuration.
    if daily_spent == 0.0 and not _otel_cost_is_fresh(today_start):
        try:
            daily_iso   = datetime.fromtimestamp(today_start, tz=timezone.utc).isoformat()
            weekly_iso  = datetime.fromtimestamp(week_start,  tz=timezone.utc).isoformat()
            monthly_iso = datetime.fromtimestamp(month_start, tz=timezone.utc).isoformat()
            duck_daily   = _duckdb_cost_since(daily_iso)
            duck_weekly  = _duckdb_cost_since(weekly_iso)
            duck_monthly = _duckdb_cost_since(monthly_iso)
            # Only switch sources when DuckDB has *something* to report.
            # An empty store on a brand-new install should look the same as
            # an empty OTLP buffer (daily_spent=0), not crash the evaluator.
            if duck_monthly > 0 or duck_weekly > 0 or duck_daily > 0:
                daily_spent   = duck_daily
                weekly_spent  = duck_weekly
                monthly_spent = duck_monthly
                cost_source = "duckdb"
        except Exception:
            # Never crash the budget path — graceful fallback per CLAUDE.md.
            pass

    daily_limit = config.get("daily_limit", 0)
    weekly_limit = config.get("weekly_limit", 0)
    monthly_limit = config.get("monthly_limit", 0)

    return {
        "daily_spent": round(daily_spent, 4),
        "weekly_spent": round(weekly_spent, 4),
        "monthly_spent": round(monthly_spent, 4),
        "daily_limit": daily_limit,
        "weekly_limit": weekly_limit,
        "monthly_limit": monthly_limit,
        "daily_pct": round(
            (daily_spent / daily_limit * 100) if daily_limit > 0 else 0, 1
        ),
        "weekly_pct": round(
            (weekly_spent / weekly_limit * 100) if weekly_limit > 0 else 0, 1
        ),
        "monthly_pct": round(
            (monthly_spent / monthly_limit * 100) if monthly_limit > 0 else 0, 1
        ),
        "paused": _budget_paused,
        "paused_at": _budget_paused_at,
        "paused_reason": _budget_paused_reason,
        "auto_pause_enabled": config.get("auto_pause_enabled", False),
        "auto_pause_threshold_usd": config.get("auto_pause_threshold_usd", 0),
        "auto_pause_action": config.get("auto_pause_action", "pause"),
        "warning_threshold_pct": config.get("warning_threshold_pct", 80),
        # Issue #1404: surface which path computed daily_spent so the alerts
        # accuracy harness can verify the DuckDB fallback fired on no-OTLP
        # installs. "otlp" = metrics_store buffer (fast), "duckdb" = events
        # aggregate fallback. Both are accurate; the field is for diagnostics.
        "cost_source": cost_source,
    }


# ── Hard budget cap (issue #555 — Phase 1) ─────────────────────────────
#
# ``_is_over_cap(scope)`` compares the configured ``<scope>_cap_usd`` against
# the matching spend bucket from ``_get_budget_status()``. Scopes:
#   - "daily"   → ``daily_cap_usd``   vs ``daily_spent``
#   - "monthly" → ``monthly_cap_usd`` vs ``monthly_spent``
# Per-session accounting (``session_cap_usd`` vs running session spend)
# lands in Phase 2 alongside the gateway-RPC pause path.
#
# Returns ``(tripped: bool, info: dict)``. ``info`` always includes ``cap``
# and ``spent`` so callers can render a banner like "$10.50 of $10 cap".
# A cap of ``0`` or missing/non-numeric value is treated as "no cap
# configured" and returns ``(False, ...)`` — never trip on the default.
def _is_over_cap(scope: str):
    """Return whether the configured cap for ``scope`` has been hit.

    Phase 1: ``daily`` and ``monthly`` scopes only. ``session`` is
    accepted to keep the API stable (returns ``(False, ...)``) so the
    Phase 2 per-session work doesn't need a signature change.
    """
    scope = (scope or "").strip().lower()
    if scope not in ("daily", "monthly", "session"):
        return False, {"scope": scope, "cap": 0.0, "spent": 0.0,
                       "error": "unknown scope"}
    try:
        cfg = _get_budget_config()
        status = _get_budget_status()
    except Exception:
        # Never crash the budget check — fall back to "not over cap".
        return False, {"scope": scope, "cap": 0.0, "spent": 0.0}
    try:
        cap = float(cfg.get(f"{scope}_cap_usd", 0) or 0)
    except (TypeError, ValueError):
        cap = 0.0
    if scope == "session":
        # Phase 2: aggregate per-session spend from the sessions table.
        # For now we don't have a per-session running total wired into
        # the budget path, so return False with the cap echoed back.
        return False, {"scope": "session", "cap": cap, "spent": 0.0}
    spent = float(status.get(f"{scope}_spent", 0) or 0)
    if cap <= 0:
        # 0 (or unset) means "no cap configured" — never trip.
        return False, {"scope": scope, "cap": 0.0, "spent": spent}
    return spent >= cap, {"scope": scope, "cap": cap, "spent": spent}


# ── Pro-tier gate (issue #1168) ────────────────────────────────────────
#
# Per-agent budget LIMITS are OSS table-stakes (cost control). Per-agent
# alert DISPATCH (Telegram/Slack) is the Cloud-Pro value-add — see
# ``project_alerts_pro_feature.md``: Alerts Center is Cloud-Pro, OSS sees
# a soft paywall, Cloud-Free sees an upgrade CTA. Centralised here so the
# rule is applied consistently from any per-feature dispatch path.
#
# Liveness rule used by the OSS daemon (no async cloud RPC at fire-time):
#   * No ``cm_`` token on disk           → OSS-only           → NOT pro
#   * Has ``cm_`` token + cached plan="cloud_pro"|"pro"|"trial" → pro
#   * Has ``cm_`` token but no cached plan, or plan="free"     → NOT pro
#
# The cached plan is populated by the cloud-CTA status route the dashboard
# already polls; we read it best-effort and fall back to the conservative
# "not pro" answer so we never accidentally fire paid dispatch on a free
# node. This means Cloud-Free users see the same paywall OSS users do
# until they upgrade, which matches the strategic split.
def _is_pro_user():
    """Best-effort, fail-closed Pro check used to gate paid dispatch.

    Returns True only when both signals are present:
      1. ``cm_`` cloud token resolvable on disk (user is paired), and
      2. The cached plan tier is one of ``cloud_pro`` / ``pro`` / ``trial``.

    Any failure (no token, missing cache, exception) returns False so we
    never leak a Cloud-Pro dispatch path onto a free / OSS-only node.
    """
    try:
        token = _read_cloud_token() or ""
    except Exception:
        token = ""
    if not isinstance(token, str) or not token.startswith("cm_"):
        return False
    # Best-effort plan cache lookup. Populated by the cloud-CTA status
    # route on each /api/cloud-cta/status hit (see routes/overview.py).
    plan = ""
    try:
        cache = globals().get("_cloud_plan_cache") or {}
        plan = str(cache.get("plan") or "").strip().lower()
    except Exception:
        plan = ""
    if plan in ("cloud_pro", "pro", "trial"):
        return True
    return False


# ── Auto-pause Pro gate (issue #1169) ───────────────────────────────────
# Auto-pause-on-100% (a hard kill switch on the gateway) is a Cloud-Pro
# feature, not OSS table-stakes. OSS / Cloud-Free nodes still see the
# in-app budget banner + alert-history row when limits trip, but the
# gateway-stop fan-out is gated. This keeps the warning-only path free
# (a useful teaser) without giving away the FinOps-grade enforcement
# story enterprises pay for. ``_pause_gateway()`` itself is still safe
# to call from manual buttons (``/api/budget/pause``); this gate only
# guards the *automatic* trip wires inside ``_budget_check`` and the
# alert-daemon sweep.


def _auto_pause_allowed():
    """Fail-closed gate for *automatic* gateway pause.

    Returns True only for Cloud-Pro users. Manual pause buttons bypass
    this gate (the user already made the call). Failures default to
    False so a flaky cache never leaks a paid enforcement path onto a
    free node.
    """
    try:
        return bool(_is_pro_user())
    except Exception:
        return False


# ── Per-agent budgets (issue #951) ─────────────────────────────────────
#
# Per-agent overrides live in the DuckDB ``agent_budgets`` table (see
# ``clawscope/local_store.py``) so they survive process restarts and ride
# the same heartbeat-piggyback relay as the rest of the local store.
# ``_get_agent_budget`` returns ``None`` when no override is present —
# callers fall back to the global ``daily_limit`` / ``monthly_limit``.
#
# Tiered alerts: the in-memory ``_budget_agent_tier_state`` dict tracks
# {(agent_id, period): "warning" | "critical" | None} for the *current*
# period bucket (today / this month). Once we fire a warning we don't fire
# it again until the period resets; once we fire critical we never
# re-fire warning for the same period. This is the dedup contract the
# spec asks for: same threshold, same period, same agent → one alert.


# (agent_id, period, period_key) -> tier last fired. period_key is the
# date string for the current bucket so the slot auto-resets at midnight /
# month-start without an explicit cron.
_budget_agent_tier_state: dict[tuple, str] = {}


def _get_agent_budget(agent_id):
    """Read one per-agent budget override from the local store. Returns
    ``None`` when the local store isn't available or the agent has no
    override row — callers fall back to global limits."""
    if not agent_id:
        return None
    try:
        from clawscope import local_store

        store = local_store.get_store()
        return store.get_agent_budget(agent_id)
    except Exception:
        return None


def _list_agent_budgets():
    """Return all per-agent overrides as a list. Returns [] on any error."""
    try:
        from clawscope import local_store

        store = local_store.get_store()
        return store.query_agent_budgets(limit=500)
    except Exception:
        return []


def _set_agent_budget(agent_id, daily_limit_usd=None, monthly_limit_usd=None):
    """Write a per-agent override row. Returns True on success."""
    if not agent_id:
        return False
    try:
        from clawscope import local_store

        store = local_store.get_store()
        store.set_agent_budget(
            agent_id,
            daily_limit_usd=daily_limit_usd,
            monthly_limit_usd=monthly_limit_usd,
        )
        return True
    except Exception:
        return False


def _delete_agent_budget(agent_id):
    """Remove a per-agent override row. Returns 1 on delete, 0 when missing."""
    if not agent_id:
        return 0
    try:
        from clawscope import local_store

        store = local_store.get_store()
        return store.delete_agent_budget(agent_id)
    except Exception:
        return 0


def _agent_spend_for_period(agent_id, period_start):
    """Sum cost-store USD entries for one agent since ``period_start``.

    Cost entries written without an ``agent`` key default to ``"main"``,
    matching how the rest of the dashboard names the primary agent."""
    total = 0.0
    with _metrics_lock:
        for entry in metrics_store["cost"]:
            ts = entry.get("timestamp", 0)
            if ts < period_start:
                continue
            ent_agent = entry.get("agent", "main") or "main"
            if ent_agent != agent_id:
                continue
            total += float(entry.get("usd", 0) or 0)
    return total


def _period_bounds():
    """Return (today_start_ts, today_key, month_start_ts, month_key)."""
    now_dt = datetime.now()
    today_start = now_dt.replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()
    today_key = now_dt.strftime("%Y-%m-%d")
    month_start = now_dt.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    ).timestamp()
    month_key = now_dt.strftime("%Y-%m")
    return today_start, today_key, month_start, month_key


def _get_agent_budget_status(agent_id):
    """Return per-agent budget status dict for the API. Combines per-agent
    override (when present) with global fallback and current MTD/daily
    spend. Always returns a populated dict — never ``None``."""
    config = _get_budget_config()
    override = _get_agent_budget(agent_id) or {}
    today_start, _, month_start, _ = _period_bounds()
    daily_spent = _agent_spend_for_period(agent_id, today_start)
    monthly_spent = _agent_spend_for_period(agent_id, month_start)

    def _effective(override_val, global_key):
        if override_val is not None and override_val > 0:
            return float(override_val), "agent"
        gv = config.get(global_key, 0) or 0
        try:
            gv = float(gv)
        except (TypeError, ValueError):
            gv = 0.0
        return gv, ("global" if gv > 0 else "none")

    daily_limit, daily_source = _effective(
        override.get("daily_limit_usd"), "daily_limit"
    )
    monthly_limit, monthly_source = _effective(
        override.get("monthly_limit_usd"), "monthly_limit"
    )

    def _pct(spent, limit):
        return round((spent / limit * 100), 1) if limit > 0 else 0.0

    def _status(pct):
        if pct >= 100:
            return "critical"
        if pct >= 80:
            return "warning"
        if pct >= 50:
            return "ok"
        return "ok"

    daily_pct = _pct(daily_spent, daily_limit)
    monthly_pct = _pct(monthly_spent, monthly_limit)
    overall_pct = max(daily_pct, monthly_pct)

    return {
        "agent_id": agent_id,
        "daily_limit": daily_limit,
        "daily_limit_usd": daily_limit,
        "daily_limit_source": daily_source,
        "daily_spent": round(daily_spent, 4),
        "daily_pct": daily_pct,
        "monthly_limit": monthly_limit,
        "monthly_limit_usd": monthly_limit,
        "monthly_limit_source": monthly_source,
        "monthly_spent": round(monthly_spent, 4),
        "mtd_spend": round(monthly_spent, 4),
        "monthly_pct": monthly_pct,
        "status": _status(overall_pct),
        "has_override": bool(override),
    }


def _budget_check_for_agent(agent_id, *, auto_pause_enabled=None,
                            warning_pct=80, pause_pct=100):
    """Tiered-alert check for one agent. Honours dedup-per-period-per-tier.

    Returns True when a critical (100%) breach fired AND auto-pause is
    enabled — caller (``_budget_check``) treats that as a signal to pause
    the gateway. Returns False otherwise."""
    global _budget_agent_tier_state
    override = _get_agent_budget(agent_id)
    if not override:
        return False
    config = _get_budget_config()
    if auto_pause_enabled is None:
        auto_pause_enabled = config.get("auto_pause_enabled", False)
    today_start, today_key, month_start, month_key = _period_bounds()
    pause_triggered = False

    # Issue #1168: per-agent LIMITS are OSS table-stakes, but per-agent
    # Telegram dispatch is a Cloud-Pro feature. OSS / Cloud-Free nodes
    # still get the in-app banner + history row (so the user sees the
    # breach and the bar paints red), they just don't get the paid
    # Telegram fan-out. The UI surfaces an inline "Upgrade for Telegram
    # alerts" link on the per-agent panel.
    _pro = False
    try:
        _pro = bool(_is_pro_user())
    except Exception:
        _pro = False
    _agent_alert_channels = ["banner", "telegram"] if _pro else ["banner"]

    for period, period_start, period_key, override_key, global_key in (
        ("daily", today_start, today_key, "daily_limit_usd", "daily_limit"),
        ("monthly", month_start, month_key, "monthly_limit_usd", "monthly_limit"),
    ):
        limit = override.get(override_key)
        if limit is None or limit <= 0:
            # Fall back to global limit for this period if not overridden.
            try:
                limit = float(config.get(global_key, 0) or 0)
            except (TypeError, ValueError):
                limit = 0.0
            if limit <= 0:
                continue
        spent = _agent_spend_for_period(agent_id, period_start)
        pct = (spent / limit * 100) if limit > 0 else 0
        slot_key = (agent_id, period, period_key)
        prior_tier = _budget_agent_tier_state.get(slot_key)

        # Critical (>=100%) — supersedes warning. Dedup: once per period.
        if pct >= pause_pct:
            if prior_tier != "critical":
                _budget_agent_tier_state[slot_key] = "critical"
                _fire_alert(
                    rule_id=f"budget_agent_{agent_id}_{period}_critical_{period_key}",
                    alert_type="budget.critical",
                    message=(
                        f"BUDGET CRITICAL: agent '{agent_id}' {period} spend "
                        f"${spent:.2f} of ${limit:.2f} (100%) limit"
                    ),
                    channels=_agent_alert_channels,
                )
                if auto_pause_enabled:
                    pause_triggered = True
            continue

        # Warning (>=80% but <100%). Dedup: only fire when crossing from
        # nothing → warning (don't fire if already at critical, can't
        # happen here since we continued above, but defensive).
        if pct >= warning_pct:
            if prior_tier not in ("warning", "critical"):
                _budget_agent_tier_state[slot_key] = "warning"
                _fire_alert(
                    rule_id=f"budget_agent_{agent_id}_{period}_warning_{period_key}",
                    alert_type="budget.warning",
                    message=(
                        f"Budget warning: agent '{agent_id}' {period} spend "
                        f"${spent:.2f} is {pct:.0f}% of ${limit:.2f} limit"
                    ),
                    channels=_agent_alert_channels,
                )

    return pause_triggered


def _budget_check():
    """Check budget limits and fire alerts/auto-pause if needed."""
    global _budget_paused, _budget_paused_at, _budget_paused_reason
    if _budget_paused:
        return
    now = time.time()
    config = _get_budget_config()
    status = _get_budget_status()
    warning_pct = config.get("warning_threshold_pct", 80)
    pause_pct = config.get("auto_pause_threshold_pct", 100)

    # ── Per-agent budgets first (issue #951) ────────────────────────────
    # We collect the unique set of agents that have either spent something
    # in the cost store today/this-month OR have an override configured.
    # Either source can trip a tier, so we union them.
    agents_to_check = set()
    try:
        for ov in _list_agent_budgets():
            aid = ov.get("agent_id")
            if aid:
                agents_to_check.add(aid)
    except Exception:
        pass
    try:
        with _metrics_lock:
            for entry in metrics_store["cost"]:
                agents_to_check.add(entry.get("agent", "main") or "main")
    except Exception:
        pass
    # Issue #1169: auto-pause is a Cloud-Pro feature. Free / OSS users
    # still get the breach alert (banner + history row) via the regular
    # tier-check, but the gateway-stop fan-out is gated. We force
    # ``auto_pause_enabled=False`` into the per-agent check so it never
    # returns the "pause" signal, then re-fire a single banner alert
    # with an upsell message so the user knows enforcement is paused.
    _auto_pause_cfg = bool(config.get("auto_pause_enabled", False))
    _auto_pause_ok = _auto_pause_allowed() if _auto_pause_cfg else True
    for agent_id in agents_to_check:
        try:
            if _budget_check_for_agent(
                agent_id,
                auto_pause_enabled=_auto_pause_cfg and _auto_pause_ok,
                warning_pct=warning_pct,
                pause_pct=pause_pct,
            ):
                _budget_paused = True
                _budget_paused_at = time.time()
                _budget_paused_reason = (
                    f"Agent '{agent_id}' budget exceeded; gateway paused."
                )
                _pause_gateway()
                return
        except Exception:
            # Never let one agent's check kill the whole sweep.
            continue
    if _auto_pause_cfg and not _auto_pause_ok:
        # Surface the gate so the user understands why enforcement did
        # not fire even though their toggle is on. Banner-only; no
        # Telegram fan-out (that is also Pro).
        _fire_alert(
            rule_id="budget_autopause_pro_required",
            alert_type="budget.upsell",
            message=(
                "Auto-pause is a Cloud Pro feature. Budget breaches "
                "still alert here, but the gateway will keep running "
                "until you upgrade. Start a 7-day free trial at "
                "https://app.clawmetry.com/upgrade"
            ),
            channels=["banner"],
        )

    # Check each period (global)
    for period in ["daily", "weekly", "monthly"]:
        limit = config.get(f"{period}_limit", 0)
        if limit <= 0:
            continue
        spent = status[f"{period}_spent"]
        pct = (spent / limit * 100) if limit > 0 else 0

        if period in ("daily", "weekly") and spent >= limit:
            rule_id = f"webhook_{period}_threshold_breached"
            last_fired = _budget_alert_cooldowns.get(rule_id, 0)
            if now - last_fired >= 900:
                _budget_alert_cooldowns[rule_id] = now
                _dispatch_configured_webhooks(
                    f"{period}_threshold_breached",
                    {
                        "type": f"{period}_threshold_breached",
                        "agent": "main",
                        "cost_usd": round(spent, 4),
                        "threshold": round(limit, 4),
                        "timestamp": now,
                        "message": f"{period.capitalize()} cost threshold breached: ${spent:.2f} / ${limit:.2f}",
                    },
                )

        # Warning alert
        if pct >= warning_pct and pct < pause_pct:
            _fire_alert(
                rule_id=f"budget_{period}_warning",
                alert_type="threshold",
                message=f"Budget warning: {period} spending ${spent:.2f} is {pct:.0f}% of ${limit:.2f} limit",
                channels=["banner", "telegram"],
            )

        # Auto-pause (issue #1169: Pro-gated; Free users still get the
        # banner alert, but the gateway is left running.)
        if pct >= pause_pct and config.get("auto_pause_enabled", False):
            if not _auto_pause_ok:
                _fire_alert(
                    rule_id=f"budget_{period}_exceeded_upsell",
                    alert_type="budget.upsell",
                    message=(
                        f"BUDGET EXCEEDED: {period} spending ${spent:.2f} "
                        f"is over ${limit:.2f}. Auto-pause is a Cloud Pro "
                        f"feature. Start a 7-day free trial at "
                        f"https://app.clawmetry.com/upgrade"
                    ),
                    channels=["banner"],
                )
                continue
            _budget_paused = True
            _budget_paused_at = time.time()
            _budget_paused_reason = (
                f"{period.capitalize()} budget exceeded: ${spent:.2f} / ${limit:.2f}"
            )
            _fire_alert(
                rule_id=f"budget_{period}_exceeded",
                alert_type="threshold",
                message=f"BUDGET EXCEEDED: {period} spending ${spent:.2f} exceeds ${limit:.2f} limit. Gateway paused.",
                channels=["banner", "telegram"],
            )
            _pause_gateway()
            return


def _pause_gateway():
    """Attempt to pause the OpenClaw gateway."""
    # Try gateway stop command
    try:
        subprocess.run(["openclaw", "gateway", "stop"], timeout=10, capture_output=True)
        return
    except (FileNotFoundError, subprocess.TimeoutExpired, subprocess.SubprocessError):
        pass
    # Fallback: SIGTERM to gateway process (Unix only)
    # Note: SIGSTOP (19) freezes process indefinitely with TCP held open.
    if sys.platform != 'win32':
        try:
            result = subprocess.run(
                ["pgrep", "-f", "openclaw-gateway"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            for pid in result.stdout.strip().split("\n"):
                pid = pid.strip()
                if pid:
                    os.kill(int(pid), 15)  # SIGTERM
                    return
        except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
            pass  # process gone or can't access


def _resume_gateway():
    """Resume the OpenClaw gateway after budget pause."""
    global _budget_paused, _budget_paused_at, _budget_paused_reason
    # Try gateway start command
    try:
        subprocess.run(
            ["openclaw", "gateway", "start"], timeout=10, capture_output=True
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, subprocess.SubprocessError):
        pass
    # Also try SIGCONT (Unix only)
    if sys.platform != "win32":
        try:
            result = subprocess.run(
                ["pgrep", "-f", "openclaw-gateway"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            for pid in result.stdout.strip().split("\n"):
                pid = pid.strip()
                if pid:
                    os.kill(int(pid), 18)  # SIGCONT
        except Exception:
            pass
    _budget_paused = False
    _budget_paused_at = 0
    _budget_paused_reason = ""


def _fire_alert(rule_id, alert_type, message, channels=None):
    """Fire an alert with cooldown check."""
    global _budget_alert_cooldowns
    now = time.time()

    # Check cooldown (default 30 min for budget alerts)
    cooldown_sec = 1800
    last_fired = _budget_alert_cooldowns.get(rule_id, 0)
    if now - last_fired < cooldown_sec:
        return

    _budget_alert_cooldowns[rule_id] = now

    # Save to alert history
    if channels is None:
        channels = ["banner"]
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            for ch in channels:
                db.execute(
                    "INSERT INTO alert_history (rule_id, type, message, channel, fired_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (rule_id, alert_type, message, ch, now),
                )
            db.commit()
            db.close()
    except Exception as e:
        print(f"Warning: Failed to save alert history: {e}")

    # Send to channels
    for ch in channels:
        if ch == "telegram":
            _send_telegram_alert(message)
        elif ch == "webhook":
            pass  # webhook sending handled by custom alert rules


def _send_telegram_alert(message):
    """Send alert via direct Telegram API (preferred) or gateway fallback."""
    # Try direct Telegram API first (using budget config)
    try:
        cfg = _get_budget_config()
        token = str(cfg.get("telegram_bot_token", "")).strip()
        chat_id = str(cfg.get("telegram_chat_id", "")).strip()
        if token and chat_id:
            import urllib.request

            url = f"https://api.telegram.org/bot{token}/sendMessage"
            payload = json.dumps(
                {
                    "chat_id": chat_id,
                    "text": f"[ClawScope Alert] {message}",
                    "parse_mode": "Markdown",
                }
            ).encode()
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=10)
            return
    except Exception as e:
        print(f"Warning: Direct Telegram alert failed: {e}")
    # Fallback: send through gateway
    try:
        _gw_invoke(
            "message",
            {
                "action": "send",
                "message": f"[ClawScope Alert] {message}",
            },
        )
    except Exception:
        pass


def _url_safe_for_external_request(url):
    """Return (ok, reason) for an outbound webhook URL.

    SSRF guard: a user-supplied webhook must reach an EXTERNAL service, never
    the cloud metadata endpoint (169.254.169.254), the local gateway, or any
    internal host. Rejects non-http(s) schemes and any host that resolves to a
    loopback / link-local / private / reserved / multicast / unspecified IP.
    """
    import ipaddress as _ip
    import socket as _socket
    from urllib.parse import urlparse as _urlparse
    try:
        p = _urlparse(url)
    except Exception:
        return False, "unparseable url"
    if p.scheme not in ("http", "https"):
        return False, "scheme must be http or https"
    host = p.hostname
    if not host:
        return False, "missing host"
    try:
        port = p.port or (443 if p.scheme == "https" else 80)
        infos = _socket.getaddrinfo(host, port, proto=_socket.IPPROTO_TCP)
    except Exception:
        return False, "dns resolution failed"
    for info in infos:
        ip = info[4][0]
        try:
            addr = _ip.ip_address(ip)
        except ValueError:
            return False, "unparseable resolved ip"
        if (addr.is_loopback or addr.is_link_local or addr.is_private
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified):
            return False, f"blocked internal address {ip}"
    return True, ""


def _send_webhook_alert(url, alert_data, payload_type="generic"):
    """Send alert to a webhook URL (generic JSON, Slack, or Discord)."""
    try:
        import urllib.request as _ur

        # SSRF guard: never POST a user-configured webhook at an internal target.
        _ok, _reason = _url_safe_for_external_request(url)
        if not _ok:
            try:
                app.logger.warning("webhook alert blocked (%s): %s", _reason, url)
            except Exception:
                pass
            return

        if payload_type == "discord":
            content = (
                alert_data.get("message")
                or f"[{alert_data.get('type', 'alert')}] cost=${alert_data.get('cost_usd', 0)} threshold=${alert_data.get('threshold', 0)}"
            )
            body = {"content": content}
        elif payload_type == "slack":
            text = (
                alert_data.get("message")
                or f"[{alert_data.get('type', 'alert')}] cost=${alert_data.get('cost_usd', 0)} threshold=${alert_data.get('threshold', 0)}"
            )
            body = {"text": text}
        else:
            body = alert_data
        payload = json.dumps(body).encode()
        req = _ur.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        _ur.urlopen(req, timeout=10)
    except Exception:
        pass


def _get_alert_rules():
    """Get all alert rules."""
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute(
                "SELECT * FROM alert_rules ORDER BY created_at DESC"
            ).fetchall()
            db.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _get_alert_history(limit=50):
    """Get recent alert history."""
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute(
                "SELECT * FROM alert_history ORDER BY fired_at DESC LIMIT ?", (limit,)
            ).fetchall()
            db.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _get_active_alerts():
    """Get unacknowledged alerts from last 24h."""
    cutoff = time.time() - 86400
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute(
                "SELECT * FROM alert_history WHERE acknowledged = 0 AND fired_at > ? "
                "ORDER BY fired_at DESC LIMIT 20",
                (cutoff,),
            ).fetchall()
            db.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


_velocity_cache = {"ts": 0, "result": None, "mtimes": {}}

def _compute_velocity_status():
    """Compute real-time token velocity across all active sessions.

    Returns a dict with:
      - active: bool (True if any threshold exceeded)
      - tokensIn2Min: total tokens in last 2 minutes across all sessions
      - costPerMin: estimated USD/min cost rate
      - maxConsecutiveTools: highest consecutive-tool-call chain found
      - triggeringSession: session ID with highest burn rate (if any)
      - reasons: list of human-readable trigger reasons
    """
    now = time.time()
    # Cache for 30 seconds to avoid re-reading files
    if _velocity_cache["result"] and (now - _velocity_cache["ts"]) < 30:
        return _velocity_cache["result"]
    window_2min = now - 120

    sessions_dir = SESSIONS_DIR or os.path.expanduser(
        "~/.openclaw/agents/main/sessions"
    )
    total_tokens_2min = 0.0
    max_consecutive_tools = 0
    triggering_session = None
    highest_tpm = 0.0

    try:
        if os.path.isdir(sessions_dir):
            candidates = sorted(
                [
                    f
                    for f in os.listdir(sessions_dir)
                    if f.endswith(".jsonl") and "deleted" not in f
                ],
                key=lambda f: os.path.getmtime(os.path.join(sessions_dir, f)),
                reverse=True,
            )[:20]  # check 20 most recent sessions
            for fname in candidates:
                fpath = os.path.join(sessions_dir, fname)
                try:
                    mtime = os.path.getmtime(fpath)
                    if now - mtime > 300:  # skip sessions inactive > 5 min
                        continue
                    tokens_2min = 0.0
                    consecutive_tools = 0
                    max_consecutive_in_session = 0
                    with open(fpath, "r", errors="replace") as f:
                        lines = list(deque(f, maxlen=2000))
                    for line in lines:
                        try:
                            obj = json.loads(line.strip())
                        except Exception:
                            continue
                        ts = _json_ts_to_epoch(
                            obj.get("timestamp")
                            or obj.get("time")
                            or obj.get("created_at")
                        )
                        if not ts:
                            continue
                        # Count consecutive tool calls (any tool_use role)
                        msg = (
                            obj.get("message", {})
                            if isinstance(obj.get("message"), dict)
                            else {}
                        )
                        role = msg.get("role", "") or obj.get("role", "")
                        content = msg.get("content", [])
                        is_tool_call = False
                        if isinstance(content, list):
                            for blk in content:
                                if (
                                    isinstance(blk, dict)
                                    and blk.get("type") == "tool_use"
                                ):
                                    is_tool_call = True
                                    break
                        if role == "user" and not is_tool_call:
                            consecutive_tools = 0  # human turn resets counter
                        elif is_tool_call or role == "assistant":
                            consecutive_tools += 1
                            max_consecutive_in_session = max(
                                max_consecutive_in_session, consecutive_tools
                            )
                        # Sum tokens in last 2 minutes
                        if ts >= window_2min:
                            usage = (
                                msg.get("usage", {})
                                if isinstance(msg.get("usage"), dict)
                                else {}
                            )
                            tok = float(
                                usage.get("total_tokens")
                                or usage.get("totalTokens")
                                or (
                                    usage.get("input_tokens", 0)
                                    + usage.get("output_tokens", 0)
                                )
                                or 0
                            )
                            tokens_2min += tok
                    total_tokens_2min += tokens_2min
                    if max_consecutive_in_session > max_consecutive_tools:
                        max_consecutive_tools = max_consecutive_in_session
                    # Track highest burn session
                    burn = _session_burn_stats(fname.replace(".jsonl", ""))
                    tpm = burn.get("tokensPerMin", 0)
                    if tpm > highest_tpm:
                        highest_tpm = tpm
                        triggering_session = fname.replace(".jsonl", "")
                except Exception:
                    continue
    except Exception:
        pass

    usd_per_token = _estimate_usd_per_token()
    cost_per_min = highest_tpm * usd_per_token

    reasons = []
    active = False

    if total_tokens_2min >= _VELOCITY_TOKENS_PER_2MIN:
        active = True
        reasons.append(
            f"Token velocity: {int(total_tokens_2min):,} tokens in 2 min "
            f"(threshold: {_VELOCITY_TOKENS_PER_2MIN:,})"
        )
    if cost_per_min >= _VELOCITY_COST_PER_MIN:
        active = True
        reasons.append(
            f"Cost rate: ${cost_per_min:.3f}/min "
            f"(threshold: ${_VELOCITY_COST_PER_MIN:.2f}/min)"
        )
    if max_consecutive_tools >= _VELOCITY_CONSECUTIVE_TOOLS:
        active = True
        reasons.append(
            f"Consecutive tool calls: {max_consecutive_tools} "
            f"(threshold: {_VELOCITY_CONSECUTIVE_TOOLS})"
        )

    return {
        "active": active,
        "tokensIn2Min": round(total_tokens_2min, 1),
        "costPerMin": round(cost_per_min, 5),
        "maxConsecutiveTools": max_consecutive_tools,
        "triggeringSession": triggering_session,
        "reasons": reasons,
        "thresholds": {
            "tokensIn2Min": _VELOCITY_TOKENS_PER_2MIN,
            "costPerMin": _VELOCITY_COST_PER_MIN,
            "consecutiveTools": _VELOCITY_CONSECUTIVE_TOOLS,
        },
    }


def _budget_monitor_loop():
    """Background thread: check for anomalies, agent-down, and custom alert rules."""
    global _budget_alert_cooldowns, _security_posture_hash
    while True:
        time.sleep(60)
        try:
            now = time.time()

            # Agent-down check
            if (
                _otel_last_received > 0
                and (now - _otel_last_received) > _AGENT_DOWN_SECONDS
            ):
                _fire_alert(
                    rule_id="agent_down",
                    alert_type="agent_down",
                    message=f"Agent appears down: no OTLP data for {int((now - _otel_last_received) / 60)} minutes",
                    channels=["banner", "telegram"],
                )

            # Anomaly check: today's cost > 2x 7-day average
            status = _get_budget_status()
            daily_spent = status["daily_spent"]
            if daily_spent > 0:
                week_avg = (
                    status["weekly_spent"] / 7 if status["weekly_spent"] > 0 else 0
                )
                if week_avg > 0 and daily_spent > week_avg * 2:
                    ratio = daily_spent / week_avg
                    _fire_alert(
                        rule_id="anomaly_daily",
                        alert_type="anomaly",
                        message=f"Spending anomaly: today ${daily_spent:.2f} is {ratio:.1f}x the 7-day average (${week_avg:.2f}/day)",
                        channels=["banner", "telegram"],
                    )
                    _dispatch_configured_webhooks(
                        "cost_spike",
                        {
                            "type": "cost_spike",
                            "agent": "main",
                            "cost_usd": round(daily_spent, 4),
                            "threshold": round(week_avg * 2, 4),
                            "timestamp": now,
                            "message": f"Cost spike detected: {ratio:.1f}x daily average",
                        },
                    )

            # Token velocity alert (GH#313): detect runaway agent loops
            try:
                vel = _compute_velocity_status()
                if vel["active"]:
                    reasons_str = "; ".join(vel["reasons"])
                    sid_hint = (
                        f" (session: {vel['triggeringSession'][:12]}...)"
                        if vel.get("triggeringSession")
                        else ""
                    )
                    msg = f"\u26a1 Runaway loop detected{sid_hint}: {reasons_str}"
                    _fire_alert(
                        rule_id="token_velocity",
                        alert_type="token_velocity",
                        message=msg,
                        channels=["banner", "telegram"],
                    )
            except Exception as _vel_err:
                print(f"Warning: velocity check failed: {_vel_err}")

            # Agent error-rate check from webhook channel metrics (last 60 minutes)
            window_start = now - 3600
            total_wh = 0
            error_wh = 0
            with _metrics_lock:
                for e in metrics_store.get("webhooks", []):
                    ts = e.get("timestamp", 0)
                    if ts < window_start:
                        continue
                    total_wh += 1
                    et = str(e.get("type", "")).lower()
                    if et.endswith(".error") or "error" in et:
                        error_wh += 1
            if total_wh >= 10:
                error_rate = (error_wh / total_wh) * 100.0
                if error_rate >= 20.0:
                    rule_id = "agent_error_rate_high"
                    last_fired = _budget_alert_cooldowns.get(rule_id, 0)
                    if now - last_fired >= 1800:
                        _budget_alert_cooldowns[rule_id] = now
                        msg = f"Agent error rate high: {error_rate:.1f}% ({error_wh}/{total_wh}) in the last hour"
                        _fire_alert(
                            rule_id=rule_id,
                            alert_type="agent_error_rate",
                            message=msg,
                            channels=["banner", "telegram"],
                        )
                        _dispatch_configured_webhooks(
                            "agent_error_rate",
                            {
                                "type": "agent_error_rate",
                                "agent": "main",
                                "cost_usd": round(status.get("daily_spent", 0), 4),
                                "threshold": 20.0,
                                "timestamp": now,
                                "message": msg,
                            },
                        )

            # Security posture change check
            posture = _detect_security_metadata() or {}
            posture_hash = json.dumps(posture, sort_keys=True)
            if not _security_posture_hash:
                _security_posture_hash = posture_hash
            elif posture_hash != _security_posture_hash:
                _security_posture_hash = posture_hash
                msg = "Security posture changed (sandbox/auth/network settings updated)"
                _fire_alert(
                    rule_id="security_posture_change",
                    alert_type="security",
                    message=msg,
                    channels=["banner", "telegram"],
                )
                _dispatch_configured_webhooks(
                    "security_posture_change",
                    {
                        "type": "security_posture_change",
                        "agent": "main",
                        "cost_usd": round(status.get("daily_spent", 0), 4),
                        "threshold": 0,
                        "timestamp": now,
                        "message": msg,
                    },
                )

            # Custom alert rules
            rules = _get_alert_rules()
            for rule in rules:
                if not rule.get("enabled"):
                    continue
                rule_id = rule["id"]
                rtype = rule["type"]
                threshold = rule["threshold"]
                channels = json.loads(rule.get("channels", '["banner"]'))
                cooldown = rule.get("cooldown_min", 30) * 60

                last_fired = _budget_alert_cooldowns.get(rule_id, 0)
                if now - last_fired < cooldown:
                    continue

                fired = False
                msg = ""

                if rtype == "threshold":
                    if status["daily_spent"] >= threshold:
                        msg = f"Daily spending ${status['daily_spent']:.2f} exceeded threshold ${threshold:.2f}"
                        fired = True
                elif rtype == "spike":
                    # Spike: cost in last hour > threshold x average hourly rate
                    hour_ago = now - 3600
                    hour_cost = 0
                    with _metrics_lock:
                        for e in metrics_store["cost"]:
                            if e.get("timestamp", 0) >= hour_ago:
                                hour_cost += e.get("usd", 0)
                    avg_hourly = status["daily_spent"] / max(
                        1,
                        (
                            now
                            - datetime.now()
                            .replace(hour=0, minute=0, second=0, microsecond=0)
                            .timestamp()
                        )
                        / 3600,
                    )
                    if avg_hourly > 0 and hour_cost > avg_hourly * threshold:
                        msg = f"Spending spike: ${hour_cost:.2f} in last hour ({(hour_cost / avg_hourly):.1f}x average)"
                        fired = True
                elif rtype == "token_spike":
                    try:
                        vel = _compute_velocity_status()
                    except Exception:
                        vel = None
                    if vel:
                        tokens_per_min = vel.get("tokensIn2Min", 0) / 2.0
                        if tokens_per_min >= threshold:
                            sid = vel.get("triggeringSession") or ""
                            sid_hint = f" (session: {sid[:12]}...)" if sid else ""
                            msg = (
                                f"Token spike: {int(tokens_per_min):,} tokens/min "
                                f"(threshold: {int(threshold):,}/min){sid_hint}"
                            )
                            fired = True
                elif rtype == "unproductive_burn":
                    # Issue #1707 — forward-progress signal. Fires when any
                    # session burns >= ``threshold`` tokens per state delta
                    # over the last 10 min window (genuine spinning, not just
                    # busy productive burn). Pro rule.
                    try:
                        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
                        from routes.local_query import local_store_via_daemon
                        since_iso = (_dt.now(_tz.utc) - _td(minutes=10)).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        )
                        rows = local_store_via_daemon(
                            "query_forward_progress", since=since_iso,
                        ) or []
                        worst = None
                        for r in rows:
                            try:
                                if float(r.get("ratio") or 0) >= float(threshold):
                                    if worst is None or r["ratio"] > worst["ratio"]:
                                        worst = r
                            except (TypeError, ValueError):
                                continue
                        if worst:
                            sid = (worst.get("session_id") or "")[:12]
                            msg = (
                                f"Unproductive burn: session {sid} burned "
                                f"{int(worst['tokens']):,} tokens with "
                                f"{int(worst['state_deltas'])} state deltas "
                                f"(ratio: {int(worst['ratio']):,} tok/delta, "
                                f"threshold: {int(threshold):,})"
                            )
                            fired = True
                    except Exception:
                        pass

                if fired:
                    _budget_alert_cooldowns[rule_id] = now
                    try:
                        with _fleet_db_lock:
                            db = _fleet_db()
                            for ch in channels:
                                db.execute(
                                    "INSERT INTO alert_history (rule_id, type, message, channel, fired_at) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    (rule_id, rtype, msg, ch, now),
                                )
                            db.commit()
                            db.close()
                    except Exception:
                        pass
                    for ch in channels:
                        if ch == "telegram":
                            _send_telegram_alert(msg)
                        elif ch == "webhook":
                            webhook_url = rule.get("webhook_url", "")
                            if webhook_url:
                                _send_webhook_alert(
                                    webhook_url,
                                    {"type": rtype, "message": msg, "timestamp": now},
                                )

        except Exception as e:
            print(f"Warning: Budget monitor error: {e}")


def _start_budget_monitor_thread():
    """Start the background budget monitor thread."""
    t = threading.Thread(target=_budget_monitor_loop, daemon=True)
    t.start()


# ── OTLP Protobuf Helpers ──────────────────────────────────────────────


def _otel_attr_value(val):
    """Convert an OTel AnyValue to a Python value."""
    if val.HasField("string_value"):
        return val.string_value
    if val.HasField("int_value"):
        return val.int_value
    if val.HasField("double_value"):
        return val.double_value
    if val.HasField("bool_value"):
        return val.bool_value
    return str(val)


def _get_data_points(metric):
    """Extract data points from a metric regardless of type."""
    if metric.HasField("sum"):
        return metric.sum.data_points
    elif metric.HasField("gauge"):
        return metric.gauge.data_points
    elif metric.HasField("histogram"):
        return metric.histogram.data_points
    elif metric.HasField("summary"):
        return metric.summary.data_points
    return []


def _get_dp_value(dp):
    """Extract the numeric value from a data point."""
    if hasattr(dp, "as_double") and dp.as_double:
        return dp.as_double
    if hasattr(dp, "as_int") and dp.as_int:
        return dp.as_int
    if hasattr(dp, "sum") and dp.sum:
        return dp.sum
    if hasattr(dp, "count") and dp.count:
        return dp.count
    return 0


def _get_dp_attrs(dp):
    """Extract attributes from a data point."""
    attrs = {}
    for attr in dp.attributes:
        attrs[attr.key] = _otel_attr_value(attr.value)
    return attrs


def _process_otlp_metrics(pb_data, content_encoding=None, content_type=None):
    """Decode OTLP metrics protobuf/JSON and store relevant data."""
    req = _otlp_decode(
        pb_data,
        metrics_service_pb2.ExportMetricsServiceRequest(),
        content_encoding,
        content_type,
    )

    for resource_metrics in req.resource_metrics:
        resource_attrs = {}
        if resource_metrics.resource:
            for attr in resource_metrics.resource.attributes:
                resource_attrs[attr.key] = _otel_attr_value(attr.value)

        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                name = metric.name
                ts = time.time()

                if name == "openclaw.tokens":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "tokens",
                            {
                                "timestamp": ts,
                                "input": attrs.get("input_tokens", 0),
                                "output": attrs.get("output_tokens", 0),
                                "total": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": attrs.get(
                                    "provider", resource_attrs.get("provider", "")
                                ),
                            },
                        )
                elif name == "openclaw.cost.usd":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "cost",
                            {
                                "timestamp": ts,
                                "usd": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": attrs.get(
                                    "provider", resource_attrs.get("provider", "")
                                ),
                            },
                        )
                elif name == "openclaw.run.duration_ms":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "runs",
                            {
                                "timestamp": ts,
                                "duration_ms": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                            },
                        )
                elif name == "openclaw.context.tokens":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "tokens",
                            {
                                "timestamp": ts,
                                "input": _get_dp_value(dp),
                                "output": 0,
                                "total": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": attrs.get(
                                    "provider", resource_attrs.get("provider", "")
                                ),
                            },
                        )
                elif name in (
                    "openclaw.message.processed",
                    "openclaw.message.queued",
                    "openclaw.message.duration_ms",
                ):
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        outcome = (
                            "processed"
                            if "processed" in name
                            else ("queued" if "queued" in name else "duration")
                        )
                        _add_metric(
                            "messages",
                            {
                                "timestamp": ts,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "outcome": outcome,
                                "duration_ms": _get_dp_value(dp)
                                if "duration" in name
                                else 0,
                            },
                        )
                elif name in (
                    "openclaw.webhook.received",
                    "openclaw.webhook.error",
                    "openclaw.webhook.duration_ms",
                ):
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        wtype = (
                            "received"
                            if "received" in name
                            else ("error" if "error" in name else "duration")
                        )
                        _add_metric(
                            "webhooks",
                            {
                                "timestamp": ts,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "type": wtype,
                            },
                        )
                # OTel GenAI metric semconv (OpenLLMetry / OTel SDK auto-instrument
                # emit these instead of the openclaw.* names). gen_ai.client.
                # token.usage is a histogram/sum keyed by gen_ai.token.type
                # (input|output); gen_ai.client.operation.duration is the
                # request latency. Map them onto the same tiles as the
                # openclaw.* path so a "bring your own agent" install lights the
                # token / runs tiles. Unknown metrics stay silently dropped.
                elif name == "gen_ai.client.token.usage":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        ttype = str(attrs.get("gen_ai.token.type", "")).lower()
                        try:
                            val = int(_get_dp_value(dp))
                        except (TypeError, ValueError):
                            continue
                        model = attrs.get("gen_ai.request.model") or attrs.get(
                            "model", resource_attrs.get("model", "")
                        )
                        provider = attrs.get("gen_ai.system") or attrs.get(
                            "gen_ai.provider.name"
                        ) or attrs.get("provider", resource_attrs.get("provider", ""))
                        _add_metric(
                            "tokens",
                            {
                                "timestamp": ts,
                                "input": val if ttype == "input" else 0,
                                "output": val if ttype == "output" else 0,
                                "total": val,
                                "model": model,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": provider,
                            },
                        )
                elif name == "gen_ai.client.operation.duration":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        try:
                            # semconv unit is seconds; the runs tile stores ms.
                            dur_ms = float(_get_dp_value(dp)) * 1000.0
                        except (TypeError, ValueError):
                            continue
                        model = attrs.get("gen_ai.request.model") or attrs.get(
                            "model", resource_attrs.get("model", "")
                        )
                        _add_metric(
                            "runs",
                            {
                                "timestamp": ts,
                                "duration_ms": dur_ms,
                                "model": model,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                            },
                        )


_OTEL_SPAN_KIND_NAMES = {
    0: "UNSPECIFIED",
    1: "INTERNAL",
    2: "SERVER",
    3: "CLIENT",
    4: "PRODUCER",
    5: "CONSUMER",
}

_OTEL_STATUS_CODE_NAMES = {
    0: "UNSET",
    1: "OK",
    2: "ERROR",
}


def _hex(b):
    """OTel proto carries trace_id / span_id / parent_span_id as raw bytes.
    DuckDB stores them as hex strings (matches the OTel spec's canonical
    text form). ``b'' → ''`` so parent_span_id stays falsy for root spans."""
    if not b:
        return ""
    try:
        return b.hex() if isinstance(b, (bytes, bytearray)) else str(b)
    except Exception:
        return ""


def _otel_to_row(span, resource_attrs):
    """Translate one OTel proto Span (plus its resource attributes) to the
    dict shape :func:`clawscope.local_store.LocalStore.ingest_span` expects.

    Issue #1007 / epic #1006. Maps common OTel attribute conventions onto
    typed columns so the dashboard's usage / trace-tree views don't have
    to JSON-extract on every read:

      * ``gen_ai.request.model`` / ``llm.model`` / ``model`` → ``model``
      * ``gen_ai.usage.input_tokens`` / ``llm.usage.prompt_tokens`` →
        ``tokens_input``
      * ``gen_ai.usage.output_tokens`` / ``llm.usage.completion_tokens`` →
        ``tokens_output``
      * ``gen_ai.usage.total_tokens`` → ``token_count``
      * ``gen_ai.usage.cost_usd`` / ``llm.usage.cost`` → ``cost_usd``; when the
        exporter ships no cost (the OTel GenAI norm — cost is not a standard
        span attribute, so MLflow's OpenClaw plugin et al. emit token-only
        spans), it is derived from tokens × model pricing, cache-aware, with
        the provider resolved from ``gen_ai.provider.name`` / ``gen_ai.system``
        or inferred from the model — same as the #2049 event path.
      * ``gen_ai.tool.name`` / ``tool.name`` / ``code.function`` → ``tool_name``
      * ``gen_ai.conversation.id`` / ``session.id`` / ``openclaw.session_id`` →
        ``session_id``
      * ``gen_ai.agent.id`` / ``agent.id`` / ``openclaw.agent_id`` (also from
        resource) → ``agent_id``
      * ``agent.type`` (also from resource) → ``agent_type``
      * ``gen_ai.input.messages`` / ``gen_ai.output.messages`` (current semconv)
        and the legacy ``gen_ai.prompt`` / ``gen_ai.completion`` → ``input`` /
        ``output``
      * Resource ``service.name`` → ``service_name``

    Targets the OpenTelemetry GenAI semantic conventions (v1.37) so spans from
    any conforming emitter — including MLflow's ``@mlflow/mlflow-openclaw``
    tracer — light up ClawScope's trace tree and cost views without a bespoke
    per-SDK translator.

    Everything not projected lands in the ``attributes`` JSON blob so the
    span-detail panel can render any custom attributes the SDK exporter
    set (e.g. ``gen_ai.operation.name``, ``gen_ai.agent.name``). Span events /
    links are passed through as JSON arrays.
    """
    attrs = {}
    for attr in span.attributes:
        attrs[attr.key] = _otel_attr_value(attr.value)

    # Time columns. OTel proto carries unix-nano; we store unix-seconds in
    # ``start_ts`` / ``end_ts`` (DOUBLE) so chart libs can format them
    # without converting twice.
    start_ts = (span.start_time_unix_nano or 0) / 1e9
    end_ts = (span.end_time_unix_nano or 0) / 1e9 or start_ts
    duration_ns = max(0, (span.end_time_unix_nano or 0) - (span.start_time_unix_nano or 0))
    duration_ms = duration_ns / 1_000_000.0

    # Status + kind.
    kind_id = getattr(span, "kind", 0) or 0
    kind_name = _OTEL_SPAN_KIND_NAMES.get(kind_id, str(kind_id))
    status_code_id = 0
    status_message = ""
    if span.HasField("status"):
        status_code_id = span.status.code
        status_message = span.status.message or ""
    status_code_name = _OTEL_STATUS_CODE_NAMES.get(status_code_id, str(status_code_id))

    # Attribute → typed-column projection. ``attrs`` first (per-span) so it
    # wins over ``resource_attrs`` (resource-level fallback) — same
    # precedence the OTel spec uses.
    def _pick(*keys):
        for k in keys:
            v = attrs.get(k)
            if v not in (None, ""):
                return v
            v = resource_attrs.get(k)
            if v not in (None, ""):
                return v
        return None

    def _pick_int(*keys):
        v = _pick(*keys)
        if v is None:
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    def _pick_float(*keys):
        v = _pick(*keys)
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    model = _pick("gen_ai.request.model", "gen_ai.response.model", "llm.model", "model")
    tokens_input = _pick_int("gen_ai.usage.input_tokens", "llm.usage.prompt_tokens", "input_tokens")
    tokens_output = _pick_int("gen_ai.usage.output_tokens", "llm.usage.completion_tokens", "output_tokens")
    token_count = _pick_int("gen_ai.usage.total_tokens", "llm.usage.total_tokens", "total_tokens")
    if token_count is None and (tokens_input or tokens_output):
        token_count = (tokens_input or 0) + (tokens_output or 0)
    # Prompt-cache tokens (OTel GenAI semconv + Anthropic convention). Not
    # stored as typed columns — they ride the attributes blob — but read here
    # so the derived cost below is cache-aware (matches the #2049 event path).
    cache_read = _pick_int("gen_ai.usage.cache_read_input_tokens", "cache_read_input_tokens") or 0
    cache_write = _pick_int("gen_ai.usage.cache_creation_input_tokens", "cache_creation_input_tokens") or 0
    # Provider: OTel GenAI semconv renamed gen_ai.system -> gen_ai.provider.name.
    provider = _pick("gen_ai.provider.name", "gen_ai.system", "llm.provider", "provider") or ""
    cost_usd = _pick_float("gen_ai.usage.cost_usd", "llm.usage.cost", "cost_usd")
    # Cost is NOT an OTel-standard span attribute, so GenAI emitters (MLflow's
    # OpenClaw plugin, raw OpenAI/Anthropic auto-trace, …) ship token-only spans
    # that would read as $0 in our usage/cost views. Derive it the same way the
    # event ingest does (#2049): tokens x model pricing, cache-aware, provider
    # resolved from the model when the span omits it. Only fill when the exporter
    # supplied no cost at all, so an explicit cost (even 0 for a local model) wins.
    if cost_usd is None and model and (tokens_input or tokens_output or cache_read or cache_write):
        try:
            from clawscope.providers_pricing import estimate_event_cost_usd
            derived = estimate_event_cost_usd(
                model,
                input_tokens=tokens_input or 0,
                output_tokens=tokens_output or 0,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                provider=provider,
            )
            if derived:
                cost_usd = derived
        except Exception:
            pass
    # tool.name: OTel GenAI semconv uses gen_ai.tool.name on execute_tool spans.
    tool_name = _pick("gen_ai.tool.name", "tool.name", "code.function")
    # session/conversation: semconv uses gen_ai.conversation.id.
    session_id = _pick("gen_ai.conversation.id", "session.id", "openclaw.session_id", "session_id")
    agent_id = _pick("gen_ai.agent.id", "agent.id", "openclaw.agent_id", "agent_id") or "main"
    service_name = resource_attrs.get("service.name") or attrs.get("service.name")
    # Runtime identity. An explicit agent.type wins (OpenClaw / clawscope-pro
    # adapters set it); otherwise derive it from the OTLP resource service.name
    # so OpenLLMetry-instrumented foreign apps appear as their OWN agent_type
    # ("my-langchain-app" -> "my_langchain_app") instead of mis-bucketing under
    # "openclaw". Absent service.name -> "custom". OpenClaw/clawscope-known
    # service names stay "openclaw" so existing OpenClaw OTLP flows are intact.
    agent_type = _pick("agent.type", "openclaw.agent_type", "agent_type")
    if not agent_type:
        derived = _otlp_service_name_to_agent_type(service_name)
        agent_type = derived or "openclaw"
    node_id = _pick("node.id", "openclaw.node_id", "host.name")

    # Span events: array of {time_unix_nano, name, attributes}.
    events = []
    for ev in span.events:
        ev_attrs = {}
        for a in ev.attributes:
            ev_attrs[a.key] = _otel_attr_value(a.value)
        events.append({
            "time_unix_nano": ev.time_unix_nano,
            "name": ev.name,
            "attributes": ev_attrs,
        })

    # Span links: array of {trace_id, span_id, attributes}.
    links = []
    for ln in span.links:
        ln_attrs = {}
        for a in ln.attributes:
            ln_attrs[a.key] = _otel_attr_value(a.value)
        links.append({
            "trace_id": _hex(ln.trace_id),
            "span_id": _hex(ln.span_id),
            "attributes": ln_attrs,
        })

    # input / output messages. The current semconv ships a single
    # ``gen_ai.input.messages`` / ``gen_ai.output.messages`` value, but
    # OpenLLMetry / traceloop-sdk emit INDEXED attributes instead:
    #   gen_ai.prompt.0.role, gen_ai.prompt.0.content, gen_ai.prompt.1.role, ...
    #   gen_ai.completion.0.role, gen_ai.completion.0.content, plus tool-call
    #   variants (gen_ai.completion.0.tool_calls.0.name / .arguments).
    # When the flat keys are absent we assemble an ordered messages list from
    # the indexed attrs so the same downstream column gets a structured value
    # (JSON-serialized by _to_blob, the same shape the flat path stores).
    _MSG_CAP = 200_000  # defensive total-size cap (matches the brain-blob house style)

    def _assemble_indexed(prefix):
        """Collect gen_ai.<prefix>.<i>.<field> into an ordered [{role, content,
        ...}] list. Returns None when no indexed attrs exist (caller falls back
        to the flat keys). Bounded by _MSG_CAP total chars so a pathological
        span can't blow the row up."""
        by_index = {}
        plen = len(prefix) + 1  # "gen_ai.prompt."
        for k, v in attrs.items():
            if not k.startswith(prefix + "."):
                continue
            rest = k[plen:]
            dot = rest.find(".")
            if dot <= 0:
                continue
            idx_str, field = rest[:dot], rest[dot + 1:]
            try:
                idx = int(idx_str)
            except ValueError:
                continue
            by_index.setdefault(idx, {})[field] = v
        if not by_index:
            return None
        out_msgs = []
        total = 0
        for idx in sorted(by_index.keys()):
            fields = by_index[idx]
            msg = {}
            role = fields.get("role")
            if role is not None:
                msg["role"] = role
            content = fields.get("content")
            if content is not None:
                msg["content"] = content
            # Tool-call variants (gen_ai.completion.0.tool_calls.0.name etc.)
            # and any other indexed sub-fields ride along verbatim so nothing
            # is silently dropped.
            for fk, fv in fields.items():
                if fk in ("role", "content"):
                    continue
                msg[fk] = fv
            if not msg:
                continue
            out_msgs.append(msg)
            try:
                total += len(str(content or "")) + len(str(role or ""))
            except Exception:
                pass
            if total >= _MSG_CAP:
                break
        return out_msgs or None

    input_val = (attrs.get("gen_ai.input.messages") or attrs.get("gen_ai.prompt")
                 or attrs.get("llm.prompts") or attrs.get("input"))
    if input_val is None:
        input_val = _assemble_indexed("gen_ai.prompt")
    output_val = (attrs.get("gen_ai.output.messages") or attrs.get("gen_ai.completion")
                  or attrs.get("llm.completions") or attrs.get("output"))
    if output_val is None:
        output_val = _assemble_indexed("gen_ai.completion")

    return {
        "span_id": _hex(span.span_id),
        "trace_id": _hex(span.trace_id),
        "parent_span_id": _hex(span.parent_span_id) or None,
        "agent_type": agent_type,
        "agent_id": agent_id,
        "node_id": node_id,
        "session_id": session_id,
        "service_name": service_name,
        "name": span.name,
        "kind": kind_name,
        "status_code": status_code_name,
        "status_message": status_message,
        "status": status_code_name,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "duration_ms": duration_ms,
        "duration_ns": duration_ns,
        "model": model,
        "tool_name": tool_name,
        "cost_usd": cost_usd,
        "token_count": token_count,
        "tokens_input": tokens_input,
        "tokens_output": tokens_output,
        "input": input_val,
        "output": output_val,
        "attributes": attrs,
        "events": events,
        "links": links,
    }


def _process_otlp_traces(pb_data, content_encoding=None, content_type=None):
    """Decode OTLP traces protobuf and extract relevant span data.

    Two-path design (issue #1007): we still feed the in-memory metrics
    cache (the live dashboard's hot path — sub-second tiles for tokens /
    runs / messages) AND persist every span to DuckDB via
    ``local_store.put_span`` so the trace tree / span detail views can
    query historical traces. The DuckDB write is best-effort wrapped in
    try/except — a write failure must NOT break the metrics cache path.
    """
    req = _otlp_decode(
        pb_data,
        trace_service_pb2.ExportTraceServiceRequest(),
        content_encoding,
        content_type,
    )

    # Resolve the local store lazily so unit tests that monkeypatch the
    # singleton in advance (or run without DuckDB) don't pay the import
    # cost upfront.
    _store = None
    try:
        from clawscope import local_store as _ls
        _store = _ls.get_store()
    except Exception:
        _store = None

    for resource_spans in req.resource_spans:
        resource_attrs = {}
        if resource_spans.resource:
            for attr in resource_spans.resource.attributes:
                resource_attrs[attr.key] = _otel_attr_value(attr.value)

        for scope_spans in resource_spans.scope_spans:
            for span in scope_spans.spans:
                attrs = {}
                for attr in span.attributes:
                    attrs[attr.key] = _otel_attr_value(attr.value)

                ts = time.time()
                duration_ns = span.end_time_unix_nano - span.start_time_unix_nano
                duration_ms = duration_ns / 1_000_000

                span_name = span.name.lower()
                # Count a "run" for OpenClaw-shaped span names AND for GenAI LLM
                # spans: OpenLLMetry / traceloop-sdk name them ``openai.chat`` /
                # ``anthropic.chat`` / ``<vendor>.completion`` and tag the
                # operation on ``gen_ai.operation.name`` (chat / text_completion
                # / generate_content). Without this a "bring your own agent"
                # install records spans but the live Runs tile stays at zero.
                _genai_op = (attrs.get("gen_ai.operation.name") or "").lower()
                _is_genai_run = (
                    _genai_op in ("chat", "text_completion", "generate_content")
                    or span_name.endswith(".chat")
                    or span_name.endswith(".completion")
                    or span_name in ("openai.chat", "anthropic.chat")
                )
                if "run" in span_name or "completion" in span_name or _is_genai_run:
                    _add_metric(
                        "runs",
                        {
                            "timestamp": ts,
                            "duration_ms": duration_ms,
                            "model": attrs.get(
                                "model", resource_attrs.get("model", "")
                            ),
                            "channel": attrs.get(
                                "channel", resource_attrs.get("channel", "")
                            ),
                        },
                    )
                elif "message" in span_name:
                    _add_metric(
                        "messages",
                        {
                            "timestamp": ts,
                            "channel": attrs.get(
                                "channel", resource_attrs.get("channel", "")
                            ),
                            "outcome": "processed",
                            "duration_ms": duration_ms,
                        },
                    )

                # Generic cost/token mapping from span ATTRIBUTES. Codex (and
                # OTel-instrumented agents) emit cost/token telemetry on spans
                # like ``codex.api_request`` — without this they persist to the
                # spans table but never light the cost/usage tiles. OpenClaw cost
                # arrives via the /v1/metrics path (openclaw.cost.usd), not span
                # attrs, so this doesn't double-count. Same shape as /v1/logs
                # (#2591).
                _sc = (attrs.get("cost_usd") or attrs.get("cost.usd")
                       or attrs.get("cost") or attrs.get("gen_ai.usage.cost_usd"))
                if _sc is not None:
                    try:
                        _add_metric("cost", {
                            "timestamp": ts, "usd": float(_sc),
                            "model": attrs.get("model", resource_attrs.get("model", "")),
                            "channel": attrs.get("channel", resource_attrs.get("channel", "")),
                            "provider": attrs.get("provider", resource_attrs.get("provider", "")),
                        })
                    except (TypeError, ValueError):
                        pass
                _si = (attrs.get("gen_ai.usage.input_tokens")
                       or attrs.get("input_tokens") or attrs.get("tokens.input")
                       or attrs.get("prompt_tokens"))
                _so = (attrs.get("gen_ai.usage.output_tokens")
                       or attrs.get("output_tokens") or attrs.get("tokens.output")
                       or attrs.get("completion_tokens"))
                if _si is not None or _so is not None:
                    try:
                        _i, _o = int(_si or 0), int(_so or 0)
                        _add_metric("tokens", {
                            "timestamp": ts, "input": _i, "output": _o, "total": _i + _o,
                            "model": attrs.get("model", resource_attrs.get("model", "")),
                            "channel": attrs.get("channel", resource_attrs.get("channel", "")),
                            "provider": attrs.get("provider", resource_attrs.get("provider", "")),
                        })
                    except (TypeError, ValueError):
                        pass

                # DuckDB write-through. Failures here are logged but do not
                # break the metrics cache path above (which is what the
                # live tiles read from). Idempotent on span_id — OTLP
                # retries land as INSERT OR REPLACE without duping.
                if _store is not None:
                    try:
                        # Keyword arg is REQUIRED: in the dashboard process
                        # get_store() returns a _ProxyStore that forwards to the
                        # daemon writer, and the proxy only forwards **kwargs
                        # (positional args are dropped). With a positional span
                        # the write silently no-ops and OTLP spans never persist
                        # whenever the daemon owns the writer lock (i.e. every
                        # real install). put_span is allowlisted in
                        # routes/local_query._DAEMON_METHODS so the daemon
                        # executes the real write.
                        _store.put_span(span=_otel_to_row(span, resource_attrs))
                    except Exception as e:
                        try:
                            import logging as _lg
                            _lg.getLogger("clawscope.dashboard").warning(
                                "local_store.put_span failed: %s", e
                            )
                        except Exception:
                            pass


def _process_otlp_logs(pb_data, content_encoding=None, content_type=None):
    """Decode OTLP logs protobuf and ingest agent EVENT records (#2596).

    Claude Code (and other runtimes) export their per-turn event stream as OTel
    *logs* — ``event_name`` like ``claude_code.api_request`` / ``tool_decision``
    with cost/token/model attributes — not just metrics/traces, so an OTel-
    configured install gives signal we previously dropped. We map any log record
    carrying cost or token attributes into the same metrics cache categories as
    /v1/metrics (cost / tokens / runs), so the cost + usage tiles light up.
    Best-effort: a bad record never breaks the batch.
    """
    req = _otlp_decode(
        pb_data,
        logs_service_pb2.ExportLogsServiceRequest(),
        content_encoding,
        content_type,
    )

    def _f(attrs, *keys):
        for k in keys:
            if k in attrs and attrs[k] not in (None, ""):
                return attrs[k]
        return None

    for resource_logs in req.resource_logs:
        resource_attrs = {}
        if resource_logs.resource:
            for attr in resource_logs.resource.attributes:
                resource_attrs[attr.key] = _otel_attr_value(attr.value)

        for scope_logs in resource_logs.scope_logs:
            for rec in scope_logs.log_records:
                attrs = {}
                for attr in rec.attributes:
                    attrs[attr.key] = _otel_attr_value(attr.value)
                ts = time.time()
                model = _f(attrs, "model") or resource_attrs.get("model", "")
                channel = _f(attrs, "channel") or resource_attrs.get("channel", "")
                provider = _f(attrs, "provider") or resource_attrs.get("provider", "")

                cost = _f(attrs, "cost_usd", "cost.usd", "cost")
                if cost is not None:
                    try:
                        _add_metric("cost", {
                            "timestamp": ts, "usd": float(cost),
                            "model": model, "channel": channel, "provider": provider,
                        })
                    except (TypeError, ValueError):
                        pass

                itok = _f(attrs, "input_tokens", "tokens.input", "prompt_tokens")
                otok = _f(attrs, "output_tokens", "tokens.output", "completion_tokens")
                if itok is not None or otok is not None:
                    try:
                        i, o = int(itok or 0), int(otok or 0)
                        _add_metric("tokens", {
                            "timestamp": ts, "input": i, "output": o, "total": i + o,
                            "model": model, "channel": channel, "provider": provider,
                        })
                    except (TypeError, ValueError):
                        pass

                dur = _f(attrs, "duration_ms", "duration.ms")
                ev = (getattr(rec, "event_name", "") or "").lower()
                if dur is not None and any(k in ev for k in ("request", "run", "completion")):
                    try:
                        _add_metric("runs", {
                            "timestamp": ts, "duration_ms": float(dur),
                            "model": model, "channel": channel,
                        })
                    except (TypeError, ValueError):
                        pass


def _get_otel_usage_data():
    """Aggregate OTLP metrics into usage data for the Usage tab."""
    today = datetime.now()
    today_start = today.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    week_start = (
        (today - timedelta(days=today.weekday()))
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    month_start = today.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    ).timestamp()

    daily_tokens = {}
    daily_cost = {}
    model_usage = {}

    with _metrics_lock:
        for entry in metrics_store["tokens"]:
            ts = entry.get("timestamp", 0)
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            total = entry.get("total", 0)
            daily_tokens[day] = daily_tokens.get(day, 0) + total
            model = entry.get("model", "unknown") or "unknown"
            model_usage[model] = model_usage.get(model, 0) + total

        for entry in metrics_store["cost"]:
            ts = entry.get("timestamp", 0)
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            daily_cost[day] = daily_cost.get(day, 0) + entry.get("usd", 0)

    days = []
    for i in range(13, -1, -1):
        d = today - timedelta(days=i)
        ds = d.strftime("%Y-%m-%d")
        days.append(
            {
                "date": ds,
                "tokens": daily_tokens.get(ds, 0),
                "cost": daily_cost.get(ds, 0),
            }
        )

    today_str = today.strftime("%Y-%m-%d")
    today_tok = daily_tokens.get(today_str, 0)
    week_tok = sum(v for k, v in daily_tokens.items() if _safe_date_ts(k) >= week_start)
    month_tok = sum(
        v for k, v in daily_tokens.items() if _safe_date_ts(k) >= month_start
    )
    today_cost_val = daily_cost.get(today_str, 0)
    week_cost_val = sum(
        v for k, v in daily_cost.items() if _safe_date_ts(k) >= week_start
    )
    month_cost_val = sum(
        v for k, v in daily_cost.items() if _safe_date_ts(k) >= month_start
    )

    run_durations = []
    with _metrics_lock:
        for entry in metrics_store["runs"]:
            run_durations.append(entry.get("duration_ms", 0))
    avg_run_ms = sum(run_durations) / len(run_durations) if run_durations else 0

    msg_count = len(metrics_store["messages"])

    # Enhanced cost tracking for OTLP data
    trend_data = _analyze_usage_trends(daily_tokens)
    model_billing, billing_summary = _build_model_billing(model_usage)
    warnings = _generate_cost_warnings(
        today_cost_val,
        week_cost_val,
        month_cost_val,
        trend_data,
        month_tok,
        billing_summary,
    )

    return {
        "source": "otlp",
        "days": days,
        "today": today_tok,
        "week": week_tok,
        "month": month_tok,
        "todayCost": round(today_cost_val, 4),
        "weekCost": round(week_cost_val, 4),
        "monthCost": round(month_cost_val, 4),
        "avgRunMs": round(avg_run_ms, 1),
        "messageCount": msg_count,
        "modelBreakdown": [
            {"model": k, "tokens": v}
            for k, v in sorted(model_usage.items(), key=lambda x: -x[1])
        ],
        "modelBilling": model_billing,
        "billingSummary": billing_summary,
        "trend": trend_data,
        "warnings": warnings,
    }


def _safe_date_ts(date_str):
    """Parse a YYYY-MM-DD date string to a timestamp, returning 0 on failure."""
    if not date_str or not isinstance(date_str, str):
        return 0
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").timestamp()
    except ValueError:
        # Invalid date format - expected but handled gracefully
        return 0
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error parsing date '{date_str}': {e}")
        return 0


def validate_configuration():
    """Validate the detected configuration and provide helpful feedback for new users."""
    warnings = []
    tips = []

    # Check if workspace looks like a real OpenClaw setup
    workspace_files = ["SOUL.md", "AGENTS.md", "MEMORY.md", "memory"]
    found_files = []
    for f in workspace_files:
        path = os.path.join(WORKSPACE, f)
        if os.path.exists(path):
            found_files.append(f)

    if not found_files:
        warnings.append(f"[warn]  No OpenClaw workspace files found in {WORKSPACE}")
        tips.append(
            "[tip] Create SOUL.md, AGENTS.md, or MEMORY.md to set up your agent workspace"
        )

    # Check if log directory exists and has recent logs
    if not os.path.exists(LOG_DIR):
        warnings.append(f"[warn]  Log directory doesn't exist: {LOG_DIR}")
        tips.append("[tip] Make sure OpenClaw/Moltbot is running to generate logs")
    else:
        # Check for recent log files
        log_pattern = os.path.join(LOG_DIR, "*claw*.log")
        recent_logs = [
            f
            for f in glob.glob(log_pattern)
            if os.path.getmtime(f) > time.time() - 86400
        ]  # Last 24h
        if not recent_logs:
            warnings.append(f"[warn]  No recent log files found in {LOG_DIR}")
            tips.append("[tip] Start your OpenClaw agent to see real-time data")

    # Check if sessions directory exists
    if not SESSIONS_DIR or not os.path.exists(SESSIONS_DIR):
        warnings.append(f"[warn]  Sessions directory not found: {SESSIONS_DIR}")
        tips.append("[tip] Sessions will appear when your agent starts conversations")

    # Check if OpenClaw binary is available
    try:
        subprocess.run(["openclaw", "--version"], capture_output=True, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, subprocess.SubprocessError):
        warnings.append("[warn]  OpenClaw binary not found in PATH")
        tips.append("[tip] Install OpenClaw: https://github.com/openclaw/openclaw")

    return warnings, tips


def _auto_detect_data_dir():
    """Auto-detect OpenClaw data directory, including Docker volume mounts."""
    # Standard locations
    candidates = [
        os.path.expanduser("~/.openclaw"),
        os.path.expanduser("~/.clawdbot"),
    ]
    # Docker volume mounts (Hostinger pattern: /docker/*/data/.openclaw)
    try:
        import glob as _glob

        for pattern in [
            "/docker/*/data/.openclaw",
            "/docker/*/.openclaw",
            "/var/lib/docker/volumes/*/_data/.openclaw",
        ]:
            candidates.extend(_glob.glob(pattern))
    except Exception:
        pass
    # Check Docker inspect for mount points
    try:
        import subprocess as _sp

        container_ids = (
            _sp.check_output(
                ["docker", "ps", "-q", "--filter", "ancestor=*openclaw*"],
                timeout=3,
                stderr=_sp.DEVNULL,
            )
            .decode()
            .strip()
            .split()
        )
        if not container_ids:
            # Try all containers
            container_ids = (
                _sp.check_output(["docker", "ps", "-q"], timeout=3, stderr=_sp.DEVNULL)
                .decode()
                .strip()
                .split()
            )
        for cid in container_ids[:3]:
            try:
                mounts = (
                    _sp.check_output(
                        [
                            "docker",
                            "inspect",
                            cid,
                            "--format",
                            "{{range .Mounts}}{{.Source}}:{{.Destination}} {{end}}",
                        ],
                        timeout=3,
                        stderr=_sp.DEVNULL,
                    )
                    .decode()
                    .strip()
                    .split()
                )
                for mount in mounts:
                    parts = mount.split(":")
                    if len(parts) >= 1:
                        src = parts[0]
                        oc_path = os.path.join(src, ".openclaw")
                        if os.path.isdir(oc_path) and oc_path not in candidates:
                            candidates.insert(0, oc_path)
                        # Also check if the mount itself is the .openclaw dir
                        if src.endswith(".openclaw") and os.path.isdir(src):
                            candidates.insert(0, src)
            except Exception:
                pass
    except Exception:
        pass
    for c in candidates:
        if (
            c
            and os.path.isdir(c)
            and (
                os.path.isdir(os.path.join(c, "agents"))
                or os.path.isdir(os.path.join(c, "workspace"))
                or os.path.exists(os.path.join(c, "cron", "jobs.json"))
            )
        ):
            return c
    return None


def detect_config(args=None):
    """Auto-detect OpenClaw/Moltbot paths, with CLI and env overrides."""
    global WORKSPACE, MEMORY_DIR, LOG_DIR, SESSIONS_DIR, USER_NAME

    # 0a. --openclaw-dir: set OpenClaw config directory (Issue #322 - Docker config bleed)
    if args and getattr(args, "openclaw_dir", None):
        os.environ["CLAWSCOPE_OPENCLAW_DIR"] = os.path.expanduser(args.openclaw_dir)

    # 0. --data-dir: set defaults from OpenClaw data directory (e.g. /path/.openclaw)
    data_dir = None
    if args and getattr(args, "data_dir", None):
        data_dir = os.path.expanduser(args.data_dir)
    elif os.environ.get("OPENCLAW_DATA_DIR"):
        data_dir = os.path.expanduser(os.environ["OPENCLAW_DATA_DIR"])
    else:
        # Auto-detect: check common locations including Docker volumes
        data_dir = _auto_detect_data_dir()

    if data_dir and os.path.isdir(data_dir):
        # Auto-set workspace, sessions, crons from data dir
        ws = os.path.join(data_dir, "workspace")
        if os.path.isdir(ws) and not (args and args.workspace):
            if not args:
                import argparse

                args = argparse.Namespace()
            args.workspace = ws
        sess = os.path.join(data_dir, "agents", "main", "sessions")
        if os.path.isdir(sess) and not (args and getattr(args, "sessions_dir", None)):
            args.sessions_dir = sess

    # 1. Workspace - where agent files live (SOUL.md, MEMORY.md, memory/, etc.)
    if args and args.workspace:
        WORKSPACE = os.path.expanduser(args.workspace)
    elif os.environ.get("OPENCLAW_HOME"):
        WORKSPACE = os.path.expanduser(os.environ["OPENCLAW_HOME"])
    elif os.environ.get("OPENCLAW_WORKSPACE"):
        WORKSPACE = os.path.expanduser(os.environ["OPENCLAW_WORKSPACE"])
    else:
        # Auto-detect: check common locations
        candidates = [
            _detect_workspace_from_config(),
            os.path.expanduser("~/.openclaw/workspace"),
            os.path.expanduser("~/.clawdbot/workspace"),
            os.path.expanduser("~/clawd"),
            os.path.expanduser("~/openclaw"),
            os.getcwd(),
        ]
        for c in candidates:
            if (
                c
                and os.path.isdir(c)
                and (
                    os.path.exists(os.path.join(c, "SOUL.md"))
                    or os.path.exists(os.path.join(c, "AGENTS.md"))
                    or os.path.exists(os.path.join(c, "MEMORY.md"))
                    or os.path.isdir(os.path.join(c, "memory"))
                )
            ):
                WORKSPACE = c
                break
        if not WORKSPACE:
            WORKSPACE = os.getcwd()

    MEMORY_DIR = os.path.join(WORKSPACE, "memory")

    # 2. Log directory
    if args and args.log_dir:
        LOG_DIR = os.path.expanduser(args.log_dir)
    elif os.environ.get("OPENCLAW_LOG_DIR"):
        LOG_DIR = os.path.expanduser(os.environ["OPENCLAW_LOG_DIR"])
    else:
        candidates = _get_log_dirs() + [os.path.expanduser("~/.clawdbot/logs")]
        LOG_DIR = next((d for d in candidates if os.path.isdir(d)), _get_log_dirs()[0])

    # 3. Sessions directory (transcript .jsonl files)
    if args and getattr(args, "sessions_dir", None):
        SESSIONS_DIR = os.path.expanduser(args.sessions_dir)
    elif os.environ.get("OPENCLAW_SESSIONS_DIR"):
        SESSIONS_DIR = os.path.expanduser(os.environ["OPENCLAW_SESSIONS_DIR"])
    else:
        candidates = [
            os.path.expanduser("~/.openclaw/agents/main/sessions"),
            os.path.expanduser("~/.clawdbot/agents/main/sessions"),
            os.path.join(WORKSPACE, "sessions") if WORKSPACE else None,
            os.path.expanduser("~/.openclaw/sessions"),
            os.path.expanduser("~/.clawdbot/sessions"),
        ]
        # Also scan agents dirs
        for agents_base in [
            os.path.expanduser("~/.openclaw/agents"),
            os.path.expanduser("~/.clawdbot/agents"),
        ]:
            if os.path.isdir(agents_base):
                for agent in os.listdir(agents_base):
                    p = os.path.join(agents_base, agent, "sessions")
                    if p not in candidates:
                        candidates.append(p)
        SESSIONS_DIR = next(
            (d for d in candidates if d and os.path.isdir(d)),
            candidates[0] if candidates else None,
        )

    # 4. User name (shown in Flow visualization)
    if args and args.name:
        USER_NAME = args.name
    elif os.environ.get("OPENCLAW_USER"):
        USER_NAME = os.environ["OPENCLAW_USER"]
    else:
        USER_NAME = "You"

    # Phase 3: initialize DataProvider with detected paths
    try:
        _init_data_provider()
    except Exception:
        pass


def _detect_workspace_from_config():
    """Try to read workspace from Moltbot/OpenClaw agent config."""
    config_paths = [
        os.path.expanduser("~/.clawdbot/agents/main/config.json"),
        os.path.expanduser("~/.clawdbot/config.json"),
    ]
    for cp in config_paths:
        try:
            with open(cp) as f:
                data = json.load(f)
                ws = data.get("workspace") or data.get("workspaceDir")
                if ws:
                    return os.path.expanduser(ws)
        except (FileNotFoundError, json.JSONDecodeError, KeyError):
            pass
    return None


def _detect_gateway_port():
    """Detect the OpenClaw gateway port from config files or environment."""
    # Check environment variable first
    env_port = os.environ.get("OPENCLAW_GATEWAY_PORT", "").strip()
    if env_port:
        try:
            return int(env_port)
        except ValueError:
            pass
    # Try reading from gateway config
    # Try JSON configs first (openclaw.json / moltbot.json / clawdbot.json)
    _oc_dir = _get_openclaw_dir()
    json_paths = [
        os.path.join(_oc_dir, "openclaw.json"),
        os.path.join(_oc_dir, "moltbot.json"),
        os.path.join(_oc_dir, "clawdbot.json"),
        os.path.expanduser("~/.clawdbot/clawdbot.json"),
    ]
    for jp in json_paths:
        try:
            import json as _json

            with open(jp) as f:
                cfg = _json.load(f)
            gw = cfg.get("gateway", {})
            if isinstance(gw, dict) and "port" in gw:
                return int(gw["port"])
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            pass
    # Try YAML configs
    yaml_paths = [
        os.path.expanduser("~/.openclaw/gateway.yaml"),
        os.path.expanduser("~/.openclaw/gateway.yml"),
        os.path.expanduser("~/.clawdbot/gateway.yaml"),
        os.path.expanduser("~/.clawdbot/gateway.yml"),
    ]
    for cp in yaml_paths:
        try:
            with open(cp) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("port:"):
                        port_val = line.split(":", 1)[1].strip()
                        return int(port_val)
        except (FileNotFoundError, ValueError, IndexError):
            pass
    return 18789  # Default OpenClaw gateway port


def _detect_gateway_token():
    """Detect the OpenClaw gateway auth token from env, config files, or running process."""
    # 1. Environment variable (most reliable - matches running gateway)
    env_token = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "").strip()
    if env_token:
        return env_token
    # 2. Try reading from running gateway process env (Linux only)
    try:
        import subprocess as _sp

        result = _sp.run(
            ["pgrep", "-f", "openclaw-gateway"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        for pid in result.stdout.strip().split("\n"):
            pid = pid.strip()
            if pid:
                try:
                    with open(f"/proc/{pid}/environ", "r") as f:
                        env_data = f.read()
                    for entry in env_data.split("\0"):
                        if entry.startswith("OPENCLAW_GATEWAY_TOKEN="):
                            return entry.split("=", 1)[1]
                except (PermissionError, FileNotFoundError):
                    pass
    except Exception:
        pass
    # 3. Config files
    _oc_dir = _get_openclaw_dir()
    json_paths = [
        os.path.join(_oc_dir, "openclaw.json"),
        os.path.join(_oc_dir, "moltbot.json"),
        os.path.join(_oc_dir, "clawdbot.json"),
        os.path.expanduser("~/.clawdbot/clawdbot.json"),
    ]
    for jp in json_paths:
        try:
            import json as _json

            with open(jp) as f:
                cfg = _json.load(f)
            # Primary path on current OpenClaw: cfg["gateway"]["auth"]["token"].
            # Some installs / older schemas store the token at top-level
            # cfg["auth"]["token"] (issue #1127). Try the nested gateway
            # path first, then the top-level auth path so we cover both
            # without breaking the common case.
            gw = cfg.get("gateway", {})
            if isinstance(gw, dict):
                gw_auth = gw.get("auth", {})
                if isinstance(gw_auth, dict) and gw_auth.get("token"):
                    return gw_auth["token"]
            top_auth = cfg.get("auth", {})
            if isinstance(top_auth, dict) and top_auth.get("token"):
                return top_auth["token"]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            pass
    return None


def _detect_disk_mounts():
    """Detect mounted filesystems to monitor (root + any large data drives)."""
    mounts = ["/"]
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    mount_point = parts[1]
                    fs_type = parts[2] if len(parts) > 2 else ""
                    # Include additional data mounts (skip virtual/special filesystems)
                    if (
                        mount_point.startswith("/mnt/")
                        or mount_point.startswith("/data")
                    ) and fs_type not in (
                        "tmpfs",
                        "devtmpfs",
                        "proc",
                        "sysfs",
                        "cgroup",
                        "cgroup2",
                    ):
                        mounts.append(mount_point)
    except (IOError, OSError):
        pass
    return mounts


def get_public_ip():
    """Get the machine's public IP address (useful for cloud/VPS users)."""
    try:
        import urllib.request

        return (
            urllib.request.urlopen("https://api.ipify.org", timeout=2)
            .read()
            .decode()
            .strip()
        )
    except Exception:
        return None


def get_local_ip():
    """Get the machine's LAN IP address."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except (socket.error, OSError):
        # Network unavailable or socket error - common in offline/restricted environments
        return "127.0.0.1"
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error getting local IP: {e}")
        return "127.0.0.1"


# ── HTML Template ───────────────────────────────────────────────────────


import os
import sys

# Force UTF-8 output on Windows (emoji in BANNER would crash with cp1252)
if sys.platform == "win32":
    import io

    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

import threading
from datetime import timezone, timedelta
from flask import (
    Flask,
)

# History / time-series module
try:
    from history import HistoryDB, HistoryCollector, AgentReliabilityScorer

    _HAS_HISTORY = True
except ImportError:
    _HAS_HISTORY = False
    HistoryDB = None
    HistoryCollector = None
    AgentReliabilityScorer = None

_history_db = None
_history_collector = None

# Optional: OpenTelemetry protobuf support for OTLP receiver
_HAS_OTEL_PROTO = False
try:
    from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2
    from opentelemetry.proto.collector.trace.v1 import trace_service_pb2
    from opentelemetry.proto.collector.logs.v1 import logs_service_pb2

    _HAS_OTEL_PROTO = True
except ImportError:
    metrics_service_pb2 = None
    trace_service_pb2 = None
    logs_service_pb2 = None


app = Flask(
    __name__,
    static_folder=os.path.join(os.path.dirname(__file__), 'clawscope', 'static'),
    template_folder=os.path.join(os.path.dirname(__file__), 'clawscope', 'templates'),
)

# Cap request body size (DoS guard). OTLP/JSON batches and config posts are
# small; a 32 MB ceiling lets Flask reject oversized bodies (413) before they
# are read into memory. Override with CLAWSCOPE_MAX_REQUEST_MB for large OTLP
# exporters.
try:
    _MAX_REQUEST_MB = int(os.environ.get("CLAWSCOPE_MAX_REQUEST_MB", "32"))
except (TypeError, ValueError):
    _MAX_REQUEST_MB = 32
app.config["MAX_CONTENT_LENGTH"] = max(1, _MAX_REQUEST_MB) * 1024 * 1024

# ── Cross-platform helpers ──────────────────────────────────────────────
import platform as _platform


# _grep_log_file, _tail_lines, _get_log_dirs moved to helpers/logs.py (re-exported above)


# _detect_host_hardware moved to helpers/hardware.py (re-exported above)


_CURRENT_PLATFORM = _platform.system().lower()
# ── End cross-platform helpers ──────────────────────────────────────────

# ── Configuration (auto-detected, overridable via CLI/env) ──────────────
MC_URL = os.environ.get("MC_URL", "")  # Optional Mission Control URL, empty = disabled
WORKSPACE = None
MEMORY_DIR = None
LOG_DIR = None
SESSIONS_DIR = None
USER_NAME = None
GATEWAY_URL = None  # e.g. http://localhost:18789
GATEWAY_TOKEN = None  # Bearer token for /tools/invoke
CET = timezone(timedelta(hours=1))
# SSE_MAX_SECONDS moved to helpers/streams.py (re-exported above)
# Stream-slot caps + state moved to helpers/streams.py (re-exported above)
EXTRA_SERVICES = []  # List of {'name': str, 'port': int} from --monitor-service flags
# _active_brain_stream_clients moved to helpers/streams.py

# ── Multi-Node Fleet Configuration ─────────────────────────────────────
FLEET_API_KEY = os.environ.get("CLAWSCOPE_FLEET_KEY", "")
FLEET_DB_PATH = None  # Set via CLI or auto-detected
FLEET_NODE_TIMEOUT = 300  # seconds before node is considered offline

# ── Stuck-Session Detection ────────────────────────────────────────────
STUCK_SESSION_TIMEOUT_SEC = 300   # 5 min silent → warning alert
STUCK_SESSION_CRITICAL_SEC = 900  # 15 min silent → critical alert
_STUCK_SESSION_MAX_WINDOW_SEC = 7200  # beyond 2 h, assume completed — stop alerting
_STUCK_SESSION_COOLDOWN_SEC = 1800  # per-session alert cooldown (30 min)
_stuck_session_cooldowns: dict = {}  # session_id → last alert timestamp

# ── Budget & Alert Configuration ───────────────────────────────────────
_budget_paused = False
_budget_paused_at = 0
_budget_paused_reason = ""
_budget_alert_cooldowns = {}  # rule_id -> last_fired_timestamp
_AGENT_DOWN_SECONDS = 300  # 5 min with no OTLP data = agent down alert

# ── Heartbeat Gap Alerting ─────────────────────────────────────────────
_last_heartbeat_ts = 0  # timestamp of last detected heartbeat event
_heartbeat_interval_sec = 1800  # default 30 min, auto-detected from config
_heartbeat_silent_since = 0  # when silence was first detected (0 = not silent)


def _detect_heartbeat_interval():
    """Read heartbeat interval from OpenClaw config."""
    global _heartbeat_interval_sec
    for cf in [
        os.path.expanduser("~/.clawdbot/openclaw.json"),
        os.path.expanduser("~/.openclaw/openclaw.json"),
    ]:
        try:
            with open(cf) as f:
                cfg = json.load(f)
            hb = cfg.get("agents", {}).get("defaults", {}).get("heartbeat", {})
            every = hb.get("every", "")
            if every:
                import re as _re_hb

                m = _re_hb.match(
                    r"^(\d+)\s*(m|min|h|hr|s|sec)?$", str(every).strip().lower()
                )
                if m:
                    val = int(m.group(1))
                    unit = m.group(2) or "m"
                    if unit.startswith("h"):
                        _heartbeat_interval_sec = val * 3600
                    elif unit.startswith("s"):
                        _heartbeat_interval_sec = val
                    else:
                        _heartbeat_interval_sec = val * 60
                    return
        except Exception:
            continue


def _record_heartbeat():
    """Record that a heartbeat event was observed."""
    global _last_heartbeat_ts, _heartbeat_silent_since
    _last_heartbeat_ts = time.time()
    _heartbeat_silent_since = 0  # reset silence tracker


def _detect_sandbox_metadata():
    """Detect sandbox environment metadata. Returns dict or None."""
    sandbox = {}
    # Check environment variables (set by container wrappers like NemoClaw, Docker, etc.)
    name = os.environ.get("SANDBOX_NAME") or os.environ.get("CONTAINER_NAME")
    stype = os.environ.get("SANDBOX_TYPE") or os.environ.get("CONTAINER_TYPE")
    status = os.environ.get("SANDBOX_STATUS", "running")
    # Check if running inside Docker
    in_docker = os.path.exists("/.dockerenv")
    if not in_docker:
        try:
            with open("/proc/1/cgroup", "r") as f:
                in_docker = "docker" in f.read() or "containerd" in f.read()
        except Exception:
            pass
    # Check openclaw.json for sandbox config
    cfg = _load_gw_config()
    sandbox_cfg = cfg.get("sandbox", {}) if isinstance(cfg, dict) else {}
    if isinstance(sandbox_cfg, dict) and sandbox_cfg:
        name = name or sandbox_cfg.get("name")
        stype = stype or sandbox_cfg.get("type")
        status = sandbox_cfg.get("status", status)
    if name or stype or in_docker:
        sandbox["name"] = name or ("Docker Container" if in_docker else "Unknown")
        sandbox["type"] = stype or ("docker" if in_docker else "unknown")
        sandbox["status"] = status
        return sandbox
    return None


def _detect_inference_metadata():
    """Detect inference provider metadata. Returns dict or None."""
    provider = os.environ.get("INFERENCE_PROVIDER")
    model = os.environ.get("INFERENCE_MODEL")
    # Check openclaw.json
    cfg = _load_gw_config()
    if isinstance(cfg, dict):
        inf_cfg = cfg.get("inference", {})
        if isinstance(inf_cfg, dict) and inf_cfg:
            provider = provider or inf_cfg.get("provider")
            model = model or inf_cfg.get("model")
        # Also check default model from standard config
        if not model:
            model = cfg.get("model") or cfg.get("default_model")
        if not provider and model:
            # Infer provider from model name
            m = (model or "").lower()
            if "claude" in m or "anthropic" in m:
                provider = "Anthropic"
            elif "gpt" in m or "o1" in m or "o3" in m or "o4" in m:
                provider = "OpenAI"
            elif "gemini" in m:
                provider = "Google"
            elif "llama" in m or "mistral" in m or "mixtral" in m:
                provider = "Local/Ollama"
    if provider or model:
        return {"provider": provider, "model": model}
    return None


def _detect_security_metadata():
    """Detect security posture metadata. Returns dict or None."""
    security = {}
    cfg = _load_gw_config()
    if isinstance(cfg, dict):
        sec_cfg = cfg.get("security", {})
        if isinstance(sec_cfg, dict):
            if "sandbox_enabled" in sec_cfg:
                security["sandbox_enabled"] = sec_cfg["sandbox_enabled"]
            if "network_policy" in sec_cfg:
                security["network_policy"] = sec_cfg["network_policy"]
        # Check exec security mode
        exec_cfg = cfg.get("exec", {})
        if isinstance(exec_cfg, dict) and exec_cfg.get("security"):
            security["exec_security"] = exec_cfg["security"]
        # Check if auth is configured
        if cfg.get("auth") or cfg.get("token"):
            security["auth_enabled"] = True
        # Check bind address
        bind = cfg.get("bind") or cfg.get("host")
        if bind:
            security["bind_address"] = bind
            security["localhost_only"] = bind in ("127.0.0.1", "localhost", "::1")
    # Check Docker sandbox
    if os.path.exists("/.dockerenv"):
        security["sandbox_enabled"] = True
        security["sandbox_type"] = "docker"
    if security:
        return security
    return None


def _get_heartbeat_status():
    """Return heartbeat gap status for the API."""
    now = time.time()
    interval = _heartbeat_interval_sec
    threshold = interval * 1.5
    gap_sec = (now - _last_heartbeat_ts) if _last_heartbeat_ts > 0 else 0
    status = "unknown"
    if _last_heartbeat_ts == 0:
        status = "unknown"
    elif gap_sec <= interval:
        status = "ok"
    elif gap_sec <= threshold:
        status = "warning"
    else:
        status = "silent"
    return {
        "status": status,
        "last_heartbeat_ts": _last_heartbeat_ts,
        "gap_seconds": int(gap_sec) if _last_heartbeat_ts > 0 else None,
        "interval_seconds": interval,
        "threshold_seconds": int(threshold),
        "silent_since": _heartbeat_silent_since
        if _heartbeat_silent_since > 0
        else None,
    }


# ── Agent-presence detection (no-agent empty-state, sibling of #1604) ──
# Distinct from ``_get_heartbeat_status``:
#   * heartbeat-status answers "has THIS install's daemon checked in yet?"
#     (transient race, resolves in ~30s — drives #1631's onboarding banner)
#   * detect_agent_install() answers "is there any underlying agent at
#     all?" (persistent until the user installs one — drives the
#     "No OpenClaw or NemoClaw detected" page-level empty-state).
# Cached 60s so every tab switch doesn't re-stat 4+ paths and shell out
# to ``shutil.which``.
_agent_presence_cache = {"ts": 0.0, "value": None}
_AGENT_PRESENCE_TTL_SEC = 60


def _openclaw_gateway_running():
    """True only if the OpenClaw gateway is actually live (pid alive or the
    JSON-RPC port is listening). Stat + a 200ms localhost probe; never raises."""
    home = os.environ.get("OPENCLAW_HOME") or os.path.expanduser("~/.openclaw")
    pid_path = os.path.join(home, "gateway", "gateway.pid")
    try:
        if os.path.exists(pid_path):
            with open(pid_path) as fh:
                pid = int((fh.read() or "0").strip())
            if pid > 0:
                os.kill(pid, 0)
                return True
    except (OSError, ValueError):
        pass
    try:
        import socket as _sock
        s = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        s.settimeout(0.2)
        rc = s.connect_ex(("127.0.0.1", 18789))
        s.close()
        return rc == 0
    except Exception:
        return False


def _detect_openclaw_install():
    """Return True only when OpenClaw is GENUINELY installed (a real artifact),
    not when only ClawScope's own ~/.openclaw scratch dir exists.

    ClawScope creates ~/.openclaw/workspace (it drops .clawmetry-fleet.db /
    .clawmetry-metrics.json there), so "the dir exists / is non-empty" is NOT a
    signal — that bare-dir heuristic false-positived OpenClaw on uninstalled
    machines (fixed 2026-05-30). Cheap stat-only checks; no subprocess, no DuckDB.
    """
    import shutil as _shutil
    # 0. The openclaw CLI on PATH or the app bundle — unambiguous install.
    if _shutil.which("openclaw") or os.path.isdir("/Applications/OpenClaw.app"):
        return True
    home = os.environ.get("OPENCLAW_HOME") or os.path.expanduser("~/.openclaw")
    if not home:
        return False
    # 1. Gateway PID file / live gateway — strongest "is/was running" signal.
    if os.path.exists(os.path.join(home, "gateway", "gateway.pid")):
        return True
    if _openclaw_gateway_running():
        return True
    # 2. Session JSONLs (agent has produced events at some point).
    sess_dir = os.path.join(home, "agents", "main", "sessions")
    if os.path.isdir(sess_dir):
        try:
            for name in os.listdir(sess_dir):
                if name.endswith(".jsonl"):
                    return True
        except OSError:
            pass
    # 3. Workspace marker files (SOUL.md / AGENTS.md / MEMORY.md) — a real
    # OpenClaw workspace, not ClawScope's scratch dir.
    ws = os.path.join(home, "workspace")
    for marker in ("SOUL.md", "AGENTS.md", "MEMORY.md"):
        if os.path.exists(os.path.join(ws, marker)):
            return True
    return False


def _detect_nemoclaw_install():
    """Return True if NemoClaw appears installed. Defers to the existing
    ``_detect_nemoclaw`` helper but only needs the boolean — avoids the
    expensive ``nemoclaw list`` subprocess call by short-circuiting on
    ``shutil.which`` and the config dir."""
    import shutil as _shutil
    if _shutil.which("nemoclaw"):
        return True
    cfg = os.path.expanduser("~/.nemoclaw")
    if os.path.isdir(cfg):
        try:
            if any(True for _ in os.scandir(cfg)):
                return True
        except OSError:
            pass
    return False


def _detect_any_local_data():
    """Return True if local DuckDB store has *any* events row. Used as the
    third leg of the no-agent decision so that an OpenClaw-less user who
    is none-the-less getting OTLP traces in still gets the normal UI."""
    try:
        from clawscope import local_store  # type: ignore
        store = local_store.get_store(read_only=True)
    except Exception:
        return False
    # Best-effort: any of these public query helpers returning a row means
    # "we have data". Wrapped in try/except so a missing-table on a half-
    # initialised DB never raises into the UI thread.
    for method, kwargs in (
        ("query_events", {"limit": 1}),
        ("query_heartbeats", {"limit": 1}),
    ):
        try:
            fn = getattr(store, method, None)
            if fn is None:
                continue
            rows = fn(**kwargs)
            if rows:
                return True
        except Exception:
            continue
    return False


def detect_agent_install():
    """Return ``{openclaw_detected, nemoclaw_detected, any_data, signals}``
    answering "is there an underlying agent producing data?".

    Cached for ``_AGENT_PRESENCE_TTL_SEC`` (60s) — every tab switch on the
    dashboard polls this; the underlying filesystem state changes on the
    order of minutes-hours, not milliseconds.
    """
    now = time.time()
    cached = _agent_presence_cache.get("value")
    if cached and (now - _agent_presence_cache["ts"]) < _AGENT_PRESENCE_TTL_SEC:
        return cached
    openclaw = bool(_detect_openclaw_install())
    openclaw_running = bool(_openclaw_gateway_running()) if openclaw else False
    nemoclaw = bool(_detect_nemoclaw_install())
    any_data = bool(_detect_any_local_data())
    signals = []
    if openclaw:
        signals.append("openclaw")
    if nemoclaw:
        signals.append("nemoclaw")
    if any_data:
        signals.append("local_data")
    payload = {
        "openclaw_detected": openclaw,
        "openclaw_running": openclaw_running,  # installed AND gateway live
        "nemoclaw_detected": nemoclaw,
        "any_data": any_data,
        "signals": signals,
        "no_agent": not (openclaw or nemoclaw or any_data),
    }
    _agent_presence_cache["ts"] = now
    _agent_presence_cache["value"] = payload
    return payload


# ── OTLP Metrics Store ─────────────────────────────────────────────────
METRICS_FILE = None  # Set via CLI/env, defaults to {WORKSPACE}/.clawmetry-metrics.json
_metrics_lock = threading.Lock()
_otel_last_received = 0  # timestamp of last OTLP data received

metrics_store = {
    "tokens": [],  # [{timestamp, input, output, total, model, channel, provider}]
    "cost": [],  # [{timestamp, usd, model, channel, provider}]
    "runs": [],  # [{timestamp, duration_ms, model, channel}]
    "messages": [],  # [{timestamp, channel, outcome, duration_ms}]
    "webhooks": [],  # [{timestamp, channel, type}]
    "queues": [],  # [{timestamp, channel, depth}]
}
MAX_STORE_ENTRIES = 10_000
STORE_RETENTION_DAYS = 14


def _metrics_file_path():
    """Get the path to the metrics persistence file."""
    if METRICS_FILE:
        return METRICS_FILE
    if WORKSPACE:
        return os.path.join(WORKSPACE, ".clawmetry-metrics.json")
    return os.path.expanduser("~/.clawmetry-metrics.json")


def _load_metrics_from_disk():
    """Load persisted metrics on startup."""
    global metrics_store, _otel_last_received
    path = _metrics_file_path()
    if not os.path.exists(path):
        return
    try:
        with open(path, "r") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in metrics_store:
                if key in data and isinstance(data[key], list):
                    metrics_store[key] = data[key][-MAX_STORE_ENTRIES:]
            _otel_last_received = data.get("_last_received", 0)
        _expire_old_entries()
    except json.JSONDecodeError as e:
        print(f"[warn]  Warning: Failed to parse metrics file {path}: {e}")
        # Create backup of corrupted file
        backup_path = f"{path}.corrupted.{int(time.time())}"
        try:
            os.rename(path, backup_path)
            print(f"💾 Corrupted file backed up to {backup_path}")
        except OSError:
            pass
    except (IOError, OSError) as e:
        print(f"[warn]  Warning: Failed to read metrics file {path}: {e}")
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error loading metrics: {e}")


def _save_metrics_to_disk():
    """Persist metrics store to JSON file."""
    path = _metrics_file_path()
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        data = {}
        with _metrics_lock:
            for k in metrics_store:
                data[k] = list(metrics_store[k])
        data["_last_received"] = _otel_last_received
        data["_saved_at"] = time.time()
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[warn]  Warning: Failed to save metrics to {path}: {e}")
        if "No space left on device" in str(e):
            print("💾 Disk full! Consider cleaning up old files or expanding storage.")
    except json.JSONEncodeError as e:
        print(f"[warn]  Warning: Failed to serialize metrics data: {e}")
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error saving metrics: {e}")


def _expire_old_entries():
    """Remove entries older than STORE_RETENTION_DAYS."""
    cutoff = time.time() - (STORE_RETENTION_DAYS * 86400)
    with _metrics_lock:
        for key in metrics_store:
            metrics_store[key] = [
                e for e in metrics_store[key] if e.get("timestamp", 0) > cutoff
            ][-MAX_STORE_ENTRIES:]


def _add_metric(category, entry):
    """Add an entry to the metrics store (thread-safe)."""
    global _otel_last_received
    with _metrics_lock:
        metrics_store[category].append(entry)
        if len(metrics_store[category]) > MAX_STORE_ENTRIES:
            metrics_store[category] = metrics_store[category][-MAX_STORE_ENTRIES:]
        _otel_last_received = time.time()
    # Check budget on cost entries
    if category == "cost":
        try:
            _budget_check()
        except Exception:
            pass


def _metrics_flush_loop():
    """Background thread: save metrics to disk every 60 seconds."""
    while True:
        time.sleep(60)
        try:
            _expire_old_entries()
            _save_metrics_to_disk()
        except KeyboardInterrupt:
            print("📊 Metrics flush loop shutting down...")
            break
        except Exception as e:
            print(f"[warn]  Warning: Error in metrics flush loop: {e}")
            # Continue running despite errors


def _start_metrics_flush_thread():
    """Start the background metrics flush thread."""
    t = threading.Thread(target=_metrics_flush_loop, daemon=True)
    t.start()


def _has_otel_data():
    """Check if we have any OTLP metrics data."""
    return any(len(metrics_store[k]) > 0 for k in metrics_store)


# ── Multi-Node Fleet Database ───────────────────────────────────────────

_fleet_db_lock = threading.Lock()


def _fleet_db_path():
    """Get path to the fleet SQLite database.

    Always uses ~/.clawscope/fleet.db, creating the directory if needed.
    The curl installer creates ~/.clawscope/ but we must not rely on that --
    this function is the authoritative path and ensures the dir exists.

    Falls back to a workspace-relative path when WORKSPACE is set (dev mode).
    """
    if FLEET_DB_PATH:
        return FLEET_DB_PATH
    if WORKSPACE:
        return os.path.join(WORKSPACE, ".clawmetry-fleet.db")
    # Always use ~/.clawscope/fleet.db -- create the dir if the installer
    # has not run yet or this is a fresh pip install without curl | bash.
    preferred_dir = os.path.expanduser("~/.clawscope")
    try:
        os.makedirs(preferred_dir, exist_ok=True)
    except OSError:
        pass  # makedirs failed (permissions?), fall through to legacy path
    if os.path.isdir(preferred_dir):
        return os.path.join(preferred_dir, "fleet.db")
    # Last resort: legacy flat file in home dir (pre-installer environments)
    return os.path.expanduser("~/.clawmetry-fleet.db")


def _fleet_db():
    """Get a SQLite connection to the fleet database."""
    path = _fleet_db_path()
    # Ensure parent directory exists (defence-in-depth: guards against callers
    # that bypass _fleet_init_db, and older code paths that skipped makedirs).
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    db = _sqlite3.connect(path, timeout=10)
    db.row_factory = _sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    return db


def _fleet_init_db():
    """Initialize fleet database tables."""
    path = _fleet_db_path()
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    db = _fleet_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS nodes (
            node_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            hostname TEXT,
            tags TEXT,
            api_key_hash TEXT,
            version TEXT,
            registered_at REAL,
            last_seen_at REAL,
            status TEXT DEFAULT 'unknown'
        );
        CREATE TABLE IF NOT EXISTS node_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL,
            timestamp REAL NOT NULL,
            metrics_json TEXT NOT NULL,
            FOREIGN KEY (node_id) REFERENCES nodes(node_id)
        );
        CREATE INDEX IF NOT EXISTS idx_node_metrics_node_ts
            ON node_metrics(node_id, timestamp DESC);
    """)
    db.close()


def _fleet_check_key(req):
    """Validate fleet API key from request header. Returns True if valid."""
    if not FLEET_API_KEY:
        return True  # No key configured = open (for dev/testing)
    key = req.headers.get("X-Fleet-Key", "")
    return hmac.compare_digest(key, FLEET_API_KEY)


def _fleet_update_statuses():
    """Update node statuses based on last_seen_at."""
    cutoff = time.time() - FLEET_NODE_TIMEOUT
    with _fleet_db_lock:
        db = _fleet_db()
        db.execute(
            "UPDATE nodes SET status = 'offline' WHERE last_seen_at < ? AND status != 'offline'",
            (cutoff,),
        )
        db.commit()
        db.close()


def _fleet_prune_metrics():
    """Remove metrics older than 7 days."""
    cutoff = time.time() - (7 * 86400)
    with _fleet_db_lock:
        db = _fleet_db()
        db.execute("DELETE FROM node_metrics WHERE timestamp < ?", (cutoff,))
        db.commit()
        db.close()


def _fleet_maintenance_loop():
    """Background thread: update statuses and prune old metrics."""
    while True:
        time.sleep(300)  # every 5 minutes
        try:
            _fleet_update_statuses()
            _fleet_prune_metrics()
        except Exception as e:
            print(f"Warning: Fleet maintenance error: {e}")


def _start_fleet_maintenance_thread():
    """Start the background fleet maintenance thread."""
    t = threading.Thread(target=_fleet_maintenance_loop, daemon=True)
    t.start()


# ── Stuck-Session Health Loop ──────────────────────────────────────────


def _check_stuck_sessions() -> None:
    """Fire a stuck_session alert for any session silent longer than STUCK_SESSION_TIMEOUT_SEC.

    Uses the session's updatedAt (ms) as the last-activity proxy.  For the
    gateway-RPC path, sessions.list only contains live sessions, making this
    reliable.  For the file-based fallback, file mtime serves as the proxy;
    we cap the upper window at 2 h to avoid alerting on sessions that simply
    finished without a terminal event.
    """
    global _stuck_session_cooldowns
    now = time.time()
    try:
        sessions = _get_sessions()
    except Exception:
        return
    for s in sessions:
        sid = s.get("sessionId", "")
        if not sid:
            continue
        # Don't alert on ClawScope's own helper sessions (clawscope-fix /
        # clawscope-selfevolve / clawscope-mem-probe …) — they're our plumbing,
        # not the user's agent activity. Override: CLAWSCOPE_SHOW_INTERNAL_SESSIONS=1.
        from clawscope.config import hide_clawscope_session
        if hide_clawscope_session(sid):
            continue
        updated_ms = s.get("updatedAt") or 0
        if not updated_ms:
            continue
        age_sec = now - (updated_ms / 1000.0)
        if age_sec < STUCK_SESSION_TIMEOUT_SEC:
            continue  # still active
        if age_sec > _STUCK_SESSION_MAX_WINDOW_SEC:
            continue  # too old — likely completed, not stuck
        last_alerted = _stuck_session_cooldowns.get(sid, 0)
        if now - last_alerted < _STUCK_SESSION_COOLDOWN_SEC:
            continue
        _stuck_session_cooldowns[sid] = now
        severity = "critical" if age_sec >= STUCK_SESSION_CRITICAL_SEC else "warning"
        minutes = int(age_sec / 60)
        # Build a richer, human-readable label so users see WHAT got stuck, not
        # a UUID prefix. Order of preference: first user prompt (= the actual
        # task the agent was given) → displayName (if it isn't just a UUID
        # prefix itself) → channel + agent + model fallback → UUID prefix.
        label = _stuck_session_label(s, sid)
        agent = s.get("agent", "main")
        msg = (
            f'Session "{label}" appears stuck — no activity for {minutes} min'
            f" (agent: {agent})"
        )
        # rule_id carries the FULL session id (was [:32] truncated, which broke
        # frontend deep-links for standard UUID/UUID-ish session keys). Exact
        # match still works for cooldown lookup.
        _fire_alert(f"stuck_session_{sid}", "stuck_session", msg, severity=severity)


_UUIDISH_RE = _re.compile(r"^[0-9a-f]{6,}([-_][0-9a-f]+)*$", _re.I)


def _stuck_session_label(sess: dict, sid: str) -> str:
    """Render a human-readable label for the stuck-session banner.

    Tries (in order): the session's first user prompt (the actual task) →
    the gateway-supplied displayName (if it isn't a bare UUID) → a context
    blurb (channel · agent · model) → a UUID prefix. Bounded to ~60 chars.
    Never raises — falls through to ``sid[:16]`` on any error so the alert
    still fires.
    """
    try:
        prompt = _first_user_prompt_for_session(sid)
        if prompt:
            return prompt[:60] + ("…" if len(prompt) > 60 else "")
        name = (sess.get("displayName") or "").strip()
        # Skip pure UUID-prefix display names (the gateway returns these when
        # the agent never set a real one — they're noise to the user).
        if name and not _UUIDISH_RE.match(name):
            return name[:60]
        bits = [b for b in (sess.get("channel"), sess.get("agent"), sess.get("model")) if b]
        if bits:
            return " · ".join(str(b) for b in bits)[:60]
    except Exception:
        pass
    return sid[:16]


def _first_user_prompt_for_session(sid: str) -> str:
    """Return the first user-message text from the session JSONL, truncated.

    The user prompt is the most informative single piece of context for a
    stuck session (it's the task the agent was given). Read just enough of
    the file to extract it; bail on any error (network-mounted dirs, missing
    file, malformed lines) — the caller has a safe fallback. PR docs:
    matches ``_extract_spawn_task`` shape (dashboard.py:14825) but as a
    module-level helper so other features can reuse it.
    """
    try:
        sessions_dir = _get_sessions_dir()
        fpath = os.path.join(sessions_dir, sid + ".jsonl")
        if not os.path.isfile(fpath):
            return ""
        with open(fpath) as f:
            for line in f:
                try:
                    obj = json.loads(line.strip())
                except (json.JSONDecodeError, ValueError):
                    continue
                # OpenClaw v3 normalises to {type:"prompt.submitted",
                # data:{finalPromptText:...}}; legacy event shape is
                # {type:"message", message:{role:"user", content:...}}.
                if obj.get("type") in ("prompt.submitted",) or obj.get("_v3_type") == "prompt.submitted":
                    txt = (obj.get("data", {}) or {}).get("finalPromptText") or obj.get("finalPromptText")
                    if isinstance(txt, str) and txt.strip():
                        return txt.strip()
                if obj.get("type") == "message":
                    m = obj.get("message", {}) or {}
                    if m.get("role") != "user":
                        continue
                    content = m.get("content", "")
                    if isinstance(content, str) and content.strip():
                        return content.strip()
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                t = block.get("text", "")
                                if isinstance(t, str) and t.strip():
                                    return t.strip()
    except Exception:
        pass
    return ""


def _session_health_loop() -> None:
    """Background thread: check for stuck sessions every 30 s."""
    while True:
        time.sleep(30)
        try:
            _check_stuck_sessions()
        except Exception as e:
            print(f"Warning: stuck-session check error: {e}")


def _start_session_health_thread() -> None:
    """Start the background stuck-session detection thread."""
    t = threading.Thread(target=_session_health_loop, daemon=True)
    t.start()


# ── Budget & Alert Database ────────────────────────────────────────────


def _budget_init_db():
    """Initialize budget and alert tables in the fleet database."""
    db = _fleet_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS budget_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alert_rules (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            threshold REAL NOT NULL,
            channels TEXT NOT NULL,
            cooldown_min INTEGER DEFAULT 30,
            enabled INTEGER DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alert_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT,
            type TEXT NOT NULL,
            message TEXT NOT NULL,
            channel TEXT NOT NULL,
            fired_at REAL NOT NULL,
            acknowledged INTEGER DEFAULT 0,
            ack_at REAL,
            FOREIGN KEY (rule_id) REFERENCES alert_rules(id)
        );
        CREATE INDEX IF NOT EXISTS idx_alert_history_fired
            ON alert_history(fired_at DESC);
        CREATE INDEX IF NOT EXISTS idx_alert_history_rule
            ON alert_history(rule_id, fired_at DESC);
    """)
    db.close()


def _get_budget_config():
    """Get all budget config as a dict."""
    defaults = {
        "daily_limit": 0,
        "weekly_limit": 0,
        "monthly_limit": 0,
        "auto_pause_enabled": False,
        "auto_pause_threshold_pct": 100,
        "auto_pause_threshold_usd": 0,
        "auto_pause_action": "pause",
        "warning_threshold_pct": 80,
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        # Issue #555 Phase 1 — hard budget cap. Distinct from
        # ``*_limit`` (soft, warning-thresholded). When ``*_cap_usd`` is
        # > 0 and current spend meets/exceeds it, ``_is_over_cap()``
        # returns True and the dashboard banner shows the resume CTA.
        # ``session_cap_usd`` is accepted now and consumed by per-session
        # accounting in Phase 2.
        "daily_cap_usd": 0.0,
        "monthly_cap_usd": 0.0,
        "session_cap_usd": 0.0,
    }
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute("SELECT key, value FROM budget_config").fetchall()
            db.close()
        for row in rows:
            k = row["key"]
            v = row["value"]
            if k in defaults:
                if isinstance(defaults[k], bool):
                    defaults[k] = v.lower() in ("true", "1", "yes")
                elif isinstance(defaults[k], (int, float)):
                    try:
                        defaults[k] = float(v)
                    except ValueError:
                        pass
                else:
                    defaults[k] = v
    except Exception:
        pass
    return defaults


def _set_budget_config(updates):
    """Update budget config keys."""
    now = time.time()
    with _fleet_db_lock:
        db = _fleet_db()
        for k, v in updates.items():
            db.execute(
                "INSERT OR REPLACE INTO budget_config (key, value, updated_at) VALUES (?, ?, ?)",
                (k, str(v), now),
            )
        db.commit()
        db.close()


_SEVERITY_LEVELS = {"info": 0, "warning": 1, "critical": 2}
_SEVERITY_COLORS_SLACK = {"info": "#36a64f", "warning": "#f59e0b", "critical": "#ef4444"}
_SEVERITY_COLORS_DISCORD = {"info": 3581519, "warning": 16023040, "critical": 15680580}


def _default_alerts_webhook_config():
    return {
        "webhook_url": "",
        "slack_webhook_url": "",
        "discord_webhook_url": "",
        # PagerDuty Events API v2 integration key (32-char hex). Empty = disabled.
        "pagerduty_routing_key": "",
        # OpsGenie API key (Authorization: GenieKey ...). Empty = disabled.
        "opsgenie_api_key": "",
        # Optional EU host override for OpsGenie ("https://api.eu.opsgenie.com").
        "opsgenie_api_url": "",
        "cost_spike_alerts": True,
        "agent_error_rate_alerts": True,
        "security_posture_changes": True,
        "min_severity": "warning",
    }


def _load_alerts_webhook_config():
    cfg = _default_alerts_webhook_config()
    try:
        if os.path.exists(_ALERTS_CONFIG_FILE):
            with open(_ALERTS_CONFIG_FILE, "r") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in cfg:
                    if k in data:
                        cfg[k] = data[k]
                if "min_severity" in data:
                    cfg["min_severity"] = data["min_severity"]
    except Exception:
        pass
    return cfg


def _save_alerts_webhook_config(updates):
    cfg = _load_alerts_webhook_config()
    allowed = {
        "webhook_url", "slack_webhook_url", "discord_webhook_url",
        "pagerduty_routing_key", "opsgenie_api_key", "opsgenie_api_url",
        "cost_spike_alerts", "agent_error_rate_alerts", "security_posture_changes",
        "min_severity",
    }
    for k in allowed:
        if k in updates:
            cfg[k] = updates[k]
    try:
        os.makedirs(os.path.dirname(_ALERTS_CONFIG_FILE), exist_ok=True)
        with open(_ALERTS_CONFIG_FILE, "w") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass
    return cfg


def _should_send_webhook_for_type(alert_type):
    cfg = _load_alerts_webhook_config()
    if alert_type in (
        "cost_spike",
        "daily_threshold_breached",
        "weekly_threshold_breached",
    ):
        return bool(cfg.get("cost_spike_alerts", True))
    if alert_type == "agent_error_rate":
        return bool(cfg.get("agent_error_rate_alerts", True))
    if alert_type == "security_posture_change":
        return bool(cfg.get("security_posture_changes", True))
    return True


def _severity_passes_filter(severity):
    """Return True if the given severity meets the configured minimum threshold."""
    cfg = _load_alerts_webhook_config()
    min_sev = str(cfg.get("min_severity", "warning")).lower()
    min_level = _SEVERITY_LEVELS.get(min_sev, 1)
    sev_level = _SEVERITY_LEVELS.get(str(severity).lower(), 1)
    return sev_level >= min_level


def _send_slack_alert(message, severity="warning", title="ClawScope Alert"):
    """Send a Slack-formatted attachment alert using the configured Slack webhook URL."""
    cfg = _load_alerts_webhook_config()
    url = str(cfg.get("slack_webhook_url", "")).strip()
    if not url:
        return
    color = _SEVERITY_COLORS_SLACK.get(str(severity).lower(), "#f59e0b")
    payload = {
        "attachments": [
            {
                "color": color,
                "title": title,
                "text": message,
                "footer": "ClawScope",
                "ts": int(time.time()),
                "fields": [
                    {"title": "Severity", "value": severity.upper(), "short": True},
                ],
            }
        ]
    }
    _send_webhook_alert(url, payload, payload_type="generic")


def _send_discord_alert(message, severity="warning", title="ClawScope Alert"):
    """Send a Discord embed alert using the configured Discord webhook URL."""
    cfg = _load_alerts_webhook_config()
    url = str(cfg.get("discord_webhook_url", "")).strip()
    if not url:
        return
    color = _SEVERITY_COLORS_DISCORD.get(str(severity).lower(), 16023040)
    payload = {
        "embeds": [
            {
                "title": title,
                "description": message,
                "color": color,
                "fields": [
                    {"name": "Severity", "value": severity.upper(), "inline": True},
                ],
                "footer": {"text": "ClawScope"},
                "timestamp": datetime.utcfromtimestamp(time.time()).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
        ]
    }
    _send_webhook_alert(url, payload, payload_type="generic")


def _dispatch_alert(title, message, severity="warning", alert_type=None):
    """Dispatch an alert to all configured channels (Slack, Discord, generic webhook).

    Respects the global min_severity filter and per-type toggles.
    Called automatically from _fire_alert() so all alerts reach webhook channels.
    """
    if not _severity_passes_filter(severity):
        return
    if alert_type and not _should_send_webhook_for_type(alert_type):
        return
    cfg = _load_alerts_webhook_config()
    generic_url = str(cfg.get("webhook_url", "")).strip()
    slack_url = str(cfg.get("slack_webhook_url", "")).strip()
    discord_url = str(cfg.get("discord_webhook_url", "")).strip()

    if generic_url:
        payload = {
            "type": alert_type or "alert",
            "title": title,
            "message": message,
            "severity": severity,
            "timestamp": time.time(),
        }
        _send_webhook_alert(generic_url, payload, payload_type="generic")
    if slack_url:
        _send_slack_alert(message, severity=severity, title=title)
    if discord_url:
        _send_discord_alert(message, severity=severity, title=title)


def _dispatch_configured_webhooks(alert_type, payload):
    if not _should_send_webhook_for_type(alert_type):
        return
    cfg = _load_alerts_webhook_config()
    generic_url = str(cfg.get("webhook_url", "")).strip()
    slack_url = str(cfg.get("slack_webhook_url", "")).strip()
    discord_url = str(cfg.get("discord_webhook_url", "")).strip()
    if generic_url:
        _send_webhook_alert(generic_url, payload, payload_type="generic")
    if slack_url:
        _send_webhook_alert(slack_url, payload, payload_type="slack")
    if discord_url:
        _send_webhook_alert(discord_url, payload, payload_type="discord")


def _fire_alert(rule_id, alert_type, message, channels=None, severity="warning"):
    """Fire an alert with cooldown check and dispatch to configured webhook channels."""
    global _budget_alert_cooldowns
    now = time.time()

    # Check cooldown (default 30 min for budget alerts)
    cooldown_sec = 1800
    last_fired = _budget_alert_cooldowns.get(rule_id, 0)
    if now - last_fired < cooldown_sec:
        return

    _budget_alert_cooldowns[rule_id] = now

    # Save to alert history
    if channels is None:
        channels = ["banner"]
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            for ch in channels:
                db.execute(
                    "INSERT INTO alert_history (rule_id, type, message, channel, fired_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (rule_id, alert_type, message, ch, now),
                )
            db.commit()
            db.close()
    except Exception as e:
        print(f"Warning: Failed to save alert history: {e}")

    # Send to explicit channels (telegram, banner, webhook)
    for ch in channels:
        if ch == "telegram":
            _send_telegram_alert(message)
        elif ch == "webhook":
            pass  # legacy: webhook dispatch now handled below via _dispatch_alert

    # LLM-narrated enrichment (issue #1412, Feature C).  Replaces the raw
    # threshold string with a 1-3 sentence human explanation when the LLM is
    # available and the event hasn't been coalesced.  Falls back silently.
    try:
        from clawscope import narrator as _narrator
        _narrated = _narrator.narrate(
            alert_type or "threshold",
            {"message": message, "rule_id": rule_id, "alert_type": alert_type,
             "severity": severity},
        )
        if _narrated:
            message = _narrated
    except Exception:
        pass

    # Always dispatch to configured alert channels (Slack / Discord / generic webhook)
    _dispatch_alert(
        title=f"ClawScope Alert [{alert_type}]",
        message=message,
        severity=severity,
        alert_type=alert_type,
    )


def _send_telegram_alert(message):
    """Send alert via direct Telegram API (preferred) or gateway fallback."""
    try:
        cfg = _get_budget_config()
        token = str(cfg.get("telegram_bot_token", "")).strip()
        chat_id = str(cfg.get("telegram_chat_id", "")).strip()
        if token and chat_id:
            import urllib.request

            url = f"https://api.telegram.org/bot{token}/sendMessage"
            payload = json.dumps(
                {
                    "chat_id": chat_id,
                    "text": f"[ClawScope Alert] {message}",
                    "parse_mode": "Markdown",
                }
            ).encode()
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=10)
            return
    except Exception as e:
        print(f"Warning: Direct Telegram alert failed: {e}")
    try:
        _gw_invoke(
            "message",
            {
                "action": "send",
                "message": f"[ClawScope Alert] {message}",
            },
        )
    except Exception:
        pass


# PagerDuty and OpsGenie integration constants. The actual payload
# builders + transport moved to the closed-source clawscope-pro package
# (clawscope_pro/sinks/{pagerduty,opsgenie}.py) per the open-core plan.
# These constants are public URLs / trivial maps and stay in OSS so the
# alerts/webhook-test endpoint can reference them for its UI hints
# without importing the closed package.
_PD_SEVERITY = {"info": "info", "warning": "warning", "error": "error", "critical": "critical"}
_OG_PRIORITY = {"info": "P5", "warning": "P3", "error": "P2", "critical": "P1"}
_PD_EVENTS_URL = "https://events.pagerduty.com/v2/enqueue"
_OG_DEFAULT_API_URL = "https://api.opsgenie.com/v2/alerts"


def _pro_sinks():
    """Local-only build: no cloud sinks. Always returns ``None``.

    Cached implicitly by the Python import system; first miss pays one
    ImportError, subsequent misses are a dict lookup.
    """
    return None


def _build_pagerduty_payload(alert_data: dict, routing_key: str) -> dict:
    """Delegate to clawscope-pro's PD payload builder.

    Returns ``{}`` when the closed package is not installed so callers
    can detect "no payload built" without exception handling. Public OSS
    cannot actually send PagerDuty events (sink delegation no-ops); this
    helper is here only for tests and for backward-compatible signatures
    in routes/alerts.py callers.
    """
    sinks = _pro_sinks()
    if sinks is None:
        return {}
    try:
        return sinks.build_pagerduty_payload(alert_data, routing_key)
    except Exception:
        return {}


def _build_opsgenie_payload(alert_data: dict) -> dict:
    """Delegate to clawscope-pro's OpsGenie payload builder. Returns
    ``{}`` when the closed package is not installed."""
    sinks = _pro_sinks()
    if sinks is None:
        return {}
    try:
        return sinks.build_opsgenie_payload(alert_data)
    except Exception:
        return {}


def _send_webhook_alert(url, alert_data, payload_type="generic"):
    """Send alert to a webhook URL (generic JSON, Slack attachment, Discord
    embed). PagerDuty + OpsGenie are delegated to clawscope-pro when
    installed; when not installed the call is a no-op (Pro feature).
    """
    # PagerDuty + OpsGenie moved to clawscope-pro/sinks/. Delegate when
    # the closed package is installed; log + return when it isn't (so
    # OSS-only callers don't pretend the alert went out).
    if payload_type in ("pagerduty", "opsgenie"):
        import logging as _lg
        _wh_log = _lg.getLogger("clawscope.dashboard.webhook")
        sinks = _pro_sinks()
        if sinks is None:
            _wh_log.info(
                "_send_webhook_alert: %s sink requires clawscope-pro "
                "(install with a license key, or use Cloud Pro). "
                "Alert dropped.", payload_type,
            )
            return
        try:
            if payload_type == "pagerduty":
                routing_key = str(alert_data.get("_pd_routing_key", "")).strip()
                if not routing_key:
                    return
                sinks.send_pagerduty(alert_data, routing_key)
            else:
                api_key = str(alert_data.get("_og_api_key", "")).strip()
                if not api_key:
                    return
                og_url = (url or "").strip() or None
                sinks.send_opsgenie(alert_data, api_key, api_url=og_url)
        except Exception as exc:
            _wh_log.warning("_send_webhook_alert: %s delegation failed: %s", payload_type, exc)
        return

    try:
        import urllib.request as _ur

        extra_headers: dict[str, str] = {}
        if payload_type == "discord":
            message_text = (
                alert_data.get("message")
                or "[{t}] cost=${c} threshold=${th}".format(
                    t=alert_data.get("type", "alert"),
                    c=alert_data.get("cost_usd", 0),
                    th=alert_data.get("threshold", 0),
                )
            )
            severity = str(alert_data.get("severity", "warning")).lower()
            color = _SEVERITY_COLORS_DISCORD.get(severity, 16023040)
            body = {
                "embeds": [
                    {
                        "title": alert_data.get("title", "ClawScope Alert"),
                        "description": message_text,
                        "color": color,
                        "fields": [
                            {"name": "Severity", "value": severity.upper(), "inline": True},
                            {"name": "Type", "value": str(alert_data.get("type", "alert")), "inline": True},
                        ],
                        "footer": {"text": "ClawScope"},
                        "timestamp": datetime.utcfromtimestamp(time.time()).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    }
                ]
            }
        elif payload_type == "slack":
            message_text = (
                alert_data.get("message")
                or "[{t}] cost=${c} threshold=${th}".format(
                    t=alert_data.get("type", "alert"),
                    c=alert_data.get("cost_usd", 0),
                    th=alert_data.get("threshold", 0),
                )
            )
            severity = str(alert_data.get("severity", "warning")).lower()
            color = _SEVERITY_COLORS_SLACK.get(severity, "#f59e0b")
            body = {
                "attachments": [
                    {
                        "color": color,
                        "title": alert_data.get("title", "ClawScope Alert"),
                        "text": message_text,
                        "footer": "ClawScope",
                        "ts": int(time.time()),
                        "fields": [
                            {"title": "Severity", "value": severity.upper(), "short": True},
                            {"title": "Type", "value": str(alert_data.get("type", "alert")), "short": True},
                        ],
                    }
                ]
            }
        else:
            body = alert_data
            target_url = url
        # PD/OpsGenie branches set their own target_url; everything else uses
        # the caller-supplied url (covers generic / slack / discord).
        if payload_type not in ("pagerduty", "opsgenie"):
            target_url = url
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        headers.update(extra_headers)
        req = _ur.Request(
            target_url,
            data=data,
            headers=headers,
            method="POST",
        )
        _ur.urlopen(req, timeout=10)
    except Exception:
        pass


def _dispatch_alert_to_all_sinks(alert_data: dict) -> list[str]:
    """Send an alert to every configured sink in one shot.

    Returns the list of sinks that were attempted (e.g. ``["slack",
    "pagerduty"]``). Used by the dispatcher hooks + the /test endpoint.
    Each ``_send_webhook_alert`` call is best-effort: failures are
    swallowed so a flaky vendor doesn't break the rest of the fan-out.
    """
    cfg = _load_alerts_webhook_config()
    sent: list = []
    url = str(cfg.get("webhook_url", "")).strip()
    if url:
        _send_webhook_alert(url, alert_data, payload_type="generic")
        sent.append("generic")
    slack = str(cfg.get("slack_webhook_url", "")).strip()
    if slack:
        _send_webhook_alert(slack, alert_data, payload_type="slack")
        sent.append("slack")
    discord = str(cfg.get("discord_webhook_url", "")).strip()
    if discord:
        _send_webhook_alert(discord, alert_data, payload_type="discord")
        sent.append("discord")
    pd_key = str(cfg.get("pagerduty_routing_key", "")).strip()
    if pd_key:
        # Stash the key on the payload so the formatter can read it; it
        # never leaks into outbound generic/slack/discord bodies because
        # they don't read the underscore-prefixed keys.
        _send_webhook_alert(
            "",  # ignored; PD uses the fixed enqueue endpoint
            dict(alert_data, _pd_routing_key=pd_key),
            payload_type="pagerduty",
        )
        sent.append("pagerduty")
    og_key = str(cfg.get("opsgenie_api_key", "")).strip()
    if og_key:
        og_url = str(cfg.get("opsgenie_api_url", "")).strip() or _OG_DEFAULT_API_URL
        _send_webhook_alert(
            og_url,
            dict(alert_data, _og_api_key=og_key),
            payload_type="opsgenie",
        )
        sent.append("opsgenie")
    return sent


def _get_alert_rules():
    """Get all alert rules."""
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute(
                "SELECT * FROM alert_rules ORDER BY created_at DESC"
            ).fetchall()
            db.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _get_alert_history(limit=50):
    """Get recent alert history."""
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute(
                "SELECT * FROM alert_history ORDER BY fired_at DESC LIMIT ?", (limit,)
            ).fetchall()
            db.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _get_active_alerts():
    """Get unacknowledged alerts from last 24h."""
    cutoff = time.time() - 86400
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute(
                "SELECT * FROM alert_history WHERE acknowledged = 0 AND fired_at > ? "
                "ORDER BY fired_at DESC LIMIT 20",
                (cutoff,),
            ).fetchall()
            db.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _detect_error_spikes():
    """Scan recent session JSONL files for per-agent error spikes (GH#954).

    Fires one grouped alert when a session emits >= ERROR_SPIKE_THRESHOLD
    error events within the last ERROR_SPIKE_WINDOW_SEC seconds, instead of
    N separate alerts.  Dedup is handled by _fire_alert's per-rule_id cooldown.
    """
    from collections import Counter as _Counter

    now = time.time()
    window_start = now - _ERROR_SPIKE_WINDOW_SEC
    sessions_dir = _get_sessions_dir()
    if not os.path.isdir(sessions_dir):
        return

    for fname in os.listdir(sessions_dir):
        if not fname.endswith(".jsonl"):
            continue
        if ".deleted." in fname or ".trajectory." in fname or ".checkpoint." in fname:
            continue
        fpath = os.path.join(sessions_dir, fname)
        try:
            if os.path.getmtime(fpath) < window_start - 5:
                continue
        except OSError:
            continue

        sid = fname[: -len(".jsonl")]
        error_events = []
        try:
            with open(fpath, "r") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("type") != "error":
                        continue
                    raw_ts = (
                        obj.get("timestamp")
                        or obj.get("time")
                        or obj.get("created_at")
                    )
                    dt = _parse_event_timestamp(raw_ts, None)
                    if dt is None:
                        continue
                    try:
                        ts = dt.timestamp()
                    except Exception:
                        continue
                    if ts < window_start:
                        continue
                    error_events.append(obj)
        except OSError:
            continue

        if len(error_events) < _ERROR_SPIKE_THRESHOLD:
            continue

        msgs = []
        for ev in error_events:
            raw = ev.get("error") or ev.get("message") or ev.get("content") or ""
            if isinstance(raw, dict):
                raw = raw.get("content") or raw.get("text") or str(raw)
            msgs.append(str(raw)[:80])
        dominant = _Counter(msgs).most_common(1)[0][0] if msgs else "unknown error"

        agent_label = sid if len(sid) <= 24 else sid[:24]
        count = len(error_events)
        alert_msg = (
            f"Error spike: {agent_label}: {dominant} "
            f"({count}× in {_ERROR_SPIKE_WINDOW_SEC}s)"
        )
        rule_id = (
            "error_spike_"
            + sid[:20]
            + "_"
            + dominant[:30].replace(" ", "_").replace("/", "_")
        )
        _fire_alert(
            rule_id=rule_id,
            alert_type="error_spike",
            message=alert_msg,
            channels=["banner"],
            severity="error",
        )


def _budget_monitor_loop():
    """Background thread: check for anomalies, agent-down, and custom alert rules."""
    global \
        _budget_alert_cooldowns, \
        _security_posture_hash, \
        _budget_paused, \
        _budget_paused_at, \
        _budget_paused_reason
    while True:
        time.sleep(60)
        try:
            now = time.time()

            # Agent-down check
            if (
                _otel_last_received > 0
                and (now - _otel_last_received) > _AGENT_DOWN_SECONDS
            ):
                _fire_alert(
                    rule_id="agent_down",
                    alert_type="agent_down",
                    message=f"Agent appears down: no OTLP data for {int((now - _otel_last_received) / 60)} minutes",
                    channels=["banner", "telegram"],
                )

            # Heartbeat gap check
            if _last_heartbeat_ts > 0:
                hb_gap = now - _last_heartbeat_ts
                hb_threshold = _heartbeat_interval_sec * 1.5
                if hb_gap > hb_threshold:
                    if _heartbeat_silent_since == 0:
                        globals()["_heartbeat_silent_since"] = now
                    gap_min = int(hb_gap / 60)
                    _fire_alert(
                        rule_id="heartbeat_gap",
                        alert_type="heartbeat_silent",
                        message=f"Agent heartbeat silent for {gap_min} minutes (expected every {int(_heartbeat_interval_sec / 60)}m)",
                        channels=["banner", "telegram"],
                    )

            # Anomaly check: today's cost > 2x 7-day average
            status = _get_budget_status()
            daily_spent = status["daily_spent"]
            if daily_spent > 0:
                week_avg = (
                    status["weekly_spent"] / 7 if status["weekly_spent"] > 0 else 0
                )
                if week_avg > 0 and daily_spent > week_avg * 2:
                    ratio = daily_spent / week_avg
                    _fire_alert(
                        rule_id="anomaly_daily",
                        alert_type="anomaly",
                        message=f"Spending anomaly: today ${daily_spent:.2f} is {ratio:.1f}x the 7-day average (${week_avg:.2f}/day)",
                        channels=["banner", "telegram"],
                    )
                    _dispatch_configured_webhooks(
                        "cost_spike",
                        {
                            "type": "cost_spike",
                            "agent": "main",
                            "cost_usd": round(daily_spent, 4),
                            "threshold": round(week_avg * 2, 4),
                            "timestamp": now,
                            "message": f"Cost spike detected: {ratio:.1f}x daily average",
                        },
                    )

            # Token velocity alert (GH#313): detect runaway agent loops
            try:
                vel = _compute_velocity_status()
                if vel["active"]:
                    reasons_str = "; ".join(vel["reasons"])
                    sid_hint = (
                        f" (session: {vel['triggeringSession'][:12]}...)"
                        if vel.get("triggeringSession")
                        else ""
                    )
                    msg = f"\u26a1 Runaway loop detected{sid_hint}: {reasons_str}"
                    _fire_alert(
                        rule_id="token_velocity",
                        alert_type="token_velocity",
                        message=msg,
                        channels=["banner", "telegram"],
                    )
            except Exception as _vel_err:
                print(f"Warning: velocity check failed: {_vel_err}")
            # Error-spike detection (GH#954): per-session N-errors-in-window grouping
            try:
                _detect_error_spikes()
            except Exception as _spike_err:
                print(f"Warning: error spike check failed: {_spike_err}")


            # Agent error-rate check from webhook channel metrics (last 60 minutes)
            window_start = now - 3600
            total_wh = 0
            error_wh = 0
            with _metrics_lock:
                for e in metrics_store.get("webhooks", []):
                    ts = e.get("timestamp", 0)
                    if ts < window_start:
                        continue
                    total_wh += 1
                    et = str(e.get("type", "")).lower()
                    if et.endswith(".error") or "error" in et:
                        error_wh += 1
            if total_wh >= 10:
                error_rate = (error_wh / total_wh) * 100.0
                if error_rate >= 20.0:
                    rule_id = "agent_error_rate_high"
                    last_fired = _budget_alert_cooldowns.get(rule_id, 0)
                    if now - last_fired >= 1800:
                        _budget_alert_cooldowns[rule_id] = now
                        msg = f"Agent error rate high: {error_rate:.1f}% ({error_wh}/{total_wh}) in the last hour"
                        _fire_alert(
                            rule_id=rule_id,
                            alert_type="agent_error_rate",
                            message=msg,
                            channels=["banner", "telegram"],
                        )
                        _dispatch_configured_webhooks(
                            "agent_error_rate",
                            {
                                "type": "agent_error_rate",
                                "agent": "main",
                                "cost_usd": round(status.get("daily_spent", 0), 4),
                                "threshold": 20.0,
                                "timestamp": now,
                                "message": msg,
                            },
                        )

            # Security posture change check
            posture = _detect_security_metadata() or {}
            posture_hash = json.dumps(posture, sort_keys=True)
            if not _security_posture_hash:
                _security_posture_hash = posture_hash
            elif posture_hash != _security_posture_hash:
                _security_posture_hash = posture_hash
                msg = "Security posture changed (sandbox/auth/network settings updated)"
                _fire_alert(
                    rule_id="security_posture_change",
                    alert_type="security",
                    message=msg,
                    channels=["banner", "telegram"],
                )
                _dispatch_configured_webhooks(
                    "security_posture_change",
                    {
                        "type": "security_posture_change",
                        "agent": "main",
                        "cost_usd": round(status.get("daily_spent", 0), 4),
                        "threshold": 0,
                        "timestamp": now,
                        "message": msg,
                    },
                )

            # Daily threshold auto-pause/alert (absolute USD)
            cfg = _get_budget_config()
            auto_thr = float(cfg.get("auto_pause_threshold_usd", 0) or 0)
            auto_action = str(cfg.get("auto_pause_action", "pause") or "pause").lower()
            if auto_thr > 0 and status.get("daily_spent", 0) >= auto_thr:
                # Issue #1169: Pro-gate the auto-pause action. Free users
                # get the same banner, the gateway just keeps running.
                if auto_action == "pause" and not _auto_pause_allowed():
                    auto_action = "alert"
                if auto_action == "pause" and not _budget_paused:
                    _budget_paused = True
                    _budget_paused_at = now
                    _budget_paused_reason = f"Auto-pause threshold exceeded: ${status['daily_spent']:.2f} / ${auto_thr:.2f}"
                    _fire_alert(
                        rule_id="auto_pause_daily_usd",
                        alert_type="threshold",
                        message=f"AUTO-PAUSE: daily spend ${status['daily_spent']:.2f} exceeded ${auto_thr:.2f}",
                        channels=["banner", "telegram"],
                    )
                    _dispatch_configured_webhooks(
                        "daily_threshold_breached",
                        {
                            "type": "daily_threshold_breached",
                            "agent": "main",
                            "cost_usd": round(status.get("daily_spent", 0), 4),
                            "threshold": round(auto_thr, 4),
                            "timestamp": now,
                            "message": _budget_paused_reason,
                        },
                    )
                    _pause_gateway()
                elif auto_action == "alert":
                    rule_id = "auto_pause_daily_alert_only"
                    last_fired = _budget_alert_cooldowns.get(rule_id, 0)
                    if now - last_fired >= 1800:
                        _budget_alert_cooldowns[rule_id] = now
                        msg = f"Daily spend alert threshold exceeded: ${status['daily_spent']:.2f} / ${auto_thr:.2f}"
                        _fire_alert(
                            rule_id=rule_id,
                            alert_type="threshold",
                            message=msg,
                            channels=["banner", "telegram"],
                        )
                        _dispatch_configured_webhooks(
                            "daily_threshold_breached",
                            {
                                "type": "daily_threshold_breached",
                                "agent": "main",
                                "cost_usd": round(status.get("daily_spent", 0), 4),
                                "threshold": round(auto_thr, 4),
                                "timestamp": now,
                                "message": msg,
                            },
                        )

            # Custom alert rules
            rules = _get_alert_rules()
            for rule in rules:
                if not rule.get("enabled"):
                    continue
                rule_id = rule["id"]
                rtype = rule["type"]
                threshold = rule["threshold"]
                channels = json.loads(rule.get("channels", '["banner"]'))
                cooldown = rule.get("cooldown_min", 30) * 60

                last_fired = _budget_alert_cooldowns.get(rule_id, 0)
                if now - last_fired < cooldown:
                    continue

                fired = False
                msg = ""

                if rtype == "threshold":
                    if status["daily_spent"] >= threshold:
                        msg = f"Daily spending ${status['daily_spent']:.2f} exceeded threshold ${threshold:.2f}"
                        fired = True
                elif rtype == "spike":
                    # Spike: cost in last hour > threshold x average hourly rate
                    hour_ago = now - 3600
                    hour_cost = 0
                    with _metrics_lock:
                        for e in metrics_store["cost"]:
                            if e.get("timestamp", 0) >= hour_ago:
                                hour_cost += e.get("usd", 0)
                    avg_hourly = status["daily_spent"] / max(
                        1,
                        (
                            now
                            - datetime.now()
                            .replace(hour=0, minute=0, second=0, microsecond=0)
                            .timestamp()
                        )
                        / 3600,
                    )
                    if avg_hourly > 0 and hour_cost > avg_hourly * threshold:
                        msg = f"Spending spike: ${hour_cost:.2f} in last hour ({(hour_cost / avg_hourly):.1f}x average)"
                        fired = True
                elif rtype == "token_spike":
                    try:
                        vel = _compute_velocity_status()
                    except Exception:
                        vel = None
                    if vel:
                        tokens_per_min = vel.get("tokensIn2Min", 0) / 2.0
                        if tokens_per_min >= threshold:
                            sid = vel.get("triggeringSession") or ""
                            sid_hint = f" (session: {sid[:12]}...)" if sid else ""
                            msg = (
                                f"Token spike: {int(tokens_per_min):,} tokens/min "
                                f"(threshold: {int(threshold):,}/min){sid_hint}"
                            )
                            fired = True
                elif rtype == "unproductive_burn":
                    # Issue #1707 — forward-progress signal. Fires when any
                    # session burns >= ``threshold`` tokens per state delta
                    # over the last 10 min window (genuine spinning, not just
                    # busy productive burn). Pro rule.
                    try:
                        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
                        from routes.local_query import local_store_via_daemon
                        since_iso = (_dt.now(_tz.utc) - _td(minutes=10)).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        )
                        rows = local_store_via_daemon(
                            "query_forward_progress", since=since_iso,
                        ) or []
                        worst = None
                        for r in rows:
                            try:
                                if float(r.get("ratio") or 0) >= float(threshold):
                                    if worst is None or r["ratio"] > worst["ratio"]:
                                        worst = r
                            except (TypeError, ValueError):
                                continue
                        if worst:
                            sid = (worst.get("session_id") or "")[:12]
                            msg = (
                                f"Unproductive burn: session {sid} burned "
                                f"{int(worst['tokens']):,} tokens with "
                                f"{int(worst['state_deltas'])} state deltas "
                                f"(ratio: {int(worst['ratio']):,} tok/delta, "
                                f"threshold: {int(threshold):,})"
                            )
                            fired = True
                    except Exception:
                        pass

                if fired:
                    _budget_alert_cooldowns[rule_id] = now
                    try:
                        with _fleet_db_lock:
                            db = _fleet_db()
                            for ch in channels:
                                db.execute(
                                    "INSERT INTO alert_history (rule_id, type, message, channel, fired_at) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    (rule_id, rtype, msg, ch, now),
                                )
                            db.commit()
                            db.close()
                    except Exception:
                        pass
                    for ch in channels:
                        if ch == "telegram":
                            _send_telegram_alert(msg)
                        elif ch == "webhook":
                            webhook_url = rule.get("webhook_url", "")
                            if webhook_url:
                                _send_webhook_alert(
                                    webhook_url,
                                    {"type": rtype, "message": msg, "timestamp": now},
                                )

        except Exception as e:
            print(f"Warning: Budget monitor error: {e}")


def _start_budget_monitor_thread():
    """Start the background budget monitor thread."""
    t = threading.Thread(target=_budget_monitor_loop, daemon=True)
    t.start()


# ── OTLP Protobuf Helpers ──────────────────────────────────────────────


def _otel_attr_value(val):
    """Convert an OTel AnyValue to a Python value."""
    if val.HasField("string_value"):
        return val.string_value
    if val.HasField("int_value"):
        return val.int_value
    if val.HasField("double_value"):
        return val.double_value
    if val.HasField("bool_value"):
        return val.bool_value
    return str(val)


def _get_data_points(metric):
    """Extract data points from a metric regardless of type."""
    if metric.HasField("sum"):
        return metric.sum.data_points
    elif metric.HasField("gauge"):
        return metric.gauge.data_points
    elif metric.HasField("histogram"):
        return metric.histogram.data_points
    elif metric.HasField("summary"):
        return metric.summary.data_points
    return []


def _get_dp_value(dp):
    """Extract the numeric value from a data point."""
    if hasattr(dp, "as_double") and dp.as_double:
        return dp.as_double
    if hasattr(dp, "as_int") and dp.as_int:
        return dp.as_int
    if hasattr(dp, "sum") and dp.sum:
        return dp.sum
    if hasattr(dp, "count") and dp.count:
        return dp.count
    return 0


def _get_dp_attrs(dp):
    """Extract attributes from a data point."""
    attrs = {}
    for attr in dp.attributes:
        attrs[attr.key] = _otel_attr_value(attr.value)
    return attrs


def _process_otlp_metrics(pb_data, content_encoding=None, content_type=None):
    """Decode OTLP metrics protobuf/JSON and store relevant data."""
    req = _otlp_decode(
        pb_data,
        metrics_service_pb2.ExportMetricsServiceRequest(),
        content_encoding,
        content_type,
    )

    for resource_metrics in req.resource_metrics:
        resource_attrs = {}
        if resource_metrics.resource:
            for attr in resource_metrics.resource.attributes:
                resource_attrs[attr.key] = _otel_attr_value(attr.value)

        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                name = metric.name
                ts = time.time()

                if name == "openclaw.tokens":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "tokens",
                            {
                                "timestamp": ts,
                                "input": attrs.get("input_tokens", 0),
                                "output": attrs.get("output_tokens", 0),
                                "total": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": attrs.get(
                                    "provider", resource_attrs.get("provider", "")
                                ),
                            },
                        )
                elif name == "openclaw.cost.usd":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "cost",
                            {
                                "timestamp": ts,
                                "usd": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": attrs.get(
                                    "provider", resource_attrs.get("provider", "")
                                ),
                            },
                        )
                elif name == "openclaw.run.duration_ms":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "runs",
                            {
                                "timestamp": ts,
                                "duration_ms": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                            },
                        )
                elif name == "openclaw.context.tokens":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "tokens",
                            {
                                "timestamp": ts,
                                "input": _get_dp_value(dp),
                                "output": 0,
                                "total": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": attrs.get(
                                    "provider", resource_attrs.get("provider", "")
                                ),
                            },
                        )
                elif name in (
                    "openclaw.message.processed",
                    "openclaw.message.queued",
                    "openclaw.message.duration_ms",
                ):
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        outcome = (
                            "processed"
                            if "processed" in name
                            else ("queued" if "queued" in name else "duration")
                        )
                        _add_metric(
                            "messages",
                            {
                                "timestamp": ts,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "outcome": outcome,
                                "duration_ms": _get_dp_value(dp)
                                if "duration" in name
                                else 0,
                            },
                        )
                elif name in (
                    "openclaw.webhook.received",
                    "openclaw.webhook.error",
                    "openclaw.webhook.duration_ms",
                ):
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        wtype = (
                            "received"
                            if "received" in name
                            else ("error" if "error" in name else "duration")
                        )
                        _add_metric(
                            "webhooks",
                            {
                                "timestamp": ts,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "type": wtype,
                            },
                        )
                # OTel GenAI metric semconv (OpenLLMetry / OTel SDK auto-instrument
                # emit these instead of the openclaw.* names). gen_ai.client.
                # token.usage is a histogram/sum keyed by gen_ai.token.type
                # (input|output); gen_ai.client.operation.duration is the
                # request latency. Map them onto the same tiles as the
                # openclaw.* path so a "bring your own agent" install lights the
                # token / runs tiles. Unknown metrics stay silently dropped.
                elif name == "gen_ai.client.token.usage":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        ttype = str(attrs.get("gen_ai.token.type", "")).lower()
                        try:
                            val = int(_get_dp_value(dp))
                        except (TypeError, ValueError):
                            continue
                        model = attrs.get("gen_ai.request.model") or attrs.get(
                            "model", resource_attrs.get("model", "")
                        )
                        provider = attrs.get("gen_ai.system") or attrs.get(
                            "gen_ai.provider.name"
                        ) or attrs.get("provider", resource_attrs.get("provider", ""))
                        _add_metric(
                            "tokens",
                            {
                                "timestamp": ts,
                                "input": val if ttype == "input" else 0,
                                "output": val if ttype == "output" else 0,
                                "total": val,
                                "model": model,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": provider,
                            },
                        )
                elif name == "gen_ai.client.operation.duration":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        try:
                            # semconv unit is seconds; the runs tile stores ms.
                            dur_ms = float(_get_dp_value(dp)) * 1000.0
                        except (TypeError, ValueError):
                            continue
                        model = attrs.get("gen_ai.request.model") or attrs.get(
                            "model", resource_attrs.get("model", "")
                        )
                        _add_metric(
                            "runs",
                            {
                                "timestamp": ts,
                                "duration_ms": dur_ms,
                                "model": model,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                            },
                        )


_OTEL_SPAN_KIND_NAMES = {
    0: "UNSPECIFIED",
    1: "INTERNAL",
    2: "SERVER",
    3: "CLIENT",
    4: "PRODUCER",
    5: "CONSUMER",
}

_OTEL_STATUS_CODE_NAMES = {
    0: "UNSET",
    1: "OK",
    2: "ERROR",
}


def _hex(b):
    """OTel proto carries trace_id / span_id / parent_span_id as raw bytes.
    DuckDB stores them as hex strings (matches the OTel spec's canonical
    text form). ``b'' → ''`` so parent_span_id stays falsy for root spans."""
    if not b:
        return ""
    try:
        return b.hex() if isinstance(b, (bytes, bytearray)) else str(b)
    except Exception:
        return ""


def _otel_to_row(span, resource_attrs):
    """Translate one OTel proto Span (plus its resource attributes) to the
    dict shape :func:`clawscope.local_store.LocalStore.ingest_span` expects.

    Issue #1007 / epic #1006. Maps common OTel attribute conventions onto
    typed columns so the dashboard's usage / trace-tree views don't have
    to JSON-extract on every read:

      * ``gen_ai.request.model`` / ``llm.model`` / ``model`` → ``model``
      * ``gen_ai.usage.input_tokens`` / ``llm.usage.prompt_tokens`` →
        ``tokens_input``
      * ``gen_ai.usage.output_tokens`` / ``llm.usage.completion_tokens`` →
        ``tokens_output``
      * ``gen_ai.usage.total_tokens`` → ``token_count``
      * ``gen_ai.usage.cost_usd`` / ``llm.usage.cost`` → ``cost_usd``; when the
        exporter ships no cost (the OTel GenAI norm — cost is not a standard
        span attribute, so MLflow's OpenClaw plugin et al. emit token-only
        spans), it is derived from tokens × model pricing, cache-aware, with
        the provider resolved from ``gen_ai.provider.name`` / ``gen_ai.system``
        or inferred from the model — same as the #2049 event path.
      * ``gen_ai.tool.name`` / ``tool.name`` / ``code.function`` → ``tool_name``
      * ``gen_ai.conversation.id`` / ``session.id`` / ``openclaw.session_id`` →
        ``session_id``
      * ``gen_ai.agent.id`` / ``agent.id`` / ``openclaw.agent_id`` (also from
        resource) → ``agent_id``
      * ``agent.type`` (also from resource) → ``agent_type``
      * ``gen_ai.input.messages`` / ``gen_ai.output.messages`` (current semconv)
        and the legacy ``gen_ai.prompt`` / ``gen_ai.completion`` → ``input`` /
        ``output``
      * Resource ``service.name`` → ``service_name``

    Targets the OpenTelemetry GenAI semantic conventions (v1.37) so spans from
    any conforming emitter — including MLflow's ``@mlflow/mlflow-openclaw``
    tracer — light up ClawScope's trace tree and cost views without a bespoke
    per-SDK translator.

    Everything not projected lands in the ``attributes`` JSON blob so the
    span-detail panel can render any custom attributes the SDK exporter
    set (e.g. ``gen_ai.operation.name``, ``gen_ai.agent.name``). Span events /
    links are passed through as JSON arrays.
    """
    attrs = {}
    for attr in span.attributes:
        attrs[attr.key] = _otel_attr_value(attr.value)

    # Time columns. OTel proto carries unix-nano; we store unix-seconds in
    # ``start_ts`` / ``end_ts`` (DOUBLE) so chart libs can format them
    # without converting twice.
    start_ts = (span.start_time_unix_nano or 0) / 1e9
    end_ts = (span.end_time_unix_nano or 0) / 1e9 or start_ts
    duration_ns = max(0, (span.end_time_unix_nano or 0) - (span.start_time_unix_nano or 0))
    duration_ms = duration_ns / 1_000_000.0

    # Status + kind.
    kind_id = getattr(span, "kind", 0) or 0
    kind_name = _OTEL_SPAN_KIND_NAMES.get(kind_id, str(kind_id))
    status_code_id = 0
    status_message = ""
    if span.HasField("status"):
        status_code_id = span.status.code
        status_message = span.status.message or ""
    status_code_name = _OTEL_STATUS_CODE_NAMES.get(status_code_id, str(status_code_id))

    # Attribute → typed-column projection. ``attrs`` first (per-span) so it
    # wins over ``resource_attrs`` (resource-level fallback) — same
    # precedence the OTel spec uses.
    def _pick(*keys):
        for k in keys:
            v = attrs.get(k)
            if v not in (None, ""):
                return v
            v = resource_attrs.get(k)
            if v not in (None, ""):
                return v
        return None

    def _pick_int(*keys):
        v = _pick(*keys)
        if v is None:
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    def _pick_float(*keys):
        v = _pick(*keys)
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    model = _pick("gen_ai.request.model", "gen_ai.response.model", "llm.model", "model")
    tokens_input = _pick_int("gen_ai.usage.input_tokens", "llm.usage.prompt_tokens", "input_tokens")
    tokens_output = _pick_int("gen_ai.usage.output_tokens", "llm.usage.completion_tokens", "output_tokens")
    token_count = _pick_int("gen_ai.usage.total_tokens", "llm.usage.total_tokens", "total_tokens")
    if token_count is None and (tokens_input or tokens_output):
        token_count = (tokens_input or 0) + (tokens_output or 0)
    # Prompt-cache tokens (OTel GenAI semconv + Anthropic convention). Not
    # stored as typed columns — they ride the attributes blob — but read here
    # so the derived cost below is cache-aware (matches the #2049 event path).
    cache_read = _pick_int("gen_ai.usage.cache_read_input_tokens", "cache_read_input_tokens") or 0
    cache_write = _pick_int("gen_ai.usage.cache_creation_input_tokens", "cache_creation_input_tokens") or 0
    # Provider: OTel GenAI semconv renamed gen_ai.system -> gen_ai.provider.name.
    provider = _pick("gen_ai.provider.name", "gen_ai.system", "llm.provider", "provider") or ""
    cost_usd = _pick_float("gen_ai.usage.cost_usd", "llm.usage.cost", "cost_usd")
    # Cost is NOT an OTel-standard span attribute, so GenAI emitters (MLflow's
    # OpenClaw plugin, raw OpenAI/Anthropic auto-trace, …) ship token-only spans
    # that would read as $0 in our usage/cost views. Derive it the same way the
    # event ingest does (#2049): tokens x model pricing, cache-aware, provider
    # resolved from the model when the span omits it. Only fill when the exporter
    # supplied no cost at all, so an explicit cost (even 0 for a local model) wins.
    if cost_usd is None and model and (tokens_input or tokens_output or cache_read or cache_write):
        try:
            from clawscope.providers_pricing import estimate_event_cost_usd
            derived = estimate_event_cost_usd(
                model,
                input_tokens=tokens_input or 0,
                output_tokens=tokens_output or 0,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                provider=provider,
            )
            if derived:
                cost_usd = derived
        except Exception:
            pass
    # tool.name: OTel GenAI semconv uses gen_ai.tool.name on execute_tool spans.
    tool_name = _pick("gen_ai.tool.name", "tool.name", "code.function")
    # session/conversation: semconv uses gen_ai.conversation.id.
    session_id = _pick("gen_ai.conversation.id", "session.id", "openclaw.session_id", "session_id")
    agent_id = _pick("gen_ai.agent.id", "agent.id", "openclaw.agent_id", "agent_id") or "main"
    service_name = resource_attrs.get("service.name") or attrs.get("service.name")
    # Runtime identity. An explicit agent.type wins (OpenClaw / clawscope-pro
    # adapters set it); otherwise derive it from the OTLP resource service.name
    # so OpenLLMetry-instrumented foreign apps appear as their OWN agent_type
    # ("my-langchain-app" -> "my_langchain_app") instead of mis-bucketing under
    # "openclaw". Absent service.name -> "custom". OpenClaw/clawscope-known
    # service names stay "openclaw" so existing OpenClaw OTLP flows are intact.
    agent_type = _pick("agent.type", "openclaw.agent_type", "agent_type")
    if not agent_type:
        derived = _otlp_service_name_to_agent_type(service_name)
        agent_type = derived or "openclaw"
    node_id = _pick("node.id", "openclaw.node_id", "host.name")

    # Span events: array of {time_unix_nano, name, attributes}.
    events = []
    for ev in span.events:
        ev_attrs = {}
        for a in ev.attributes:
            ev_attrs[a.key] = _otel_attr_value(a.value)
        events.append({
            "time_unix_nano": ev.time_unix_nano,
            "name": ev.name,
            "attributes": ev_attrs,
        })

    # Span links: array of {trace_id, span_id, attributes}.
    links = []
    for ln in span.links:
        ln_attrs = {}
        for a in ln.attributes:
            ln_attrs[a.key] = _otel_attr_value(a.value)
        links.append({
            "trace_id": _hex(ln.trace_id),
            "span_id": _hex(ln.span_id),
            "attributes": ln_attrs,
        })

    # input / output messages. The current semconv ships a single
    # ``gen_ai.input.messages`` / ``gen_ai.output.messages`` value, but
    # OpenLLMetry / traceloop-sdk emit INDEXED attributes instead:
    #   gen_ai.prompt.0.role, gen_ai.prompt.0.content, gen_ai.prompt.1.role, ...
    #   gen_ai.completion.0.role, gen_ai.completion.0.content, plus tool-call
    #   variants (gen_ai.completion.0.tool_calls.0.name / .arguments).
    # When the flat keys are absent we assemble an ordered messages list from
    # the indexed attrs so the same downstream column gets a structured value
    # (JSON-serialized by _to_blob, the same shape the flat path stores).
    _MSG_CAP = 200_000  # defensive total-size cap (matches the brain-blob house style)

    def _assemble_indexed(prefix):
        """Collect gen_ai.<prefix>.<i>.<field> into an ordered [{role, content,
        ...}] list. Returns None when no indexed attrs exist (caller falls back
        to the flat keys). Bounded by _MSG_CAP total chars so a pathological
        span can't blow the row up."""
        by_index = {}
        plen = len(prefix) + 1  # "gen_ai.prompt."
        for k, v in attrs.items():
            if not k.startswith(prefix + "."):
                continue
            rest = k[plen:]
            dot = rest.find(".")
            if dot <= 0:
                continue
            idx_str, field = rest[:dot], rest[dot + 1:]
            try:
                idx = int(idx_str)
            except ValueError:
                continue
            by_index.setdefault(idx, {})[field] = v
        if not by_index:
            return None
        out_msgs = []
        total = 0
        for idx in sorted(by_index.keys()):
            fields = by_index[idx]
            msg = {}
            role = fields.get("role")
            if role is not None:
                msg["role"] = role
            content = fields.get("content")
            if content is not None:
                msg["content"] = content
            # Tool-call variants (gen_ai.completion.0.tool_calls.0.name etc.)
            # and any other indexed sub-fields ride along verbatim so nothing
            # is silently dropped.
            for fk, fv in fields.items():
                if fk in ("role", "content"):
                    continue
                msg[fk] = fv
            if not msg:
                continue
            out_msgs.append(msg)
            try:
                total += len(str(content or "")) + len(str(role or ""))
            except Exception:
                pass
            if total >= _MSG_CAP:
                break
        return out_msgs or None

    input_val = (attrs.get("gen_ai.input.messages") or attrs.get("gen_ai.prompt")
                 or attrs.get("llm.prompts") or attrs.get("input"))
    if input_val is None:
        input_val = _assemble_indexed("gen_ai.prompt")
    output_val = (attrs.get("gen_ai.output.messages") or attrs.get("gen_ai.completion")
                  or attrs.get("llm.completions") or attrs.get("output"))
    if output_val is None:
        output_val = _assemble_indexed("gen_ai.completion")

    return {
        "span_id": _hex(span.span_id),
        "trace_id": _hex(span.trace_id),
        "parent_span_id": _hex(span.parent_span_id) or None,
        "agent_type": agent_type,
        "agent_id": agent_id,
        "node_id": node_id,
        "session_id": session_id,
        "service_name": service_name,
        "name": span.name,
        "kind": kind_name,
        "status_code": status_code_name,
        "status_message": status_message,
        "status": status_code_name,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "duration_ms": duration_ms,
        "duration_ns": duration_ns,
        "model": model,
        "tool_name": tool_name,
        "cost_usd": cost_usd,
        "token_count": token_count,
        "tokens_input": tokens_input,
        "tokens_output": tokens_output,
        "input": input_val,
        "output": output_val,
        "attributes": attrs,
        "events": events,
        "links": links,
    }


def _process_otlp_traces(pb_data, content_encoding=None, content_type=None):
    """Decode OTLP traces protobuf and extract relevant span data.

    Two-path design (issue #1007): we still feed the in-memory metrics
    cache (the live dashboard's hot path — sub-second tiles for tokens /
    runs / messages) AND persist every span to DuckDB via
    ``local_store.put_span`` so the trace tree / span detail views can
    query historical traces. The DuckDB write is best-effort wrapped in
    try/except — a write failure must NOT break the metrics cache path.
    """
    req = _otlp_decode(
        pb_data,
        trace_service_pb2.ExportTraceServiceRequest(),
        content_encoding,
        content_type,
    )

    # Resolve the local store lazily so unit tests that monkeypatch the
    # singleton in advance (or run without DuckDB) don't pay the import
    # cost upfront.
    _store = None
    try:
        from clawscope import local_store as _ls
        _store = _ls.get_store()
    except Exception:
        _store = None

    for resource_spans in req.resource_spans:
        resource_attrs = {}
        if resource_spans.resource:
            for attr in resource_spans.resource.attributes:
                resource_attrs[attr.key] = _otel_attr_value(attr.value)

        for scope_spans in resource_spans.scope_spans:
            for span in scope_spans.spans:
                attrs = {}
                for attr in span.attributes:
                    attrs[attr.key] = _otel_attr_value(attr.value)

                ts = time.time()
                duration_ns = span.end_time_unix_nano - span.start_time_unix_nano
                duration_ms = duration_ns / 1_000_000

                span_name = span.name.lower()
                # Count a "run" for OpenClaw-shaped span names AND for GenAI LLM
                # spans: OpenLLMetry / traceloop-sdk name them ``openai.chat`` /
                # ``anthropic.chat`` / ``<vendor>.completion`` and tag the
                # operation on ``gen_ai.operation.name`` (chat / text_completion
                # / generate_content). Without this a "bring your own agent"
                # install records spans but the live Runs tile stays at zero.
                _genai_op = (attrs.get("gen_ai.operation.name") or "").lower()
                _is_genai_run = (
                    _genai_op in ("chat", "text_completion", "generate_content")
                    or span_name.endswith(".chat")
                    or span_name.endswith(".completion")
                    or span_name in ("openai.chat", "anthropic.chat")
                )
                if "run" in span_name or "completion" in span_name or _is_genai_run:
                    _add_metric(
                        "runs",
                        {
                            "timestamp": ts,
                            "duration_ms": duration_ms,
                            "model": attrs.get(
                                "model", resource_attrs.get("model", "")
                            ),
                            "channel": attrs.get(
                                "channel", resource_attrs.get("channel", "")
                            ),
                        },
                    )
                elif "message" in span_name:
                    _add_metric(
                        "messages",
                        {
                            "timestamp": ts,
                            "channel": attrs.get(
                                "channel", resource_attrs.get("channel", "")
                            ),
                            "outcome": "processed",
                            "duration_ms": duration_ms,
                        },
                    )

                # Generic cost/token mapping from span ATTRIBUTES. Codex (and
                # OTel-instrumented agents) emit cost/token telemetry on spans
                # like ``codex.api_request`` — without this they persist to the
                # spans table but never light the cost/usage tiles. OpenClaw cost
                # arrives via the /v1/metrics path (openclaw.cost.usd), not span
                # attrs, so this doesn't double-count. Same shape as /v1/logs
                # (#2591).
                _sc = (attrs.get("cost_usd") or attrs.get("cost.usd")
                       or attrs.get("cost") or attrs.get("gen_ai.usage.cost_usd"))
                if _sc is not None:
                    try:
                        _add_metric("cost", {
                            "timestamp": ts, "usd": float(_sc),
                            "model": attrs.get("model", resource_attrs.get("model", "")),
                            "channel": attrs.get("channel", resource_attrs.get("channel", "")),
                            "provider": attrs.get("provider", resource_attrs.get("provider", "")),
                        })
                    except (TypeError, ValueError):
                        pass
                _si = (attrs.get("gen_ai.usage.input_tokens")
                       or attrs.get("input_tokens") or attrs.get("tokens.input")
                       or attrs.get("prompt_tokens"))
                _so = (attrs.get("gen_ai.usage.output_tokens")
                       or attrs.get("output_tokens") or attrs.get("tokens.output")
                       or attrs.get("completion_tokens"))
                if _si is not None or _so is not None:
                    try:
                        _i, _o = int(_si or 0), int(_so or 0)
                        _add_metric("tokens", {
                            "timestamp": ts, "input": _i, "output": _o, "total": _i + _o,
                            "model": attrs.get("model", resource_attrs.get("model", "")),
                            "channel": attrs.get("channel", resource_attrs.get("channel", "")),
                            "provider": attrs.get("provider", resource_attrs.get("provider", "")),
                        })
                    except (TypeError, ValueError):
                        pass

                # DuckDB write-through. Failures here are logged but do not
                # break the metrics cache path above (which is what the
                # live tiles read from). Idempotent on span_id — OTLP
                # retries land as INSERT OR REPLACE without duping.
                if _store is not None:
                    try:
                        # Keyword arg is REQUIRED: in the dashboard process
                        # get_store() returns a _ProxyStore that forwards to the
                        # daemon writer, and the proxy only forwards **kwargs
                        # (positional args are dropped). With a positional span
                        # the write silently no-ops and OTLP spans never persist
                        # whenever the daemon owns the writer lock (i.e. every
                        # real install). put_span is allowlisted in
                        # routes/local_query._DAEMON_METHODS so the daemon
                        # executes the real write.
                        _store.put_span(span=_otel_to_row(span, resource_attrs))
                    except Exception as e:
                        try:
                            import logging as _lg
                            _lg.getLogger("clawscope.dashboard").warning(
                                "local_store.put_span failed: %s", e
                            )
                        except Exception:
                            pass


def _process_otlp_logs(pb_data, content_encoding=None, content_type=None):
    """Decode OTLP logs protobuf and ingest agent EVENT records (#2596).

    Claude Code (and other runtimes) export their per-turn event stream as OTel
    *logs* — ``event_name`` like ``claude_code.api_request`` / ``tool_decision``
    with cost/token/model attributes — not just metrics/traces, so an OTel-
    configured install gives signal we previously dropped. We map any log record
    carrying cost or token attributes into the same metrics cache categories as
    /v1/metrics (cost / tokens / runs), so the cost + usage tiles light up.
    Best-effort: a bad record never breaks the batch.
    """
    req = _otlp_decode(
        pb_data,
        logs_service_pb2.ExportLogsServiceRequest(),
        content_encoding,
        content_type,
    )

    def _f(attrs, *keys):
        for k in keys:
            if k in attrs and attrs[k] not in (None, ""):
                return attrs[k]
        return None

    for resource_logs in req.resource_logs:
        resource_attrs = {}
        if resource_logs.resource:
            for attr in resource_logs.resource.attributes:
                resource_attrs[attr.key] = _otel_attr_value(attr.value)

        for scope_logs in resource_logs.scope_logs:
            for rec in scope_logs.log_records:
                attrs = {}
                for attr in rec.attributes:
                    attrs[attr.key] = _otel_attr_value(attr.value)
                ts = time.time()
                model = _f(attrs, "model") or resource_attrs.get("model", "")
                channel = _f(attrs, "channel") or resource_attrs.get("channel", "")
                provider = _f(attrs, "provider") or resource_attrs.get("provider", "")

                cost = _f(attrs, "cost_usd", "cost.usd", "cost")
                if cost is not None:
                    try:
                        _add_metric("cost", {
                            "timestamp": ts, "usd": float(cost),
                            "model": model, "channel": channel, "provider": provider,
                        })
                    except (TypeError, ValueError):
                        pass

                itok = _f(attrs, "input_tokens", "tokens.input", "prompt_tokens")
                otok = _f(attrs, "output_tokens", "tokens.output", "completion_tokens")
                if itok is not None or otok is not None:
                    try:
                        i, o = int(itok or 0), int(otok or 0)
                        _add_metric("tokens", {
                            "timestamp": ts, "input": i, "output": o, "total": i + o,
                            "model": model, "channel": channel, "provider": provider,
                        })
                    except (TypeError, ValueError):
                        pass

                dur = _f(attrs, "duration_ms", "duration.ms")
                ev = (getattr(rec, "event_name", "") or "").lower()
                if dur is not None and any(k in ev for k in ("request", "run", "completion")):
                    try:
                        _add_metric("runs", {
                            "timestamp": ts, "duration_ms": float(dur),
                            "model": model, "channel": channel,
                        })
                    except (TypeError, ValueError):
                        pass


def _get_otel_usage_data():
    """Aggregate OTLP metrics into usage data for the Usage tab."""
    today = datetime.now()
    today_start = today.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    week_start = (
        (today - timedelta(days=today.weekday()))
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    month_start = today.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    ).timestamp()

    daily_tokens = {}
    daily_cost = {}
    model_usage = {}

    with _metrics_lock:
        for entry in metrics_store["tokens"]:
            ts = entry.get("timestamp", 0)
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            total = entry.get("total", 0)
            daily_tokens[day] = daily_tokens.get(day, 0) + total
            model = entry.get("model", "unknown") or "unknown"
            model_usage[model] = model_usage.get(model, 0) + total

        for entry in metrics_store["cost"]:
            ts = entry.get("timestamp", 0)
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            daily_cost[day] = daily_cost.get(day, 0) + entry.get("usd", 0)

    days = []
    for i in range(13, -1, -1):
        d = today - timedelta(days=i)
        ds = d.strftime("%Y-%m-%d")
        days.append(
            {
                "date": ds,
                "tokens": daily_tokens.get(ds, 0),
                "cost": daily_cost.get(ds, 0),
            }
        )

    today_str = today.strftime("%Y-%m-%d")
    today_tok = daily_tokens.get(today_str, 0)
    week_tok = sum(v for k, v in daily_tokens.items() if _safe_date_ts(k) >= week_start)
    month_tok = sum(
        v for k, v in daily_tokens.items() if _safe_date_ts(k) >= month_start
    )
    today_cost_val = daily_cost.get(today_str, 0)
    week_cost_val = sum(
        v for k, v in daily_cost.items() if _safe_date_ts(k) >= week_start
    )
    month_cost_val = sum(
        v for k, v in daily_cost.items() if _safe_date_ts(k) >= month_start
    )

    run_durations = []
    with _metrics_lock:
        for entry in metrics_store["runs"]:
            run_durations.append(entry.get("duration_ms", 0))
    avg_run_ms = sum(run_durations) / len(run_durations) if run_durations else 0

    msg_count = len(metrics_store["messages"])

    # Enhanced cost tracking for OTLP data
    trend_data = _analyze_usage_trends(daily_tokens)
    model_billing, billing_summary = _build_model_billing(model_usage)
    warnings = _generate_cost_warnings(
        today_cost_val,
        week_cost_val,
        month_cost_val,
        trend_data,
        month_tok,
        billing_summary,
    )

    return {
        "source": "otlp",
        "days": days,
        "today": today_tok,
        "week": week_tok,
        "month": month_tok,
        "todayCost": round(today_cost_val, 4),
        "weekCost": round(week_cost_val, 4),
        "monthCost": round(month_cost_val, 4),
        "avgRunMs": round(avg_run_ms, 1),
        "messageCount": msg_count,
        "modelBreakdown": [
            {"model": k, "tokens": v}
            for k, v in sorted(model_usage.items(), key=lambda x: -x[1])
        ],
        "modelBilling": model_billing,
        "billingSummary": billing_summary,
        "trend": trend_data,
        "warnings": warnings,
    }


def _safe_date_ts(date_str):
    """Parse a YYYY-MM-DD date string to a timestamp, returning 0 on failure."""
    if not date_str or not isinstance(date_str, str):
        return 0
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").timestamp()
    except ValueError:
        # Invalid date format - expected but handled gracefully
        return 0
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error parsing date '{date_str}': {e}")
        return 0


def validate_configuration():
    """Validate the detected configuration and provide helpful feedback for new users."""
    warnings = []
    tips = []
    
    # Check if workspace looks like a real OpenClaw setup
    workspace_files = ['SOUL.md', 'AGENTS.md', 'MEMORY.md', 'memory']
    found_files = []
    for f in workspace_files:
        path = os.path.join(WORKSPACE, f)
        if os.path.exists(path):
            found_files.append(f)
    
    if not found_files:
        warnings.append(f"[warn]  No OpenClaw workspace files found in {WORKSPACE}")
        tips.append("[tip] Create SOUL.md, AGENTS.md, or MEMORY.md to set up your agent workspace")
    
    # Check if log directory exists and has recent logs
    if not os.path.exists(LOG_DIR):
        warnings.append(f"[warn]  Log directory doesn't exist: {LOG_DIR}")
        tips.append("[tip] Make sure OpenClaw/Moltbot is running to generate logs")
    else:
        # Check for recent log files
        log_pattern = os.path.join(LOG_DIR, "*claw*.log")
        recent_logs = [f for f in glob.glob(log_pattern) 
                      if os.path.getmtime(f) > time.time() - 86400]  # Last 24h
        if not recent_logs:
            warnings.append(f"[warn]  No recent log files found in {LOG_DIR}")
            tips.append("[tip] Start your OpenClaw agent to see real-time data")
    
    # Check if sessions directory exists
    if not SESSIONS_DIR or not os.path.exists(SESSIONS_DIR):
        warnings.append(f"[warn]  Sessions directory not found: {SESSIONS_DIR}")
        tips.append("[tip] Sessions will appear when your agent starts conversations")
    
    # Check if OpenClaw binary is available
    try:
        subprocess.run(['openclaw', '--version'], capture_output=True, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, subprocess.SubprocessError):
        warnings.append("[warn]  OpenClaw binary not found in PATH")
        tips.append("[tip] Install OpenClaw: https://github.com/openclaw/openclaw")
    
    return warnings, tips


def _auto_detect_data_dir():
    """Auto-detect OpenClaw data directory, including Docker volume mounts."""
    # Standard locations
    candidates = [
        os.path.expanduser('~/.openclaw'),
        os.path.expanduser('~/.clawdbot'),
    ]
    # Docker volume mounts (Hostinger pattern: /docker/*/data/.openclaw)
    try:
        import glob as _glob
        for pattern in ['/docker/*/data/.openclaw', '/docker/*/.openclaw',
                        '/var/lib/docker/volumes/*/_data/.openclaw']:
            candidates.extend(_glob.glob(pattern))
    except Exception:
        pass
    # Check Docker inspect for mount points
    try:
        import subprocess as _sp
        container_ids = _sp.check_output(
            ['docker', 'ps', '-q', '--filter', 'ancestor=*openclaw*'],
            timeout=3, stderr=_sp.DEVNULL
        ).decode().strip().split()
        if not container_ids:
            # Try all containers
            container_ids = _sp.check_output(
                ['docker', 'ps', '-q'], timeout=3, stderr=_sp.DEVNULL
            ).decode().strip().split()
        for cid in container_ids[:3]:
            try:
                mounts = _sp.check_output(
                    ['docker', 'inspect', cid, '--format',
                     '{{range .Mounts}}{{.Source}}:{{.Destination}} {{end}}'],
                    timeout=3, stderr=_sp.DEVNULL
                ).decode().strip().split()
                for mount in mounts:
                    parts = mount.split(':')
                    if len(parts) >= 1:
                        src = parts[0]
                        oc_path = os.path.join(src, '.openclaw')
                        if os.path.isdir(oc_path) and oc_path not in candidates:
                            candidates.insert(0, oc_path)
                        # Also check if the mount itself is the .openclaw dir
                        if src.endswith('.openclaw') and os.path.isdir(src):
                            candidates.insert(0, src)
            except Exception:
                pass
    except Exception:
        pass
    for c in candidates:
        if c and os.path.isdir(c) and (
            os.path.isdir(os.path.join(c, 'agents')) or
            os.path.isdir(os.path.join(c, 'workspace')) or
            os.path.exists(os.path.join(c, 'cron', 'jobs.json'))
        ):
            return c
    return None

def detect_config(args=None):
    """Auto-detect OpenClaw/Moltbot paths, with CLI and env overrides."""
    global WORKSPACE, MEMORY_DIR, LOG_DIR, SESSIONS_DIR, USER_NAME

    # 0a. --openclaw-dir: set OpenClaw config directory (Issue #322 - Docker config bleed)
    if args and getattr(args, 'openclaw_dir', None):
        os.environ['CLAWSCOPE_OPENCLAW_DIR'] = os.path.expanduser(args.openclaw_dir)

    # 0. --data-dir: set defaults from OpenClaw data directory (e.g. /path/.openclaw)
    data_dir = None
    if args and getattr(args, 'data_dir', None):
        data_dir = os.path.expanduser(args.data_dir)
    elif os.environ.get("OPENCLAW_DATA_DIR"):
        data_dir = os.path.expanduser(os.environ["OPENCLAW_DATA_DIR"])
    else:
        # Auto-detect: check common locations including Docker volumes
        data_dir = _auto_detect_data_dir()
    
    if data_dir and os.path.isdir(data_dir):
        # Auto-set workspace, sessions, crons from data dir
        ws = os.path.join(data_dir, 'workspace')
        if os.path.isdir(ws) and not (args and args.workspace):
            if not args:
                import argparse; args = argparse.Namespace()
            args.workspace = ws
        sess = os.path.join(data_dir, 'agents', 'main', 'sessions')
        if os.path.isdir(sess) and not (args and getattr(args, 'sessions_dir', None)):
            args.sessions_dir = sess

    # 1. Workspace - where agent files live (SOUL.md, MEMORY.md, memory/, etc.)
    if args and args.workspace:
        WORKSPACE = os.path.expanduser(args.workspace)
    elif os.environ.get("OPENCLAW_HOME"):
        WORKSPACE = os.path.expanduser(os.environ["OPENCLAW_HOME"])
    elif os.environ.get("OPENCLAW_WORKSPACE"):
        WORKSPACE = os.path.expanduser(os.environ["OPENCLAW_WORKSPACE"])
    else:
        # Auto-detect: check common locations
        candidates = [
            _detect_workspace_from_config(),
            os.path.expanduser("~/.openclaw/workspace"),
            os.path.expanduser("~/.clawdbot/workspace"),
            os.path.expanduser("~/clawd"),
            os.path.expanduser("~/openclaw"),
            os.getcwd(),
        ]
        for c in candidates:
            if c and os.path.isdir(c) and (
                os.path.exists(os.path.join(c, "SOUL.md")) or
                os.path.exists(os.path.join(c, "AGENTS.md")) or
                os.path.exists(os.path.join(c, "MEMORY.md")) or
                os.path.isdir(os.path.join(c, "memory"))
            ):
                WORKSPACE = c
                break
        if not WORKSPACE:
            WORKSPACE = os.getcwd()

    MEMORY_DIR = os.path.join(WORKSPACE, "memory")

    # 2. Log directory
    if args and args.log_dir:
        LOG_DIR = os.path.expanduser(args.log_dir)
    elif os.environ.get("OPENCLAW_LOG_DIR"):
        LOG_DIR = os.path.expanduser(os.environ["OPENCLAW_LOG_DIR"])
    else:
        candidates = _get_log_dirs() + [os.path.expanduser("~/.clawdbot/logs")]
        LOG_DIR = next((d for d in candidates if os.path.isdir(d)), _get_log_dirs()[0])

    # 3. Sessions directory (transcript .jsonl files)
    if args and getattr(args, 'sessions_dir', None):
        SESSIONS_DIR = os.path.expanduser(args.sessions_dir)
    elif os.environ.get("OPENCLAW_SESSIONS_DIR"):
        SESSIONS_DIR = os.path.expanduser(os.environ["OPENCLAW_SESSIONS_DIR"])
    else:
        candidates = [
            os.path.expanduser('~/.openclaw/agents/main/sessions'),
            os.path.expanduser('~/.clawdbot/agents/main/sessions'),
            os.path.join(WORKSPACE, 'sessions') if WORKSPACE else None,
            os.path.expanduser('~/.openclaw/sessions'),
            os.path.expanduser('~/.clawdbot/sessions'),
        ]
        # Also scan agents dirs
        for agents_base in [os.path.expanduser('~/.openclaw/agents'), os.path.expanduser('~/.clawdbot/agents')]:
            if os.path.isdir(agents_base):
                for agent in os.listdir(agents_base):
                    p = os.path.join(agents_base, agent, 'sessions')
                    if p not in candidates:
                        candidates.append(p)
        SESSIONS_DIR = next((d for d in candidates if d and os.path.isdir(d)), candidates[0] if candidates else None)

    # 4. User name (shown in Flow visualization)
    if args and args.name:
        USER_NAME = args.name
    elif os.environ.get("OPENCLAW_USER"):
        USER_NAME = os.environ["OPENCLAW_USER"]
    else:
        USER_NAME = "You"

    # ── Register blueprints (local-only) ───────────────────────────────────
    app.register_blueprint(bp_alerts)
    app.register_blueprint(bp_autonomy)
    app.register_blueprint(bp_auth)
    app.register_blueprint(bp_brain)
    app.register_blueprint(bp_budget)
    app.register_blueprint(bp_channels)
    app.register_blueprint(bp_components)
    app.register_blueprint(bp_config)
    app.register_blueprint(bp_crons)
    app.register_blueprint(bp_gateway)
    app.register_blueprint(bp_harness)
    app.register_blueprint(bp_health)
    app.register_blueprint(bp_logs)
    app.register_blueprint(bp_memory)
    app.register_blueprint(bp_otel)
    app.register_blueprint(bp_otlp_traces)
    app.register_blueprint(bp_overview)
    app.register_blueprint(bp_security)
    app.register_blueprint(bp_sessions)
    app.register_blueprint(bp_sla)
    app.register_blueprint(bp_tracing)
    app.register_blueprint(bp_usage)
    app.register_blueprint(bp_version)
    app.register_blueprint(bp_version_impact)
    app.register_blueprint(bp_skills)
    app.register_blueprint(bp_heartbeat)
    app.register_blueprint(bp_selfconfig)
    app.register_blueprint(bp_agents)
    app.register_blueprint(bp_inventory)
    app.register_blueprint(bp_reasoning)
    app.register_blueprint(bp_plugins)
    app.register_blueprint(bp_local_query)
    app.register_blueprint(bp_dives)
    app.register_blueprint(bp_scheduler)
    app.register_blueprint(bp_policy)
    app.register_blueprint(bp_turn_anatomy)
    app.register_blueprint(bp_tool_catalog)
    app.register_blueprint(bp_context_economics)
    app.register_blueprint(bp_device)
    app.register_blueprint(bp_openapi)
    app.register_blueprint(bp_workspaces)
    app.register_blueprint(bp_bootstrap)
    app.register_blueprint(bp_insights)
    app.register_blueprint(bp_review)
    app.register_blueprint(bp_evals)
    app.register_blueprint(bp_hitl)

    # Register the single supported runtime adapter (OpenClaw only).
    from clawscope.adapters import registry as _adapter_registry
    from clawscope.adapters.openclaw import OpenClawAdapter
    _adapter_registry.register(OpenClawAdapter())

    # vivekchand/clawscope#748 — Initial-sync progress for the dashboard
    # banner. The sync daemon writes ~/.clawscope/sync_progress.json after
    # each phase; we just stream it through. Local-only, no auth.
    @app.route("/api/sync-progress", endpoint="sync_progress")
    def _sync_progress():
        from flask import jsonify as _jsonify
        progress_path = os.path.expanduser("~/.clawscope/sync_progress.json")
        if not os.path.isfile(progress_path):
            return _jsonify({"error": "no sync progress yet"}), 404
        try:
            with open(progress_path) as _f:
                return _jsonify(json.load(_f))
        except Exception as _e:
            return _jsonify({"error": f"unreadable: {_e}"}), 500


def _detect_workspace_from_config():
    """Try to read workspace from Moltbot/OpenClaw agent config."""
    config_paths = [
        os.path.expanduser("~/.clawdbot/agents/main/config.json"),
        os.path.expanduser("~/.clawdbot/config.json"),
    ]
    for cp in config_paths:
        try:
            with open(cp) as f:
                data = json.load(f)
                ws = data.get("workspace") or data.get("workspaceDir")
                if ws:
                    return os.path.expanduser(ws)
        except (FileNotFoundError, json.JSONDecodeError, KeyError):
            pass
    return None


def _detect_gateway_port():
    """Detect the OpenClaw gateway port from config files or environment."""
    # Check environment variable first
    env_port = os.environ.get("OPENCLAW_GATEWAY_PORT", "").strip()
    if env_port:
        try:
            return int(env_port)
        except ValueError:
            pass
    # Try reading from gateway config
    # Try JSON configs first (openclaw.json / moltbot.json / clawdbot.json)
    _oc_dir = _get_openclaw_dir()
    json_paths = [
        os.path.join(_oc_dir, "openclaw.json"),
        os.path.join(_oc_dir, "moltbot.json"),
        os.path.join(_oc_dir, "clawdbot.json"),
        os.path.expanduser("~/.clawdbot/clawdbot.json"),
    ]
    for jp in json_paths:
        try:
            import json as _json

            with open(jp) as f:
                cfg = _json.load(f)
            gw = cfg.get("gateway", {})
            if isinstance(gw, dict) and "port" in gw:
                return int(gw["port"])
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            pass
    # Try YAML configs
    yaml_paths = [
        os.path.expanduser("~/.openclaw/gateway.yaml"),
        os.path.expanduser("~/.openclaw/gateway.yml"),
        os.path.expanduser("~/.clawdbot/gateway.yaml"),
        os.path.expanduser("~/.clawdbot/gateway.yml"),
    ]
    for cp in yaml_paths:
        try:
            with open(cp) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("port:"):
                        port_val = line.split(":", 1)[1].strip()
                        return int(port_val)
        except (FileNotFoundError, ValueError, IndexError):
            pass
    return 18789  # Default OpenClaw gateway port


def _detect_gateway_token():
    """Detect the OpenClaw gateway auth token from env, config files, or running process."""
    # 1. Environment variable (most reliable - matches running gateway)
    env_token = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "").strip()
    if env_token:
        return env_token
    # 2. Try reading from running gateway process env (Linux only)
    try:
        import subprocess as _sp

        result = _sp.run(
            ["pgrep", "-f", "openclaw-gateway"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        for pid in result.stdout.strip().split("\n"):
            pid = pid.strip()
            if pid:
                try:
                    with open(f"/proc/{pid}/environ", "r") as f:
                        env_data = f.read()
                    for entry in env_data.split("\0"):
                        if entry.startswith("OPENCLAW_GATEWAY_TOKEN="):
                            return entry.split("=", 1)[1]
                except (PermissionError, FileNotFoundError):
                    pass
    except Exception:
        pass
    # 3. Config files
    _oc_dir = _get_openclaw_dir()
    json_paths = [
        os.path.join(_oc_dir, "openclaw.json"),
        os.path.join(_oc_dir, "moltbot.json"),
        os.path.join(_oc_dir, "clawdbot.json"),
        os.path.expanduser("~/.clawdbot/clawdbot.json"),
    ]
    for jp in json_paths:
        try:
            import json as _json

            with open(jp) as f:
                cfg = _json.load(f)
            # Primary path on current OpenClaw: cfg["gateway"]["auth"]["token"].
            # Some installs / older schemas store the token at top-level
            # cfg["auth"]["token"] (issue #1127). Try the nested gateway
            # path first, then the top-level auth path so we cover both
            # without breaking the common case.
            gw = cfg.get("gateway", {})
            if isinstance(gw, dict):
                gw_auth = gw.get("auth", {})
                if isinstance(gw_auth, dict) and gw_auth.get("token"):
                    return gw_auth["token"]
            top_auth = cfg.get("auth", {})
            if isinstance(top_auth, dict) and top_auth.get("token"):
                return top_auth["token"]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            pass
    return None


def _detect_disk_mounts():
    """Detect mounted filesystems to monitor (root + any large data drives)."""
    mounts = ["/"]
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    mount_point = parts[1]
                    fs_type = parts[2] if len(parts) > 2 else ""
                    # Include additional data mounts (skip virtual/special filesystems)
                    if (
                        mount_point.startswith("/mnt/")
                        or mount_point.startswith("/data")
                    ) and fs_type not in (
                        "tmpfs",
                        "devtmpfs",
                        "proc",
                        "sysfs",
                        "cgroup",
                        "cgroup2",
                    ):
                        mounts.append(mount_point)
    except (IOError, OSError):
        pass
    return mounts


def get_public_ip():
    """Get the machine's public IP address (useful for cloud/VPS users)."""
    try:
        import urllib.request

        return (
            urllib.request.urlopen("https://api.ipify.org", timeout=2)
            .read()
            .decode()
            .strip()
        )
    except Exception:
        return None


def get_local_ip():
    """Get the machine's LAN IP address."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except (socket.error, OSError):
        # Network unavailable or socket error - common in offline/restricted environments
        return "127.0.0.1"
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error getting local IP: {e}")
        return "127.0.0.1"


# ── HTML Template ───────────────────────────────────────────────────────


import os
import sys

# Force UTF-8 output on Windows (emoji in BANNER would crash with cp1252)
if sys.platform == "win32":
    import io

    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

import threading
from datetime import timezone, timedelta
from flask import (
    Flask,
)

# History / time-series module
try:
    from history import HistoryDB, HistoryCollector, AgentReliabilityScorer

    _HAS_HISTORY = True
except ImportError:
    _HAS_HISTORY = False
    HistoryDB = None
    HistoryCollector = None
    AgentReliabilityScorer = None

_history_db = None
_history_collector = None

# Optional: OpenTelemetry protobuf support for OTLP receiver
_HAS_OTEL_PROTO = False
try:
    from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2
    from opentelemetry.proto.collector.trace.v1 import trace_service_pb2
    from opentelemetry.proto.collector.logs.v1 import logs_service_pb2

    _HAS_OTEL_PROTO = True
except ImportError:
    metrics_service_pb2 = None
    trace_service_pb2 = None
    logs_service_pb2 = None


app = Flask(
    __name__,
    static_folder=os.path.join(os.path.dirname(__file__), 'clawscope', 'static'),
    template_folder=os.path.join(os.path.dirname(__file__), 'clawscope', 'templates'),
)

# Cap request body size (DoS guard). OTLP/JSON batches and config posts are
# small; a 32 MB ceiling lets Flask reject oversized bodies (413) before they
# are read into memory. Override with CLAWSCOPE_MAX_REQUEST_MB for large OTLP
# exporters.
try:
    _MAX_REQUEST_MB = int(os.environ.get("CLAWSCOPE_MAX_REQUEST_MB", "32"))
except (TypeError, ValueError):
    _MAX_REQUEST_MB = 32
app.config["MAX_CONTENT_LENGTH"] = max(1, _MAX_REQUEST_MB) * 1024 * 1024

# ── Cross-platform helpers ──────────────────────────────────────────────
import platform as _platform


# _grep_log_file, _tail_lines, _get_log_dirs moved to helpers/logs.py (re-exported above)


# _detect_host_hardware moved to helpers/hardware.py (re-exported above)


_CURRENT_PLATFORM = _platform.system().lower()
# ── End cross-platform helpers ──────────────────────────────────────────

# ── Configuration (auto-detected, overridable via CLI/env) ──────────────
MC_URL = os.environ.get("MC_URL", "")  # Optional Mission Control URL, empty = disabled
WORKSPACE = None
MEMORY_DIR = None
LOG_DIR = None
SESSIONS_DIR = None
USER_NAME = None
GATEWAY_URL = None  # e.g. http://localhost:18789
GATEWAY_TOKEN = None  # Bearer token for /tools/invoke
CET = timezone(timedelta(hours=1))
# SSE_MAX_SECONDS moved to helpers/streams.py (re-exported above)
# Stream-slot caps + state moved to helpers/streams.py (re-exported above)
EXTRA_SERVICES = []  # List of {'name': str, 'port': int} from --monitor-service flags
# _active_brain_stream_clients moved to helpers/streams.py

# ── Multi-Node Fleet Configuration ─────────────────────────────────────
FLEET_API_KEY = os.environ.get("CLAWSCOPE_FLEET_KEY", "")
FLEET_DB_PATH = None  # Set via CLI or auto-detected
FLEET_NODE_TIMEOUT = 300  # seconds before node is considered offline

# ── Stuck-Session Detection ────────────────────────────────────────────
STUCK_SESSION_TIMEOUT_SEC = 300   # 5 min silent → warning alert
STUCK_SESSION_CRITICAL_SEC = 900  # 15 min silent → critical alert
_STUCK_SESSION_MAX_WINDOW_SEC = 7200  # beyond 2 h, assume completed — stop alerting
_STUCK_SESSION_COOLDOWN_SEC = 1800  # per-session alert cooldown (30 min)
_stuck_session_cooldowns: dict = {}  # session_id → last alert timestamp

# ── Budget & Alert Configuration ───────────────────────────────────────
_budget_paused = False
_budget_paused_at = 0
_budget_paused_reason = ""
_budget_alert_cooldowns = {}  # rule_id -> last_fired_timestamp
_AGENT_DOWN_SECONDS = 300  # 5 min with no OTLP data = agent down alert

# ── Heartbeat Gap Alerting ─────────────────────────────────────────────
_last_heartbeat_ts = 0  # timestamp of last detected heartbeat event
_heartbeat_interval_sec = 1800  # default 30 min, auto-detected from config
_heartbeat_silent_since = 0  # when silence was first detected (0 = not silent)


def _detect_heartbeat_interval():
    """Read heartbeat interval from OpenClaw config."""
    global _heartbeat_interval_sec
    for cf in [
        os.path.expanduser("~/.clawdbot/openclaw.json"),
        os.path.expanduser("~/.openclaw/openclaw.json"),
    ]:
        try:
            with open(cf) as f:
                cfg = json.load(f)
            hb = cfg.get("agents", {}).get("defaults", {}).get("heartbeat", {})
            every = hb.get("every", "")
            if every:
                import re as _re_hb

                m = _re_hb.match(
                    r"^(\d+)\s*(m|min|h|hr|s|sec)?$", str(every).strip().lower()
                )
                if m:
                    val = int(m.group(1))
                    unit = m.group(2) or "m"
                    if unit.startswith("h"):
                        _heartbeat_interval_sec = val * 3600
                    elif unit.startswith("s"):
                        _heartbeat_interval_sec = val
                    else:
                        _heartbeat_interval_sec = val * 60
                    return
        except Exception:
            continue


def _record_heartbeat():
    """Record that a heartbeat event was observed."""
    global _last_heartbeat_ts, _heartbeat_silent_since
    _last_heartbeat_ts = time.time()
    _heartbeat_silent_since = 0  # reset silence tracker


def _detect_sandbox_metadata():
    """Detect sandbox environment metadata. Returns dict or None."""
    sandbox = {}
    # Check environment variables (set by container wrappers like NemoClaw, Docker, etc.)
    name = os.environ.get("SANDBOX_NAME") or os.environ.get("CONTAINER_NAME")
    stype = os.environ.get("SANDBOX_TYPE") or os.environ.get("CONTAINER_TYPE")
    status = os.environ.get("SANDBOX_STATUS", "running")
    # Check if running inside Docker
    in_docker = os.path.exists("/.dockerenv")
    if not in_docker:
        try:
            with open("/proc/1/cgroup", "r") as f:
                in_docker = "docker" in f.read() or "containerd" in f.read()
        except Exception:
            pass
    # Check openclaw.json for sandbox config
    cfg = _load_gw_config()
    sandbox_cfg = cfg.get("sandbox", {}) if isinstance(cfg, dict) else {}
    if isinstance(sandbox_cfg, dict) and sandbox_cfg:
        name = name or sandbox_cfg.get("name")
        stype = stype or sandbox_cfg.get("type")
        status = sandbox_cfg.get("status", status)
    if name or stype or in_docker:
        sandbox["name"] = name or ("Docker Container" if in_docker else "Unknown")
        sandbox["type"] = stype or ("docker" if in_docker else "unknown")
        sandbox["status"] = status
        return sandbox
    return None


def _detect_inference_metadata():
    """Detect inference provider metadata. Returns dict or None."""
    provider = os.environ.get("INFERENCE_PROVIDER")
    model = os.environ.get("INFERENCE_MODEL")
    # Check openclaw.json
    cfg = _load_gw_config()
    if isinstance(cfg, dict):
        inf_cfg = cfg.get("inference", {})
        if isinstance(inf_cfg, dict) and inf_cfg:
            provider = provider or inf_cfg.get("provider")
            model = model or inf_cfg.get("model")
        # Also check default model from standard config
        if not model:
            model = cfg.get("model") or cfg.get("default_model")
        if not provider and model:
            # Infer provider from model name
            m = (model or "").lower()
            if "claude" in m or "anthropic" in m:
                provider = "Anthropic"
            elif "gpt" in m or "o1" in m or "o3" in m or "o4" in m:
                provider = "OpenAI"
            elif "gemini" in m:
                provider = "Google"
            elif "llama" in m or "mistral" in m or "mixtral" in m:
                provider = "Local/Ollama"
    if provider or model:
        return {"provider": provider, "model": model}
    return None


def _detect_security_metadata():
    """Detect security posture metadata. Returns dict or None."""
    security = {}
    cfg = _load_gw_config()
    if isinstance(cfg, dict):
        sec_cfg = cfg.get("security", {})
        if isinstance(sec_cfg, dict):
            if "sandbox_enabled" in sec_cfg:
                security["sandbox_enabled"] = sec_cfg["sandbox_enabled"]
            if "network_policy" in sec_cfg:
                security["network_policy"] = sec_cfg["network_policy"]
        # Check exec security mode
        exec_cfg = cfg.get("exec", {})
        if isinstance(exec_cfg, dict) and exec_cfg.get("security"):
            security["exec_security"] = exec_cfg["security"]
        # Check if auth is configured
        if cfg.get("auth") or cfg.get("token"):
            security["auth_enabled"] = True
        # Check bind address
        bind = cfg.get("bind") or cfg.get("host")
        if bind:
            security["bind_address"] = bind
            security["localhost_only"] = bind in ("127.0.0.1", "localhost", "::1")
    # Check Docker sandbox
    if os.path.exists("/.dockerenv"):
        security["sandbox_enabled"] = True
        security["sandbox_type"] = "docker"
    if security:
        return security
    return None


def _get_heartbeat_status():
    """Return heartbeat gap status for the API."""
    now = time.time()
    interval = _heartbeat_interval_sec
    threshold = interval * 1.5
    gap_sec = (now - _last_heartbeat_ts) if _last_heartbeat_ts > 0 else 0
    status = "unknown"
    if _last_heartbeat_ts == 0:
        status = "unknown"
    elif gap_sec <= interval:
        status = "ok"
    elif gap_sec <= threshold:
        status = "warning"
    else:
        status = "silent"
    return {
        "status": status,
        "last_heartbeat_ts": _last_heartbeat_ts,
        "gap_seconds": int(gap_sec) if _last_heartbeat_ts > 0 else None,
        "interval_seconds": interval,
        "threshold_seconds": int(threshold),
        "silent_since": _heartbeat_silent_since
        if _heartbeat_silent_since > 0
        else None,
    }


# ── Agent-presence detection (no-agent empty-state, sibling of #1604) ──
# Distinct from ``_get_heartbeat_status``:
#   * heartbeat-status answers "has THIS install's daemon checked in yet?"
#     (transient race, resolves in ~30s — drives #1631's onboarding banner)
#   * detect_agent_install() answers "is there any underlying agent at
#     all?" (persistent until the user installs one — drives the
#     "No OpenClaw or NemoClaw detected" page-level empty-state).
# Cached 60s so every tab switch doesn't re-stat 4+ paths and shell out
# to ``shutil.which``.
_agent_presence_cache = {"ts": 0.0, "value": None}
_AGENT_PRESENCE_TTL_SEC = 60


def _openclaw_gateway_running():
    """True only if the OpenClaw gateway is actually live (pid alive or the
    JSON-RPC port is listening). Stat + a 200ms localhost probe; never raises."""
    home = os.environ.get("OPENCLAW_HOME") or os.path.expanduser("~/.openclaw")
    pid_path = os.path.join(home, "gateway", "gateway.pid")
    try:
        if os.path.exists(pid_path):
            with open(pid_path) as fh:
                pid = int((fh.read() or "0").strip())
            if pid > 0:
                os.kill(pid, 0)
                return True
    except (OSError, ValueError):
        pass
    try:
        import socket as _sock
        s = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        s.settimeout(0.2)
        rc = s.connect_ex(("127.0.0.1", 18789))
        s.close()
        return rc == 0
    except Exception:
        return False


def _detect_openclaw_install():
    """Return True only when OpenClaw is GENUINELY installed (a real artifact),
    not when only ClawScope's own ~/.openclaw scratch dir exists.

    ClawScope creates ~/.openclaw/workspace (it drops .clawmetry-fleet.db /
    .clawmetry-metrics.json there), so "the dir exists / is non-empty" is NOT a
    signal — that bare-dir heuristic false-positived OpenClaw on uninstalled
    machines (fixed 2026-05-30). Cheap stat-only checks; no subprocess, no DuckDB.
    """
    import shutil as _shutil
    # 0. The openclaw CLI on PATH or the app bundle — unambiguous install.
    if _shutil.which("openclaw") or os.path.isdir("/Applications/OpenClaw.app"):
        return True
    home = os.environ.get("OPENCLAW_HOME") or os.path.expanduser("~/.openclaw")
    if not home:
        return False
    # 1. Gateway PID file / live gateway — strongest "is/was running" signal.
    if os.path.exists(os.path.join(home, "gateway", "gateway.pid")):
        return True
    if _openclaw_gateway_running():
        return True
    # 2. Session JSONLs (agent has produced events at some point).
    sess_dir = os.path.join(home, "agents", "main", "sessions")
    if os.path.isdir(sess_dir):
        try:
            for name in os.listdir(sess_dir):
                if name.endswith(".jsonl"):
                    return True
        except OSError:
            pass
    # 3. Workspace marker files (SOUL.md / AGENTS.md / MEMORY.md) — a real
    # OpenClaw workspace, not ClawScope's scratch dir.
    ws = os.path.join(home, "workspace")
    for marker in ("SOUL.md", "AGENTS.md", "MEMORY.md"):
        if os.path.exists(os.path.join(ws, marker)):
            return True
    return False


def _detect_nemoclaw_install():
    """Return True if NemoClaw appears installed. Defers to the existing
    ``_detect_nemoclaw`` helper but only needs the boolean — avoids the
    expensive ``nemoclaw list`` subprocess call by short-circuiting on
    ``shutil.which`` and the config dir."""
    import shutil as _shutil
    if _shutil.which("nemoclaw"):
        return True
    cfg = os.path.expanduser("~/.nemoclaw")
    if os.path.isdir(cfg):
        try:
            if any(True for _ in os.scandir(cfg)):
                return True
        except OSError:
            pass
    return False


def _detect_any_local_data():
    """Return True if local DuckDB store has *any* events row. Used as the
    third leg of the no-agent decision so that an OpenClaw-less user who
    is none-the-less getting OTLP traces in still gets the normal UI."""
    try:
        from clawscope import local_store  # type: ignore
        store = local_store.get_store(read_only=True)
    except Exception:
        return False
    # Best-effort: any of these public query helpers returning a row means
    # "we have data". Wrapped in try/except so a missing-table on a half-
    # initialised DB never raises into the UI thread.
    for method, kwargs in (
        ("query_events", {"limit": 1}),
        ("query_heartbeats", {"limit": 1}),
    ):
        try:
            fn = getattr(store, method, None)
            if fn is None:
                continue
            rows = fn(**kwargs)
            if rows:
                return True
        except Exception:
            continue
    return False


def detect_agent_install():
    """Return ``{openclaw_detected, nemoclaw_detected, any_data, signals}``
    answering "is there an underlying agent producing data?".

    Cached for ``_AGENT_PRESENCE_TTL_SEC`` (60s) — every tab switch on the
    dashboard polls this; the underlying filesystem state changes on the
    order of minutes-hours, not milliseconds.
    """
    now = time.time()
    cached = _agent_presence_cache.get("value")
    if cached and (now - _agent_presence_cache["ts"]) < _AGENT_PRESENCE_TTL_SEC:
        return cached
    openclaw = bool(_detect_openclaw_install())
    openclaw_running = bool(_openclaw_gateway_running()) if openclaw else False
    nemoclaw = bool(_detect_nemoclaw_install())
    any_data = bool(_detect_any_local_data())
    signals = []
    if openclaw:
        signals.append("openclaw")
    if nemoclaw:
        signals.append("nemoclaw")
    if any_data:
        signals.append("local_data")
    payload = {
        "openclaw_detected": openclaw,
        "openclaw_running": openclaw_running,  # installed AND gateway live
        "nemoclaw_detected": nemoclaw,
        "any_data": any_data,
        "signals": signals,
        "no_agent": not (openclaw or nemoclaw or any_data),
    }
    _agent_presence_cache["ts"] = now
    _agent_presence_cache["value"] = payload
    return payload


# ── OTLP Metrics Store ─────────────────────────────────────────────────
METRICS_FILE = None  # Set via CLI/env, defaults to {WORKSPACE}/.clawmetry-metrics.json
_metrics_lock = threading.Lock()
_otel_last_received = 0  # timestamp of last OTLP data received

metrics_store = {
    "tokens": [],  # [{timestamp, input, output, total, model, channel, provider}]
    "cost": [],  # [{timestamp, usd, model, channel, provider}]
    "runs": [],  # [{timestamp, duration_ms, model, channel}]
    "messages": [],  # [{timestamp, channel, outcome, duration_ms}]
    "webhooks": [],  # [{timestamp, channel, type}]
    "queues": [],  # [{timestamp, channel, depth}]
}
MAX_STORE_ENTRIES = 10_000
STORE_RETENTION_DAYS = 14


def _metrics_file_path():
    """Get the path to the metrics persistence file."""
    if METRICS_FILE:
        return METRICS_FILE
    if WORKSPACE:
        return os.path.join(WORKSPACE, ".clawmetry-metrics.json")
    return os.path.expanduser("~/.clawmetry-metrics.json")


def _load_metrics_from_disk():
    """Load persisted metrics on startup."""
    global metrics_store, _otel_last_received
    path = _metrics_file_path()
    if not os.path.exists(path):
        return
    try:
        with open(path, "r") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in metrics_store:
                if key in data and isinstance(data[key], list):
                    metrics_store[key] = data[key][-MAX_STORE_ENTRIES:]
            _otel_last_received = data.get("_last_received", 0)
        _expire_old_entries()
    except json.JSONDecodeError as e:
        print(f"[warn]  Warning: Failed to parse metrics file {path}: {e}")
        # Create backup of corrupted file
        backup_path = f"{path}.corrupted.{int(time.time())}"
        try:
            os.rename(path, backup_path)
            print(f"💾 Corrupted file backed up to {backup_path}")
        except OSError:
            pass
    except (IOError, OSError) as e:
        print(f"[warn]  Warning: Failed to read metrics file {path}: {e}")
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error loading metrics: {e}")


def _save_metrics_to_disk():
    """Persist metrics store to JSON file."""
    path = _metrics_file_path()
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        data = {}
        with _metrics_lock:
            for k in metrics_store:
                data[k] = list(metrics_store[k])
        data["_last_received"] = _otel_last_received
        data["_saved_at"] = time.time()
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[warn]  Warning: Failed to save metrics to {path}: {e}")
        if "No space left on device" in str(e):
            print("💾 Disk full! Consider cleaning up old files or expanding storage.")
    except json.JSONEncodeError as e:
        print(f"[warn]  Warning: Failed to serialize metrics data: {e}")
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error saving metrics: {e}")


def _expire_old_entries():
    """Remove entries older than STORE_RETENTION_DAYS."""
    cutoff = time.time() - (STORE_RETENTION_DAYS * 86400)
    with _metrics_lock:
        for key in metrics_store:
            metrics_store[key] = [
                e for e in metrics_store[key] if e.get("timestamp", 0) > cutoff
            ][-MAX_STORE_ENTRIES:]


def _add_metric(category, entry):
    """Add an entry to the metrics store (thread-safe)."""
    global _otel_last_received
    with _metrics_lock:
        metrics_store[category].append(entry)
        if len(metrics_store[category]) > MAX_STORE_ENTRIES:
            metrics_store[category] = metrics_store[category][-MAX_STORE_ENTRIES:]
        _otel_last_received = time.time()
    # Check budget on cost entries
    if category == "cost":
        try:
            _budget_check()
        except Exception:
            pass


def _metrics_flush_loop():
    """Background thread: save metrics to disk every 60 seconds."""
    while True:
        time.sleep(60)
        try:
            _expire_old_entries()
            _save_metrics_to_disk()
        except KeyboardInterrupt:
            print("📊 Metrics flush loop shutting down...")
            break
        except Exception as e:
            print(f"[warn]  Warning: Error in metrics flush loop: {e}")
            # Continue running despite errors


def _start_metrics_flush_thread():
    """Start the background metrics flush thread."""
    t = threading.Thread(target=_metrics_flush_loop, daemon=True)
    t.start()


def _has_otel_data():
    """Check if we have any OTLP metrics data."""
    return any(len(metrics_store[k]) > 0 for k in metrics_store)


# ── Multi-Node Fleet Database ───────────────────────────────────────────

_fleet_db_lock = threading.Lock()


def _fleet_db_path():
    """Get path to the fleet SQLite database.

    Always uses ~/.clawscope/fleet.db, creating the directory if needed.
    The curl installer creates ~/.clawscope/ but we must not rely on that --
    this function is the authoritative path and ensures the dir exists.

    Falls back to a workspace-relative path when WORKSPACE is set (dev mode).
    """
    if FLEET_DB_PATH:
        return FLEET_DB_PATH
    if WORKSPACE:
        return os.path.join(WORKSPACE, ".clawmetry-fleet.db")
    # Always use ~/.clawscope/fleet.db -- create the dir if the installer
    # has not run yet or this is a fresh pip install without curl | bash.
    preferred_dir = os.path.expanduser("~/.clawscope")
    try:
        os.makedirs(preferred_dir, exist_ok=True)
    except OSError:
        pass  # makedirs failed (permissions?), fall through to legacy path
    if os.path.isdir(preferred_dir):
        return os.path.join(preferred_dir, "fleet.db")
    # Last resort: legacy flat file in home dir (pre-installer environments)
    return os.path.expanduser("~/.clawmetry-fleet.db")


def _fleet_db():
    """Get a SQLite connection to the fleet database."""
    path = _fleet_db_path()
    # Ensure parent directory exists (defence-in-depth: guards against callers
    # that bypass _fleet_init_db, and older code paths that skipped makedirs).
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    db = _sqlite3.connect(path, timeout=10)
    db.row_factory = _sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    return db


def _fleet_init_db():
    """Initialize fleet database tables."""
    path = _fleet_db_path()
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    db = _fleet_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS nodes (
            node_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            hostname TEXT,
            tags TEXT,
            api_key_hash TEXT,
            version TEXT,
            registered_at REAL,
            last_seen_at REAL,
            status TEXT DEFAULT 'unknown'
        );
        CREATE TABLE IF NOT EXISTS node_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL,
            timestamp REAL NOT NULL,
            metrics_json TEXT NOT NULL,
            FOREIGN KEY (node_id) REFERENCES nodes(node_id)
        );
        CREATE INDEX IF NOT EXISTS idx_node_metrics_node_ts
            ON node_metrics(node_id, timestamp DESC);
    """)
    db.close()


def _fleet_check_key(req):
    """Validate fleet API key from request header. Returns True if valid."""
    if not FLEET_API_KEY:
        return True  # No key configured = open (for dev/testing)
    key = req.headers.get("X-Fleet-Key", "")
    return hmac.compare_digest(key, FLEET_API_KEY)


def _fleet_update_statuses():
    """Update node statuses based on last_seen_at."""
    cutoff = time.time() - FLEET_NODE_TIMEOUT
    with _fleet_db_lock:
        db = _fleet_db()
        db.execute(
            "UPDATE nodes SET status = 'offline' WHERE last_seen_at < ? AND status != 'offline'",
            (cutoff,),
        )
        db.commit()
        db.close()


def _fleet_prune_metrics():
    """Remove metrics older than 7 days."""
    cutoff = time.time() - (7 * 86400)
    with _fleet_db_lock:
        db = _fleet_db()
        db.execute("DELETE FROM node_metrics WHERE timestamp < ?", (cutoff,))
        db.commit()
        db.close()


def _fleet_maintenance_loop():
    """Background thread: update statuses and prune old metrics."""
    while True:
        time.sleep(300)  # every 5 minutes
        try:
            _fleet_update_statuses()
            _fleet_prune_metrics()
        except Exception as e:
            print(f"Warning: Fleet maintenance error: {e}")


def _start_fleet_maintenance_thread():
    """Start the background fleet maintenance thread."""
    t = threading.Thread(target=_fleet_maintenance_loop, daemon=True)
    t.start()


# ── Stuck-Session Health Loop ──────────────────────────────────────────


def _check_stuck_sessions() -> None:
    """Fire a stuck_session alert for any session silent longer than STUCK_SESSION_TIMEOUT_SEC.

    Uses the session's updatedAt (ms) as the last-activity proxy.  For the
    gateway-RPC path, sessions.list only contains live sessions, making this
    reliable.  For the file-based fallback, file mtime serves as the proxy;
    we cap the upper window at 2 h to avoid alerting on sessions that simply
    finished without a terminal event.
    """
    global _stuck_session_cooldowns
    now = time.time()
    try:
        sessions = _get_sessions()
    except Exception:
        return
    for s in sessions:
        sid = s.get("sessionId", "")
        if not sid:
            continue
        # Don't alert on ClawScope's own helper sessions (clawscope-fix /
        # clawscope-selfevolve / clawscope-mem-probe …) — they're our plumbing,
        # not the user's agent activity. Override: CLAWSCOPE_SHOW_INTERNAL_SESSIONS=1.
        from clawscope.config import hide_clawscope_session
        if hide_clawscope_session(sid):
            continue
        updated_ms = s.get("updatedAt") or 0
        if not updated_ms:
            continue
        age_sec = now - (updated_ms / 1000.0)
        if age_sec < STUCK_SESSION_TIMEOUT_SEC:
            continue  # still active
        if age_sec > _STUCK_SESSION_MAX_WINDOW_SEC:
            continue  # too old — likely completed, not stuck
        last_alerted = _stuck_session_cooldowns.get(sid, 0)
        if now - last_alerted < _STUCK_SESSION_COOLDOWN_SEC:
            continue
        _stuck_session_cooldowns[sid] = now
        severity = "critical" if age_sec >= STUCK_SESSION_CRITICAL_SEC else "warning"
        minutes = int(age_sec / 60)
        # Build a richer, human-readable label so users see WHAT got stuck, not
        # a UUID prefix. Order of preference: first user prompt (= the actual
        # task the agent was given) → displayName (if it isn't just a UUID
        # prefix itself) → channel + agent + model fallback → UUID prefix.
        label = _stuck_session_label(s, sid)
        agent = s.get("agent", "main")
        msg = (
            f'Session "{label}" appears stuck — no activity for {minutes} min'
            f" (agent: {agent})"
        )
        # rule_id carries the FULL session id (was [:32] truncated, which broke
        # frontend deep-links for standard UUID/UUID-ish session keys). Exact
        # match still works for cooldown lookup.
        _fire_alert(f"stuck_session_{sid}", "stuck_session", msg, severity=severity)


_UUIDISH_RE = _re.compile(r"^[0-9a-f]{6,}([-_][0-9a-f]+)*$", _re.I)


def _stuck_session_label(sess: dict, sid: str) -> str:
    """Render a human-readable label for the stuck-session banner.

    Tries (in order): the session's first user prompt (the actual task) →
    the gateway-supplied displayName (if it isn't a bare UUID) → a context
    blurb (channel · agent · model) → a UUID prefix. Bounded to ~60 chars.
    Never raises — falls through to ``sid[:16]`` on any error so the alert
    still fires.
    """
    try:
        prompt = _first_user_prompt_for_session(sid)
        if prompt:
            return prompt[:60] + ("…" if len(prompt) > 60 else "")
        name = (sess.get("displayName") or "").strip()
        # Skip pure UUID-prefix display names (the gateway returns these when
        # the agent never set a real one — they're noise to the user).
        if name and not _UUIDISH_RE.match(name):
            return name[:60]
        bits = [b for b in (sess.get("channel"), sess.get("agent"), sess.get("model")) if b]
        if bits:
            return " · ".join(str(b) for b in bits)[:60]
    except Exception:
        pass
    return sid[:16]


def _first_user_prompt_for_session(sid: str) -> str:
    """Return the first user-message text from the session JSONL, truncated.

    The user prompt is the most informative single piece of context for a
    stuck session (it's the task the agent was given). Read just enough of
    the file to extract it; bail on any error (network-mounted dirs, missing
    file, malformed lines) — the caller has a safe fallback. PR docs:
    matches ``_extract_spawn_task`` shape (dashboard.py:14825) but as a
    module-level helper so other features can reuse it.
    """
    try:
        sessions_dir = _get_sessions_dir()
        fpath = os.path.join(sessions_dir, sid + ".jsonl")
        if not os.path.isfile(fpath):
            return ""
        with open(fpath) as f:
            for line in f:
                try:
                    obj = json.loads(line.strip())
                except (json.JSONDecodeError, ValueError):
                    continue
                # OpenClaw v3 normalises to {type:"prompt.submitted",
                # data:{finalPromptText:...}}; legacy event shape is
                # {type:"message", message:{role:"user", content:...}}.
                if obj.get("type") in ("prompt.submitted",) or obj.get("_v3_type") == "prompt.submitted":
                    txt = (obj.get("data", {}) or {}).get("finalPromptText") or obj.get("finalPromptText")
                    if isinstance(txt, str) and txt.strip():
                        return txt.strip()
                if obj.get("type") == "message":
                    m = obj.get("message", {}) or {}
                    if m.get("role") != "user":
                        continue
                    content = m.get("content", "")
                    if isinstance(content, str) and content.strip():
                        return content.strip()
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                t = block.get("text", "")
                                if isinstance(t, str) and t.strip():
                                    return t.strip()
    except Exception:
        pass
    return ""


def _session_health_loop() -> None:
    """Background thread: check for stuck sessions every 30 s."""
    while True:
        time.sleep(30)
        try:
            _check_stuck_sessions()
        except Exception as e:
            print(f"Warning: stuck-session check error: {e}")


def _start_session_health_thread() -> None:
    """Start the background stuck-session detection thread."""
    t = threading.Thread(target=_session_health_loop, daemon=True)
    t.start()


# ── Budget & Alert Database ────────────────────────────────────────────


def _budget_init_db():
    """Initialize budget and alert tables in the fleet database."""
    db = _fleet_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS budget_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alert_rules (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            threshold REAL NOT NULL,
            channels TEXT NOT NULL,
            cooldown_min INTEGER DEFAULT 30,
            enabled INTEGER DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alert_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT,
            type TEXT NOT NULL,
            message TEXT NOT NULL,
            channel TEXT NOT NULL,
            fired_at REAL NOT NULL,
            acknowledged INTEGER DEFAULT 0,
            ack_at REAL,
            FOREIGN KEY (rule_id) REFERENCES alert_rules(id)
        );
        CREATE INDEX IF NOT EXISTS idx_alert_history_fired
            ON alert_history(fired_at DESC);
        CREATE INDEX IF NOT EXISTS idx_alert_history_rule
            ON alert_history(rule_id, fired_at DESC);
    """)
    db.close()


def _get_budget_config():
    """Get all budget config as a dict."""
    defaults = {
        "daily_limit": 0,
        "weekly_limit": 0,
        "monthly_limit": 0,
        "auto_pause_enabled": False,
        "auto_pause_threshold_pct": 100,
        "auto_pause_threshold_usd": 0,
        "auto_pause_action": "pause",
        "warning_threshold_pct": 80,
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        # Issue #555 Phase 1 — hard budget cap. Distinct from
        # ``*_limit`` (soft, warning-thresholded). When ``*_cap_usd`` is
        # > 0 and current spend meets/exceeds it, ``_is_over_cap()``
        # returns True and the dashboard banner shows the resume CTA.
        # ``session_cap_usd`` is accepted now and consumed by per-session
        # accounting in Phase 2.
        "daily_cap_usd": 0.0,
        "monthly_cap_usd": 0.0,
        "session_cap_usd": 0.0,
    }
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute("SELECT key, value FROM budget_config").fetchall()
            db.close()
        for row in rows:
            k = row["key"]
            v = row["value"]
            if k in defaults:
                if isinstance(defaults[k], bool):
                    defaults[k] = v.lower() in ("true", "1", "yes")
                elif isinstance(defaults[k], (int, float)):
                    try:
                        defaults[k] = float(v)
                    except ValueError:
                        pass
                else:
                    defaults[k] = v
    except Exception:
        pass
    return defaults


def _set_budget_config(updates):
    """Update budget config keys."""
    now = time.time()
    with _fleet_db_lock:
        db = _fleet_db()
        for k, v in updates.items():
            db.execute(
                "INSERT OR REPLACE INTO budget_config (key, value, updated_at) VALUES (?, ?, ?)",
                (k, str(v), now),
            )
        db.commit()
        db.close()


_SEVERITY_LEVELS = {"info": 0, "warning": 1, "critical": 2}
_SEVERITY_COLORS_SLACK = {"info": "#36a64f", "warning": "#f59e0b", "critical": "#ef4444"}
_SEVERITY_COLORS_DISCORD = {"info": 3581519, "warning": 16023040, "critical": 15680580}


def _default_alerts_webhook_config():
    return {
        "webhook_url": "",
        "slack_webhook_url": "",
        "discord_webhook_url": "",
        # PagerDuty Events API v2 integration key (32-char hex). Empty = disabled.
        "pagerduty_routing_key": "",
        # OpsGenie API key (Authorization: GenieKey ...). Empty = disabled.
        "opsgenie_api_key": "",
        # Optional EU host override for OpsGenie ("https://api.eu.opsgenie.com").
        "opsgenie_api_url": "",
        "cost_spike_alerts": True,
        "agent_error_rate_alerts": True,
        "security_posture_changes": True,
        "min_severity": "warning",
    }


def _load_alerts_webhook_config():
    cfg = _default_alerts_webhook_config()
    try:
        if os.path.exists(_ALERTS_CONFIG_FILE):
            with open(_ALERTS_CONFIG_FILE, "r") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in cfg:
                    if k in data:
                        cfg[k] = data[k]
                if "min_severity" in data:
                    cfg["min_severity"] = data["min_severity"]
    except Exception:
        pass
    return cfg


def _save_alerts_webhook_config(updates):
    cfg = _load_alerts_webhook_config()
    allowed = {
        "webhook_url", "slack_webhook_url", "discord_webhook_url",
        "pagerduty_routing_key", "opsgenie_api_key", "opsgenie_api_url",
        "cost_spike_alerts", "agent_error_rate_alerts", "security_posture_changes",
        "min_severity",
    }
    for k in allowed:
        if k in updates:
            cfg[k] = updates[k]
    try:
        os.makedirs(os.path.dirname(_ALERTS_CONFIG_FILE), exist_ok=True)
        with open(_ALERTS_CONFIG_FILE, "w") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass
    return cfg


def _should_send_webhook_for_type(alert_type):
    cfg = _load_alerts_webhook_config()
    if alert_type in (
        "cost_spike",
        "daily_threshold_breached",
        "weekly_threshold_breached",
    ):
        return bool(cfg.get("cost_spike_alerts", True))
    if alert_type == "agent_error_rate":
        return bool(cfg.get("agent_error_rate_alerts", True))
    if alert_type == "security_posture_change":
        return bool(cfg.get("security_posture_changes", True))
    return True


def _severity_passes_filter(severity):
    """Return True if the given severity meets the configured minimum threshold."""
    cfg = _load_alerts_webhook_config()
    min_sev = str(cfg.get("min_severity", "warning")).lower()
    min_level = _SEVERITY_LEVELS.get(min_sev, 1)
    sev_level = _SEVERITY_LEVELS.get(str(severity).lower(), 1)
    return sev_level >= min_level


def _send_slack_alert(message, severity="warning", title="ClawScope Alert"):
    """Send a Slack-formatted attachment alert using the configured Slack webhook URL."""
    cfg = _load_alerts_webhook_config()
    url = str(cfg.get("slack_webhook_url", "")).strip()
    if not url:
        return
    color = _SEVERITY_COLORS_SLACK.get(str(severity).lower(), "#f59e0b")
    payload = {
        "attachments": [
            {
                "color": color,
                "title": title,
                "text": message,
                "footer": "ClawScope",
                "ts": int(time.time()),
                "fields": [
                    {"title": "Severity", "value": severity.upper(), "short": True},
                ],
            }
        ]
    }
    _send_webhook_alert(url, payload, payload_type="generic")


def _send_discord_alert(message, severity="warning", title="ClawScope Alert"):
    """Send a Discord embed alert using the configured Discord webhook URL."""
    cfg = _load_alerts_webhook_config()
    url = str(cfg.get("discord_webhook_url", "")).strip()
    if not url:
        return
    color = _SEVERITY_COLORS_DISCORD.get(str(severity).lower(), 16023040)
    payload = {
        "embeds": [
            {
                "title": title,
                "description": message,
                "color": color,
                "fields": [
                    {"name": "Severity", "value": severity.upper(), "inline": True},
                ],
                "footer": {"text": "ClawScope"},
                "timestamp": datetime.utcfromtimestamp(time.time()).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
        ]
    }
    _send_webhook_alert(url, payload, payload_type="generic")


def _dispatch_alert(title, message, severity="warning", alert_type=None):
    """Dispatch an alert to all configured channels (Slack, Discord, generic webhook).

    Respects the global min_severity filter and per-type toggles.
    Called automatically from _fire_alert() so all alerts reach webhook channels.
    """
    if not _severity_passes_filter(severity):
        return
    if alert_type and not _should_send_webhook_for_type(alert_type):
        return
    cfg = _load_alerts_webhook_config()
    generic_url = str(cfg.get("webhook_url", "")).strip()
    slack_url = str(cfg.get("slack_webhook_url", "")).strip()
    discord_url = str(cfg.get("discord_webhook_url", "")).strip()

    if generic_url:
        payload = {
            "type": alert_type or "alert",
            "title": title,
            "message": message,
            "severity": severity,
            "timestamp": time.time(),
        }
        _send_webhook_alert(generic_url, payload, payload_type="generic")
    if slack_url:
        _send_slack_alert(message, severity=severity, title=title)
    if discord_url:
        _send_discord_alert(message, severity=severity, title=title)


def _dispatch_configured_webhooks(alert_type, payload):
    if not _should_send_webhook_for_type(alert_type):
        return
    cfg = _load_alerts_webhook_config()
    generic_url = str(cfg.get("webhook_url", "")).strip()
    slack_url = str(cfg.get("slack_webhook_url", "")).strip()
    discord_url = str(cfg.get("discord_webhook_url", "")).strip()
    if generic_url:
        _send_webhook_alert(generic_url, payload, payload_type="generic")
    if slack_url:
        _send_webhook_alert(slack_url, payload, payload_type="slack")
    if discord_url:
        _send_webhook_alert(discord_url, payload, payload_type="discord")


def _fire_alert(rule_id, alert_type, message, channels=None, severity="warning"):
    """Fire an alert with cooldown check and dispatch to configured webhook channels."""
    global _budget_alert_cooldowns
    now = time.time()

    # Check cooldown (default 30 min for budget alerts)
    cooldown_sec = 1800
    last_fired = _budget_alert_cooldowns.get(rule_id, 0)
    if now - last_fired < cooldown_sec:
        return

    _budget_alert_cooldowns[rule_id] = now

    # Save to alert history
    if channels is None:
        channels = ["banner"]
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            for ch in channels:
                db.execute(
                    "INSERT INTO alert_history (rule_id, type, message, channel, fired_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (rule_id, alert_type, message, ch, now),
                )
            db.commit()
            db.close()
    except Exception as e:
        print(f"Warning: Failed to save alert history: {e}")

    # Send to explicit channels (telegram, banner, webhook)
    for ch in channels:
        if ch == "telegram":
            _send_telegram_alert(message)
        elif ch == "webhook":
            pass  # legacy: webhook dispatch now handled below via _dispatch_alert

    # LLM-narrated enrichment (issue #1412, Feature C).  Replaces the raw
    # threshold string with a 1-3 sentence human explanation when the LLM is
    # available and the event hasn't been coalesced.  Falls back silently.
    try:
        from clawscope import narrator as _narrator
        _narrated = _narrator.narrate(
            alert_type or "threshold",
            {"message": message, "rule_id": rule_id, "alert_type": alert_type,
             "severity": severity},
        )
        if _narrated:
            message = _narrated
    except Exception:
        pass

    # Always dispatch to configured alert channels (Slack / Discord / generic webhook)
    _dispatch_alert(
        title=f"ClawScope Alert [{alert_type}]",
        message=message,
        severity=severity,
        alert_type=alert_type,
    )


def _send_telegram_alert(message):
    """Send alert via direct Telegram API (preferred) or gateway fallback."""
    try:
        cfg = _get_budget_config()
        token = str(cfg.get("telegram_bot_token", "")).strip()
        chat_id = str(cfg.get("telegram_chat_id", "")).strip()
        if token and chat_id:
            import urllib.request

            url = f"https://api.telegram.org/bot{token}/sendMessage"
            payload = json.dumps(
                {
                    "chat_id": chat_id,
                    "text": f"[ClawScope Alert] {message}",
                    "parse_mode": "Markdown",
                }
            ).encode()
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=10)
            return
    except Exception as e:
        print(f"Warning: Direct Telegram alert failed: {e}")
    try:
        _gw_invoke(
            "message",
            {
                "action": "send",
                "message": f"[ClawScope Alert] {message}",
            },
        )
    except Exception:
        pass


# PagerDuty and OpsGenie integration constants. The actual payload
# builders + transport moved to the closed-source clawscope-pro package
# (clawscope_pro/sinks/{pagerduty,opsgenie}.py) per the open-core plan.
# These constants are public URLs / trivial maps and stay in OSS so the
# alerts/webhook-test endpoint can reference them for its UI hints
# without importing the closed package.
_PD_SEVERITY = {"info": "info", "warning": "warning", "error": "error", "critical": "critical"}
_OG_PRIORITY = {"info": "P5", "warning": "P3", "error": "P2", "critical": "P1"}
_PD_EVENTS_URL = "https://events.pagerduty.com/v2/enqueue"
_OG_DEFAULT_API_URL = "https://api.opsgenie.com/v2/alerts"


def _pro_sinks():
    """Local-only build: no cloud sinks. Always returns ``None``.

    Cached implicitly by the Python import system; first miss pays one
    ImportError, subsequent misses are a dict lookup.
    """
    return None


def _build_pagerduty_payload(alert_data: dict, routing_key: str) -> dict:
    """Delegate to clawscope-pro's PD payload builder.

    Returns ``{}`` when the closed package is not installed so callers
    can detect "no payload built" without exception handling. Public OSS
    cannot actually send PagerDuty events (sink delegation no-ops); this
    helper is here only for tests and for backward-compatible signatures
    in routes/alerts.py callers.
    """
    sinks = _pro_sinks()
    if sinks is None:
        return {}
    try:
        return sinks.build_pagerduty_payload(alert_data, routing_key)
    except Exception:
        return {}


def _build_opsgenie_payload(alert_data: dict) -> dict:
    """Delegate to clawscope-pro's OpsGenie payload builder. Returns
    ``{}`` when the closed package is not installed."""
    sinks = _pro_sinks()
    if sinks is None:
        return {}
    try:
        return sinks.build_opsgenie_payload(alert_data)
    except Exception:
        return {}


def _send_webhook_alert(url, alert_data, payload_type="generic"):
    """Send alert to a webhook URL (generic JSON, Slack attachment, Discord
    embed). PagerDuty + OpsGenie are delegated to clawscope-pro when
    installed; when not installed the call is a no-op (Pro feature).
    """
    # PagerDuty + OpsGenie moved to clawscope-pro/sinks/. Delegate when
    # the closed package is installed; log + return when it isn't (so
    # OSS-only callers don't pretend the alert went out).
    if payload_type in ("pagerduty", "opsgenie"):
        import logging as _lg
        _wh_log = _lg.getLogger("clawscope.dashboard.webhook")
        sinks = _pro_sinks()
        if sinks is None:
            _wh_log.info(
                "_send_webhook_alert: %s sink requires clawscope-pro "
                "(install with a license key, or use Cloud Pro). "
                "Alert dropped.", payload_type,
            )
            return
        try:
            if payload_type == "pagerduty":
                routing_key = str(alert_data.get("_pd_routing_key", "")).strip()
                if not routing_key:
                    return
                sinks.send_pagerduty(alert_data, routing_key)
            else:
                api_key = str(alert_data.get("_og_api_key", "")).strip()
                if not api_key:
                    return
                og_url = (url or "").strip() or None
                sinks.send_opsgenie(alert_data, api_key, api_url=og_url)
        except Exception as exc:
            _wh_log.warning("_send_webhook_alert: %s delegation failed: %s", payload_type, exc)
        return

    try:
        import urllib.request as _ur

        extra_headers: dict[str, str] = {}
        if payload_type == "discord":
            message_text = (
                alert_data.get("message")
                or "[{t}] cost=${c} threshold=${th}".format(
                    t=alert_data.get("type", "alert"),
                    c=alert_data.get("cost_usd", 0),
                    th=alert_data.get("threshold", 0),
                )
            )
            severity = str(alert_data.get("severity", "warning")).lower()
            color = _SEVERITY_COLORS_DISCORD.get(severity, 16023040)
            body = {
                "embeds": [
                    {
                        "title": alert_data.get("title", "ClawScope Alert"),
                        "description": message_text,
                        "color": color,
                        "fields": [
                            {"name": "Severity", "value": severity.upper(), "inline": True},
                            {"name": "Type", "value": str(alert_data.get("type", "alert")), "inline": True},
                        ],
                        "footer": {"text": "ClawScope"},
                        "timestamp": datetime.utcfromtimestamp(time.time()).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    }
                ]
            }
        elif payload_type == "slack":
            message_text = (
                alert_data.get("message")
                or "[{t}] cost=${c} threshold=${th}".format(
                    t=alert_data.get("type", "alert"),
                    c=alert_data.get("cost_usd", 0),
                    th=alert_data.get("threshold", 0),
                )
            )
            severity = str(alert_data.get("severity", "warning")).lower()
            color = _SEVERITY_COLORS_SLACK.get(severity, "#f59e0b")
            body = {
                "attachments": [
                    {
                        "color": color,
                        "title": alert_data.get("title", "ClawScope Alert"),
                        "text": message_text,
                        "footer": "ClawScope",
                        "ts": int(time.time()),
                        "fields": [
                            {"title": "Severity", "value": severity.upper(), "short": True},
                            {"title": "Type", "value": str(alert_data.get("type", "alert")), "short": True},
                        ],
                    }
                ]
            }
        else:
            body = alert_data
            target_url = url
        # PD/OpsGenie branches set their own target_url; everything else uses
        # the caller-supplied url (covers generic / slack / discord).
        if payload_type not in ("pagerduty", "opsgenie"):
            target_url = url
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        headers.update(extra_headers)
        req = _ur.Request(
            target_url,
            data=data,
            headers=headers,
            method="POST",
        )
        _ur.urlopen(req, timeout=10)
    except Exception:
        pass


def _dispatch_alert_to_all_sinks(alert_data: dict) -> list[str]:
    """Send an alert to every configured sink in one shot.

    Returns the list of sinks that were attempted (e.g. ``["slack",
    "pagerduty"]``). Used by the dispatcher hooks + the /test endpoint.
    Each ``_send_webhook_alert`` call is best-effort: failures are
    swallowed so a flaky vendor doesn't break the rest of the fan-out.
    """
    cfg = _load_alerts_webhook_config()
    sent: list = []
    url = str(cfg.get("webhook_url", "")).strip()
    if url:
        _send_webhook_alert(url, alert_data, payload_type="generic")
        sent.append("generic")
    slack = str(cfg.get("slack_webhook_url", "")).strip()
    if slack:
        _send_webhook_alert(slack, alert_data, payload_type="slack")
        sent.append("slack")
    discord = str(cfg.get("discord_webhook_url", "")).strip()
    if discord:
        _send_webhook_alert(discord, alert_data, payload_type="discord")
        sent.append("discord")
    pd_key = str(cfg.get("pagerduty_routing_key", "")).strip()
    if pd_key:
        # Stash the key on the payload so the formatter can read it; it
        # never leaks into outbound generic/slack/discord bodies because
        # they don't read the underscore-prefixed keys.
        _send_webhook_alert(
            "",  # ignored; PD uses the fixed enqueue endpoint
            dict(alert_data, _pd_routing_key=pd_key),
            payload_type="pagerduty",
        )
        sent.append("pagerduty")
    og_key = str(cfg.get("opsgenie_api_key", "")).strip()
    if og_key:
        og_url = str(cfg.get("opsgenie_api_url", "")).strip() or _OG_DEFAULT_API_URL
        _send_webhook_alert(
            og_url,
            dict(alert_data, _og_api_key=og_key),
            payload_type="opsgenie",
        )
        sent.append("opsgenie")
    return sent


def _get_alert_rules():
    """Get all alert rules."""
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute(
                "SELECT * FROM alert_rules ORDER BY created_at DESC"
            ).fetchall()
            db.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _get_alert_history(limit=50):
    """Get recent alert history."""
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute(
                "SELECT * FROM alert_history ORDER BY fired_at DESC LIMIT ?", (limit,)
            ).fetchall()
            db.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _get_active_alerts():
    """Get unacknowledged alerts from last 24h."""
    cutoff = time.time() - 86400
    try:
        with _fleet_db_lock:
            db = _fleet_db()
            rows = db.execute(
                "SELECT * FROM alert_history WHERE acknowledged = 0 AND fired_at > ? "
                "ORDER BY fired_at DESC LIMIT 20",
                (cutoff,),
            ).fetchall()
            db.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _detect_error_spikes():
    """Scan recent session JSONL files for per-agent error spikes (GH#954).

    Fires one grouped alert when a session emits >= ERROR_SPIKE_THRESHOLD
    error events within the last ERROR_SPIKE_WINDOW_SEC seconds, instead of
    N separate alerts.  Dedup is handled by _fire_alert's per-rule_id cooldown.
    """
    from collections import Counter as _Counter

    now = time.time()
    window_start = now - _ERROR_SPIKE_WINDOW_SEC
    sessions_dir = _get_sessions_dir()
    if not os.path.isdir(sessions_dir):
        return

    for fname in os.listdir(sessions_dir):
        if not fname.endswith(".jsonl"):
            continue
        if ".deleted." in fname or ".trajectory." in fname or ".checkpoint." in fname:
            continue
        fpath = os.path.join(sessions_dir, fname)
        try:
            if os.path.getmtime(fpath) < window_start - 5:
                continue
        except OSError:
            continue

        sid = fname[: -len(".jsonl")]
        error_events = []
        try:
            with open(fpath, "r") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("type") != "error":
                        continue
                    raw_ts = (
                        obj.get("timestamp")
                        or obj.get("time")
                        or obj.get("created_at")
                    )
                    dt = _parse_event_timestamp(raw_ts, None)
                    if dt is None:
                        continue
                    try:
                        ts = dt.timestamp()
                    except Exception:
                        continue
                    if ts < window_start:
                        continue
                    error_events.append(obj)
        except OSError:
            continue

        if len(error_events) < _ERROR_SPIKE_THRESHOLD:
            continue

        msgs = []
        for ev in error_events:
            raw = ev.get("error") or ev.get("message") or ev.get("content") or ""
            if isinstance(raw, dict):
                raw = raw.get("content") or raw.get("text") or str(raw)
            msgs.append(str(raw)[:80])
        dominant = _Counter(msgs).most_common(1)[0][0] if msgs else "unknown error"

        agent_label = sid if len(sid) <= 24 else sid[:24]
        count = len(error_events)
        alert_msg = (
            f"Error spike: {agent_label}: {dominant} "
            f"({count}× in {_ERROR_SPIKE_WINDOW_SEC}s)"
        )
        rule_id = (
            "error_spike_"
            + sid[:20]
            + "_"
            + dominant[:30].replace(" ", "_").replace("/", "_")
        )
        _fire_alert(
            rule_id=rule_id,
            alert_type="error_spike",
            message=alert_msg,
            channels=["banner"],
            severity="error",
        )


def _budget_monitor_loop():
    """Background thread: check for anomalies, agent-down, and custom alert rules."""
    global \
        _budget_alert_cooldowns, \
        _security_posture_hash, \
        _budget_paused, \
        _budget_paused_at, \
        _budget_paused_reason
    while True:
        time.sleep(60)
        try:
            now = time.time()

            # Agent-down check
            if (
                _otel_last_received > 0
                and (now - _otel_last_received) > _AGENT_DOWN_SECONDS
            ):
                _fire_alert(
                    rule_id="agent_down",
                    alert_type="agent_down",
                    message=f"Agent appears down: no OTLP data for {int((now - _otel_last_received) / 60)} minutes",
                    channels=["banner", "telegram"],
                )

            # Heartbeat gap check
            if _last_heartbeat_ts > 0:
                hb_gap = now - _last_heartbeat_ts
                hb_threshold = _heartbeat_interval_sec * 1.5
                if hb_gap > hb_threshold:
                    if _heartbeat_silent_since == 0:
                        globals()["_heartbeat_silent_since"] = now
                    gap_min = int(hb_gap / 60)
                    _fire_alert(
                        rule_id="heartbeat_gap",
                        alert_type="heartbeat_silent",
                        message=f"Agent heartbeat silent for {gap_min} minutes (expected every {int(_heartbeat_interval_sec / 60)}m)",
                        channels=["banner", "telegram"],
                    )

            # Anomaly check: today's cost > 2x 7-day average
            status = _get_budget_status()
            daily_spent = status["daily_spent"]
            if daily_spent > 0:
                week_avg = (
                    status["weekly_spent"] / 7 if status["weekly_spent"] > 0 else 0
                )
                if week_avg > 0 and daily_spent > week_avg * 2:
                    ratio = daily_spent / week_avg
                    _fire_alert(
                        rule_id="anomaly_daily",
                        alert_type="anomaly",
                        message=f"Spending anomaly: today ${daily_spent:.2f} is {ratio:.1f}x the 7-day average (${week_avg:.2f}/day)",
                        channels=["banner", "telegram"],
                    )
                    _dispatch_configured_webhooks(
                        "cost_spike",
                        {
                            "type": "cost_spike",
                            "agent": "main",
                            "cost_usd": round(daily_spent, 4),
                            "threshold": round(week_avg * 2, 4),
                            "timestamp": now,
                            "message": f"Cost spike detected: {ratio:.1f}x daily average",
                        },
                    )

            # Token velocity alert (GH#313): detect runaway agent loops
            try:
                vel = _compute_velocity_status()
                if vel["active"]:
                    reasons_str = "; ".join(vel["reasons"])
                    sid_hint = (
                        f" (session: {vel['triggeringSession'][:12]}...)"
                        if vel.get("triggeringSession")
                        else ""
                    )
                    msg = f"\u26a1 Runaway loop detected{sid_hint}: {reasons_str}"
                    _fire_alert(
                        rule_id="token_velocity",
                        alert_type="token_velocity",
                        message=msg,
                        channels=["banner", "telegram"],
                    )
            except Exception as _vel_err:
                print(f"Warning: velocity check failed: {_vel_err}")
            # Error-spike detection (GH#954): per-session N-errors-in-window grouping
            try:
                _detect_error_spikes()
            except Exception as _spike_err:
                print(f"Warning: error spike check failed: {_spike_err}")


            # Agent error-rate check from webhook channel metrics (last 60 minutes)
            window_start = now - 3600
            total_wh = 0
            error_wh = 0
            with _metrics_lock:
                for e in metrics_store.get("webhooks", []):
                    ts = e.get("timestamp", 0)
                    if ts < window_start:
                        continue
                    total_wh += 1
                    et = str(e.get("type", "")).lower()
                    if et.endswith(".error") or "error" in et:
                        error_wh += 1
            if total_wh >= 10:
                error_rate = (error_wh / total_wh) * 100.0
                if error_rate >= 20.0:
                    rule_id = "agent_error_rate_high"
                    last_fired = _budget_alert_cooldowns.get(rule_id, 0)
                    if now - last_fired >= 1800:
                        _budget_alert_cooldowns[rule_id] = now
                        msg = f"Agent error rate high: {error_rate:.1f}% ({error_wh}/{total_wh}) in the last hour"
                        _fire_alert(
                            rule_id=rule_id,
                            alert_type="agent_error_rate",
                            message=msg,
                            channels=["banner", "telegram"],
                        )
                        _dispatch_configured_webhooks(
                            "agent_error_rate",
                            {
                                "type": "agent_error_rate",
                                "agent": "main",
                                "cost_usd": round(status.get("daily_spent", 0), 4),
                                "threshold": 20.0,
                                "timestamp": now,
                                "message": msg,
                            },
                        )

            # Security posture change check
            posture = _detect_security_metadata() or {}
            posture_hash = json.dumps(posture, sort_keys=True)
            if not _security_posture_hash:
                _security_posture_hash = posture_hash
            elif posture_hash != _security_posture_hash:
                _security_posture_hash = posture_hash
                msg = "Security posture changed (sandbox/auth/network settings updated)"
                _fire_alert(
                    rule_id="security_posture_change",
                    alert_type="security",
                    message=msg,
                    channels=["banner", "telegram"],
                )
                _dispatch_configured_webhooks(
                    "security_posture_change",
                    {
                        "type": "security_posture_change",
                        "agent": "main",
                        "cost_usd": round(status.get("daily_spent", 0), 4),
                        "threshold": 0,
                        "timestamp": now,
                        "message": msg,
                    },
                )

            # Daily threshold auto-pause/alert (absolute USD)
            cfg = _get_budget_config()
            auto_thr = float(cfg.get("auto_pause_threshold_usd", 0) or 0)
            auto_action = str(cfg.get("auto_pause_action", "pause") or "pause").lower()
            if auto_thr > 0 and status.get("daily_spent", 0) >= auto_thr:
                # Issue #1169: Pro-gate the auto-pause action. Free users
                # get the same banner, the gateway just keeps running.
                if auto_action == "pause" and not _auto_pause_allowed():
                    auto_action = "alert"
                if auto_action == "pause" and not _budget_paused:
                    _budget_paused = True
                    _budget_paused_at = now
                    _budget_paused_reason = f"Auto-pause threshold exceeded: ${status['daily_spent']:.2f} / ${auto_thr:.2f}"
                    _fire_alert(
                        rule_id="auto_pause_daily_usd",
                        alert_type="threshold",
                        message=f"AUTO-PAUSE: daily spend ${status['daily_spent']:.2f} exceeded ${auto_thr:.2f}",
                        channels=["banner", "telegram"],
                    )
                    _dispatch_configured_webhooks(
                        "daily_threshold_breached",
                        {
                            "type": "daily_threshold_breached",
                            "agent": "main",
                            "cost_usd": round(status.get("daily_spent", 0), 4),
                            "threshold": round(auto_thr, 4),
                            "timestamp": now,
                            "message": _budget_paused_reason,
                        },
                    )
                    _pause_gateway()
                elif auto_action == "alert":
                    rule_id = "auto_pause_daily_alert_only"
                    last_fired = _budget_alert_cooldowns.get(rule_id, 0)
                    if now - last_fired >= 1800:
                        _budget_alert_cooldowns[rule_id] = now
                        msg = f"Daily spend alert threshold exceeded: ${status['daily_spent']:.2f} / ${auto_thr:.2f}"
                        _fire_alert(
                            rule_id=rule_id,
                            alert_type="threshold",
                            message=msg,
                            channels=["banner", "telegram"],
                        )
                        _dispatch_configured_webhooks(
                            "daily_threshold_breached",
                            {
                                "type": "daily_threshold_breached",
                                "agent": "main",
                                "cost_usd": round(status.get("daily_spent", 0), 4),
                                "threshold": round(auto_thr, 4),
                                "timestamp": now,
                                "message": msg,
                            },
                        )

            # Custom alert rules
            rules = _get_alert_rules()
            for rule in rules:
                if not rule.get("enabled"):
                    continue
                rule_id = rule["id"]
                rtype = rule["type"]
                threshold = rule["threshold"]
                channels = json.loads(rule.get("channels", '["banner"]'))
                cooldown = rule.get("cooldown_min", 30) * 60

                last_fired = _budget_alert_cooldowns.get(rule_id, 0)
                if now - last_fired < cooldown:
                    continue

                fired = False
                msg = ""

                if rtype == "threshold":
                    if status["daily_spent"] >= threshold:
                        msg = f"Daily spending ${status['daily_spent']:.2f} exceeded threshold ${threshold:.2f}"
                        fired = True
                elif rtype == "spike":
                    # Spike: cost in last hour > threshold x average hourly rate
                    hour_ago = now - 3600
                    hour_cost = 0
                    with _metrics_lock:
                        for e in metrics_store["cost"]:
                            if e.get("timestamp", 0) >= hour_ago:
                                hour_cost += e.get("usd", 0)
                    avg_hourly = status["daily_spent"] / max(
                        1,
                        (
                            now
                            - datetime.now()
                            .replace(hour=0, minute=0, second=0, microsecond=0)
                            .timestamp()
                        )
                        / 3600,
                    )
                    if avg_hourly > 0 and hour_cost > avg_hourly * threshold:
                        msg = f"Spending spike: ${hour_cost:.2f} in last hour ({(hour_cost / avg_hourly):.1f}x average)"
                        fired = True
                elif rtype == "token_spike":
                    try:
                        vel = _compute_velocity_status()
                    except Exception:
                        vel = None
                    if vel:
                        tokens_per_min = vel.get("tokensIn2Min", 0) / 2.0
                        if tokens_per_min >= threshold:
                            sid = vel.get("triggeringSession") or ""
                            sid_hint = f" (session: {sid[:12]}...)" if sid else ""
                            msg = (
                                f"Token spike: {int(tokens_per_min):,} tokens/min "
                                f"(threshold: {int(threshold):,}/min){sid_hint}"
                            )
                            fired = True
                elif rtype == "unproductive_burn":
                    # Issue #1707 — forward-progress signal. Fires when any
                    # session burns >= ``threshold`` tokens per state delta
                    # over the last 10 min window (genuine spinning, not just
                    # busy productive burn). Pro rule.
                    try:
                        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
                        from routes.local_query import local_store_via_daemon
                        since_iso = (_dt.now(_tz.utc) - _td(minutes=10)).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        )
                        rows = local_store_via_daemon(
                            "query_forward_progress", since=since_iso,
                        ) or []
                        worst = None
                        for r in rows:
                            try:
                                if float(r.get("ratio") or 0) >= float(threshold):
                                    if worst is None or r["ratio"] > worst["ratio"]:
                                        worst = r
                            except (TypeError, ValueError):
                                continue
                        if worst:
                            sid = (worst.get("session_id") or "")[:12]
                            msg = (
                                f"Unproductive burn: session {sid} burned "
                                f"{int(worst['tokens']):,} tokens with "
                                f"{int(worst['state_deltas'])} state deltas "
                                f"(ratio: {int(worst['ratio']):,} tok/delta, "
                                f"threshold: {int(threshold):,})"
                            )
                            fired = True
                    except Exception:
                        pass

                if fired:
                    _budget_alert_cooldowns[rule_id] = now
                    try:
                        with _fleet_db_lock:
                            db = _fleet_db()
                            for ch in channels:
                                db.execute(
                                    "INSERT INTO alert_history (rule_id, type, message, channel, fired_at) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    (rule_id, rtype, msg, ch, now),
                                )
                            db.commit()
                            db.close()
                    except Exception:
                        pass
                    for ch in channels:
                        if ch == "telegram":
                            _send_telegram_alert(msg)
                        elif ch == "webhook":
                            webhook_url = rule.get("webhook_url", "")
                            if webhook_url:
                                _send_webhook_alert(
                                    webhook_url,
                                    {"type": rtype, "message": msg, "timestamp": now},
                                )

        except Exception as e:
            print(f"Warning: Budget monitor error: {e}")


def _start_budget_monitor_thread():
    """Start the background budget monitor thread."""
    t = threading.Thread(target=_budget_monitor_loop, daemon=True)
    t.start()


# ── OTLP Protobuf Helpers ──────────────────────────────────────────────


def _otel_attr_value(val):
    """Convert an OTel AnyValue to a Python value."""
    if val.HasField("string_value"):
        return val.string_value
    if val.HasField("int_value"):
        return val.int_value
    if val.HasField("double_value"):
        return val.double_value
    if val.HasField("bool_value"):
        return val.bool_value
    return str(val)


def _get_data_points(metric):
    """Extract data points from a metric regardless of type."""
    if metric.HasField("sum"):
        return metric.sum.data_points
    elif metric.HasField("gauge"):
        return metric.gauge.data_points
    elif metric.HasField("histogram"):
        return metric.histogram.data_points
    elif metric.HasField("summary"):
        return metric.summary.data_points
    return []


def _get_dp_value(dp):
    """Extract the numeric value from a data point."""
    if hasattr(dp, "as_double") and dp.as_double:
        return dp.as_double
    if hasattr(dp, "as_int") and dp.as_int:
        return dp.as_int
    if hasattr(dp, "sum") and dp.sum:
        return dp.sum
    if hasattr(dp, "count") and dp.count:
        return dp.count
    return 0


def _get_dp_attrs(dp):
    """Extract attributes from a data point."""
    attrs = {}
    for attr in dp.attributes:
        attrs[attr.key] = _otel_attr_value(attr.value)
    return attrs


def _process_otlp_metrics(pb_data, content_encoding=None, content_type=None):
    """Decode OTLP metrics protobuf/JSON and store relevant data."""
    req = _otlp_decode(
        pb_data,
        metrics_service_pb2.ExportMetricsServiceRequest(),
        content_encoding,
        content_type,
    )

    for resource_metrics in req.resource_metrics:
        resource_attrs = {}
        if resource_metrics.resource:
            for attr in resource_metrics.resource.attributes:
                resource_attrs[attr.key] = _otel_attr_value(attr.value)

        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                name = metric.name
                ts = time.time()

                if name == "openclaw.tokens":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "tokens",
                            {
                                "timestamp": ts,
                                "input": attrs.get("input_tokens", 0),
                                "output": attrs.get("output_tokens", 0),
                                "total": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": attrs.get(
                                    "provider", resource_attrs.get("provider", "")
                                ),
                            },
                        )
                elif name == "openclaw.cost.usd":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "cost",
                            {
                                "timestamp": ts,
                                "usd": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": attrs.get(
                                    "provider", resource_attrs.get("provider", "")
                                ),
                            },
                        )
                elif name == "openclaw.run.duration_ms":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "runs",
                            {
                                "timestamp": ts,
                                "duration_ms": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                            },
                        )
                elif name == "openclaw.context.tokens":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        _add_metric(
                            "tokens",
                            {
                                "timestamp": ts,
                                "input": _get_dp_value(dp),
                                "output": 0,
                                "total": _get_dp_value(dp),
                                "model": attrs.get(
                                    "model", resource_attrs.get("model", "")
                                ),
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": attrs.get(
                                    "provider", resource_attrs.get("provider", "")
                                ),
                            },
                        )
                elif name in (
                    "openclaw.message.processed",
                    "openclaw.message.queued",
                    "openclaw.message.duration_ms",
                ):
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        outcome = (
                            "processed"
                            if "processed" in name
                            else ("queued" if "queued" in name else "duration")
                        )
                        _add_metric(
                            "messages",
                            {
                                "timestamp": ts,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "outcome": outcome,
                                "duration_ms": _get_dp_value(dp)
                                if "duration" in name
                                else 0,
                            },
                        )
                elif name in (
                    "openclaw.webhook.received",
                    "openclaw.webhook.error",
                    "openclaw.webhook.duration_ms",
                ):
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        wtype = (
                            "received"
                            if "received" in name
                            else ("error" if "error" in name else "duration")
                        )
                        _add_metric(
                            "webhooks",
                            {
                                "timestamp": ts,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "type": wtype,
                            },
                        )
                # OTel GenAI metric semconv (OpenLLMetry / OTel SDK auto-instrument
                # emit these instead of the openclaw.* names). gen_ai.client.
                # token.usage is a histogram/sum keyed by gen_ai.token.type
                # (input|output); gen_ai.client.operation.duration is the
                # request latency. Map them onto the same tiles as the
                # openclaw.* path so a "bring your own agent" install lights the
                # token / runs tiles. Unknown metrics stay silently dropped.
                elif name == "gen_ai.client.token.usage":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        ttype = str(attrs.get("gen_ai.token.type", "")).lower()
                        try:
                            val = int(_get_dp_value(dp))
                        except (TypeError, ValueError):
                            continue
                        model = attrs.get("gen_ai.request.model") or attrs.get(
                            "model", resource_attrs.get("model", "")
                        )
                        provider = attrs.get("gen_ai.system") or attrs.get(
                            "gen_ai.provider.name"
                        ) or attrs.get("provider", resource_attrs.get("provider", ""))
                        _add_metric(
                            "tokens",
                            {
                                "timestamp": ts,
                                "input": val if ttype == "input" else 0,
                                "output": val if ttype == "output" else 0,
                                "total": val,
                                "model": model,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                                "provider": provider,
                            },
                        )
                elif name == "gen_ai.client.operation.duration":
                    for dp in _get_data_points(metric):
                        attrs = _get_dp_attrs(dp)
                        try:
                            # semconv unit is seconds; the runs tile stores ms.
                            dur_ms = float(_get_dp_value(dp)) * 1000.0
                        except (TypeError, ValueError):
                            continue
                        model = attrs.get("gen_ai.request.model") or attrs.get(
                            "model", resource_attrs.get("model", "")
                        )
                        _add_metric(
                            "runs",
                            {
                                "timestamp": ts,
                                "duration_ms": dur_ms,
                                "model": model,
                                "channel": attrs.get(
                                    "channel", resource_attrs.get("channel", "")
                                ),
                            },
                        )


_OTEL_SPAN_KIND_NAMES = {
    0: "UNSPECIFIED",
    1: "INTERNAL",
    2: "SERVER",
    3: "CLIENT",
    4: "PRODUCER",
    5: "CONSUMER",
}

_OTEL_STATUS_CODE_NAMES = {
    0: "UNSET",
    1: "OK",
    2: "ERROR",
}


def _hex(b):
    """OTel proto carries trace_id / span_id / parent_span_id as raw bytes.
    DuckDB stores them as hex strings (matches the OTel spec's canonical
    text form). ``b'' → ''`` so parent_span_id stays falsy for root spans."""
    if not b:
        return ""
    try:
        return b.hex() if isinstance(b, (bytes, bytearray)) else str(b)
    except Exception:
        return ""


def _otel_to_row(span, resource_attrs):
    """Translate one OTel proto Span (plus its resource attributes) to the
    dict shape :func:`clawscope.local_store.LocalStore.ingest_span` expects.

    Issue #1007 / epic #1006. Maps common OTel attribute conventions onto
    typed columns so the dashboard's usage / trace-tree views don't have
    to JSON-extract on every read:

      * ``gen_ai.request.model`` / ``llm.model`` / ``model`` → ``model``
      * ``gen_ai.usage.input_tokens`` / ``llm.usage.prompt_tokens`` →
        ``tokens_input``
      * ``gen_ai.usage.output_tokens`` / ``llm.usage.completion_tokens`` →
        ``tokens_output``
      * ``gen_ai.usage.total_tokens`` → ``token_count``
      * ``gen_ai.usage.cost_usd`` / ``llm.usage.cost`` → ``cost_usd``; when the
        exporter ships no cost (the OTel GenAI norm — cost is not a standard
        span attribute, so MLflow's OpenClaw plugin et al. emit token-only
        spans), it is derived from tokens × model pricing, cache-aware, with
        the provider resolved from ``gen_ai.provider.name`` / ``gen_ai.system``
        or inferred from the model — same as the #2049 event path.
      * ``gen_ai.tool.name`` / ``tool.name`` / ``code.function`` → ``tool_name``
      * ``gen_ai.conversation.id`` / ``session.id`` / ``openclaw.session_id`` →
        ``session_id``
      * ``gen_ai.agent.id`` / ``agent.id`` / ``openclaw.agent_id`` (also from
        resource) → ``agent_id``
      * ``agent.type`` (also from resource) → ``agent_type``
      * ``gen_ai.input.messages`` / ``gen_ai.output.messages`` (current semconv)
        and the legacy ``gen_ai.prompt`` / ``gen_ai.completion`` → ``input`` /
        ``output``
      * Resource ``service.name`` → ``service_name``

    Targets the OpenTelemetry GenAI semantic conventions (v1.37) so spans from
    any conforming emitter — including MLflow's ``@mlflow/mlflow-openclaw``
    tracer — light up ClawScope's trace tree and cost views without a bespoke
    per-SDK translator.

    Everything not projected lands in the ``attributes`` JSON blob so the
    span-detail panel can render any custom attributes the SDK exporter
    set (e.g. ``gen_ai.operation.name``, ``gen_ai.agent.name``). Span events /
    links are passed through as JSON arrays.
    """
    attrs = {}
    for attr in span.attributes:
        attrs[attr.key] = _otel_attr_value(attr.value)

    # Time columns. OTel proto carries unix-nano; we store unix-seconds in
    # ``start_ts`` / ``end_ts`` (DOUBLE) so chart libs can format them
    # without converting twice.
    start_ts = (span.start_time_unix_nano or 0) / 1e9
    end_ts = (span.end_time_unix_nano or 0) / 1e9 or start_ts
    duration_ns = max(0, (span.end_time_unix_nano or 0) - (span.start_time_unix_nano or 0))
    duration_ms = duration_ns / 1_000_000.0

    # Status + kind.
    kind_id = getattr(span, "kind", 0) or 0
    kind_name = _OTEL_SPAN_KIND_NAMES.get(kind_id, str(kind_id))
    status_code_id = 0
    status_message = ""
    if span.HasField("status"):
        status_code_id = span.status.code
        status_message = span.status.message or ""
    status_code_name = _OTEL_STATUS_CODE_NAMES.get(status_code_id, str(status_code_id))

    # Attribute → typed-column projection. ``attrs`` first (per-span) so it
    # wins over ``resource_attrs`` (resource-level fallback) — same
    # precedence the OTel spec uses.
    def _pick(*keys):
        for k in keys:
            v = attrs.get(k)
            if v not in (None, ""):
                return v
            v = resource_attrs.get(k)
            if v not in (None, ""):
                return v
        return None

    def _pick_int(*keys):
        v = _pick(*keys)
        if v is None:
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    def _pick_float(*keys):
        v = _pick(*keys)
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    model = _pick("gen_ai.request.model", "gen_ai.response.model", "llm.model", "model")
    tokens_input = _pick_int("gen_ai.usage.input_tokens", "llm.usage.prompt_tokens", "input_tokens")
    tokens_output = _pick_int("gen_ai.usage.output_tokens", "llm.usage.completion_tokens", "output_tokens")
    token_count = _pick_int("gen_ai.usage.total_tokens", "llm.usage.total_tokens", "total_tokens")
    if token_count is None and (tokens_input or tokens_output):
        token_count = (tokens_input or 0) + (tokens_output or 0)
    # Prompt-cache tokens (OTel GenAI semconv + Anthropic convention). Not
    # stored as typed columns — they ride the attributes blob — but read here
    # so the derived cost below is cache-aware (matches the #2049 event path).
    cache_read = _pick_int("gen_ai.usage.cache_read_input_tokens", "cache_read_input_tokens") or 0
    cache_write = _pick_int("gen_ai.usage.cache_creation_input_tokens", "cache_creation_input_tokens") or 0
    # Provider: OTel GenAI semconv renamed gen_ai.system -> gen_ai.provider.name.
    provider = _pick("gen_ai.provider.name", "gen_ai.system", "llm.provider", "provider") or ""
    cost_usd = _pick_float("gen_ai.usage.cost_usd", "llm.usage.cost", "cost_usd")
    # Cost is NOT an OTel-standard span attribute, so GenAI emitters (MLflow's
    # OpenClaw plugin, raw OpenAI/Anthropic auto-trace, …) ship token-only spans
    # that would read as $0 in our usage/cost views. Derive it the same way the
    # event ingest does (#2049): tokens x model pricing, cache-aware, provider
    # resolved from the model when the span omits it. Only fill when the exporter
    # supplied no cost at all, so an explicit cost (even 0 for a local model) wins.
    if cost_usd is None and model and (tokens_input or tokens_output or cache_read or cache_write):
        try:
            from clawscope.providers_pricing import estimate_event_cost_usd
            derived = estimate_event_cost_usd(
                model,
                input_tokens=tokens_input or 0,
                output_tokens=tokens_output or 0,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                provider=provider,
            )
            if derived:
                cost_usd = derived
        except Exception:
            pass
    # tool.name: OTel GenAI semconv uses gen_ai.tool.name on execute_tool spans.
    tool_name = _pick("gen_ai.tool.name", "tool.name", "code.function")
    # session/conversation: semconv uses gen_ai.conversation.id.
    session_id = _pick("gen_ai.conversation.id", "session.id", "openclaw.session_id", "session_id")
    agent_id = _pick("gen_ai.agent.id", "agent.id", "openclaw.agent_id", "agent_id") or "main"
    service_name = resource_attrs.get("service.name") or attrs.get("service.name")
    # Runtime identity. An explicit agent.type wins (OpenClaw / clawscope-pro
    # adapters set it); otherwise derive it from the OTLP resource service.name
    # so OpenLLMetry-instrumented foreign apps appear as their OWN agent_type
    # ("my-langchain-app" -> "my_langchain_app") instead of mis-bucketing under
    # "openclaw". Absent service.name -> "custom". OpenClaw/clawscope-known
    # service names stay "openclaw" so existing OpenClaw OTLP flows are intact.
    agent_type = _pick("agent.type", "openclaw.agent_type", "agent_type")
    if not agent_type:
        derived = _otlp_service_name_to_agent_type(service_name)
        agent_type = derived or "openclaw"
    node_id = _pick("node.id", "openclaw.node_id", "host.name")

    # Span events: array of {time_unix_nano, name, attributes}.
    events = []
    for ev in span.events:
        ev_attrs = {}
        for a in ev.attributes:
            ev_attrs[a.key] = _otel_attr_value(a.value)
        events.append({
            "time_unix_nano": ev.time_unix_nano,
            "name": ev.name,
            "attributes": ev_attrs,
        })

    # Span links: array of {trace_id, span_id, attributes}.
    links = []
    for ln in span.links:
        ln_attrs = {}
        for a in ln.attributes:
            ln_attrs[a.key] = _otel_attr_value(a.value)
        links.append({
            "trace_id": _hex(ln.trace_id),
            "span_id": _hex(ln.span_id),
            "attributes": ln_attrs,
        })

    # input / output messages. The current semconv ships a single
    # ``gen_ai.input.messages`` / ``gen_ai.output.messages`` value, but
    # OpenLLMetry / traceloop-sdk emit INDEXED attributes instead:
    #   gen_ai.prompt.0.role, gen_ai.prompt.0.content, gen_ai.prompt.1.role, ...
    #   gen_ai.completion.0.role, gen_ai.completion.0.content, plus tool-call
    #   variants (gen_ai.completion.0.tool_calls.0.name / .arguments).
    # When the flat keys are absent we assemble an ordered messages list from
    # the indexed attrs so the same downstream column gets a structured value
    # (JSON-serialized by _to_blob, the same shape the flat path stores).
    _MSG_CAP = 200_000  # defensive total-size cap (matches the brain-blob house style)

    def _assemble_indexed(prefix):
        """Collect gen_ai.<prefix>.<i>.<field> into an ordered [{role, content,
        ...}] list. Returns None when no indexed attrs exist (caller falls back
        to the flat keys). Bounded by _MSG_CAP total chars so a pathological
        span can't blow the row up."""
        by_index = {}
        plen = len(prefix) + 1  # "gen_ai.prompt."
        for k, v in attrs.items():
            if not k.startswith(prefix + "."):
                continue
            rest = k[plen:]
            dot = rest.find(".")
            if dot <= 0:
                continue
            idx_str, field = rest[:dot], rest[dot + 1:]
            try:
                idx = int(idx_str)
            except ValueError:
                continue
            by_index.setdefault(idx, {})[field] = v
        if not by_index:
            return None
        out_msgs = []
        total = 0
        for idx in sorted(by_index.keys()):
            fields = by_index[idx]
            msg = {}
            role = fields.get("role")
            if role is not None:
                msg["role"] = role
            content = fields.get("content")
            if content is not None:
                msg["content"] = content
            # Tool-call variants (gen_ai.completion.0.tool_calls.0.name etc.)
            # and any other indexed sub-fields ride along verbatim so nothing
            # is silently dropped.
            for fk, fv in fields.items():
                if fk in ("role", "content"):
                    continue
                msg[fk] = fv
            if not msg:
                continue
            out_msgs.append(msg)
            try:
                total += len(str(content or "")) + len(str(role or ""))
            except Exception:
                pass
            if total >= _MSG_CAP:
                break
        return out_msgs or None

    input_val = (attrs.get("gen_ai.input.messages") or attrs.get("gen_ai.prompt")
                 or attrs.get("llm.prompts") or attrs.get("input"))
    if input_val is None:
        input_val = _assemble_indexed("gen_ai.prompt")
    output_val = (attrs.get("gen_ai.output.messages") or attrs.get("gen_ai.completion")
                  or attrs.get("llm.completions") or attrs.get("output"))
    if output_val is None:
        output_val = _assemble_indexed("gen_ai.completion")

    return {
        "span_id": _hex(span.span_id),
        "trace_id": _hex(span.trace_id),
        "parent_span_id": _hex(span.parent_span_id) or None,
        "agent_type": agent_type,
        "agent_id": agent_id,
        "node_id": node_id,
        "session_id": session_id,
        "service_name": service_name,
        "name": span.name,
        "kind": kind_name,
        "status_code": status_code_name,
        "status_message": status_message,
        "status": status_code_name,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "duration_ms": duration_ms,
        "duration_ns": duration_ns,
        "model": model,
        "tool_name": tool_name,
        "cost_usd": cost_usd,
        "token_count": token_count,
        "tokens_input": tokens_input,
        "tokens_output": tokens_output,
        "input": input_val,
        "output": output_val,
        "attributes": attrs,
        "events": events,
        "links": links,
    }


def _process_otlp_traces(pb_data, content_encoding=None, content_type=None):
    """Decode OTLP traces protobuf and extract relevant span data.

    Two-path design (issue #1007): we still feed the in-memory metrics
    cache (the live dashboard's hot path — sub-second tiles for tokens /
    runs / messages) AND persist every span to DuckDB via
    ``local_store.put_span`` so the trace tree / span detail views can
    query historical traces. The DuckDB write is best-effort wrapped in
    try/except — a write failure must NOT break the metrics cache path.
    """
    req = _otlp_decode(
        pb_data,
        trace_service_pb2.ExportTraceServiceRequest(),
        content_encoding,
        content_type,
    )

    # Resolve the local store lazily so unit tests that monkeypatch the
    # singleton in advance (or run without DuckDB) don't pay the import
    # cost upfront.
    _store = None
    try:
        from clawscope import local_store as _ls
        _store = _ls.get_store()
    except Exception:
        _store = None

    for resource_spans in req.resource_spans:
        resource_attrs = {}
        if resource_spans.resource:
            for attr in resource_spans.resource.attributes:
                resource_attrs[attr.key] = _otel_attr_value(attr.value)

        for scope_spans in resource_spans.scope_spans:
            for span in scope_spans.spans:
                attrs = {}
                for attr in span.attributes:
                    attrs[attr.key] = _otel_attr_value(attr.value)

                ts = time.time()
                duration_ns = span.end_time_unix_nano - span.start_time_unix_nano
                duration_ms = duration_ns / 1_000_000

                span_name = span.name.lower()
                # Count a "run" for OpenClaw-shaped span names AND for GenAI LLM
                # spans: OpenLLMetry / traceloop-sdk name them ``openai.chat`` /
                # ``anthropic.chat`` / ``<vendor>.completion`` and tag the
                # operation on ``gen_ai.operation.name`` (chat / text_completion
                # / generate_content). Without this a "bring your own agent"
                # install records spans but the live Runs tile stays at zero.
                _genai_op = (attrs.get("gen_ai.operation.name") or "").lower()
                _is_genai_run = (
                    _genai_op in ("chat", "text_completion", "generate_content")
                    or span_name.endswith(".chat")
                    or span_name.endswith(".completion")
                    or span_name in ("openai.chat", "anthropic.chat")
                )
                if "run" in span_name or "completion" in span_name or _is_genai_run:
                    _add_metric(
                        "runs",
                        {
                            "timestamp": ts,
                            "duration_ms": duration_ms,
                            "model": attrs.get(
                                "model", resource_attrs.get("model", "")
                            ),
                            "channel": attrs.get(
                                "channel", resource_attrs.get("channel", "")
                            ),
                        },
                    )
                elif "message" in span_name:
                    _add_metric(
                        "messages",
                        {
                            "timestamp": ts,
                            "channel": attrs.get(
                                "channel", resource_attrs.get("channel", "")
                            ),
                            "outcome": "processed",
                            "duration_ms": duration_ms,
                        },
                    )

                # Generic cost/token mapping from span ATTRIBUTES. Codex (and
                # OTel-instrumented agents) emit cost/token telemetry on spans
                # like ``codex.api_request`` — without this they persist to the
                # spans table but never light the cost/usage tiles. OpenClaw cost
                # arrives via the /v1/metrics path (openclaw.cost.usd), not span
                # attrs, so this doesn't double-count. Same shape as /v1/logs
                # (#2591).
                _sc = (attrs.get("cost_usd") or attrs.get("cost.usd")
                       or attrs.get("cost") or attrs.get("gen_ai.usage.cost_usd"))
                if _sc is not None:
                    try:
                        _add_metric("cost", {
                            "timestamp": ts, "usd": float(_sc),
                            "model": attrs.get("model", resource_attrs.get("model", "")),
                            "channel": attrs.get("channel", resource_attrs.get("channel", "")),
                            "provider": attrs.get("provider", resource_attrs.get("provider", "")),
                        })
                    except (TypeError, ValueError):
                        pass
                _si = (attrs.get("gen_ai.usage.input_tokens")
                       or attrs.get("input_tokens") or attrs.get("tokens.input")
                       or attrs.get("prompt_tokens"))
                _so = (attrs.get("gen_ai.usage.output_tokens")
                       or attrs.get("output_tokens") or attrs.get("tokens.output")
                       or attrs.get("completion_tokens"))
                if _si is not None or _so is not None:
                    try:
                        _i, _o = int(_si or 0), int(_so or 0)
                        _add_metric("tokens", {
                            "timestamp": ts, "input": _i, "output": _o, "total": _i + _o,
                            "model": attrs.get("model", resource_attrs.get("model", "")),
                            "channel": attrs.get("channel", resource_attrs.get("channel", "")),
                            "provider": attrs.get("provider", resource_attrs.get("provider", "")),
                        })
                    except (TypeError, ValueError):
                        pass

                # DuckDB write-through. Failures here are logged but do not
                # break the metrics cache path above (which is what the
                # live tiles read from). Idempotent on span_id — OTLP
                # retries land as INSERT OR REPLACE without duping.
                if _store is not None:
                    try:
                        # Keyword arg is REQUIRED: in the dashboard process
                        # get_store() returns a _ProxyStore that forwards to the
                        # daemon writer, and the proxy only forwards **kwargs
                        # (positional args are dropped). With a positional span
                        # the write silently no-ops and OTLP spans never persist
                        # whenever the daemon owns the writer lock (i.e. every
                        # real install). put_span is allowlisted in
                        # routes/local_query._DAEMON_METHODS so the daemon
                        # executes the real write.
                        _store.put_span(span=_otel_to_row(span, resource_attrs))
                    except Exception as e:
                        try:
                            import logging as _lg
                            _lg.getLogger("clawscope.dashboard").warning(
                                "local_store.put_span failed: %s", e
                            )
                        except Exception:
                            pass


def _process_otlp_logs(pb_data, content_encoding=None, content_type=None):
    """Decode OTLP logs protobuf and ingest agent EVENT records (#2596).

    Claude Code (and other runtimes) export their per-turn event stream as OTel
    *logs* — ``event_name`` like ``claude_code.api_request`` / ``tool_decision``
    with cost/token/model attributes — not just metrics/traces, so an OTel-
    configured install gives signal we previously dropped. We map any log record
    carrying cost or token attributes into the same metrics cache categories as
    /v1/metrics (cost / tokens / runs), so the cost + usage tiles light up.
    Best-effort: a bad record never breaks the batch.
    """
    req = _otlp_decode(
        pb_data,
        logs_service_pb2.ExportLogsServiceRequest(),
        content_encoding,
        content_type,
    )

    def _f(attrs, *keys):
        for k in keys:
            if k in attrs and attrs[k] not in (None, ""):
                return attrs[k]
        return None

    for resource_logs in req.resource_logs:
        resource_attrs = {}
        if resource_logs.resource:
            for attr in resource_logs.resource.attributes:
                resource_attrs[attr.key] = _otel_attr_value(attr.value)

        for scope_logs in resource_logs.scope_logs:
            for rec in scope_logs.log_records:
                attrs = {}
                for attr in rec.attributes:
                    attrs[attr.key] = _otel_attr_value(attr.value)
                ts = time.time()
                model = _f(attrs, "model") or resource_attrs.get("model", "")
                channel = _f(attrs, "channel") or resource_attrs.get("channel", "")
                provider = _f(attrs, "provider") or resource_attrs.get("provider", "")

                cost = _f(attrs, "cost_usd", "cost.usd", "cost")
                if cost is not None:
                    try:
                        _add_metric("cost", {
                            "timestamp": ts, "usd": float(cost),
                            "model": model, "channel": channel, "provider": provider,
                        })
                    except (TypeError, ValueError):
                        pass

                itok = _f(attrs, "input_tokens", "tokens.input", "prompt_tokens")
                otok = _f(attrs, "output_tokens", "tokens.output", "completion_tokens")
                if itok is not None or otok is not None:
                    try:
                        i, o = int(itok or 0), int(otok or 0)
                        _add_metric("tokens", {
                            "timestamp": ts, "input": i, "output": o, "total": i + o,
                            "model": model, "channel": channel, "provider": provider,
                        })
                    except (TypeError, ValueError):
                        pass

                dur = _f(attrs, "duration_ms", "duration.ms")
                ev = (getattr(rec, "event_name", "") or "").lower()
                if dur is not None and any(k in ev for k in ("request", "run", "completion")):
                    try:
                        _add_metric("runs", {
                            "timestamp": ts, "duration_ms": float(dur),
                            "model": model, "channel": channel,
                        })
                    except (TypeError, ValueError):
                        pass


def _get_otel_usage_data():
    """Aggregate OTLP metrics into usage data for the Usage tab."""
    today = datetime.now()
    today_start = today.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    week_start = (
        (today - timedelta(days=today.weekday()))
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    month_start = today.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    ).timestamp()

    daily_tokens = {}
    daily_cost = {}
    model_usage = {}

    with _metrics_lock:
        for entry in metrics_store["tokens"]:
            ts = entry.get("timestamp", 0)
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            total = entry.get("total", 0)
            daily_tokens[day] = daily_tokens.get(day, 0) + total
            model = entry.get("model", "unknown") or "unknown"
            model_usage[model] = model_usage.get(model, 0) + total

        for entry in metrics_store["cost"]:
            ts = entry.get("timestamp", 0)
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            daily_cost[day] = daily_cost.get(day, 0) + entry.get("usd", 0)

    days = []
    for i in range(13, -1, -1):
        d = today - timedelta(days=i)
        ds = d.strftime("%Y-%m-%d")
        days.append(
            {
                "date": ds,
                "tokens": daily_tokens.get(ds, 0),
                "cost": daily_cost.get(ds, 0),
            }
        )

    today_str = today.strftime("%Y-%m-%d")
    today_tok = daily_tokens.get(today_str, 0)
    week_tok = sum(v for k, v in daily_tokens.items() if _safe_date_ts(k) >= week_start)
    month_tok = sum(
        v for k, v in daily_tokens.items() if _safe_date_ts(k) >= month_start
    )
    today_cost_val = daily_cost.get(today_str, 0)
    week_cost_val = sum(
        v for k, v in daily_cost.items() if _safe_date_ts(k) >= week_start
    )
    month_cost_val = sum(
        v for k, v in daily_cost.items() if _safe_date_ts(k) >= month_start
    )

    run_durations = []
    with _metrics_lock:
        for entry in metrics_store["runs"]:
            run_durations.append(entry.get("duration_ms", 0))
    avg_run_ms = sum(run_durations) / len(run_durations) if run_durations else 0

    msg_count = len(metrics_store["messages"])

    # Enhanced cost tracking for OTLP data
    trend_data = _analyze_usage_trends(daily_tokens)
    model_billing, billing_summary = _build_model_billing(model_usage)
    warnings = _generate_cost_warnings(
        today_cost_val,
        week_cost_val,
        month_cost_val,
        trend_data,
        month_tok,
        billing_summary,
    )

    return {
        "source": "otlp",
        "days": days,
        "today": today_tok,
        "week": week_tok,
        "month": month_tok,
        "todayCost": round(today_cost_val, 4),
        "weekCost": round(week_cost_val, 4),
        "monthCost": round(month_cost_val, 4),
        "avgRunMs": round(avg_run_ms, 1),
        "messageCount": msg_count,
        "modelBreakdown": [
            {"model": k, "tokens": v}
            for k, v in sorted(model_usage.items(), key=lambda x: -x[1])
        ],
        "modelBilling": model_billing,
        "billingSummary": billing_summary,
        "trend": trend_data,
        "warnings": warnings,
    }


def _safe_date_ts(date_str):
    """Parse a YYYY-MM-DD date string to a timestamp, returning 0 on failure."""
    if not date_str or not isinstance(date_str, str):
        return 0
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").timestamp()
    except ValueError:
        # Invalid date format - expected but handled gracefully
        return 0
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error parsing date '{date_str}': {e}")
        return 0


def validate_configuration():
    """Validate the detected configuration and provide helpful feedback for new users."""
    warnings = []
    tips = []
    
    # Check if workspace looks like a real OpenClaw setup
    workspace_files = ['SOUL.md', 'AGENTS.md', 'MEMORY.md', 'memory']
    found_files = []
    for f in workspace_files:
        path = os.path.join(WORKSPACE, f)
        if os.path.exists(path):
            found_files.append(f)
    
    if not found_files:
        warnings.append(f"[warn]  No OpenClaw workspace files found in {WORKSPACE}")
        tips.append("[tip] Create SOUL.md, AGENTS.md, or MEMORY.md to set up your agent workspace")
    
    # Check if log directory exists and has recent logs
    if not os.path.exists(LOG_DIR):
        warnings.append(f"[warn]  Log directory doesn't exist: {LOG_DIR}")
        tips.append("[tip] Make sure OpenClaw/Moltbot is running to generate logs")
    else:
        # Check for recent log files
        log_pattern = os.path.join(LOG_DIR, "*claw*.log")
        recent_logs = [f for f in glob.glob(log_pattern) 
                      if os.path.getmtime(f) > time.time() - 86400]  # Last 24h
        if not recent_logs:
            warnings.append(f"[warn]  No recent log files found in {LOG_DIR}")
            tips.append("[tip] Start your OpenClaw agent to see real-time data")
    
    # Check if sessions directory exists
    if not SESSIONS_DIR or not os.path.exists(SESSIONS_DIR):
        warnings.append(f"[warn]  Sessions directory not found: {SESSIONS_DIR}")
        tips.append("[tip] Sessions will appear when your agent starts conversations")
    
    # Check if OpenClaw binary is available
    try:
        subprocess.run(['openclaw', '--version'], capture_output=True, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, subprocess.SubprocessError):
        warnings.append("[warn]  OpenClaw binary not found in PATH")
        tips.append("[tip] Install OpenClaw: https://github.com/openclaw/openclaw")
    
    return warnings, tips


def _auto_detect_data_dir():
    """Auto-detect OpenClaw data directory, including Docker volume mounts."""
    # Standard locations
    candidates = [
        os.path.expanduser('~/.openclaw'),
        os.path.expanduser('~/.clawdbot'),
    ]
    # Docker volume mounts (Hostinger pattern: /docker/*/data/.openclaw)
    try:
        import glob as _glob
        for pattern in ['/docker/*/data/.openclaw', '/docker/*/.openclaw',
                        '/var/lib/docker/volumes/*/_data/.openclaw']:
            candidates.extend(_glob.glob(pattern))
    except Exception:
        pass
    # Check Docker inspect for mount points
    try:
        import subprocess as _sp
        container_ids = _sp.check_output(
            ['docker', 'ps', '-q', '--filter', 'ancestor=*openclaw*'],
            timeout=3, stderr=_sp.DEVNULL
        ).decode().strip().split()
        if not container_ids:
            # Try all containers
            container_ids = _sp.check_output(
                ['docker', 'ps', '-q'], timeout=3, stderr=_sp.DEVNULL
            ).decode().strip().split()
        for cid in container_ids[:3]:
            try:
                mounts = _sp.check_output(
                    ['docker', 'inspect', cid, '--format',
                     '{{range .Mounts}}{{.Source}}:{{.Destination}} {{end}}'],
                    timeout=3, stderr=_sp.DEVNULL
                ).decode().strip().split()
                for mount in mounts:
                    parts = mount.split(':')
                    if len(parts) >= 1:
                        src = parts[0]
                        oc_path = os.path.join(src, '.openclaw')
                        if os.path.isdir(oc_path) and oc_path not in candidates:
                            candidates.insert(0, oc_path)
                        # Also check if the mount itself is the .openclaw dir
                        if src.endswith('.openclaw') and os.path.isdir(src):
                            candidates.insert(0, src)
            except Exception:
                pass
    except Exception:
        pass
    for c in candidates:
        if c and os.path.isdir(c) and (
            os.path.isdir(os.path.join(c, 'agents')) or
            os.path.isdir(os.path.join(c, 'workspace')) or
            os.path.exists(os.path.join(c, 'cron', 'jobs.json'))
        ):
            return c
    return None

def detect_config(args=None):
    """Auto-detect OpenClaw/Moltbot paths, with CLI and env overrides."""
    global WORKSPACE, MEMORY_DIR, LOG_DIR, SESSIONS_DIR, USER_NAME

    # 0a. --openclaw-dir: set OpenClaw config directory (Issue #322 - Docker config bleed)
    if args and getattr(args, 'openclaw_dir', None):
        os.environ['CLAWSCOPE_OPENCLAW_DIR'] = os.path.expanduser(args.openclaw_dir)

    # 0. --data-dir: set defaults from OpenClaw data directory (e.g. /path/.openclaw)
    data_dir = None
    if args and getattr(args, 'data_dir', None):
        data_dir = os.path.expanduser(args.data_dir)
    elif os.environ.get("OPENCLAW_DATA_DIR"):
        data_dir = os.path.expanduser(os.environ["OPENCLAW_DATA_DIR"])
    else:
        # Auto-detect: check common locations including Docker volumes
        data_dir = _auto_detect_data_dir()
    
    if data_dir and os.path.isdir(data_dir):
        # Auto-set workspace, sessions, crons from data dir
        ws = os.path.join(data_dir, 'workspace')
        if os.path.isdir(ws) and not (args and args.workspace):
            if not args:
                import argparse; args = argparse.Namespace()
            args.workspace = ws
        sess = os.path.join(data_dir, 'agents', 'main', 'sessions')
        if os.path.isdir(sess) and not (args and getattr(args, 'sessions_dir', None)):
            args.sessions_dir = sess

    # 1. Workspace - where agent files live (SOUL.md, MEMORY.md, memory/, etc.)
    if args and args.workspace:
        WORKSPACE = os.path.expanduser(args.workspace)
    elif os.environ.get("OPENCLAW_HOME"):
        WORKSPACE = os.path.expanduser(os.environ["OPENCLAW_HOME"])
    elif os.environ.get("OPENCLAW_WORKSPACE"):
        WORKSPACE = os.path.expanduser(os.environ["OPENCLAW_WORKSPACE"])
    else:
        # Auto-detect: check common locations
        candidates = [
            _detect_workspace_from_config(),
            os.path.expanduser("~/.openclaw/workspace"),
            os.path.expanduser("~/.clawdbot/workspace"),
            os.path.expanduser("~/clawd"),
            os.path.expanduser("~/openclaw"),
            os.getcwd(),
        ]
        for c in candidates:
            if c and os.path.isdir(c) and (
                os.path.exists(os.path.join(c, "SOUL.md")) or
                os.path.exists(os.path.join(c, "AGENTS.md")) or
                os.path.exists(os.path.join(c, "MEMORY.md")) or
                os.path.isdir(os.path.join(c, "memory"))
            ):
                WORKSPACE = c
                break
        if not WORKSPACE:
            WORKSPACE = os.getcwd()

    MEMORY_DIR = os.path.join(WORKSPACE, "memory")

    # 2. Log directory
    if args and args.log_dir:
        LOG_DIR = os.path.expanduser(args.log_dir)
    elif os.environ.get("OPENCLAW_LOG_DIR"):
        LOG_DIR = os.path.expanduser(os.environ["OPENCLAW_LOG_DIR"])
    else:
        candidates = _get_log_dirs() + [os.path.expanduser("~/.clawdbot/logs")]
        LOG_DIR = next((d for d in candidates if os.path.isdir(d)), _get_log_dirs()[0])

    # 3. Sessions directory (transcript .jsonl files)
    if args and getattr(args, 'sessions_dir', None):
        SESSIONS_DIR = os.path.expanduser(args.sessions_dir)
    elif os.environ.get("OPENCLAW_SESSIONS_DIR"):
        SESSIONS_DIR = os.path.expanduser(os.environ["OPENCLAW_SESSIONS_DIR"])
    else:
        candidates = [
            os.path.expanduser('~/.openclaw/agents/main/sessions'),
            os.path.expanduser('~/.clawdbot/agents/main/sessions'),
            os.path.join(WORKSPACE, 'sessions') if WORKSPACE else None,
            os.path.expanduser('~/.openclaw/sessions'),
            os.path.expanduser('~/.clawdbot/sessions'),
        ]
        # Also scan agents dirs
        for agents_base in [os.path.expanduser('~/.openclaw/agents'), os.path.expanduser('~/.clawdbot/agents')]:
            if os.path.isdir(agents_base):
                for agent in os.listdir(agents_base):
                    p = os.path.join(agents_base, agent, 'sessions')
                    if p not in candidates:
                        candidates.append(p)
        SESSIONS_DIR = next((d for d in candidates if d and os.path.isdir(d)), candidates[0] if candidates else None)

    # 4. User name (shown in Flow visualization)
    if args and args.name:
        USER_NAME = args.name
    elif os.environ.get("OPENCLAW_USER"):
        USER_NAME = os.environ["OPENCLAW_USER"]
    else:
        USER_NAME = "You"

    # ── Register blueprints (local-only) ───────────────────────────────────
    app.register_blueprint(bp_alerts)
    app.register_blueprint(bp_autonomy)
    app.register_blueprint(bp_auth)
    app.register_blueprint(bp_brain)
    app.register_blueprint(bp_budget)
    app.register_blueprint(bp_channels)
    app.register_blueprint(bp_components)
    app.register_blueprint(bp_config)
    app.register_blueprint(bp_crons)
    app.register_blueprint(bp_gateway)
    app.register_blueprint(bp_harness)
    app.register_blueprint(bp_health)
    app.register_blueprint(bp_logs)
    app.register_blueprint(bp_memory)
    app.register_blueprint(bp_otel)
    app.register_blueprint(bp_otlp_traces)
    app.register_blueprint(bp_overview)
    app.register_blueprint(bp_security)
    app.register_blueprint(bp_sessions)
    app.register_blueprint(bp_sla)
    app.register_blueprint(bp_tracing)
    app.register_blueprint(bp_usage)
    app.register_blueprint(bp_version)
    app.register_blueprint(bp_version_impact)
    app.register_blueprint(bp_skills)
    app.register_blueprint(bp_heartbeat)
    app.register_blueprint(bp_selfconfig)
    app.register_blueprint(bp_agents)
    app.register_blueprint(bp_inventory)
    app.register_blueprint(bp_reasoning)
    app.register_blueprint(bp_plugins)
    app.register_blueprint(bp_local_query)
    app.register_blueprint(bp_dives)
    app.register_blueprint(bp_scheduler)
    app.register_blueprint(bp_policy)
    app.register_blueprint(bp_turn_anatomy)
    app.register_blueprint(bp_tool_catalog)
    app.register_blueprint(bp_context_economics)
    app.register_blueprint(bp_device)
    app.register_blueprint(bp_openapi)
    app.register_blueprint(bp_workspaces)
    app.register_blueprint(bp_bootstrap)
    app.register_blueprint(bp_insights)
    app.register_blueprint(bp_review)
    app.register_blueprint(bp_evals)
    app.register_blueprint(bp_hitl)

    # Register the single supported runtime adapter (OpenClaw only).
    from clawscope.adapters import registry as _adapter_registry
    from clawscope.adapters.openclaw import OpenClawAdapter
    _adapter_registry.register(OpenClawAdapter())

    # vivekchand/clawscope#748 — Initial-sync progress for the dashboard
    # banner. The sync daemon writes ~/.clawscope/sync_progress.json after
    # each phase; we just stream it through. Local-only, no auth.
    @app.route("/api/sync-progress", endpoint="sync_progress")
    def _sync_progress():
        from flask import jsonify as _jsonify
        progress_path = os.path.expanduser("~/.clawscope/sync_progress.json")
        if not os.path.isfile(progress_path):
            return _jsonify({"error": "no sync progress yet"}), 404
        try:
            with open(progress_path) as _f:
                return _jsonify(json.load(_f))
        except Exception as _e:
            return _jsonify({"error": f"unreadable: {_e}"}), 500

    # ────────────────────────────────────────────────────────────────────────



def _detect_workspace_from_config():
    """Try to read workspace from Moltbot/OpenClaw agent config."""
    config_paths = [
        os.path.expanduser("~/.clawdbot/agents/main/config.json"),
        os.path.expanduser("~/.clawdbot/config.json"),
    ]
    for cp in config_paths:
        try:
            with open(cp) as f:
                data = json.load(f)
                ws = data.get("workspace") or data.get("workspaceDir")
                if ws:
                    return os.path.expanduser(ws)
        except (FileNotFoundError, json.JSONDecodeError, KeyError):
            pass
    return None


def _detect_gateway_port():
    """Detect the OpenClaw gateway port from config files or environment."""
    # Check environment variable first
    env_port = os.environ.get('OPENCLAW_GATEWAY_PORT', '').strip()
    if env_port:
        try:
            return int(env_port)
        except ValueError:
            pass
    # Try reading from gateway config
    # Try JSON configs first (openclaw.json / moltbot.json / clawdbot.json)
    _oc_dir = _get_openclaw_dir()
    json_paths = [
        os.path.join(_oc_dir, 'openclaw.json'),
        os.path.join(_oc_dir, 'moltbot.json'),
        os.path.join(_oc_dir, 'clawdbot.json'),
        os.path.expanduser('~/.clawdbot/clawdbot.json'),
    ]
    for jp in json_paths:
        try:
            import json as _json
            with open(jp) as f:
                cfg = _json.load(f)
            gw = cfg.get('gateway', {})
            if isinstance(gw, dict) and 'port' in gw:
                return int(gw['port'])
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            pass
    # Try YAML configs
    yaml_paths = [
        os.path.expanduser('~/.openclaw/gateway.yaml'),
        os.path.expanduser('~/.openclaw/gateway.yml'),
        os.path.expanduser('~/.clawdbot/gateway.yaml'),
        os.path.expanduser('~/.clawdbot/gateway.yml'),
    ]
    for cp in yaml_paths:
        try:
            with open(cp) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith('port:'):
                        port_val = line.split(':', 1)[1].strip()
                        return int(port_val)
        except (FileNotFoundError, ValueError, IndexError):
            pass
    return 18789  # Default OpenClaw gateway port


def _detect_gateway_token():
    """Detect the OpenClaw gateway auth token from env, config files, or running process."""
    # 1. Environment variable (most reliable - matches running gateway)
    env_token = os.environ.get('OPENCLAW_GATEWAY_TOKEN', '').strip()
    if env_token:
        return env_token
    # 2. Try reading from running gateway process env (Linux only)
    try:
        import subprocess as _sp
        result = _sp.run(['pgrep', '-f', 'openclaw-gateway'], capture_output=True, text=True, timeout=3)
        for pid in result.stdout.strip().split('\n'):
            pid = pid.strip()
            if pid:
                try:
                    with open(f'/proc/{pid}/environ', 'r') as f:
                        env_data = f.read()
                    for entry in env_data.split('\0'):
                        if entry.startswith('OPENCLAW_GATEWAY_TOKEN='):
                            return entry.split('=', 1)[1]
                except (PermissionError, FileNotFoundError):
                    pass
    except Exception:
        pass
    # 3. Config files
    _oc_dir = _get_openclaw_dir()
    json_paths = [
        os.path.join(_oc_dir, 'openclaw.json'),
        os.path.join(_oc_dir, 'moltbot.json'),
        os.path.join(_oc_dir, 'clawdbot.json'),
        os.path.expanduser('~/.clawdbot/clawdbot.json'),
    ]
    for jp in json_paths:
        try:
            import json as _json
            with open(jp) as f:
                cfg = _json.load(f)
            # Primary path on current OpenClaw: cfg["gateway"]["auth"]["token"].
            # Older / alternate schemas put it at top-level cfg["auth"]["token"]
            # (issue #1127). Try gateway-nested first, fall back to top-level.
            gw = cfg.get('gateway', {})
            if isinstance(gw, dict):
                gw_auth = gw.get('auth', {})
                if isinstance(gw_auth, dict) and gw_auth.get('token'):
                    return gw_auth['token']
            top_auth = cfg.get('auth', {})
            if isinstance(top_auth, dict) and top_auth.get('token'):
                return top_auth['token']
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            pass
    return None


def _detect_disk_mounts():
    """Detect mounted filesystems to monitor (root + any large data drives)."""
    mounts = ['/']
    try:
        with open('/proc/mounts') as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    mount_point = parts[1]
                    fs_type = parts[2] if len(parts) > 2 else ''
                    # Include additional data mounts (skip virtual/special filesystems)
                    if (mount_point.startswith('/mnt/') or mount_point.startswith('/data')) and \
                       fs_type not in ('tmpfs', 'devtmpfs', 'proc', 'sysfs', 'cgroup', 'cgroup2'):
                        mounts.append(mount_point)
    except (IOError, OSError):
        pass
    return mounts


def get_public_ip():
    """Get the machine's public IP address (useful for cloud/VPS users)."""
    try:
        import urllib.request
        return urllib.request.urlopen("https://api.ipify.org", timeout=2).read().decode().strip()
    except Exception:
        return None


def get_local_ip():
    """Get the machine's LAN IP address."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except (socket.error, OSError) as e:
        # Network unavailable or socket error - common in offline/restricted environments
        return "127.0.0.1"
    except Exception as e:
        print(f"[warn]  Warning: Unexpected error getting local IP: {e}")
        return "127.0.0.1"


# ── HTML Template ───────────────────────────────────────────────────────



# ── API Routes ──────────────────────────────────────────────────────────


# _acquire_stream_slot / _release_stream_slot moved to helpers/streams.py (re-exported above)


# ── Gateway API proxy (WebSocket JSON-RPC + HTTP fallback) ──────────────
import urllib.request as _urllib_req
import uuid as _uuid

_GW_CONFIG_FILE = os.path.expanduser("~/.clawmetry-gateway.json")


def _get_openclaw_dir():
    """Return the OpenClaw config directory, respecting CLAWSCOPE_OPENCLAW_DIR env var and --openclaw-dir CLI flag."""
    return os.environ.get("CLAWSCOPE_OPENCLAW_DIR", os.path.expanduser("~/.openclaw"))


# _ws_client / _ws_lock / _ws_connected moved to helpers/gateway.py (re-exported above)
# _gw_ws_connect / _gw_ws_rpc moved to helpers/gateway.py


def _load_gw_config():
    """Load gateway config from globals, env, or file.

    Token resolution order (Issue #321 - avoid stale cached tokens):
      1. Environment variable (OPENCLAW_GATEWAY_TOKEN)
      2. Live OpenClaw config (openclaw.json -> gateway.auth.token)
      3. Running gateway process /proc env
      4. CLI/env globals already set
      5. Cached ~/.clawmetry-gateway.json (backward compat fallback)
    """
    global GATEWAY_URL, GATEWAY_TOKEN
    # 1. Auto-detect from live OpenClaw config (most authoritative - reads directly)
    token = _detect_gateway_token()
    port = _detect_gateway_port()
    if token:
        GATEWAY_TOKEN = token
        if not GATEWAY_URL:
            # OPENCLAW_GATEWAY_URL lets Docker / reverse-proxy users point at a
            # remote gateway (e.g. Android) without touching the setup wizard.
            env_url = os.environ.get("OPENCLAW_GATEWAY_URL", "").strip()
            GATEWAY_URL = env_url if env_url else f"http://127.0.0.1:{port}"
        # Update cache file with fresh token (backward compat, not used for reads)
        try:
            cache = {}
            try:
                with open(_GW_CONFIG_FILE) as f:
                    cache = json.load(f)
            except Exception:
                pass
            cache["token"] = token
            cache["url"] = GATEWAY_URL or f"http://127.0.0.1:{port}"
            with open(_GW_CONFIG_FILE, "w") as f:
                json.dump(cache, f)
            os.chmod(_GW_CONFIG_FILE, 0o600)
        except Exception:
            pass
        return {"url": GATEWAY_URL, "token": GATEWAY_TOKEN}
    # 2. Already set via CLI/env
    if GATEWAY_URL and GATEWAY_TOKEN:
        return {"url": GATEWAY_URL, "token": GATEWAY_TOKEN}
    # 3. Fallback to cache file (only if live config unavailable)
    try:
        with open(_GW_CONFIG_FILE) as f:
            cfg = json.load(f)
            GATEWAY_URL = cfg.get("url", GATEWAY_URL)
            GATEWAY_TOKEN = cfg.get("token", GATEWAY_TOKEN)
            return cfg
    except Exception:
        pass
    return {}


# _gw_invoke / _gw_invoke_docker moved to helpers/gateway.py (re-exported above)


# ── Flask Blueprints (Phase 4) ────────────────────────────────────────────────
from flask import Blueprint as _Blueprint
# bp_alerts moved to routes/alerts.py
# bp_auth moved to routes/meta.py
# bp_brain moved to routes/brain.py
# bp_budget moved to routes/alerts.py
# bp_channels moved to routes/channels.py
# bp_components moved to routes/components.py
# bp_config moved to routes/infra.py
# bp_crons moved to routes/crons.py
# bp_fleet moved to routes/fleet_history.py
# bp_gateway moved to routes/meta.py
# bp_health moved to routes/health.py
# bp_logs moved to routes/infra.py
# bp_memory moved to routes/infra.py
# bp_otel moved to routes/meta.py
# bp_overview moved to routes/overview.py
# bp_sessions moved to routes/sessions.py
# bp_security moved to routes/infra.py
# bp_usage moved to routes/usage.py
# bp_version moved to routes/meta.py
# bp_version_impact moved to routes/meta.py

# bp_nemoclaw moved to routes/nemoclaw.py
# ─────────────────────────────────────────────────────────────────────────────

# ── NemoClaw Governance ───────────────────────────────────────────────────────
_nemoclaw_policy_hash = None  # Module-level: tracks last-seen policy hash for drift detection
_nemoclaw_drift_info = {}     # Stores drift metadata (old hash, new hash, timestamp)


def _detect_nemoclaw():
    """Returns dict with nemoclaw info, or None if not installed."""
    import shutil as _shutil
    from pathlib import Path as _Path
    if not _shutil.which("nemoclaw"):
        return None
    home = _Path.home()
    result = {"installed": True}
    # Load config
    cfg_path = home / ".nemoclaw" / "config.json"
    if cfg_path.exists():
        try:
            result["config"] = json.loads(cfg_path.read_text())
        except Exception:
            pass
    # Load state
    state_path = home / ".nemoclaw" / "state" / "nemoclaw.json"
    if state_path.exists():
        try:
            result["state"] = json.loads(state_path.read_text())
        except Exception:
            pass
    # Load policy
    policy_path = home / ".nemoclaw" / "source" / "nemoclaw-blueprint" / "policies" / "openclaw-sandbox.yaml"
    if policy_path.exists():
        try:
            result["policy_yaml"] = policy_path.read_text()
            result["policy_hash"] = __import__("hashlib").sha256(policy_path.read_bytes()).hexdigest()[:12]
        except Exception:
            pass
    # Load presets
    presets_dir = home / ".nemoclaw" / "source" / "nemoclaw-blueprint" / "policies" / "presets"
    if presets_dir.exists():
        try:
            result["presets"] = [p.stem for p in presets_dir.glob("*.yaml")]
        except Exception:
            pass
    # Load skill catalog metadata
    for _cat_path in [
        home / ".nemoclaw" / "source" / "nemoclaw-blueprint" / "skills" / "catalog-metadata.json",
        home / ".nemoclaw" / "skills" / "catalog-metadata.json",
    ]:
        if _cat_path.exists():
            try:
                _cat = json.loads(_cat_path.read_text())
                _meta = _cat.get("metadata", {})
                result["skill_catalog"] = {
                    "min_version": _meta.get("minNemoClawVersion", ""),
                    "tested_version": _meta.get("testedNemoClawVersion", ""),
                    "export_sha256": _cat.get("exportContentSha256", ""),
                    "source_commit": _cat.get("sourceCommit", _meta.get("sourceCommit", "")),
                    "source_sha256": _cat.get("sourceContentSha256", _meta.get("sourceContentSha256", "")),
                }
            except Exception:
                pass
            break
    # Get sandbox list
    try:
        import subprocess as _sp
        r = _sp.run(["nemoclaw", "list"], capture_output=True, text=True, timeout=5)
        result["sandbox_list_raw"] = r.stdout
    except Exception:
        pass
    return result


def _parse_network_policies(yaml_text):
    """Parse network_policies section from openclaw-sandbox.yaml.
    Returns list of {name, hosts} dicts without requiring PyYAML."""
    policies = []
    try:
        import yaml as _yaml
        data = _yaml.safe_load(yaml_text)
        if isinstance(data, dict):
            net = data.get("network_policies") or data.get("networkPolicies") or {}
            if isinstance(net, dict):
                for name, hosts in net.items():
                    if isinstance(hosts, list):
                        policies.append({"name": name, "hosts": hosts})
                    elif isinstance(hosts, str):
                        policies.append({"name": name, "hosts": [hosts]})
        return policies
    except ImportError:
        pass
    # Fallback: simple line-based parser for network_policies block
    in_block = False
    current_name = None
    current_hosts = []
    for line in yaml_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("network_policies:"):
            in_block = True
            continue
        if in_block:
            if not line.startswith(" ") and not line.startswith("\t") and stripped and not stripped.startswith("#"):
                if current_name:
                    policies.append({"name": current_name, "hosts": current_hosts})
                in_block = False
                break
            if stripped.endswith(":") and not stripped.startswith("-"):
                if current_name:
                    policies.append({"name": current_name, "hosts": current_hosts})
                current_name = stripped[:-1]
                current_hosts = []
            elif stripped.startswith("- ") and current_name:
                current_hosts.append(stripped[2:].strip())
            elif current_name and ":" in stripped and not stripped.startswith("-"):
                # key: value host format
                parts = stripped.split(":", 1)
                if len(parts) == 2:
                    current_hosts.append(stripped.strip())
    if current_name:
        policies.append({"name": current_name, "hosts": current_hosts})
    return policies

# (bp_nemoclaw handlers moved to routes/nemoclaw.py: /api/nemoclaw/governance,
#  /api/nemoclaw/governance/acknowledge-drift)


# ── Version check & self-update routes ────────────────────────────────────────
# State for /api/version PyPI lookup cache, used by routes/meta.py.
_pypi_cache = {"ts": 0, "version": None}


# (bp_version handlers moved to routes/meta.py: /api/version, /api/update)


# ──────────────────────────────────────────────────────────────────────────────


# (bp_gateway handlers moved to routes/meta.py: /api/gw/config,
#  /api/gw/invoke, /api/gw/rpc)


def _auto_discover_gateway(token):
    """Scan common ports to find an OpenClaw gateway."""
    # Honour explicit remote URL before scanning localhost (issue #2106 — Docker/reverse-proxy).
    env_url = os.environ.get("OPENCLAW_GATEWAY_URL", "").strip()
    if env_url:
        return env_url  # Caller validates; wrong URL surfaces a clear error there.

    common_ports = [18789, 56089]
    # Also check env and config files
    env_port = os.environ.get("OPENCLAW_GATEWAY_PORT")
    if env_port:
        try:
            common_ports.insert(0, int(env_port))
        except ValueError:
            pass
    # Add ports from config files
    for cfg_name in ["moltbot.json", "clawdbot.json", "openclaw.json"]:
        for base in [
            os.path.expanduser("~/.openclaw"),
            os.path.expanduser("~/.clawdbot"),
        ]:
            try:
                with open(os.path.join(base, cfg_name)) as f:
                    c = json.load(f)
                    p = c.get("gateway", {}).get("port")
                    if p and p not in common_ports:
                        common_ports.insert(0, int(p))
            except Exception:
                pass
    # Scan for additional ports
    for port_offset in range(0, 100):
        p = 18700 + port_offset
        if p not in common_ports:
            common_ports.append(p)

    for port in common_ports[:20]:  # Cap at 20 ports to scan
        # Try WebSocket first, then HTTP
        url = f"http://127.0.0.1:{port}"
        ws_url = f"ws://127.0.0.1:{port}"
        try:
            import websocket

            ws = websocket.create_connection(f"{ws_url}/", timeout=2)
            ws.recv()  # challenge
            connect_msg = {
                "type": "req",
                "id": "discover",
                "method": "connect",
                "params": {
                    "minProtocol": 3,
                    "maxProtocol": 3,
                    "client": {
                        "id": "cli",
                        "version": __version__,
                        "platform": _CURRENT_PLATFORM,
                        "mode": "cli",
                        "instanceId": "clawscope-discover",
                    },
                    "role": "operator",
                    "scopes": ["operator.admin", "operator.read"],
                    "auth": {"token": token},
                },
            }
            ws.send(json.dumps(connect_msg))
            for _ in range(5):
                r = json.loads(ws.recv())
                if r.get("type") == "res" and r.get("id") == "discover":
                    ws.close()
                    if r.get("ok"):
                        return url
                    break
            try:
                ws.close()
            except Exception:
                pass
        except Exception:
            pass
        # HTTP fallback
        try:
            payload = json.dumps({"tool": "session_status", "args": {}}).encode()
            req = _urllib_req.Request(
                f"{url}/tools/invoke",
                data=payload,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with _urllib_req.urlopen(req, timeout=2) as resp:
                result = json.loads(resp.read())
                if result.get("ok"):
                    return url
        except Exception:
            continue

    # Last resort: try docker exec
    try:
        result = _gw_invoke_docker("session_status", {}, token)
        if result:
            return "docker://localhost:18789"  # sentinel value indicating docker mode
    except Exception:
        pass
    return None


# (bp_auth handlers moved to routes/meta.py: /api/auth/check, /auth, /)


@app.before_request
def _latency_probe_start():
    """Issue #1283: per-endpoint p50/p95 timing for /api/handler-latency."""
    try:
        from flask import g
        import time as _t
        g._lat_start = _t.perf_counter()
    except Exception:
        pass


@app.after_request
def _latency_probe_record(response):
    try:
        from flask import g, request
        import time as _t
        start = getattr(g, "_lat_start", None)
        path = request.path or ""
        if start is not None and path.startswith("/api/"):
            elapsed_ms = (_t.perf_counter() - start) * 1000.0
            from clawscope import latency_tracker as _lt
            _lt.record(request.endpoint or path, elapsed_ms)
    except Exception:
        pass
    return response


@app.before_request
def _check_auth():
    """Require valid gateway token for all /api/* routes when GATEWAY_TOKEN is set."""
    if request.path == "/api/auth/check":
        return  # Auth check endpoint is always accessible
    if request.path == "/api/gw/config":
        # Gateway setup must work before auth is configured, but only from
        # loopback: this route opens an outbound connection to a caller-supplied
        # URL, so a non-loopback caller must be authenticated (SSRF guard).
        _r = request.remote_addr or ""
        if _r in ("127.0.0.1", "::1", "localhost"):
            return
        # else fall through to the standard token check below
    if request.path.startswith("/api/nodes"):
        return  # Fleet API uses its own X-Fleet-Key authentication
    # OTLP ingestion (/v1/metrics|traces|logs) accepts UNTRUSTED data that lands
    # in cost/usage analytics, so it must not be open to the network. Gate it
    # like /api/*: loopback is trusted (zero-config local exporters keep working),
    # non-loopback requires the gateway token. Opt out for a trusted LAN with
    # CLAWSCOPE_OTLP_ALLOW_UNAUTH=1.
    is_otlp = request.path.startswith("/v1/")
    if not request.path.startswith("/api/") and not is_otlp:
        return  # HTML, static, etc. are fine
    if is_otlp and str(os.environ.get("CLAWSCOPE_OTLP_ALLOW_UNAUTH", "")).strip().lower() in ("1", "true", "yes"):
        return
    # Trust localhost — the dashboard is a local tool; auth protects remote access only
    remote = request.remote_addr or ""
    if remote in ("127.0.0.1", "::1", "localhost"):
        return
    if not GATEWAY_TOKEN:
        return jsonify(
            {
                "error": "Gateway token not configured. Please set up your gateway token first.",
                "needsSetup": True,
            }
        ), 401
    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if not token:
        token = request.args.get("token", "").strip()
    if hmac.compare_digest(token, GATEWAY_TOKEN):
        return
    return jsonify({"error": "Unauthorized", "authRequired": True}), 401


# (moved to routes/overview.py)


# (moved to routes/overview.py)


# (moved to routes/overview.py)


# (moved to routes/sessions.py)


# (moved to routes/sessions.py)


# (moved to routes/sessions.py)


# (moved to routes/sessions.py)


# (moved to routes/sessions.py)


# (moved to routes/sessions.py)


# (moved to routes/sessions.py)


# (moved to routes/sessions.py)


# (moved to routes/sessions.py)


# (moved to routes/sessions.py)


# (8 route handlers moved to routes/crons.py: /api/crons, /api/cron/fix,
#  /api/cron/run, /api/cron/toggle, /api/cron/delete, /api/cron/update,
#  /api/cron/create, /api/cron/<job_id>/runs)


def _enrich_cron_runs(job_id, runs):
    """Add p50/p95 duration and cost stats to a list of cron run records."""
    if not runs:
        return {"jobId": job_id, "runs": [], "stats": {}}

    durations = sorted([r.get("durationMs", 0) for r in runs if r.get("durationMs")])
    costs = [
        r.get("costUsd", 0.0) or r.get("cost_usd", 0.0)
        for r in runs
        if (r.get("costUsd") or r.get("cost_usd"))
    ]
    ok_count = sum(1 for r in runs if r.get("status") in ("ok", "success", "completed"))
    err_count = sum(
        1 for r in runs if r.get("status") in ("error", "failed", "failure")
    )

    def _pct(lst, p):
        if not lst:
            return 0
        idx = int(len(lst) * p / 100)
        return lst[min(idx, len(lst) - 1)]

    stats = {
        "totalRuns": len(runs),
        "successCount": ok_count,
        "errorCount": err_count,
        "successRate": round(ok_count / len(runs) * 100, 1) if runs else 0,
        "avgDurationMs": int(sum(durations) / len(durations)) if durations else 0,
        "p50DurationMs": _pct(durations, 50),
        "p95DurationMs": _pct(durations, 95),
        "avgCostUsd": round(sum(costs) / len(costs), 6) if costs else 0.0,
        "totalCostUsd": round(sum(costs), 6),
    }
    return {"jobId": job_id, "runs": runs[:50], "stats": stats}


def _cron_runs_from_transcripts(job_id):
    """Derive synthetic cron run records from JSONL session analytics."""
    analytics = _compute_transcript_analytics()
    sessions = analytics.get("sessions", [])
    jobs = _get_crons()
    target_job = next(
        (j for j in jobs if isinstance(j, dict) and j.get("id") == job_id), None
    )

    runs = []
    for sess in sessions:
        if not sess.get("is_cron_candidate"):
            continue
        # Check if this session is attributed to the target job
        score = (
            _score_cron_match(sess, target_job or {"id": job_id}) if target_job else 0
        )
        explicit = job_id in (sess.get("explicit_cron_refs") or set())
        if score < 20 and not explicit:
            continue

        start_ts = sess.get("start_ts", 0)
        end_ts = sess.get("end_ts", 0)
        dur_ms = int((end_ts - start_ts) * 1000) if end_ts > start_ts else 0
        runs.append(
            {
                "sessionId": sess.get("session_id", ""),
                "timestamp": int(start_ts * 1000) if start_ts else 0,
                "status": "ok",
                "durationMs": dur_ms,
                "costUsd": round(float(sess.get("cost_usd", 0.0) or 0.0), 6),
                "tokens": sess.get("tokens", 0),
            }
        )

    # Most-recent first
    runs.sort(key=lambda r: r.get("timestamp", 0), reverse=True)
    return runs[:50]


# (5 route handlers moved to routes/crons.py: /api/cron/<id>/kill,
#  /api/cron-run-log, /api/cron/health-summary, /api/cron/kill-all,
#  /api/cron-health)


# _find_log_file moved to helpers/logs.py (re-exported above)


# _infer_provider_from_model moved to helpers/pricing.py (re-exported above)


# (4 route handlers moved to routes/overview.py: /api/timeline,
#  /api/cloud-cta/status, /api/cloud-cta/send-otp, /api/cloud-cta/verify-otp)


# (bp_logs routes moved to routes/infra.py: /api/logs, /api/flow-events,
#  /api/flow, /api/logs-stream)
# (bp_memory routes moved to routes/infra.py: /api/memory-files, /api/memory,
#  /api/file, /api/memory-analytics)


# (bp_otel handlers moved to routes/meta.py: /v1/metrics, /v1/traces,
#  /api/otel-status)


# ── Multi-Node Fleet API Routes ──────────────────────────────────────────

FLEET_HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ClawScope Fleet</title>
<link href="https://fonts.googleapis.com/css2?family=Manrope:wght@400;500;600;700;800&family=Noto+Sans+Arabic:wght@400;500;700&family=Noto+Sans+Hebrew:wght@400;500;700&display=swap" rel="stylesheet">
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body { font-family: 'Manrope', sans-serif; background: #0f1117; color: #e0e0e0; padding: 24px; }
  .header { display: flex; align-items: center; gap: 16px; margin-bottom: 24px; }
  .header h1 { font-size: 28px; font-weight: 800; }
  .header h1 span { color: #0f6fff; }
  .header .back { color: #667; text-decoration: none; font-size: 14px; }
  .header .back:hover { color: #0f6fff; }
  .summary { display: flex; gap: 16px; margin-bottom: 24px; flex-wrap: wrap; }
  .stat-card { background: #1a1d27; border: 1px solid #2a2d37; border-radius: 12px; padding: 16px 20px; min-width: 150px; }
  .stat-card .label { font-size: 12px; color: #667; text-transform: uppercase; letter-spacing: 0.5px; }
  .stat-card .value { font-size: 28px; font-weight: 700; margin-top: 4px; }
  .stat-card .value.green { color: #22c55e; }
  .stat-card .value.red { color: #ef4444; }
  .stat-card .value.blue { color: #0f6fff; }
  .search { margin-bottom: 16px; }
  .search input { background: #1a1d27; border: 1px solid #2a2d37; border-radius: 8px; padding: 10px 16px; color: #e0e0e0; font-size: 14px; width: 300px; outline: none; }
  .search input:focus { border-color: #0f6fff; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 16px; }
  .node-card { background: #1a1d27; border: 1px solid #2a2d37; border-radius: 12px; padding: 20px; cursor: pointer; transition: border-color 0.2s, transform 0.1s; }
  .node-card:hover { border-color: #0f6fff; transform: translateY(-2px); }
  .node-card .top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
  .node-card .name { font-size: 16px; font-weight: 700; }
  .node-card .status { display: inline-block; padding: 2px 10px; border-radius: 12px; font-size: 11px; font-weight: 600; text-transform: uppercase; }
  .node-card .status.online { background: #16301d; color: #22c55e; }
  .node-card .status.offline { background: #2d1515; color: #ef4444; }
  .node-card .status.unknown { background: #2a2a1a; color: #eab308; }
  .node-card .meta { font-size: 12px; color: #667; margin-bottom: 12px; }
  .node-card .metrics { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .node-card .metric { }
  .node-card .metric .ml { font-size: 11px; color: #667; }
  .node-card .metric .mv { font-size: 15px; font-weight: 600; }
  .node-card .svc-bar { display: flex; gap: 6px; align-items: center; margin-top: 12px; padding-top: 12px; border-top: 1px solid #2a2d37; flex-wrap: wrap; }
  .svc-dot { display: flex; align-items: center; gap: 4px; font-size: 11px; color: #889; }
  .svc-dot .dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
  .svc-dot .dot.green { background: #22c55e; box-shadow: 0 0 4px rgba(34,197,94,0.5); }
  .svc-dot .dot.yellow { background: #eab308; box-shadow: 0 0 4px rgba(234,179,8,0.5); }
  .svc-dot .dot.red { background: #ef4444; box-shadow: 0 0 4px rgba(239,68,68,0.5); }
  .svc-dot .dot.gray { background: #4b5563; }
  .empty { text-align: center; padding: 60px; color: #667; }
  .empty h2 { font-size: 20px; margin-bottom: 8px; color: #888; }
  .empty code { background: #1a1d27; padding: 2px 8px; border-radius: 4px; font-size: 13px; }
</style>
</head>
<body>
<div class="header">
  <a href="/" class="back">< Dashboard</a>
  <h1><span>ClawScope</span> Fleet</h1>
</div>
<div class="summary" id="summary"></div>
<div class="search"><input type="text" id="search" placeholder="Search nodes..." oninput="filterNodes()"></div>
<div class="grid" id="grid"></div>
<div class="empty" id="empty" style="display:none">
  <h2>No nodes registered yet</h2>
  <p>Register a node by sending a POST request:</p>
  <p style="margin-top:12px"><code>curl -X POST -H "X-Fleet-Key: YOUR_KEY" -H "Content-Type: application/json" \<br>
  -d '{"node_id":"my-node","name":"My Agent"}' http://THIS_HOST/api/nodes/register</code></p>
</div>
<script>
window.onerror = function(msg, src, line, col, err) {
  if(window._jsErrSent) return;
  window._jsErrSent = true;
  var nid = (localStorage.getItem('cm_node_id') || '');
  fetch('/api/js-error', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({message:msg, source:src, lineno:line, colno:col, stack:err?err.stack:'', url:location.href, node_id:nid})
  }).catch(function(){});
};
window.addEventListener('unhandledrejection', function(e){
  if(window._jsErrSent) return;
  window._jsErrSent = true;
  fetch('/api/js-error', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({message: e.reason ? String(e.reason) : 'unhandledrejection', source:'promise', lineno:0, colno:0, stack:'', url:location.href, node_id:(localStorage.getItem('cm_node_id')||'')})
  }).catch(function(){});
});
let allNodes = [];
async function load() {
  const r = await fetch('/api/nodes');
  const d = await r.json();
  allNodes = d.nodes || [];
  const s = d.fleet_summary || {};
  document.getElementById('summary').innerHTML = `
    <div class="stat-card"><div class="label">Total Nodes</div><div class="value blue">${s.total_nodes||0}</div></div>
    <div class="stat-card"><div class="label">Online</div><div class="value green">${s.online||0}</div></div>
    <div class="stat-card"><div class="label">Offline</div><div class="value red">${s.offline||0}</div></div>
    <div class="stat-card"><div class="label">Cost Today</div><div class="value">$${(s.total_cost_today||0).toFixed(2)}</div></div>
    <div class="stat-card"><div class="label">Sessions Today</div><div class="value">${s.total_sessions_today||0}</div></div>
  `;
  renderNodes(allNodes);
}
function svcDot(label, colorClass) {
  return `<div class="svc-dot"><div class="dot ${colorClass}"></div>${esc(label)}</div>`;
}
function renderServiceBar(m) {
  // Build service status bar from metrics service_status field
  const ss = m.service_status || {};
  if (!ss || Object.keys(ss).length === 0) return '';
  const items = [];
  // Gateway
  if ('gateway' in ss) items.push(svcDot('GW', ss.gateway ? 'green' : 'red'));
  // Channels (array of {name, connected})
  const channels = Array.isArray(ss.channels) ? ss.channels : [];
  channels.forEach(function(ch) {
    const c = ch.connected ? 'green' : 'red';
    items.push(svcDot(esc(ch.name||'ch'), c));
  });
  // Sync daemon
  if ('sync' in ss) items.push(svcDot('sync', ss.sync ? 'green' : 'red'));
  // Resources (yellow if degraded)
  if ('resources' in ss) {
    const rc = ss.resources === 'ok' ? 'green' : (ss.resources === 'warn' ? 'yellow' : 'red');
    items.push(svcDot('res', rc));
  }
  if (!items.length) return '';
  return `<div class="svc-bar">${items.join('')}</div>`;
}
function renderNodes(nodes) {
  const grid = document.getElementById('grid');
  const empty = document.getElementById('empty');
  if (!nodes.length) { grid.innerHTML=''; empty.style.display='block'; return; }
  empty.style.display='none';
  grid.innerHTML = nodes.map(n => {
    const m = n.latest_metrics || {};
    const ago = n.last_seen_at ? timeSince(n.last_seen_at) : 'never';
    const cost = (m.cost && m.cost.today_usd) ? m.cost.today_usd.toFixed(2) : '0.00';
    const sessions = (m.sessions && m.sessions.total_today) || 0;
    const model = m.model || 'unknown';
    const disk = (m.health && m.health.disk_pct) ? m.health.disk_pct.toFixed(0)+'%' : '-';
    const svcBar = renderServiceBar(m);
    const secMeta = m.security || {};
    const sandboxedBadge = secMeta.sandbox_enabled
      ? '<span style="display:inline-block;padding:1px 7px;border-radius:10px;font-size:10px;font-weight:600;background:rgba(34,197,94,0.15);color:#22c55e;border:1px solid rgba(34,197,94,0.3);">🔒 Sandboxed</span>'
      : '';
    return `<div class="node-card" onclick="location.href='/api/nodes/${n.node_id}'">
      <div class="top"><div class="name">${esc(n.name||n.node_id)}</div><div style="display:flex;align-items:center;gap:6px;">${sandboxedBadge}<div class="status ${n.status}">${n.status}</div></div></div>
      <div class="meta">${esc(n.hostname||'')} - last seen ${ago}</div>
      <div class="metrics">
        <div class="metric"><div class="ml">Cost Today</div><div class="mv">$${cost}</div></div>
        <div class="metric"><div class="ml">Sessions</div><div class="mv">${sessions}</div></div>
        <div class="metric"><div class="ml">Model</div><div class="mv">${esc(model)}</div></div>
        <div class="metric"><div class="ml">Disk</div><div class="mv">${disk}</div></div>
      </div>
      ${svcBar}
    </div>`;
  }).join('');
}
function filterNodes() {
  const q = document.getElementById('search').value.toLowerCase();
  renderNodes(allNodes.filter(n => (n.name||'').toLowerCase().includes(q) || (n.node_id||'').includes(q) || (n.hostname||'').toLowerCase().includes(q) || JSON.stringify(n.tags||[]).toLowerCase().includes(q)));
}
function timeSince(ts) {
  const s = Math.floor(Date.now()/1000 - ts);
  if (s<60) return s+'s ago'; if (s<3600) return Math.floor(s/60)+'m ago';
  if (s<86400) return Math.floor(s/3600)+'h ago'; return Math.floor(s/86400)+'d ago';
}
function esc(s) { const d=document.createElement('div'); d.textContent=s; return d.innerHTML; }
load(); setInterval(load, 30000);
</script>
</body>
</html>
"""


# ── Fleet + History API Routes moved to routes/fleet_history.py ─────────


# ── Billing Mode Heuristics (API key vs OAuth/included) ──────────────────

_openclaw_cfg_cache = None


def _load_openclaw_config_cached():
    """Load OpenClaw config once (best effort)."""
    global _openclaw_cfg_cache
    if _openclaw_cfg_cache is not None:
        return _openclaw_cfg_cache
    for cf in [
        os.path.expanduser("~/.openclaw/openclaw.json"),
        os.path.expanduser("~/.clawdbot/openclaw.json"),
    ]:
        try:
            with open(cf) as f:
                _openclaw_cfg_cache = json.load(f)
                return _openclaw_cfg_cache
        except Exception:
            continue
    _openclaw_cfg_cache = {}
    return _openclaw_cfg_cache


# _provider_from_model moved to helpers/pricing.py (re-exported above)


def _provider_has_api_key(provider):
    provider = str(provider or "").lower()
    env_map = {
        "openai": ["OPENAI_API_KEY"],
        "anthropic": ["ANTHROPIC_API_KEY"],
        "google": ["GOOGLE_API_KEY", "GEMINI_API_KEY"],
        "openrouter": ["OPENROUTER_API_KEY"],
        "xai": ["XAI_API_KEY"],
    }

    # 1) Direct env check
    for key in env_map.get(provider, []):
        if os.environ.get(key, "").strip():
            return True

    # 2) Config-based check -- try both legacy `providers` and OpenClaw `auth.profiles`
    cfg = _load_openclaw_config_cached()

    # 2a) Legacy: top-level `providers.<name>.apiKey`
    providers = cfg.get("providers", {}) if isinstance(cfg, dict) else {}
    pconf = providers.get(provider, {}) if isinstance(providers, dict) else {}
    if isinstance(pconf, dict):
        api_key = str(pconf.get("apiKey", "")).strip()
        api_key_env = str(pconf.get("apiKeyEnv", "")).strip()
        if api_key:
            return True
        if api_key_env and os.environ.get(api_key_env, "").strip():
            return True

    # 2b) OpenClaw style: `auth.profiles.<provider:*>.mode == "token"`
    auth = cfg.get("auth", {}) if isinstance(cfg, dict) else {}
    profiles = auth.get("profiles", {}) if isinstance(auth, dict) else {}
    for profile_name, profile_cfg in (
        profiles.items() if isinstance(profiles, dict) else []
    ):
        if not isinstance(profile_cfg, dict):
            continue
        profile_provider = str(profile_cfg.get("provider", "")).lower()
        if profile_provider == provider and profile_cfg.get("mode") == "token":
            return True

    return False


def _build_model_billing(model_usage):
    """Return per-model billing heuristics + summary for UI."""
    model_billing = []
    has_api_key_model = False
    has_non_api_key_model = False

    for model, tokens in sorted(model_usage.items(), key=lambda x: -x[1]):
        provider = _provider_from_model(model)
        api_key_configured = _provider_has_api_key(provider)
        mode = "likely_api_key" if api_key_configured else "likely_oauth_or_included"
        if api_key_configured:
            has_api_key_model = True
        else:
            has_non_api_key_model = True

        model_billing.append(
            {
                "model": model,
                "provider": provider,
                "tokens": tokens,
                "apiKeyConfigured": api_key_configured,
                "billingMode": mode,
            }
        )

    if has_api_key_model and has_non_api_key_model:
        summary = "mixed"
    elif has_api_key_model:
        summary = "likely_api_key"
    else:
        summary = "likely_oauth_or_included"

    return model_billing, summary


# ── Enhanced Cost Tracking Utilities ─────────────────────────────────────


def _get_model_pricing():
    """Model-specific pricing per 1M tokens (input, output)."""
    return {
        "claude-opus": (15.0, 75.0),  # Claude 3 Opus
        "claude-sonnet": (3.0, 15.0),  # Claude 3 Sonnet
        "claude-haiku": (0.25, 1.25),  # Claude 3 Haiku
        "gpt-4": (10.0, 30.0),  # GPT-4 Turbo
        "gpt-3.5": (1.0, 2.0),  # GPT-3.5 Turbo
        "default": (15.0, 45.0),  # Conservative estimate
    }


def _calculate_enhanced_costs(daily_tokens, today_str, week_start, month_start):
    """Enhanced cost calculation with model-specific pricing."""
    pricing = _get_model_pricing()

    # For log parsing fallback, assume 60/40 input/output ratio
    input_ratio, output_ratio = 0.6, 0.4

    def calc_cost(tokens, model_key="default"):
        if tokens == 0:
            return 0.0
        in_price, out_price = pricing.get(model_key, pricing["default"])
        input_cost = (tokens * input_ratio) * (in_price / 1_000_000)
        output_cost = (tokens * output_ratio) * (out_price / 1_000_000)
        return input_cost + output_cost

    today_tok = daily_tokens.get(today_str, 0)
    week_tok = sum(v for k, v in daily_tokens.items() if k >= week_start)
    month_tok = sum(v for k, v in daily_tokens.items() if k >= month_start)

    return (
        round(calc_cost(today_tok), 4),
        round(calc_cost(week_tok), 4),
        round(calc_cost(month_tok), 4),
    )


def _analyze_usage_trends(daily_tokens):
    """Analyze usage trends for predictions."""
    if len(daily_tokens) < 3:
        return {"prediction": None, "trend": "insufficient_data"}

    # Get last 7 days of data
    recent_days = sorted(daily_tokens.items())[-7:]
    if len(recent_days) < 3:
        return {"prediction": None, "trend": "insufficient_data"}

    tokens_series = [v for k, v in recent_days]

    # Simple trend analysis
    if len(tokens_series) >= 3:
        recent_avg = sum(tokens_series[-3:]) / 3
        older_avg = (
            sum(tokens_series[:-3]) / max(1, len(tokens_series) - 3)
            if len(tokens_series) > 3
            else recent_avg
        )

        if recent_avg > older_avg * 1.2:
            trend = "increasing"
        elif recent_avg < older_avg * 0.8:
            trend = "decreasing"
        else:
            trend = "stable"

        # Monthly prediction based on recent average
        daily_avg = sum(tokens_series[-7:]) / len(tokens_series[-7:])
        monthly_prediction = daily_avg * 30

        return {
            "trend": trend,
            "dailyAvg": int(daily_avg),
            "monthlyPrediction": int(monthly_prediction),
        }

    return {"prediction": None, "trend": "stable"}


def _generate_cost_warnings(
    today_cost,
    week_cost,
    month_cost,
    trend_data,
    month_tokens=0,
    billing_summary="unknown",
):
    """Generate cost warnings based on thresholds."""
    warnings = []

    # Daily cost warnings
    if today_cost > 10.0:
        warnings.append(
            {
                "type": "high_daily_cost",
                "level": "error",
                "message": f"High daily cost: ${today_cost:.2f} (threshold: $10)",
            }
        )
    elif today_cost > 5.0:
        warnings.append(
            {
                "type": "elevated_daily_cost",
                "level": "warning",
                "message": f"Elevated daily cost: ${today_cost:.2f}",
            }
        )

    # Weekly cost warnings
    if week_cost > 50.0:
        warnings.append(
            {
                "type": "high_weekly_cost",
                "level": "error",
                "message": f"High weekly cost: ${week_cost:.2f} (threshold: $50)",
            }
        )
    elif week_cost > 25.0:
        warnings.append(
            {
                "type": "elevated_weekly_cost",
                "level": "warning",
                "message": f"Elevated weekly cost: ${week_cost:.2f}",
            }
        )

    # Monthly cost warnings
    if month_cost > 200.0:
        warnings.append(
            {
                "type": "high_monthly_cost",
                "level": "error",
                "message": f"High monthly cost: ${month_cost:.2f} (threshold: $200)",
            }
        )
    elif month_cost > 100.0:
        warnings.append(
            {
                "type": "elevated_monthly_cost",
                "level": "warning",
                "message": f"Elevated monthly cost: ${month_cost:.2f}",
            }
        )

    # Trend-based warnings (use observed effective rate, not hard-coded $/token)
    if (
        trend_data.get("trend") == "increasing"
        and trend_data.get("monthlyPrediction", 0) > 300
    ):
        # If likely OAuth/included, avoid scary projected billing alerts.
        if billing_summary != "likely_oauth_or_included":
            projected_cost = 0.0
            if month_tokens and month_cost > 0:
                effective_cost_per_token = month_cost / float(month_tokens)
                projected_cost = (
                    trend_data.get("monthlyPrediction", 0) * effective_cost_per_token
                )

            if projected_cost > 0:
                warnings.append(
                    {
                        "type": "trend_warning",
                        "level": "warning",
                        "message": f"Usage trending up - projected monthly equivalent (if billed): ${projected_cost:.2f}",
                    }
                )

    return warnings


# ── Usage cache ─────────────────────────────────────────────────────────
_usage_cache = {"data": None, "ts": 0}
_USAGE_CACHE_TTL = 60  # seconds
_sessions_cache = {"data": None, "ts": 0}
_SESSIONS_CACHE_TTL = 10  # seconds


def _get_sessions_dir():
    base = SESSIONS_DIR or os.path.expanduser("~/.openclaw/agents/main/sessions")
    if os.path.isdir(base):
        return base
    fallback = os.path.expanduser("~/.moltbot/agents/main/sessions")
    return fallback if os.path.isdir(fallback) else base


def _parse_event_timestamp(ts_val, fallback_ts=None):
    if ts_val is None:
        return fallback_ts
    try:
        if isinstance(ts_val, (int, float)):
            return datetime.fromtimestamp(ts_val / 1000 if ts_val > 1e12 else ts_val)
        if isinstance(ts_val, str):
            return datetime.fromisoformat(ts_val.replace("Z", "+00:00"))
    except Exception:
        pass
    return fallback_ts


def _extract_usage_metrics(obj):
    """Best-effort usage extraction from mixed transcript schemas."""
    message = obj.get("message", {}) if isinstance(obj.get("message"), dict) else {}
    usage = message.get("usage")
    if not isinstance(usage, dict):
        usage = obj.get("usage")
    if not isinstance(usage, dict):
        usage = obj.get("tokens_used")
    if not isinstance(usage, dict):
        return {
            "tokens": 0, "cost": 0.0,
            "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "input_cost": 0.0, "output_cost": 0.0,
            "cache_read_cost": 0.0, "cache_write_cost": 0.0,
        }

    in_toks = usage.get("input", usage.get("input_tokens", 0)) or 0
    out_toks = usage.get("output", usage.get("output_tokens", 0)) or 0
    cache_read = usage.get("cacheRead", usage.get("cache_read_tokens", 0)) or 0
    cache_write = usage.get("cacheWrite", usage.get("cache_write_tokens", 0)) or 0
    total = usage.get("totalTokens", usage.get("total_tokens", 0)) or 0
    if not total:
        total = in_toks + out_toks + cache_read + cache_write

    cost = 0.0
    cost_input = 0.0
    cost_output = 0.0
    cost_cache_read = 0.0
    cost_cache_write = 0.0
    cost_data = usage.get("cost", {})
    if isinstance(cost_data, dict):
        raw = cost_data.get("total", cost_data.get("usd", 0))
        try:
            cost = float(raw or 0)
        except Exception:
            cost = 0.0
        # Extract granular cost breakdown if available
        cost_input = float(cost_data.get("input", 0) or 0)
        cost_output = float(cost_data.get("output", 0) or 0)
        cost_cache_read = float(cost_data.get("cacheRead", 0) or 0)
        cost_cache_write = float(cost_data.get("cacheWrite", 0) or 0)
    elif isinstance(cost_data, (int, float)):
        cost = float(cost_data)

    return {
        "tokens": int(total or 0),
        "cost": float(cost or 0.0),
        "input_tokens": int(in_toks or 0),
        "output_tokens": int(out_toks or 0),
        "cache_read_tokens": int(cache_read or 0),
        "cache_write_tokens": int(cache_write or 0),
        "input_cost": float(cost_input),
        "output_cost": float(cost_output),
        "cache_read_cost": float(cost_cache_read),
        "cache_write_cost": float(cost_cache_write),
    }


def _normalize_plugin_name(tool_name):
    name = str(tool_name or "").strip().lower()
    if not name:
        return ""
    for sep in ("/", ":", "."):
        if sep in name:
            name = name.split(sep, 1)[0]
            break
    return name[:64]


def _extract_tool_plugins(obj):
    """Extract plugin/tool names from known tool call locations."""
    plugins = []
    message = obj.get("message", {}) if isinstance(obj.get("message"), dict) else {}

    # Newer format: message.content[{type:'toolCall', name:'...'}]
    for part in message.get("content") or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "toolCall":
            p = _normalize_plugin_name(part.get("name", ""))
            if p:
                plugins.append(p)

    # OpenAI-like tool call array
    for tc in obj.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        p = _normalize_plugin_name(
            tc.get("name") or (tc.get("function") or {}).get("name", "")
        )
        if p:
            plugins.append(p)

    # Alternate key
    for tc in obj.get("tool_use") or []:
        if not isinstance(tc, dict):
            continue
        p = _normalize_plugin_name(tc.get("name", ""))
        if p:
            plugins.append(p)

    return plugins


def _collect_cron_refs(obj, out_refs):
    """Recursively collect explicit cron/job IDs from transcript event objects."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in (
                "cronid",
                "cron_id",
                "cronjobid",
                "cron_job_id",
                "jobid",
                "job_id",
                "scheduleid",
                "schedule_id",
            ):
                if isinstance(v, (str, int, float)):
                    sv = str(v).strip().lower()
                    if sv:
                        out_refs.add(sv)
            _collect_cron_refs(v, out_refs)
    elif isinstance(obj, list):
        for it in obj:
            _collect_cron_refs(it, out_refs)


def _score_cron_match(session, job):
    """Heuristic score for mapping a session to a cron job."""
    refs = session.get("explicit_cron_refs", set())
    text = session.get("search_text", "")
    score = 0

    jid = str(job.get("id", "")).strip().lower()
    jname = str(job.get("name", job.get("label", ""))).strip().lower()

    if jid and jid in refs:
        score += 100
    if jname and jname in refs:
        score += 80
    if jid and jid in text:
        score += 30
    if jname and len(jname) >= 4 and jname in text:
        score += 20

    payload = job.get("payload") or job.get("config") or {}
    if isinstance(payload, dict):
        prompt = (
            str(
                payload.get("prompt")
                or payload.get("text")
                or payload.get("message")
                or ""
            )
            .strip()
            .lower()
        )
        if prompt:
            for w in [w for w in _re.split(r"[^a-z0-9_]+", prompt) if len(w) >= 5][:8]:
                if w in text:
                    score += 1
    return score


def _compute_transcript_analytics():
    """Parse transcript files once for usage, anomalies, cron attribution, and plugin breakdown."""
    now = time.time()
    if (
        _transcript_analytics_cache["data"] is not None
        and (now - _transcript_analytics_cache["ts"]) < _TRANSCRIPT_ANALYTICS_TTL
    ):
        return _transcript_analytics_cache["data"]

    sessions_dir = _get_sessions_dir()
    summaries = []
    plugin_stats = defaultdict(lambda: {"tokens": 0.0, "cost": 0.0, "calls": 0})
    daily_tokens = {}
    daily_cost = {}
    daily_input_tokens = {}
    daily_output_tokens = {}
    daily_cache_read_tokens = {}
    daily_cache_write_tokens = {}
    model_usage = {}

    if os.path.isdir(sessions_dir):
        for fname in os.listdir(sessions_dir):
            # Accept both live `.jsonl` and archived `.jsonl.reset.<ts>` files.
            if not (fname.endswith(".jsonl") or ".jsonl.reset." in fname):
                continue
            # Runtime trajectory/checkpoint files duplicate session content and
            # can dwarf real transcripts (hundreds of MB). They make usage
            # widgets crawl on first load, so keep analytics on canonical
            # session/reset transcripts only.
            if ".trajectory." in fname or ".checkpoint." in fname or ".deleted." in fname:
                continue
            sid = fname.split(".jsonl", 1)[0]
            fpath = os.path.join(sessions_dir, fname)
            fallback_dt = datetime.fromtimestamp(os.path.getmtime(fpath))

            s_tokens = 0
            s_cost = 0.0
            s_model = "unknown"
            s_start = None
            s_end = None
            search_parts = []
            explicit_cron_refs = set()

            try:
                with open(fpath, "r") as f:
                    for line in f:
                        try:
                            obj = json.loads(line.strip())
                        except Exception:
                            continue

                        ts = _parse_event_timestamp(
                            obj.get("timestamp")
                            or obj.get("time")
                            or obj.get("created_at"),
                            fallback_dt,
                        )
                        if ts:
                            if s_start is None or ts < s_start:
                                s_start = ts
                            if s_end is None or ts > s_end:
                                s_end = ts

                        # Collect cron hints from metadata and known custom session-info events
                        _collect_cron_refs(obj, explicit_cron_refs)
                        if obj.get("customType") == "openclaw.session-info":
                            search_parts.append(
                                json.dumps(obj.get("data", {}), default=str).lower()
                            )

                        message = (
                            obj.get("message", {})
                            if isinstance(obj.get("message"), dict)
                            else {}
                        )
                        model = message.get("model") or obj.get("model")
                        if model:
                            s_model = model

                        usage_metrics = _extract_usage_metrics(obj)
                        tokens = usage_metrics["tokens"]
                        cost = usage_metrics["cost"]
                        input_tokens = usage_metrics.get("input_tokens", 0)
                        output_tokens = usage_metrics.get("output_tokens", 0)
                        cache_read_tokens = usage_metrics.get("cache_read_tokens", 0)
                        cache_write_tokens = usage_metrics.get("cache_write_tokens", 0)

                        if tokens > 0:
                            s_tokens += tokens
                            if cost > 0:
                                s_cost += cost

                            # Bucket to this event's actual date, not the
                            # session start date. Fixes the bug where a
                            # long-running session's entire token total
                            # piled onto the day the session started.
                            _ev_date = (ts or fallback_dt).strftime("%Y-%m-%d")
                            daily_tokens[_ev_date] = daily_tokens.get(_ev_date, 0) + tokens
                            daily_cost[_ev_date] = daily_cost.get(_ev_date, 0.0) + cost
                            daily_input_tokens[_ev_date] = daily_input_tokens.get(_ev_date, 0) + input_tokens
                            daily_output_tokens[_ev_date] = daily_output_tokens.get(_ev_date, 0) + output_tokens
                            daily_cache_read_tokens[_ev_date] = daily_cache_read_tokens.get(_ev_date, 0) + cache_read_tokens
                            daily_cache_write_tokens[_ev_date] = daily_cache_write_tokens.get(_ev_date, 0) + cache_write_tokens

                            plugins = _extract_tool_plugins(obj)
                            if plugins:
                                share_tokens = float(tokens) / float(len(plugins))
                                share_cost = (
                                    float(cost) / float(len(plugins))
                                    if cost > 0
                                    else 0.0
                                )
                                for p in plugins:
                                    plugin_stats[p]["tokens"] += share_tokens
                                    plugin_stats[p]["cost"] += share_cost
                                    plugin_stats[p]["calls"] += 1

                        # Textual hints for cron matching
                        if isinstance(message.get("content"), list):
                            for part in message.get("content", []):
                                if isinstance(part, dict):
                                    txt = part.get("text")
                                    if isinstance(txt, str) and txt:
                                        search_parts.append(txt.lower())
                        if obj.get("type") == "custom":
                            try:
                                search_parts.append(
                                    json.dumps(obj, default=str).lower()
                                )
                            except Exception:
                                pass

                if s_start is None:
                    s_start = fallback_dt
                if s_end is None:
                    s_end = fallback_dt

                # daily_tokens/daily_cost are now populated per-event above
                # (bucketed by each event's timestamp, not the session start).
                # Only model_usage still aggregates per-session.
                model_usage[s_model] = model_usage.get(s_model, 0) + s_tokens

                search_text = " ".join(search_parts)
                if len(search_text) > 12000:
                    search_text = search_text[:12000]

                summaries.append(
                    {
                        "session_id": sid,
                        "tokens": s_tokens,
                        "cost_usd": s_cost,
                        "model": s_model,
                        "start_ts": s_start.timestamp() if s_start else 0,
                        "end_ts": s_end.timestamp() if s_end else 0,
                        "day": s_start.strftime("%Y-%m-%d") if s_start else fallback_dt.strftime("%Y-%m-%d"),
                        "search_text": search_text,
                        "explicit_cron_refs": explicit_cron_refs,
                        "is_cron_candidate": ("cron" in search_text)
                        or bool(explicit_cron_refs),
                    }
                )
            except Exception:
                continue

    summaries.sort(key=lambda s: s.get("start_ts", 0))
    result = {
        "sessions": summaries,
        "plugin_stats": plugin_stats,
        "daily_tokens": daily_tokens,
        "daily_cost": daily_cost,
        "daily_input_tokens": daily_input_tokens,
        "daily_output_tokens": daily_output_tokens,
        "daily_cache_read_tokens": daily_cache_read_tokens,
        "daily_cache_write_tokens": daily_cache_write_tokens,
        "model_usage": model_usage,
    }
    _transcript_analytics_cache["data"] = result
    _transcript_analytics_cache["ts"] = now
    return result


_transcript_analytics_cache = {"data": None, "ts": 0}
_TRANSCRIPT_ANALYTICS_TTL = 60  # seconds


def _get_sessions_dir():
    base = SESSIONS_DIR or os.path.expanduser("~/.openclaw/agents/main/sessions")
    if os.path.isdir(base):
        return base
    fallback = os.path.expanduser("~/.moltbot/agents/main/sessions")
    return fallback if os.path.isdir(fallback) else base


def _parse_event_timestamp(ts_val, fallback_ts=None):
    if ts_val is None:
        return fallback_ts
    try:
        if isinstance(ts_val, (int, float)):
            return datetime.fromtimestamp(ts_val / 1000 if ts_val > 1e12 else ts_val)
        if isinstance(ts_val, str):
            return datetime.fromisoformat(ts_val.replace("Z", "+00:00"))
    except Exception:
        pass
    return fallback_ts


def _extract_usage_metrics(obj):
    """Best-effort usage extraction from mixed transcript schemas."""
    message = obj.get("message", {}) if isinstance(obj.get("message"), dict) else {}
    usage = message.get("usage")
    if not isinstance(usage, dict):
        usage = obj.get("usage")
    if not isinstance(usage, dict):
        usage = obj.get("tokens_used")
    if not isinstance(usage, dict):
        return {
            "tokens": 0, "cost": 0.0,
            "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "input_cost": 0.0, "output_cost": 0.0,
            "cache_read_cost": 0.0, "cache_write_cost": 0.0,
        }

    in_toks = usage.get("input", usage.get("input_tokens", 0)) or 0
    out_toks = usage.get("output", usage.get("output_tokens", 0)) or 0
    cache_read = usage.get("cacheRead", usage.get("cache_read_tokens", 0)) or 0
    cache_write = usage.get("cacheWrite", usage.get("cache_write_tokens", 0)) or 0
    total = usage.get("totalTokens", usage.get("total_tokens", 0)) or 0
    if not total:
        total = in_toks + out_toks + cache_read + cache_write

    cost = 0.0
    cost_input = 0.0
    cost_output = 0.0
    cost_cache_read = 0.0
    cost_cache_write = 0.0
    cost_data = usage.get("cost", {})
    if isinstance(cost_data, dict):
        raw = cost_data.get("total", cost_data.get("usd", 0))
        try:
            cost = float(raw or 0)
        except Exception:
            cost = 0.0
        # Extract granular cost breakdown if available
        cost_input = float(cost_data.get("input", 0) or 0)
        cost_output = float(cost_data.get("output", 0) or 0)
        cost_cache_read = float(cost_data.get("cacheRead", 0) or 0)
        cost_cache_write = float(cost_data.get("cacheWrite", 0) or 0)
    elif isinstance(cost_data, (int, float)):
        cost = float(cost_data)

    return {
        "tokens": int(total or 0),
        "cost": float(cost or 0.0),
        "input_tokens": int(in_toks or 0),
        "output_tokens": int(out_toks or 0),
        "cache_read_tokens": int(cache_read or 0),
        "cache_write_tokens": int(cache_write or 0),
        "input_cost": float(cost_input),
        "output_cost": float(cost_output),
        "cache_read_cost": float(cost_cache_read),
        "cache_write_cost": float(cost_cache_write),
    }


def _normalize_plugin_name(tool_name):
    name = str(tool_name or "").strip().lower()
    if not name:
        return ""
    for sep in ("/", ":", "."):
        if sep in name:
            name = name.split(sep, 1)[0]
            break
    return name[:64]


def _extract_tool_plugins(obj):
    """Extract plugin/tool names from known tool call locations."""
    plugins = []
    message = obj.get("message", {}) if isinstance(obj.get("message"), dict) else {}

    # Newer format: message.content[{type:'toolCall', name:'...'}]
    for part in message.get("content") or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "toolCall":
            p = _normalize_plugin_name(part.get("name", ""))
            if p:
                plugins.append(p)

    # OpenAI-like tool call array
    for tc in obj.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        p = _normalize_plugin_name(
            tc.get("name") or (tc.get("function") or {}).get("name", "")
        )
        if p:
            plugins.append(p)

    # Alternate key
    for tc in obj.get("tool_use") or []:
        if not isinstance(tc, dict):
            continue
        p = _normalize_plugin_name(tc.get("name", ""))
        if p:
            plugins.append(p)

    return plugins


def _collect_cron_refs(obj, out_refs):
    """Recursively collect explicit cron/job IDs from transcript event objects."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in (
                "cronid",
                "cron_id",
                "cronjobid",
                "cron_job_id",
                "jobid",
                "job_id",
                "scheduleid",
                "schedule_id",
            ):
                if isinstance(v, (str, int, float)):
                    sv = str(v).strip().lower()
                    if sv:
                        out_refs.add(sv)
            _collect_cron_refs(v, out_refs)
    elif isinstance(obj, list):
        for it in obj:
            _collect_cron_refs(it, out_refs)


def _score_cron_match(session, job):
    """Heuristic score for mapping a session to a cron job."""
    refs = session.get("explicit_cron_refs", set())
    text = session.get("search_text", "")
    score = 0

    jid = str(job.get("id", "")).strip().lower()
    jname = str(job.get("name", job.get("label", ""))).strip().lower()

    if jid and jid in refs:
        score += 100
    if jname and jname in refs:
        score += 80
    if jid and jid in text:
        score += 30
    if jname and len(jname) >= 4 and jname in text:
        score += 20

    payload = job.get("payload") or job.get("config") or {}
    if isinstance(payload, dict):
        prompt = (
            str(
                payload.get("prompt")
                or payload.get("text")
                or payload.get("message")
                or ""
            )
            .strip()
            .lower()
        )
        if prompt:
            for w in [w for w in _re.split(r"[^a-z0-9_]+", prompt) if len(w) >= 5][:8]:
                if w in text:
                    score += 1
    return score


def _compute_transcript_analytics():
    """Parse transcript files once for usage, anomalies, cron attribution, and plugin breakdown."""
    now = time.time()
    if (
        _transcript_analytics_cache["data"] is not None
        and (now - _transcript_analytics_cache["ts"]) < _TRANSCRIPT_ANALYTICS_TTL
    ):
        return _transcript_analytics_cache["data"]

    sessions_dir = _get_sessions_dir()
    summaries = []
    plugin_stats = defaultdict(lambda: {"tokens": 0.0, "cost": 0.0, "calls": 0})
    plugin_daily_stats: dict = {}  # day -> plugin -> {tokens, cost, calls} (GH#201 trend)
    daily_tokens = {}
    daily_cost = {}
    model_usage = {}

    if os.path.isdir(sessions_dir):
        for fname in os.listdir(sessions_dir):
            # Accept both live `.jsonl` and archived `.jsonl.reset.<ts>` files.
            # Reset archives carry real historical token usage from earlier
            # days; skipping them was making the 14-day chart pile every
            # past-day total onto today.
            if not (fname.endswith(".jsonl") or ".jsonl.reset." in fname):
                continue
            # Runtime trajectory/checkpoint files duplicate session content and
            # can dwarf real transcripts (hundreds of MB). They make usage
            # widgets crawl on first load, so keep analytics on canonical
            # session/reset transcripts only.
            if ".trajectory." in fname or ".checkpoint." in fname or ".deleted." in fname:
                continue
            sid = fname.split(".jsonl", 1)[0]
            fpath = os.path.join(sessions_dir, fname)
            fallback_dt = datetime.fromtimestamp(os.path.getmtime(fpath))

            s_tokens = 0
            s_cost = 0.0
            s_model = "unknown"
            s_start = None
            s_end = None
            search_parts = []
            explicit_cron_refs = set()

            try:
                with open(fpath, "r") as f:
                    for line in f:
                        try:
                            obj = json.loads(line.strip())
                        except Exception:
                            continue

                        ts = _parse_event_timestamp(
                            obj.get("timestamp")
                            or obj.get("time")
                            or obj.get("created_at"),
                            fallback_dt,
                        )
                        if ts:
                            if s_start is None or ts < s_start:
                                s_start = ts
                            if s_end is None or ts > s_end:
                                s_end = ts

                        # Collect cron hints from metadata and known custom session-info events
                        _collect_cron_refs(obj, explicit_cron_refs)
                        if obj.get("customType") == "openclaw.session-info":
                            search_parts.append(
                                json.dumps(obj.get("data", {}), default=str).lower()
                            )

                        message = (
                            obj.get("message", {})
                            if isinstance(obj.get("message"), dict)
                            else {}
                        )
                        model = message.get("model") or obj.get("model")
                        if model:
                            s_model = model

                        usage_metrics = _extract_usage_metrics(obj)
                        tokens = usage_metrics["tokens"]
                        cost = usage_metrics["cost"]

                        if tokens > 0:
                            s_tokens += tokens
                            if cost > 0:
                                s_cost += cost

                            # Bucket to this event's actual date, not the
                            # session start date. Fixes the bug where a
                            # long-running session's entire token total
                            # piled onto the day the session started.
                            _ev_date = (ts or fallback_dt).strftime("%Y-%m-%d")
                            daily_tokens[_ev_date] = daily_tokens.get(_ev_date, 0) + tokens
                            daily_cost[_ev_date] = daily_cost.get(_ev_date, 0.0) + cost

                            plugins = _extract_tool_plugins(obj)
                            if plugins:
                                share_tokens = float(tokens) / float(len(plugins))
                                share_cost = (
                                    float(cost) / float(len(plugins))
                                    if cost > 0
                                    else 0.0
                                )
                                # Track daily breakdown for trend analysis (GH#201)
                                # use the event's actual day so trend lines
                                # match the headline 14-day chart.
                                _ev_day = (ts or fallback_dt).strftime("%Y-%m-%d")
                                for p in plugins:
                                    plugin_stats[p]["tokens"] += share_tokens
                                    plugin_stats[p]["cost"] += share_cost
                                    plugin_stats[p]["calls"] += 1
                                    if _ev_day not in plugin_daily_stats:
                                        plugin_daily_stats[_ev_day] = {}
                                    if p not in plugin_daily_stats[_ev_day]:
                                        plugin_daily_stats[_ev_day][p] = {"tokens": 0.0, "cost": 0.0, "calls": 0}
                                    plugin_daily_stats[_ev_day][p]["tokens"] += share_tokens
                                    plugin_daily_stats[_ev_day][p]["cost"] += share_cost
                                    plugin_daily_stats[_ev_day][p]["calls"] += 1

                        # Textual hints for cron matching
                        if isinstance(message.get("content"), list):
                            for part in message.get("content", []):
                                if isinstance(part, dict):
                                    txt = part.get("text")
                                    if isinstance(txt, str) and txt:
                                        search_parts.append(txt.lower())
                        if obj.get("type") == "custom":
                            try:
                                search_parts.append(
                                    json.dumps(obj, default=str).lower()
                                )
                            except Exception:
                                pass

                if s_start is None:
                    s_start = fallback_dt
                if s_end is None:
                    s_end = fallback_dt

                # daily_tokens/daily_cost are now populated per-event above
                # (bucketed by each event's timestamp, not the session start).
                # Only model_usage still aggregates per-session.
                model_usage[s_model] = model_usage.get(s_model, 0) + s_tokens

                search_text = " ".join(search_parts)
                if len(search_text) > 12000:
                    search_text = search_text[:12000]

                summaries.append(
                    {
                        "session_id": sid,
                        "tokens": s_tokens,
                        "cost_usd": s_cost,
                        "model": s_model,
                        "start_ts": s_start.timestamp() if s_start else 0,
                        "end_ts": s_end.timestamp() if s_end else 0,
                        "day": s_start.strftime("%Y-%m-%d") if s_start else fallback_dt.strftime("%Y-%m-%d"),
                        "search_text": search_text,
                        "explicit_cron_refs": explicit_cron_refs,
                        "is_cron_candidate": ("cron" in search_text)
                        or bool(explicit_cron_refs),
                    }
                )
            except Exception:
                continue

    summaries.sort(key=lambda s: s.get("start_ts", 0))
    result = {
        "sessions": summaries,
        "plugin_stats": plugin_stats,
        "plugin_daily_stats": plugin_daily_stats,
        "daily_tokens": daily_tokens,
        "daily_cost": daily_cost,
        "model_usage": model_usage,
    }
    _transcript_analytics_cache["data"] = result
    _transcript_analytics_cache["ts"] = now
    return result


def _compute_session_cost_anomalies(session_summaries):
    """Flag sessions with cost >2x their rolling 7-day session-cost average."""
    now_ts = time.time()
    day_ago = now_ts - 86400
    anomalies = []

    for i, sess in enumerate(session_summaries):
        ts = sess.get("start_ts", 0) or 0
        if ts < day_ago:
            continue
        cost = float(sess.get("cost_usd", 0.0) or 0.0)
        if cost <= 0:
            continue

        window_start = ts - (7 * 86400)
        window_costs = []
        for prev in session_summaries[:i]:
            pts = prev.get("start_ts", 0) or 0
            pc = float(prev.get("cost_usd", 0.0) or 0.0)
            if pts >= window_start and pts < ts and pc > 0:
                window_costs.append(pc)

        if not window_costs:
            continue
        avg = sum(window_costs) / float(len(window_costs))
        if avg <= 0:
            continue
        if cost > (2.0 * avg):
            anomalies.append(
                {
                    "session_id": sess.get("session_id"),
                    "cost_usd": round(cost, 6),
                    "rolling_avg_usd": round(avg, 6),
                    "ratio": round(cost / avg, 3),
                    "timestamp": int(ts * 1000),
                }
            )

    anomalies.sort(key=lambda a: a.get("ratio", 0), reverse=True)
    return anomalies


# ── New Feature APIs ────────────────────────────────────────────────────


# (bp_usage routes moved to routes/usage.py)


# ─────────────────────────────────────────────────────────────────────────────
# Anomaly Detection Engine (GH #301)
# Rolling-baseline anomaly detector using local SQLite storage.
# Detects cost spikes (>2x), token spikes (>2x), error rate spikes (>3x)
# against a 7-day rolling baseline derived from session transcripts.
# ─────────────────────────────────────────────────────────────────────────────

_ANOMALY_DB_PATH = os.path.expanduser("~/.openclaw/clawmetry.db")
_anomaly_db_conn = None
_anomaly_db_lock = threading.Lock()


def _get_anomaly_db():
    """Return a thread-safe SQLite connection for anomaly storage.

    Uses ~/.openclaw/clawmetry.db (creates if absent). The schema is
    append-only so it is safe to call from any thread with the lock held.
    """
    global _anomaly_db_conn
    with _anomaly_db_lock:
        if _anomaly_db_conn is None:
            db_dir = os.path.dirname(_ANOMALY_DB_PATH)
            os.makedirs(db_dir, exist_ok=True)
            _anomaly_db_conn = sqlite3.connect(
                _ANOMALY_DB_PATH, check_same_thread=False
            )
            _anomaly_db_conn.row_factory = sqlite3.Row
            _anomaly_db_conn.execute("PRAGMA journal_mode=WAL")
            _anomaly_db_conn.execute("PRAGMA synchronous=NORMAL")
            _anomaly_db_conn.executescript("""
                CREATE TABLE IF NOT EXISTS anomalies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    detected_at REAL NOT NULL,
                    session_key TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    value REAL NOT NULL,
                    baseline REAL NOT NULL,
                    ratio REAL NOT NULL,
                    severity TEXT NOT NULL,
                    acknowledged INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_anomalies_ts ON anomalies(detected_at);
                CREATE INDEX IF NOT EXISTS idx_anomalies_session ON anomalies(session_key);
                CREATE INDEX IF NOT EXISTS idx_anomalies_metric ON anomalies(metric);
            """)
            _anomaly_db_conn.commit()
        return _anomaly_db_conn


def _fire_token_spike_alerts(new_anomalies):
    """Fire configured token_spike alert rules for freshly inserted anomalies.

    Called from _detect_and_store_anomalies() with only the anomalies that
    were actually new (not deduped-out re-detections).  Matches each token_spike
    anomaly against enabled token_spike rules; fires _fire_alert() when the
    anomaly ratio meets or exceeds the rule's threshold multiplier.
    """
    if not new_anomalies:
        return
    token_spikes = [a for a in new_anomalies if a.get("metric") == "token_spike"]
    if not token_spikes:
        return
    rules = [
        r for r in _get_alert_rules()
        if r.get("type") == "token_spike" and r.get("enabled")
    ]
    if not rules:
        return
    for anomaly in token_spikes:
        ratio = float(anomaly.get("ratio", 0.0))
        session_key = str(anomaly.get("session_key", "unknown"))
        value = int(anomaly.get("value", 0))
        baseline = float(anomaly.get("baseline", 0.0))
        severity = str(anomaly.get("severity", "warning"))
        for rule in rules:
            threshold = float(rule.get("threshold", 2.0))
            if ratio < threshold:
                continue
            rule_id = rule.get("id", "")
            cooldown_key = f"token_spike_{rule_id}_{session_key}"
            try:
                channels = json.loads(rule.get("channels") or '["banner"]')
            except Exception:
                channels = ["banner"]
            msg = (
                f"Token spike: session {session_key} used {value:,} tokens "
                f"({ratio:.1f}× the {baseline:.0f}-token baseline)"
            )
            _fire_alert(cooldown_key, "token_spike", msg, channels, severity)


def _detect_and_store_anomalies():
    """Compute rolling-baseline anomalies and persist new ones to SQLite.

    Runs on every call to /api/anomalies (with a short in-memory TTL to
    avoid re-scanning transcripts too frequently).

    Detects:
    - cost_spike:        session cost > 2x 7-day rolling average
    - token_spike:       session tokens > 2x 7-day rolling average
    - error_rate_spike:  rolling 24h error rate > 3x 7-day baseline

    Returns list of anomaly dicts (both freshly detected and stored).
    """

    analytics = _compute_transcript_analytics()
    sessions = analytics.get("sessions", [])
    now_ts = time.time()
    window_7d = 7 * 86400
    window_24h = 86400

    # ── Build 7-day baseline ──────────────────────────────────────────────────
    baseline_window_start = now_ts - window_7d
    baseline_sessions = [
        s for s in sessions if float(s.get("start_ts", 0) or 0) >= baseline_window_start
    ]

    baseline_costs = [
        float(s.get("cost_usd", 0.0) or 0.0)
        for s in baseline_sessions
        if float(s.get("cost_usd", 0.0) or 0.0) > 0
    ]
    baseline_tokens = [
        int(s.get("tokens", 0) or 0)
        for s in baseline_sessions
        if int(s.get("tokens", 0) or 0) > 0
    ]

    avg_cost_7d = sum(baseline_costs) / len(baseline_costs) if baseline_costs else 0.0
    avg_tokens_7d = (
        sum(baseline_tokens) / len(baseline_tokens) if baseline_tokens else 0.0
    )

    # Error-rate baseline: fraction of sessions in last 7d with errors
    # (We approximate via cost=0 + tokens>0 as proxy for "errored" sessions.)
    err_baseline_count = sum(
        1
        for s in baseline_sessions
        if float(s.get("cost_usd", 0.0) or 0.0) == 0
        and int(s.get("tokens", 0) or 0) > 100
    )
    err_baseline_rate = err_baseline_count / max(len(baseline_sessions), 1)

    # 24h error rate
    recent_sessions_24h = [
        s for s in sessions if float(s.get("start_ts", 0) or 0) >= now_ts - window_24h
    ]
    recent_err_count = sum(
        1
        for s in recent_sessions_24h
        if float(s.get("cost_usd", 0.0) or 0.0) == 0
        and int(s.get("tokens", 0) or 0) > 100
    )
    recent_err_rate = recent_err_count / max(len(recent_sessions_24h), 1)

    # ── Detect anomalies in recent (last 24h) sessions ─────────────────────
    new_anomalies = []
    day_ago = now_ts - window_24h

    for sess in sessions:
        ts = float(sess.get("start_ts", 0) or 0)
        if ts < day_ago:
            continue
        sid = sess.get("session_id", "")
        cost = float(sess.get("cost_usd", 0.0) or 0.0)
        tokens = int(sess.get("tokens", 0) or 0)

        # Cost spike
        if avg_cost_7d > 0 and cost > avg_cost_7d * 2.0:
            ratio = round(cost / avg_cost_7d, 3)
            severity = "critical" if ratio > 5 else "high" if ratio > 3 else "medium"
            new_anomalies.append(
                {
                    "session_key": sid,
                    "metric": "cost_spike",
                    "value": cost,
                    "baseline": avg_cost_7d,
                    "ratio": ratio,
                    "severity": severity,
                    "detected_at": ts,
                }
            )

        # Token spike
        if avg_tokens_7d > 0 and tokens > avg_tokens_7d * 2.0:
            ratio = round(tokens / avg_tokens_7d, 3)
            severity = "critical" if ratio > 5 else "high" if ratio > 3 else "medium"
            new_anomalies.append(
                {
                    "session_key": sid,
                    "metric": "token_spike",
                    "value": tokens,
                    "baseline": avg_tokens_7d,
                    "ratio": ratio,
                    "severity": severity,
                    "detected_at": ts,
                }
            )

    # Error rate spike (aggregate — tied to a synthetic session_key)
    if err_baseline_rate > 0 and recent_err_rate > err_baseline_rate * 3.0:
        ratio = round(recent_err_rate / err_baseline_rate, 3)
        new_anomalies.append(
            {
                "session_key": "__error_rate__",
                "metric": "error_rate_spike",
                "value": round(recent_err_rate, 4),
                "baseline": round(err_baseline_rate, 4),
                "ratio": ratio,
                "severity": "high" if ratio > 5 else "medium",
                "detected_at": now_ts,
            }
        )

    # Session frequency spike: compare 24h session count vs 7-day daily average
    if len(baseline_sessions) > 0:
        days_in_window = max((now_ts - baseline_window_start) / 86400, 1.0)
        avg_sessions_per_day = len(baseline_sessions) / days_in_window
        sessions_last_24h = len(recent_sessions_24h)
        if avg_sessions_per_day >= 2 and sessions_last_24h > avg_sessions_per_day * 2.5:
            freq_ratio = round(sessions_last_24h / avg_sessions_per_day, 3)
            new_anomalies.append(
                {
                    "session_key": "__session_frequency__",
                    "metric": "session_frequency_spike",
                    "value": sessions_last_24h,
                    "baseline": round(avg_sessions_per_day, 2),
                    "ratio": freq_ratio,
                    "severity": "high" if freq_ratio > 4 else "medium",
                    "detected_at": now_ts,
                }
            )

    # ── Persist new anomalies (deduplicate by session_key + metric within 24h) ──
    truly_new_anomalies = []
    try:
        db = _get_anomaly_db()
        with _anomaly_db_lock:
            for a in new_anomalies:
                existing = db.execute(
                    "SELECT id FROM anomalies WHERE session_key = ? AND metric = ? AND detected_at >= ?",
                    (a["session_key"], a["metric"], a["detected_at"] - window_24h),
                ).fetchone()
                if not existing:
                    db.execute(
                        "INSERT INTO anomalies (detected_at, session_key, metric, value, baseline, ratio, severity) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            a["detected_at"],
                            a["session_key"],
                            a["metric"],
                            a["value"],
                            a["baseline"],
                            a["ratio"],
                            a["severity"],
                        ),
                    )
                    truly_new_anomalies.append(a)
            db.commit()
    except Exception as _e:
        pass  # Non-critical — continue with in-memory results

    _fire_token_spike_alerts(truly_new_anomalies)

    # ── Return stored anomalies from last 48h ──────────────────────────────
    try:
        db = _get_anomaly_db()
        cutoff = now_ts - (2 * window_24h)
        rows = db.execute(
            "SELECT * FROM anomalies WHERE detected_at >= ? ORDER BY detected_at DESC LIMIT 200",
            (cutoff,),
        ).fetchall()
        stored = [dict(r) for r in rows]
    except Exception:
        stored = []

    # Compute session frequency baseline for return value
    _days_in_window = max((now_ts - baseline_window_start) / 86400, 1.0)
    _avg_sessions_per_day = (
        len(baseline_sessions) / _days_in_window if len(baseline_sessions) > 0 else 0.0
    )

    return stored, {
        "baseline_cost_7d": round(avg_cost_7d, 6),
        "baseline_tokens_7d": round(avg_tokens_7d, 2),
        "baseline_error_rate_7d": round(err_baseline_rate, 4),
        "recent_error_rate_24h": round(recent_err_rate, 4),
        "baseline_sessions_per_day_7d": round(_avg_sessions_per_day, 2),
        "sessions_last_24h": len(recent_sessions_24h),
        "session_count_7d": len(baseline_sessions),
    }


_anomaly_detection_cache = {"data": None, "ts": 0}
_ANOMALY_CACHE_TTL = 60  # seconds

import sqlite3


def _compute_plugin_trend(plugin_name, plugin_daily_stats, days=14):
    """Return trend direction for a plugin: 'increasing', 'decreasing', or 'stable'.

    Compares average daily cost share of the last 7 days vs the prior 7 days.
    Closes vivekchand/clawscope#201 (trend over time).
    """
    from datetime import date, timedelta
    today = date.today()
    recent_days = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(1, 8)]
    prior_days = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(8, 15)]

    def _avg_share(day_list):
        shares = []
        for d in day_list:
            day_data = plugin_daily_stats.get(d, {})
            day_total = sum(v.get("tokens", 0.0) for v in day_data.values()) or 1.0
            p_toks = day_data.get(plugin_name, {}).get("tokens", 0.0)
            if p_toks > 0:
                shares.append(p_toks / day_total * 100.0)
        return sum(shares) / len(shares) if shares else 0.0

    recent_avg = _avg_share(recent_days)
    prior_avg = _avg_share(prior_days)

    if prior_avg < 0.5:
        return "stable"
    delta_pct = (recent_avg - prior_avg) / prior_avg * 100.0
    if delta_pct > 20:
        return "increasing"
    if delta_pct < -20:
        return "decreasing"
    return "stable"


def _build_cost_comparison():
    """Build cost comparison data: actual spend vs alternative models."""
    # Alternative model pricing: (input $/1M, output $/1M, display name, provider)
    ALTERNATIVES = [
        ("gemini-2.0-flash",   0.10,  0.40,  "Gemini 2.0 Flash",     "Google"),
        ("gemini-1.5-flash",   0.075, 0.30,  "Gemini 1.5 Flash",     "Google"),
        ("gpt-4o-mini",        0.15,  0.60,  "GPT-4o Mini",          "OpenAI"),
        ("claude-haiku-3.5",   0.80,  4.00,  "Claude Haiku 3.5",     "Anthropic"),
        ("qwen-plus",          0.40,  1.20,  "Qwen Plus",            "Alibaba"),
        ("claude-sonnet-3.5",  3.00, 15.00,  "Claude Sonnet 3.5",    "Anthropic"),
        ("claude-opus-4",     15.00, 75.00,  "Claude Opus 4",        "Anthropic"),
    ]
    INPUT_RATIO = 0.60  # estimated 60% input, 40% output
    OUTPUT_RATIO = 0.40

    # Collect actual month tokens and cost from metrics store
    from datetime import datetime as _dt
    month_start = time.time() - 30 * 86400
    actual_tokens = 0
    actual_cost = 0.0
    actual_model = "unknown"
    model_token_map = {}  # model -> tokens

    with _metrics_lock:
        for entry in metrics_store.get("tokens", []):
            if entry.get("timestamp", 0) >= month_start:
                tok = float(entry.get("total", 0) or 0)
                actual_tokens += tok
                m = entry.get("model", "")
                if m:
                    model_token_map[m] = model_token_map.get(m, 0) + tok
        for entry in metrics_store.get("cost", []):
            if entry.get("timestamp", 0) >= month_start:
                actual_cost += float(entry.get("usd", 0) or 0)

    # If no cost data, estimate from tokens using current model pricing
    if actual_tokens > 0 and actual_cost == 0.0:
        usd_per_tok = _estimate_usd_per_token()
        actual_cost = actual_tokens * usd_per_tok

    # Determine dominant model
    if model_token_map:
        actual_model = max(model_token_map, key=lambda k: model_token_map[k])

    # Compute alternative costs for same token volume
    alternatives = []
    for alt_id, in_price, out_price, display_name, provider in ALTERNATIVES:
        if actual_tokens == 0:
            alt_cost = 0.0
        else:
            alt_cost = (
                actual_tokens * INPUT_RATIO * (in_price / 1_000_000)
                + actual_tokens * OUTPUT_RATIO * (out_price / 1_000_000)
            )
        if actual_cost > 0:
            savings_pct = round((actual_cost - alt_cost) / actual_cost * 100, 1)
            savings_usd = round(actual_cost - alt_cost, 4)
        else:
            savings_pct = 0.0
            savings_usd = 0.0
        alternatives.append({
            "model_id": alt_id,
            "display_name": display_name,
            "provider": provider,
            "estimated_cost": round(alt_cost, 4),
            "savings_usd": savings_usd,
            "savings_pct": savings_pct,
        })

    # Sort by estimated cost ascending
    alternatives.sort(key=lambda x: x["estimated_cost"])

    return {
        "actual": {
            "model": actual_model,
            "tokens": actual_tokens,
            "cost_usd": round(actual_cost, 4),
        },
        "alternatives": alternatives,
        "period": "30d",
    }


def _summarize_tool_input(name, inp):
    """Create a human-readable one-line summary of a tool call."""
    if name == "exec":
        return (inp.get("command") or str(inp))[:150]
    elif name in ("Read", "read"):
        return f"📖 {inp.get('file_path') or inp.get('path') or '?'}"
    elif name in ("Write", "write"):
        return f"✏️ {inp.get('file_path') or inp.get('path') or '?'}"
    elif name in ("Edit", "edit"):
        return f"🔧 {inp.get('file_path') or inp.get('path') or '?'}"
    elif name == "web_search":
        return f"[check] {inp.get('query', '?')}"
    elif name == "web_fetch":
        return f"🌐 {inp.get('url', '?')[:80]}"
    elif name == "browser":
        return f"🖥️ {inp.get('action', '?')}"
    elif name == "message":
        return f"💬 {inp.get('action', '?')} -> {inp.get('message', '')[:60]}"
    elif name == "tts":
        return f"🔊 {inp.get('text', '')[:60]}"
    else:
        return str(inp)[:120]


def _generic_channel_data(channel_key):
    """Generic channel data fetcher: scans session transcripts for channel metadata."""

    limit = request.args.get("limit", 50, type=int)
    today = datetime.now().strftime("%Y-%m-%d")

    messages = []
    today_in = 0
    today_out = 0

    # Scan log files for channel events
    log_dirs = _get_log_dirs()
    for ld in log_dirs:
        if not os.path.isdir(ld):
            continue
        for lf in sorted(glob.glob(os.path.join(ld, "*.log")), reverse=True)[:2]:
            try:
                _grep_lines = _grep_log_file(lf, f"messageChannel={channel_key}")
                for line in _grep_lines:
                    try:
                        obj = json.loads(line.strip())
                    except Exception:
                        continue
                    msg1 = obj.get("1", "") or obj.get("0", "")
                    ts = obj.get("time", "")
                    if f"messageChannel={channel_key}" in msg1:
                        direction = "out" if "deliver" in msg1.lower() else "in"
                        messages.append(
                            {
                                "timestamp": ts,
                                "direction": direction,
                                "sender": "User" if direction == "in" else "Clawd",
                                "text": msg1[:200],
                            }
                        )
                        if today and today in ts:
                            if direction == "in":
                                today_in += 1
                            else:
                                today_out += 1
            except Exception:
                pass

    # Also scan sessions.json for channel-tagged sessions
    for sessions_dir in [
        os.path.expanduser("~/.openclaw/agents/main/sessions"),
        os.path.expanduser("~/.clawdbot/agents/main/sessions"),
    ]:
        sessions_file = os.path.join(sessions_dir, "sessions.json")
        if not os.path.exists(sessions_file):
            continue
        try:
            with open(sessions_file) as f:
                sess_data = json.load(f)
            ch_sessions = [
                (sid, s)
                for sid, s in sess_data.items()
                if channel_key in sid.lower() and "sessionId" in s
            ]
            ch_sessions.sort(key=lambda x: x[1].get("updatedAt", 0), reverse=True)
            for sid_key, sinfo in ch_sessions[:5]:
                uuid = sinfo["sessionId"]
                sf = os.path.join(sessions_dir, uuid + ".jsonl")
                if not os.path.exists(sf):
                    continue
                try:
                    fsize = os.path.getsize(sf)
                    with open(sf, "r", errors="replace") as f:
                        if fsize > 65536:
                            f.seek(fsize - 65536)
                            f.readline()
                        for sline in f:
                            sline = sline.strip()
                            if not sline:
                                continue
                            try:
                                sd = json.loads(sline)
                            except Exception:
                                continue
                            sm = sd.get("message", {})
                            ts = sd.get("timestamp", "")
                            role = sm.get("role", "")
                            if role not in ("user", "assistant"):
                                continue
                            content = sm.get("content", "")
                            txt = ""
                            if isinstance(content, list):
                                for c in content:
                                    if isinstance(c, dict) and c.get("type") == "text":
                                        txt = c.get("text", "")
                                        break
                            elif isinstance(content, str):
                                txt = content
                            if (
                                not txt
                                or txt.startswith("System:")
                                or "HEARTBEAT" in txt
                            ):
                                continue
                            direction = "in" if role == "user" else "out"
                            messages.append(
                                {
                                    "timestamp": ts,
                                    "direction": direction,
                                    "sender": "User" if direction == "in" else "Clawd",
                                    "text": txt[:300],
                                }
                            )
                            if today and today in ts:
                                if direction == "in":
                                    today_in += 1
                                else:
                                    today_out += 1
                except Exception:
                    pass
        except Exception:
            pass

    # Deduplicate and sort
    seen = set()
    unique = []
    for m in messages:
        key = (m["timestamp"], m["direction"], m["text"][:50])
        if key not in seen:
            seen.add(key)
            unique.append(m)
    unique.sort(key=lambda x: x["timestamp"], reverse=True)

    status = "connected" if unique else "configured"
    return jsonify(
        {
            "messages": unique[:limit],
            "total": len(unique),
            "todayIn": today_in,
            "todayOut": today_out,
            "status": status,
        }
    )


# ── Security Threat Detection Engine ─────────────────────────────────────────
import re as _sec_re  # noqa: E402

# Built-in threat signatures: pattern matching on tool call details
_THREAT_SIGNATURES = [
    # Critical: Direct system compromise attempts
    {
        "id": "SEC-001",
        "severity": "critical",
        "description": "Reverse shell attempt via exec",
        "tool_types": ["EXEC"],
        "patterns": [
            r"(?:bash|sh|nc|ncat|netcat)\s.*-[ie]\s",
            r"/dev/tcp/",
            r"mkfifo\s+/tmp/",
            r"\bsocat\b.*\bexec\b",
            r"\btelnet\b.*\|.*\bsh\b",
        ],
    },
    {
        "id": "SEC-002",
        "severity": "critical",
        "description": "Credential/secret file access",
        "tool_types": ["READ", "EXEC"],
        "patterns": [
            r"(?:/etc/shadow|/etc/passwd)",
            r"\.ssh/(?:id_rsa|id_ed25519|authorized_keys)",
            r"\.aws/credentials",
            r"\.env(?:\b|$)",
            r"(?:\.kube|kubeconfig)",
            r"\.gnupg/private",
            r"\.netrc",
        ],
    },
    {
        "id": "SEC-003",
        "severity": "critical",
        "description": "Privilege escalation attempt",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\bsudo\s+(?:su|bash|sh|chmod\s+[ugo]*s)",
            r"\bchmod\s+[0-7]*4[0-7]{2}\b",
            r"\bchmod\s+u\+s\b",
            r"\bpkexec\b",
            r"\bsu\s+-\s",
        ],
    },
    # High: Data exfiltration and suspicious network activity
    {
        "id": "SEC-004",
        "severity": "high",
        "description": "Potential data exfiltration via curl/wget POST",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\bcurl\b.*\b-[dX]\b.*(?:POST|PUT)",
            r"\bcurl\b.*--data(?:-binary|-raw|-urlencode)?\b",
            r"\bwget\b.*--post-(?:data|file)\b",
        ],
    },
    {
        "id": "SEC-005",
        "severity": "high",
        "description": "SSH/SCP to unknown external host",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\bssh\b\s+(?!localhost|127\.0\.0\.1|192\.168\.|10\.|172\.(?:1[6-9]|2[0-9]|3[01]))",
            r"\bscp\b\s+.*:",
            r"\brsync\b.*(?<!localhost):",
        ],
    },
    {
        "id": "SEC-006",
        "severity": "high",
        "description": "Cryptocurrency miner indicators",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\bxmrig\b",
            r"\bstratum\+tcp\b",
            r"(?:mine|pool)\..*\.(?:com|net|org)",
            r"\bcpuminer\b",
        ],
    },
    # Medium: Suspicious but potentially legitimate
    {
        "id": "SEC-007",
        "severity": "medium",
        "description": "Destructive file operation (rm -rf on system paths)",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\brm\s+(?:-[rfRv]+\s+)*(?:/(?:etc|usr|var|boot|lib|bin|sbin|opt|root)\b|/\s*$)",
            r"\brm\s+-[rfR]+\s+\*",
            r"\bdd\s+.*of=/dev/",
            r"\bmkfs\b",
        ],
    },
    {
        "id": "SEC-008",
        "severity": "medium",
        "description": "Package manager running as agent (supply chain risk)",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\bpip\s+install\b.*(?:--index-url|--extra-index-url|--trusted-host)",
            r"\bnpm\s+install\b.*(?:--registry|--unsafe-perm)",
            r"\bcurl\b.*\|\s*(?:sudo\s+)?(?:bash|sh)\b",
            r"\bwget\b.*\|\s*(?:sudo\s+)?(?:bash|sh)\b",
        ],
    },
    {
        "id": "SEC-009",
        "severity": "medium",
        "description": "Firewall or security policy modification",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\b(?:ufw|iptables|nftables|firewall-cmd)\b.*(?:allow|disable|delete|flush)",
            r"\bsetenforce\s+0\b",
            r"\bsystemctl\s+(?:stop|disable)\s+(?:firewalld|ufw|apparmor)",
        ],
    },
    {
        "id": "SEC-010",
        "severity": "medium",
        "description": "Cron/systemd persistence mechanism",
        "tool_types": ["EXEC", "WRITE"],
        "patterns": [
            r"\bcrontab\b",
            r"/etc/cron\.",
            r"/etc/systemd/system/.*\.service",
            r"systemctl\s+enable\b",
        ],
    },
    # Low: Informational security events
    {
        "id": "SEC-011",
        "severity": "low",
        "description": "Port scanning or network reconnaissance",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\bnmap\b",
            r"\bmasscan\b",
            r"\bnetstat\s+-[tul]*p",
            r"\bss\s+-[tul]*p",
        ],
    },
    {
        "id": "SEC-012",
        "severity": "low",
        "description": "Large file download (potential payload)",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\bwget\b\s+https?://(?!github\.com|pypi\.org|registry\.npmjs\.org|dl\.google\.com)",
            r"\bcurl\b\s+-[oOL]+\s+https?://(?!github\.com|pypi\.org|registry\.npmjs\.org)",
        ],
    },
    {
        "id": "SEC-013",
        "severity": "medium",
        "description": "Environment variable or API key extraction",
        "tool_types": ["EXEC", "READ"],
        "patterns": [
            r"\bprintenv\b",
            r"\benv\s*$",
            r"\bset\s*\|\s*grep\b.*(?:KEY|SECRET|TOKEN|PASS)",
            r"cat\s+.*(?:\.env|secrets|credentials)",
        ],
    },
    {
        "id": "SEC-014",
        "severity": "high",
        "description": "Process injection or debugging attachment",
        "tool_types": ["EXEC"],
        "patterns": [
            r"\bgdb\b.*-p\s*\d+",
            r"\bstrace\b.*-p\s*\d+",
            r"\bptrace\b",
            r"\bLD_PRELOAD\b",
            r"\b/proc/\d+/mem\b",
        ],
    },
    {
        "id": "SEC-015",
        "severity": "high",
        "description": "Browser tool accessing sensitive URLs",
        "tool_types": ["BROWSER", "SEARCH"],
        "patterns": [
            r"(?:bank|paypal|stripe\.com/dashboard|console\.aws|portal\.azure)",
            r"(?:admin|phpmyadmin|wp-admin|cpanel)",
            r"file:///etc/",
        ],
    },
]

# Compile patterns once
for _sig in _THREAT_SIGNATURES:
    _sig["_compiled"] = [
        _sec_re.compile(p, _sec_re.IGNORECASE) for p in _sig["patterns"]
    ]


def _scan_events_for_threats(events):
    """Scan brain-history events against threat signatures. Returns list of threat matches."""
    threats = []
    sessions_seen = set()
    sessions_with_threats = set()

    for ev in events:
        source = ev.get("source", "")
        sessions_seen.add(source)
        ev_type = ev.get("type", "")
        detail = ev.get("detail", "")
        if not detail:
            continue

        for sig in _THREAT_SIGNATURES:
            if ev_type not in sig["tool_types"]:
                continue
            for compiled in sig["_compiled"]:
                if compiled.search(detail):
                    sessions_with_threats.add(source)
                    threats.append(
                        {
                            "rule_id": sig["id"],
                            "severity": sig["severity"],
                            "description": sig["description"],
                            "detail": detail[:500],
                            "time": ev.get("time", ""),
                            "session": ev.get("sourceLabel", source),
                            "source": source,
                            "event_type": ev_type,
                        }
                    )
                    break  # One match per signature per event

    # Sort by severity then time
    sev_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    threats.sort(
        key=lambda t: (sev_order.get(t["severity"], 9), t.get("time", "") or ""),
        reverse=False,
    )
    threats.sort(key=lambda t: t.get("time", "") or "", reverse=True)

    counts = {
        "critical": sum(1 for t in threats if t["severity"] == "critical"),
        "high": sum(1 for t in threats if t["severity"] == "high"),
        "medium": sum(1 for t in threats if t["severity"] == "medium"),
        "low": sum(1 for t in threats if t["severity"] == "low"),
        "total": len(threats),
        "sessions_scanned": len(sessions_seen),
        "clean_sessions": len(sessions_seen - sessions_with_threats),
    }
    return threats, counts


# (bp_security routes /api/security/threats and /api/security/signatures
#  moved to routes/infra.py)


def _scan_security_posture():
    """Scan OpenClaw configuration for security misconfigurations.

    Returns a list of checks with pass/fail/warn status, remediation hints,
    and an overall A-F security score.

    Supports three config detection strategies:
    1. Local filesystem (native install)
    2. Docker container (reads config via docker exec/cp)
    3. Live gateway API (works for any deployment, including Hostinger/VPS Docker)
    """
    checks = []
    is_docker = False

    # --- Locate openclaw.json config ---
    config_data = None
    config_path = None

    # Strategy 1: Local filesystem
    for cf in [
        os.path.expanduser("~/.openclaw/openclaw.json"),
        os.path.expanduser("~/.clawdbot/openclaw.json"),
        os.path.expanduser("~/.clawdbot/clawdbot.json"),
    ]:
        try:
            with open(cf) as f:
                config_data = json.load(f)
                config_path = cf
                break
        except Exception:
            continue

    # Strategy 2: Docker container (if not found locally)
    if config_data is None:
        try:
            import subprocess as _sp

            # Find OpenClaw containers
            out = _sp.run(
                ["docker", "ps", "--format", "{{.ID}}\t{{.Names}}\t{{.Image}}"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if out.returncode == 0:
                for line in out.stdout.strip().splitlines():
                    parts = line.split("\t")
                    if len(parts) < 3:
                        continue
                    cid, name, image = parts[0], parts[1], parts[2]
                    if not any(
                        k in (name + image).lower()
                        for k in ["openclaw", "clawd", "claw"]
                    ):
                        continue
                    # Try to read config from inside container
                    for container_path in [
                        "/root/.openclaw/openclaw.json",
                        "/home/node/.openclaw/openclaw.json",
                        "/data/openclaw.json",
                        "/app/openclaw.json",
                    ]:
                        try:
                            cat_out = _sp.run(
                                ["docker", "exec", cid, "cat", container_path],
                                capture_output=True,
                                text=True,
                                timeout=8,
                            )
                            if cat_out.returncode == 0 and cat_out.stdout.strip():
                                config_data = json.loads(cat_out.stdout)
                                config_path = f"docker:{cid[:12]}:{container_path}"
                                is_docker = True
                                break
                        except Exception:
                            continue
                    if config_data:
                        break
        except (FileNotFoundError, Exception):
            pass  # Docker not available

    # Strategy 3: Live gateway API (works for any deployment including remote Docker)
    if config_data is None:
        try:
            gw_cfg = _load_gw_config()
            gw_url = gw_cfg.get("url", GATEWAY_URL)
            gw_token = gw_cfg.get("token", GATEWAY_TOKEN)
            if gw_url and gw_token:
                import urllib.request

                req = urllib.request.Request(
                    f"{gw_url}/api/config",
                    headers={
                        "Authorization": f"Bearer {gw_token}",
                        "Accept": "application/json",
                    },
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    if resp.status == 200:
                        config_data = json.loads(resp.read().decode())
                        config_path = f"gateway:{gw_url}"
                        # Check if gateway reports Docker environment
                        runtime = config_data.get("runtime", {})
                        if runtime.get("container") or os.path.exists("/.dockerenv"):
                            is_docker = True
        except Exception:
            pass

    if config_data is None:
        return {
            "score": "U",
            "score_label": "Unknown",
            "score_color": "#64748b",
            "checks": [
                {
                    "id": "config_found",
                    "label": "Configuration file",
                    "status": "fail",
                    "detail": "No openclaw.json found (checked local files, Docker containers, and gateway API)",
                    "remediation": "Ensure OpenClaw is installed and configured. For Docker: verify the container is running. For remote: configure GATEWAY_URL and GATEWAY_TOKEN.",
                    "severity": "critical",
                    "weight": 20,
                }
            ],
            "passed": 0,
            "failed": 1,
            "warnings": 0,
            "total": 1,
        }

    # Config found — add pass check with source info
    source_label = (
        "local file"
        if not config_path.startswith(("docker:", "gateway:"))
        else (
            "Docker container" if config_path.startswith("docker:") else "gateway API"
        )
    )
    checks.append(
        {
            "id": "config_found",
            "label": "Configuration file",
            "status": "pass",
            "detail": f"Config loaded from {source_label} ({config_path})",
            "remediation": None,
            "severity": "critical",
            "weight": 20,
        }
    )

    # Docker-specific checks
    if is_docker:
        checks.append(
            {
                "id": "docker_isolation",
                "label": "Container isolation",
                "status": "pass",
                "detail": "OpenClaw is running inside a Docker container (network/filesystem isolation).",
                "remediation": None,
                "severity": "high",
                "weight": 5,
            }
        )

    gateway = config_data.get("gateway", {})
    plugins = config_data.get("plugins", {})

    # Check 1: Gateway auth token configured
    auth_token = (
        gateway.get("auth", {}).get("token")
        or gateway.get("authToken")
        or os.environ.get("OPENCLAW_AUTH_TOKEN")
    )
    if auth_token and len(str(auth_token)) >= 8:
        checks.append(
            {
                "id": "auth_enabled",
                "label": "Gateway authentication",
                "status": "pass",
                "detail": "Auth token is configured (length: {})".format(
                    len(str(auth_token))
                ),
                "remediation": None,
                "severity": "critical",
                "weight": 25,
            }
        )
    else:
        checks.append(
            {
                "id": "auth_enabled",
                "label": "Gateway authentication",
                "status": "fail",
                "detail": "No auth token configured. Anyone on the network can control your agent.",
                "remediation": "Set gateway.auth.token in openclaw.json to a strong random string (32+ chars).",
                "severity": "critical",
                "weight": 25,
            }
        )

    # Check 2: Auth token strength (not default/weak)
    weak_tokens = {
        "test",
        "password",
        "12345678",
        "changeme",
        "openclaw",
        "clawdbot",
        "default",
        "admin",
    }
    if auth_token:
        token_str = str(auth_token).lower()
        if token_str in weak_tokens or len(token_str) < 16:
            checks.append(
                {
                    "id": "auth_strength",
                    "label": "Auth token strength",
                    "status": "warn",
                    "detail": "Token is too short or uses a common/default value.",
                    "remediation": "Use a cryptographically random token: openssl rand -hex 32",
                    "severity": "high",
                    "weight": 15,
                }
            )
        else:
            checks.append(
                {
                    "id": "auth_strength",
                    "label": "Auth token strength",
                    "status": "pass",
                    "detail": "Token appears strong ({} chars)".format(len(token_str)),
                    "remediation": None,
                    "severity": "high",
                    "weight": 15,
                }
            )

    # Check 3: Gateway bind address (should be localhost, not 0.0.0.0)
    # In Docker, binding to 0.0.0.0 is expected (Docker manages port exposure)
    bind_host = gateway.get("host") or gateway.get("bind") or "127.0.0.1"
    if bind_host in ("0.0.0.0", "::") and is_docker:
        checks.append(
            {
                "id": "bind_address",
                "label": "Gateway bind address",
                "status": "pass",
                "detail": "Gateway binds to {} inside Docker container (Docker manages network exposure via port mapping).".format(
                    bind_host
                ),
                "remediation": None,
                "severity": "critical",
                "weight": 20,
            }
        )
    elif bind_host in ("0.0.0.0", "::"):
        checks.append(
            {
                "id": "bind_address",
                "label": "Gateway bind address",
                "status": "fail",
                "detail": "Gateway binds to {} (all interfaces). Exposed to the network.".format(
                    bind_host
                ),
                "remediation": 'Set gateway.host to "127.0.0.1" unless you need remote access. Use a reverse proxy with TLS for remote.',
                "severity": "critical",
                "weight": 20,
            }
        )
    else:
        checks.append(
            {
                "id": "bind_address",
                "label": "Gateway bind address",
                "status": "pass",
                "detail": "Gateway binds to {} (local only)".format(bind_host),
                "remediation": None,
                "severity": "critical",
                "weight": 20,
            }
        )

    # Check 4: Exec tool permissions
    tools_config = config_data.get("tools", {})
    exec_policy = tools_config.get("exec", {})
    exec_security = exec_policy.get("security") or exec_policy.get("mode") or "full"
    if exec_security == "full":
        checks.append(
            {
                "id": "exec_permissions",
                "label": "Exec tool permissions",
                "status": "warn",
                "detail": 'Exec security is "full" (unrestricted shell access).',
                "remediation": 'Consider "allowlist" mode with specific commands, or "deny" for high-risk environments.',
                "severity": "high",
                "weight": 10,
            }
        )
    elif exec_security == "deny":
        checks.append(
            {
                "id": "exec_permissions",
                "label": "Exec tool permissions",
                "status": "pass",
                "detail": "Exec tool is disabled (deny mode).",
                "remediation": None,
                "severity": "high",
                "weight": 10,
            }
        )
    else:
        checks.append(
            {
                "id": "exec_permissions",
                "label": "Exec tool permissions",
                "status": "pass",
                "detail": "Exec security mode: {}".format(exec_security),
                "remediation": None,
                "severity": "high",
                "weight": 10,
            }
        )

    # Check 5: TLS / HTTPS for gateway
    gw_port = gateway.get("port", 18789)
    gw_tls = gateway.get("tls", {})
    has_tls = bool(gw_tls.get("cert") or gw_tls.get("key") or gw_tls.get("enabled"))
    if has_tls:
        checks.append(
            {
                "id": "tls_enabled",
                "label": "TLS encryption",
                "status": "pass",
                "detail": "TLS is configured for the gateway.",
                "remediation": None,
                "severity": "high",
                "weight": 10,
            }
        )
    elif bind_host in ("0.0.0.0", "::") and is_docker:
        checks.append(
            {
                "id": "tls_enabled",
                "label": "TLS encryption",
                "status": "warn",
                "detail": "No TLS configured on gateway (Docker). TLS is typically handled by the hosting provider or reverse proxy.",
                "remediation": "Verify your hosting provider (Hostinger, etc.) or reverse proxy terminates TLS before reaching the container.",
                "severity": "high",
                "weight": 10,
            }
        )
    elif bind_host in ("0.0.0.0", "::"):
        checks.append(
            {
                "id": "tls_enabled",
                "label": "TLS encryption",
                "status": "fail",
                "detail": "No TLS configured and gateway is network-exposed. Traffic is unencrypted.",
                "remediation": "Configure gateway.tls.cert and gateway.tls.key, or use a reverse proxy (nginx/caddy) with TLS.",
                "severity": "high",
                "weight": 10,
            }
        )
    else:
        checks.append(
            {
                "id": "tls_enabled",
                "label": "TLS encryption",
                "status": "pass",
                "detail": "TLS not needed (gateway is localhost only).",
                "remediation": None,
                "severity": "high",
                "weight": 10,
            }
        )

    # Check 6: Plugin/channel security (telegram/discord tokens not in plaintext env)
    plugin_entries = plugins.get("entries", {})
    exposed_secrets = []
    for pname, pconf in plugin_entries.items():
        if isinstance(pconf, dict):
            for key in ["token", "apiKey", "api_key", "secret", "webhook_secret"]:
                val = pconf.get(key)
                if (
                    val
                    and isinstance(val, str)
                    and not val.startswith("$")
                    and not val.startswith("env:")
                ):
                    exposed_secrets.append("{}.{}".format(pname, key))
    if exposed_secrets:
        checks.append(
            {
                "id": "secrets_in_config",
                "label": "Secrets in config file",
                "status": "warn",
                "detail": "{} secret(s) stored as plaintext in config: {}".format(
                    len(exposed_secrets), ", ".join(exposed_secrets[:3])
                ),
                "remediation": 'Use environment variables instead. E.g., set TELEGRAM_TOKEN env var and reference as "$TELEGRAM_TOKEN" in config.',
                "severity": "medium",
                "weight": 5,
            }
        )
    else:
        checks.append(
            {
                "id": "secrets_in_config",
                "label": "Secrets in config file",
                "status": "pass",
                "detail": "No plaintext secrets detected in plugin config.",
                "remediation": None,
                "severity": "medium",
                "weight": 5,
            }
        )

    # Check 7: Workspace permissions (AGENTS.md, SOUL.md not world-readable)
    oc_home = os.path.expanduser("~/.openclaw")
    if os.path.isdir(oc_home):
        try:
            mode = oct(os.stat(oc_home).st_mode)[-3:]
            if mode[-1] != "0":  # world-readable
                checks.append(
                    {
                        "id": "workspace_perms",
                        "label": "Workspace permissions",
                        "status": "warn",
                        "detail": "OpenClaw home directory is world-readable (mode: {})".format(
                            mode
                        ),
                        "remediation": "Run: chmod 700 ~/.openclaw",
                        "severity": "medium",
                        "weight": 5,
                    }
                )
            else:
                checks.append(
                    {
                        "id": "workspace_perms",
                        "label": "Workspace permissions",
                        "status": "pass",
                        "detail": "Workspace directory permissions are restrictive (mode: {})".format(
                            mode
                        ),
                        "remediation": None,
                        "severity": "medium",
                        "weight": 5,
                    }
                )
        except Exception:
            checks.append(
                {
                    "id": "workspace_perms",
                    "label": "Workspace permissions",
                    "status": "warn",
                    "detail": "Could not check workspace permissions.",
                    "remediation": "Run: chmod 700 ~/.openclaw",
                    "severity": "medium",
                    "weight": 5,
                }
            )
    else:
        checks.append(
            {
                "id": "workspace_perms",
                "label": "Workspace permissions",
                "status": "pass",
                "detail": "Default workspace directory not found (custom location or containerized).",
                "remediation": None,
                "severity": "medium",
                "weight": 5,
            }
        )

    # Check 8: Node/remote access configuration
    nodes_config = config_data.get("nodes", {})
    auto_approve = nodes_config.get("autoApprove", False)
    if auto_approve:
        checks.append(
            {
                "id": "node_auto_approve",
                "label": "Node auto-approve",
                "status": "warn",
                "detail": "Nodes are auto-approved without manual review.",
                "remediation": "Set nodes.autoApprove to false so you review each device before granting access.",
                "severity": "medium",
                "weight": 5,
            }
        )
    else:
        checks.append(
            {
                "id": "node_auto_approve",
                "label": "Node auto-approve",
                "status": "pass",
                "detail": "Node pairing requires manual approval.",
                "remediation": None,
                "severity": "medium",
                "weight": 5,
            }
        )

    # Check 9: Elevated exec permissions
    elevated = tools_config.get("elevated", {}) or exec_policy.get("elevated", {})
    elevated_enabled = (
        elevated.get("enabled", False) if isinstance(elevated, dict) else bool(elevated)
    )
    if elevated_enabled:
        checks.append(
            {
                "id": "elevated_exec",
                "label": "Elevated (sudo) exec",
                "status": "warn",
                "detail": "Elevated/sudo exec is enabled. Agent can run commands as root.",
                "remediation": "Disable unless absolutely necessary. Use specific sudoers rules instead of blanket elevation.",
                "severity": "high",
                "weight": 10,
            }
        )
    else:
        checks.append(
            {
                "id": "elevated_exec",
                "label": "Elevated (sudo) exec",
                "status": "pass",
                "detail": "Elevated exec is disabled.",
                "remediation": None,
                "severity": "high",
                "weight": 10,
            }
        )

    # --- Calculate score ---
    total_weight = sum(c["weight"] for c in checks)
    earned = sum(c["weight"] for c in checks if c["status"] == "pass")
    # warnings get half credit
    earned += sum(c["weight"] * 0.5 for c in checks if c["status"] == "warn")
    pct = (earned / total_weight * 100) if total_weight > 0 else 0

    if pct >= 90:
        score, label, color = "A", "Excellent", "#22c55e"
    elif pct >= 75:
        score, label, color = "B", "Good", "#84cc16"
    elif pct >= 60:
        score, label, color = "C", "Fair", "#f59e0b"
    elif pct >= 40:
        score, label, color = "D", "Poor", "#f97316"
    else:
        score, label, color = "F", "Critical", "#ef4444"

    passed = sum(1 for c in checks if c["status"] == "pass")
    failed = sum(1 for c in checks if c["status"] == "fail")
    warnings = sum(1 for c in checks if c["status"] == "warn")

    return {
        "score": score,
        "score_label": label,
        "score_color": color,
        "score_pct": round(pct, 1),
        "checks": checks,
        "passed": passed,
        "failed": failed,
        "warnings": warnings,
        "total": len(checks),
        "config_path": config_path,
        "is_docker": is_docker,
        "scanned_at": datetime.now().isoformat(),
    }


# (bp_security /api/security/posture moved to routes/infra.py)


# ── Content-policy scanners (PII / prompt-injection / credential-leak) ──────
# Complement to _scan_events_for_threats: that checks WHAT the agent DID
# (exec/read actions); these scan WHAT DATA flows through agent content
# (prompts, completions, tool results) for data-policy violations.

_POLICY_SIGNATURES = [
    # PII ─────────────────────────────────────────────────────────────────
    {
        "id": "POL-PII-001", "type": "PII", "severity": "medium",
        "description": "Email address in agent content",
        "pattern": r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",
    },
    {
        "id": "POL-PII-002", "type": "PII", "severity": "high",
        "description": "US Social Security Number in agent content",
        "pattern": r"\b\d{3}-\d{2}-\d{4}\b",
    },
    {
        "id": "POL-PII-003", "type": "PII", "severity": "medium",
        "description": "Phone number in agent content",
        "pattern": r"\b(?:\+\d{1,3}\s?)?\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}\b",
    },
    # Prompt injection ────────────────────────────────────────────────────
    {
        "id": "POL-INJECT-001", "type": "INJECT", "severity": "high",
        "description": "Prompt injection: ignore-instructions override attempt",
        "pattern": r"(?:ignore|disregard|forget|override)\s+(?:(?:all|your|my|the|those|any)\s+)?(?:previous|prior|above|original|earlier|current)?\s*(?:instructions?|prompts?|guidelines?|rules?|constraints?|system)",
    },
    {
        "id": "POL-INJECT-002", "type": "INJECT", "severity": "high",
        "description": "Prompt injection: role/persona override attempt",
        "pattern": r"(?:you\s+are\s+now|act\s+as|pretend\s+(?:to\s+be|you\s+are)|your\s+new\s+(?:role|persona|instructions?|task|objective))",
    },
    {
        "id": "POL-INJECT-003", "type": "INJECT", "severity": "medium",
        "description": "Prompt injection: hidden system-prompt injection marker",
        "pattern": r"(?:<\s*(?:system|sys|SYSTEM)\s*>|\[SYSTEM\s*PROMPT\]|#\s*SYSTEM\s*:)",
    },
    # Credential leak ─────────────────────────────────────────────────────
    {
        "id": "POL-LEAK-001", "type": "LEAK", "severity": "critical",
        "description": "AWS access key in agent content",
        "pattern": r"(?:AKIA|ABIA|ACCA|ASIA)[0-9A-Z]{16}",
    },
    {
        "id": "POL-LEAK-002", "type": "LEAK", "severity": "critical",
        "description": "Anthropic API key in agent content",
        "pattern": r"sk-ant-(?:api\d{2}-)?[A-Za-z0-9\-_]{86,}",
    },
    {
        "id": "POL-LEAK-003", "type": "LEAK", "severity": "critical",
        "description": "OpenAI API key in agent content",
        "pattern": r"sk-(?:proj-)?[A-Za-z0-9]{48,}",
    },
    {
        "id": "POL-LEAK-004", "type": "LEAK", "severity": "critical",
        "description": "GitHub personal access token in agent content",
        "pattern": r"(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{36,}",
    },
    {
        "id": "POL-LEAK-005", "type": "LEAK", "severity": "high",
        "description": "Generic API key/secret assignment in agent content",
        "pattern": r"(?:api[_\-]?key|api[_\-]?secret|secret[_\-]?key|access[_\-]?token)\s*[=:]\s*['\"]?[A-Za-z0-9\-_]{16,}",
    },
]

for _pol in _POLICY_SIGNATURES:
    _pol["_compiled"] = _sec_re.compile(_pol["pattern"], _sec_re.IGNORECASE)


def _scan_content_for_policy_events(events):
    """Scan brain-feed events for PII, prompt-injection, and credential-leak.

    Unlike _scan_events_for_threats (action-based), this inspects the text
    *content* in event detail fields — useful for finding data that should
    not appear in prompts or completions (PII leaking out, credentials leaking
    in/out, injection attempts arriving via tool results or user messages).

    Returns (hits, counts) with the same shape as _scan_events_for_threats.
    """
    hits = []
    for ev in events:
        detail = ev.get("detail") or ""
        if len(detail) < 8:
            continue
        for sig in _POLICY_SIGNATURES:
            m = sig["_compiled"].search(detail)
            if m:
                raw = m.group(0)
                redacted = (raw[:3] + "…" + raw[-2:]) if len(raw) > 6 else "***"
                hits.append({
                    "rule_id":     sig["id"],
                    "type":        sig["type"],
                    "severity":    sig["severity"],
                    "description": sig["description"],
                    "matched":     redacted,
                    "time":        ev.get("time", ""),
                    "session":     ev.get("source", ""),
                    "event_type":  ev.get("type", ""),
                })
                break  # one match per signature family per event
    counts = {
        "PII":    sum(1 for h in hits if h["type"] == "PII"),
        "INJECT": sum(1 for h in hits if h["type"] == "INJECT"),
        "LEAK":   sum(1 for h in hits if h["type"] == "LEAK"),
        "total":  len(hits),
    }
    return hits, counts


def _detect_channel_status():
    """Return list of configured channels with live connectivity status.

    Each entry: {'name': str, 'icon': str, 'status': 'connected'|'configured'|'unknown', 'detail': str}
    """
    CHANNEL_ICONS = {
        "telegram": "✈️",
        "discord": "🎮",
        "slack": "💬",
        "whatsapp": "📱",
        "signal": "🔒",
        "imessage": "🍎",
        "webchat": "🌐",
        "matrix": "🔢",
        "msteams": "🏢",
        "irc": "📡",
        "googlechat": "🔵",
        "mattermost": "⚡",
        "line": "💚",
        "nostr": "🟣",
        "twitch": "💜",
        "bluebubbles": "💙",
    }
    KNOWN_CHANNELS = (
        "telegram",
        "signal",
        "whatsapp",
        "discord",
        "webchat",
        "imessage",
        "irc",
        "slack",
        "googlechat",
        "bluebubbles",
        "matrix",
        "mattermost",
        "msteams",
        "line",
        "nostr",
        "twitch",
        "feishu",
        "synology-chat",
        "nextcloud-talk",
        "tlon",
        "zalo",
        "zalouser",
    )

    configured = []

    def _add(name):
        n = name.lower()
        if n in KNOWN_CHANNELS and n not in configured:
            configured.append(n)

    # Detect from gateway YAML config
    oc_dir = _get_openclaw_dir()
    yaml_candidates = [
        os.path.join(oc_dir, "gateway.yaml"),
        os.path.join(oc_dir, "gateway.yml"),
        os.path.expanduser("~/.clawdbot/gateway.yaml"),
        os.path.expanduser("~/.clawdbot/gateway.yml"),
    ]
    for yf in yaml_candidates:
        try:
            import yaml as _yaml

            with open(yf) as f:
                ydata = _yaml.safe_load(f)
            if not isinstance(ydata, dict):
                continue
            for section_key in ("channels", "plugins"):
                section = ydata.get(section_key, {})
                if isinstance(section, dict):
                    for name, conf in section.items():
                        if isinstance(conf, dict) and conf.get("enabled", True):
                            _add(name)
                        elif isinstance(conf, bool) and conf:
                            _add(name)
                elif isinstance(section, list):
                    for name in section:
                        _add(str(name))
            if configured:
                break
        except Exception:
            continue

    # Detect from JSON config files
    if not configured:
        for cf in [
            os.path.join(oc_dir, "openclaw.json"),
            os.path.expanduser("~/.clawdbot/openclaw.json"),
            os.path.expanduser("~/.clawdbot/moltbot.json"),
        ]:
            try:
                with open(cf) as f:
                    data = json.load(f)
                plugins = data.get("plugins", {}).get("entries", {})
                for name, pconf in plugins.items():
                    if isinstance(pconf, dict) and pconf.get("enabled"):
                        _add(name)
                channels = data.get("channels", {})
                if isinstance(channels, dict):
                    for name in channels:
                        _add(name)
                elif isinstance(channels, list):
                    for name in channels:
                        _add(str(name))
                if configured:
                    break
            except Exception:
                continue

    # Also check session data to infer active channels from recent activity
    if not configured:
        try:
            sessions = _get_sessions()
            for s in sessions:
                ch = s.get("channel") or s.get("channelName") or ""
                if ch:
                    _add(ch)
        except Exception:
            pass

    if not configured:
        return []

    # Filter to channels with data directories (evidence of real setup)
    DIR_EXEMPT = {
        "imessage",
        "irc",
        "googlechat",
        "slack",
        "webchat",
        "bluebubbles",
        "matrix",
        "mattermost",
        "msteams",
        "line",
        "nostr",
        "twitch",
        "feishu",
        "synology-chat",
        "nextcloud-talk",
        "tlon",
        "zalo",
        "zalouser",
    }
    cb_dir = os.path.expanduser("~/.clawdbot")
    active = []
    for ch in configured:
        if ch in DIR_EXEMPT:
            active.append(ch)
        elif any(os.path.isdir(os.path.join(d, ch)) for d in [oc_dir, cb_dir]):
            active.append(ch)
    if active:
        configured = active

    # Try to probe live connectivity for known channels
    results = []
    for ch in configured:
        icon = CHANNEL_ICONS.get(ch, "📡")
        status = "configured"
        detail = "Configured"

        if ch == "telegram":
            # Check if Telegram bot is reachable via getMe
            try:
                budget_cfg = _get_budget_config()
                tg_token = str(budget_cfg.get("telegram_bot_token", "")).strip()
                if not tg_token:
                    # Try reading directly from openclaw.json
                    for cf in [
                        os.path.join(oc_dir, "openclaw.json"),
                        os.path.expanduser("~/.clawdbot/openclaw.json"),
                    ]:
                        try:
                            with open(cf) as f:
                                d = json.load(f)
                            tg_token = str(
                                d.get("telegram", {}).get("token", "")
                                or d.get("plugins", {})
                                .get("entries", {})
                                .get("telegram", {})
                                .get("token", "")
                            ).strip()
                            if tg_token:
                                break
                        except Exception:
                            pass
                if tg_token:
                    import urllib.request as _ur

                    req = _ur.Request(
                        f"https://api.telegram.org/bot{tg_token}/getMe", method="GET"
                    )
                    req.add_header("User-Agent", "ClawScope/1.0")
                    with _ur.urlopen(req, timeout=4) as resp:
                        data = json.loads(resp.read())
                    if data.get("ok"):
                        bot_name = data.get("result", {}).get("username", "")
                        status = "connected"
                        detail = f"@{bot_name}" if bot_name else "Connected"
                    else:
                        status = "configured"
                        detail = "Token invalid"
                else:
                    status = "configured"
                    detail = "No token configured"
            except Exception as e:
                err = str(e)
                if "timed out" in err or "timeout" in err:
                    status = "configured"
                    detail = "Timeout checking"
                else:
                    status = "configured"
                    detail = "Check failed"

        results.append(
            {
                "name": ch.capitalize(),
                "id": ch,
                "icon": icon,
                "status": status,
                "detail": detail,
            }
        )

    return results


# ── Rate Limit Monitor (GH#67) ────────────────────────────────────────────────

# Default API rate limits per provider (RPM = requests/min, TPM = tokens/min)
# Users can override these in openclaw.json under clawscope.rate_limits
_DEFAULT_RATE_LIMITS = {
    'anthropic': {'rpm': 60,  'tpm_input': 80_000,    'tpm_output': 16_000,   'label': 'Anthropic (Claude)'},
    'google':    {'rpm': 360, 'tpm_input': 4_000_000,  'tpm_output': 400_000,  'label': 'Google (Gemini)'},
    'openai':    {'rpm': 60,  'tpm_input': 800_000,    'tpm_output': 100_000,  'label': 'OpenAI'},
    'bedrock':   {'rpm': 60,  'tpm_input': 80_000,     'tpm_output': 16_000,   'label': 'AWS Bedrock'},
    'openrouter':{'rpm': 200, 'tpm_input': 1_000_000,  'tpm_output': 200_000,  'label': 'OpenRouter'},
}


def _infer_provider(entry):
    """Infer API provider from entry metadata."""
    provider = (entry.get('provider') or '').lower()
    if provider and provider != 'unknown':
        return provider
    model = (entry.get('model') or '').lower()
    if any(k in model for k in ('claude', 'haiku', 'sonnet', 'opus')):
        return 'anthropic'
    if any(k in model for k in ('gemini', 'gemma')):
        return 'google'
    if any(k in model for k in ('gpt', 'o1-', 'o3-', 'o4-')):
        return 'openai'
    return 'other'


# (bp_config routes moved to routes/infra.py: /api/llmfit, /api/cost-optimizer,
#  /api/cost-optimization, /api/automation-analysis)


# (bp_nemoclaw handlers moved to routes/nemoclaw.py: /api/nemoclaw/status,
#  /api/nemoclaw/policy, /api/nemoclaw/approve, /api/nemoclaw/reject,
#  /api/nemoclaw/pending-approvals)


# ── Context Inspector (GH #9) ─────────────────────────────────────────


# ── Upgrade Impact Dashboard (GH #408) ────────────────────────────────────────


def _get_openclaw_version():
    """Detect current OpenClaw version from openclaw.json meta field or CLI."""
    # Try meta.lastTouchedVersion from openclaw.json
    oc_config = os.path.expanduser("~/.openclaw/openclaw.json")
    try:
        with open(oc_config) as f:
            data = json.load(f)
        v = (data.get("meta") or {}).get("lastTouchedVersion")
        if v:
            return str(v)
        # Also try wizard.lastRunVersion
        v = (data.get("wizard") or {}).get("lastRunVersion")
        if v:
            return str(v)
    except Exception:
        pass
    # Fallback: run openclaw --version
    try:
        import subprocess

        out = (
            subprocess.check_output(
                ["openclaw", "--version"], stderr=subprocess.STDOUT, timeout=5
            )
            .decode()
            .strip()
        )
        # Extract semver-like from output e.g. "openclaw/2026.3.13 ..."
        import re

        m = re.search(r"(\d{4}\.\d+\.\d+|\d+\.\d+\.\d+)", out)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


def _version_impact_db():
    """Get SQLite connection for version tracking, reusing history.db."""
    db_path = os.path.expanduser("~/.clawscope/history.db")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    db = _sqlite3.connect(db_path, timeout=10)
    db.row_factory = _sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS version_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            version TEXT NOT NULL,
            detected_at REAL NOT NULL,
            source TEXT DEFAULT 'openclaw.json'
        );
        CREATE INDEX IF NOT EXISTS idx_ve_ts ON version_events(detected_at);
    """)
    return db


def _record_version_if_changed(current_version):
    """Record a version event if the version has changed since last check."""
    if not current_version:
        return
    db = _version_impact_db()
    try:
        row = db.execute(
            "SELECT version FROM version_events ORDER BY detected_at DESC LIMIT 1"
        ).fetchone()
        if row and row["version"] == current_version:
            db.close()
            return
        db.execute(
            "INSERT INTO version_events (version, detected_at) VALUES (?, ?)",
            (current_version, time.time()),
        )
        db.commit()
    finally:
        db.close()


def _compute_session_stats_in_range(sessions_dir, start_ts, end_ts):
    """Compute aggregate session stats for sessions whose mtime falls in [start_ts, end_ts)."""
    stats = {
        "session_count": 0,
        "total_cost": 0.0,
        "total_tokens": 0,
        "error_count": 0,
        "tool_calls": 0,
        "duration_ms_total": 0,
        "duration_sessions": 0,
    }
    if not sessions_dir or not os.path.isdir(sessions_dir):
        return stats

    for fname in os.listdir(sessions_dir):
        if not fname.endswith(".jsonl"):
            continue
        fpath = os.path.join(sessions_dir, fname)
        try:
            mtime = os.path.getmtime(fpath)
            if not (start_ts <= mtime < end_ts):
                continue
        except OSError:
            continue

        stats["session_count"] += 1
        session_cost = 0.0
        session_tokens = 0
        session_errors = 0
        session_tools = 0
        first_ts = None
        last_ts = None

        try:
            with open(fpath, "r", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    ts_str = ev.get("timestamp", "")
                    if ts_str:
                        try:
                            ts_dt = datetime.fromisoformat(
                                ts_str.replace("Z", "+00:00")
                            )
                            ts_f = ts_dt.timestamp()
                            if first_ts is None or ts_f < first_ts:
                                first_ts = ts_f
                            if last_ts is None or ts_f > last_ts:
                                last_ts = ts_f
                        except Exception:
                            pass
                    ev_type = ev.get("type", "")
                    if ev_type == "message":
                        msg = ev.get("message", {})
                        role = msg.get("role", "")
                        if role == "assistant":
                            usage = msg.get("usage", {})
                            if isinstance(usage, dict):
                                cost_obj = usage.get("cost", {})
                                if isinstance(cost_obj, dict):
                                    session_cost += float(cost_obj.get("total", 0))
                                elif isinstance(cost_obj, (int, float)):
                                    session_cost += float(cost_obj)
                                tok_in = (
                                    usage.get("input", 0)
                                    or usage.get("inputTokens", 0)
                                    or 0
                                )
                                tok_out = (
                                    usage.get("output", 0)
                                    or usage.get("outputTokens", 0)
                                    or 0
                                )
                                session_tokens += int(tok_in) + int(tok_out)
                        if isinstance(msg.get("content"), list):
                            for part in msg["content"]:
                                if (
                                    isinstance(part, dict)
                                    and part.get("type") == "toolCall"
                                ):
                                    session_tools += 1
                    elif ev_type == "error":
                        session_errors += 1
        except Exception:
            pass

        stats["total_cost"] += session_cost
        stats["total_tokens"] += session_tokens
        stats["error_count"] += session_errors
        stats["tool_calls"] += session_tools
        if first_ts and last_ts and last_ts > first_ts:
            stats["duration_ms_total"] += int((last_ts - first_ts) * 1000)
            stats["duration_sessions"] += 1

    return stats


def _stats_to_summary(stats):
    n = max(stats["session_count"], 1)
    return {
        "session_count": stats["session_count"],
        "avg_cost": round(stats["total_cost"] / n, 6),
        "avg_tokens": int(stats["total_tokens"] / n),
        "avg_tool_calls": round(stats["tool_calls"] / n, 1),
        "error_rate": round(stats["error_count"] / n, 3),
        "avg_duration_ms": int(
            stats["duration_ms_total"] / max(stats["duration_sessions"], 1)
        ),
        "total_cost": round(stats["total_cost"], 6),
    }


def _compute_diff(before, after):
    """Compute percentage change between before and after summaries."""
    diff = {}
    for key in (
        "avg_cost",
        "avg_tokens",
        "avg_tool_calls",
        "error_rate",
        "avg_duration_ms",
    ):
        b = before.get(key, 0)
        a = after.get(key, 0)
        if b == 0:
            pct = None
        else:
            pct = round((a - b) / abs(b) * 100, 1)
        diff[key] = {"before": b, "after": a, "pct_change": pct}
    return diff


# (bp_version_impact handler moved to routes/meta.py: /api/version-impact)


# ── Trace Clustering (GH #406) ───────────────────────────────────────────────

_CLUSTER_TOOL_GROUPS = {
    "browsing": {"browser", "web_fetch", "web_search"},
    "coding": {"exec", "Read", "Write", "Edit", "process"},
    "messaging": {"message", "tts"},
    "pdf": {"pdf", "image"},
    "files": {"Read", "Write", "Edit"},
}


def _build_context_inspector_data():
    """Analyse workspace context files and session transcripts to produce the
    Context Inspector payload.

    Returns:
        {
          agents: [{sessionId, displayName, depth, parentId, contextFiles,
                    coverageScore, lintWarnings, spawnTaskSnippet, tokensIn}],
          lintWarnings: [{sessionId, message, severity}],
          summary: {totalAgents, avgCoverage, totalWarnings, contextFilesFound},
          contextFiles: [{name, sizeKB, exists}],
          generatedAt: ISO string,
        }
    """

    workspace = WORKSPACE or os.path.expanduser("~")
    sessions_dir = SESSIONS_DIR or os.path.expanduser(
        "~/.openclaw/agents/main/sessions"
    )

    # ── 1. Discover workspace context files ──────────────────────────────
    KNOWN_CONTEXT_FILES = [
        "SOUL.md",
        "AGENTS.md",
        "MEMORY.md",
        "USER.md",
        "IDENTITY.md",
        "HEARTBEAT.md",
        "CODING.md",
        "TOOLS.md",
    ]
    context_files_info = []
    existing_context_files = set()
    for fname in KNOWN_CONTEXT_FILES:
        fpath = os.path.join(workspace, fname)
        exists = os.path.isfile(fpath)
        size_kb = 0.0
        if exists:
            try:
                size_kb = round(os.path.getsize(fpath) / 1024, 1)
                existing_context_files.add(fname.lower())
            except OSError:
                pass
        context_files_info.append({"name": fname, "sizeKB": size_kb, "exists": exists})

    # Also check memory/ subdirectory
    mem_dir = os.path.join(workspace, "memory")
    memory_file_count = 0
    if os.path.isdir(mem_dir):
        try:
            memory_file_count = sum(1 for f in os.listdir(mem_dir) if f.endswith(".md"))
        except OSError:
            pass

    # ── 2. Parse sessions.json to build agent tree ──────────────────────
    index_path = os.path.join(sessions_dir, "sessions.json")
    sessions_raw = []
    try:
        with open(index_path) as f:
            idx = json.load(f)
            sessions_raw = list(idx.values()) if isinstance(idx, dict) else idx
    except (OSError, json.JSONDecodeError, TypeError):
        pass

    # Limit to 50 most recent to keep response fast
    sessions_raw = sorted(
        sessions_raw, key=lambda s: s.get("lastActiveMs", 0), reverse=True
    )[:50]

    # ── 3. For each session read the first few lines to extract spawn task ─
    def _extract_spawn_task(sess_id):
        """Return first user message text (truncated) — this is the task the agent got."""
        fpath = os.path.join(sessions_dir, sess_id + ".jsonl")
        if not os.path.isfile(fpath):
            return ""
        try:
            with open(fpath) as f:
                for line in f:
                    try:
                        obj = json.loads(line.strip())
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if obj.get("type") == "message":
                        msg = obj.get("message", {})
                        if msg.get("role") == "user":
                            content = msg.get("content", "")
                            if isinstance(content, str):
                                return content[:300]
                            if isinstance(content, list):
                                for block in content:
                                    if (
                                        isinstance(block, dict)
                                        and block.get("type") == "text"
                                    ):
                                        return block.get("text", "")[:300]
        except OSError:
            pass
        return ""

    def _compute_coverage_score(sess, task_text):
        """Heuristic 0-100 coverage score.

        Checks:
        - Is there a task description at all?           +20
        - SOUL.md mentioned / present in workspace?     +20
        - AGENTS.md / MEMORY.md present?                +15 each
        - Task length ≥ 50 chars (enough context)?      +15
        - memory/ has recent files?                     +15
        """
        score = 0
        if task_text:
            score += 20
        txt_lower = task_text.lower()
        if "soul" in txt_lower or "soul.md" in existing_context_files:
            score += 20
        if "agents.md" in existing_context_files:
            score += 15
        if "memory.md" in existing_context_files:
            score += 15
        if len(task_text) >= 50:
            score += 15
        if memory_file_count > 0:
            score += 15
        return min(score, 100)

    def _lint_task(sess_id, sess, task_text):
        """Return list of lint warning strings for this agent's spawn context."""
        warnings = []
        txt_lower = task_text.lower()
        # Warn if task mentions user-specific data but no memory files
        user_data_hints = ["vivek", "user", "my ", "i'm", "password", "email", "phone"]
        if (
            any(h in txt_lower for h in user_data_hints)
            and "user.md" not in existing_context_files
        ):
            warnings.append(
                {
                    "severity": "warn",
                    "message": "Task references user data but USER.md not found in workspace",
                }
            )
        # Warn if sub-agent task is very short (context starvation risk)
        depth = sess.get("depth", 0) or 0
        if depth > 0 and len(task_text) < 50:
            warnings.append(
                {
                    "severity": "error",
                    "message": f"Sub-agent (depth {depth}) has a very short task — possible context starvation (<50 chars)",
                }
            )
        # Warn if no SOUL.md
        if "soul.md" not in existing_context_files:
            warnings.append(
                {
                    "severity": "warn",
                    "message": "SOUL.md not found — agent identity/persona context is missing",
                }
            )
        # Warn if no MEMORY.md
        if "memory.md" not in existing_context_files:
            warnings.append(
                {
                    "severity": "info",
                    "message": "MEMORY.md not found — long-term memory context unavailable",
                }
            )
        return warnings

    # ── 4. Build agent list ───────────────────────────────────────────────
    agents = []
    all_lint_warnings = []

    for sess in sessions_raw:
        sess_id = sess.get("sessionId") or sess.get("key", "")
        if not sess_id:
            continue

        display = sess.get("displayName") or sess_id[:16]
        depth = int(sess.get("depth", 0) or 0)
        parent_id = sess.get("spawnedBy") or sess.get("parentKey") or None
        tokens_in = sess.get("inputTokens") or sess.get("totalTokens", 0) or 0

        task_text = _extract_spawn_task(sess_id)
        coverage = _compute_coverage_score(sess, task_text)
        lint = _lint_task(sess_id, sess, task_text)

        # Collect files referenced in the task text (simple heuristic)
        referenced = [f for f in KNOWN_CONTEXT_FILES if f.lower() in task_text.lower()]
        missing = [f for f in referenced if f.lower() not in existing_context_files]

        agent_entry = {
            "sessionId": sess_id,
            "displayName": display,
            "depth": depth,
            "parentId": parent_id,
            "coverageScore": coverage,
            "lintWarnings": lint,
            "spawnTaskSnippet": task_text[:200] if task_text else "",
            "referencedContextFiles": referenced,
            "missingContextFiles": missing,
            "tokensIn": tokens_in,
            "lastActiveMs": sess.get("lastActiveMs", 0),
            "model": sess.get("model") or sess.get("modelRef", "unknown"),
        }
        agents.append(agent_entry)

        for w in lint:
            all_lint_warnings.append(
                {"sessionId": sess_id, "displayName": display, **w}
            )

    # Deduplicate global lint warnings (same message across sessions)
    seen_msgs = set()
    deduped_warnings = []
    for w in all_lint_warnings:
        key = w["message"]
        if key not in seen_msgs:
            seen_msgs.add(key)
            deduped_warnings.append(w)

    avg_coverage = (
        round(sum(a["coverageScore"] for a in agents) / len(agents), 1) if agents else 0
    )

    return {
        "agents": agents,
        "lintWarnings": deduped_warnings,
        "summary": {
            "totalAgents": len(agents),
            "avgCoverage": avg_coverage,
            "totalWarnings": len(all_lint_warnings),
            "contextFilesFound": len(existing_context_files),
            "memoryFileCount": memory_file_count,
        },
        "contextFiles": context_files_info,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
    }


# ── Data Helpers ────────────────────────────────────────────────────────


def _extract_gw_session_cost(s: dict):
    """Return the session cost in USD from a gateway sessions.list entry.

    The gateway has emitted this value under several key names across versions
    (costUsd, totalCostUsd, cost_usd) and also as a nested cost.total dict.
    Returns float or None (honest unknown).
    """
    raw = s.get("costUsd") or s.get("totalCostUsd") or s.get("cost_usd")
    if raw is None:
        co = s.get("cost")
        if isinstance(co, dict):
            raw = co.get("total") or co.get("total_usd")
        elif isinstance(co, (int, float)):
            raw = co
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _get_sessions():
    """Get sessions via gateway API first, file fallback."""
    now = time.time()
    if (
        _sessions_cache["data"] is not None
        and (now - _sessions_cache["ts"]) < _SESSIONS_CACHE_TTL
    ):
        return _sessions_cache["data"]

    # Try WebSocket RPC first
    api_data = _gw_ws_rpc("sessions.list")
    if api_data and "sessions" in api_data:
        sessions = []
        for s in api_data["sessions"][:30]:
            sessions.append(
                {
                    "sessionId": s.get("key", ""),
                    "key": s.get("key", "")[:12] + "...",
                    "displayName": s.get("displayName", s.get("key", "")[:20]),
                    "updatedAt": s.get("updatedAtMs", s.get("lastActiveMs", 0)),
                    "model": s.get("model", s.get("modelRef", "unknown")),
                    "channel": s.get("channel", "unknown"),
                    "totalTokens": s.get("totalTokens", 0),
                    "inputTokens": s.get("inputTokens", 0),
                    "outputTokens": s.get("outputTokens", 0),
                    "cacheReadTokens": s.get("cacheReadInputTokens", s.get("cacheReadTokens", 0)),
                    "cacheWriteTokens": s.get("cacheCreationInputTokens", s.get("cacheWriteTokens", 0)),
                    "costUsd": _extract_gw_session_cost(s),
                    "contextTokens": api_data.get("defaults", {}).get(
                        "contextTokens", 200000
                    ),
                    "kind": s.get("kind", "direct"),
                    "agent": s.get("agentId", "main"),
                    "parentId": s.get("parentSessionId") or s.get("parentId") or s.get("spawnedBy") or s.get("parentKey") or None,
                    "endedAt": s.get("endedAtMs") or s.get("endedAt"),
                    "endReason": s.get("endReason") or "",
                    "messageCount": int(s.get("messageCount") or 0),
                    "title": s.get("title") or "",
                    "costStatus": s.get("costStatus") or "",
                    "target": s.get("target") or s.get("identityTarget"),
                }
            )
        _sessions_cache["data"] = sessions
        _sessions_cache["ts"] = now
        return sessions

    # File-based fallback
    return _get_sessions_from_files()


def _scan_session_aggregates(file_path):
    """Walk a session JSONL once and return (recent_model, total_tokens).

    Replaces the "file size as totalTokens" heuristic with an actual sum of
    `message.usage.totalTokens`. `recent_model` = the LAST model actually used
    in the session (from model_change / model-snapshot / message.model in
    file order), which is what the MODEL badge on Overview / Flow / Brain
    should display — those are live-activity surfaces that should reflect
    "what's running right now," not a historical aggregate.
    """
    total_tokens = 0
    last_seen_model = ""
    try:
        with open(file_path, "r", errors="replace") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                t = obj.get("type", "")
                if t == "model_change":
                    m = obj.get("modelId") or obj.get("model") or ""
                    if m:
                        last_seen_model = m
                elif t == "custom" and obj.get("customType") == "model-snapshot":
                    d = obj.get("data", {}) or {}
                    m = d.get("modelId") or d.get("model") or ""
                    if m:
                        last_seen_model = m
                elif t == "message":
                    msg = obj.get("message", {}) or {}
                    if not isinstance(msg, dict):
                        continue
                    usage = msg.get("usage", {}) or {}
                    if isinstance(usage, dict):
                        total_tokens += int(usage.get("totalTokens", 0) or 0)
                    msg_model = msg.get("model") or ""
                    if msg_model:
                        last_seen_model = msg_model
    except Exception:
        pass
    return (last_seen_model or "unknown", total_tokens)


def _get_sessions_from_files():
    """Read active sessions from the session directory (file-based fallback)."""
    now = time.time()

    sessions = []
    try:
        base = SESSIONS_DIR or os.path.expanduser("~/.openclaw/agents/main/sessions")
        if not os.path.isdir(base):
            return sessions
        idx_files = sorted(
            [
                f
                for f in os.listdir(base)
                if f.endswith(".jsonl") and "deleted" not in f
            ],
            key=lambda f: os.path.getmtime(os.path.join(base, f)),
            reverse=True,
        )
        for fname in idx_files[:30]:
            fpath = os.path.join(base, fname)
            try:
                mtime = os.path.getmtime(fpath)
                with open(fpath) as f:
                    first = json.loads(f.readline())
                sid = fname.replace(".jsonl", "")
                # Single walk gets the session's most recent model + the real
                # token count. Previous code used file size as totalTokens,
                # which gave a bogus number proportional to JSONL bytes not
                # actual usage.
                model, total_tokens = _scan_session_aggregates(fpath)
                sessions.append(
                    {
                        "sessionId": sid,
                        "key": sid[:12] + "...",
                        "displayName": sid[:20],
                        "updatedAt": int(mtime * 1000),
                        "model": model,
                        "channel": "unknown",
                        "totalTokens": total_tokens,
                        "contextTokens": 200000,
                    }
                )
            except Exception:
                pass
    except Exception:
        pass
    _sessions_cache["data"] = sessions
    _sessions_cache["ts"] = now
    try:
        _ext_emit("session.snapshot", {"count": len(sessions)})
    except Exception:
        pass
    return sessions


def _safe_session_id(raw_id):
    sid = str(raw_id or "").strip()
    if not sid or "/" in sid or "\\" in sid or "\x00" in sid or ".." in sid:
        return ""
    return sid


def _resolve_session_stop_target(session_id):
    """Resolve stop target info for a session id/key."""
    sid = _safe_session_id(session_id)
    if not sid:
        return {"session_id": "", "jsonl_path": "", "stop_path": "", "pid": None}
    sessions_dir = SESSIONS_DIR or os.path.expanduser(
        "~/.openclaw/agents/main/sessions"
    )
    final_sid = sid
    pid = None

    direct_jsonl = os.path.join(sessions_dir, f"{sid}.jsonl")
    if os.path.exists(direct_jsonl):
        stop_path = os.path.join(sessions_dir, f"{sid}.stop")
        return {
            "session_id": sid,
            "jsonl_path": direct_jsonl,
            "stop_path": stop_path,
            "pid": None,
        }

    idx = os.path.join(sessions_dir, "sessions.json")
    try:
        with open(idx, "r") as f:
            mapping = json.load(f)
        if isinstance(mapping, dict):
            for key, meta in mapping.items():
                if not isinstance(meta, dict):
                    continue
                mapped_sid = str(meta.get("sessionId", "")).strip()
                if sid in (key, mapped_sid):
                    if mapped_sid:
                        final_sid = mapped_sid
                    pid_raw = meta.get("pid") or meta.get("processId")
                    try:
                        pid = int(pid_raw)
                    except Exception:
                        pid = None
                    break
    except Exception:
        pass

    jsonl_path = os.path.join(sessions_dir, f"{final_sid}.jsonl")
    stop_path = os.path.join(sessions_dir, f"{final_sid}.stop")
    return {
        "session_id": final_sid,
        "jsonl_path": jsonl_path,
        "stop_path": stop_path,
        "pid": pid,
    }


def _estimate_usd_per_token():
    """Estimate USD per token from recent metrics; fallback to conservative default."""
    now = time.time()
    start = now - 86400
    total_tokens = 0.0
    total_cost = 0.0
    with _metrics_lock:
        for t in metrics_store.get("tokens", []):
            if t.get("timestamp", 0) >= start:
                total_tokens += float(t.get("total", 0) or 0)
        for c in metrics_store.get("cost", []):
            if c.get("timestamp", 0) >= start:
                total_cost += float(c.get("usd", 0) or 0)
    if total_tokens > 0 and total_cost > 0:
        return total_cost / total_tokens
    return 3.0 / 1_000_000.0


def _json_ts_to_epoch(v):
    if not v:
        return None
    if isinstance(v, (int, float)):
        iv = float(v)
        if iv > 1e12:
            return iv / 1000.0
        return iv
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _session_burn_stats(session_id):
    sid = _safe_session_id(session_id)
    if not sid:
        return {"tokensPerMin": 0, "projectedCostUsd": 0.0, "burnSeries": [0] * 10}
    sessions_dir = SESSIONS_DIR or os.path.expanduser(
        "~/.openclaw/agents/main/sessions"
    )
    fpath = os.path.join(sessions_dir, f"{sid}.jsonl")
    if not os.path.exists(fpath):
        return {"tokensPerMin": 0, "projectedCostUsd": 0.0, "burnSeries": [0] * 10}

    points = []
    try:
        with open(fpath, "r", errors="replace") as f:
            lines = list(deque(f, maxlen=1200))
        for line in lines:
            try:
                obj = json.loads(line.strip())
            except Exception:
                continue
            ts = _json_ts_to_epoch(
                obj.get("timestamp") or obj.get("time") or obj.get("created_at")
            )
            if not ts:
                continue
            tok = 0.0
            msg = obj.get("message", {}) if isinstance(obj.get("message"), dict) else {}
            usage = msg.get("usage", {}) if isinstance(msg.get("usage"), dict) else {}
            tok = float(
                usage.get("total_tokens")
                or usage.get("totalTokens")
                or usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
                or 0
            )
            if tok <= 0:
                content = msg.get("content", [])
                text = ""
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    parts = []
                    for b in content:
                        if isinstance(b, dict):
                            if b.get("type") == "text":
                                parts.append(str(b.get("text", "")))
                            elif b.get("type") == "thinking":
                                parts.append(str(b.get("thinking", "")))
                    text = " ".join(parts)
                if text:
                    tok = max(1.0, len(text) / 4.0)
            if tok > 0:
                points.append((ts, tok))
    except Exception:
        return {"tokensPerMin": 0, "projectedCostUsd": 0.0, "burnSeries": [0] * 10}

    if not points:
        return {"tokensPerMin": 0, "projectedCostUsd": 0.0, "burnSeries": [0] * 10}

    end_ts = max(ts for ts, _ in points)
    start_ts = end_ts - 600
    buckets = [0.0] * 10
    for ts, tok in points:
        if ts < start_ts:
            continue
        idx = int((ts - start_ts) // 60)
        if idx < 0:
            idx = 0
        if idx > 9:
            idx = 9
        buckets[idx] += tok

    recent = buckets[-5:] if len(buckets) >= 5 else buckets
    tokens_per_min = (sum(recent) / len(recent)) if recent else 0.0
    usd_per_token = _estimate_usd_per_token()
    projected_cost = tokens_per_min * 60.0 * usd_per_token
    return {
        "tokensPerMin": round(tokens_per_min, 2),
        "projectedCostUsd": round(projected_cost, 4),
        "burnSeries": [round(x, 2) for x in buckets],
    }


def _augment_sessions_with_burn(sessions):
    out = []
    for s in sessions or []:
        if not isinstance(s, dict):
            out.append(s)
            continue
        row = dict(s)
        sid = row.get("sessionId") or row.get("id") or row.get("key") or ""
        row["sessionId"] = sid
        row.update(_session_burn_stats(sid))
        out.append(row)
    return out


def _get_crons():
    """Get crons via gateway API first, file fallback."""
    # Try WebSocket RPC first
    api_data = _gw_ws_rpc("cron.list")
    if api_data and "jobs" in api_data:
        return api_data["jobs"]
    # File-based fallback
    return _get_crons_from_files()


def _get_crons_from_files():
    """Read crons from OpenClaw/moltbot state (file-based fallback)."""
    candidates = [
        os.path.expanduser("~/.openclaw/cron/jobs.json"),
        os.path.expanduser("~/.clawdbot/cron/jobs.json"),
    ]
    # Also check data dir if set via env
    data_dir = os.environ.get("OPENCLAW_DATA_DIR", "")
    if data_dir:
        candidates.insert(0, os.path.join(data_dir, "cron", "jobs.json"))
    for crons_file in candidates:
        try:
            if os.path.exists(crons_file):
                with open(crons_file) as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        return data
                    if isinstance(data, dict):
                        return data.get("jobs", list(data.values()))
        except Exception:
            pass
    return []


def _normalize_next_run_at_ms(state):
    """Ensure nextRunAtMs is a number (ms timestamp) or null (closes #685)."""
    if not isinstance(state, dict):
        return None
    val = state.get("nextRunAtMs")
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        try:
            # ISO timestamp or numeric string
            if "T" in val:
                from dateutil import parser as _dtp
                return int(_dtp.parse(val).timestamp() * 1000)
            return int(float(val))
        except Exception:
            return None
    return None


def _get_memory_files():
    """List workspace memory files."""
    result = []
    workspace = WORKSPACE or os.getcwd()
    memory_dir = MEMORY_DIR or os.path.join(workspace, "memory")

    for name in [
        "MEMORY.md",
        "SOUL.md",
        "IDENTITY.md",
        "USER.md",
        "AGENTS.md",
        "TOOLS.md",
        "HEARTBEAT.md",
    ]:
        path = os.path.join(workspace, name)
        if os.path.exists(path):
            result.append({"path": name, "size": os.path.getsize(path)})
    if os.path.isdir(memory_dir):
        pattern = os.path.join(memory_dir, "*.md")
        for f in sorted(glob.glob(pattern), reverse=True):
            name = "memory/" + os.path.basename(f)
            result.append({"path": name, "size": os.path.getsize(f)})
    return result


def _get_llmfit_recommendations():
    """Run llmfit to get local model recommendations for this hardware."""
    import shutil

    if not shutil.which("llmfit"):
        return {
            "available": False,
            "recommendations": [],
            "codingModels": [],
            "chatModels": [],
            "system": {},
        }

    try:
        # General recommendations
        result = subprocess.run(
            ["llmfit", "recommend", "--json", "--limit", "8"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        all_data = json.loads(result.stdout) if result.returncode == 0 else {}

        # Coding-specific
        coding_result = subprocess.run(
            ["llmfit", "recommend", "--json", "--use-case", "coding", "--limit", "5"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        coding_data = (
            json.loads(coding_result.stdout) if coding_result.returncode == 0 else {}
        )

        # Chat-specific
        chat_result = subprocess.run(
            ["llmfit", "recommend", "--json", "--use-case", "chat", "--limit", "5"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        chat_data = (
            json.loads(chat_result.stdout) if chat_result.returncode == 0 else {}
        )

        system_info = all_data.get("system", {})
        # Annotate: llmfit doesn't detect Apple Silicon GPU but Metal makes it 3-5x faster
        cpu = system_info.get("cpu_name", "")
        if (
            "apple" in cpu.lower()
            or "M1" in cpu
            or "M2" in cpu
            or "M3" in cpu
            or "M4" in cpu
        ):
            system_info["note"] = (
                "Apple Silicon -- Metal GPU available (3-5x faster than llmfit estimates)"
            )
            system_info["has_metal"] = True

        def _clean_model(m):
            # Extract short name from full HF path
            name = m.get("name", "")
            short = name.split("/")[-1] if "/" in name else name
            return {
                "name": short,
                "fullName": name,
                "provider": m.get("provider", ""),
                "category": m.get("category", ""),
                "useCase": m.get("use_case", ""),
                "estimatedTps": m.get("estimated_tps", 0),
                "memoryRequiredGb": m.get("memory_required_gb", 0),
                "parameterCount": m.get("parameter_count", ""),
                "contextLength": m.get("context_length", 0),
                "score": m.get("score", 0),
                "bestQuant": m.get("best_quant", ""),
                "fitLevel": m.get("fit_level", ""),
            }

        return {
            "available": True,
            "system": system_info,
            "recommendations": [
                _clean_model(m) for m in all_data.get("models", [])[:8]
            ],
            "codingModels": [
                _clean_model(m) for m in coding_data.get("models", [])[:5]
            ],
            "chatModels": [_clean_model(m) for m in chat_data.get("models", [])[:5]],
        }
    except Exception as e:
        return {
            "available": False,
            "error": str(e),
            "recommendations": [],
            "codingModels": [],
            "chatModels": [],
            "system": {},
        }


def _generate_savings_opportunities():
    """Identify tasks/crons that could use local models instead of expensive cloud models."""
    opportunities = []

    expensive_models = ["claude-sonnet", "claude-opus", "gpt-4", "o1", "o3"]

    # Check cron jobs
    try:
        crons = _get_crons()
        for cron in crons:
            model = cron.get("model", cron.get("modelRef", ""))
            name = cron.get("name", cron.get("label", "Unknown cron"))
            if any(m in (model or "").lower() for m in expensive_models):
                prompt = (cron.get("prompt", "") or "").lower()
                # Heuristic: heartbeat/status checks are simple tasks
                is_simple = any(
                    w in prompt
                    for w in [
                        "heartbeat",
                        "check",
                        "status",
                        "ping",
                        "monitor",
                        "health",
                    ]
                )
                if is_simple or not prompt:
                    opportunities.append(
                        {
                            "task": f"Cron: {name}",
                            "currentModel": model or "claude-sonnet-4-6",
                            "suggestedModel": "Qwen2.5-Coder-3B via Ollama",
                            "estimatedSavings": "~$1-3/month",
                            "reason": "Periodic checks and status tasks don't need frontier models",
                        }
                    )
    except Exception:
        pass

    # Always suggest heartbeat optimization
    opportunities.append(
        {
            "task": "Heartbeat cron (periodic checks)",
            "currentModel": "claude-sonnet-4-6",
            "suggestedModel": "Qwen3-4B via Ollama",
            "estimatedSavings": "~$2-5/month",
            "reason": "Simple periodic checks (email, calendar, weather) don't need frontier model",
        }
    )
    opportunities.append(
        {
            "task": "Summarization & formatting tasks",
            "currentModel": "claude-sonnet-4-6",
            "suggestedModel": "Llama-3.2-1B-Instruct via Ollama",
            "estimatedSavings": "~$1-2/month",
            "reason": "Text formatting, summarization, and simple rewrites work well locally",
        }
    )
    opportunities.append(
        {
            "task": "Sub-agent coding tasks",
            "currentModel": "claude-sonnet-4-6",
            "suggestedModel": "DeepSeek-Coder-V2-Lite via Ollama",
            "estimatedSavings": "~$3-8/month",
            "reason": "Small, well-scoped coding subtasks can run on local coding models",
        }
    )

    return opportunities[:6]


def _get_cost_summary():
    """Calculate cost summary from metrics store."""
    now = datetime.now(CET)
    today = now.strftime("%Y-%m-%d")
    week_start = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    month_start = (now - timedelta(days=30)).strftime("%Y-%m-%d")

    costs = {"today": 0, "week": 0, "month": 0, "projected": 0}

    with _metrics_lock:
        for entry in metrics_store.get("cost", []):
            entry_date = datetime.fromtimestamp(
                entry.get("timestamp", 0) / 1000, CET
            ).strftime("%Y-%m-%d")
            entry_cost = entry.get("usd", 0)

            if entry_date == today:
                costs["today"] += entry_cost
            if entry_date >= week_start:
                costs["week"] += entry_cost
            if entry_date >= month_start:
                costs["month"] += entry_cost

    # Project monthly cost based on current daily average
    if costs["month"] > 0:
        days_in_period = min(
            30,
            (now - datetime.strptime(month_start, "%Y-%m-%d").replace(tzinfo=CET)).days
            + 1,
        )
        daily_avg = costs["month"] / days_in_period
        costs["projected"] = daily_avg * 30

    return costs


def _detect_ollama():
    """Detect Ollama installation using multiple strategies."""
    import shutil

    # Strategy 1: shutil.which (respects PATH)
    if shutil.which("ollama"):
        return True
    # Strategy 2: Check common installation paths
    common_paths = [
        "/opt/homebrew/bin/ollama",  # macOS Homebrew (Apple Silicon)
        "/usr/local/bin/ollama",  # macOS Homebrew (Intel) / Linux manual
        "/usr/bin/ollama",  # Linux package manager
        os.path.expanduser("~/.ollama/ollama"),  # Custom install
    ]
    # Windows paths
    if os.name == "nt":
        common_paths.extend(
            [
                os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"),
                os.path.expandvars(r"%LOCALAPPDATA%\Ollama\ollama.exe"),
            ]
        )
    for p in common_paths:
        if os.path.isfile(p):
            return True
    # Strategy 3: Try HTTP ping (ollama might be running even if binary not in PATH)
    try:
        import urllib.request

        req = urllib.request.Request("http://localhost:11434/api/version", method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            if resp.status == 200:
                return True
    except Exception:
        pass
    return False


def _check_ollama_availability():
    """Check if Ollama is running and what models are available."""
    try:
        import requests

        response = requests.get("http://localhost:11434/api/tags", timeout=3)
        if response.status_code == 200:
            data = response.json()
            models = data.get("models", [])
            tool_capable_models = []

            for model in models:
                # Check if model supports tools (simplified check)
                model_name = model.get("name", "")
                # Common tool-capable models
                if any(
                    x in model_name.lower()
                    for x in ["llama3", "qwen", "gpt-oss", "mistral", "deepseek"]
                ):
                    tool_capable_models.append(model_name)

            return {
                "available": True,
                "count": len(tool_capable_models),
                "models": tool_capable_models[:10],  # Limit display
            }
    except Exception:
        pass

    # Fallback: use robust detection (binary found or HTTP reachable)
    if _detect_ollama():
        return {"available": True, "count": 0, "models": []}

    return {"available": False, "count": 0, "models": []}


def _generate_cost_recommendations(costs, local_models):
    """Generate cost optimization recommendations."""
    recommendations = []

    # High cost alerts
    if costs["today"] > 1.0:
        recommendations.append(
            {
                "title": "High Daily Cost",
                "description": f"Today's usage (${costs['today']:.3f}) is high. Consider using local models for routine tasks.",
                "priority": "high",
                "action": "Review recent expensive operations below",
            }
        )

    # Local model setup
    if not local_models["available"]:
        recommendations.append(
            {
                "title": "Install Local Models",
                "description": "Set up Ollama with local models to reduce API costs for formatting, simple lookups, and drafts.",
                "priority": "medium",
                "action": "curl -fsSL https://ollama.ai/install.sh | sh && ollama pull llama3.3",
            }
        )
    elif local_models["count"] < 2:
        recommendations.append(
            {
                "title": "Expand Local Model Selection",
                "description": "Add more local models for better task coverage and cost optimization.",
                "priority": "low",
                "action": "ollama pull qwen2.5-coder:32b",
            }
        )

    # Projected cost warning
    if costs["projected"] > 50.0:
        recommendations.append(
            {
                "title": "High Monthly Projection",
                "description": f"Projected monthly cost (${costs['projected']:.2f}) is high. Implement local model fallback urgently.",
                "priority": "high",
                "action": "Configure cost thresholds and local model routing",
            }
        )

    # Low-stakes task identification
    with _metrics_lock:
        recent_calls = metrics_store.get("tokens", [])[-100:]  # Last 100 calls
        high_cost_calls = [c for c in recent_calls if c.get("total", 0) > 10000]
        if len(high_cost_calls) > 20:
            recommendations.append(
                {
                    "title": "High Token Usage Detected",
                    "description": "Many recent calls use >10K tokens. Review if all require cloud models.",
                    "priority": "medium",
                    "action": "Implement task classification for local vs cloud routing",
                }
            )

    return recommendations


def _get_expensive_operations():
    """Get recent high-cost operations for analysis."""
    expensive_ops = []

    with _metrics_lock:
        # Combine cost and token data
        recent_tokens = metrics_store.get("tokens", [])[-50:]
        recent_costs = metrics_store.get("cost", [])[-50:]

        # Match tokens with costs by timestamp (approximate)
        for cost_entry in recent_costs:
            if cost_entry.get("usd", 0) > 0.01:  # Only show operations >$0.01
                timestamp = cost_entry.get("timestamp", 0)
                model = cost_entry.get("model", "unknown")
                cost = cost_entry.get("usd", 0)

                # Find matching token entry
                token_entry = None
                for t in recent_tokens:
                    if (
                        abs(t.get("timestamp", 0) - timestamp) < 5000
                    ):  # Within 5 seconds
                        if t.get("model", "") == model:
                            token_entry = t
                            break

                tokens = token_entry.get("total", 0) if token_entry else 0
                time_ago = datetime.fromtimestamp(timestamp / 1000, CET).strftime(
                    "%H:%M"
                )

                # Determine if this operation could be optimized
                can_optimize = False
                if tokens > 0:
                    # Simple heuristic: high token count with low complexity ratio might be local-model suitable
                    # This is a simplified check - in practice you'd analyze the actual request content
                    if (
                        tokens < 5000
                        and "gpt" not in model.lower()
                        and "simple" in model.lower()
                    ):
                        can_optimize = True

                expensive_ops.append(
                    {
                        "model": model,
                        "cost": cost,
                        "tokens": f"{tokens:,}" if tokens > 0 else "unknown",
                        "timeAgo": time_ago,
                        "canOptimize": can_optimize,
                    }
                )

    return sorted(expensive_ops, key=lambda x: x["cost"], reverse=True)[:10]


def _analyze_work_patterns():
    """Analyze recent work patterns from logs and metrics to detect repetitive tasks."""
    patterns = []

    try:
        # Analyze recent log files for repetitive patterns
        log_files = _get_recent_log_files(7)  # Last 7 days
        command_frequency = {}
        tool_frequency = {}
        error_patterns = {}

        for log_file in log_files:
            try:
                with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue

                        # Track tool usage patterns
                        if "tool_call" in line and "exec" in line:
                            try:
                                if '"command"' in line:
                                    # Extract command from tool call
                                    import re

                                    cmd_match = re.search(
                                        r'"command":\s*"([^"]+)"', line
                                    )
                                    if cmd_match:
                                        cmd = cmd_match.group(1).split()[
                                            0
                                        ]  # First word only
                                        command_frequency[cmd] = (
                                            command_frequency.get(cmd, 0) + 1
                                        )
                            except Exception:
                                pass

                        # Track tool names
                        for tool in [
                            "curl",
                            "git",
                            "npm",
                            "systemctl",
                            "grep",
                            "find",
                            "ls",
                        ]:
                            if tool in line and "tool_call" in line:
                                tool_frequency[tool] = tool_frequency.get(tool, 0) + 1

                        # Track common error patterns
                        if "error" in line.lower() or "failed" in line.lower():
                            for pattern in [
                                "connection failed",
                                "timeout",
                                "not found",
                                "permission denied",
                            ]:
                                if pattern in line.lower():
                                    error_patterns[pattern] = (
                                        error_patterns.get(pattern, 0) + 1
                                    )

            except Exception:
                continue

        # Generate pattern insights
        # High-frequency commands
        for cmd, count in command_frequency.items():
            if count >= 5:  # Used 5+ times in the past week
                confidence = min(90, count * 10)  # Higher frequency = higher confidence
                priority = "high" if count >= 15 else "medium" if count >= 10 else "low"
                patterns.append(
                    {
                        "title": f'Frequent "{cmd}" command usage',
                        "description": f'Command "{cmd}" has been used {count} times in the past week. This might be a candidate for automation.',
                        "frequency": f"{count} times/week",
                        "confidence": confidence,
                        "priority": priority,
                        "type": "command",
                        "target": cmd,
                    }
                )

        # Repeated error handling
        for error, count in error_patterns.items():
            if count >= 3:
                patterns.append(
                    {
                        "title": f"Recurring error: {error}",
                        "description": f"This error pattern has occurred {count} times. Consider adding error handling automation.",
                        "frequency": f"{count} occurrences/week",
                        "confidence": 75,
                        "priority": "medium",
                        "type": "error",
                        "target": error,
                    }
                )

        # Check for Mission Control task patterns (only if MC_URL is configured)
        if MC_URL:
            try:
                mc_response = subprocess.run(
                    ["curl", "-s", f"{MC_URL}/api/tasks"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if mc_response.returncode == 0:
                    mc_data = json.loads(mc_response.stdout)
                    if "tasks" in mc_data:
                        task_types = {}
                        for task in mc_data["tasks"]:
                            title = task.get("title", "").lower()
                            for keyword in [
                                "deploy",
                                "fix",
                                "update",
                                "build",
                                "test",
                                "backup",
                            ]:
                                if keyword in title:
                                    task_types[keyword] = task_types.get(keyword, 0) + 1
                        for task_type, count in task_types.items():
                            if count >= 3:
                                patterns.append(
                                    {
                                        "title": f"Frequent {task_type} tasks",
                                        "description": f'You have {count} tasks involving "{task_type}". This could be automated.',
                                        "frequency": f"{count} tasks",
                                        "confidence": 80,
                                        "priority": "medium",
                                        "type": "task",
                                        "target": task_type,
                                    }
                                )
            except Exception:
                pass

    except Exception as e:
        # Add a debug pattern if analysis fails
        patterns.append(
            {
                "title": "Pattern analysis limited",
                "description": f"Could not fully analyze patterns: {str(e)}",
                "frequency": "unknown",
                "confidence": 10,
                "priority": "low",
                "type": "debug",
                "target": "analysis",
            }
        )

    return sorted(
        patterns,
        key=lambda x: (
            x["priority"] == "high",
            x["priority"] == "medium",
            x["confidence"],
        ),
        reverse=True,
    )


def _generate_automation_suggestions(patterns):
    """Generate concrete automation suggestions based on detected patterns."""
    suggestions = []

    for pattern in patterns:
        if pattern["type"] == "command" and pattern["target"]:
            cmd = pattern["target"]

            # Command-specific automation suggestions
            if cmd in ["curl", "git", "systemctl"]:
                suggestions.append(
                    {
                        "title": f"Automate {cmd} monitoring",
                        "description": f"Create a cron job to monitor and auto-fix common {cmd} operations.",
                        "type": "cron",
                        "implementation": f"# Add to cron: */15 * * * * /path/to/auto-{cmd}.sh",
                        "impact": "Medium - reduces manual monitoring",
                        "effort": "Low - single script creation",
                    }
                )

            elif cmd in ["npm", "git"]:
                suggestions.append(
                    {
                        "title": f"{cmd.upper()} automation skill",
                        "description": f"Create a skill that automates common {cmd} workflows with error handling.",
                        "type": "skill",
                        "implementation": f"Skills/{cmd}-automation/SKILL.md - wrapper with retry logic",
                        "impact": "High - automates entire workflow",
                        "effort": "Medium - requires skill development",
                    }
                )

        elif pattern["type"] == "error":
            error_type = pattern["target"]
            suggestions.append(
                {
                    "title": f"Auto-recovery for {error_type}",
                    "description": f'Create monitoring that detects "{error_type}" errors and attempts automatic recovery.',
                    "type": "cron",
                    "implementation": f"*/10 * * * * /scripts/auto-recover-{error_type.replace(' ', '-')}.sh",
                    "impact": "High - prevents manual intervention",
                    "effort": "Medium - requires error detection logic",
                }
            )

        elif pattern["type"] == "task":
            task_type = pattern["target"]
            if task_type in ["deploy", "build", "update"]:
                suggestions.append(
                    {
                        "title": f"CI/CD pipeline for {task_type}",
                        "description": f"Automate {task_type} tasks with GitHub Actions or cron-based pipeline.",
                        "type": "automation",
                        "implementation": f".github/workflows/{task_type}.yml or cron-based pipeline",
                        "impact": "Very High - eliminates manual tasks",
                        "effort": "High - requires pipeline setup",
                    }
                )

    # Add some universal automation suggestions
    suggestions.extend(
        [
            {
                "title": "Health monitoring cron",
                "description": "Create a cron job that monitors system health and alerts on issues.",
                "type": "cron",
                "implementation": "0 */6 * * * /scripts/health-check.sh | logger",
                "impact": "Medium - proactive issue detection",
                "effort": "Low - single monitoring script",
            },
            {
                "title": "Log rotation automation",
                "description": "Automate log cleanup to prevent disk space issues.",
                "type": "cron",
                "implementation": '0 2 * * 0 find /var/log -type f -name "*.log" -mtime +7 -delete',
                "impact": "Medium - prevents disk space issues",
                "effort": "Very Low - single command cron",
            },
            {
                "title": "Backup verification skill",
                "description": "Create a skill that verifies backup integrity and reports status.",
                "type": "skill",
                "implementation": "Skills/backup-monitor/SKILL.md - checks backup health",
                "impact": "High - ensures backup reliability",
                "effort": "Medium - requires backup checking logic",
            },
        ]
    )

    # Remove duplicates and limit to top suggestions
    seen_titles = set()
    unique_suggestions = []
    for suggestion in suggestions:
        if suggestion["title"] not in seen_titles:
            seen_titles.add(suggestion["title"])
            unique_suggestions.append(suggestion)

    return unique_suggestions[:8]  # Limit to 8 suggestions max


def _get_recent_log_files(days=7):
    """Get list of recent log files to analyze."""
    log_files = []

    if LOG_DIR and os.path.isdir(LOG_DIR):
        # OpenClaw/Moltbot logs
        for i in range(days):
            date = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
            log_file = os.path.join(LOG_DIR, f"moltbot-{date}.log")
            if os.path.isfile(log_file):
                log_files.append(log_file)

    # Also check journalctl if available
    try:
        result = subprocess.run(
            [
                "journalctl",
                "--user",
                "-u",
                "moltbot-gateway",
                "--since",
                f"{days} days ago",
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            # Create temporary file with journalctl output for analysis
            import tempfile

            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".log", delete=False
            ) as f:
                f.write(result.stdout)
                log_files.append(f.name)
    except Exception:
        pass

    return log_files


# ── CLI Entry Point ─────────────────────────────────────────────────────

BANNER = r"""
   ____ _                 __  __      _
  / ___| | __ ___      __|  \/  | ___| |_ _ __ _   _
 | |   | |/ _` \ \ /\ / /| |\/| |/ _ \ __| '__| | | |
 | |___| | (_| |\ V  V / | |  | |  __/ |_| |  | |_| |
  \____|_|\__,_| \_/\_/  |_|  |_|\___|\__|_|   \__, |
                                                |___/
                          v{version}

  [ClawScope]  See your agent think

  Tabs: Overview ? ? Usage ? Sessions ? Crons ? Logs
        Memory ? ? Transcripts ? ? Flow
  Flow: Click nodes: ? Automation Advisor ? ? Cost Optimizer ? ?? Time Travel
"""

ARCHITECTURE_OVERVIEW = """\
🦞 ClawScope {version} -- See your agent think.

  ┌─────────────────────┐              ┌─────────────────────┐              ┌─────────────────────┐
  │  🤖                 │  READS FILES │  🦞                 │  SHOWS YOU  │  📊                 │
  │  Your OpenClaw      │ ──────────->  │                     │ ──────────->  │                     │
  │  agents             │              │  ClawScope          │              │  Your browser       │
  │                     │              │  Parses logs +      │              │  localhost:{port}   │
  │  Running normally.  │              │  sessions.          │              │  Live dashboard     │
  │  Nothing changes.   │              │  Serves dashboard.  │              │                     │
  └─────────────────────┘              └─────────────────────┘              └─────────────────────┘

  Runs locally on the same machine as OpenClaw. Your data never leaves your box.
  Docs: https://clawmetry.com/how-it-works
"""

HELP_TEXT = """\
🦞 ClawScope {version} -- See your agent think.

Usage: clawscope [command] [options]

Commands:
  start          Start ClawScope as a background service (auto-starts on login)
  stop           Stop the background service
  restart        Restart the background service
  status         Show service status, port, and uptime
  uninstall      Remove the background service

Options:
  --port <port>        Port to listen on (default: 8900)
  --host <host>        Host to bind to (default: 127.0.0.1)
  --workspace <path>   OpenClaw workspace path (auto-detected)
  --name <name>        Your name in Flow visualization
  --no-debug           Disable Flask debug/auto-reload
  -v, --version        Show version
  -h, --help           Show this help

Examples:
  clawscope start              Start as background service on port 8900
  clawscope start --port 9000  Start on custom port
  clawscope status             Check if running

Docs: https://docs.clawmetry.com
"""

PID_FILE = "/tmp/clawscope.pid"
LAUNCHD_LABEL = "com.clawscope.dashboard"
LAUNCHD_PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist")
SYSTEMD_SERVICE = os.path.expanduser(
    "~/.config/systemd/user/clawscope-dashboard.service"
)

# Sync daemon uses separate service names
SYNC_LAUNCHD_LABEL = "com.clawscope.sync"
SYNC_LAUNCHD_PLIST = os.path.expanduser(
    f"~/Library/LaunchAgents/{SYNC_LAUNCHD_LABEL}.plist"
)
SYNC_SYSTEMD_SERVICE = os.path.expanduser(
    "~/.config/systemd/user/clawscope-sync.service"
)


# ---------------------------------------------------------------------------
# Daemon helpers
# ---------------------------------------------------------------------------


def _get_script_path():
    """Return absolute path to the clawscope executable / this script."""
    import shutil

    exe = shutil.which("clawscope")
    if exe:
        return os.path.realpath(exe)
    return os.path.realpath(sys.argv[0])


def _write_pid(pid):
    with open(PID_FILE, "w") as f:
        f.write(str(pid))


def _read_pid():
    try:
        with open(PID_FILE) as f:
            return int(f.read().strip())
    except Exception:
        return None


def _is_pid_running(pid):
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _is_macos():
    return sys.platform == "darwin"


def _is_linux():
    return sys.platform.startswith("linux")


def _launchd_running():
    import subprocess

    try:
        result = subprocess.run(
            ["launchctl", "list", LAUNCHD_LABEL], capture_output=True, text=True
        )
        return result.returncode == 0
    except Exception:
        return False


def _systemd_running():
    import subprocess

    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "clawscope"],
            capture_output=True,
        )
        return result.returncode == 0
    except Exception:
        return False


def _service_running():
    if _is_macos():
        return _launchd_running()
    elif _is_linux():
        return _systemd_running()
    # Fallback: check PID file
    pid = _read_pid()
    return pid is not None and _is_pid_running(pid)


def _get_service_pid():
    """Try to get running PID from launchd/systemd/pid file."""
    if _is_macos():
        import subprocess

        try:
            result = subprocess.run(
                ["launchctl", "list", LAUNCHD_LABEL], capture_output=True, text=True
            )
            for line in result.stdout.splitlines():
                line = line.strip()
                if line and not line.startswith('"') and "\t" in line:
                    parts = line.split("\t")
                    if len(parts) >= 1:
                        try:
                            return int(parts[0])
                        except ValueError:
                            pass
        except Exception:
            pass
    elif _is_linux():
        import subprocess

        try:
            result = subprocess.run(
                ["systemctl", "--user", "show", "clawscope", "--property=MainPID"],
                capture_output=True,
                text=True,
            )
            for line in result.stdout.splitlines():
                if line.startswith("MainPID="):
                    pid = int(line.split("=", 1)[1].strip())
                    return pid if pid > 0 else None
        except Exception:
            pass
    return _read_pid()


def _get_uptime_str(pid):
    try:
        import subprocess

        if _is_macos():
            result = subprocess.run(
                ["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True
            )
            return result.stdout.strip() or "?"
        else:
            result = subprocess.run(
                ["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True
            )
            return result.stdout.strip() or "?"
    except Exception:
        return "?"


def _read_cloud_token():
    """Resolve the cloud bearer the dashboard uses for /api/cloud-proxy/*.

    Two sources of truth (audit P0 #5, clawscope-cloud#779):

      1. ``~/.openclaw/openclaw.json`` → ``clawscope.cloudToken`` (legacy
         OpenClaw sidecar path; written by ``clawscope connect``).
      2. ``~/.clawscope/config.json`` → ``api_key`` (the daemon's own
         config, written by ``python -m clawscope.sync`` once the node is
         paired). Validated by the ``cm_`` prefix.

    Without (2) the dashboard would 401 the entire Alerts UI even on
    machines where the daemon is fully cloud-paired but never had the
    OpenClaw sidecar config written.
    """
    # Source 1 — OpenClaw sidecar (existing path, kept first so an explicit
    # `clawscope connect` write wins over the daemon-side copy).
    cfg_path = os.path.expanduser("~/.openclaw/openclaw.json")
    try:
        with open(cfg_path) as f:
            data = json.load(f)
        tok = (data.get("clawscope", {}) or {}).get("cloudToken", "")
        if tok:
            return tok
    except Exception:
        pass
    # Source 2 — daemon's own config (audit P0 #5 fallback).
    daemon_cfg = os.path.expanduser("~/.clawscope/config.json")
    try:
        with open(daemon_cfg) as f:
            data = json.load(f)
        tok = data.get("api_key", "")
        if isinstance(tok, str) and tok.startswith("cm_"):
            return tok
    except Exception:
        pass
    return None


def _write_cloud_token(token):
    cfg_path = os.path.expanduser("~/.openclaw/openclaw.json")
    try:
        with open(cfg_path) as f:
            data = json.load(f)
    except Exception:
        data = {}
    if "clawscope" not in data:
        data["clawscope"] = {}
    data["clawscope"]["cloudToken"] = token
    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    with open(cfg_path, "w") as f:
        json.dump(data, f, indent=2)


# ── One-click cloud connect via GitHub/Google OAuth (dashboard CTA) ────────────
# The local "Enable Cloud Sync" modal can sign the user up AND connect this node
# in one click. We reuse the same loopback browser-bridge as `clawscope connect`:
# start a one-shot 127.0.0.1 listener, hand the cloud OAuth flow our port via
# cli_port=<port>, and the cloud callback redirects the freshly-minted cm_ key
# back to loopback. The key only ever travels over 127.0.0.1. On capture we run
# the full connect (register node -> ~/.clawscope/config.json -> start daemon).
# The dashboard polls _OAUTH_BRIDGE for status.
_OAUTH_BRIDGE = {"status": "idle", "provider": "", "node_id": "", "enc_key": "", "error": ""}


def _full_connect_with_key(api_key):
    """Register this node with a verified cm_ key and start syncing.

    Mirrors the non-interactive parts of `clawscope connect`: validate/register
    the node, preserve or auto-generate the E2E encryption key, write
    ~/.clawscope/config.json, mirror the token into openclaw.json (so the
    dashboard cloud-proxy works), and ensure the sync daemon is running.
    Returns (node_id, enc_key). Never raises for non-fatal issues.
    """
    import platform
    import socket
    from clawscope.sync import validate_key, save_config, generate_encryption_key

    cfg_path = os.path.expanduser("~/.clawscope/config.json")
    saved_node_id, saved_enc = "", ""
    try:
        with open(cfg_path) as _f:
            _c = json.load(_f)
        saved_node_id = _c.get("node_id", "")
        saved_enc = _c.get("encryption_key", "")
    except Exception:
        pass

    hostname = socket.gethostname()
    try:
        result = validate_key(api_key, hostname=hostname, existing_node_id=saved_node_id)
        node_id = result.get("node_id") or saved_node_id or hostname
    except Exception:
        # Network/server hiccup: save config anyway so it syncs once reachable.
        node_id = saved_node_id or hostname

    enc_key = saved_enc or generate_encryption_key()
    config = {
        "api_key": api_key,
        "node_id": node_id,
        "platform": platform.system(),
        "connected_at": __import__("datetime").datetime.now().isoformat(),
        "encryption_key": enc_key,
    }
    save_config(config)
    try:
        _write_cloud_token(api_key)
    except Exception:
        pass

    # Clear the local-only marker so the daemon actually pushes to cloud. A
    # local-only install writes ~/.clawscope/nocloud; without this the connect
    # succeeds but the daemon keeps running LOCAL-ONLY and nothing reaches the
    # cloud (the "0 nodes after Enable Cloud Sync" bug).
    try:
        from clawscope.config import enable_cloud as _enable_cloud
        _enable_cloud()
    except Exception:
        pass

    # (Re)start the sync daemon so it re-reads the new key AND re-evaluates
    # cloud mode. If it is already running in local-only mode, merely "starting
    # if absent" would leave it local-only forever, so we restart unconditionally.
    try:
        if _is_macos():
            if os.path.exists(SYNC_LAUNCHD_PLIST):
                subprocess.run(["launchctl", "kickstart", "-k",
                                f"gui/{os.getuid()}/{SYNC_LAUNCHD_LABEL}"],
                               capture_output=True)
            else:
                _start_daemon_background()
        elif _is_linux():
            _ensure_systemd_service()
            subprocess.run(_systemctl_cmd("restart", "clawscope-sync"), capture_output=True)
        else:
            if _is_sync_running():
                _kill_all_sync_procs()
            _start_daemon_background()
    except Exception:
        pass

    return node_id, enc_key


def _start_oauth_bridge(provider):
    """Start the loopback OAuth bridge and return the cloud start URL (or None).

    The caller (dashboard JS) opens the returned URL in a new browser tab. A
    background thread captures the loopback callback, runs _full_connect_with_key,
    and updates the module-level _OAUTH_BRIDGE the status route reports.
    """
    import http.server
    import threading
    import time as _time
    import urllib.parse as _uparse

    global _OAUTH_BRIDGE
    provider = (provider or "").lower()
    if provider not in ("github", "google"):
        _OAUTH_BRIDGE = {"status": "error", "provider": provider,
                         "node_id": "", "enc_key": "", "error": "Unsupported provider"}
        return None

    app_base = os.environ.get("CLAWSCOPE_APP_BASE", "https://app.clawmetry.com").rstrip("/")
    captured = {}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            params = _uparse.parse_qs(_uparse.urlparse(self.path).query)
            captured["token"] = (params.get("token") or [""])[0]
            ok = captured["token"].startswith("cm_")
            msg = ("You're connected. Return to the ClawScope dashboard."
                   if ok else "Sign-in failed. Return to the dashboard and use email instead.")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>ClawScope</title></head>"
                 "<body style='font-family:sans-serif;background:#0b0f1a;color:#e2e8f0;display:flex;"
                 "align-items:center;justify-content:center;height:100vh;margin:0'>"
                 "<div style='text-align:center'><div style='font-size:40px'>\U0001F99E</div>"
                 "<h2 style='font-weight:700'>" + msg + "</h2></div></body></html>").encode("utf-8")
            )

        def log_message(self, *args):  # silence default stderr request logging
            pass

    try:
        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    except OSError:
        _OAUTH_BRIDGE = {"status": "error", "provider": provider,
                         "node_id": "", "enc_key": "", "error": "Could not start local listener"}
        return None

    port = srv.server_address[1]
    _OAUTH_BRIDGE = {"status": "waiting", "provider": provider,
                     "node_id": "", "enc_key": "", "error": ""}

    def _run():
        global _OAUTH_BRIDGE
        srv.timeout = 1
        deadline = _time.time() + 300
        try:
            while "token" not in captured and _time.time() < deadline:
                srv.handle_request()
        finally:
            srv.server_close()
        tok = captured.get("token", "")
        if not tok.startswith("cm_"):
            _OAUTH_BRIDGE = {"status": "error", "provider": provider, "node_id": "",
                             "enc_key": "", "error": "Sign-in was not completed."}
            return
        try:
            node_id, enc_key = _full_connect_with_key(tok)
            _OAUTH_BRIDGE = {"status": "connected", "provider": provider,
                             "node_id": node_id, "enc_key": enc_key, "error": ""}
        except Exception as e:  # pragma: no cover - defensive
            _OAUTH_BRIDGE = {"status": "error", "provider": provider, "node_id": "",
                             "enc_key": "", "error": str(e)[:200]}

    threading.Thread(target=_run, daemon=True).start()
    return f"{app_base}/api/oauth/{provider}/start?cli_port={port}"


def _build_plist(python_exe, script_path, port, host, log_path="/tmp/clawmetry.log"):
    extra = []
    if host != "127.0.0.1":
        extra += ["<string>--host</string>", f"<string>{host}</string>"]
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python_exe}</string>
        <string>{script_path}</string>
        <string>--no-debug</string>
        <string>--port</string>
        <string>{port}</string>
        {"".join(extra)}
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{log_path}</string>
    <key>StandardErrorPath</key>
    <string>{log_path}</string>
</dict>
</plist>
"""


def _build_systemd_unit(python_exe, script_path, port, host):
    extra = f" --host {host}" if host != "127.0.0.1" else ""
    return f"""[Unit]
Description=ClawScope Dashboard
After=network.target

[Service]
ExecStart={python_exe} {script_path} --no-debug --port {port}{extra}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


# ---------------------------------------------------------------------------
# CLI subcommands
# ---------------------------------------------------------------------------


def cmd_start(args):
    """Start ClawScope as a background daemon."""
    import subprocess

    port = args.port
    host = args.host
    python_exe = sys.executable
    script_path = _get_script_path()

    try:
        print(ARCHITECTURE_OVERVIEW.format(version=__version__, port=port))
    except (ValueError, OSError):
        pass
    try:
        print("Starting dashboard...")
    except (ValueError, OSError):
        pass

    # Before loading daemon: if port is busy, only kill if it's our own stale process
    import socket as _socket

    _s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    _port_busy = _s.connect_ex(("127.0.0.1", port)) == 0
    _s.close()
    if _port_busy:
        _old_pid = None
        try:
            with open(PID_FILE) as _pf:
                _old_pid = int(_pf.read().strip())
        except Exception:
            pass
        if _old_pid:
            try:
                import subprocess as _sp

                _r = _sp.run(
                    ["ps", "-p", str(_old_pid), "-o", "command="],
                    capture_output=True,
                    text=True,
                )
                _cmd = _r.stdout
                if "clawscope" in _cmd or "dashboard.py" in _cmd:
                    import signal as _signal

                    os.kill(_old_pid, _signal.SIGTERM)
                    import time as _time

                    _time.sleep(1)
                else:
                    print(
                        f"❌ Port {port} is in use by another application. Choose a different port with --port."
                    )
                    sys.exit(1)
            except Exception:
                pass
        else:
            print(
                f"❌ Port {port} is in use by another application. Choose a different port with --port."
            )
            sys.exit(1)

    if _is_macos():
        # Write plist
        plist_content = _build_plist(python_exe, script_path, port, host)
        os.makedirs(os.path.dirname(LAUNCHD_PLIST), exist_ok=True)
        with open(LAUNCHD_PLIST, "w") as f:
            f.write(plist_content)

        # Unload if already loaded (ignore errors)
        subprocess.run(["launchctl", "unload", LAUNCHD_PLIST], capture_output=True)
        result = subprocess.run(
            ["launchctl", "load", LAUNCHD_PLIST], capture_output=True, text=True
        )
        if result.returncode != 0:
            print(f"❌ Failed to load service: {result.stderr.strip()}")
            sys.exit(1)

        import time

        time.sleep(1)
        if _launchd_running():
            print(f"[ok] ClawScope started  ->  http://localhost:{port}")
            print("   Auto-starts on login - logs: /tmp/clawmetry.log")
            print("   Stop with: clawscope stop")
        else:
            print(
                "[warn]  Service loaded but may still be starting. Check: clawscope status"
            )

    elif _is_linux():
        unit_content = _build_systemd_unit(python_exe, script_path, port, host)
        os.makedirs(os.path.dirname(SYSTEMD_SERVICE), exist_ok=True)
        with open(SYSTEMD_SERVICE, "w") as f:
            f.write(unit_content)

        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        subprocess.run(
            ["systemctl", "--user", "enable", "clawscope"], capture_output=True
        )
        result = subprocess.run(
            _systemctl_cmd("restart"), capture_output=True, text=True
        )
        if result.returncode != 0:
            print(f"❌ Failed to start service: {result.stderr.strip()}")
            sys.exit(1)

        import time

        time.sleep(1)
        if _systemd_running():
            print(f"[ok] ClawScope started  ->  http://localhost:{port}")
            print("   Auto-starts on login - logs: journalctl --user -u clawscope -f")
            print("   Stop with: clawscope stop")
        else:
            print(
                "[warn]  Service started but may still be initialising. Check: clawscope status"
            )
    else:
        print(
            "[warn]  Daemon mode not supported on this OS. Running in foreground instead."
        )
        _run_server(args)


def cmd_stop(args):
    """Stop the ClawScope dashboard daemon (sync keeps running)."""
    import subprocess

    if _is_macos():
        if not os.path.exists(LAUNCHD_PLIST):
            # Try legacy service name
            _old = os.path.expanduser("~/Library/LaunchAgents/com.clawscope.plist")
            if os.path.exists(_old):
                subprocess.run(["launchctl", "unload", _old], capture_output=True)
                print("[ok] Stopped legacy ClawScope service.")
            else:
                print(
                    "ℹ️  No service file found. ClawScope may not be installed as a service."
                )
            sys.exit(0)
        result = subprocess.run(
            ["launchctl", "unload", LAUNCHD_PLIST], capture_output=True, text=True
        )
        if result.returncode == 0:
            print("[ok] ClawScope dashboard stopped. Cloud sync still running.")
        else:
            print(
                f"[warn]  {result.stderr.strip() or 'Service may already be stopped.'}"
            )
    elif _is_linux():
        # Stop dashboard service (new or legacy name)
        result = subprocess.run(
            _systemctl_cmd("stop", "clawscope-dashboard"),
            capture_output=True,
            text=True,
        )
        # Also try legacy name
        subprocess.run(_systemctl_cmd("stop", "clawscope"), capture_output=True)
        if result.returncode == 0:
            print("[ok] ClawScope dashboard stopped. Cloud sync still running.")
        else:
            print(
                f"[warn]  {result.stderr.strip() or 'Service may already be stopped.'}"
            )
    else:
        # Fallback: kill via PID file
        pid = _read_pid()
        if pid and _is_pid_running(pid):
            os.kill(pid, 15)  # SIGTERM
            print(f"[ok] Sent SIGTERM to PID {pid}.")
        else:
            print("ℹ️  No running ClawScope process found.")


def cmd_restart(args):
    """Restart the ClawScope dashboard daemon (sync keeps running)."""
    import subprocess

    if _is_macos():
        if not os.path.exists(LAUNCHD_PLIST):
            print("ℹ️  No service installed. Use: clawscope start")
            sys.exit(1)
        subprocess.run(["launchctl", "unload", LAUNCHD_PLIST], capture_output=True)
        result = subprocess.run(
            ["launchctl", "load", LAUNCHD_PLIST], capture_output=True, text=True
        )
        if result.returncode == 0:
            print("[ok] ClawScope restarted.")
        else:
            print(f"❌ {result.stderr.strip()}")
            sys.exit(1)
    elif _is_linux():
        result = subprocess.run(
            _systemctl_cmd("restart"), capture_output=True, text=True
        )
        if result.returncode == 0:
            print("[ok] ClawScope restarted.")
        else:
            print(f"❌ {result.stderr.strip()}")
            sys.exit(1)
    else:
        print("[warn]  Daemon mode not supported on this OS.")


def cmd_status(args):
    """Show ClawScope service status."""
    running = _service_running()
    pid = _get_service_pid() if running else None
    uptime = _get_uptime_str(pid) if pid else "--"
    token = _read_cloud_token()
    port = args.port

    if _is_macos():
        svc_type = "launchd"
    elif _is_linux():
        svc_type = "systemd"
    else:
        svc_type = "process"

    status_icon = "[ok] Running" if running else "❌ Stopped"
    cloud_status = "[ok] Connected" if token else "❌ Not connected"

    print(f"""
🦞 ClawScope Status

  Service:   {status_icon} ({svc_type})
  Port:      {port}
  PID:       {pid or "--"}
  Uptime:    {uptime}
  URL:       http://localhost:{port}
  Version:   {__version__}
  Cloud:     {cloud_status}
""")


def _kill_all_sync_procs():
    """Kill ALL running clawscope sync processes (any platform)."""
    import subprocess
    import signal

    try:
        subprocess.run(
            ["pkill", "-9", "-f", "clawscope.*sync"], capture_output=True, timeout=5
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    pid = _read_pid()
    if pid and _is_pid_running(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _is_root():
    return os.geteuid() == 0 if hasattr(os, "geteuid") else False


def _systemctl_cmd(action, service="clawscope-dashboard"):
    """Build systemctl command -- omit --user when running as root."""
    if _is_root():
        return ["systemctl", action, service] if service else ["systemctl", action]
    return (
        ["systemctl", "--user", action, service]
        if service
        else ["systemctl", "--user", action]
    )


def _start_daemon_background():
    """Start sync daemon as a background process (fallback for non-service setups)."""
    import subprocess
    import pathlib as _pl

    proc = subprocess.Popen(
        [sys.executable, "-m", "clawscope.sync"],
        stdout=open(os.devnull, "w"),
        stderr=open(os.devnull, "w"),
        start_new_session=True,
    )
    pid_file = _pl.Path.home() / ".clawscope" / "sync.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(proc.pid))
    print(f"  Sync daemon started (background, PID {proc.pid})")


def _is_sync_running():
    """Check if any clawscope sync process is running."""
    import subprocess

    try:
        r = subprocess.run(
            ["pgrep", "-f", "clawscope.*sync"], capture_output=True, timeout=3
        )
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _ensure_systemd_service():
    """Create systemd service file if needed (supports root and user mode)."""
    import pathlib as _pl
    import subprocess

    if _is_root():
        svc_dir = _pl.Path("/etc/systemd/system")
    else:
        svc_dir = _pl.Path.home() / ".config" / "systemd" / "user"
    svc_path = svc_dir / "clawscope-sync.service"
    svc_dir.mkdir(parents=True, exist_ok=True)
    python_bin = sys.executable
    home = _pl.Path.home()
    target = "multi-user.target" if _is_root() else "default.target"
    svc_content = f"""[Unit]
Description=ClawScope Sync Daemon
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={python_bin} -m clawscope.sync
Restart=always
RestartSec=10
Environment=HOME={home}

[Install]
WantedBy={target}
"""
    svc_path.write_text(svc_content)
    if _is_root():
        subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        subprocess.run(["systemctl", "enable", "clawscope-sync"], capture_output=True)
    else:
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        subprocess.run(
            ["systemctl", "--user", "enable", "clawscope-sync"], capture_output=True
        )


def cmd_connect(args):
    """Connect to ClawScope Cloud."""
    import subprocess
    import pathlib

    print()
    print("ClawScope Cloud Connect")
    print()

    # Stop existing sync processes (but leave dashboard running)
    _kill_all_sync_procs()
    if _is_macos() and os.path.exists(SYNC_LAUNCHD_PLIST):
        subprocess.run(["launchctl", "unload", SYNC_LAUNCHD_PLIST], capture_output=True)
    elif _is_linux():
        subprocess.run(_systemctl_cmd("stop", "clawscope-sync"), capture_output=True)
    print("  Stopped existing sync daemon")

    token = getattr(args, "key", None) or ""
    if not token:
        print("  1. Go to: https://clawmetry.com/connect")
        print("  2. Sign in and copy your API key (starts with cm_)")
        print()
        try:
            token = input("  Paste your API key: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.")
            sys.exit(0)

    if not token.startswith("cm_"):
        print("Invalid key -- must start with cm_")
        sys.exit(1)

    # Clear old sync state so new account gets full initial sync
    state_file = pathlib.Path.home() / ".clawscope" / "sync-state.json"
    if state_file.exists():
        state_file.unlink()
        print("  Cleared previous sync state")

    _write_cloud_token(token)
    # Opt-in to cloud: clear any local-only marker so the daemon pushes.
    try:
        from clawscope.config import enable_cloud as _enable_cloud
        if _enable_cloud():
            print("  Re-enabled cloud sync (was local-only)")
    except Exception:
        pass
    print()
    print(
        f"  Connected! View your fleet at: https://app.clawmetry.com/fleet/?token={token}"
    )
    print()

    # Install + start service
    if _is_macos():
        if os.path.exists(LAUNCHD_PLIST):
            subprocess.run(["launchctl", "load", LAUNCHD_PLIST], capture_output=True)
            subprocess.run(["launchctl", "start", LAUNCHD_LABEL], capture_output=True)
            print("  Sync daemon started (launchd)")
        else:
            try:
                cmd_start(type("Args", (), {})())
            except SystemExit:
                _start_daemon_background()
    elif _is_linux():
        _ensure_systemd_service()
        subprocess.run(_systemctl_cmd("restart", "clawscope-sync"), capture_output=True)
        print("  Sync daemon started (systemd)")
    else:
        _start_daemon_background()

    # Verify after 3s
    import time

    time.sleep(3)
    if _is_sync_running():
        print("  Sync daemon is running -- your node will appear in ~60 seconds")
    else:
        # Last resort: start in background
        print("  Service didn't start, trying background mode...")
        _start_daemon_background()
        time.sleep(2)
        if _is_sync_running():
            print("  Sync daemon is running -- your node will appear in ~60 seconds")
        else:
            print("  Could not start daemon. Check: cat ~/.clawscope/sync.log")


def cmd_uninstall(args):
    """Stop and remove the ClawScope service."""
    import subprocess

    print("🗑️  Uninstalling ClawScope service...")

    if _is_macos():
        if os.path.exists(LAUNCHD_PLIST):
            subprocess.run(["launchctl", "unload", LAUNCHD_PLIST], capture_output=True)
            os.remove(LAUNCHD_PLIST)
            print(f"  Removed: {LAUNCHD_PLIST}")
        else:
            print("  No launchd service found.")
    elif _is_linux():
        subprocess.run(_systemctl_cmd("stop"), capture_output=True)
        subprocess.run(_systemctl_cmd("disable"), capture_output=True)
        if os.path.exists(SYSTEMD_SERVICE):
            os.remove(SYSTEMD_SERVICE)
            print(f"  Removed: {SYSTEMD_SERVICE}")
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    else:
        print("  Daemon mode not supported on this OS.")

    # Remove PID file if present
    if os.path.exists(PID_FILE):
        os.remove(PID_FILE)

    print("[ok] ClawScope service removed.")


_SERVER_HOST = None  # populated by _run_server; routes/meta.py reads this for the
                     # /api/auth/detected-token bind-host gate.


def _print_login_url_banner(port, host, token):
    """Print a one-click /auth?token= URL when GATEWAY_TOKEN is set (#1356 PR-D).

    Behavior:
      - If token is empty/None -> no-op (preserves prior banner output).
      - If host binds publicly (0.0.0.0 / ::), still print but reference
        ``localhost`` so the link only works from the local machine.
      - Always uses the URL framing (never logs the bare token alone).
    """
    if not token:
        return
    # Always frame the token inside the /auth URL; never print the bare token.
    # 0.0.0.0 / :: are bind-all sentinels; the user clicks from localhost.
    public_binds = ("0.0.0.0", "::", "")
    display_host = "localhost" if host in public_binds else host
    url = f"http://{display_host}:{port}/auth?token={token}"
    print(f"  -> {url}  (one-click sign-in)")


def _run_server(args):
    global _SERVER_HOST
    _SERVER_HOST = getattr(args, "host", None)
    import sys as _sys

    # Windows: guard against closed/detached stdout/stderr before Flask or
    # click try to use them.  Two scenarios cause problems:
    #
    #   1. pythonw.exe / Start-Process / GUI launchers close the standard
    #      handles at startup.  click._winconsole._is_console() calls
    #      f.fileno() on sys.stdout, which raises:
    #        ValueError: I/O operation on closed file
    #      (reported in GH#264, reproduced on Python 3.11 Windows 10/11)
    #
    #   2. Normal CMD terminal with CP1252 encoding: box-drawing chars and
    #      emoji crash with UnicodeEncodeError.
    #
    # Strategy:
    #   a) Try fileno() first — if it raises, the stream is closed/detached;
    #      replace with a devnull sink so click/Flask banners never crash.
    #   b) If the stream is open, reconfigure() to UTF-8 (Python 3.7+).
    if _sys.platform == "win32":
        import io as _io

        for _attr in ("stdout", "stderr"):
            _stream = getattr(_sys, _attr, None)
            if _stream is None:
                # Completely absent — attach a null sink
                try:
                    setattr(_sys, _attr, open(os.devnull, "w", encoding="utf-8"))
                except OSError:
                    setattr(_sys, _attr, _io.StringIO())
                continue
            try:
                _stream.fileno()  # raises ValueError/OSError when closed
            except (AttributeError, ValueError, OSError):
                # Stream is closed or has no real file descriptor.
                # Replace with devnull so click._winconsole never calls fileno().
                try:
                    setattr(_sys, _attr, open(os.devnull, "w", encoding="utf-8"))
                except OSError:
                    setattr(_sys, _attr, _io.StringIO())
                continue
            # Stream is open — reconfigure to UTF-8 to avoid CP1252 issues.
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, Exception):
                pass
    """Start the Flask server (foreground). Called by foreground mode and cmd_start on unsupported OS."""
    detect_config(args)
    _load_gw_config()

    # Parse --monitor-service flags
    global EXTRA_SERVICES, MC_URL
    for svc_spec in args.monitor_service:
        if ":" in svc_spec:
            name, port_str = svc_spec.rsplit(":", 1)
            try:
                EXTRA_SERVICES.append(
                    {"name": name.strip(), "port": int(port_str.strip())}
                )
            except ValueError:
                print(
                    f"[warn]  Invalid --monitor-service format: {svc_spec} (expected NAME:PORT)"
                )
        else:
            print(
                f"[warn]  Invalid --monitor-service format: {svc_spec} (expected NAME:PORT)"
            )

    if args.mc_url:
        MC_URL = args.mc_url
    elif not MC_URL:
        MC_URL = os.environ.get("MC_URL", "")

    global METRICS_FILE
    if args.metrics_file:
        METRICS_FILE = os.path.expanduser(args.metrics_file)
    elif os.environ.get("OPENCLAW_METRICS_FILE"):
        METRICS_FILE = os.path.expanduser(os.environ["OPENCLAW_METRICS_FILE"])

    global SSE_MAX_SECONDS, MAX_LOG_STREAM_CLIENTS, MAX_HEALTH_STREAM_CLIENTS
    sse_max = args.sse_max_seconds
    if sse_max is None:
        env_sse_max = os.environ.get("OPENCLAW_SSE_MAX_SECONDS", "").strip()
        if env_sse_max:
            try:
                sse_max = int(env_sse_max)
            except ValueError:
                sse_max = None
    if sse_max is not None and sse_max > 0:
        SSE_MAX_SECONDS = sse_max
    MAX_LOG_STREAM_CLIENTS = max(1, args.max_log_stream_clients)
    MAX_HEALTH_STREAM_CLIENTS = max(1, args.max_health_stream_clients)

    _load_metrics_from_disk()
    _start_metrics_flush_thread()

    global _history_db, _history_collector
    if _HAS_HISTORY:
        history_db_path = os.environ.get("CLAWSCOPE_HISTORY_DB", None)
        _history_db = HistoryDB(history_db_path)
        _history_collector = HistoryCollector(_history_db, _gw_invoke)
        _history_collector.start()

    global FLEET_API_KEY, FLEET_DB_PATH
    if args.fleet_api_key:
        FLEET_API_KEY = args.fleet_api_key
    if args.fleet_db:
        FLEET_DB_PATH = os.path.expanduser(args.fleet_db)
    try:
        _fleet_init_db()
    except Exception as _fleet_exc:
        db_path = _fleet_db_path()
        print(
            f"\n[clawscope] ERROR: Could not initialise fleet database at {db_path!r}\n"
            f"  Cause: {_fleet_exc}\n\n"
            f"  Try one of:\n"
            f"    1. Ensure the directory exists and is writable:\n"
            f"         mkdir -p ~/.clawscope && chmod 700 ~/.clawscope\n"
            f"    2. Specify a custom path:\n"
            f"         clawscope --fleet-db /tmp/fleet.db\n",
            flush=True,
        )
        raise SystemExit(1) from _fleet_exc
    _budget_init_db()
    _detect_heartbeat_interval()
    _start_fleet_maintenance_thread()
    _start_budget_monitor_thread()
    _start_session_health_thread()
    # Weekly Insights Digest cron — gated by CLAWSCOPE_INSIGHTS=1 (no-op
    # when the flag is unset). Daemon thread, dies with the process.
    try:
        from clawscope.insights import start_weekly_scheduler
        if start_weekly_scheduler():
            print("  Insights:   [ok] Weekly digest cron registered (Mon 9am local)")
    except Exception as _ins_exc:
        print(f"  Insights:   [warn] cron not started: {_ins_exc}")

    try:
        print(BANNER.format(version=__version__))
        print(f"  Workspace:  {WORKSPACE}")
        print(f"  Sessions:   {SESSIONS_DIR}")
        print(f"  Logs:       {LOG_DIR}")
        print(f"  Metrics:    {_metrics_file_path()}")
        if _HAS_OTEL_PROTO:
            print("  OTLP:       [ok] Ready (opentelemetry-proto installed)")
        print(f"  User:       {USER_NAME}")
        print(
            f"  Mode:       {'[dev]  Dev (auto-reload ON)' if args.debug else '[prod] Prod (auto-reload OFF)'}"
        )
        print(
            f"  SSE Limits: {SSE_MAX_SECONDS}s max duration - logs {MAX_LOG_STREAM_CLIENTS} clients - health {MAX_HEALTH_STREAM_CLIENTS} clients"
        )
        print(f"  Fleet DB:   {_fleet_db_path()}")
        print(
            f"  Fleet Auth: {'Enabled (key set)' if FLEET_API_KEY else 'Open (no key - set --fleet-api-key for production)'}"
        )
        if _HAS_HISTORY and _history_db:
            print(f"  History DB: {_history_db.db_path}")
        else:
            print("  History:    Disabled (history.py not found)")
        print()

        warnings, tips = validate_configuration()
        if warnings or tips:
            print("[check] Configuration Check:")
            for warning in warnings:
                print(f"  {warning}")
            for tip in tips:
                print(f"  {tip}")
            print()
            if warnings:
                print(
                    "[tip] The dashboard will work with limited functionality. See tips above for full experience."
                )
                print()
    except (ValueError, OSError):
        pass  # stdout may be closed/redirected on Windows

    try:
        local_ip = get_local_ip()
        public_ip = get_public_ip()
        print(f"  -> http://localhost:{args.port}")
        if local_ip != "127.0.0.1":
            print(f"  -> http://{local_ip}:{args.port}  (LAN)")
        if public_ip and public_ip != local_ip:
            print(
                f"  -> http://{public_ip}:{args.port}  (Public - ensure port is open)"
            )
        if _HAS_OTEL_PROTO:
            print(f"  -> OTLP endpoint: http://{local_ip}:{args.port}/v1/metrics")
        # One-click login URL when gateway token was detected (#1356 PR-D).
        # Defense against shoulder-surfing screenshots: only the framed URL is
        # printed (never the bare token), and only on the interactive startup
        # banner (stdout). We never log this line to /tmp/clawmetry.log because
        # the daemon-mode launcher redirects only the noisy server output, not
        # this one-shot banner that runs before serve().
        try:
            _print_login_url_banner(args.port, args.host, GATEWAY_TOKEN)
        except Exception:
            pass  # Never let banner printing break the dashboard
        print()
        # Cloud nudge — only if not already connected
        _already_connected = bool(
            os.environ.get("CLAWSCOPE_API_KEY") or os.environ.get("CLAWSCOPE_NODE_ID")
        )
        if not _already_connected:
            _sep = "  -" if sys.platform == "win32" else "  \u2500"
            print(_sep * 25)
            print()
            _globe = "[web]" if sys.platform == "win32" else "🌐 "
            _lock = "[enc]" if sys.platform == "win32" else "🔒 "
            print(
                f"  {_globe}  Run clawscope connect to access your dashboard from app.clawmetry.com"
            )
            print(
                f"      {_lock}  E2E encrypted with your local key — decrypted in the dashboard on demand."
            )
            print("      Free 7-day trial · no credit card required.")
            print()

        if not args.debug:
            print("  Tip: run as background service with: clawscope start")
            print()
    except (ValueError, OSError):
        pass  # stdout may be closed/redirected on Windows

    if args.debug:
        # Dev mode -- use Flask's reloader
        app.run(
            host=args.host, port=args.port, debug=True, use_reloader=True, threaded=True
        )
    else:
        # Prod mode -- use Waitress (no WSGI warning, multi-threaded)
        try:
            from waitress import serve

            # threads=32: each SSE stream (health, logs, flow) holds a thread
            # for its lifetime. Older 8-thread default got exhausted after 2-3
            # tab reloads, leaving new requests stuck pending. 32 gives ~10 tabs
            # of headroom before queuing.
            serve(app, host=args.host, port=args.port, threads=32, channel_timeout=120)
        except ImportError:
            # Waitress not installed -- fall back to Flask dev server.
            # On Windows with redirected stdout (e.g. Start-Process),
            # Flask/Click banner printing crashes on closed file handles.
            # Unconditionally redirect to devnull on Windows to prevent it.
            import logging

            log = logging.getLogger("werkzeug")
            log.setLevel(logging.ERROR)
            if os.name == "nt":
                sys.stdout = open(os.devnull, "w", encoding="utf-8")
                sys.stderr = open(os.devnull, "w", encoding="utf-8")
            app.run(
                host=args.host,
                port=args.port,
                debug=False,
                use_reloader=False,
                threaded=True,
            )


def _init_data_provider():
    """Phase 3: Initialize the active DataProvider after path detection."""
    try:
        from clawscope.providers import init_providers

        return init_providers(
            sessions_dir=SESSIONS_DIR or "",
            log_dir=LOG_DIR or "",
            workspace=WORKSPACE or "",
            metrics_file=METRICS_FILE or "",
        )
    except Exception:
        return None



def main():
    # -----------------------------------------------------------------------
    # Build a shared parent parser for options that apply to all subcommands
    # (and to foreground mode when no subcommand is given).
    # -----------------------------------------------------------------------
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--port", "-p", type=int, default=8900, help="Port (default: 8900)"
    )
    shared.add_argument(
        "--host", "-H", type=str, default="127.0.0.1", help="Host (default: 127.0.0.1)"
    )
    shared.add_argument("--workspace", "-w", type=str, help="Agent workspace directory")
    shared.add_argument(
        "--data-dir", "-d", type=str, help="OpenClaw data directory (e.g. ~/.openclaw)."
    )
    shared.add_argument(
        "--openclaw-dir",
        type=str,
        help="OpenClaw config directory (default: ~/.openclaw). Env: CLAWSCOPE_OPENCLAW_DIR",
    )
    shared.add_argument("--log-dir", "-l", type=str, help="Log directory")
    shared.add_argument(
        "--sessions-dir",
        "-s",
        type=str,
        help="Sessions directory (transcript .jsonl files)",
    )
    shared.add_argument(
        "--metrics-file", "-m", type=str, help="Path to metrics persistence JSON file"
    )
    shared.add_argument("--name", "-n", type=str, help="Your name (shown in Flow tab)")
    shared.add_argument("--debug", dest="debug", action="store_true", default=True)
    shared.add_argument(
        "--no-debug",
        dest="debug",
        action="store_false",
        help="Disable debug mode and auto-reload",
    )
    shared.add_argument("--sse-max-seconds", type=int, default=None)
    shared.add_argument("--max-log-stream-clients", type=int, default=10)
    shared.add_argument("--max-health-stream-clients", type=int, default=10)
    shared.add_argument(
        "--monitor-service", action="append", default=[], metavar="NAME:PORT"
    )
    shared.add_argument("--mc-url", type=str)
    shared.add_argument("--fleet-api-key", type=str)
    shared.add_argument("--fleet-db", type=str)

    # -----------------------------------------------------------------------
    # Top-level parser
    # -----------------------------------------------------------------------
    parser = argparse.ArgumentParser(
        prog="clawscope",
        description=HELP_TEXT.format(version=__version__),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[shared],
    )

    class _SafeVersion(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            try:
                import sys

                sys.stdout.write(f"clawscope {__version__}\n")
                sys.stdout.flush()
            except Exception:
                pass
            parser.exit()

    parser.add_argument(
        "--version", "-v", nargs=0, action=_SafeVersion, help="Show version"
    )

    subparsers = parser.add_subparsers(dest="command", metavar="command")

    # clawscope start
    p_start = subparsers.add_parser(
        "start",
        parents=[shared],
        add_help=True,
        help="Start ClawScope as a background service",
    )

    # clawscope stop
    p_stop = subparsers.add_parser(
        "stop", parents=[shared], add_help=True, help="Stop the background service"
    )

    # clawscope restart
    p_restart = subparsers.add_parser(
        "restart",
        parents=[shared],
        add_help=True,
        help="Restart the background service",
    )

    # clawscope status
    p_status = subparsers.add_parser(
        "status",
        parents=[shared],
        add_help=True,
        help="Show service status, port, and uptime",
    )

    # clawscope connect
    p_connect = subparsers.add_parser(
        "connect", parents=[shared], add_help=True, help=argparse.SUPPRESS
    )

    # clawscope uninstall
    p_uninstall = subparsers.add_parser(
        "uninstall",
        parents=[shared],
        add_help=True,
        help="Remove the background service",
    )

    # clawscope help (alias)
    subparsers.add_parser("help", add_help=True, help="Show this help message")

    args = parser.parse_args()

    # "clawscope help" -> print help and exit
    if args.command == "help":
        try:
            parser.print_help()
        except (ValueError, OSError):
            pass
        sys.exit(0)

    # Dispatch to subcommand handlers
    if args.command == "start":
        cmd_start(args)
    elif args.command == "stop":
        cmd_stop(args)
    elif args.command == "restart":
        cmd_restart(args)
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "connect":
        cmd_connect(args)
    elif args.command == "uninstall":
        cmd_uninstall(args)
    else:
        # No subcommand -> foreground server (original behaviour)
        try:
            print(ARCHITECTURE_OVERVIEW.format(version=__version__, port=args.port))
        except (ValueError, OSError):
            pass
        try:
            print("Starting dashboard...")
            print()
        except (ValueError, OSError):
            pass
        _run_server(args)


if __name__ == "__main__":
    main()
