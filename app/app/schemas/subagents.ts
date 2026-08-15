import { z } from 'zod'

/**
 * Sub-agent analytics schemas (the HISTORY "Sub agents" page).
 *
 * Endpoints: `/api/subagents`, `/api/orchestration`, `/api/run-ledger`,
 * `/api/task-runs`, `/api/delegation-tree`. All shapes verified against the
 * refactored backend at :8903. Every leaf is `.nullish()` because the local
 * store emits `null`/omits fields based on daemon state and which code path
 * (fast DuckDB vs legacy JSONL/gateway) served the response.
 */

// ── GET /api/subagents ─────────────────────────────────────────────────────

export const subagentSchema = z.object({
  sessionId: z.string().nullish(),
  key: z.string().nullish(),
  displayName: z.string().nullish(),
  model: z.string().nullish(),
  status: z.string().nullish(),
  depth: z.number().nullish(),
  parent: z.string().nullish(),
  totalTokens: z.number().nullish(),
  costUsd: z.number().nullish(),
  runtime: z.string().nullish(),
  runtimeMs: z.number().nullish(),
  startedAt: z.number().nullish(),
  updatedAt: z.number().nullish(),
  task: z.string().nullish(),
  error: z.string().nullish(),
  completionResult: z.string().nullish(),
  completionStatus: z.string().nullish(),
  completionTs: z.string().nullish(),
  runtimeFormatted: z.string().nullish(),
  tokensIn: z.number().nullish(),
  tokensOut: z.number().nullish(),
  spawnAck: z.string().nullish(),
  runId: z.string().nullish()
})

/** Status counts are keyed by arbitrary status verb; keep it a string→number
 *  map so unknown buckets (e.g. `completed`, `paused`) don't fail parsing. */
export const subagentCountsSchema = z.record(z.string(), z.number())

export const subagentsResponseSchema = z.object({
  _source: z.string().nullish(),
  counts: subagentCountsSchema.nullish(),
  subagents: z.array(subagentSchema).nullish()
})

export type Subagent = z.infer<typeof subagentSchema>
export type SubagentsResponse = z.infer<typeof subagentsResponseSchema>

// ── GET /api/orchestration ─────────────────────────────────────────────────

export const orchestrationSummarySchema = z.object({
  total: z.number().nullish(),
  active: z.number().nullish(),
  total_cost_usd: z.number().nullish()
})

export const orchestrationResponseSchema = z.object({
  agents: z.array(subagentSchema).nullish(),
  summary: orchestrationSummarySchema.nullish()
})

export type OrchestrationResponse = z.infer<typeof orchestrationResponseSchema>

// ── GET /api/run-ledger ────────────────────────────────────────────────────

export const runLedgerLaneSchema = z.object({
  lane: z.string().nullish(),
  total: z.number().nullish(),
  running: z.number().nullish(),
  queued: z.number().nullish(),
  succeeded: z.number().nullish(),
  failed: z.number().nullish(),
  last_event_at: z.number().nullish()
})

export const runLedgerRunSchema = z.object({
  task_id: z.string().nullish(),
  node_id: z.string().nullish(),
  runtime: z.string().nullish(),
  task_kind: z.string().nullish(),
  source_id: z.string().nullish(),
  requester_session_key: z.string().nullish(),
  owner_key: z.string().nullish(),
  scope_kind: z.string().nullish(),
  child_session_key: z.string().nullish(),
  parent_flow_id: z.string().nullish(),
  parent_task_id: z.string().nullish(),
  agent_id: z.string().nullish(),
  run_id: z.string().nullish(),
  label: z.string().nullish(),
  task: z.string().nullish(),
  status: z.string().nullish(),
  delivery_status: z.string().nullish(),
  notify_policy: z.string().nullish(),
  created_at: z.number().nullish(),
  started_at: z.number().nullish(),
  ended_at: z.number().nullish(),
  last_event_at: z.number().nullish(),
  cleanup_after: z.number().nullish(),
  error: z.string().nullish(),
  progress_summary: z.string().nullish(),
  terminal_summary: z.string().nullish(),
  terminal_outcome: z.string().nullish(),
  updated_at: z.number().nullish()
})

export const runLedgerResponseSchema = z.object({
  _source: z.string().nullish(),
  lanes: z.array(runLedgerLaneSchema).nullish(),
  runs: z.array(runLedgerRunSchema).nullish()
})

export type RunLedgerResponse = z.infer<typeof runLedgerResponseSchema>

// ── GET /api/task-runs ─────────────────────────────────────────────────────

export const taskRunSchema = z.object({
  task_id: z.string().nullish(),
  parent_task_id: z.string().nullish(),
  child_session_key: z.string().nullish(),
  requester_session_key: z.string().nullish(),
  agent_id: z.string().nullish(),
  run_id: z.string().nullish(),
  label: z.string().nullish(),
  task: z.string().nullish(),
  status: z.string().nullish(),
  delivery_status: z.string().nullish(),
  task_kind: z.string().nullish(),
  parent_flow_id: z.string().nullish(),
  created_at: z.number().nullish(),
  started_at: z.number().nullish(),
  ended_at: z.number().nullish(),
  last_event_at: z.number().nullish(),
  error: z.string().nullish(),
  progress_summary: z.string().nullish(),
  terminal_summary: z.string().nullish(),
  terminal_outcome: z.string().nullish(),
  duration_ms: z.number().nullish()
})

export const taskRunsStatsSchema = z.object({
  total: z.number().nullish(),
  succeeded: z.number().nullish(),
  failed: z.number().nullish(),
  running: z.number().nullish(),
  error_rate_pct: z.number().nullish()
})

export const taskRunsResponseSchema = z.object({
  tasks: z.array(taskRunSchema).nullish(),
  counts: z.record(z.string(), z.number()).nullish(),
  stats: taskRunsStatsSchema.nullish(),
  note: z.string().nullish(),
  error: z.string().nullish()
})

export type TaskRunsResponse = z.infer<typeof taskRunsResponseSchema>

// ── GET /api/delegation-tree ───────────────────────────────────────────────

export const delegationChildSchema = z.object({
  key: z.string().nullish(),
  label: z.string().nullish(),
  model: z.string().nullish(),
  prov_agent_type: z.string().nullish(),
  prov_session_turn: z.number().nullish(),
  prov_parent_key: z.string().nullish(),
  prov_total_tokens: z.number().nullish(),
  input_tokens: z.number().nullish(),
  output_tokens: z.number().nullish(),
  total_tokens: z.number().nullish(),
  cost_usd: z.number().nullish(),
  status: z.string().nullish(),
  updated_at: z.number().nullish()
})

export const delegationChainSchema = z.object({
  parent_key: z.string().nullish(),
  parent_display: z.string().nullish(),
  parent_channel: z.string().nullish(),
  children: z.array(delegationChildSchema).nullish(),
  chain_tokens: z.number().nullish(),
  chain_cost_usd: z.number().nullish(),
  child_count: z.number().nullish()
})

export const delegationTreeResponseSchema = z.object({
  _source: z.string().nullish(),
  chains: z.array(delegationChainSchema).nullish(),
  total_subagents: z.number().nullish(),
  total_chain_cost_usd: z.number().nullish()
})

export type DelegationTreeResponse = z.infer<typeof delegationTreeResponseSchema>
