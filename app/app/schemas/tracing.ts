import { z } from 'zod'
import { looseRecordSchema } from './common'

/**
 * Tracing feature schemas — traces, spans, and the agent graph.
 *
 * Endpoints covered:
 *   GET /api/traces             -> tracesResponseSchema
 *   GET /api/trace/<id>         -> traceDetailResponseSchema
 *   GET /api/spans              -> spansResponseSchema
 *   GET /api/local/traces       -> localTracesResponseSchema
 *   GET /api/local/spans        -> localSpansResponseSchema
 *   GET /api/local/agent-graph  -> localAgentGraphResponseSchema
 *   GET /api/agents             -> agentsResponseSchema
 *
 * All leaf scalars are `.nullish()` because the backend omits or nulls fields
 * depending on daemon state; types are derived exclusively via `z.infer`.
 */

/** Input: a trace/session id (route param or query param). */
export const sessionIdSchema = z.string().min(1)

/** A single trace summary row (shared by `/api/traces` and `/api/trace/<id>.summary`). */
export const traceSummarySchema = z.object({
  duration_ms: z.number().nullish(),
  error_count: z.number().nullish(),
  has_subagents: z.boolean().nullish(),
  model: z.string().nullish(),
  name: z.string().nullish(),
  span_count: z.number().nullish(),
  start_ms: z.number().nullish(),
  status: z.string().nullish(),
  title: z.string().nullish(),
  total_cost_usd: z.number().nullish(),
  total_tokens: z.number().nullish(),
  trace_id: z.string().nullish()
})

/** GET /api/traces */
export const tracesResponseSchema = z.object({
  available: z.boolean().nullish(),
  total: z.number().nullish(),
  traces: z.array(traceSummarySchema)
})

/** A span inside GET /api/trace/<id>. Root spans carry `rolled_*` totals. */
export const traceSpanSchema = z.object({
  cost: z.number().nullish(),
  detail: z.string().nullish(),
  duration_ms: z.number().nullish(),
  event_type: z.string().nullish(),
  is_subagent: z.boolean().nullish(),
  kind: z.string().nullish(),
  model: z.string().nullish(),
  name: z.string().nullish(),
  output: z.string().nullish(),
  parent_span_id: z.string().nullish(),
  rolled_cost: z.number().nullish(),
  rolled_tokens: z.number().nullish(),
  span_id: z.string().nullish(),
  start_ms: z.number().nullish(),
  status: z.string().nullish(),
  tokens: z.number().nullish(),
  tool: z.string().nullish()
})

/** Agent-graph node inside `/api/trace/<id>.agent_graph.nodes[]`. */
export const traceAgentGraphNodeSchema = z.object({
  cost: z.number().nullish(),
  id: z.string().nullish(),
  kind: z.string().nullish(),
  label: z.string().nullish(),
  span_count: z.number().nullish(),
  tokens: z.number().nullish()
})

export const traceAgentGraphSchema = z.object({
  edges: z.array(z.unknown()).nullish(),
  nodes: z.array(traceAgentGraphNodeSchema)
})

/** GET /api/trace/<id> */
export const traceDetailResponseSchema = z.object({
  agent_graph: traceAgentGraphSchema.nullish(),
  available: z.boolean().nullish(),
  root_span_ids: z.array(z.string()).nullish(),
  spans: z.array(traceSpanSchema),
  summary: traceSummarySchema.nullish(),
  trace_id: z.string().nullish()
})

/** A span row inside GET /api/spans. */
export const spanSchema = z.object({
  attrs: looseRecordSchema.nullish(),
  cost_usd: z.number().nullish(),
  duration_ms: z.number().nullish(),
  end_time: z.number().nullish(),
  events: z.unknown().nullish(),
  kind: z.string().nullish(),
  model: z.string().nullish(),
  name: z.string().nullish(),
  parent_span_id: z.string().nullish(),
  service_name: z.string().nullish(),
  session_id: z.string().nullish(),
  span_id: z.string().nullish(),
  start_time: z.number().nullish(),
  status: z.string().nullish(),
  tokens_input: z.number().nullish(),
  tokens_output: z.number().nullish(),
  tool_name: z.string().nullish(),
  trace_id: z.string().nullish()
})

/** GET /api/spans */
export const spansResponseSchema = z.object({
  _source: z.string().nullish(),
  capped_at_24h: z.boolean().nullish(),
  count: z.number().nullish(),
  spans: z.array(spanSchema)
})

/** A trace row inside GET /api/local/traces. */
export const localTraceRowSchema = z.object({
  agent_type: z.string().nullish(),
  cost_usd: z.number().nullish(),
  duration_ms: z.number().nullish(),
  end_ts: z.number().nullish(),
  has_error: z.number().nullish(),
  model: z.string().nullish(),
  root_name: z.string().nullish(),
  service_name: z.string().nullish(),
  session_id: z.string().nullish(),
  span_count: z.number().nullish(),
  start_ts: z.number().nullish(),
  tokens_input: z.number().nullish(),
  tokens_output: z.number().nullish(),
  trace_id: z.string().nullish()
})

