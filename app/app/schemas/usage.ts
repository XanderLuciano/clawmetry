import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * Cost / tokens analytics schemas (the HISTORY "Cost / Tokens" page).
 *
 * Every schema mirrors the refactored backend at :8903 exactly as observed via
 * curl. Leaf scalars are `.nullish()` because the backend emits `null`/omits
 * fields depending on daemon state and the local-store fast path. No `any`:
 * ambiguous sub-blobs use `looseRecordSchema` / `z.unknown()` and must be
 * narrowed before use.
 */

// ── GET /api/usage ─────────────────────────────────────────────────────────

export const usageDaySchema = z.object({
  date: z.string().nullish(),
  tokens: z.number().nullish(),
  inputTokens: z.number().nullish(),
  outputTokens: z.number().nullish(),
  cacheReadTokens: z.number().nullish(),
  cacheWriteTokens: z.number().nullish(),
  cost: z.number().nullish()
})

export const usageModelBreakdownSchema = z.object({
  model: z.string().nullish(),
  tokens: z.number().nullish()
})

export const usageSessionSchema = z.object({
  agent_id: z.string().nullish(),
  message_count: z.number().nullish(),
  model: z.string().nullish(),
  session_id: z.string().nullish(),
  started_at: z.string().nullish(),
  total_cost_usd: z.number().nullish(),
  total_tokens: z.number().nullish()
})

export const usageResponseSchema = z.object({
  source: z.string().nullish(),
  _source: z.string().nullish(),
  days: z.array(usageDaySchema).nullish(),
  today: z.number().nullish(),
  week: z.number().nullish(),
  month: z.number().nullish(),
  todayCost: z.number().nullish(),
  weekCost: z.number().nullish(),
  monthCost: z.number().nullish(),
  modelBreakdown: z.array(usageModelBreakdownSchema).nullish(),
  // `modelBilling` is `[]` on the local-store fast path and a populated list
  // on the transcripts path; the rows are loosely shaped, so stay unknown.
  modelBilling: z.array(z.unknown()).nullish(),
  // `billingSummary` is `{}` on the fast path and a plain string
  // ("mixed" / "likely_api_key" / "likely_oauth_or_included") otherwise.
  billingSummary: z.union([z.string(), looseRecordSchema]).nullish(),
  sessionCosts: looseRecordSchema.nullish(),
  sessions: z.array(usageSessionSchema).nullish(),
  anomalies: z.array(z.unknown()).nullish(),
  anomalySessionIds: z.array(z.string()).nullish(),
  trend: looseRecordSchema.nullish(),
  warnings: z.array(z.unknown()).nullish(),
  capped_at_24h: z.boolean().nullish()
})

export type UsageResponse = z.infer<typeof usageResponseSchema>

// ── GET /api/usage/by-model ────────────────────────────────────────────────

export const usageModelCostSchema = z.object({
  model: z.string().nullish(),
  provider: z.string().nullish(),
  call_count: z.number().nullish(),
  cost_usd: z.number().nullish(),
  cost_per_call: z.number().nullish(),
  pct_of_total_cost: z.number().nullish(),
  total_tokens: z.number().nullish()
})

export const usageByModelResponseSchema = z.object({
  _source: z.string().nullish(),
  models: z.array(usageModelCostSchema).nullish()
})

export type UsageByModelResponse = z.infer<typeof usageByModelResponseSchema>

// ── GET /api/usage/anomalies ───────────────────────────────────────────────

export const usageAnomalySchema = z.object({
  session_id: z.string().nullish(),
  timestamp: z.number().nullish(),
  cost_usd: z.number().nullish(),
  ratio: z.number().nullish(),
  rolling_avg_usd: z.number().nullish()
})

export const usageAnomaliesResponseSchema = z.object({
  _source: z.string().nullish(),
  anomalies: z.array(usageAnomalySchema).nullish(),
  baseline_7d_avg_usd: z.number().nullish(),
  threshold_multiplier: z.number().nullish()
})

export type UsageAnomaliesResponse = z.infer<typeof usageAnomaliesResponseSchema>

// ── GET /api/usage/forecast ────────────────────────────────────────────────

export const usageForecastResponseSchema = z.object({
  _source: z.string().nullish(),
  available: z.boolean().nullish(),
  budget_exceeded: z.boolean().nullish(),
  cost_this_month_usd: z.number().nullish(),
  daily_rate_usd: z.number().nullish(),
  daily_window: z.array(z.number()).nullish(),
  days_remaining_in_month: z.number().nullish(),
  days_to_budget: z.number().nullish(),
  monthly_budget_usd: z.number().nullish(),
  projected_month_usd: z.number().nullish(),
  window_days: z.number().nullish()
})

