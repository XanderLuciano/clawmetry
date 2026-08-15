import { z } from 'zod'

/**
 * Session + transcript schemas (the HISTORY "Session replay" pages).
 *
 * Endpoints: `/api/sessions`, `/api/transcripts`, `/api/transcript/<id>`,
 * `/api/transcript-events/<id>`. Shapes verified against the refactored
 * backend at :8903. `raw` payloads and event blobs stay `z.unknown()` because
 * their nesting varies by runtime; they are not needed for the chat viewer.
 */

// ── GET /api/sessions ──────────────────────────────────────────────────────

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

// ── GET /api/transcripts ───────────────────────────────────────────────────

export const transcriptIndexSchema = z.object({
  id: z.string().nullish(),
  name: z.string().nullish(),
  title: z.string().nullish(),
  messages: z.number().nullish(),
  modified: z.number().nullish(),
  size: z.number().nullish()
})

export const transcriptsResponseSchema = z.object({
  _source: z.string().nullish(),
  transcripts: z.array(transcriptIndexSchema)
})

export type TranscriptIndex = z.infer<typeof transcriptIndexSchema>
export type TranscriptsResponse = z.infer<typeof transcriptsResponseSchema>

// ── GET /api/transcript/<id> ───────────────────────────────────────────────

export const transcriptMessageSchema = z.object({
  role: z.string().nullish(),
  content: z.string().nullish(),
  timestamp: z.number().nullish(),
  params: z.unknown().nullish(),
  raw: z.unknown().nullish()
})

export const transcriptResponseSchema = z.object({
  _source: z.string().nullish(),
  name: z.string().nullish(),
  model: z.string().nullish(),
  duration: z.string().nullish(),
  messageCount: z.number().nullish(),
  totalTokens: z.number().nullish(),
  messages: z.array(transcriptMessageSchema).nullish()
})

export type TranscriptMessage = z.infer<typeof transcriptMessageSchema>
export type TranscriptResponse = z.infer<typeof transcriptResponseSchema>

// ── GET /api/transcript-events/<id> ────────────────────────────────────────

export const transcriptEventsResponseSchema = z.object({
  _source: z.string().nullish(),
  events: z.array(z.unknown()).nullish(),
  messageCount: z.number().nullish(),
  totalEvents: z.number().nullish()
})

export type TranscriptEventsResponse = z.infer<typeof transcriptEventsResponseSchema>
