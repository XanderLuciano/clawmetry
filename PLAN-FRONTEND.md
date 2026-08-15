# PLAN-FRONTEND.md — ClawMetry Frontend Feature Inventory & Nuxt Rewrite Plan

> Source-of-truth for the frontend rewrite. Every path and endpoint below was
> verified against the actual repo at `/home/xanderr/clawd/dev/clawlytics`.
>
> **Decision:** throw away both existing frontends (the v1 Flask/vanilla-JS UI
> and the v2 React SPA) and rebuild a single local-only UI on the owner's Nuxt
> 4 + `@nuxt/ui` template (`/home/xanderr/clawd/dev/projects/nuxt-template/`).
> Backend (Flask + DuckDB) is untouched — the Nuxt app talks to the existing
> `/api/*` REST endpoints.

---

## 1. Current Frontend Stack

ClawMetry actually ships **two parallel frontends** plus a third standalone
dashboard. All three render data from the same Flask/DuckDB backend.

### 1.1 The v1 dashboard (primary, active-by-default)

A single monolithic HTML page rendered by Flask from an **embedded Python
string**, with per-tab markup split out into Jinja2 files.

| Concern | Location | Notes |
|---|---|---|
| HTML shell + inline CSS/JS | `dashboard.py` — `DASHBOARD_HTML = r"""…"""` at **line 11917** | ~8400 lines of embedded HTML/CSS/JS. A second, older `DASHBOARD_HTML` at line 3477 is dead code (re-assigned at 11917). |
| Entry route | `routes/meta.py` `index()` (line ~1004) | `render_template_string(_d.DASHBOARD_HTML, version=…, v2_enabled=…, is_pro=…, legacy_nav=…)`. Root is `/` (or `/v1/` when `CLAWMETRY_V2_DEFAULT=1`). |
| Per-tab templates | `clawmetry/templates/tabs/*.html` (33 files) | Pulled in via `{% include 'tabs/<name>.html' %}` at `dashboard.py:12146–12235`. |
| Shared partials | `clawmetry/templates/partials/*.html` (5 files) | `banners.html`, `budget-modal.html`, `cloud-modal.html`, `overlays.html`, `paywall_modal.html`. |
| Template folder | `clawmetry/templates/` | Registered as Flask `template_folder` at `dashboard.py:281` and `:8556`. |
| Stylesheet | `clawmetry/static/css/dashboard.css` (1708 lines) | Design tokens + layout for the whole v1 UI. |
| Client JS | `clawmetry/static/js/app.js` (**22,331 lines**) | All tab-rendering logic, fetches, SSE, i18n glue. |
| Aux JS | `clawmetry/static/js/{alerts,dives,gw-setup,auth-bootstrap,nav-dropdown,runtime-logos,i18n}.js` | Feature-specific JS. |
| Vendored libs | `clawmetry/static/vendor/{marked.min.js,purify.min.js}` | Markdown render + HTML sanitize (Dives/Advisor, memory previews). |
| Locales | `clawmetry/static/locales/*.json` (40+ langs) | i18n catalogs incl. `_meta.json`, `_glossary.json`. |
| Logo | `clawmetry/static/img/logo.svg` | v1 favicon + logo. |

**Navigation model (v1):** two modes toggled by `?legacy_nav=`:
- **New IA (default)** — 220px left sidebar (`<aside id="left-nav">`) with 7
  primary buckets + an "Advanced" drawer; defined at `dashboard.py:12020+`.
- **Legacy** — horizontal top `.nav-tabs` (`dashboard.py:11977`), the pre-refactor layout.

### 1.2 The v2 React SPA (opt-in "beta", `CLAWMETRY_V2=1`)

