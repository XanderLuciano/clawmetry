# Upstream Catch-Up Analysis

**Generated:** 2026-07-24 (Fri)
**Our fork:** `XanderLuciano/clawlytics` @ `918f6ba` (2026-07-01)
**Upstream:** `vivekchand/clawmetry` @ `394c047` (2026-07-24)
**Total commits behind:** 310 (Jul 1 – Jul 24)
**Date range:** 2026-07-01 through 2026-07-24

---

## 1. NOTABLE NEW FEATURES

### 🧠 Brain / Activity Feed / Session Handling
- **OpenClaw v3 conversation rendering in Brain feed** (Jul 7) — `#3581/#3582` — Full chat replies now render in the Brain/Activity feed. OpenClaw v3 chat turns were previously invisible. This is **highly relevant** to our fork.
- **Full chat replies deduplication** (Jul 8) — `#3586` — De-dup v3 text + roomier caps in the Brain feed.
- **Activity feed deduplication fix** (Jul 22) — `#3935` — OpenClaw replies no longer render twice in Activity feed.
- **Surface PTY relay fields** in `list_sessions()` extra (Jul 21) — `#3874`
- **Surface `runtimeAlias` and `thinkingMode`** in `list_sessions()` (Jul 12) — `#3681`
- **Surface Talk/Voice Call session fields** on `list_sessions()` (Jul 6) — `#3557`
- **Capture cron-configured agent-turn model** on sessions (Jul 6) — `#3554`
- **Surface cron-level model** in /api/crons response (Jul 7) — `#3572`
- **Surface `unauthorized_call_count`** in sessions list (Jul 4) — `#3530`
- **Surface cron on-exit schedule kind** + detached-run marker on sessions (Jul 4) — `#3527`
- **Surface `external_api_calls`** in transcript fast path (Jul 2) — `#3485`
- **Surface `externalHarness` flag** + classify openclaw attach sessions (Jul 2) — `#3481`
- **Surface per-conversation `capabilityProfile`** in Session.extra (Jul 2) — `#3486`

### 💰 Cost Tracking / Paywall / Usage
- **Paywall rolling event store** + `/api/paywall/events/{summary,recent}` (Jul 22) — A **major new subsystem** for paywall events. Records and queries cost/anomaly events with filter kwargs.
- **Paywall `since/until` time-window filters** on events endpoints (Jul 24) — `#3986`
- **`upgrade_required_body_for_runtime` runtime-side twin** of `upgrade_required_body` (Jul 22)
- **Smart-routing savings in `/api/usage`** (Jul 1) — `#3450` — `routing_savings_usd` + `routing_substitutions` now surfaced. **Directly relevant.**
- **Audit-log DuckDB table** + `/api/audit-log` endpoint (Jul 1) — `#3420`
- **VM-usage-log ingest**: per-VM LLM cost for token-blind runtimes (Jul 20) — `#3846` — **Relevant** if we use any token-blind models.
- **GPT-5.6 family pricing** added to `MODEL_OVERRIDES` (Jul 3) — `#3504`
- **Per-runtime cost attribution fix** — attributing rollups by session-id prefix (Jul 2) — `#3490`

### 📊 Dashboard / Reports
- **Reports tab** — Markdown + embedded DuckDB SQL (Jul 7) — `#3564` — **Highly relevant.** New UI for running SQL reports against DuckDB.
- **Agent Resources data layer** — Two new DuckDB tables + 5 CRUD methods (Jul 5) — `#3544`
- **Onboarding detects all 14 runtimes** and states free vs Pro honestly (Jul 22) — `#3921`
- **Runtime-aware empty state** + Agent Builder pill (Jul 23) — `#3973`
- **Skill Workshop approval policy** surfaced in skills tab + via GET `/api/skills/workshop` (Jul 16/20) — `#3851`, `#3769`
- **Honest Agents tab empty state** when daemon not running but runtime detected (Jul 22) — `#3918`
- **Surface NemoClaw advisor output-state** classification (Jul 22) — `#3910`
- **`_is_pro_user`** honors signed-license self-hosted Pro tiers (Jul 22)
- **Surface gateway rotating log files** in OpenClawAdapter (Jul 20) — `#3843`
- **Surface gateway host/system status** fields on DetectResult.meta (Jul 6) — `#3556`

