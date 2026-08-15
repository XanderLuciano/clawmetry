import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * GET /api/nodes — multi-node fleet radar.
 *
 * NOTE: the multi-node fleet surface (`routes/fleet_history.py`, `bp_fleet`,
 * `/api/nodes/*`) was removed in the local-only refactor, so this endpoint
 * currently returns 404. The schema is kept so the fleet page can attempt the
 * call and degrade to a single-machine placeholder if the surface is restored.
 */

export const fleetNodeSchema = z.object({
  node_id: z.string().nullish(),
  name: z.string().nullish(),
  status: z.string().nullish(),
  last_seen_ts: z.number().nullish(),
  tags: z.array(z.string()).nullish(),
  latest_metrics: looseRecordSchema.nullish(),
  is_local: z.boolean().nullish(),
  duckdb_summary: looseRecordSchema.nullish()
})

export const fleetSummarySchema = z.object({
  total_nodes: z.number().nullish(),
  online: z.number().nullish(),
  offline: z.number().nullish(),
  total_cost_today: z.number().nullish(),
  total_sessions_today: z.number().nullish(),
  data_scope: z.string().nullish()
})

export const fleetNodesResponseSchema = z.object({
  nodes: z.array(fleetNodeSchema),
  fleet_summary: fleetSummarySchema.nullish()
})

export type FleetNode = z.infer<typeof fleetNodeSchema>
export type FleetSummary = z.infer<typeof fleetSummarySchema>
export type FleetNodesResponse = z.infer<typeof fleetNodesResponseSchema>