| Concern | Location |
|---|---|
| App source | `frontend/` (Vite 5 + TypeScript 5.6 + React 18.3 + react-router-dom 6 + zustand + framer-motion + i18next + @visx) |
| Entry | `frontend/src/main.tsx` (mounts `<BrowserRouter basename="/v2">`) |
| Router | `frontend/src/App.tsx` — routes under `frontend/src/pages/*.tsx` |
| Nav source-of-truth | `frontend/src/components/nav.ts` (`NAV_ITEMS`, sections LIVE/HISTORY/FLEET) |
| Layout chrome | `frontend/src/components/{Layout,Sidebar,Topbar}.tsx` |
| Design tokens | `frontend/src/styles.css` (`--claw-red`, `--paper`, `--ink-*`, `--sea`, …) |
| Theme | `frontend/src/hooks/useTheme.ts` + `frontend/src/stores/themeStore.ts` (light/mid/dark, persisted via `/api/v2/preferences`) |
| Mascot | `frontend/src/mascot.tsx` (inline-SVG "Clawbert" + `ClawMark`) |
| i18n | `frontend/src/i18n.ts` (reuses v1 `clawmetry/static/locales/*.json` via HTTP backend) |
| Paywall/Pro | `frontend/src/components/{ProPaywallModal,PermissionCollarDial,WizardFrame,EncryptedBadge}.tsx` |
| Serving blueprint | `clawmetry/v2/routes.py` (Flask blueprint `bp_v2`) |
| Route map | `clawmetry/v2/route_map.py` (`V1_TO_V2`, `V2_TO_V1`) |

**v2 has real pages only for 13 tabs** (`App.tsx` `REAL_PAGES` set):
`ops, context, brain, subagents, trace, anatomy, rules, context-econ, tools,
cost, approvals, fleet, skills`. Everything else falls through to
`frontend/src/pages/StubPage.tsx` ("Coming soon").

### 1.3 The v2 backend endpoints (live in `clawmetry/v2/routes.py`)

These are what the React SPA consumes today. Several are **stub/mock payloads**
(noted below) — they are NOT the real v1 data:

| Endpoint | Serves | Status |
|---|---|---|
| `GET/POST /api/v2/preferences` | theme/density persistence | real (writes `~/.clawmetry/preferences.json`) |
| `GET /api/v2/ops` | services/crons/incidents | **hardcoded mock** |
| `GET /api/v2/context` | token gauge + compactions + memory files | real (reads `routes/local_query` daemon) |
| `GET /api/v2/brain` | turn list | adapts `/api/brain-history` (real) |
| `GET /api/v2/cost` | 7-day cost/tokens/spikes/leaderboard | real (DuckDB aggregates) |
| `GET/POST /api/v2/approvals[/<id>]` | approval queue | **in-memory mock** (seeded) + `_is_pro_user()` gate |
| `GET /api/v2/subagents` | lanes + failed run + leaderboard | **hardcoded mock** |
| `GET /api/v2/fleet` | radar nodes | real (reads `_fleet_db()` nodes table) |
| `GET /api/v2/skills[/<name>/source]` | skill tree + source | real (adapts `routes/skills.compute_skills_payload()`) |

### 1.4 Build process (v2)

- `frontend/package.json` → `"build": "tsc -b && vite build"`.
- `frontend/vite.config.ts` → `build.outDir = ../clawmetry/static/v2/dist`,
  `base = "/v2/"`, `emptyOutDir: true`, `sourcemap: false`.
- Dev proxy: `/api` and `/static` → `http://localhost:8900`.
- Output lands at `clawmetry/static/v2/dist/` — currently contains a prebuilt
  bundle: `index.html`, `assets/index-B8eNyAgd.js`, `assets/index-DnzeCRa8.css`.
- Served by `bp_v2` at `/v2` (default) or `/` (`--v2-default`); SPA catch-all
  `_catchall()` serves `index.html` for any client-side route.

### 1.5 Third dashboard (out of scope, note only)

`dashboard_claudecode.py` (54 KB) is a separate standalone Flask app for the
**Claude Code** data source (`~/.claude/projects/`). Not part of this rewrite;
flagging so it isn't accidentally deleted.

