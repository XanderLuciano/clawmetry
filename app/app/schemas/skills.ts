import { z } from 'zod'

/**
 * GET /api/skills — installed skill index + header-token summary.
 */

export const skillSchema = z.object({
  body_fetch_count_7d: z.number().nullish(),
  description: z.string().nullish(),
  has_body: z.boolean().nullish(),
  has_linked_files: z.boolean().nullish(),
  header_tokens: z.number().nullish(),
  last_used_ts: z.number().nullish(),
  linked_file_read_count_7d: z.number().nullish(),
  name: z.string().nullish(),
  status: z.string().nullish()
})

export const skillsSummarySchema = z.object({
  dead_count: z.number().nullish(),
  stuck_count: z.number().nullish(),
  total_header_tokens: z.number().nullish(),
  total_installed: z.number().nullish(),
  wasted_header_tokens: z.number().nullish()
})

export const skillsResponseSchema = z.object({
  skills: z.array(skillSchema),
  summary: skillsSummarySchema.nullish()
})

export type Skill = z.infer<typeof skillSchema>
export type SkillsResponse = z.infer<typeof skillsResponseSchema>
