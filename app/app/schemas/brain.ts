import { z } from 'zod'

/**
 * GET /api/brain-history — flattened session turn/event timeline.
 */

export const brainRiskSchema = z.object({
  risk_explanation: z.string().nullish(),
  risk_level: z.string().nullish()
})

export const brainEventSchema = z.object({
  agentId: z.string().nullish(),
  cost: z.number().nullish(),
  detail: z.string().nullish(),
  eventId: z.string().nullish(),
  model: z.string().nullish(),
  risk: brainRiskSchema.nullish(),
  sessionId: z.string().nullish(),
  src: z.string().nullish(),
  time: z.string().nullish(),
  tokens: z.number().nullish(),
  type: z.string().nullish()
})

export const brainHistoryResponseSchema = z.object({
  _shape: z.string().nullish(),
  _source: z.string().nullish(),
  capped_at_24h: z.boolean().nullish(),
  count: z.number().nullish(),
  events: z.array(brainEventSchema)
})

export type BrainEvent = z.infer<typeof brainEventSchema>
export type BrainHistoryResponse = z.infer<typeof brainHistoryResponseSchema>