---

## 2. Feature Inventory

Every tab/page in the current app, what it shows, what it calls, and the
KEEP-vs-DROP verdict. Endpoints are the **v1 real endpoints** (the v2 mock
endpoints are ignored for KEEP decisions).

### Legend
- ✅ **KEEP** — main feature, local-only, reimplement in Nuxt.
- 🟡 **KEEP-lite / merge** — real but minor; fold into a parent page.
- ❌ **DROP** — paywall/cloud fluff, hidden, or experimental cruft.

### 2.1 Live / real-time tabs

| Tab (v1 id) | Displays | Primary endpoints | Verdict |
|---|---|---|---|
| **Overview** (`overview`, "Live trace") | Split-screen live view of running agents: activity feed, stuck-agent badge, health timeline, prompt errors, activity heatmap, evaluator outcomes | `/api/overview`, `/api/timeline`, `/api/health-timeline`, `/api/prompt-errors`, `/api/activity-heatmap`, `/api/activity-today`, `/api/evaluators`, `/api/outcomes`, `/api/channels` | ✅ KEEP |
| **Flow** (`flow`) | Real-time event feed (msg_in/out, tool_call/result), sub-tabs Live/Runs, lane view | `/api/flow`, `/api/flow-events`, `/api/flow/runs`, `/api/flow/lanes`, `/api/logs`, `/api/logs-stream` | ✅ KEEP |
| **Brain** (`brain`, "Sessions") | Session history turns, per-event LLM-call timeline, "why" explanations, clusters, loop signals | `/api/brain-history`, `/api/brain-stream`, `/api/brain/clusters`, `/api/brain/why/<session>/<event>`, `/api/llm-call-timeline/<event>`, `/api/loop-signals`, `/api/outcomes/impact` | ✅ KEEP |
| **Context** (`context`, "LLM Context") | What the LLM sees per turn: context anatomy, model attribution, token gauge | `/api/context-anatomy`, `/api/model-attribution` | ✅ KEEP |
| **Tracing** (`tracing`) | Trace list + span waterfall/tree per trace, agent graph | `/api/traces`, `/api/trace/<session_id>`, `/api/spans`, `/api/local/traces`, `/api/local/spans` | ✅ KEEP |
| **Turn anatomy** (`turn-anatomy`) | Decompose a turn into prompt/model/tools/compaction/reply; stalled-turn list | `/api/turn-anatomy`, `/api/turn-anatomy/stalled`, `/api/sessions` (picker) | ✅ KEEP |
| **Tool catalog** (`tool-catalog`) | Every tool by provenance, call count, p50/p95 latency, per-call strip | `/api/tool-catalog`, `/api/tool-catalog/<name>/calls`, `/api/mcp-servers` | ✅ KEEP |
| **Context economics** (`context-economics`) | Context-window utilization over time, compaction triggers, tokens reclaimed | `/api/context-economics` | ✅ KEEP |
| **Agent Graph** (`agents`) | Cross-session spawn topology | `/api/local/agent-graph`, `/api/agents` | 🟡 merge → Tracing |
| **Swimlane** (`swimlane`) | Compare ≤4 sessions/runtimes side-by-side | `/api/transcript-events/<session>` | 🟡 merge → Session replay |
| **Harness** (`harness`, hidden) | Runtime-specific extra panels | `/api/harness/templates`, `/api/harness/data` | 🟡 merge → Overview |

### 2.2 History / analytics tabs

