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

/** Extra comms flags the backend attaches to the overview payload. */
export const overviewCommsSchema = z.object({
  show_gateway_tap_banner: z.boolean().nullish(),
  show_pro_cta: z.boolean().nullish()
})

export const overviewResponseSchema = z.object({
  _comms: overviewCommsSchema.nullish(),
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

/**
 * GET /api/timeline — per-day activity timeline (last ~7 days). `hours` is a
 * sparse hour-key → event-count map (keys are 24h clock strings).
 */
export const overviewTimelineDaySchema = z.object({
  date: z.string().nullish(),
  events: z.number().nullish(),
  hasMemory: z.boolean().nullish(),
  hours: z.record(z.string(), z.number()).nullish(),
  label: z.string().nullish()
})

export const overviewTimelineResponseSchema = z.object({
  _source: z.string().nullish(),
  days: z.array(overviewTimelineDaySchema),
  today: z.string().nullish()
})

export type OverviewTimelineDay = z.infer<typeof overviewTimelineDaySchema>
export type OverviewTimelineResponse = z.infer<typeof overviewTimelineResponseSchema>

/**
 * GET /api/activity-today — today's activity counters. The backend returns an
 * empty object (never an error) when no counters are available, so every leaf
 * is `.nullish()` and the whole object stays tolerant.
 */
export const overviewActivityTodaySchema = z.object({
  tool_calls_today: z.number().nullish(),
  exec_calls_today: z.number().nullish(),
  browser_actions_today: z.number().nullish(),
  unique_tools_today: z.number().nullish(),
  messages_today: z.number().nullish()
})

export type OverviewActivityToday = z.infer<typeof overviewActivityTodaySchema>

/**
 * GET /api/activity-heatmap — per-day cost/session/token rollup (~30 days).
 */
export const overviewActivityHeatmapDaySchema = z.object({
  cost: z.number().nullish(),
  date: z.string().nullish(),
  label: z.string().nullish(),
  sessions: z.number().nullish(),
  tokens: z.number().nullish()
})

export const overviewActivityHeatmapResponseSchema = z.object({
  days: z.array(overviewActivityHeatmapDaySchema)
})

export type OverviewActivityHeatmapDay = z.infer<
  typeof overviewActivityHeatmapDaySchema
>
export type OverviewActivityHeatmapResponse = z.infer<
  typeof overviewActivityHeatmapResponseSchema
>
