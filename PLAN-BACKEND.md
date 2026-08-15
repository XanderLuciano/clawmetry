# PLAN-BACKEND — ClawMetry Backend Refactor Scope

> Source of truth for the backend/frontend split. Authoritative as of **2026-08-14**.
> Repo: `clawlytics` (fork of `vivekchand/clawmetry`, branch `main`), version `0.12.535`.

## 0. Goal (owner intent)

Split the monolith into a clean **backend / frontend**:

- **Backend** becomes a **local-only diagnostic/analytics API for OpenClaw**.
- **Remove** all paywall / entitlement / licensing machinery.
- **Remove** all cloud / remote-server / SaaS dependencies.
- **Drop** support for every non-OpenClaw runtime (keep OpenClaw only).
- **Frontend** is a new Nuxt app that consumes this API over HTTP.

This document inventories what exists today, classifies every significant module, enumerates the API surface the Nuxt frontend will need, and gives a concrete delete/strip list with breakage notes.

---

## 1. Architecture Map — how the backend works today

### 1.1 The three Python entry points

| Entry point | File | What it does |
|---|---|---|
| `clawmetry` CLI | `clawmetry/cli.py` (3,978 lines) | The real CLI. Subcommands: `connect`, `disconnect`, `sync`, `status`, `onboard`, `account`, `proxy`, `mcp`, `eval`, `eval-regression`, `update`, `activate`, `license`, `tier`, `runtimes`, `features`, `verify-integrity`, `uninstall`. `main()` at line 3481. |
| `python -m clawmetry` | `clawmetry/__main__.py` | One-liner delegating to `clawmetry.cli.main`. |
| `dashboard.py` | `dashboard.py` (18,996 lines, ~886 KB) | The **legacy single-file Flask monolith**. `__version__ = "0.12.535"` (line 261). Creates the Flask `app` (line 8553 region), registers ~60 feature Blueprints (lines 11522–11607), serves the embedded HTML/CSS/JS SPA as template strings, and runs Waitress on `:8900` (`_run_server`, line 18787; `main()` argparse dispatcher, line 18837). |
| Claude Code dashboard | `dashboard_claudecode.py` (1,363 lines) | Standalone Flask app for the **Claude Code** runtime (`~/.claude/projects/`). Non-OpenClaw → **remove**. |

### 1.2 The sync daemon — `clawmetry/sync.py` (19,058 lines, ~826 KB)

This is the **write-side** of the system. It runs as a launchd/systemd service (`clawmetry sync`), and does two jobs that must be separated:

1. **Local ingest (KEEP):** reads OpenClaw filesystem data and writes it to DuckDB.
   - `sync_sessions()` (line 2207), `sync_claude_cli_sessions()` (3683), `sync_openclaw_claude_sessions_via_index()` (4657), `sync_openclaw_claude_sessions()` (4106), `sync_channel_messages()` (5002), `sync_memory()` (10469), `sync_crons()` (9603), `sync_cron_runs()` (9887), `sync_run_ledger()` (9992), `sync_tool_policy()` (10125), `sync_session_metadata()` (10203), `sync_system_snapshot()`, `capture_gateway_metric()` (5644), `capture_bootstrap_if_present()` (10670), `sync_voice_log_events()` (5222), `sync_intercepted_events()` (5306), `sync_logs()` (5099).
   - `run_daemon()` at line 16862; main ingest loop `while True` at line 17475.

2. **Cloud sync (REMOVE):** pushes an AES-256-GCM E2E-encrypted snapshot to the SaaS and drives a heartbeat loop.
   - `INGEST_URL = "https://ingest.clawmetry.com"` (line 290).
   - `send_heartbeat()` (6977), `_post()` (1006), `encrypt_payload()`/`decrypt_payload()` (621/634), `generate_encryption_key()` (555), `_sync_auto_update_with_plan()` (1158), `_persist_cloud_plan_to_disk()` (1216), `_update_trial_state()` (1276), `_sync_allowed()` (1332), `get_machine_id()` (1340), `validate_key()` (1407), `_dlq_replay()` (705), `start_claim_watcher()`.
   - `run_daemon()` eagerly calls `auto_provision_pro()` / `_ext_load()` / `ensure_pro_on_path()` (from `license.py`) — **all removed**.
   - Cloud remote-control actions dispatched in-daemon: `_dispatch_pending_queries()` (9384), `_dispatch_pending_action()` (8137), `_action_process_control()` (8208), `_action_selfevolve_*`, `_action_cron_*`, `_action_dives_query()` — these re-implement what the dashboard already does via gateway RPC; the cloud relay path is removed, the local equivalents (via `routes/local_query.py` + gateway RPC) remain.