export type UsageForecastResponse = z.infer<typeof usageForecastResponseSchema>

// ── GET /api/efficiency ────────────────────────────────────────────────────

export const efficiencyMetricsSchema = z.object({
  avg_context_tokens: z.number().nullish(),
  cache_hit_rate_pct: z.number().nullish(),
  cache_read: z.number().nullish(),
  cache_roi: z.number().nullish(),
  cache_write: z.number().nullish(),
  calls: z.number().nullish(),
  days_with_data: z.number().nullish(),
  tokens_in: z.number().nullish(),
  tokens_out: z.number().nullish(),
  window_cost_usd: z.number().nullish()
})

export const efficiencyRuntimeSchema = z.object({
  actions: z.array(z.unknown()).nullish(),
  cache_saved_monthly_usd: z.number().nullish(),
  grade: z.string().nullish(),
  insufficient_data: z.boolean().nullish(),
  metrics: efficiencyMetricsSchema.nullish(),
  projected_monthly_cost_usd: z.number().nullish(),
  schema: z.number().nullish(),
  score: z.number().nullish(),
  window_days: z.number().nullish()
})

export const efficiencyResponseSchema = z.object({
  actions: z.array(z.unknown()).nullish(),
  byRuntime: z.record(z.string(), efficiencyRuntimeSchema).nullish(),
  cache_saved_monthly_usd: z.number().nullish(),
  grade: z.string().nullish(),
  insufficient_data: z.boolean().nullish(),
  metrics: efficiencyMetricsSchema.nullish(),
  projected_monthly_cost_usd: z.number().nullish(),
  schema: z.number().nullish(),
  score: z.number().nullish(),
  window_days: z.number().nullish()
})

export type EfficiencyResponse = z.infer<typeof efficiencyResponseSchema>

// ── GET /api/cost-optimizer ────────────────────────────────────────────────

export const costOptimizerOpSchema = z.object({
  canOptimize: z.boolean().nullish(),
  cost: z.number().nullish(),
  model: z.string().nullish(),
  timeAgo: z.string().nullish(),
  tokens: z.string().nullish()
})

export const costOptimizerRecommendationSchema = z.object({
  currentModel: z.string().nullish(),
  estimatedSavings: z.string().nullish(),
  reason: z.string().nullish(),
  suggestedLocal: z.string().nullish(),
  task: z.string().nullish()
})

export const costOptimizerSystemSchema = z.object({
  backend: z.string().nullish(),
  cores: z.number().nullish(),
  cpu: z.string().nullish(),
  ram_gb: z.number().nullish()
})

export const costOptimizerResponseSchema = z.object({
  _source: z.string().nullish(),
  expensiveOps: z.array(costOptimizerOpSchema).nullish(),
  llmfitAvailable: z.boolean().nullish(),
  localModels: z.array(z.unknown()).nullish(),
  ollamaInstalled: z.boolean().nullish(),
  potentialSavings: z.string().nullish(),
  projectedMonthlyCost: z.number().nullish(),
  system: costOptimizerSystemSchema.nullish(),
  taskRecommendations: z.array(costOptimizerRecommendationSchema).nullish(),
  todayCost: z.number().nullish()
})

export type CostOptimizerResponse = z.infer<typeof costOptimizerResponseSchema>

// ── GET /api/model-attribution ─────────────────────────────────────────────

export const modelAttributionModelSchema = z.object({
  model: z.string().nullish(),
  provider: z.string().nullish(),
  sessions: z.number().nullish(),
  share_pct: z.number().nullish(),
  turns: z.number().nullish()
})

export const modelAttributionSwitchSchema = z.object({
  from_model: z.string().nullish(),
  to_model: z.string().nullish(),
  session: z.string().nullish()
})

export const modelAttributionResponseSchema = z.object({
  _source: z.string().nullish(),
  model_count: z.number().nullish(),
  models: z.array(modelAttributionModelSchema).nullish(),
  primary_model: z.string().nullish(),
  switch_count: z.number().nullish(),
  switches: z.array(modelAttributionSwitchSchema).nullish(),
  total_turns: z.number().nullish()
})

export type ModelAttributionResponse = z.infer<typeof modelAttributionResponseSchema>
