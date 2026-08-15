import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * Crons — GET /api/crons plus the health, run-log, run-history and mutation
 * surfaces. Every shape here was verified against the refactored local-only
 * backend (http://localhost:8903). Field names are pinned to what the backend
 * actually emits (e.g. `lastExitCode` sits on the job, not inside `state`).
 */

// ── Schedule ────────────────────────────────────────────────────────────────
// Read shape (as returned by /api/crons). Observed variants:
//   {"kind":"at","at":"2026-08-26T00:00:00.000Z"}
//   {"kind":"cron","expr":"0 14 * * 0","tz":"America/Los_Angeles"}
//   {"kind":"every","everyMs":3600000,"anchorMs":..., "staggerMs":...}
export const cronScheduleSchema = z.object({
  kind: z.string().nullish(),
  at: z.string().nullish(),
  expr: z.string().nullish(),
  tz: z.string().nullish(),
  everyMs: z.number().nullish(),
  anchorMs: z.number().nullish(),
  staggerMs: z.number().nullish()
})

// ── State ───────────────────────────────────────────────────────────────────
export const cronStateSchema = z.object({
  lastStatus: z.string().nullish(),
  lastRunAtMs: z.number().nullish(),
  nextRunAtMs: z.number().nullish(),
  lastError: z.string().nullish(),
  consecutiveFailures: z.number().nullish(),
  lastDurationMs: z.number().nullish(),
  // Freeform extras the DuckDB `data` blob may splice in (runHistory, lastCostUsd).
  runHistory: z.array(looseRecordSchema).nullish(),
  lastCostUsd: z.number().nullish()
})

// ── Job ─────────────────────────────────────────────────────────────────────
export const cronJobSchema = z.object({
  id: z.string().nullish(),
  name: z.string().nullish(),
  enabled: z.boolean().nullish(),
  schedule: cronScheduleSchema.nullish(),
  state: cronStateSchema.nullish(),
  lastExitCode: z.number().nullish(),
  createdAtMs: z.number().nullish(),
  cost_usd: z.number().nullish(),
  cost_session_count: z.number().nullish(),
  cost_session_ids: z.array(z.string()).nullish(),
  detachedAt: z.number().nullish(),
  targetSessionId: z.string().nullish(),
  task: z.string().nullish(),
  watchedCommand: z.string().nullish()
})

export const cronsResponseSchema = z.object({
  _source: z.string().nullish(),
  jobs: z.array(cronJobSchema)
})

// ── /api/cron-health (normalised per-job health) ────────────────────────────
export const cronHealthStatsSchema = z.object({
  success_rate: z.number().nullish(),
  total_runs: z.number().nullish(),
  avg_duration_ms: z.number().nullish(),
  total_cost_usd: z.number().nullish()
})

export const cronHealthItemSchema = z.object({
  id: z.string().nullish(),
  name: z.string().nullish(),
  enabled: z.boolean().nullish(),
  health: z.string().nullish(),
  stats: cronHealthStatsSchema.nullish(),
  recent_runs: z.array(z.unknown()).nullish(),
  last_error: z.string().nullish()
})

export const cronHealthTotalsSchema = z.object({
  total: z.number().nullish(),
  ok: z.number().nullish(),
  error: z.number().nullish(),
  silent: z.number().nullish(),
  disabled: z.number().nullish(),
  warning: z.number().nullish()
})

export const cronHealthResponseSchema = z.object({
  _source: z.string().nullish(),
  crons: z.array(cronHealthItemSchema),
  totals: cronHealthTotalsSchema.nullish(),
  has_anomalies: z.boolean().nullish()
})

// ── /api/cron/health-summary (per-job health + anomaly flags) ───────────────
export const cronHealthSummaryItemSchema = z.object({
  id: z.string().nullish(),
  name: z.string().nullish(),
  enabled: z.boolean().nullish(),
  health: z.string().nullish(),
  lastStatus: z.string().nullish(),
  lastRunAtMs: z.number().nullish(),
  lastDurationMs: z.number().nullish(),
  nextRunAtMs: z.number().nullish(),
  consecutiveFailures: z.number().nullish(),
  lastError: z.string().nullish(),
  costUsd: z.number().nullish(),
  costSessionCount: z.number().nullish(),
  monthlyProjectedCost: z.number().nullish(),
  avgCost: z.number().nullish(),
  isSilent: z.boolean().nullish(),
  costSpike: z.boolean().nullish(),
  durationSpike: z.boolean().nullish(),
  expectedIntervalMs: z.number().nullish()
})

export const cronHealthSummaryResponseSchema = z.object({
  _source: z.string().nullish(),
  jobs: z.array(cronHealthSummaryItemSchema),
  totals: cronHealthTotalsSchema.nullish(),
  hasAnomalies: z.boolean().nullish(),
  hasErrors: z.boolean().nullish(),
  hasSilent: z.boolean().nullish()
})

// ── /api/crons/<id>/runs (per-job run timeline) ─────────────────────────────
export const cronRunRecordSchema = z.object({
  ts: z.number().nullish(),
  duration_ms: z.number().nullish(),
  status: z.string().nullish(),
  error: z.string().nullish(),
  usage: looseRecordSchema.nullish(),
  delivered_at: z.number().nullish(),
  next_run_at: z.number().nullish()
})

export const cronRunsResponseSchema = z.object({
  jobId: z.string().nullish(),
  runs: z.array(cronRunRecordSchema),
  count: z.number().nullish(),
  source: z.string().nullish(),
  file: z.string().nullish()
})

// ── /api/cron-run-log (session transcript) ──────────────────────────────────
export const cronRunLogEventSchema = z.object({
  role: z.string().nullish(),
  timestamp: z.string().nullish(),
  content: z.string().nullish()
})

export const cronRunLogResponseSchema = z.object({
  sessionId: z.string().nullish(),
  events: z.array(cronRunLogEventSchema),
  _source: z.string().nullish()
})

// ── Mutation responses ──────────────────────────────────────────────────────
// Success → 200 {ok:true, message, result}; scope gate → 409
// {ok:false, scope_pending:true, error}; otherwise 502 {ok:false, error}.
// /api/cron/<id>/kill additionally carries `jobId` + `enabled`.
export const cronCommandResponseSchema = z.object({
  ok: z.boolean().nullish(),
  message: z.string().nullish(),
  error: z.string().nullish(),
  scope_pending: z.boolean().nullish(),
  paused: z.boolean().nullish(),
  result: z.unknown().nullish(),
  jobId: z.string().nullish(),
  enabled: z.boolean().nullish()
})

// ── Mutation inputs (Zod-validated before POST) ─────────────────────────────
// Write-side schedule matches cron_schedule_to_cli_args: "cron" (expr|tz),
// "every"/"interval" (interval|everyMs), "at" (at|atMs).
export const cronScheduleInputSchema = z.object({
  kind: z.string().min(1),
  expr: z.string().nullish(),
  cron: z.string().nullish(),
  tz: z.string().nullish(),
  everyMs: z.number().nullish(),
  interval: z.string().nullish(),
  at: z.string().nullish(),
  atMs: z.number().nullish()
})

export const cronCreateInputSchema = z.object({
  name: z.string().min(1),
  schedule: cronScheduleInputSchema,
  enabled: z.boolean().nullish(),
  prompt: z.string().nullish(),
  message: z.string().nullish(),
  channel: z.string().nullish(),
  model: z.string().nullish(),
  description: z.string().nullish()
})

export const cronUpdatePatchSchema = z.object({
  name: z.string().nullish(),
  description: z.string().nullish(),
  prompt: z.string().nullish(),
  message: z.string().nullish(),
  model: z.string().nullish(),
  channel: z.string().nullish(),
  schedule: cronScheduleInputSchema.nullish(),
  enabled: z.boolean().nullish()
})

export const cronUpdateInputSchema = z.object({
  jobId: z.string().min(1),
  patch: cronUpdatePatchSchema
})

export const cronIdInputSchema = z.object({
  jobId: z.string().min(1)
})

export const cronToggleInputSchema = z.object({
  jobId: z.string().min(1),
  enabled: z.boolean().nullish()
})

export type CronJob = z.infer<typeof cronJobSchema>
export type CronsResponse = z.infer<typeof cronsResponseSchema>
export type CronHealthResponse = z.infer<typeof cronHealthResponseSchema>
export type CronHealthItem = z.infer<typeof cronHealthItemSchema>
export type CronHealthSummaryResponse = z.infer<typeof cronHealthSummaryResponseSchema>
export type CronHealthSummaryItem = z.infer<typeof cronHealthSummaryItemSchema>
export type CronRunRecord = z.infer<typeof cronRunRecordSchema>
export type CronRunsResponse = z.infer<typeof cronRunsResponseSchema>
export type CronRunLogEvent = z.infer<typeof cronRunLogEventSchema>
export type CronRunLogResponse = z.infer<typeof cronRunLogResponseSchema>
export type CronCommandResponse = z.infer<typeof cronCommandResponseSchema>
export type CronCreateInput = z.infer<typeof cronCreateInputSchema>
export type CronUpdateInput = z.infer<typeof cronUpdateInputSchema>
