/**
 * Shared display formatters for the analytics pages. Pure functions, no
 * `any` — every argument is `number | string | null | undefined` and each
 * function returns a safe display string ("—" for missing values).
 */
export function useFormat() {
  function fmtUsd(v: number | null | undefined): string {
    if (v === null || v === undefined) return '—'
    return `$${v.toFixed(2)}`
  }

  function fmtTokens(v: number | null | undefined): string {
    if (v === null || v === undefined) return '—'
    if (v >= 1_000_000_000) return `${(v / 1_000_000_000).toFixed(2)}B`
    if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`
    if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`
    return String(v)
  }

  function fmtInt(v: number | null | undefined): string {
    if (v === null || v === undefined) return '—'
    return v.toLocaleString()
  }

  function fmtPct(v: number | null | undefined, digits = 1): string {
    if (v === null || v === undefined) return '—'
    return `${v.toFixed(digits)}%`
  }

  function fmtDateIso(iso: string | null | undefined): string {
    if (!iso) return '—'
    const d = new Date(iso)
    if (Number.isNaN(d.getTime())) return iso
    return d.toLocaleDateString()
  }

  function fmtDateMs(ms: number | null | undefined): string {
    if (ms === null || ms === undefined || ms === 0) return '—'
    return new Date(ms).toLocaleString()
  }

  function fmtMs(ms: number | null | undefined): string {
    if (ms === null || ms === undefined) return '—'
    if (ms < 1000) return `${ms}ms`
    if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`
    if (ms < 3_600_000) return `${Math.round(ms / 60_000)}m`
    return `${(ms / 3_600_000).toFixed(1)}h`
  }

  return { fmtUsd, fmtTokens, fmtInt, fmtPct, fmtDateIso, fmtDateMs, fmtMs }
}