> There is already a **local-only escape hatch**: `clawmetry/config.py` → `is_cloud_disabled()` (honors `CLAWMETRY_NO_CLOUD=1` or `~/.clawmetry/nocloud`). The refactor makes **local-only the only mode** and deletes the cloud branch entirely rather than gating it.

### 1.3 The DuckDB store — `clawmetry/local_store.py` (11,548 lines, ~520 KB)

The **single data layer**. `LocalStore` class (line 1619) with a ring-buffer → flush → WAL durability model:

- `ingest(event)` (1866) appends to an in-memory `deque` (max 10,000); a background flusher (`_flusher_loop`, 4759) commits batches (`_flush_now_locked`, 4799) in explicit `BEGIN/COMMIT`.
- `INSERT OR IGNORE` on `events.id` primary key makes re-ingest idempotent (crash-replay safe).
- `get_store(read_only=False)` singleton (1418); `mark_writer_owner()` (1352) enforces that only the daemon process holds the writer lock.
- Dozens of `ingest_*` writers and `query_*` readers (events, sessions, crons, cron_runs, subagents, memory, channels, alerts, approvals, spans, traces, heartbeats, run_ledger, tool_policy, security, audit, evals, …).

**KEEP in full.** It is the beating heart of the local backend.

### 1.4 The local query server — `clawmetry/local_server.py`

A small Werkzeug server **inside the daemon process** on `127.0.0.1:<ephemeral-port>`, hosting the `routes/local_query.py` blueprint behind a rotating Bearer token. Discovery file `~/.clawmetry/local_query.json` (mode 0600). Exists because DuckDB's exclusive file lock prevents the separate dashboard process from opening the DB read-only.

**KEEP.** This is exactly the mechanism a clean local API should expose (it already answers `/__local_query__/<method>` and `/api/local/*`).

### 1.5 Route modules — `routes/*.py` (44 files)

Flask Blueprints, one per feature. Each does `import dashboard as _d` (late import) to reach shared helpers + embedded templates. Mapped in §2/§3.

### 1.6 The two frontends (for context)

- **v1**: embedded HTML/CSS/JS template strings inside `dashboard.py` + `clawmetry/templates/` + `clawmetry/static/`.
- **v2**: a React+Vite SPA in `frontend/` (already scaffolded: `frontend/src/pages/*.tsx`, `clawmetry/v2/routes.py` serving `/v2` behind `CLAWMETRY_V2=1`). The task replaces this with **Nuxt**; the React scaffold + `clawmetry/v2/*` are superseded.

---

## 2. Module classification

Legend: **KEEP** = local OpenClaw observability; **STRIP** = keep file but remove cloud/paywall/runtime branches; **REMOVE** = delete outright; **OPTIONAL** = local, no cloud dep, but outside the core analytics API (decide separately).

### 2.1 `clawmetry/` package

