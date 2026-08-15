import { z } from 'zod'

/**
 * Tool-policy + approvals-audit + policy-replay schemas (routes/policy.py).
 * `tool-policy` and `approvals-audit` are read-only GETs; `/api/policy/replay`
 * is a pure-read POST ("eval before you enable") whose `policy` body is a
 * free-form dict (same shape as `policies.yml` rows) and is therefore kept as
 * a non-empty `Record<string, unknown>`.
 */

/** GET /api/tool-policy — per-agent effective sandbox + allow/deny. */
export const toolPolicySourceSchema = z.object({
  key: z.string().nullish(),
  source: z.string().nullish()
})

export const toolPolicySourcesSchema = z.object({
  allow: toolPolicySourceSchema.nullish(),
  deny: toolPolicySourceSchema.nullish()
})

export const toolPolicyAgentSchema = z.object({
  agent_id: z.string().nullish(),
  allow: z.array(z.string()).nullish(),
  allow_count: z.number().nullish(),
  deny: z.array(z.string()).nullish(),
  deny_count: z.number().nullish(),
  elevated_allowed: z.boolean().nullish(),
  elevated_channel: z.string().nullish(),
  elevated_enabled: z.boolean().nullish(),
  node_id: z.string().nullish(),
  observed_at: z.number().nullish(),
  sandbox_mode: z.string().nullish(),
  sandbox_scope: z.string().nullish(),
  session_is_sandboxed: z.boolean().nullish(),
  session_key: z.string().nullish(),
  sources: toolPolicySourcesSchema.nullish(),
  updated_at: z.number().nullish(),
  workspace_access: z.string().nullish(),
  workspace_root: z.string().nullish()
})

export const toolPolicySummarySchema = z.object({
  agent_count: z.number().nullish(),
  sandboxed_agents: z.number().nullish(),
  strongest_mode: z.string().nullish(),
  total_allowed_tools: z.number().nullish(),
  total_denied_tools: z.number().nullish()
})

export const toolPolicyResponseSchema = z.object({
  _source: z.string().nullish(),
  agents: z.array(toolPolicyAgentSchema),
  summary: toolPolicySummarySchema.nullish()
})

/** GET /api/approvals-audit — exec-approval decisions + rollup. */
export const approvalDecisionSchema = z.object({
  id: z.string().nullish(),
  action: z.string().nullish(),
  args_preview: z.string().nullish(),
  status: z.string().nullish(),
  decision: z.string().nullish(),
  decision_reason: z.string().nullish(),
  resolver: z.string().nullish(),
  requestor_session_id: z.string().nullish(),
  created_at: z.string().nullish(),
  resolved_at: z.string().nullish()
})

export const approvalsAuditSummarySchema = z.object({
  total: z.number().nullish(),
  pending: z.number().nullish(),
  approved: z.number().nullish(),
  denied: z.number().nullish(),
  simulated: z.number().nullish()
})

export const approvalsAuditResponseSchema = z.object({
  _source: z.string().nullish(),
  decisions: z.array(approvalDecisionSchema),
  summary: approvalsAuditSummarySchema.nullish()
})

/** POST /api/policy/replay — request body. */
export const policyReplayRequestSchema = z.object({
  policy: z
    .record(z.string(), z.unknown())
    .refine((p) => Object.keys(p).length > 0, {
      message: 'policy must be a non-empty object'
    }),
  days: z.number().int().min(1).max(30).optional(),
  limit: z.number().int().min(100).max(10000).optional()
})

export const policyReplaySampleSchema = z.object({
  ts: z.union([z.string(), z.number()]).nullish(),
  session_id: z.string().nullish(),
  runtime: z.string().nullish(),
  tool: z.string().nullish(),
  command: z.string().nullish()
})

export const policyReplayResponseSchema = z.object({
  ok: z.boolean(),
  policy: z.string().nullish(),
  scanned_events: z.number().nullish(),
  scanned_tool_calls: z.number().nullish(),
  matches: z.number().nullish(),
  by_runtime: z.record(z.string(), z.number()).nullish(),
  by_tool: z.record(z.string(), z.number()).nullish(),
  samples: z.array(policyReplaySampleSchema).nullish(),
  days: z.number().nullish(),
  since: z.string().nullish(),
  error: z.string().nullish()
})

export type ToolPolicyAgent = z.infer<typeof toolPolicyAgentSchema>
export type ToolPolicySummary = z.infer<typeof toolPolicySummarySchema>
export type ToolPolicyResponse = z.infer<typeof toolPolicyResponseSchema>
export type ApprovalDecision = z.infer<typeof approvalDecisionSchema>
export type ApprovalsAuditResponse = z.infer<typeof approvalsAuditResponseSchema>
export type PolicyReplayRequest = z.infer<typeof policyReplayRequestSchema>
export type PolicyReplayResponse = z.infer<typeof policyReplayResponseSchema>
