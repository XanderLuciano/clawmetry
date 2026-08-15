import { z } from 'zod'

/**
 * Security tab surfaces. All six endpoints are read-only GETs served by
 * `routes/infra.py` (bp_security). Each is always 200 (never 500s on empty
 * data) so the page paints an honest "nothing detected" state rather than an
 * error. Leaf scalars are `.nullish()`; the count/structure blobs are
 * required because the endpoints always return them.
 */

/** GET /api/security/threats — one row per matched threat signature. */
export const securityThreatSchema = z.object({
  rule_id: z.string().nullish(),
  severity: z.string().nullish(),
  description: z.string().nullish(),
  detail: z.string().nullish(),
  time: z.string().nullish(),
  session: z.string().nullish(),
  source: z.string().nullish(),
  event_type: z.string().nullish()
})

export const securityThreatCountsSchema = z.object({
  clean_sessions: z.number().nullish(),
  critical: z.number().nullish(),
  high: z.number().nullish(),
  low: z.number().nullish(),
  medium: z.number().nullish(),
  sessions_scanned: z.number().nullish(),
  total: z.number().nullish()
})

export const securityThreatsResponseSchema = z.object({
  counts: securityThreatCountsSchema,
  scanned_events: z.number().nullish(),
  threats: z.array(securityThreatSchema)
})

/** GET /api/security/signatures — built-in threat signature catalog. */
export const securitySignatureSchema = z.object({
  id: z.string().nullish(),
  severity: z.string().nullish(),
  description: z.string().nullish(),
  tool_types: z.array(z.string()).nullish(),
  pattern: z.string().nullish(),
  pattern_count: z.number().nullish()
})

export const securitySignaturesResponseSchema = z.object({
  signatures: z.array(securitySignatureSchema),
  total: z.number().nullish()
})

/** GET /api/security/posture — config posture checks + A–F score. */
export const securityPostureCheckSchema = z.object({
  id: z.string().nullish(),
  label: z.string().nullish(),
  status: z.string().nullish(),
  detail: z.string().nullish(),
  severity: z.string().nullish(),
  weight: z.number().nullish(),
  remediation: z.string().nullish()
})

export const securityPostureResponseSchema = z.object({
  checks: z.array(securityPostureCheckSchema),
  config_path: z.string().nullish(),
  failed: z.number().nullish(),
  is_docker: z.boolean().nullish(),
  passed: z.number().nullish(),
  scanned_at: z.string().nullish(),
  score: z.string().nullish(),
  score_color: z.string().nullish(),
  score_label: z.string().nullish(),
  score_pct: z.number().nullish(),
  total: z.number().nullish(),
  warnings: z.number().nullish(),
  // Present on the 500 error path (`score: "U"`), absent on success.
  error: z.string().nullish()
})

/** GET /api/security/policy-events — PII / prompt-injection / leak hits. */
export const securityPolicyEventHitSchema = z.object({
  rule_id: z.string().nullish(),
  type: z.string().nullish(),
  severity: z.string().nullish(),
  description: z.string().nullish(),
  matched: z.string().nullish(),
  time: z.string().nullish(),
  session: z.string().nullish(),
  event_type: z.string().nullish()
})

export const securityPolicyEventsResponseSchema = z.object({
  counts: z.object({
    INJECT: z.number().nullish(),
    LEAK: z.number().nullish(),
    PII: z.number().nullish(),
    total: z.number().nullish()
  }),
  hits: z.array(securityPolicyEventHitSchema),
  scanned_events: z.number().nullish()
})

/**
 * GET /api/security/integrity — SHA-256 hash-chain verify result.
 * `ok` is True/False/None (unknown when nothing is stamped yet).
 * `first_break` is a string on real breaks but an int in test fixtures.
 */
export const securityIntegritySchema = z.object({
  ok: z.boolean().nullish(),
  status: z.string().nullish(),
  chain_length: z.number().nullish(),
  pre_chain: z.number().nullish(),
  first_break: z.union([z.string(), z.number()]).nullish(),
  error: z.string().nullish()
})

/**
 * GET /api/security/audit — recent audit-log rows. Local-only build always
 * returns an empty feed (append-only Enterprise audit store was removed), but
 * the row shape is kept loose so a future producer doesn't hard-fail the tab.
 */
export const securityAuditEntrySchema = z.record(z.string(), z.unknown())

export const securityAuditResponseSchema = z.object({
  entries: z.array(securityAuditEntrySchema),
  event_types: z.array(z.string()).nullish(),
  count: z.number().nullish()
})

/** GET /api/security/credential-scan — redacted API-key leak matches. */
export const securityCredentialLeakSchema = z.object({
  type: z.string().nullish(),
  file: z.string().nullish(),
  line: z.number().nullish(),
  pattern: z.string().nullish(),
  redacted: z.string().nullish()
})

export const securityCredentialScanResponseSchema = z.object({
  leaks: z.array(securityCredentialLeakSchema),
  count: z.number().nullish()
})

export type SecurityThreat = z.infer<typeof securityThreatSchema>
export type SecurityThreatsResponse = z.infer<typeof securityThreatsResponseSchema>
export type SecuritySignature = z.infer<typeof securitySignatureSchema>
export type SecuritySignaturesResponse = z.infer<typeof securitySignaturesResponseSchema>
export type SecurityPostureCheck = z.infer<typeof securityPostureCheckSchema>
export type SecurityPostureResponse = z.infer<typeof securityPostureResponseSchema>
export type SecurityPolicyEventHit = z.infer<typeof securityPolicyEventHitSchema>
export type SecurityPolicyEventsResponse = z.infer<typeof securityPolicyEventsResponseSchema>
export type SecurityIntegrity = z.infer<typeof securityIntegritySchema>
export type SecurityAuditResponse = z.infer<typeof securityAuditResponseSchema>
export type SecurityCredentialLeak = z.infer<typeof securityCredentialLeakSchema>
export type SecurityCredentialScanResponse = z.infer<typeof securityCredentialScanResponseSchema>