| File | Verdict | Evidence / notes |
|---|---|---|
| `local_store.py` | **KEEP** | §1.3. DuckDB data layer. |
| `local_server.py` | **KEEP** | §1.4. In-daemon localhost query server. |
| `sync.py` | **STRIP** | §1.2. Keep ingest half; delete cloud heartbeat/encrypt/plan/provision + all `clawmetry-pro` import/auto-provision + `_FAMILY_ADAPTER_SPECS` (non-OpenClaw runtimes) + `sync_family_runtimes` + `sync_claude_cli_sessions` + `sync_openclaw_claude_sessions*`. |
| `__main__.py`, `__init__.py` | **KEEP** (trim) | Thin entry delegation. |
| `cli.py` | **STRIP** | Remove `connect`, `account`, `activate`, `license`, `tier`, `runtimes`, `features`, `onboard`, `update`, cloud parts of `status`/`disconnect`. Keep `sync`, `status`(local), `proxy`(if proxy kept), `mcp`, `eval*`, `verify-integrity`, `start/stop/restart/uninstall`. |
| `config.py` | **STRIP** | Keep `ClawMetryConfig`, local-store flags, internal-session filter. Remove `is_cloud_disabled`/`enable_cloud`/`nocloud` marker logic (local-only is unconditional now). |
| `entitlements.py` (351 KB) | **REMOVE** | Paywall/entitlement resolver. `get_entitlement()`, tiers, `FREE_RUNTIMES`/`PAID_RUNTIMES` catalogue. |
| `license.py` (37 KB) | **REMOVE** | Ed25519 license client, `auto_provision_pro`, `ensure_pro_on_path`, `https://ingest.clawmetry.com` wheel download. |
| `_paywall.py` | **REMOVE** | 402 `upgrade_required_body` builder for OSS stubs. |
| `_gate.py` | **REMOVE** | `@gate`, `gate_runtime`, `require_runtime` 402 decorators. |
| `relay.py` | **REMOVE** | Dead cloud WebSocket relay stub (`wss://app.clawmetry.com/api/node/relay`). |
| `proxy.py` (111 KB) | **OPTIONAL** | Local enforcement proxy (`localhost:4100` budget/loop/model routing). No cloud dep; out of scope for the analytics API. |
| `interceptor.py` / `track.py` | **OPTIONAL** | Local httpx/requests cost patch. No cloud dep. |
| `otel_exporter.py` | **REMOVE** | Outbound OTLP export to remote Datadog/Grafana/etc. |
| `otel_push.py` | **REMOVE** | Delegating shim → `clawmetry-pro` cloud OTLP push. |
| `telemetry.py` | **REMOVE** | Install-time phone-home POST. |
| `extensions.py` | **REMOVE** | Plugin/entry-point loader that pulls in `clawmetry-pro`. |
| `update_guard.py` | **REMOVE** | Crash-loop rollback for `pip install -U clawmetry` self-update (cloud auto-update). |
| `siem.py` | **REMOVE** | Enterprise SIEM forward shim. |
| `waste_flags.py` | **REMOVE** | Pro per-run waste heuristics shim. |
| `error_signal.py` | **REMOVE** | Pro error-triage shim. |
| `audit.py` | **REMOVE** | Enterprise append-only audit log (license-gated). |
| `providers/turso.py` | **REMOVE** | Turso/libSQL cloud provider (`CLAWMETRY_PROVIDER=turso`, `TURSO_URL`/`TURSO_TOKEN`/`CLAWMETRY_TOKEN`). |
| `providers/base.py`, `providers/local.py`, `providers/__init__.py` | **KEEP / STRIP** | Keep `LocalDataProvider`; delete Turso registration + `clawmetry.providers` entry-point discovery in `init_providers()`. |
| `adapters/base.py`, `adapters/registry.py`, `adapters/openclaw.py` | **KEEP** | Unified Session/Event schema + OpenClaw adapter + registry. Registry can be reduced to the single OpenClaw adapter. |
| `adapters/nemo.py` | **REMOVE** | NVIDIA NemoClaw/NeMo adapter (non-OpenClaw runtime). |
| `providers_pricing.py` | **KEEP** | Local pricing table for cost estimation (no cloud). |
| `mcp_server.py` | **OPTIONAL** | Local MCP server over `/api/local/query`. |
| `gateway_tap.py` | **KEEP** | Live OpenClaw gateway WebSocket subscriber. |
| `process_control.py` | **KEEP** | Local kill/pause/resume engine (strip the cloud-trigger wording; expose via gateway RPC only). |
| `redaction.py` | **KEEP** | Secret redaction before DuckDB write. |
| `query_contract.py` | **KEEP** | Registry driving `local_query.py` shapes. |
| `ccr.py` | **KEEP** | gzip BLOB compression for events. |
| `connector_health.py`, `detectors.py`, `outcome_classifier.py`, `token_confidence.py`, `efficiency.py`, `error_patterns.py`, `latency_tracker.py`, `risk.py` | **KEEP** | Local analytics/ingest helpers. |
| `insights.py` | **STRIP** | Keep local SELECT-template insights; remove cloud-token / `/cloud/billing` CTA branches. |
| `narrator.py` | **KEEP** (trim) | LLM alert narration using local Anthropic creds; remove "relay" cred path. |
| `dives_prompt.py`, `dives_sql_safety.py` | **KEEP** | Local "Dives" natural-language SQL (LLM-generated, validated). |
| `harness_templates.py` | **STRIP** | Keep OpenClaw harness template; remove non-OpenClaw runtime templates. |
| `approvals.py` | **STRIP** | Keep local DuckDB approval-policy watcher; remove `POST /api/approvals/request` cloud dispatch. |
| `alert_evaluator.py` | **STRIP** | Keep local rule evaluation; remove cloud `cache_pushes` relay + `/api/cloud/alerts/dispatch`. |
| `evaluators.py`, `deterministic_evaluators.py`, `eval_runner.py`, `eval_suite_runner.py`, `eval_regression_replay.py` | **KEEP** | Local-first eval suite (LLM-as-judge is explicitly local). |
| `v2/` (routes.py, route_map.py) | **REMOVE** | React SPA serving — superseded by Nuxt frontend. |