| Tab (v1 id) | Displays | Primary endpoints | Verdict |
|---|---|---|---|
| **Cost / Tokens** (`usage`) | Token spend & cost: by day/model/plugin/team, cost comparison, forecast, anomalies, cache trends, efficiency, compression, cost optimizer | `/api/usage`, `/api/usage/{anomalies,by-plugin,by-model,by-team,cost-comparison,forecast,export,cache-trends,cache-risk,compression,optimization-recommendations}`, `/api/token-velocity`, `/api/model-attribution`, `/api/skill-attribution`, `/api/efficiency`, `/api/cost-optimizer`, `/api/anomalies` | ✅ KEEP (primary analytics page) |
| **Models** (`models`) | Per-model spend/attribution | `/api/model-attribution`, `/api/usage/by-model` | ✅ KEEP (or merge → Cost) |
| **Sub agents** (`subagents`) | Sub-agent runs: lanes, failures, leaderboard, orchestration, run ledger, delegation tree | `/api/subagents`, `/api/orchestration`, `/api/run-ledger`, `/api/task-runs`, `/api/delegation-tree`, `/api/subagents/integrity` | ✅ KEEP |
| **Sessions / Transcripts** (`transcripts`, "Session replay") | Conversations across channels; transcript viewer | `/api/transcripts`, `/api/transcript/<session_id>`, `/api/transcript-events/<session_id>`, `/api/sessions`, `/api/sessions/by-type` | ✅ KEEP |
| **Dives** (`dives`) | Natural-language Q&A over usage (chat UI) | `/api/dives`, `/api/dives/query`, `/api/dives/history`, `/api/dives/save`, `/api/advisor/ask`, `/api/advisor/status` | ✅ KEEP |
| **Clusters** (`clusters`, not in nav) | Session clustering | `/api/sessions/clusters`, `/api/brain/clusters` | 🟡 merge → Brain |
| **History** (`history`, hidden) | Reliability history | `/api/history/reliability` | ❌ DROP (hidden, immature) |

### 2.3 Control / configuration tabs

| Tab (v1 id) | Displays | Primary endpoints | Verdict |
|---|---|---|---|
| **Agents / Inventory** (`inventory`) | Every agent on the machine: runtime, cost, liveness, owner | `/api/inventory`, `/api/inventory/<agent>/owner` | ✅ KEEP |
| **Crons** (`crons`) | Scheduled jobs: list, runs, health, create/run/toggle/fix/delete, run ledger | `/api/crons`, `/api/cron/{run,toggle,fix,delete,update,create,run-log,health-summary,health,kill,kill-all}`, `/api/crons/<id>/runs`, `/api/run-ledger` | ✅ KEEP |
| **Memory** (`memory`) | Persistent memory files, analytics, access log, RAG search | `/api/memory-files`, `/api/memory`, `/api/memory-analytics`, `/api/memory-access`, `/api/memory-rag`, `/api/memory-rag/search`, `/api/file` | ✅ KEEP |
| **Alerts** (`alerts`) | Alert rules, history, active, velocity, notification channels | `/api/alerts/{defaults,rules,history,active,velocity,webhook}`, `/api/alert-channels` | ✅ KEEP |
| **Budget** (within Alerts) | Spend budget config, pause/resume, per-agent budgets | `/api/budget`, `/api/budget/config`, `/api/budget/status`, `/api/budget/{auto-pause,pause,resume,pause-gateway,resume-gateway,is-over-cap}`, `/api/agents/<id>/budget` | ✅ KEEP (local budget enforcement) |
| **Security** (`security`) | Threats, signatures, posture, policy events, integrity, audit, credential scan | `/api/security/{threats,signatures,posture,policy-events,integrity,audit,credential-scan}` | ✅ KEEP |
| **Tool Policy** (`policy`) | Which tools each agent may run; approve/block audit | `/api/tool-policy`, `/api/approvals-audit`, `/api/policy/replay`, `/api/approvals` | ✅ KEEP |
| **Skills** (`skills`) | Installed skills: active/dead, header tokens, 7d usage, source view | `/api/skills`, `/api/skills/<name>`, `/api/skills/<name>/file`, `/api/skills/fidelity` | ✅ KEEP |
| **Approvals** (`approvals`) | Human-in-the-loop approval queue | local: `/api/hitl/{pending,decide,flag,status}`, `/api/nemoclaw/pending-approvals`, `/api/approvals`, `/api/approvals-audit` — **cloud-mediated:** `/api/cloud/approvals`, `/api/cloud/policies`, `/api/cloud/integrations`, `/api/nemoclaw/rules` | ✅ KEEP **local-only** portion; ❌ drop cloud-mediated/visual-builder |
| **Self-Evolve** (`selfevolve`) | Agent self-modification proposal → analyze → fix | `/api/selfevolve/{status,latest,analyze,fix,fix/status}` | 🟡 KEEP-lite (experimental) |
| **Version impact** (`version-impact`) | Changelog impact on your install | `/api/version-impact`, `/api/version`, `/api/update`, `/api/update-check/*`, `/api/install-age` | 🟡 KEEP-lite (fold into Settings) |
| **NemoClaw** (`nemoclaw`, hidden) | NemoClaw governance: policy, drift, approvals | `/api/nemoclaw/{status,policy,governance,metrics,events,rules,pending-approvals,approve,reject}` | 🟡 KEEP-lite (only meaningful for NemoClaw runtime) |
| **Notifications** (`notifications`) | Slack/Email/PagerDuty/Telegram channels | local: `/api/alert-channels` — **cloud-proxy:** `/api/cloud-proxy/api/channels`, `/api/cloud-proxy/api/cloud/account`, `/api/cloud-cta/status` | 🟡 KEEP local alert-channels; ❌ drop cloud-proxy |
| **Fleet sonar** (`fleet`, PRO) | Multi-node radar | local: `/api/nodes`, `/api/nodes/<id>`, `/api/nodes/register` (real multi-node) | ✅ KEEP local multi-node; ❌ drop PRO gate |

