import { z } from 'zod'

/**
 * GET /api/version — installed vs latest release. `latest` and
 * `update_available` may be absent when the update check can't reach the
 * registry (local-only installs).
 */
export const versionResponseSchema = z.object({
  current: z.string(),
  latest: z.string().nullish(),
  update_available: z.boolean().nullish()
})

export type VersionResponse = z.infer<typeof versionResponseSchema>
