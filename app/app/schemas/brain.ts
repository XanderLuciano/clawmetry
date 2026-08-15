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

/**
 * `/api/brain-stream` (SSE) `message` frame. The `event: connected` /
 * `event: done` named frames don't reach `onmessage`; the frames that do are
 * activity events with the fields below (plus an optional `taskType`).
 */
export const brainStreamFrameSchema = z.object({
  time: z.string().nullish(),
  source: z.string().nullish(),
  sourceLabel: z.string().nullish(),
  type: z.string().nullish(),
  detail: z.string().nullish(),
  color: z.string().nullish(),
  taskType: z.string().nullish()
})

export type BrainStreamFrame = z.infer<typeof brainStreamFrameSchema>

/**
 * GET /api/brain/why/<session_id>/<event_id> — LLM-narrated "why did this turn
 * happen". On success the body carries `narration`; on a not-found / local
 * store miss the endpoint returns `{ error, event_id }`. `useApi().get` throws
 * on non-2xx (404/503), but the union below keeps a typed error branch for
 * callers that parse a raw payload directly.
 */
export const brainWhySuccessSchema = z.object({
  session_id: z.string(),
  event_id: z.string(),
  narration: z.string(),
  anomaly: z.boolean().nullish(),
  model: z.string().nullish(),
  _source: z.string().nullish()
})

export const brainWhyErrorSchema = z.object({
  error: z.string(),
  event_id: z.string().nullish()
})

export const brainWhyResponseSchema = z.union([
  brainWhySuccessSchema,
  brainWhyErrorSchema
])

export type BrainWhyResponse = z.infer<typeof brainWhyResponseSchema>

/**
 * GET /api/llm-call-timeline/<event_id> — per-call lifecycle timeline. The
 * `first_output_token` phase is synthesised and carries `ts: null` +
 * `estimated: true`; other phases carry `model`/`tokens` where known.
 */
export const llmCallPhaseSchema = z.object({
  model: z.string().nullish(),
  ms: z.number().nullish(),
  phase: z.string().nullish(),
  ts: z.string().nullish(),
  tokens: z.number().nullish(),
  estimated: z.boolean().nullish()
})

export const llmCallTimelineResponseSchema = z.object({
  event_id: z.string().nullish(),
  model: z.string().nullish(),
  phase_count: z.number().nullish(),
  phases: z.array(llmCallPhaseSchema),
  reasoning: z.boolean().nullish(),
  session_id: z.string().nullish(),
  total_ms: z.number().nullish()
})

export type LlmCallTimelineResponse = z.infer<typeof llmCallTimelineResponseSchema>
