import { z } from 'zod'

/**
 * Local human-in-the-loop (HITL) pause/approve surface (routes/hitl.py).
 * Pause state lives in `~/.clawscope/hitl/pause_<session_id>` flag files; the
 * proxy reads them on every LLM call. Decisions mirror into the approvals
 * DuckDB table. All mutations return either an `{ok/decided/flagged}` success
 * payload or `{error}` (400/404) — both are covered by the response schemas.
 */

/** GET /api/hitl/pending — sessions currently paused for review. */
export const hitlPendingSessionSchema = z.object({
  session_id: z.string().nullish(),
  reason: z.string().nullish(),
  operator: z.string().nullish(),
  flagged_at: z.number().nullish(),
  status: z.string().nullish()
})

export const hitlPendingResponseSchema = z.object({
  sessions: z.array(hitlPendingSessionSchema),
  count: z.number().nullish()
})

/** GET /api/hitl/status/<session_id> — pause state for one session. */
export const hitlStatusResponseSchema = z.object({
  paused: z.boolean().nullish(),
  session_id: z.string().nullish(),
  reason: z.string().nullish(),
  operator: z.string().nullish(),
  flagged_at: z.number().nullish(),
  status: z.string().nullish()
})

/** POST /api/hitl/flag — flag a session for human review. */
export const hitlFlagRequestSchema = z.object({
  session_id: z.string().min(1),
  reason: z.string().optional(),
  operator: z.string().optional()
})

export const hitlFlagResponseSchema = z.object({
  flagged: z.boolean().nullish(),
  session_id: z.string().nullish(),
  operator: z.string().nullish(),
  error: z.string().nullish()
})

/** POST /api/hitl/decide — approve or reject a flagged session. */
export const hitlDecideRequestSchema = z.object({
  session_id: z.string().min(1),
  decision: z.enum(['approve', 'reject']),
  reason: z.string().optional(),
  operator: z.string().optional()
})

export const hitlDecideResponseSchema = z.object({
  decided: z.boolean().nullish(),
  session_id: z.string().nullish(),
  decision: z.string().nullish(),
  operator: z.string().nullish(),
  error: z.string().nullish()
})

/** GET /api/approvals — pending approvals queue (compact, mobile-friendly). */
export const approvalQueueItemSchema = z.object({
  id: z.string().nullish(),
  action_token: z.string().nullish(),
  action: z.string().nullish(),
  status: z.string().nullish(),
  created_at: z.string().nullish(),
  requestor_session_id: z.string().nullish(),
  args_preview: z.string().nullish()
})

export const approvalsQueueResponseSchema = z.object({
  _source: z.string().nullish(),
  approvals: z.array(approvalQueueItemSchema),
  count: z.number().nullish()
})

export type HitlPendingSession = z.infer<typeof hitlPendingSessionSchema>
export type HitlPendingResponse = z.infer<typeof hitlPendingResponseSchema>
export type HitlStatusResponse = z.infer<typeof hitlStatusResponseSchema>
export type HitlFlagRequest = z.infer<typeof hitlFlagRequestSchema>
export type HitlFlagResponse = z.infer<typeof hitlFlagResponseSchema>
export type HitlDecideRequest = z.infer<typeof hitlDecideRequestSchema>
export type HitlDecideResponse = z.infer<typeof hitlDecideResponseSchema>
export type ApprovalQueueItem = z.infer<typeof approvalQueueItemSchema>
export type ApprovalsQueueResponse = z.infer<typeof approvalsQueueResponseSchema>