### 2.2 `routes/` package

| File | Verdict | Feature / why |
|---|---|---|
| `entitlement.py` (350 KB) | **REMOVE** | Entire `/api/entitlement/*`, `/api/tiers`, `/api/features`, `/api/runtimes`, `/api/license/*`, `/api/paywall/*`. |
| `fleet_history.py` | **REMOVE** | Multi-node fleet (`/api/nodes/*`, `/fleet`) — SaaS/multi-node. |
| `nemoclaw.py` | **REMOVE** | 402 stub for Pro NeMo governance (`/api/nemoclaw/*`). |
| `runtime_ingest.py` | **REMOVE** | 402 stub for Pro custom-runtime HTTP ingest (`/api/v1/*`). |
| `selfevolve.py` | **REMOVE** | 402 stub for Pro self-evolve. |
| `assets.py` | **REMOVE** | Asset registry (Pro-gated). |
| `otel_export.py` | **REMOVE** | Pro OTLP push export. |
| `advisor.py` | **REMOVE** | Advisor Q&A (calls Anthropic OAuth; not core diagnostic surface). |
| `overview.py` | **STRIP** | Keep `/api/overview`, `/api/timeline`, `/api/activity-heatmap`, `/api/device/summary`, `/api/health-timeline`, `/api/prompt-errors`. Remove `/api/cloud-cta/*` (OAuth/OTP SaaS flow). |
| `meta.py` | **STRIP** | Keep `bp_version`, `bp_gateway` (`/api/gw/*`), `bp_auth` (`/api/auth/*`, `/auth`, v1 root), `bp_otel` (OTLP **receive** `/v1/{metrics,traces,logs}`, `/api/otel-status`), `bp_version_impact`, `bp_otlp_traces` (`/api/export/traces`). Remove `bp_cloud_relay` (`/api/cloud/subscribe`) and `_anon_forward_cloud` phone-home. |
| `alerts.py` | **STRIP** | Keep rules/active/history/channels/budget; remove `show_cloud_pro_cta` + `cloud_ids` merge + `/api/_harness/inject-cost`. |
| `audit.py` | **REMOVE** | Enterprise audit-log endpoint (`/api/audit-log`). |
| `sessions.py` (311 KB) | **KEEP** | Core sessions/subagents/transcripts/task-runs/outcomes/compactions/cost-split/fallbacks/error-triage/run-compare/delegation-tree/spans. |
| `usage.py` (182 KB) | **KEEP** | Usage/cost/forecast/attribution/efficiency/anomalies/clusters. |
| `crons.py` | **KEEP** | Cron list/health/runs/CRUD via gateway RPC. |
| `infra.py` | **STRIP** | Keep `bp_logs` (`/api/logs`, `/api/flow*`), `bp_memory` (`/api/memory*`, `/api/file`), `bp_config` (context-anatomy, cost-optimizer, llmfit, automation-analysis), `bp_security` (local security posture). Remove any cloud-token/Turso reads. |
| `health.py` | **KEEP** | `/api/health`, `/api/health-stream`, `/api/system-health`, `/api/gateway-health`, `/api/heatmap`, `/api/loop-signals`, `/api/rate-limits`, `/api/reliability`, `/api/handler-latency`, `/api/service-status`, etc. |
| `brain.py` | **KEEP** | `/api/brain*`, `/api/llm-call-timeline`. |
| `channels.py` (115 KB) | **KEEP** | Per-channel providers (Telegram/Signal/WhatsApp/etc.) — OpenClaw channels. |
| `components.py` | **KEEP** | `/api/component/*` system probes. |
| `heartbeat.py`, `bootstrap.py`, `autonomy.py`, `device.py`, `inventory.py`, `skills.py`, `plugins.py`, `selfconfig.py`, `workspaces.py`, `reasoning.py`, `tracing.py`, `turn_anatomy.py`, `tool_catalog.py`, `context_economics.py`, `sla.py`, `policy.py`, `scheduler.py`, `dives.py`, `review.py`, `evals.py`, `hitl.py`, `harness.py`, `insights.py`, `extensions.py`, `update_check.py`, `agents.py`, `local_query.py`, `_dedupe.py`, `__init__.py` | **KEEP / STRIP** | Local observability/control surfaces. `update_check.py` → **STRIP** (drop PyPI auto-update; keep manual). `extensions.py` route → **REMOVE**. `agents.py` → keep but only OpenClaw. `insights.py` → strip cloud branches. |