### 🔌 OpenClaw Adapter / Detection (our runtime)
- **Surface trusted-proxy device pairing state** in `DetectResult.meta` (Jul 21) — `#3893`
- **Surface who's-online presence roster** from `gateway.status` (Jul 21) — `#3891`
- **Surface `skills.workshop.approvalPolicy`** in adapter detect() metadata (Jul 24) — `#3992`
- **Surface `sandboxGpuProof` status** in sandbox inference configs (Jul 24) — `#3994`
- **Surface gateway subsystem log events** in detect() meta (Jul 24) — `#3991`
- **Surface ClawRouter provider plugin** in OpenClawAdapter (Jul 4) — `#3529`
- **Observe pinned MCP app widget state** from gateway (Jul 21) — `#3896`
- **Surface plugin ingress lifecycle phases** in gateway plugin health (Jul 21) — `#3887`
- **Surface utilityModel identity and usage** in list_sessions() (Jul 5) — `#3539`

### 🧩 DuckDB / Data Ingestion
- **DuckDB-backed intent-drift endpoint** + refresh `gateway_health` perf baseline (Jul 2) — `#3489` — **Directly relevant** — DuckDB schema changes.
- **Ingest NemoClaw advisor-session JSONL** alongside main sessions (Jul 13) — `#3705` — **Relevant** — new ingestion path.
- **Ingest OpenClaw backup/snapshot lifecycle** into DuckDB (Jul 16) — `#3770`
- **Ingest `openclaw doctor` diagnostic findings** (Jul 2) — `#3472`
- **Ingest and price `tts.speak` gateway RPC events** (Jul 7) — `#3578`
- **Ingest NemoClaw onboarding trace-timing artifact** (Jul 11) — `#3662`
- **Surface `runtimeKind` in NemoClaw list_sessions/list_events** (Jul 3) — `#3496`

### 🌍 New Runtimes
- **Pi and Deep Agents runtimes** added (Jul 9) — `#3597` — 13th and 14th runtime types in registry.
- **Discover terminal sandboxes from agents.yaml** for NemoClaw (Jul 3) — `#3508`

### 🎯 Entitlement / Pricing API (massive expansion)
The upstream has invested extremely heavily in the entitlement/pricing API. There are ~80+ commits in this category alone, all adding endpoints to `/api/entitlement/*`. Key additions:

- **Batch-perspective endpoints** (`_at_batch`, `_path_batch`, `_batch_at`) across feature, runtime, tier, channel, and capacity axes
- **Catalog endpoints** (`channel_catalog`, `tier_catalog`, `feature_catalog`, `runtime_catalog`)
- **Path endpoints** (`tier_path`, `feature_path`, `runtime_path`, `capacity_diff_path`, `lock_reason_path`)
- **Headroom/batch** (`capacity_headroom`, `capacity_headroom_batch`)
- **Batch helpers** for upgrade/downgrade paths, tier specs, lock reasons, and min-tier calculations

**Impact on us:** Very low. These are upstream Pro/Cloud features that we don't use. The local DuckDB queries are unaffected.

### 🔧 CLI Enhancements
- `clawmetry channels` — list adapters + concurrent-channel cap (Jul 19)
- `clawmetry channels --why N` — lock-reason for capacity axis (Jul 20)
- `clawmetry nodes` — capacity-axis sibling of channels (Jul 21)
- `clawmetry retention` — capacity-axis for event-retention window (Jul 21)
- `clawmetry bundle` — mixed 5-axis constraint bundles (Jul 24)
- `clawmetry extensions` — surface loaded/failed entry-point plugins (Jul 21)
- `clawmetry {features,runtimes} --why <id>` diagnostic (Jul 19)
- `clawmetry diagnose` — scriptable read of entitlement resolver inputs (Jul 20)
- `--json` flag on `status`, `verify-integrity`, `license`, `activate` (Jul 19-20)
- OS keychain storage for workspace `enc_key` (Jul 20)

