import { z } from 'zod'

/**
 * GET /api/sessions — session index. One record per session/agent.
 */

export const sessionSchema = z.object({
  _source: z.string().nullish(),
  agent_id: z.string().nullish(),
  agent_type: z.string().nullish(),
  channel: z.string().nullish(),
  chat_type: z.string().nullish(),
  ended_at: z.string().nullish(),
  message_count: z.number().nullish(),
  model: z.string().nullish(),
  runtime: z.string().nullish(),
  session_id: z.string().nullish(),
  session_type: z.string().nullish(),
  started_at: z.string().nullish(),
  status: z.string().nullish(),
  subject: z.string().nullish(),
  thinking_level: z.string().nullish(),
  title: z.string().nullish(),
  total_cost: z.number().nullish(),
  total_tokens: z.number().nullish(),
  unauthorized_call_count: z.number().nullish(),
  updated_at: z.string().nullish()
})

export const sessionsResponseSchema = z.object({
  _source: z.string().nullish(),
  capped_at_24h: z.boolean().nullish(),
  sessions: z.array(sessionSchema)
})

export type Session = z.infer<typeof sessionSchema>
export type SessionsResponse = z.infer<typeof sessionsResponseSchema>
