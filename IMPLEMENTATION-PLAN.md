# IMPLEMENTATION-PLAN — Clawlytics (local-only OpenClaw diagnostic tool)

> Master plan synthesized from `PLAN-BACKEND.md` + `PLAN-FRONTEND.md` (2026-08-14).
> Source of truth for the refactor: split monolith → stripped local backend + fresh Nuxt frontend.

## Goal

Take the `clawlytics` fork of ClawMetry and turn it into a **local-only diagnostic/analytics tool for OpenClaw**:

1. Split the monolith into **backend** (local API) + **frontend** (Nuxt).
2. **Throw away** the existing UI (v1 vanilla-JS dashboard + v2 React SPA).
3. Rebuild the UI fresh on Xander's **Nuxt 4 + @nuxt/ui** template (`XanderLuciano/nuxt-template`).
4. **Remove all paywall/license/entitlement** machinery.
5. **Remove all cloud/SaaS/remote-server** dependencies.
6. **Drop all non-OpenClaw runtimes** (keep OpenClaw only).

**End state:** `sync daemon → DuckDB → stripped Flask API (:8900) → Nuxt SPA`, all local.

---

## Current reality (verified)

- **Backend:** Flask monolith `dashboard.py` (18,996 lines) + `sync.py` daemon (19,058 lines) + DuckDB `local_store.py` (11,548 lines) + 44 route modules in `routes/*.py`. The daemon does BOTH local ingest (KEEP) and AES-256 cloud snapshot/heartbeat to `ingest.clawmetry.com` (REMOVE).
- **Frontends:** THREE exist — (1) v1 vanilla JS `DASHBOARD_HTML` in `dashboard.py` + `templates/tabs/*` + `static/js/app.js` (22k lines), (2) v2 React SPA in `frontend/`, (3) `dashboard_claudecode.py` (Claude Code, non-OpenClaw).
- **Key trap:** v2's `/api/v2/*` endpoints are mostly **hardcoded mocks**. The Nuxt app must call the **v1 real endpoints** in `routes/*.py`.
- **Good news:** a local-only mode already exists (`CLAWMETRY_NO_CLOUD=1`). The refactor is "delete the cloud branch," not "build new gating."

---

## Phases & Milestones (with verification)

### Phase 0 — Baseline & branch
- [ ] Create working branch `refactor/local-only` off `main` (after syncing the 358-commit gap is decided separately).
- [ ] Confirm baseline: `pip install -e .` succeeds, `clawmetry` boots dashboard on `:8900`, sync daemon ingests into DuckDB.
- ✅ **Verify:** clean checkout boots, `GET /api/health` returns 200, DuckDB has events.

### Phase 1 — De-paywall + de-cloud (backend strip)
Delete-in-full:
- Paywall: `clawmetry/entitlements.py`, `license.py`, `_paywall.py`, `_gate.py`, `routes/entitlement.py`.
- Cloud/SaaS: `relay.py`, `otel_exporter.py`, `otel_push.py`, `telemetry.py`, `update_guard.py`, `siem.py`, `audit.py`, `providers/turso.py`, `routes/fleet_history.py`, `routes/otel_export.py`, `routes/assets.py`, `bp_cloud_relay`, `/api/cloud-cta/*`, `/api/cloud/*`.
- Non-OpenClaw: `adapters/nemo.py`, `dashboard_claudecode.py`, `integrations/nat/`, `clawhub-plugin/`, `_FAMILY_ADAPTER_SPECS` + family-runtime ingest in `sync.py`.
- Strip: `sync.py` cloud half, `cli.py` (drop `connect/account/activate/license/tier/runtimes/features/onboard/update`), `dashboard.py` blueprint-registration block (lines 11522–11607) + `_pro_loaded` branches, `providers/__init__.py` (hardcode local).
- Stub the 3 breakage points: `sessions.py` `/api/waste-summary` + error-triage (no-op local), `local_store.ingest()` `otel_push.forward_event()` call, `providers` Turso import.
- ✅ **Verify:** `grep -r "entitlement\|license\|cloud\|clawmetry.com\|turso\|nemo"` returns no live references in KEEP paths; `import clawmetry` succeeds; `clawmetry` boots; sync daemon ingests **without** any outbound heartbeat (netstat shows no `ingest.clawmetry.com` traffic).

### Phase 2 — Flask becomes API-only
- Remove embedded `DASHBOARD_HTML` + `templates/` + `static/js/app.js` etc. from serving path.
- Remove `clawmetry/v2/*` (React serving) + `frontend/`.
- ✅ **Verify:** no HTML template rendering; only `/api/*` + `local_query` routes respond; `GET /api/overview`, `/api/usage`, `/api/sessions`, `/api/crons`, `/api/memory`, `/api/brain-history` all return real JSON.