---

## 2. BUG FIXES (Relevant to Us)

| Date | Commit | Description | Relevance |
|------|--------|-------------|-----------|
| Jul 1 | `e7c1327` | Read cron data from `state/openclaw.sqlite` (OpenClaw v2026.6.5+) | ⚠️ **Directly relevant** — SQLite path could break cron sync |
| Jul 1 | `f5f61ce` | Global emergency-stop endpoint + proxy enforcement | 🟡 Low urgency |
| Jul 1 | `ba9e3c2` | Move hashlib import above SQLite/flat-file conditional in `sync_crons` | ⚠️ **Relevant** — affects cron sync stability |
| Jul 1 | `5382380` | Mirror harness tools-present gate in `_nemoclaw_tool_catalog_state()` | 🟡 NemoClaw-specific |
| Jul 1 | `19670eb` | Stream NemoClaw OCSF audit logs with Popen tail | 🟡 NemoClaw-specific |
| Jul 2 | `03eab6e` | DuckDB-backed intent-drift endpoint + refresh gateway_health perf baseline | 🔴 **Directly relevant** — DuckDB schema change |
| Jul 2 | `e58a739` | Fix cost rollups by session-id prefix | 🔴 **Cost tracking fix** |
| Jul 2 | `bb37d51` | TZ-safe pid-reuse guard for claude_code (macOS, no psutil) | 🟡 Cross-platform fix |
| Jul 2 | `9e127d1` | Ingest openclaw doctor diagnostic findings | 🟢 Nice to have |
| Jul 2 | `8f579fa` | Surface externalHarness flag + classify openclaw attach sessions | 🟡 Session classification |
| Jul 2 | `b55669f` | Surface DNS-backed HTTPS fail-closed denial events | 🟡 Security signal |
| Jul 2 | `2346157` | Surface per-conversation capabilityProfile in Session.extra | 🟡 Session metadata |
| Jul 3 | `cdb02ab` | Approvals deny-kill enforcement + close watcher watermark race | 🟡 Approvals-specific |
| Jul 3 | `92f1469` | Locale-independent ps start-time reading (non-English macOS) | 🟡 macOS edge case |
| Jul 3 | `6579e42` | Read `CM_KEY=scroll://...` env var on connect (v5 node pairing) | 🟡 Node pairing |
| Jul 3 | `606118c` | Surface on-exit trigger and detached-run metadata in DuckDB write-through | 🔴 **DuckDB write-through fix** |
| Jul 3 | `afeef34` | Add GPT-5.6 family pricing to MODEL_OVERRIDES | ⚠️ **Cost calc fix** |
| Jul 4 | `f8c9f54` | Surface unauthorized_call_count in sessions list | 🟡 Session data |
| Jul 5 | `55ca245` | Surface utilityModel identity and usage in list_sessions() | 🟡 Session metadata |
| Jul 6 | `6820c6f` | Approval watcher starves rows after 2,000-row page cap | 🟡 Approval limit fix |
| Jul 6 | `6745a62` | Surface gateway host/system status fields on DetectResult.meta | 🟡 Detection metadata |
| Jul 6 | `b757f32` | Capture cron-configured agent-turn model on sessions | 🟡 Cron + sessions |
| Jul 7 | `e0f715b` | OpenClaw v3 chat turns reach the Brain feed (Activity tab was empty) | 🔴 **Brain feed fix** |
| Jul 7 | `1fce95f` | Full chat replies in Brain feed — dedup v3 text + roomier caps | 🔴 **Brain feed fix** |
| Jul 7 | `5460fb1` | Ingest and price tts.speak gateway RPC events | 🟡 RPC pricing |
| Jul 7 | `1fd3f99` | Surface cron-level model field in /api/crons response | 🟡 Cron data |
| Jul 7 | `e3e24d4` | Merge /tmp/gateway.log for container-runtime NemoClaw sandbox logs | 🟡 Logs |
| Jul 8 | `1fce95f` | De-dup v3 text + roomier caps in Brain feed | 🔴 **Brain feed fix** |
| Jul 12 | `0eed7e6` | Surface runtimeAlias and thinkingMode in list_sessions() | 🟡 Session metadata |
| Jul 12 | `08aadb1` | Surface per-cron model in /api/cron/health-summary | 🟡 Cron data |
| Jul 12 | `9322254` | Surface dcodeSupervisionFeasible for deepagents-code sandboxes | 🟡 DeepAgents |
| Jul 12 | `7cb8678` | Parse JSON type-tagged records, surface rotation notices in log streams | 🟡 Log parsing |
| Jul 13 | `c143b68` | Capture runtime and thinking_level from model_change events | 🟡 Session enrichment |
| Jul 13 | `4ecde21` | Ingest NemoClaw advisor-session JSONL alongside main sessions | ⚠️ **Ingestion change** |
| Jul 14 | `1ed26cd` | Map advisor tool_execution_start/end events + surface retry fields | 🟡 NemoClaw events |
| Jul 14 | `d9ab46c` | Promote model field to first-class column in crons | 🟡 Crons schema |
| Jul 16 | `d1de909` | Ingest OpenClaw backup/snapshot lifecycle into DuckDB | 🔴 **DuckDB ingestion** |
| Jul 17 | `8a52ee1` | Stop dashboard import from closing sys.stdout (silent --help on Windows) | 🟡 Windows |
| Jul 17 | `b6cdb5f` | `--start-sync-now` skips redundant second OTP | 🟡 Sync connect |
| Jul 17 | `d4dca8b` | Surface gateway supervisor mode in host status | 🟡 Host status |
| Jul 17 | `d5fe557` | Add ClickClack channel adapter (sync + entitlements + route) | 🟡 New channel |
| Jul 20 | `46ad37d` | Windows POSIX-only API crashes and broken pid liveness probes | 🟡 Windows |
| Jul 20 | `dcc7672` | Patch ntpath.expanduser in conftest to honor HOME on Windows | 🟡 Windows test |
| Jul 20 | `21fad4e` | Surface gateway rotating log files in OpenClawAdapter | 🟡 Log file detection |
| Jul 21 | `66f1a70` | Surface PTY relay fields in list_sessions() extra | 🟡 Session metadata |
| Jul 21 | `d9c7659` | Pre-rename clawmetry.exe on Windows before pip upgrade | 🟡 Windows |
| Jul 21 | `3e36a38` | current_license_info returns uniform shape on invalid signature | 🟡 License |
| Jul 22 | `3ee05b0` | Stop OpenClaw replies rendering twice in Activity feed | 🔴 **Brain feed fix** |
| Jul 22 | `d4d0a44` | Honest Agents tab empty state when daemon not running | 🟡 UI state |
| Jul 22 | `3474501` | Surface NemoClaw advisor output-state classification | 🟡 NemoClaw |
| Jul 22 | `5ff18b4` | `_is_pro_user` honors signed-license self-hosted Pro tiers | 🟡 License |
| Jul 23 | `ce4bac1` | Add missing /healthz liveness-probe endpoint | 🟡 Health check |
| Jul 23 | `5996721` | Add OS temp-dir fallback to `_gateway_log_files()` | 🟡 Log path |
| Jul 23 | `f224a2a` | Add ClickClack to frontend icon/color/slot maps | 🟡 UI |
| Jul 24 | `7bcc9f0` | Surface skills.workshop.approvalPolicy in adapter detect() metadata | 🟡 Metadata |
| Jul 24 | `4180597` | Surface sandboxGpuProof status in sandbox inference configs | 🟡 Metadata |
| Jul 24 | `2330dd1` | Surface gateway subsystem log events in detect() meta | 🟡 Metadata |

