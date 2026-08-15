"""clawmetry/error_signal.py — local-only error-triage surface.

Local-only build: the benign-error filter and corrected-is-error
heuristics are no longer shipped as a paid extension. Every call returns
a safe default so the downstream callers (sync.py, local_store.py) keep
working unchanged.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("clawmetry.error_signal")


# ── public surface ─────────────────────────────────────────────────────────────


def is_benign_tool_error(text: Any) -> bool:
    """True when the tool-result text matches a known benign pattern.

    Local-only build always returns ``False`` (no benign classification).
    """
    return False


def extract_tool_result_text(data: Any) -> str:
    """Pull the human-readable text out of a tool-result event.

    Local-only build returns ``""``.
    """
    return ""


def corrected_is_error(raw_is_error: Any, result_text: Any) -> bool:
    """Corrected ``is_error`` flag. Local-only build returns the raw value
    coerced to bool (no correction)."""
    return bool(raw_is_error)