/** GET /api/local/traces */
export const localTracesResponseSchema = z.object({
  _elapsed_ms: z.number().nullish(),
  _shape: z.string().nullish(),
  _via: z.string().nullish(),
  count: z.number().nullish(),
  rows: z.array(localTraceRowSchema)
})

/** A span row inside GET /api/local/spans. */
export const localSpanRowSchema = z.object({
  agent_id: z.string().nullish(),
  agent_type: z.string().nullish(),
  attributes: looseRecordSchema.nullish(),
  cost_usd: z.number().nullish(),
  duration_ms: z.number().nullish(),
  duration_ns: z.number().nullish(),
  end_ts: z.number().nullish(),
  events: z.unknown().nullish(),
  input: z.unknown().nullish(),
  kind: z.string().nullish(),
  links: z.unknown().nullish(),
  model: z.string().nullish(),
  name: z.string().nullish(),
  node_id: z.string().nullish(),
  output: z.unknown().nullish(),
  parent_span_id: z.string().nullish(),
  service_name: z.string().nullish(),
  session_id: z.string().nullish(),
  span_id: z.string().nullish(),
  start_ts: z.number().nullish(),
  status: z.string().nullish(),
  status_code: z.number().nullish(),
  status_message: z.string().nullish(),
  token_count: z.number().nullish(),
  tokens_input: z.number().nullish(),
  tokens_output: z.number().nullish(),
  tool_name: z.string().nullish(),
  trace_id: z.string().nullish(),
  ts: z.number().nullish()
})

/** GET /api/local/spans */
export const localSpansResponseSchema = z.object({
  _elapsed_ms: z.number().nullish(),
  _shape: z.string().nullish(),
  _via: z.string().nullish(),
  count: z.number().nullish(),
  rows: z.array(localSpanRowSchema)
})

/** Agent-graph node inside GET /api/local/agent-graph.nodes[]. */
export const localAgentGraphNodeSchema = z.object({
  agent_id: z.string().nullish(),
  agent_type: z.string().nullish(),
  cost_usd: z.number().nullish(),
  id: z.string().nullish(),
  label: z.string().nullish(),
  session_count: z.number().nullish(),
  span_count: z.number().nullish(),
  total_tokens: z.number().nullish()
})

/** GET /api/local/agent-graph */
export const localAgentGraphResponseSchema = z.object({
  _elapsed_ms: z.number().nullish(),
  _shape: z.string().nullish(),
  _via: z.string().nullish(),
  count: z.number().nullish(),
  edges: z.array(z.unknown()).nullish(),
  nodes: z.array(localAgentGraphNodeSchema)
})

/** Agent metadata inside GET /api/agents.agents[].meta. */
export const agentMetaSchema = z.object({
  dockerRuntimeDown: z.boolean().nullish(),
  gatewayUrl: z.string().nullish(),
  sessionsDir: z.string().nullish()
})

/** A single agent inside GET /api/agents. */
export const agentSchema = z.object({
  capabilities: z.array(z.string()).nullish(),
  detected: z.boolean().nullish(),
  displayName: z.string().nullish(),
  meta: agentMetaSchema.nullish(),
  name: z.string().nullish(),
  running: z.boolean().nullish(),
  sessionCount: z.number().nullish(),
  workspace: z.string().nullish()
})

/** GET /api/agents */
export const agentsResponseSchema = z.object({
  agents: z.array(agentSchema)
})

export type TraceSummary = z.infer<typeof traceSummarySchema>
export type TracesResponse = z.infer<typeof tracesResponseSchema>
export type TraceSpan = z.infer<typeof traceSpanSchema>
export type TraceAgentGraphNode = z.infer<typeof traceAgentGraphNodeSchema>
export type TraceAgentGraph = z.infer<typeof traceAgentGraphSchema>
export type TraceDetailResponse = z.infer<typeof traceDetailResponseSchema>
export type Span = z.infer<typeof spanSchema>
export type SpansResponse = z.infer<typeof spansResponseSchema>
export type LocalTraceRow = z.infer<typeof localTraceRowSchema>
export type LocalTracesResponse = z.infer<typeof localTracesResponseSchema>
export type LocalSpanRow = z.infer<typeof localSpanRowSchema>
export type LocalSpansResponse = z.infer<typeof localSpansResponseSchema>
export type LocalAgentGraphNode = z.infer<typeof localAgentGraphNodeSchema>
export type LocalAgentGraphResponse = z.infer<typeof localAgentGraphResponseSchema>
export type AgentMeta = z.infer<typeof agentMetaSchema>
export type Agent = z.infer<typeof agentSchema>
export type AgentsResponse = z.infer<typeof agentsResponseSchema>
