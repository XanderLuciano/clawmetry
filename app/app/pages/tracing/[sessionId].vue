<script setup lang="ts">
import {
  sessionIdSchema,
  traceDetailResponseSchema,
  type TraceDetailResponse,
  type TraceSpan
} from '~/schemas/tracing'
import { formatCost, formatEpochMs, formatMs, formatTokens } from '~/utils/format'

const route = useRoute()

const detail = ref<TraceDetailResponse | null>(null)
const loading = ref(true)
const errorMessage = ref<string | null>(null)

function toMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

onMounted(async () => {
  // Route param arrives as `unknown`; narrow it through Zod before use.
  const raw: unknown = route.params.sessionId
  const parsed = sessionIdSchema.safeParse(raw)
  if (!parsed.success) {
    loading.value = false
    errorMessage.value = 'Invalid session id in route.'
    return
  }

  const api = useApi()
  try {
    detail.value = await api.get(`/trace/${parsed.data}`, traceDetailResponseSchema)
  } catch (err: unknown) {
    errorMessage.value = toMessage(err)
  } finally {
    loading.value = false
  }
})

type WaterfallRow = TraceSpan & { leftPct: number; widthPct: number }

const rows = computed<WaterfallRow[]>(() => {
  const list = detail.value?.spans ?? []
  if (list.length === 0) return []
  const minStart = list.reduce<number>((acc, s) => Math.min(acc, s.start_ms ?? 0), Infinity)
  const maxEnd = list.reduce<number>(
    (acc, s) => Math.max(acc, (s.start_ms ?? 0) + (s.duration_ms ?? 0)),
    0
  )
  const total = Math.max(maxEnd - minStart, 1)
  return list.map((s) => {
    const start = s.start_ms ?? 0
    const dur = s.duration_ms ?? 0
    const leftPct = ((start - minStart) / total) * 100
    const widthPct = Math.max((dur / total) * 100, 0.4)
    return { ...s, leftPct, widthPct }
  })
})

function statusClass(status: string | null | undefined): string {
  if (status === 'ok') return 'bg-green-100 text-green-800 dark:bg-green-900/40 dark:text-green-300'
  if (status === 'error') return 'bg-red-100 text-red-800 dark:bg-red-900/40 dark:text-red-300'
  return 'bg-gray-100 text-gray-700 dark:bg-gray-800 dark:text-gray-300'
}

function kindBarClass(kind: string | null | undefined): string {
  switch (kind) {
    case 'agent':
      return 'bg-sky-500'
    case 'prompt':
      return 'bg-amber-500'
    case 'llm':
      return 'bg-primary-500'
    case 'tool':
      return 'bg-violet-500'
    case 'reply':
      return 'bg-green-500'
    default:
      return 'bg-gray-400'
  }
}
</script>

