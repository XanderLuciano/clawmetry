import { z } from 'zod'

/**
 * Tool catalog schemas (the HISTORY "Tool catalog" page).
 *
 * Endpoints: `/api/tool-catalog`, `/api/tool-catalog/<name>/calls`,
 * `/api/mcp-servers`. Shapes verified against the refactored backend at :8903
 * (see `routes/tool_catalog.py`). Latency percentiles are `null` when a tool
 * has no timed calls, hence `.nullish()` everywhere.
 */

// ── GET /api/tool-catalog ──────────────────────────────────────────────────

export const toolCatalogItemSchema = z.object({
  name: z.string().nullish(),
  provenance: z.string().nullish(),
  provider: z.string().nullish(),
  calls: z.number().nullish(),
  p50_ms: z.number().nullish(),
  p95_ms: z.number().nullish(),
  error_rate: z.number().nullish(),
  errors: z.number().nullish(),
  timed_calls: z.number().nullish()
})

export const toolCatalogGroupsSchema = z.object({
  builtin: z.number().nullish(),
  mcp: z.number().nullish(),
  plugin: z.number().nullish()
})

export const toolCatalogTotalsSchema = z.object({
  tool_count: z.number().nullish(),
  total_calls: z.number().nullish(),
  builtin_universe: z.number().nullish()
})

export const toolCatalogResponseSchema = z.object({
  _source: z.string().nullish(),
  tools: z.array(toolCatalogItemSchema).nullish(),
  groups: toolCatalogGroupsSchema.nullish(),
  totals: toolCatalogTotalsSchema.nullish()
})

export type ToolCatalogItem = z.infer<typeof toolCatalogItemSchema>
export type ToolCatalogResponse = z.infer<typeof toolCatalogResponseSchema>

// ── GET /api/tool-catalog/<name>/calls ─────────────────────────────────────

export const toolCallSchema = z.object({
  ts_ms: z.number().nullish(),
  duration_ms: z.number().nullish(),
  status: z.string().nullish(),
  session_id: z.string().nullish()
})

export const toolCallsResponseSchema = z.object({
  _source: z.string().nullish(),
  name: z.string().nullish(),
  provenance: z.string().nullish(),
  provider: z.string().nullish(),
  calls: z.array(toolCallSchema).nullish(),
  call_count: z.number().nullish()
})

export type ToolCallsResponse = z.infer<typeof toolCallsResponseSchema>

// ── GET /api/mcp-servers ───────────────────────────────────────────────────

export const mcpServerTopToolSchema = z.object({
  name: z.string().nullish(),
  calls: z.number().nullish()
})

export const mcpServerSchema = z.object({
  server: z.string().nullish(),
  display_name: z.string().nullish(),
  calls: z.number().nullish(),
  p50_ms: z.number().nullish(),
  p95_ms: z.number().nullish(),
  error_rate: z.number().nullish(),
  errors: z.number().nullish(),
  timed_calls: z.number().nullish(),
  tool_count: z.number().nullish(),
  top_tools: z.array(mcpServerTopToolSchema).nullish(),
  tokens: z.number().nullish(),
  cost_usd: z.number().nullish(),
  last_active_ms: z.number().nullish()
})

export const mcpServersTotalsSchema = z.object({
  server_count: z.number().nullish(),
  total_calls: z.number().nullish(),
  total_tokens: z.number().nullish(),
  total_cost_usd: z.number().nullish()
})

export const mcpServersResponseSchema = z.object({
  _source: z.string().nullish(),
  servers: z.array(mcpServerSchema).nullish(),
  totals: mcpServersTotalsSchema.nullish()
})

export type McpServersResponse = z.infer<typeof mcpServersResponseSchema>