### 2.4 Paywall / cloud "fluff" to drop

All of these exist only to upsell ClawMetry Cloud / Pro. **Drop entirely** for
the local-only rewrite:

| Item | Evidence |
|---|---|
| Cloud CTA / "Enable Cloud Sync" | `dashboard.py:11984`, `openCloudModal()`, `partials/cloud-modal.html`, `partials/paywall_modal.html` |
| Cloud sync / OAuth / OTP / snapshot | `/api/cloud-cta/*`, `/api/cloud/*`, `/api/cloud-proxy/*`, `/api/sync-progress`, `/api/cloud-status` (`routes/overview.py`, `routes/meta.py`) |
| Entitlements / license / tiers / paywall | `routes/entitlement.py` (~8.6k lines; `/api/entitlement/*`, `/api/license/*`, `/api/paywall/event`, `/api/tiers`, `/api/features`, `/api/runtimes`) |
| Pro gating (`_is_pro_user`) | `dashboard.py` `is_pro` flag; `routes/meta.py` server-side Pro gate; v2 `frontend/src/components/ProPaywallModal.tsx`; PRO badges in `frontend/src/components/nav.ts` (`approvals`, `fleet`) |
| Pro runtime upsell (Claude Code/Codex/Cursor/Goose…) | `ProPaywallModal.tsx`, `PermissionCollarDial.tsx`, `Entitlement` endpoints |
| NemoClaw governance rule editor (Pro-gated) | `routes/nemoclaw.py` rules endpoints; server-side gate comment in `routes/meta.py` |

---

## 3. Nuxt Rewrite Map

Target conventions (from `/home/xanderr/clawd/dev/projects/nuxt-template/`):
- **Nuxt 4** + **`@nuxt/ui`** (`nuxt.config.ts` → `modules: ['@nuxt/eslint','@nuxt/ui']`).
- Source dir is `app/` (not root): `app/pages/`, `app/components/`,
  `app/composables/`, `app/assets/`, `app/app.vue`, `app/app.config.ts`.
- Root shell in `app/app.vue` uses `<UApp>` → `<UDashboardGroup>` →
  `<UDashboardSidebar>` (`#header`, `#footer`) + `<UDashboardPanel>` (`#body`
  → `<NuxtPage/>`). Nav via `<UNavigationMenu orientation="vertical">`.
