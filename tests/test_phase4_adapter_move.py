"""Tests for the OSS-side cleanup after Phase 4 moved 10 paid runtime
adapters to clawscope-pro.

Verifies that:
* OSS clawscope/adapters/ only contains the base + registry + the two
  Free runtime adapters (openclaw, nemo).
* ``clawscope/sync.py:_FAMILY_ADAPTER_SPECS`` points at
  ``clawscope_pro.adapters.*`` import paths.
* ``_family_adapter_classes()`` returns an empty list when
  clawscope-pro is not installed (every import fails defensively),
  and the registry still has the Free OpenClaw adapter.
"""
from __future__ import annotations

import importlib
import sys


def test_oss_only_keeps_base_registry_openclaw_nemo():
    """The OSS adapters package must only ship the Free adapters."""
    from clawscope import adapters as _a

    # The Free runtimes + the mechanism are still importable.
    from clawscope.adapters import base, registry, openclaw, nemo  # noqa: F401

    # The paid adapter modules MUST NOT exist in OSS anymore.
    for name in (
        "claude_code", "codex", "cursor", "aider", "goose",
        "opencode", "qwen_code", "hermes", "picoclaw", "nanoclaw",
    ):
        try:
            importlib.import_module(f"clawscope.adapters.{name}")
        except ImportError:
            continue
        raise AssertionError(
            f"clawscope.adapters.{name} unexpectedly importable from OSS; "
            "it should have moved to clawscope_pro.adapters."
        )


def test_family_adapter_specs_target_clawscope_pro():
    """Sync's adapter discovery list must point at clawscope-pro, not OSS."""
    from clawscope import sync as _s

    specs = _s._FAMILY_ADAPTER_SPECS
    assert len(specs) == 10, f"expected 10 paid adapters, got {len(specs)}"
    for module_name, class_name in specs:
        assert module_name.startswith("clawscope_pro.adapters."), (
            f"sync._FAMILY_ADAPTER_SPECS still references OSS path: "
            f"{module_name}.{class_name}"
        )


def test_family_adapter_classes_empty_when_pro_absent(monkeypatch):
    """When clawscope-pro is not installed, _family_adapter_classes()
    returns []; each per-adapter import fails defensively and the daemon
    proceeds with the Free runtimes only."""
    monkeypatch.setitem(sys.modules, "clawscope_pro", None)
    monkeypatch.setitem(sys.modules, "clawscope_pro.adapters", None)
    for name in (
        "claude_code", "codex", "cursor", "aider", "goose",
        "opencode", "qwen_code", "hermes", "picoclaw", "nanoclaw",
    ):
        monkeypatch.setitem(sys.modules, f"clawscope_pro.adapters.{name}", None)

    from clawscope import sync as _s
    classes = _s._family_adapter_classes()
    # Empty when nothing is importable; daemon falls back to OpenClaw + NeMo.
    assert classes == []
