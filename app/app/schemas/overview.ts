import { z } from 'zod'

/**
 * GET /api/overview — the landing "live trace" payload. The payload is wide
 * and several leaves are nullable depending on daemon state, so structural
 * fields are required while leaf scalars are `.nullish()`.
 */

export const overviewInfraSchema = z.object({
  machine: z.string().nullish(),
  network: z.string().nullish(),
  runtime: z.string().nullish(),
  storage: z.string().nullish(),
  userName: z.string().nullish()
})

export const overviewAutonomySchema = z.object({
  autonomy_ratio: z.number().nullish(),
  median_gap_seconds: z.number().nullish(),
  sample_size_7d: z.number().nullish(),
  trend_pct: z.number().nullish()
})

export const overviewHeartbeatSchema = z.object({
  expected_cadence_seconds: z.number().nullish(),
  gap_seconds: z.number().nullish(),
  last_heartbeat_ts: z.number().nullish(),
  ok_ratio: z.number().nullish(),
  sample_size: z.number().nullish(),
  status: z.string().nullish()
})

export const overviewClientHealthSchema = z.object({
  last_seen_ts: z.number().nullish(),
  using_oauth: z.boolean().nullish()
})

export const overviewResponseSchema = z.object({
  _source: z.string().nullish(),
  activeSessions: z.number().nullish(),
  autonomy: overviewAutonomySchema.nullish(),
  client_health: overviewClientHealthSchema.nullish(),
  contextWindow: z.number().nullish(),
  cronCount: z.number().nullish(),
  cronDisabled: z.number().nullish(),
  cronEnabled: z.number().nullish(),
  currentContextTokens: z.number().nullish(),
  heartbeat: overviewHeartbeatSchema.nullish(),
  infra: overviewInfraSchema.nullish(),
  mainSessionUpdated: z.string().nullish(),
  mainTokens: z.number().nullish(),
  memoryCount: z.number().nullish(),
  memorySize: z.number().nullish(),
  model: z.string().nullish(),
  provider: z.string().nullish(),
  sessionCount: z.number().nullish(),
  sessions: z.number().nullish(),
  skillHeaderTokens: z.number().nullish(),
  system: z.array(z.tuple([z.string(), z.string(), z.string()])).nullish()
})

export type OverviewResponse = z.infer<typeof overviewResponseSchema>