- `app/app.config.ts` → `defineAppConfig({ ui: { colors: { primary, neutral } } })`.
- `@nuxt/ui` color mode via `<UColorModeButton>`; theme tokens in
  `app/assets/css/main.css`.
- Components auto-import (PascalCase), composables auto-import (`use*`).

### 3.0 App shell & shared plumbing

| Concern | Nuxt file(s) | Notes |
|---|---|---|
| Root shell | `app/app.vue` | `UApp` + `UDashboardGroup` + `UDashboardSidebar` + `UDashboardPanel`; replace template's "My App" header with Clawbert logo + "clawmetry" wordmark. |
| Theme config | `app/app.config.ts` | `primary: 'red'` (claw-red `#E5342B`), `neutral: 'stone'` to mirror the paper/ink palette. |
| Design tokens | `app/assets/css/main.css` | Port the CSS custom props from `frontend/src/styles.css` (`--claw-red`, `--paper`, `--ink-*`, `--sea`, `--moss`, `--amber`, `--plum`) so the v2 brand survives. |
| Sidebar nav | `app/components/AppSidebar.vue` (or inline in `app.vue`) | Replaces `frontend/src/components/Sidebar.tsx`; group as LIVE / HISTORY / CONTROL (mirrors v1 IA). |
| Top bar | `app/components/AppTopbar.vue` | Theme toggle, density, zoom (port from `Topbar.tsx`). |
| API client | `app/composables/useApi.ts` | `$fetch` wrapper pointing at runtime-config `apiBase` (default `/api`); handles auth header + error/JSON. |
| Polling/SSE | `app/composables/usePolling.ts` | Encapsulates the `setInterval` + `EventSource` patterns from v1 `app.js` (Flow/Brain/Overview). |
| Theme pref | `app/composables/useClawTheme.ts` | light/mid/dark; replace `themeStore.ts`; wire to `useColorMode`. |
| Runtime config | `nuxt.config.ts` `runtimeConfig` | `apiBase`; dev proxy `/api` + `/static` → `http://localhost:8900` (mirror `vite.config.ts`). |
| Mascot | `app/components/ClawbertLogo.vue` | Port inline SVG from `frontend/src/mascot.tsx`. |
| Runtime logos | `app/components/RuntimeLogo.vue` | Consume `clawmetry/static/runtime-logos/{manifest.json,sprite.svg,svg/*}`. |

### 3.1 Page mapping (KEEP features)

