import { z } from 'zod'
import { sourceTagSchema } from './common'

/**
 * Flow feature schemas.
 *
 * `/api/flow` and `/api/flow-events` share the same JSON envelope
 * (`{ ok, type, streaming, events, _source }`) when fetched without an
 * `Accept: text/event-stream` header — which is exactly how `useApi().get`
 * fetches them. `/api/flow/runs` and `/api/flow/lanes` have their own shapes.
 */

export const flowEventSchema = z.object({
  _source: sourceTagSchema,
  channel: z.string().nullish(),
  session_id: z.string().nullish(),
  ts: z.string().nullish(),
  type: z.string().nullish()
})

export const flowResponseSchema = z.object({
  _source: sourceTagSchema,
  ok: z.boolean().nullish(),
  streaming: z.boolean().nullish(),
  type: z.string().nullish(),
  events: z.array(flowEventSchema)
})

export const flowRunSchema = z.object({
  agent_id: z.string().nullish(),
  channel: z.string().nullish(),
  channels_touched: z.number().nullish(),
  duration_seconds: z.number().nullish(),
  event_count: z.number().nullish(),
  models: z.array(z.string()),
  models_invoked: z.number().nullish(),
  session_id: z.string().nullish(),
  started_at: z.string().nullish(),
  status: z.string().nullish(),
  token_count: z.number().nullish(),
  tools_called: z.number().nullish(),
  total_cost: z.number().nullish(),
  updated_at: z.string().nullish()
})

export const flowRunsResponseSchema = z.object({
  _source: sourceTagSchema,
  capped_at_24h: z.boolean().nullish(),
  count: z.number().nullish(),
  runs: z.array(flowRunSchema)
})

export const flowLaneSchema = z.object({
  channel: z.string().nullish(),
  event_count: z.number().nullish(),
  session_id: z.string().nullish(),
  session_short: z.string().nullish(),
  started_at: z.string().nullish(),
  status: z.string().nullish(),
  updated_at: z.string().nullish()
})

export const flowLanesResponseSchema = z.object({
  _source: sourceTagSchema,
  lanes: z.array(flowLaneSchema)
})

/**
 * `/api/logs-stream` (SSE) frame. Each `message` frame carries a single
 * JSON-encoded log record under `line`; the page parses `line` itself.
 */
export const logStreamFrameSchema = z.object({
  line: z.string()
})

export type FlowEvent = z.infer<typeof flowEventSchema>
export type FlowResponse = z.infer<typeof flowResponseSchema>
export type FlowRun = z.infer<typeof flowRunSchema>
export type FlowRunsResponse = z.infer<typeof flowRunsResponseSchema>
export type FlowLane = z.infer<typeof flowLaneSchema>
export type FlowLanesResponse = z.infer<typeof flowLanesResponseSchema>
export type LogStreamFrame = z.infer<typeof logStreamFrameSchema>