### 2.3 Other repo dirs

| Path | Verdict |
|---|---|
| `dashboard_claudecode.py` | **REMOVE** (Claude Code runtime). |
| `frontend/` (React+Vite) | **REMOVE / supersede** (new Nuxt app replaces it). |
| `clawhub-plugin/` | **REMOVE** (OpenClaw plugin for ClawHub SaaS). |
| `integrations/nat/` | **REMOVE** (NeMo Agent Toolkit exporter — non-OpenClaw). |
| `helpers/` | **STRIP** — keep `gateway.py`, `logs.py`, `streams.py`, `system.py`, `hardware.py`, `pricing.py`; audit `openapi.py`. |
| `scripts/accuracy_harness/cloud_keystone_e2e.py`, `keystone_e2e.py` | **REMOVE** (cloud E2E). |
| `tests/test_entitlement*`, `test_license*`, `test_paywall*`, `test_relay*`, `test_sync_cloud*`, `test_cloud*`, `test_moat_cloud*`, `test_heartbeat_relay*`, `test_otel_export*`, `test_duckdb_relay*`, runtime fixture tests (`cursor`, `goose`, `nanoclaw`), `test_nemo*`, `test_nemoclaw*` | **REMOVE** (paywall/cloud/non-OpenClaw). |

---

## 3. API surface for the FE/BE split

The Nuxt frontend consumes these HTTP endpoints (all existing; keep them and add `_source: "local_store"` where event-derived). Grouped by feature. *(route file → path)*

### Overview
- `routes/overview.py` → `GET /api/overview`
- `routes/overview.py` → `GET /api/timeline`
- `routes/overview.py` → `GET /api/activity-heatmap`
- `routes/overview.py` → `GET /api/health-timeline`
- `routes/overview.py` → `GET /api/prompt-errors`
- `routes/overview.py` → `GET /api/device/summary`
- `routes/health.py` → `GET /api/health`, `GET /api/health-stream` (SSE), `GET /api/system-health`, `GET /api/gateway-health`, `GET /api/heatmap`

### Usage / Cost
- `routes/usage.py` → `GET /api/usage`, `GET /api/usage/by-model`, `GET /api/usage/by-plugin`, `GET /api/usage/by-plugin/trend`, `GET /api/usage/by-team`, `GET /api/usage/cache-risk`, `GET /api/usage/cache-trends`, `GET /api/usage/compression`, `GET /api/usage/cost-comparison`, `GET /api/usage/export`, `GET /api/usage/forecast`, `GET /api/usage/optimization-recommendations`, `GET /api/usage/anomalies`
- `routes/usage.py` → `GET /api/model-attribution`, `GET /api/token-attribution`, `GET /api/token-velocity`, `GET /api/skill-attribution`, `GET /api/skills/fidelity`, `GET /api/activity-today`, `GET /api/runtime-summary`, `GET /api/efficiency`, `GET /api/forward-progress`, `GET /api/sessions/clusters`, `GET /api/anomalies`
- `routes/infra.py` (bp_config) → `GET /api/cost-optimizer`, `GET /api/cost-optimization`, `GET /api/llmfit`, `GET /api/automation-analysis`, `GET /api/context-anatomy`

### Sessions
- `routes/sessions.py` → `GET /api/sessions`, `GET /api/sessions/by-type`, `GET /api/sessions/cost-breakdown`, `GET /api/sessions/<id>/cost-breakdown`, `GET /api/sessions/<id>/export`, `GET /api/sessions/<id>/compare`, `GET /api/sessions/<id>/intent-divergence`, `GET /api/sessions/<id>/lexical-drift`, `GET /api/sessions/<sid>/config-drift`, `GET /api/sessions/<sid>/model-transitions`
- `routes/sessions.py` → `GET /api/subagents`, `GET /api/subagents/integrity`, `GET /api/task-runs`, `GET /api/delegation-tree`, `GET /api/session-tools`, `GET /api/compactions`, `GET /api/cost-split`, `GET /api/fallbacks`, `GET /api/outcomes`, `GET /api/outcomes/sessions`, `GET /api/outcomes/timeline`, `GET /api/outcomes/impact`, `GET /api/run-compare`, `GET /api/waste-summary`, `GET /api/error-triage/resolved`
- `routes/sessions.py` → `GET /api/session-lineage/<id>`, `GET /api/session-model-journey/<id>`, `GET /api/session-errors/<id>`, `GET /api/session-insight/<id>`, `GET /api/spans`, `GET /api/export/otlp`