| v1/v2 feature | Nuxt page | Data via | Notes |
|---|---|---|---|
| Overview / Live trace | `app/pages/index.vue` | `/api/overview`, `/api/timeline`, `/api/activity-today`, `/api/activity-heatmap` | Landing page = live dashboard. |
| Flow | `app/pages/flow.vue` | `/api/flow`, `/api/flow-events`, `/api/flow/runs`, `/api/flow/lanes` | Poll 3s (port `FlowTracePage.tsx`). |
| Brain / Sessions | `app/pages/brain.vue` | `/api/brain-history`, `/api/brain-stream` | Turn list + drill-in (llm-call-timeline, why). |
| Context | `app/pages/context.vue` | `/api/context-anatomy`, `/api/model-attribution` | Token gauge + per-turn context. |
| Tracing | `app/pages/tracing/index.vue` + `app/pages/tracing/[sessionId].vue` | `/api/traces`, `/api/trace/<id>`, `/api/spans` | Fold Agent Graph here. |
| Turn anatomy | `app/pages/turn-anatomy.vue` | `/api/turn-anatomy`, `/api/turn-anatomy/stalled`, `/api/sessions` | |
| Tool catalog | `app/pages/tools.vue` | `/api/tool-catalog`, `/api/tool-catalog/<name>/calls` | `UAccordion`/`UTable` per tool. |
| Context economics | `app/pages/context-economics.vue` | `/api/context-economics` | |
| Cost / Tokens | `app/pages/cost.vue` | `/api/usage`, `/api/usage/*`, `/api/efficiency`, `/api/cost-optimizer` | Primary analytics page; fold Models here or keep `models.vue`. |
| Sub agents | `app/pages/subagents.vue` | `/api/subagents`, `/api/orchestration`, `/api/run-ledger`, `/api/task-runs`, `/api/delegation-tree` | |
| Session replay | `app/pages/sessions/index.vue` + `app/pages/sessions/[sessionId].vue` | `/api/transcripts`, `/api/transcript/<id>`, `/api/transcript-events/<id>` | Fold Swimlane here. |
| Dives | `app/pages/dives.vue` | `/api/dives`, `/api/dives/query`, `/api/advisor/*` | Chat UI (`marked` render optional). |
| Agents / Inventory | `app/pages/agents.vue` | `/api/inventory`, `/api/inventory/<agent>/owner` | |
| Crons | `app/pages/crons.vue` | `/api/crons`, `/api/cron/*` | |
| Memory | `app/pages/memory.vue` | `/api/memory-files`, `/api/memory-analytics`, `/api/memory-access`, `/api/memory-rag` | |
| Alerts (+Budget) | `app/pages/alerts.vue` | `/api/alerts/*`, `/api/budget/*`, `/api/alert-channels` | |
| Security | `app/pages/security.vue` | `/api/security/*` | |
| Tool policy | `app/pages/tool-policy.vue` | `/api/tool-policy`, `/api/approvals-audit`, `/api/policy/replay` | |
| Skills | `app/pages/skills.vue` | `/api/skills`, `/api/skills/<name>/file` | |
| Approvals (local) | `app/pages/approvals.vue` | `/api/hitl/{pending,decide}`, `/api/approvals`, `/api/approvals-audit` | Local HITL only; no cloud queue. |
| Fleet (multi-node) | `app/pages/fleet.vue` | `/api/nodes`, `/api/nodes/<id>` | Local radar; no PRO gate. |
| Settings (new) | `app/pages/settings.vue` | `/api/version`, `/api/update-check/*`, `/api/install-age`, `/api/version-impact` | Fold Version impact + Self-Evolve + NemoClaw toggles here. |

### 3.2 Component library to build

| Component | Replaces | Purpose |
|---|---|---|
| `AppSidebar.vue` | `Sidebar.tsx` | nav groups + Clawbert header |
| `AppTopbar.vue` | `Topbar.tsx` | theme/density/zoom |
| `ClawbertLogo.vue` | `mascot.tsx` | mascot + wordmark |
| `RuntimeLogo.vue` | `runtime-logos.js` | runtime badge icons |
| `StatCard.vue` | inline v1/v2 cards | KPI tile |
| `TokenGauge.vue` | `ContextPage.tsx` gauge | context-window gauge |
| `EventFeed.vue` | `FlowTracePage.tsx` | live event list |
| `TurnCard.vue` | `BrainPage.tsx` | session turn row |
| `ApprovalCard.vue` | `ApprovalsPage.tsx` | HITL decision row |
| `CodeBlock.vue` | (new) | SKILL.md / transcript / file preview |

---

## 4. Throw Away vs. Preserve

### 4.1 DELETE (the two old frontends + cloud/paywall cruft)

