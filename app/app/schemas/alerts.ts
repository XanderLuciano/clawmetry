import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * Alerts + budget surfaces. `rules` records are still loosely shaped upstream
 * (empty in the live capture), so they're parsed as `Record<string, unknown>`
 * until a feature page pins the shape down.
 */

export const alertItemSchema = z.object({
  ack_at: z.number().nullish(),
  acknowledged: z.number().nullish(),
  channel: z.string().nullish(),
  fired_at: z.number().nullish(),
  id: z.number().nullish(),
  message: z.string().nullish(),
  rule_id: z.string().nullish(),
  type: z.string().nullish()
})

/** GET /api/alerts/active */
export const alertsActiveSchema = z.object({
  alerts: z.array(alertItemSchema)
})

/** GET /api/alerts/history */
export const alertsHistorySchema = z.object({
  alerts: z.array(alertItemSchema)
})

/** GET /api/alerts/rules */
export const alertsRulesSchema = z.object({
  _comms: looseRecordSchema.nullish(),
  _source: z.string().nullish(),
  rules: z.array(looseRecordSchema)
})

/** GET /api/alert-channels */
export const alertChannelsSchema = z.object({
  agent_error_rate_alerts: z.boolean().nullish(),
  cost_spike_alerts: z.boolean().nullish(),
  discord_webhook_url: z.string().nullish(),
  min_severity: z.string().nullish(),
  opsgenie_api_key: z.string().nullish(),
  opsgenie_api_url: z.string().nullish(),
  pagerduty_routing_key: z.string().nullish(),
  security_posture_changes: z.boolean().nullish(),
  slack_webhook_url: z.string().nullish(),
  telegram_bot_token: z.string().nullish(),
  telegram_chat_id: z.string().nullish(),
  webhook_url: z.string().nullish()
})

/** GET /api/alerts/velocity — real-time runaway-loop detection. */
export const alertVelocityThresholdsSchema = z.object({
  consecutiveTools: z.number().nullish(),
  costPerMin: z.number().nullish(),
  tokensIn2Min: z.number().nullish()
})

export const alertVelocitySchema = z.object({
  active: z.boolean().nullish(),
  costPerMin: z.number().nullish(),
  maxConsecutiveTools: z.number().nullish(),
  reasons: z.array(z.string()).nullish(),
  thresholds: alertVelocityThresholdsSchema.nullish(),
  tokensIn2Min: z.number().nullish(),
  triggeringSession: z.string().nullish()
})

/** Shared budget config shape (served by /api/budget/config and /api/budget). */
export const budgetConfigSchema = z.object({
  auto_pause_action: z.string().nullish(),
  auto_pause_enabled: z.boolean().nullish(),
  auto_pause_pro_enabled: z.boolean().nullish(),
  auto_pause_threshold_pct: z.number().nullish(),
  auto_pause_threshold_usd: z.number().nullish(),
  daily_cap_usd: z.number().nullish(),
  daily_limit: z.number().nullish(),
  monthly_cap_usd: z.number().nullish(),
  monthly_limit: z.number().nullish(),
  session_cap_usd: z.number().nullish(),
  telegram_bot_token: z.string().nullish(),
  telegram_chat_id: z.string().nullish(),
  warning_threshold_pct: z.number().nullish(),
  weekly_limit: z.number().nullish()
})

/** Per-agent budget override row (GET /api/budget). */
export const agentBudgetOverrideSchema = z.object({
  daily_limit_usd: z.number().nullish(),
  monthly_limit_usd: z.number().nullish(),
  updated_at: z.number().nullish()
})

/** GET /api/budget — global config + per-agent overrides map. */
export const budgetResponseSchema = z.object({
  config: budgetConfigSchema.nullish(),
  agents: z.record(z.string(), agentBudgetOverrideSchema).nullish(),
  pro_dispatch_enabled: z.boolean().nullish()
})

/** GET /api/budget/status — spending totals vs limits + pause state. */
export const budgetStatusSchema = z.object({
  auto_pause_action: z.string().nullish(),
  auto_pause_enabled: z.boolean().nullish(),
  auto_pause_threshold_usd: z.number().nullish(),
  cost_source: z.string().nullish(),
  daily_limit: z.number().nullish(),
  daily_pct: z.number().nullish(),
  daily_spent: z.number().nullish(),
  monthly_limit: z.number().nullish(),
  monthly_pct: z.number().nullish(),
  monthly_spent: z.number().nullish(),
  paused: z.boolean().nullish(),
  paused_at: z.number().nullish(),
  paused_reason: z.string().nullish(),
  warning_threshold_pct: z.number().nullish(),
  weekly_limit: z.number().nullish(),
  weekly_pct: z.number().nullish(),
  weekly_spent: z.number().nullish()
})

// ── Mutation request/response schemas ──────────────────────────────────────
// POST bodies are validated client-side before $fetch; responses are run
// through parseOrThrow so a shape change surfaces as a typed error banner.