### Crons
- `routes/crons.py` → `GET /api/crons`, `GET /api/cron-health`, `GET /api/cron/health-summary`, `GET /api/cron-run-log`, `GET /api/crons/<job_id>/runs`, `GET /api/cron/<job_id>/runs`, `GET /api/agent-intentions`
- `routes/crons.py` → `POST /api/cron/create`, `POST /api/cron/update`, `POST /api/cron/toggle`, `POST /api/cron/run`, `POST /api/cron/kill`, `POST /api/cron/kill-all`, `POST /api/cron/fix`, `POST /api/cron/delete`

### Logs
- `routes/infra.py` (bp_logs) → `GET /api/logs`, `GET /api/logs-stream` (SSE)
- `routes/infra.py` (bp_logs) → `GET /api/flow`, `GET /api/flow-events`, `GET /api/flow/lanes`, `GET /api/flow/runs`

### Memory
- `routes/infra.py` (bp_memory) → `GET /api/memory`, `GET /api/memory-files`, `GET /api/memory-access`, `GET /api/memory-analytics`, `GET /api/memory-rag`, `GET /api/memory-rag/search`, `GET /api/file`, `POST/PUT /api/file`

### Transcripts
- `routes/sessions.py` → `GET /api/transcripts`, `GET /api/transcript/<id>`, `GET /api/transcript-events/<id>`
- `routes/brain.py` → `GET /api/llm-call-timeline/<event_id>`

### Flow / Brain
- `routes/brain.py` → `GET /api/brain-stream` (SSE), `GET /api/brain-history`, `GET /api/brain/clusters`, `GET /api/brain/why/<session_id>/<event_id>`
- `routes/tracing.py` → `GET /api/traces`, `GET /api/trace/<session_id>`
- `routes/turn_anatomy.py` → `GET /api/turn-anatomy`, `GET /api/turn-anatomy/stalled`
- `routes/scheduler.py` → `GET /api/run-ledger`, `GET /api/run-ledger/tree`

### Alerts / Budgets
- `routes/alerts.py` → `GET/POST /api/alerts/rules`, `PUT/DELETE /api/alerts/rules/<rule_id>`, `GET /api/alerts/active`, `GET /api/alerts/history`, `POST /api/alerts/history/<id>/ack`, `GET/POST /api/alert-channels`, `POST /api/alert-channels/test`, `GET /api/alerts/velocity`, `GET/POST /api/alerts/webhook`, `POST /api/alerts/webhook/test`
- `routes/alerts.py` (bp_budget) → `GET /api/budget`, `GET/POST /api/budget/config`, `GET /api/budget/status`, `POST /api/budget/pause`, `POST /api/budget/resume`, `POST /api/budget/pause-gateway`, `POST /api/budget/resume-gateway`, `POST /api/budget/test-telegram`, `POST /api/budget/auto-pause`, `GET /api/budget/is-over-cap`, `GET/PUT/DELETE /api/agents/<agent_id>/budget`

### Approvals / HITL / Policy
- `routes/policy.py` → `GET /api/approvals`, `GET /api/approvals-audit`, `GET /api/tool-policy`, `POST /api/policy/replay`
- `routes/hitl.py` → `GET /api/hitl/pending`, `POST /api/hitl/decide`, `POST /api/hitl/flag`, `GET /api/hitl/status/<session_id>`
- `routes/review.py` → `GET /api/review/queue`, `GET /api/review/accuracy`, `POST /api/review/sample`, `POST /api/review/<session_id>`

### System / Config / Meta
- `routes/meta.py` → `GET /api/version`, `GET /api/install-age`, `GET /api/version-impact`, `GET/POST /api/gw/config`, `POST /api/gw/invoke`, `POST /api/gw/rpc`, `GET /api/auth/check`, `GET /api/auth/detected-token`
- `routes/selfconfig.py` → `GET /api/selfconfig`, `GET /api/selfconfig/<filename>`, `GET/POST/PUT /api/selfconfig/<filename>/content`, `GET /api/selfconfig/<filename>/diff`
- `routes/workspaces.py` → `GET /api/workspaces`, `POST /api/workspaces/active`
- `routes/components.py` → `GET /api/component/{gateway,brain,machine,mcp,network,runtime,storage}`, `GET /api/component/tool/<name>`
- `routes/skills.py` → `GET /api/skills`, `GET /api/skills/<name>`, `GET /api/skills/<name>/file`
- `routes/tool_catalog.py` → `GET /api/tool-catalog`, `GET /api/tool-catalog/<name>/calls`, `GET /api/mcp-servers`