| Path | Why |
|---|---|
| `frontend/` (entire React SPA) | Replaced by Nuxt app |
| `clawmetry/templates/tabs/*.html` (33 files) | v1 vanilla tab markup |
| `clawmetry/templates/partials/*.html` (5 files) | v1 modals/banners |
| `clawmetry/static/css/dashboard.css` | v1 stylesheet |
| `clawmetry/static/js/app.js` (22k lines) + `alerts.js`, `dives.js`, `gw-setup.js`, `auth-bootstrap.js`, `nav-dropdown.js`, `i18n.js` | v1 client logic |
| `clawmetry/static/v2/dist/` | stale prebuilt React bundle |
| `clawmetry/static/vendor/{marked.min.js,purify.min.js}` | only if Markdown rendering not ported; else keep |
| `clawmetry/v2/routes.py` + `clawmetry/v2/route_map.py` + `clawmetry/v2/__init__.py` | v2 SPA serving blueprint + mock `/api/v2/*` endpoints (delete after Nuxt app has its own serving; the `get_context`/`get_cost`/`get_brain` real logic should be migrated into the main `routes/` blueprints or re-exposed) |
| Embedded `DASHBOARD_HTML` (line 3477 dead copy + line 11917 active) in `dashboard.py` | the monolithic v1 shell |
| `partials/{cloud-modal,paywall_modal}.html`, cloud CTA DOM in `dashboard.py` | cloud/paywall |
| `routes/entitlement.py` (and its `/api/entitlement/*`, `/api/license/*`, `/api/paywall/*`, `/api/tiers`, `/api/features`, `/api/runtimes` handlers) | license/paywall/tiers |
| `/api/cloud*`, `/api/cloud-proxy*`, `/api/sync-progress`, `/api/cloud-status` handlers (`routes/overview.py`, `routes/meta.py`, `dashboard.py`) | cloud sync |
| `routes/nemoclaw.py` rule-editor Pro-gated endpoints | if NemoClaw governance dropped; keep local policy endpoints otherwise |

> ⚠️ Deletion of backend route files (`entitlement.py`, cloud handlers) is a
> backend change and must be coordinated with Infra/main agent — the Nuxt app
> only needs them *unreferenced*, not necessarily deleted, to ship.

### 4.2 PRESERVE (assets worth keeping for the new UI)

| Asset | Path | Use in Nuxt |
|---|---|---|
| Wordmark/logo | `clawmetry-logo.svg` (repo root) | primary brand mark → `public/` |
| v1 logo | `clawmetry/static/img/logo.svg` | favicon / fallback |
| Clawbert mascot PNG | `frontend/src/assets/clawbert-logo.png` | copy to `public/` before deleting `frontend/` |
| Clawbert inline SVG | `frontend/src/mascot.tsx` | port to `ClawbertLogo.vue` (read/port before delete) |
| Runtime logos | `clawmetry/static/runtime-logos/{manifest.json,sprite.svg,svg/*.svg}` (12 runtimes) | `RuntimeLogo.vue` |
| i18n catalogs | `clawmetry/static/locales/*.json` (40+ langs) | keep if i18n retained; otherwise archive to `archive/` |
| Design tokens | `frontend/src/styles.css` (`:root` vars) | transcribe into `app/assets/css/main.css` before delete |
| Screenshots | `screenshots/`, `.github/screenshots/`, `docs/screenshots/` | reference for visual parity (do NOT delete) |

---

## 5. Key Risks / Notes for the Rewrite

1. **v2 mock endpoints are traps.** `/api/v2/{ops,approvals,subagents}` return
   hardcoded/seeded data. The Nuxt app must call the **v1 real endpoints**
   (`/api/overview`, `/api/hitl/*`, `/api/subagents`, etc.), not the v2 mocks.
2. **`app.js` is the actual UI.** 22k lines of v1 logic live in
   `clawmetry/static/js/app.js`, not in the `tabs/*.html` scaffolding (which is
   mostly empty containers). Behavior must be reverse-engineered from `app.js`.
3. **Two nav modes.** v1 ships both the left-sidebar IA and the legacy top-nav
   (`?legacy_nav=1`). The Nuxt IA should follow the left-sidebar model.
4. **i18n is heavy** (40+ locales). Recommend English-first for the rewrite;
   keep catalogs but don't block launch on full translation.
5. **`dashboard.py` is a monolith** (18,996 lines). The Nuxt app is the
   opportunity to leave the backend in place but stop rendering HTML from it;
   the `/api/*` blueprints in `routes/` are already cleanly separated and are
   the correct contract for the new UI.
