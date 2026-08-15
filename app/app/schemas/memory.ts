import { z } from 'zod'

/**
 * GET /api/memory — persistent memory file index (path + byte size).
 */

export const memoryFileSchema = z.object({
  path: z.string().nullish(),
  size: z.number().nullish()
})

export const memoryResponseSchema = z.object({
  _source: z.string().nullish(),
  files: z.array(memoryFileSchema)
})

export type MemoryFile = z.infer<typeof memoryFileSchema>
export type MemoryResponse = z.infer<typeof memoryResponseSchema>
