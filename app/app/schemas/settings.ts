import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * Settings page data sources (routes/meta.py + routes/selfconfig.py):
 *   GET /api/install-age     → {exists, ctime, mtime}
 *   GET /api/version-impact  → {_source, current_version, version_detected,
 *                               version_history, transitions}
 *   GET /api/selfconfig      → {files, storage_path}
 *   GET /api/gw/config       → {configured, url, hasToken}
 * (GET /api/version lives in schemas/version.ts.)
 */

export const installAgeResponseSchema = z.object({
  exists: z.boolean().nullish(),
  ctime: z.number().nullish(),
  mtime: z.number().nullish()
})

export const versionHistoryEntrySchema = z.object({
  detected_at: z.string().nullish(),
  version: z.string().nullish()
})

export const versionImpactTransitionSchema = z.object({
  from_version: z.string().nullish(),
  to_version: z.string().nullish(),
  upgraded_at: z.string().nullish(),
  before: looseRecordSchema.nullish(),
  after: looseRecordSchema.nullish(),
  diff: looseRecordSchema.nullish()
})

export const versionImpactResponseSchema = z.object({
  _source: z.string().nullish(),
  current_version: z.string().nullish(),
  version_detected: z.boolean().nullish(),
  version_history: z.array(versionHistoryEntrySchema).nullish(),
  transitions: z.array(versionImpactTransitionSchema).nullish()
})

export const selfconfigFileSchema = z.object({
  name: z.string().nullish(),
  tracked: z.boolean().nullish(),
  exists: z.boolean().nullish(),
  current_hash: z.string().nullish(),
  last_modified_ts: z.number().nullish(),
  revision_count: z.number().nullish(),
  last_edit_delta_chars: z.number().nullish(),
  size: z.number().nullish(),
  is_values_file: z.boolean().nullish()
})

export const selfconfigResponseSchema = z.object({
  files: z.array(selfconfigFileSchema),
  storage_path: z.string().nullish()
})

export const gatewayConfigSchema = z.object({
  configured: z.boolean().nullish(),
  url: z.string().nullish(),
  hasToken: z.boolean().nullish()
})

export type InstallAgeResponse = z.infer<typeof installAgeResponseSchema>
export type VersionHistoryEntry = z.infer<typeof versionHistoryEntrySchema>
export type VersionImpactTransition = z.infer<typeof versionImpactTransitionSchema>
export type VersionImpactResponse = z.infer<typeof versionImpactResponseSchema>
export type SelfconfigFile = z.infer<typeof selfconfigFileSchema>
export type SelfconfigResponse = z.infer<typeof selfconfigResponseSchema>
export type GatewayConfig = z.infer<typeof gatewayConfigSchema>