export const ALERT_RULE_TYPES = [
  'threshold',
  'spike',
  'token_spike',
  'anomaly',
  'agent_down',
  'unproductive_burn'
] as const

/** POST /api/alerts/rules — create an alert rule. */
export const alertRuleCreateSchema = z.object({
  type: z.enum(ALERT_RULE_TYPES),
  threshold: z.number().positive(),
  channels: z.array(z.string()).default(['banner']),
  cooldown_min: z.number().int().nonnegative().default(30),
  enabled: z.boolean().default(true)
})

export const alertRuleCreateResponseSchema = z.object({
  ok: z.boolean().nullish(),
  id: z.string().nullish(),
  error: z.string().nullish()
})

/** POST /api/alert-channels — save a subset of channel config. */
export const alertChannelsRequestSchema = z.object({
  webhook_url: z.string().nullish(),
  slack_webhook_url: z.string().nullish(),
  discord_webhook_url: z.string().nullish(),
  pagerduty_routing_key: z.string().nullish(),
  opsgenie_api_key: z.string().nullish(),
  opsgenie_api_url: z.string().nullish(),
  cost_spike_alerts: z.boolean().nullish(),
  agent_error_rate_alerts: z.boolean().nullish(),
  security_posture_changes: z.boolean().nullish(),
  min_severity: z.string().nullish()
})

export const alertChannelsSaveResponseSchema = z.object({
  ok: z.boolean().nullish(),
  config: alertChannelsSchema.nullish(),
  error: z.string().nullish()
})

/** POST /api/alert-channels/test — fire a test alert at configured channels. */
export const alertChannelsTestRequestSchema = z.object({
  target: z.enum(['all', 'generic', 'slack', 'discord']).default('all'),
  severity: z.enum(['warning', 'critical']).default('warning')
})

export const alertChannelsTestResponseSchema = z.object({
  ok: z.boolean().nullish(),
  sent: z.array(z.string()).nullish(),
  error: z.string().nullish()
})

/** POST /api/budget/config — update budget knobs (subset of allowed fields). */
export const budgetConfigRequestSchema = z.object({
  daily_limit: z.number().nullish(),
  weekly_limit: z.number().nullish(),
  monthly_limit: z.number().nullish(),
  auto_pause_enabled: z.boolean().nullish(),
  auto_pause_threshold_pct: z.number().nullish(),
  auto_pause_threshold_usd: z.number().nullish(),
  auto_pause_action: z.string().nullish(),
  warning_threshold_pct: z.number().nullish(),
  telegram_bot_token: z.string().nullish(),
  telegram_chat_id: z.string().nullish(),
  daily_cap_usd: z.number().nullish(),
  monthly_cap_usd: z.number().nullish(),
  session_cap_usd: z.number().nullish()
})

export const budgetConfigSaveResponseSchema = z.object({
  ok: z.boolean().nullish(),
  auto_pause_pro_required: z.boolean().nullish(),
  message: z.string().nullish(),
  error: z.string().nullish()
})

/** POST /api/budget/pause + /api/budget/resume — no request payload. */
export const budgetPauseResponseSchema = z.object({
  ok: z.boolean().nullish(),
  paused: z.boolean().nullish()
})

export const budgetResumeResponseSchema = z.object({
  ok: z.boolean().nullish(),
  paused: z.boolean().nullish()
})

export type AlertItem = z.infer<typeof alertItemSchema>
export type AlertsActive = z.infer<typeof alertsActiveSchema>
export type AlertsHistory = z.infer<typeof alertsHistorySchema>
export type AlertsRules = z.infer<typeof alertsRulesSchema>
export type AlertChannels = z.infer<typeof alertChannelsSchema>
export type AlertVelocity = z.infer<typeof alertVelocitySchema>
export type BudgetConfig = z.infer<typeof budgetConfigSchema>
export type BudgetResponse = z.infer<typeof budgetResponseSchema>
export type BudgetStatus = z.infer<typeof budgetStatusSchema>
export type AlertRuleCreate = z.infer<typeof alertRuleCreateSchema>
export type AlertRuleCreateResponse = z.infer<typeof alertRuleCreateResponseSchema>
export type AlertChannelsRequest = z.infer<typeof alertChannelsRequestSchema>
export type AlertChannelsSaveResponse = z.infer<typeof alertChannelsSaveResponseSchema>
export type AlertChannelsTestRequest = z.infer<typeof alertChannelsTestRequestSchema>
export type AlertChannelsTestResponse = z.infer<typeof alertChannelsTestResponseSchema>
export type BudgetConfigRequest = z.infer<typeof budgetConfigRequestSchema>
export type BudgetConfigSaveResponse = z.infer<typeof budgetConfigSaveResponseSchema>
export type BudgetPauseResponse = z.infer<typeof budgetPauseResponseSchema>
export type BudgetResumeResponse = z.infer<typeof budgetResumeResponseSchema>
