import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * Agents — GET /api/inventory (node-wide roster) and POST
 * /api/inventory/<agent_key>/owner (owner/notes label, local-only). Shape
 * sourced from `clawscope/sync.py:_build_agent_inventory` (the refactored
 * backend serves the same roster); the cold-fallthrough zero shape
 * `{agents:[], total:0}` is also accepted so a store-less node renders an
 * honest empty state.
 */

export const inventoryAgentSchema = z.object({
  agentKey: z.string().nullish(),
  displayName: z.string().nullish(),
  detected: z.boolean().nullish(),
  otlp: z.boolean().nullish(),
  running: z.boolean().nullish(),
  workspace: z.string().nullish(),
  sessions: z.number().nullish(),
  turns: z.number().nullish(),
  tokens: z.number().nullish(),
  costUsd: z.number().nullish(),
  cost24hUsd: z.number().nullish(),
  tokens24h: z.number().nullish(),
  primaryModel: z.string().nullish(),
  models: z.array(z.string()).nullish(),
  switchCount: z.number().nullish(),
  outcome: looseRecordSchema.nullish(),
  activityToday: looseRecordSchema.nullish(),
  owner: z.string().nullish(),
  notes: z.string().nullish(),
  ownerUpdatedAt: z.string().nullish()
})

export const inventoryResponseSchema = z.object({
  nodeId: z.string().nullish(),
  agents: z.array(inventoryAgentSchema),
  nodeWideToolGroups: looseRecordSchema.nullish(),
  nodeWideEval: looseRecordSchema.nullish(),
  total: z.number().nullish()
})

export const inventoryOwnerResponseSchema = z.object({
  ok: z.boolean().nullish(),
  agentKey: z.string().nullish(),
  owner: z.string().nullish(),
  error: z.string().nullish()
})

export const inventoryOwnerInputSchema = z.object({
  owner: z.string().nullish(),
  notes: z.string().nullish()
})

export type InventoryAgent = z.infer<typeof inventoryAgentSchema>
export type InventoryResponse = z.infer<typeof inventoryResponseSchema>
export type InventoryOwnerResponse = z.infer<typeof inventoryOwnerResponseSchema>
export type InventoryOwnerInput = z.infer<typeof inventoryOwnerInputSchema>
