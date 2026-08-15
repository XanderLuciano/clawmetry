import { z } from 'zod'

/**
 * Turn-anatomy feature schemas.
 *
 * Endpoints covered:
 *   GET /api/turn-anatomy?session_id=<id> -> turnAnatomyResponseSchema
 *   GET /api/turn-anatomy/stalled         -> stalledTurnsResponseSchema
 *
 * A "turn" is one user-prompt → model → reply cycle reconstructed from spans.
 * Span leaves vary by `kind` (prompt spans lack `model`/`tokens`/`cost`), so
 * every scalar is `.nullish()` and types derive solely via `z.infer`.
 */

/** A span inside a single reconstructed turn. */
export const turnSpanSchema = z.object({
  cost: z.number().nullish(),
  duration_ms: z.number().nullish(),
  ended_ms: z.number().nullish(),
  kind: z.string().nullish(),
  label: z.string().nullish(),
  model: z.string().nullish(),
  started_ms: z.number().nullish(),
  status: z.string().nullish(),
  tokens: z.number().nullish()
})

/** A single reconstructed turn. */
export const turnSchema = z.object({
  duration_ms: z.number().nullish(),
  ended_ms: z.number().nullish(),
  prompt: z.string().nullish(),
  span_count: z.number().nullish(),
  spans: z.array(turnSpanSchema),
  started_ms: z.number().nullish(),
  status: z.string().nullish(),
  tool_count: z.number().nullish(),
  total_cost: z.number().nullish(),
  total_tokens: z.number().nullish(),
  turn: z.number().nullish()
})

/** GET /api/turn-anatomy?session_id=<id> */
export const turnAnatomyResponseSchema = z.object({
  _source: z.string().nullish(),
  available: z.boolean().nullish(),
  session_id: z.string().nullish(),
  turn_count: z.number().nullish(),
  turns: z.array(turnSchema)
})

/** A single stalled session record. */
export const stalledTurnSchema = z.object({
  event_count: z.number().nullish(),
  idle_min: z.number().nullish(),
  idle_ms: z.number().nullish(),
  last_event_ms: z.number().nullish(),
  last_kind: z.string().nullish(),
  pending_tool: z.boolean().nullish(),
  session_id: z.string().nullish()
})

/** GET /api/turn-anatomy/stalled */
export const stalledTurnsResponseSchema = z.object({
  _source: z.string().nullish(),
  available: z.boolean().nullish(),
  stalled: z.array(stalledTurnSchema),
  threshold_min: z.number().nullish()
})

export type TurnSpan = z.infer<typeof turnSpanSchema>
export type Turn = z.infer<typeof turnSchema>
export type TurnAnatomyResponse = z.infer<typeof turnAnatomyResponseSchema>
export type StalledTurn = z.infer<typeof stalledTurnSchema>
export type StalledTurnsResponse = z.infer<typeof stalledTurnsResponseSchema>