### Phase 3 — Nuxt scaffold (new frontend)
- Copy `nuxt-template` → `app/` (or `web/`). Wire app shell (`app.vue` → `UApp`/`UDashboardSidebar`), sidebar IA (LIVE/HISTORY/CONTROL), theme tokens (claw-red `#E5342B` + paper/ink palette), `useApi` composable + dev proxy `/api` → `:8900`.
- Port mascot (`ClawbertLogo.vue`), runtime logos, design tokens from `frontend/src/styles.css`.
- ✅ **Verify:** `npm run build` passes; dev server renders sidebar shell; `useApi` successfully fetches `/api/overview` (real data, not mock).

### Phase 4 — Feature pages (the bulk — parallelizable)
Priority order, each is an independent page consuming real v1 endpoints:
1. **Overview** (`/api/overview`, timeline, activity-today, heatmap)
2. **Flow** (`/api/flow*`, logs-stream SSE, 3s poll)
3. **Brain/Sessions** (`/api/brain-history`, brain-stream, llm-call-timeline, why)
4. **Cost/Tokens** (`/api/usage*`, efficiency, cost-optimizer) — primary analytics page
5. **Session replay/Transcripts** (`/api/transcripts`, transcript/<id>, transcript-events)
6. **Subagents** (`/api/subagents`, orchestration, run-ledger, delegation-tree)
7. **Crons** (`/api/crons`, cron/* CRUD)
8. **Memory** (`/api/memory-files`, memory-analytics, memory-rag)
9. **Alerts + Budget** (`/api/alerts/*`, budget/*)
10. **Agents/Inventory** (`/api/inventory`)
11. **Tool catalog** (`/api/tool-catalog*`)
12. **Tracing** (`/api/traces`, spans) + fold Agent Graph
13. **Context** + **Context economics** (`/api/context-anatomy`, context-economics)
14. **Security** (`/api/security/*`)
15. **Tool policy** + **Approvals (local HITL)** (`/api/tool-policy`, hitl/*)
16. **Skills** (`/api/skills*`)
17. **Settings** (version, update-check, selfconfig) + fold Self-Evolve/NemoClaw toggles
18. **Fleet (local multi-node)** (`/api/nodes*`) — no PRO gate
- ✅ **Verify (per page):** renders live data from the real endpoint (no hardcoded/mock), matches v1 feature parity, no console errors, no `/api/v2/*` or mock references.

### Phase 5 — Asset preservation + cleanup + polish
- Preserve: `clawmetry-logo.svg`, `static/img/logo.svg`, Clawbert mascot (PNG + inline SVG), `runtime-logos/*`, design tokens, `screenshots/`.
- Delete old frontends fully; archive i18n catalogs (English-first).
- ✅ **Verify:** `git status` clean of dead UI; visual parity against `screenshots/`; brand assets present in `public/`.

### Phase 6 — Deploy (with Infra)
- Build Nuxt, serve static bundle from backend (or via tunnel to the Nuxt server).
- Deploy to `clawlytics.xanderluciano.com` (Infra task already filed).
- ✅ **Verify:** live URL returns HTTP 200; dashboard shows real OpenClaw data end-to-end; no paywall/cloud UI anywhere.

---

## Non-negotiable constraints
- **Never** reset credentials, rotate keys, or change auth (RULE 0).
- **Read-only observer** stays read-only (except cron management + local HITL + budget pause, which go through existing gateway RPC — no new write paths).
- **DuckDB-first:** all data reads/writes through `local_store.py`; no raw JSONL reads in request handlers.
- **One format per fact:** delete superseded UI (don't leave React AND Nuxt).

## Resolved decisions (Xander, 2026-08-14)
1. **No upstream sync.** Branch from current `918f6ba`; ignore the 358-commit gap. The original dev shipped a sloppy app with shoehorned paywalls — we're cleaning it out, not pulling it forward.
2. **Frontend dir:** `app/` (Nuxt 4 convention), inside the repo.
3. **i18n:** English-only for now.
4. **Fleet multi-node:** keep local `/api/nodes` (no paywall), but focus single-machine first.

## TypeScript / Zod conventions (standing requirements — Xander)
- **Zod validation on all inputs** (forms, query params, etc.).
- **Shared Zod schema objects** in `app/schemas/` — single source of truth, importable everywhere. Derive all types via `z.infer<typeof schema>` (no hand-written duplicate types).
- **Parse API responses** through Zod (`safeParse`) in the `useApi` layer so frontend↔backend stay connected cleanly and minimize type casting.
- **NEVER cast to `any`.** Avoid it entirely. There are very few legitimate cases; if one ever appears, it must be documented inline with an explicit reason and reviewed. Prefer `unknown` + narrowing over `any`.
