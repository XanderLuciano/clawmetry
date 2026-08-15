import { z } from 'zod'

/**
 * Loose object map for payload sub-blobs whose shape isn't pinned down yet
 * (e.g. `billingCoverage` / `sessionCosts` on `/api/usage`, alert rule
 * records). Uses `z.record(z.string(), z.unknown())` — never `z.any()` — so
 * values remain `unknown` and must be narrowed before use.
 */
export const looseRecordSchema = z.record(z.string(), z.unknown())

/** The `_source` tag the backend attaches to local-store-derived payloads. */
export const sourceTagSchema = z.string().nullish()
