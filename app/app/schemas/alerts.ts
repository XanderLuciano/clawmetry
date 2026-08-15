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

export type AlertItem = z.infer<typeof alertItemSchema>
export type AlertsActive = z.infer<typeof alertsActiveSchema>
export type AlertsHistory = z.infer<typeof alertsHistorySchema>
export type AlertsRules = z.infer<typeof alertsRulesSchema>
export type AlertChannels = z.infer<typeof alertChannelsSchema>
