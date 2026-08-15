import { z } from 'zod'

/**
 * GET /api/health — per-check health probe (gateway, disk, memory, uptime,
 * otel, …). `color` is a traffic-light string ("green" | "yellow" | "red")
 * and `status` is human-readable ("healthy" | "warning" | …); both are kept
 * as open strings so a new backend value doesn't hard-fail validation.
 */
export const healthCheckSchema = z.object({
  id: z.string(),
  status: z.string(),
  color: z.string().nullish(),
  detail: z.string().nullish()
})

export const healthResponseSchema = z.object({
  checks: z.array(healthCheckSchema)
})

export type HealthCheck = z.infer<typeof healthCheckSchema>
export type HealthResponse = z.infer<typeof healthResponseSchema>
