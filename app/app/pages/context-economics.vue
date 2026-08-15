<script setup lang="ts">
import {
  contextEconomicsResponseSchema,
  type ContextEconomicsResponse,
  type ContextSessionChip,
  type ContextUtilizationPoint
} from '~/schemas/contextEconomics'
import { formatIso, formatPct, formatTokens } from '~/utils/format'

const data = ref<ContextEconomicsResponse | null>(null)
const loading = ref(true)
const errorMessage = ref<string | null>(null)

function toMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

onMounted(async () => {
  const api = useApi()
  try {
    data.value = await api.get('/context-economics', contextEconomicsResponseSchema)
  } catch (err: unknown) {
    errorMessage.value = toMessage(err)
  } finally {
    loading.value = false
  }
})

const chips = computed<ContextSessionChip[]>(() => {
  const list = data.value?.session_chips ?? []
  return [...list].sort((a, b) => (b.peak_pct ?? 0) - (a.peak_pct ?? 0))
})

const utilization = computed<ContextUtilizationPoint[]>(() => {
  const list = data.value?.utilization ?? []
  return [...list].sort((a, b) => (b.ts ?? '').localeCompare(a.ts ?? ''))
})

function chipWidthPct(peak: number | null | undefined): number {
  if (peak == null) return 0
  return Math.min(Math.max(peak, 0), 100)
}

function pctBarClass(pct: number | null | undefined): string {
  if (pct == null) return 'bg-gray-300 dark:bg-gray-600'
  if (pct >= 80) return 'bg-red-500'
  if (pct >= 50) return 'bg-amber-500'
  return 'bg-emerald-500'
}
</script>

<template>
  <div class="p-6">
    <h1 class="text-2xl font-bold mb-1">Context economics</h1>
    <p class="text-muted mb-6">
      Context-window utilization, per-session peaks, and compaction/overflow
      totals across the local store.
    </p>

    <div v-if="loading" class="text-muted text-sm">Loading…</div>
    <div v-else-if="errorMessage" class="rounded-lg border border-red-300 bg-red-50 p-4 text-sm text-red-700 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300">
      {{ errorMessage }}
    </div>

    <template v-else-if="data">
      <!-- Summary -->
      <section class="mb-6 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Peak utilization</div>
          <div class="mt-1 font-mono text-lg">{{ formatPct(data.summary?.peak_pct) }}</div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Compactions</div>
          <div class="mt-1 font-mono text-lg">{{ data.summary?.compaction_count ?? '—' }}</div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Overflows</div>
          <div class="mt-1 font-mono text-lg">{{ data.summary?.overflow_count ?? '—' }}</div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Reclaimed</div>
          <div class="mt-1 font-mono text-lg">{{ formatTokens(data.summary?.total_reclaimed) }}</div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Proactive</div>
          <div class="mt-1 font-mono text-lg">{{ data.summary?.proactive_count ?? '—' }}</div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Utilization points</div>
          <div class="mt-1 font-mono text-lg">{{ data.summary?.utilization_points ?? data.utilization.length }}</div>
        </div>
      </section>

      <!-- Session peaks -->
      <section class="mb-6">
        <h2 class="mb-3 text-lg font-semibold">Session peaks</h2>
        <div v-if="chips.length === 0" class="text-sm text-muted">No session chips.</div>
        <div v-else class="flex flex-col gap-2">
          <div v-for="chip in chips" :key="chip.session_id" class="flex items-center gap-3">
            <span class="w-40 shrink-0 truncate font-mono text-xs" :title="chip.session_id ?? ''">
              {{ chip.session_id ?? '—' }}
            </span>
            <div class="relative h-3 flex-1 overflow-hidden rounded bg-gray-100 dark:bg-gray-800">
              <div
                class="absolute top-0 h-3 rounded"
                :class="pctBarClass(chip.peak_pct)"
                :style="{ width: `${chipWidthPct(chip.peak_pct)}%` }"
              />
            </div>
            <span class="w-16 shrink-0 text-right font-mono text-xs">{{ formatPct(chip.peak_pct) }}</span>
          </div>
        </div>
      </section>

      <!-- Utilization table -->
      <section>
        <div class="mb-3 flex items-center justify-between">
          <h2 class="text-lg font-semibold">Utilization</h2>
          <span class="text-xs text-muted">{{ utilization.length }} point(s)</span>
        </div>
        <div class="max-h-[32rem] overflow-auto rounded-lg border">
          <table class="w-full text-sm">
            <thead class="sticky top-0 bg-muted text-left text-xs uppercase tracking-wide text-muted">
              <tr>
                <th class="px-3 py-2">Time</th>
                <th class="px-3 py-2">Session</th>
                <th class="px-3 py-2">Model</th>
                <th class="px-3 py-2 text-right">Tokens</th>
                <th class="px-3 py-2 text-right">Window</th>
                <th class="px-3 py-2 text-right">Utilization</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-200 dark:divide-gray-700">
              <tr v-for="(point, i) in utilization" :key="`${point.ts}-${point.session_id}-${i}`">
                <td class="px-3 py-2 whitespace-nowrap text-xs text-muted">{{ formatIso(point.ts) }}</td>
                <td class="px-3 py-2 max-w-[16rem] truncate font-mono text-xs" :title="point.session_id ?? ''">
                  {{ point.session_id ?? '—' }}
                </td>
                <td class="px-3 py-2 font-mono text-xs">{{ point.model ?? '—' }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatTokens(point.tokens) }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatTokens(point.window) }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatPct(point.pct) }}</td>
              </tr>
              <tr v-if="utilization.length === 0">
                <td colspan="6" class="px-3 py-4 text-center text-muted">No utilization samples.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </div>
</template>
