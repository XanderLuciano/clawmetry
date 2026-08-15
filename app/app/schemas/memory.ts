import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * Memory — GET /api/memory-files, /api/memory, /api/memory-analytics,
 * /api/memory-access, /api/memory-rag and /api/file. Shapes verified against
 * the refactored local-only backend (http://localhost:8903).
 */

// ── File index (/api/memory-files, /api/memory) ─────────────────────────────
export const memoryFileSchema = z.object({
  path: z.string().nullish(),
  size: z.number().nullish()
})

export const memoryResponseSchema = z.object({
  _source: z.string().nullish(),
  files: z.array(memoryFileSchema)
})

// ── /api/memory-analytics ───────────────────────────────────────────────────
export const memoryAnalyticsFileSchema = z.object({
  path: z.string().nullish(),
  sizeBytes: z.number().nullish(),
  sizeKB: z.number().nullish(),
  estTokens: z.number().nullish(),
  status: z.string().nullish()
})

export const memoryRecommendationSchema = z.object({
  file: z.string().nullish(),
  severity: z.string().nullish(),
  message: z.string().nullish()
})

export const memoryDailyGrowthSchema = z.object({
  date: z.string().nullish(),
  bytes: z.number().nullish()
})

export const memoryContextBudgetSchema = z.object({
  limit: z.number().nullish(),
  memoryTokens: z.number().nullish(),
  percentUsed: z.number().nullish(),
  status: z.string().nullish()
})

export const memoryAnalyticsResponseSchema = z.object({
  _source: z.string().nullish(),
  totalBytes: z.number().nullish(),
  totalKB: z.number().nullish(),
  estTokens: z.number().nullish(),
  fileCount: z.number().nullish(),
  rootFileCount: z.number().nullish(),
  dailyFileCount: z.number().nullish(),
  files: z.array(memoryAnalyticsFileSchema),
  topFiles: z.array(memoryAnalyticsFileSchema),
  dailyGrowth: z.array(memoryDailyGrowthSchema),
  contextBudgets: z.record(z.string(), memoryContextBudgetSchema).nullish(),
  recommendations: z.array(memoryRecommendationSchema),
  hasBloat: z.boolean().nullish(),
  hasWarnings: z.boolean().nullish(),
  thresholds: z
    .object({
      warnKB: z.number().nullish(),
      critKB: z.number().nullish()
    })
    .nullish()
})

// ── /api/memory-access ──────────────────────────────────────────────────────
export const memoryAccessSchema = z.object({
  op: z.string().nullish(),
  target: z.string().nullish(),
  session_id: z.string().nullish(),
  ts: z.string().nullish(),
  tool_use_id: z.string().nullish()
})

export const memoryAccessResponseSchema = z.object({
  available: z.boolean().nullish(),
  accesses: z.array(memoryAccessSchema),
  total: z.number().nullish()
})

// ── /api/memory-rag ─────────────────────────────────────────────────────────
export const memoryRagFileSchema = z.object({
  path: z.string().nullish(),
  size: z.number().nullish(),
  mtime: z.number().nullish(),
  chunkCount: z.number().nullish()
})

export const memoryRagStatsSchema = z.object({
  fileCount: z.number().nullish(),
  totalBytes: z.number().nullish(),
  lastIndexed: z.number().nullish(),
  chunkCount: z.number().nullish()
})

export const memoryRagResponseSchema = z.object({
  available: z.boolean().nullish(),
  stats: memoryRagStatsSchema.partial().nullish(),
  files: z.array(memoryRagFileSchema),
  error: z.string().nullish()
})

// ── /api/file (view + write) ────────────────────────────────────────────────
export const memoryFileContentSchema = z.object({
  path: z.string().nullish(),
  content: z.string().nullish(),
  size: z.number().nullish(),
  mtime: z.number().nullish(),
  _source: z.string().nullish()
})

export const memoryFileWriteResponseSchema = z.object({
  ok: z.boolean().nullish(),
  path: z.string().nullish(),
  size: z.number().nullish(),
  error: z.string().nullish()
})

export type MemoryFile = z.infer<typeof memoryFileSchema>
export type MemoryResponse = z.infer<typeof memoryResponseSchema>
export type MemoryAnalyticsResponse = z.infer<typeof memoryAnalyticsResponseSchema>
export type MemoryAnalyticsFile = z.infer<typeof memoryAnalyticsFileSchema>
export type MemoryRecommendation = z.infer<typeof memoryRecommendationSchema>
export type MemoryAccess = z.infer<typeof memoryAccessSchema>
export type MemoryAccessResponse = z.infer<typeof memoryAccessResponseSchema>
export type MemoryRagResponse = z.infer<typeof memoryRagResponseSchema>
export type MemoryFileContent = z.infer<typeof memoryFileContentSchema>
