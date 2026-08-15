"""clawscope/waste_flags.py — local-only per-run waste-flag surface.

Local-only build: waste heuristics are no longer shipped as a paid
extension. Every computation returns a safe empty/default value so the
downstream callers (routes/sessions.py, routes/overview.py, sync.py)
keep working unchanged.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

logger = logging.getLogger("clawscope.waste_flags")


# ── public surface ─────────────────────────────────────────────────────────────


def compute_flags(signals: Any) -> list[dict]:
    """Compute per-run waste flags. Local-only build always returns ``[]``."""
    return []


def compute_signals_from_events(events: Iterable[dict]) -> dict:
    """Reduce events into the signal dict ``compute_flags`` consumes.

    Local-only build returns ``{}``.
    """
    return {}


def runtime_from_session_id(session_id: Any) -> str:
    """Map a session id prefix to a runtime label. Local-only always
    returns ``"openclaw"`` (the only runtime)."""
    return "openclaw"


def severity_from_counts(error_count: Any, flag_count: Any) -> str:
    """Map error + flag counts to a severity label. Local-only default is
    ``"info"`` (no flagging)."""
    return "info"


def event_is_real_error(event: Any) -> bool:
    """True when an event is a real error (not benign / not corrected).

    Local-only build returns ``False`` (conservative for the dashboard's
    error counters).
    """
    return False