<template>
  <div class="p-6">
    <div class="mb-1 flex items-center gap-2">
      <NuxtLink to="/tracing" class="text-sm text-muted hover:text-primary-600 hover:underline">
        ← Tracing
      </NuxtLink>
    </div>
    <h1 class="text-2xl font-bold mb-1">Trace detail</h1>
    <p class="text-muted mb-6 font-mono text-sm">{{ detail?.trace_id ?? route.params.sessionId }}</p>

    <div v-if="loading" class="text-muted text-sm">Loading…</div>
    <div v-else-if="errorMessage" class="rounded-lg border border-red-300 bg-red-50 p-4 text-sm text-red-700 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300">
      {{ errorMessage }}
    </div>

    <template v-else-if="detail">
      <!-- Summary -->
      <section class="mb-6 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Status</div>
          <div class="mt-1 font-medium">
            <span class="rounded px-1.5 py-0.5 text-xs" :class="statusClass(detail.summary?.status)">
              {{ detail.summary?.status ?? '—' }}
            </span>
          </div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Model</div>
          <div class="mt-1 font-mono text-sm">{{ detail.summary?.model ?? '—' }}</div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Duration</div>
          <div class="mt-1 font-mono text-sm">{{ formatMs(detail.summary?.duration_ms) }}</div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Spans</div>
          <div class="mt-1 font-mono text-sm">{{ detail.summary?.span_count ?? detail.spans.length }}</div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Tokens</div>
          <div class="mt-1 font-mono text-sm">{{ formatTokens(detail.summary?.total_tokens) }}</div>
        </div>
        <div class="rounded-lg border p-3">
          <div class="text-xs text-muted">Cost</div>
          <div class="mt-1 font-mono text-sm">{{ formatCost(detail.summary?.total_cost_usd) }}</div>
        </div>
      </section>

      <!-- Agent graph -->
      <section v-if="detail.agent_graph?.nodes?.length" class="mb-6">
        <h2 class="text-lg font-semibold mb-3">Agent graph</h2>
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
          <div v-for="node in detail.agent_graph.nodes" :key="node.id ?? node.label" class="rounded-lg border p-4">
            <div class="font-medium mb-2">{{ node.label ?? node.id ?? '—' }}</div>
            <dl class="grid grid-cols-2 gap-x-3 gap-y-1 text-sm">
              <dt class="text-muted">Kind</dt>
              <dd class="text-right font-mono">{{ node.kind ?? '—' }}</dd>
              <dt class="text-muted">Spans</dt>
              <dd class="text-right font-mono">{{ node.span_count ?? '—' }}</dd>
              <dt class="text-muted">Tokens</dt>
              <dd class="text-right font-mono">{{ formatTokens(node.tokens) }}</dd>
              <dt class="text-muted">Cost</dt>
              <dd class="text-right font-mono">{{ formatCost(node.cost) }}</dd>
            </dl>
          </div>
        </div>
      </section>

      <!-- Span waterfall -->
      <section>
        <h2 class="text-lg font-semibold mb-3">Spans</h2>
        <div class="overflow-x-auto rounded-lg border">
          <table class="w-full text-sm">
            <thead class="bg-muted text-left text-xs uppercase tracking-wide text-muted">
              <tr>
                <th class="px-3 py-2">Timeline</th>
                <th class="px-3 py-2">Span</th>
                <th class="px-3 py-2">Model</th>
                <th class="px-3 py-2 text-right">Duration</th>
                <th class="px-3 py-2 text-right">Tokens</th>
                <th class="px-3 py-2 text-right">Rolled cost</th>
                <th class="px-3 py-2">Status</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-200 dark:divide-gray-700">
              <tr v-for="row in rows" :key="row.span_id">
                <td class="px-3 py-2">
                  <div class="relative h-2 w-40 rounded bg-gray-200 dark:bg-gray-700">
                    <div
                      class="absolute top-0 h-2 rounded"
                      :class="kindBarClass(row.kind)"
                      :style="{ left: `${row.leftPct}%`, width: `${row.widthPct}%` }"
                    />
                  </div>
                </td>
                <td class="px-3 py-2 max-w-xs">
                  <div class="flex items-center gap-2">
                    <span class="rounded bg-gray-100 px-1.5 py-0.5 text-[10px] font-mono text-gray-600 dark:bg-gray-800 dark:text-gray-300">
                      {{ row.kind ?? '—' }}
                    </span>
                    <span class="truncate font-medium" :title="row.name ?? ''">{{ row.name ?? '—' }}</span>
                  </div>
                  <div v-if="row.tool" class="text-xs text-muted font-mono">{{ row.tool }}</div>
                </td>
                <td class="px-3 py-2 font-mono text-xs">{{ row.model ?? '—' }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatMs(row.duration_ms) }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatTokens(row.tokens) }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatCost(row.rolled_cost) }}</td>
                <td class="px-3 py-2">
                  <span class="rounded px-1.5 py-0.5 text-xs" :class="statusClass(row.status)">
                    {{ row.status ?? '—' }}
                  </span>
                </td>
              </tr>
              <tr v-if="rows.length === 0">
                <td colspan="7" class="px-3 py-4 text-center text-muted">No spans.</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="mt-2 text-xs text-muted">
          Trace started {{ formatEpochMs(detail.summary?.start_ms) }} · {{ detail.spans.length }} span(s).
        </div>
      </section>
    </template>
  </div>
</template>
