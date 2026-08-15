"""routes/_llm.py — shared Anthropic LLM helpers (local-only).

Extracted from the removed ``routes/advisor.py`` so the local "Dives"
natural-language-SQL feature (``routes/dives.py``) keeps its LLM dispatch
without depending on the deleted Advisor blueprint.

Auth strategy (zero-config preferred, env-var fallback):
  1. Re-use OpenClaw's existing anthropic OAuth profile.
  2. Fall back to ``ANTHROPIC_API_KEY`` env var.
  3. Fall back to shelling out to the authenticated ``claude`` CLI.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MODEL = "claude-opus-4-5-20250929"
FALLBACK_MODEL = "claude-haiku-4-5-20251001"
MAX_ANSWER_TOKENS = 800
REQUEST_TIMEOUT_SEC = 30

SYSTEM_PROMPT = (
    "You are ClawScope Advisor. You help operators of OpenClaw AI agents "
    "understand what their agents are doing, why a run cost what it did, "
    "which tools are failing, and what to fix next. "
    "You are reading the operator's own dashboard data. "
    "Answer in 2-4 short paragraphs. Cite specific events or sessions by id. "
    "If the data is insufficient to answer, say so explicitly and suggest "
    "what the operator should look at next."
)


def _read_anthropic_key_from_openclaw_config() -> str | None:
    """Best-effort scan of OpenClaw's config + insights store for an
    Anthropic API key the operator has already set up. Returns the raw key
    string or ``None`` if nothing usable is found."""
    home = os.environ.get("OPENCLAW_HOME") or os.path.expanduser("~/.openclaw")
    candidates: list[str] = []

    try:
        ins_path = os.path.join(home, ".clawscope", "insights_config.json")
        if os.path.isfile(ins_path):
            with open(ins_path) as f:
                cfg = json.load(f)
            k = (cfg.get("anthropic_api_key") or "").strip()
            if k:
                candidates.append(k)
    except Exception:
        pass

    try:
        oc_path = os.path.join(home, "openclaw.json")
        if os.path.isfile(oc_path):
            with open(oc_path) as f:
                oc = json.load(f)
            probes = (
                ((oc.get("plugins") or {}).get("entries") or {}).get("anthropic") or {},
                ((oc.get("providers") or {}).get("anthropic") or {}),
                ((oc.get("auth") or {}).get("profiles") or {}).get("anthropic:api-key") or {},
            )
            for blob in probes:
                if not isinstance(blob, dict):
                    continue
                for field in ("apiKey", "api_key", "key", "token"):
                    v = blob.get(field)
                    if isinstance(v, str) and v.strip().startswith("sk-"):
                        candidates.append(v.strip())
    except Exception:
        pass

    try:
        env_path = os.path.join(home, "service-env", "ai.openclaw.gateway.env")
        if os.path.isfile(env_path):
            with open(env_path) as f:
                txt = f.read()
            for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY"):
                m = re.search(
                    r"^\s*(?:export\s+)?" + re.escape(name) + r"\s*=\s*['\"]?(sk-[A-Za-z0-9\-_]+)",
                    txt,
                    re.MULTILINE,
                )
                if m:
                    candidates.append(m.group(1))
    except Exception:
        pass

    return candidates[0] if candidates else None


def _load_anthropic_auth() -> tuple[str | None, str | None]:
    """Return (mode, credential).

    mode is one of "api_key", "claude_cli", or None (nothing configured).
    """
    for env_name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY"):
        api_key = os.environ.get(env_name, "").strip()
        if api_key:
            return "api_key", api_key

    auto_key = _read_anthropic_key_from_openclaw_config()
    if auto_key:
        return "api_key", auto_key

    claude_bin = shutil.which("claude")
    if claude_bin:
        profile_path = os.path.expanduser(
            "~/.openclaw/agents/main/agent/auth-profiles.json"
        )
        has_profile = False
        if os.path.isfile(profile_path):
            try:
                with open(profile_path) as f:
                    data = json.load(f)
                has_profile = bool(
                    (data.get("profiles") or {}).get("anthropic:claude-cli", {}).get("access")
                )
            except Exception:
                pass
        if has_profile:
            return "claude_cli", claude_bin

    return None, None


def _call_anthropic_api(
    api_key: str,
    prompt: str,
    system: str | None = None,
    max_tokens: int = MAX_ANSWER_TOKENS,
    timeout: int = REQUEST_TIMEOUT_SEC,
) -> dict:
    """Direct call to /v1/messages with a real ANTHROPIC_API_KEY."""
    body = {
        "model": DEFAULT_MODEL,
        "max_tokens": max_tokens,
        "system": system or SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": prompt}],
    }
    headers = {
        "Content-Type": "application/json",
        "anthropic-version": ANTHROPIC_VERSION,
        "x-api-key": api_key,
    }
    req = urllib.request.Request(
        ANTHROPIC_URL,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        return {"_error": True, "status": e.code, "body": raw[:500]}
    except Exception as e:
        return {"_error": True, "status": 0, "body": str(e)[:500]}


def _call_via_claude_cli(
    claude_bin: str,
    prompt: str,
    system: str | None = None,
    timeout: int = REQUEST_TIMEOUT_SEC,
) -> dict:
    """Shell out to `claude -p` so OAuth-only users still work."""
    full_prompt = (system or SYSTEM_PROMPT) + "\n\n---\n\n" + prompt
    try:
        proc = subprocess.run(
            [claude_bin, "-p"],
            input=full_prompt,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"_error": True, "status": 504, "body": "claude CLI timed out"}
    except Exception as e:
        return {"_error": True, "status": 0, "body": str(e)[:500]}

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return {"_error": True, "status": proc.returncode, "body": err[:500]}

    answer_text = (proc.stdout or "").strip()
    return {
        "model": "claude-cli",
        "content": [{"type": "text", "text": answer_text}],
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }
