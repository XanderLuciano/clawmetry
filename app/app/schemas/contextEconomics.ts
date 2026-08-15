import { z } from 'zod'

/**
 * Context-economics feature schemas.
 *
 * Endpoint covered:
 *   GET /api/context-economics -> contextEconomicsResponseSchema
 *
 * `compactions` and `overflow_sessions` are empty in current captures but are
 * kept as `z.array(z.unknown())` so the page narrows them defensively rather
 * than assuming a shape that may drift. Types derive solely via `z.infer`.
 */

/** One context-utilization sample. */
export const contextUtilizationPointSchema = z.object({
  model: z.string().nullish(),
  pct: z.number().nullish(),
  session_id: z.string().nullish(),
  tokens: z.number().nullish(),
  ts: z.string().nullish(),
  window: z.number().nullish()
})

/** One per-session peak chip. */
export const contextSessionChipSchema = z.object({
  peak_pct: z.number().nullish(),
  session_id: z.string().nullish(),
  ts: z.string().nullish()
})

/** Aggregate summary block. */
export const contextEconomicsSummarySchema = z.object({
  compaction_count: z.number().nullish(),
  overflow_count: z.number().nullish(),
  overflow_sessions: z.number().nullish(),
  peak_pct: z.number().nullish(),
  proactive_count: z.number().nullish(),
  total_reclaimed: z.number().nullish(),
  utilization_points: z.number().nullish()
})

/** GET /api/context-economics */
export const contextEconomicsResponseSchema = z.object({
  _source: z.string().nullish(),
  compactions: z.array(z.unknown()).nullish(),
  overflow_sessions: z.array(z.unknown()).nullish(),
  session_chips: z.array(contextSessionChipSchema),
  summary: contextEconomicsSummarySchema.nullish(),
  utilization: z.array(contextUtilizationPointSchema)
})

export type ContextUtilizationPoint = z.infer<typeof contextUtilizationPointSchema>
export type ContextSessionChip = z.infer<typeof contextSessionChipSchema>
export type ContextEconomicsSummary = z.infer<typeof contextEconomicsSummarySchema>
export type ContextEconomicsResponse = z.infer<typeof contextEconomicsResponseSchema>
