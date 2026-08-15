/**
 * Small, pure formatting helpers shared by the advanced feature pages
 * (tracing, turn-anatomy, context-economics). No reactivity, no side effects.
 *
 * Each function accepts `null | undefined` and renders a neutral em-dash
 * placeholder so the templates stay terse and never branch on missing data.
 */

export function formatMs(ms: number | null | undefined): string {
  if (ms == null) return '—'
  if (ms < 1000) return `${Math.round(ms)}ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`
  const minutes = Math.floor(ms / 60_000)
  const seconds = Math.round((ms % 60_000) / 1000)
  return `${minutes}m ${seconds}s`
}

export function formatTokens(tokens: number | null | undefined): string {
  if (tokens == null) return '—'
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(2)}M`
  if (tokens >= 1_000) return `${(tokens / 1_000).toFixed(1)}k`
  return String(tokens)
}

export function formatCost(usd: number | null | undefined): string {
  if (usd == null) return '—'
  if (usd === 0) return '$0.00'
  if (usd < 0.01) return `$${usd.toFixed(5)}`
  return `$${usd.toFixed(4)}`
}

export function formatPct(pct: number | null | undefined): string {
  if (pct == null) return '—'
  return `${pct.toFixed(1)}%`
}

/** Render an epoch-ms timestamp as a localized date-time string. */
export function formatEpochMs(ms: number | null | undefined): string {
  if (ms == null) return '—'
  return new Date(ms).toLocaleString()
}

/** Render an ISO-8601 timestamp, falling back to the raw string if unparseable. */
export function formatIso(iso: string | null | undefined): string {
  if (iso == null || iso === '') return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString()
}

/** Convert an idle duration (ms) into a human string like "6.7 days". */
export function formatIdle(ms: number | null | undefined): string {
  if (ms == null) return '—'
  const seconds = ms / 1000
  if (seconds < 60) return `${Math.round(seconds)}s`
  const minutes = seconds / 60
  if (minutes < 60) return `${minutes.toFixed(1)}m`
  const hours = minutes / 60
  if (hours < 24) return `${hours.toFixed(1)}h`
  const days = hours / 24
  return `${days.toFixed(1)}d`
}