---

## 3. UI/UX CHANGES

- **Runtime-aware empty state** + Agent Builder pill (Jul 23) — `#3973`
- **ClickClack channel** icon/color/slot maps (Jul 23) — `#3969`
- **Reports tab** with DuckDB SQL (Jul 7) — `#3564` — **Relevant**
- **Honest Agents tab empty state** when daemon not running (Jul 22) — `#3918`
- **Onboarding detects all 14 runtimes** (Jul 22) — `#3921`
- **Pin + label selected runtime's roster row** (Jul 2) — `#3482`
- **Skill Workshop approval policy** in skills tab (Jul 20) — `#3851`
- **Windows hardening** — auto-update brick, uninstall crash fixes, log streams (Jul 22) — `#3920`
- **Free runtimes always visible** + live session-count refresh in switcher (Jul 11) — `#3646`

---

## 4. PERFORMANCE / REFACTORING

- **DuckDB-backed intent-drift endpoint** + refreshed gateway_health perf baseline (Jul 2) — `#3489` — Contains perf improvements to DuckDB queries.
- **Removed vestigial `clawmetry/blueprints/` orphan directory** (Jul 5) — `#3542`
- **Migrated `/api/audit-log`** to shared `@gate` decorator (Jul 17) — `#3799`
- **Migrated `/api/otel/export`** to shared `@gate` decorator (Jul 17) — `#3790`
- **Removed ungated duplicate GET /api/audit-log** from routes/health.py (Jul 19) — `#96283d1`
- **Various entitlement endpoint migrations** to shared `@gate` pattern