### Local-store fast path (read-only DuckDB)
- `routes/local_query.py` → `GET /api/local/{events,sessions,aggregates,transcript/<id>,health,search,spans,spans/<id>,traces,agent-graph,external-calls,sandbox-logs/<name>}`, `POST /api/local/query`, `POST /__local_query__/<method>`

### REMOVE from the API (paywall / cloud / non-OpenClaw)
`/api/entitlement/*`, `/api/tiers`, `/api/features`, `/api/runtimes`, `/api/license/*`, `/api/paywall/*`, `/api/cloud/*`, `/api/cloud-cta/*`, `/api/nodes/*`, `/fleet`, `/api/nemoclaw/*`, `/api/v1/*` (runtime_ingest), `/api/selfevolve/*`, `/api/assets*`, `/api/otel/export`, `/api/audit-log`, `/api/extensions`, `/api/agents/<non-openclaw>`.

---

## 4. De-paywall + de-cloud — concrete delete/strip list

### 4.1 Delete outright (paywall / licensing / entitlement)

| File | What breaks when removed (what to stub/keep in mind) |
|---|---|
| `clawmetry/entitlements.py` | `@gate`/`require_runtime`/`_paywall` import it; `dashboard.py` imports it for runtime gating; `routes/entitlement.py` + `routes/alerts.py` (`show_cloud_pro_cta`) read `get_entitlement()`. After removal, remove the `if not _pro_loaded:` blueprint-registration branches in `dashboard.py` (§4.4). |
| `clawmetry/license.py` | `clawmetry/sync.py` `run_daemon()` imports `ensure_pro_on_path` + `auto_provision_pro`; `cli.py` has `activate`/`license`/`tier` commands; `routes/entitlement.py` `/api/license/*`. |
| `clawmetry/_paywall.py` | Imported by `routes/selfevolve.py`, `routes/runtime_ingest.py`, `routes/nemoclaw.py`, `routes/assets.py`, `routes/audit.py` — all removed in the same pass. |
| `clawmetry/_gate.py` | Imported by any remaining gated route; all gated routes are being removed, so no stub needed. |
| `routes/entitlement.py` | Whole blueprint; `dashboard.py` line 11590 registers it. |
| `clawmetry/audit.py` + `routes/audit.py` | `bp_audit` registered at line 11592; Enterprise audit surface. |
| `clawmetry/siem.py` | Enterprise SIEM shim. |
| `clawmetry/waste_flags.py`, `clawmetry/error_signal.py` | Pro feature shims; `routes/sessions.py` may import them for `/api/waste-summary` and error-triage — **stub these two consumers** (return empty/local fallback) or the sessions blueprint 500s. |

### 4.2 Delete outright (cloud / SaaS / remote)

| File | What breaks when removed |
|---|---|
| `clawmetry/relay.py` | Imported by old tests only; `routes/local_query.py` re-uses `relay_dispatch` (that helper lives in `local_query.py`, not here — safe). |
| `clawmetry/otel_exporter.py` | `routes/otel_export.py` + `bp_otel_export`; both removed. |
| `clawmetry/otel_push.py` | `local_store.ingest()` calls `forward_event()` — **remove that call** in `local_store.py` or keep a no-op import. |
| `clawmetry/providers/turso.py` | `providers/__init__.py` `init_providers()` imports it in a try/except — **strip** the try-import + entry-point provider loading; hardcode `local`. |
| `clawmetry/telemetry.py` | Called from dashboard/CLI startup — remove the call site. |
| `routes/fleet_history.py` | `bp_fleet` registered line 11534. |
| `routes/meta.py` `bp_cloud_relay` + `_anon_forward_cloud()` | `dashboard.py` line 11565 registers `bp_cloud_relay`; `meta.py` `_anon_forward_cloud` POSTs to `app.clawmetry.com` from `/api/anon-auth-fail-ping`. |
| `routes/overview.py` `/api/cloud-cta/*` | OAuth/OTP SaaS login flow endpoints. |
| `sync.py` cloud half (§1.2) | `send_heartbeat`, `encrypt/decrypt`, `_post`, plan/trial/provisioning, claim-watcher, DLQ replay, `_dispatch_pending_queries`/`_dispatch_pending_action` (cloud remote-control), `get_machine_id`, `validate_key`. The main loop's `while True` must drop the heartbeat + `_dlq_replay` + family-runtime calls. |
| `clawmetry/update_guard.py` | `sync.py` `run_daemon()` + `routes/meta.py` `perform_self_update()` reference it. Remove `perform_self_update` (auto-update) too. |

