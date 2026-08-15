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

/**
 * GET /api/skills/<name> — single-skill detail. Same fields as the list entry
 * plus an absolute `skill_dir` path and a flattened `files` tree.
 */
export const skillFileNodeSchema = z.object({
  depth: z.number().nullish(),
  path: z.string().nullish(),
  size: z.number().nullish()
})

export const skillDetailSchema = skillSchema.extend({
  skill_dir: z.string().nullish(),
  files: z.array(skillFileNodeSchema).nullish()
})

/** GET /api/skills/<name>/file?path=… — raw file body within a skill dir. */
export const skillFileContentSchema = z.object({
  path: z.string().nullish(),
  content: z.string().nullish(),
  language: z.string().nullish(),
  size: z.number().nullish()
})

/** GET /api/skills/fidelity — dead/stuck/orphan classifier. */
export const fidelitySkillSchema = z.object({
  name: z.string().nullish(),
  installed: z.boolean().nullish(),
  body_fetches: z.number().nullish(),
  linked_file_fetches: z.number().nullish(),
  sessions_seen: z.number().nullish(),
  status: z.string().nullish(),
  token_roi: z.number().nullish()
})

export const skillsFidelityResponseSchema = z.object({
  skills: z.array(fidelitySkillSchema),
  dead_count: z.number().nullish(),
  stuck_count: z.number().nullish(),
  active_count: z.number().nullish(),
  orphan_count: z.number().nullish(),
  total_installed: z.number().nullish(),
  note: z.string().nullish()
})

export type SkillFileNode = z.infer<typeof skillFileNodeSchema>
export type SkillDetail = z.infer<typeof skillDetailSchema>
export type SkillFileContent = z.infer<typeof skillFileContentSchema>
export type FidelitySkill = z.infer<typeof fidelitySkillSchema>
export type SkillsFidelityResponse = z.infer<typeof skillsFidelityResponseSchema>