---

## 5. INFRASTRUCTURE / DEPS

- **Bump actions/setup-python from 6 to 7** (Jul 20) — `#3853`
- **Bump actions/setup-node from 6 to 7** (Jul 20) — `#3852`
- **29 version bumps** (v0.12.535 → v0.12.567) / `[skip ci]` chore commits
- **20 RELEASE commits** carrying grouped feature sets
- **i18n translation syncs** (Jul 2, Jul 23)
- **C6 E2E robustness system** — extensive CI/ops workflow additions
- **Auto-quarantine system (C7)** for flaky E2E tests within 24h (Jul 14/21)

---

## 6. OUR RELEVANT AREAS — DEEP DIVE

### DuckDB Ingestion & Schema (🔴 CRITICAL)
These are the changes most likely to affect our fork. We need to audit each:

| Commit | Change | Needed Action |
|--------|--------|---------------|
| `e7c1327` | Read cron data from `state/openclaw.sqlite` (OpenClaw v2026.6.5+) | ⚠️ Verify our OpenClaw version is compatible |
| `03eab6e` | DuckDB-backed intent-drift endpoint + refresh gateway_health perf baseline | 🔴 **Check if gateway_health table schema changed** |
| `606118c` | Surface on-exit trigger + detached-run metadata via DuckDB write-through | 🔴 **Verify DuckDB cron table schema additions** |
| `d1de909` | Ingest OpenClaw backup/snapshot lifecycle into DuckDB | 🔴 **New DuckDB ingestion path** — check if `backup` table added |
| `4ecde21` | Ingest NemoClaw advisor-session JSONL alongside main sessions | ⚠️ **New ingestion path** for advisor sessions |
| `d9ab46c` | Promote model field to first-class column in crons | 🔴 **Cron table schema change** |
| `9e127d1` | Ingest `openclaw doctor` diagnostic findings | ⚠️ **New ingestion path** |

### Sync Daemon (🟡 MODERATE)
- `b6cdb5f` — `--start-sync-now` skips redundant second OTP — sync stability fix
- `ba9e3c2` — Move hashlib import above SQLite/flat-file conditional in `sync_crons`
- `c220d43`+ — Bunch of sqlite-cron-related fixes
- Approval watcher page cap fix (`6820c6f`)

### Event Parsing & OpenClaw v3 Compatibility (🔴 CRITICAL)
- **`e0f715b` / `93681d8`** — OpenClaw v3 chat turns reach the Brain feed. **This is the single most important change for us.** Before this fix, OpenClaw v3 conversations were completely invisible in the activity feed.
- **`1fce95f` / `a3d8125`** — Full chat replies in the feed, dedup v3 text
- **`3ee05b0`** — Stop OpenClaw replies rendering twice (dedup fix)
- **`c143b68`** — Capture runtime and thinking_level from model_change events
- **`5460fb1`** — Ingest and price `tts.speak` gateway RPC events

