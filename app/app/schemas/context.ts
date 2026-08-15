import { z } from 'zod'
import { sourceTagSchema } from './common'

/**
 * Context feature schemas — `/api/context-anatomy` (token bucket breakdown)
 * and `/api/model-attribution` (per-model turn/session split + switch log).
 */

export const contextBucketSchema = z.object({
  category: z.string().nullish(),
  color: z.string().nullish(),
  label: z.string().nullish(),
  tokens: z.number().nullish()
})

export const contextAnatomyResponseSchema = z.object({
  buckets: z.array(contextBucketSchema),
  context_limit: z.number().nullish(),
  pct_used: z.number().nullish(),
  total_estimated: z.number().nullish()
})

export const modelAttributionModelSchema = z.object({
  model: z.string().nullish(),
  provider: z.string().nullish(),
  sessions: z.number().nullish(),
  share_pct: z.number().nullish(),
  turns: z.number().nullish()
})

export const modelAttributionSwitchSchema = z.object({
  from_model: z.string().nullish(),
  session: z.string().nullish(),
  to_model: z.string().nullish()
})

export const modelAttributionResponseSchema = z.object({
  _source: sourceTagSchema,
  model_count: z.number().nullish(),
  models: z.array(modelAttributionModelSchema),
  primary_model: z.string().nullish(),
  switch_count: z.number().nullish(),
  switches: z.array(modelAttributionSwitchSchema)
})

export type ContextBucket = z.infer<typeof contextBucketSchema>
export type ContextAnatomyResponse = z.infer<typeof contextAnatomyResponseSchema>
export type ModelAttributionModel = z.infer<typeof modelAttributionModelSchema>
export type ModelAttributionSwitch = z.infer<typeof modelAttributionSwitchSchema>
export type ModelAttributionResponse = z.infer<typeof modelAttributionResponseSchema>
