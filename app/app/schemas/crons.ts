import { z } from 'zod'

/**
 * GET /api/crons — scheduled jobs with their last/next run state.
 */

export const cronScheduleSchema = z.object({
  kind: z.string().nullish(),
  at: z.string().nullish(),
  expr: z.string().nullish(),
  tz: z.string().nullish()
})

export const cronStateSchema = z.object({
  consecutiveFailures: z.number().nullish(),
  detachedAt: z.number().nullish(),
  lastDurationMs: z.number().nullish(),
  lastError: z.string().nullish(),
  lastExitCode: z.number().nullish(),
  lastRunAtMs: z.number().nullish(),
  lastStatus: z.string().nullish(),
  nextRunAtMs: z.number().nullish(),
  targetSessionId: z.string().nullish(),
  watchedCommand: z.string().nullish()
})

export const cronJobSchema = z.object({
  cost_session_count: z.number().nullish(),
  cost_session_ids: z.array(z.string()).nullish(),
  cost_usd: z.number().nullish(),
  createdAtMs: z.number().nullish(),
  enabled: z.boolean().nullish(),
  id: z.string().nullish(),
  model: z.string().nullish(),
  name: z.string().nullish(),
  schedule: cronScheduleSchema.nullish(),
  state: cronStateSchema.nullish(),
  task: z.string().nullish()
})

export const cronsResponseSchema = z.object({
  _source: z.string().nullish(),
  jobs: z.array(cronJobSchema)
})

export type CronJob = z.infer<typeof cronJobSchema>
export type CronsResponse = z.infer<typeof cronsResponseSchema>