### 4.3 Delete outright (non-OpenClaw runtimes)

| File | Notes |
|---|---|
| `dashboard_claudecode.py` | Claude Code dashboard. |
| `clawmetry/adapters/nemo.py` | NeMo/NemoClaw adapter. |
| `sync.py` `_FAMILY_ADAPTER_SPECS` + `_family_adapter_classes()` + `sync_family_runtimes()` + `sync_claude_cli_sessions()` + `sync_openclaw_claude_sessions*()` + `_openclaw_spawned_claude_ids()` | All non-OpenClaw ingest paths. `run_daemon()` line 11563 calls `_build_runtime_info()` / `sync_family_runtimes` in the loop — remove. |
| `integrations/nat/` | NeMo Agent Toolkit exporter. |
| `clawhub-plugin/` | ClawHub SaaS plugin. |
| `harness_templates.py` non-OpenClaw templates | Strip. |
| Test fixtures for `cursor`, `goose`, `nanoclaw`, `nemo`, `nemoclaw` | Remove. |

### 4.4 The `dashboard.py` glue that must change

1. **Blueprint registration block** (lines 11522–11607): remove `bp_selfevolve`, `bp_runtime_ingest`, `bp_nemoclaw`, `bp_assets`, `bp_entitlement`, `bp_cloud_relay`, `bp_audit`, `bp_fleet`, `bp_otel_export`, `bp_extensions`, `bp_update_check` (if dropping auto-update). Remove the `_pro_loaded` / `import clawmetry_pro` conditional branches entirely (they exist only to avoid colliding with the closed package).
2. **Adapter registration** (lines ~11608–11660): register only `OpenClawAdapter`; delete `NemoClawAdapter` + `_family_adapter_classes()` loops.
3. **`_ext_load(app)` plugin discovery**: remove (`clawmetry.extensions` deleted).
4. **`routes/entitlement.py`, `routes/license`** call sites in `alerts.py` (`show_cloud_pro_cta`) → delete.
5. **Embedded v1 SPA**: superseded by Nuxt — the Flask app becomes API-only (plus optional static file serve of the built Nuxt bundle).

### 4.5 Stubs needed after removal (so the team knows what to re-wire)

- `routes/sessions.py` `/api/waste-summary` + error-triage → currently delegate to `clawmetry/waste_flags.py` / `error_signal.py` shims; **re-implement a local no-op/empty response** (or drop the endpoint from the Nuxt UI).
- `local_store.py` `ingest()` → remove the `otel_push.forward_event()` call.
- `providers/__init__.py` → remove Turso + entry-point provider discovery.
- `cli.py` → remove `connect`/`account`/`activate`/`license`/`tier`/`runtimes`/`features`/`onboard`/`update` and their help text; keep `sync`, `status` (local-only), `proxy`, `mcp`, `eval*`, `verify-integrity`, lifecycle commands.
- `routes/meta.py` → keep OTLP **receive** (`/v1/{metrics,traces,logs}`) — it is local ingestion, not cloud — but remove `_anon_forward_cloud`.

---

## 5. Target architecture (post-refactor)

```
┌────────────────────────────  your machine  ────────────────────────────┐
│  OpenClaw gateway (:18789)  ──filesystem──►  sync daemon (clawmetry sync) │
│        │  (WS JSON-RPC)                          │                       │
│        └────────────────────────────┐            ▼                       │
│                                     │   DuckDB  (local_store.py)         │
│                                     │        ▲        │                  │
│                                     │        │ writer lock               │
│                                     │        │                           │
│  gateway RPC (crons, pause/resume)  │   local_server.py (:ephemeral)     │
│                                     │   └── /__local_query__/* + /api/local/*│
│                                     ▼                                   │
│                     Backend API (Flask/FastAPI, :8900)  ◄── HTTP/JSON    │
│                     (routes/*.py, stripped)                              │
│                                           ▲                              │
│                                           │ REST + SSE                   │
│                                 Nuxt frontend (new)                      │
└──────────────────────────────────────────────────────────────────────────┘
```

- **Writer** = daemon process (owns DuckDB lock).
- **Reader** = backend API → proxies DuckDB reads through `local_server.py` (or opens RO in single-process mode).
- **Frontend** = Nuxt, talks only to the backend API over HTTP/JSON + SSE.

---

*Prepared by the backend-scope analysis subagent. Verify line numbers against `main` before executing deletes — the file has shifted historically; the cited anchors are the 0.12.535 checkout.*
