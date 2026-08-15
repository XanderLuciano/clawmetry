import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * GET /api/usage — the primary cost/tokens analytics payload. Several sub-blobs
 * (`billingCoverage`, `sessionCosts`, `billingSummary`) are still loosely
 * shaped upstream, so they're parsed as `Record<string, unknown>` and must be
 * narrowed before use.
 */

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
  _source: z.string().nullish(),
  anomalies: z.array(z.unknown()).nullish(),
  anomalySessionIds: z.array(z.string()).nullish(),
  billingCoverage: looseRecordSchema.nullish(),
  billingSummary: looseRecordSchema.nullish(),
  capped_at_24h: z.boolean().nullish(),
  days: z.array(usageDaySchema),
  modelBilling: z.array(z.unknown()).nullish(),
  modelBreakdown: z.array(usageModelBreakdownSchema).nullish(),
  month: z.number().nullish(),
  monthCost: z.number().nullish(),
  routing_savings_usd: z.number().nullish(),
  routing_substitutions: z.array(z.unknown()).nullish(),
  sessionCosts: looseRecordSchema.nullish(),
  sessions: z.array(usageSessionSchema).nullish()
})

export type UsageResponse = z.infer<typeof usageResponseSchema>