### Cost Calculation (🔴 CRITICAL)
- **`e58a739` / `dfe6e89`** — **Per-runtime cost attribution fix**: rollups by session-id prefix. This fixes incorrect cost attribution between runtimes that share session ID prefixes. **We must carry this fix.**
- **`72df70c` / `3449`** — Smart-routing savings surfaced in `/api/usage` (`routing_savings_usd` + `routing_substitutions`)
- **`afeef34`** — GPT-5.6 family pricing added to `MODEL_OVERRIDES`
- **`98aff76`** — Paywall rolling event store + `/api/paywall/events/*`

### Web Dashboard
- **`ccd5b7a`** — Reports tab with embedded DuckDB SQL (highly useful for our analytics dashboard)
- **`e1dcfd7`** — Agent Resources data layer (2 DuckDB tables)
- **`f2f6c78` / `eafec7a`** — Runtime-aware empty state + Agent Builder pill
- **`ac334bb`** — `--json` flag on `clawmetry status` (useful for scripting our dashboard)

### API Endpoints (Relevant to our usage)
- `/api/usage` — Now includes `routing_savings_usd` + `routing_substitutions`
- `/api/audit-log` — New endpoint with DuckDB backing
- `/api/paywall/events/{summary,recent}` — New event store
- `/api/session-insight/` — Now filters `waste_flags` under paywall enforce mode
- `/api/health-timeline` — Gated on entitlement
- `/api/skills/workshop` — Exposes approval policy

---

## SUMMARY: WHAT WE SHOULD MERGE / REVIEW

### 🔴 Must-Have (directly affects our fork's reliability)

1. **Cost attribution fix** (`e58a739`) — Per-runtime cost rollup by session-id prefix
2. **OpenClaw v3 Brain feed fixes** (`e0f715b`, `1fce95f`, `3ee05b0`) — Without these, v3 conversations don't render in the Activity feed
3. **Cron SQLite read path** (`e7c1327`) — Ensures compatibility with OpenClaw v2026.6.5+
4. **DuckDB write-through for on-exit job metadata** (`606118c`)
5. **DuckDB backup/snapshot lifecycle ingestion** (`d1de909`)
6. **Intent-drift DuckDB perf baseline** (`03eab6e`)
7. **Model promoted to first-class column in crons** (`d9ab46c`)
8. **Smart-routing savings in usage** (`72df70c`)

### 🟡 Should Review (improves functionality)

1. **Reports tab with DuckDB SQL** (`ccd5b7a`) — Great for analytics
2. **Agent Resources DuckDB tables** (`e1dcfd7`) — New data layer
3. **OpenClaw doctor ingestion** (`9e127d1`)
4. **Gateway rotating log file detection** (`21fad4e`)
5. **External harness / attach session classification** (`8f579fa`)
6. **CLI JSON flags** for status/verify-integrity/license (`ac334bb`, `d836999`, `61e608b`)
7. **All detection metadata improvements** (`7bcc9f0`, `4180597`, `2330dd1`, `2835033`, `8ce3f34`, `6745a62`)
8. **capabilityProfile + PTY relay fields** in sessions (`2346157`, `66f1a70`)

### 🟢 Skip (entitlement/pricing farm, irrelevant to our fork)

- ~80 entitlement batch/path/catalog commits
- E2E/C6 CI infrastructure commits
- Windows-specific fixes
- NemoClaw-specific fixes
- Translation sync commits
- Most `[RELEASE]` and `chore: bump` commits

---

## STATS

| Metric | Count |
|--------|-------|
| Total commits behind | 310 |
| New features | 128 |
| Bug fixes | 95 |
| Chores (bumps, deps) | 29 |
| Test/E2E | 27 |
| Releases | 20 |
| Docs | 6 |
| CI | 5 |
| Date range | 2026-07-01 → 2026-07-24 |
| Upstream release delta | v0.12.535 → v0.12.567 |

---

*Generated by automated upstream commit analysis.*
