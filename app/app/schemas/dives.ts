import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * Dives — natural-language → SQL → chart over the local DuckDB store.
 *
 * Endpoints (routes/dives.py):
 *   GET    /api/dives            → { dives: [{slug,name,question,saved_at,chart_type}] }
 *   GET    /api/dives/history    → { history: [{ts,question,sql,chart_spec}] }
 *   POST   /api/dives/query      → {question, history?} → {sql,chart_spec,rows,ms,error?}
 *   POST   /api/dives/save       → {question,sql,chart_spec?,name?} → {slug}
 *   GET    /api/dives/<slug>     → dive record + live `rows`
 *   DELETE /api/dives/<slug>     → {deleted}
 */

export const diveChartSpecSchema = z.object({
  chart_type: z.string().nullish(),
  x: z.string().nullish(),
  y: z.string().nullish(),
  title: z.string().nullish(),
  description: z.string().nullish()
})

export const diveHistoryEntrySchema = z.object({
  ts: z.string().nullish(),
  question: z.string().nullish(),
  sql: z.string().nullish(),
  chart_spec: diveChartSpecSchema.nullish()
})

export const diveListItemSchema = z.object({
  slug: z.string().nullish(),
  name: z.string().nullish(),
  question: z.string().nullish(),
  saved_at: z.string().nullish(),
  chart_type: z.string().nullish()
})

export const divesListResponseSchema = z.object({
  dives: z.array(diveListItemSchema)
})

export const divesHistoryResponseSchema = z.object({
  history: z.array(diveHistoryEntrySchema)
})

/** POST /api/dives/query request — Zod-validated before it hits the wire. */
export const diveQueryRequestSchema = z.object({
  question: z.string().min(1).max(1000),
  history: z.array(diveHistoryEntrySchema).optional()
})

/**
 * POST /api/dives/query response. A cold-store fallback returns a bare
 * `{ error }` with HTTP 200, so every field is nullish and the page branches
 * on the presence of `error` vs `sql`.
 */
export const diveQueryResponseSchema = z.object({
  sql: z.string().nullish(),
  chart_spec: diveChartSpecSchema.nullish(),
  rows: z.array(looseRecordSchema).nullish(),
  ms: z.number().nullish(),
  error: z.string().nullish()
})

export const diveSaveRequestSchema = z.object({
  question: z.string().min(1),
  sql: z.string().min(1),
  chart_spec: diveChartSpecSchema.optional(),
  name: z.string().optional()
})

export const diveSaveResponseSchema = z.object({
  slug: z.string().nullish()
})

export const diveRecordSchema = z.object({
  slug: z.string().nullish(),
  name: z.string().nullish(),
  question: z.string().nullish(),
  sql: z.string().nullish(),
  chart_spec: diveChartSpecSchema.nullish(),
  saved_at: z.string().nullish()
})

export const diveDetailResponseSchema = diveRecordSchema.extend({
  rows: z.array(looseRecordSchema).nullish(),
  run_error: z.string().nullish()
})

export const diveDeleteResponseSchema = z.object({
  deleted: z.string().nullish()
})

export type DiveChartSpec = z.infer<typeof diveChartSpecSchema>
export type DiveHistoryEntry = z.infer<typeof diveHistoryEntrySchema>
export type DiveListItem = z.infer<typeof diveListItemSchema>
export type DivesListResponse = z.infer<typeof divesListResponseSchema>
export type DivesHistoryResponse = z.infer<typeof divesHistoryResponseSchema>
export type DiveQueryRequest = z.infer<typeof diveQueryRequestSchema>
export type DiveQueryResponse = z.infer<typeof diveQueryResponseSchema>
export type DiveSaveRequest = z.infer<typeof diveSaveRequestSchema>
export type DiveSaveResponse = z.infer<typeof diveSaveResponseSchema>
export type DiveRecord = z.infer<typeof diveRecordSchema>
export type DiveDetailResponse = z.infer<typeof diveDetailResponseSchema>
export type DiveDeleteResponse = z.infer<typeof diveDeleteResponseSchema>
