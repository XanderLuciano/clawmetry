<script setup lang="ts">
import { parseOrThrow } from '~/composables/useApi'
import {
  brainHistoryResponseSchema,
  brainStreamFrameSchema,
  brainWhyResponseSchema,
  llmCallTimelineResponseSchema,
  type BrainEvent,
  type BrainHistoryResponse,
  type BrainStreamFrame,
  type BrainWhyResponse,
  type LlmCallTimelineResponse
} from '~/schemas/brain'

const api = useApi()

const history = ref<BrainHistoryResponse | null>(null)
const loadError = ref<string | null>(null)

const liveEvents = ref<BrainStreamFrame[]>([])

const selectedEvent = ref<BrainEvent | null>(null)
const why = ref<BrainWhyResponse | null>(null)
const timeline = ref<LlmCallTimelineResponse | null>(null)
const drillLoading = ref(false)
const drillError = ref<string | null>(null)

function handleStreamMessage(event: MessageEvent): void {
  try {
    const raw: unknown = JSON.parse(event.data as string)
    const frame = parseOrThrow('/brain-stream', brainStreamFrameSchema, raw)
    liveEvents.value = [frame, ...liveEvents.value].slice(0, 100)
  } catch {
    // ignore malformed frames — the stream keeps flowing
  }
}

const stream = useEventSource('/brain-stream', {
  onMessage: handleStreamMessage,
  onError: () => {
    // no fallback polling for brain — history is a static snapshot
  }
})

async function openDrill(event: BrainEvent): Promise<void> {
  if (!event.sessionId || !event.eventId) return
  selectedEvent.value = event
  drillLoading.value = true
  drillError.value = null
  why.value = null
  timeline.value = null

  const sid = encodeURIComponent(event.sessionId)
  const eid = encodeURIComponent(event.eventId)

  try {
    why.value = await api.get(`/brain/why/${sid}/${eid}`, brainWhyResponseSchema)
  } catch (err: unknown) {
    drillError.value = err instanceof Error ? err.message : String(err)
  }

  try {
    timeline.value = await api.get(`/llm-call-timeline/${eid}`, llmCallTimelineResponseSchema)
  } catch (err: unknown) {
    if (!drillError.value) {
      drillError.value = err instanceof Error ? err.message : String(err)
    }
  }

  drillLoading.value = false
}

onMounted(async () => {
  try {
    history.value = await api.get('/brain-history', brainHistoryResponseSchema)
  } catch (err: unknown) {
    loadError.value = err instanceof Error ? err.message : String(err)
  }
  stream.connect()
})

// ---- narrowing helpers (no `any` — discriminated via `'narration' in w`) ----
const whyNarration = computed<string | null>(() => {
  const w = why.value
  if (w && 'narration' in w) return w.narration
  return null
})

const whyAnomaly = computed<boolean | null>(() => {
  const w = why.value
  if (w && 'narration' in w) return w.anomaly ?? null
  return null
})

function fmtTokens(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`
  return String(n)
}

function fmtCost(c: number | null | undefined): string {
  if (c === null || c === undefined) return '—'
  return `$${c.toFixed(4)}`
}

function riskDot(level: string | null | undefined): string {
  if (level === 'high') return 'bg-red-500'
  if (level === 'medium') return 'bg-yellow-500'
  if (level === 'low') return 'bg-green-500'
  return 'bg-gray-400'
}

function streamTypeDot(type: string | null | undefined): string {
  switch (type) {
    case 'THINK':
      return 'bg-cyan-500'
    case 'READ':
      return 'bg-amber-500'
    case 'WRITE':
      return 'bg-emerald-500'
    case 'EXEC':
      return 'bg-purple-500'
    case 'AGENT':
      return 'bg-pink-500'
    default:
      return 'bg-gray-500'
  }
}
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Brain</h1>
      <p class="text-muted">
        Session turns and live agent activity. Click an event to see why it
        happened and its LLM-call timeline.
      </p>
    </div>

    <div v-if="loadError" class="rounded-lg border border-red-500 p-4 text-sm text-red-500">
      {{ loadError }}
    </div>

    <!-- Live stream -->
    <div class="rounded-lg border p-4 flex flex-col gap-2">
      <div class="font-medium">Live activity (SSE)</div>
      <div class="max-h-56 overflow-y-auto flex flex-col gap-1">
        <div
          v-for="(ev, i) in liveEvents"
          :key="i"
          class="flex items-start gap-2 text-sm border-b border-gray-100 dark:border-gray-800 py-1"
        >
          <span class="h-2 w-2 mt-1.5 shrink-0 rounded-full" :class="streamTypeDot(ev.type)" />
          <span class="shrink-0 font-mono text-xs text-muted">{{ ev.time?.slice(11, 19) }}</span>
          <span class="shrink-0 font-semibold text-xs">{{ ev.type }}</span>
          <span class="shrink-0 font-mono text-xs text-muted">{{ ev.sourceLabel }}</span>
          <span class="min-w-0 break-all">{{ ev.detail }}</span>
        </div>
        <div v-if="liveEvents.length === 0" class="text-sm text-muted">
          Waiting for brain activity…
        </div>
      </div>
    </div>

    <div class="grid grid-cols-1 lg:grid-cols-3 gap-4 items-start">
      <!-- History list -->
      <div class="lg:col-span-2 rounded-lg border p-4 flex flex-col gap-2">
        <div class="font-medium">
          History
          <span class="text-xs text-muted font-normal">
            — {{ history?.count ?? 0 }} events
            <template v-if="history?.capped_at_24h">(capped at 24h)</template>
          </span>
        </div>
        <div class="flex flex-col gap-1 max-h-[36rem] overflow-y-auto">
          <button
            v-for="ev in history?.events ?? []"
            :key="ev.eventId"
            class="text-left flex items-center gap-2 text-sm py-1.5 px-2 rounded-md hover:bg-gray-50 dark:hover:bg-gray-900"
            :class="selectedEvent?.eventId === ev.eventId ? 'bg-gray-100 dark:bg-gray-800' : ''"
            type="button"
            @click="openDrill(ev)"
          >
            <span class="h-2 w-2 shrink-0 rounded-full" :class="riskDot(ev.risk?.risk_level)" />
            <span class="shrink-0 font-mono text-xs text-muted">{{ ev.time?.slice(11, 19) }}</span>
            <span class="shrink-0 text-xs font-semibold">{{ ev.type }}</span>
            <span class="shrink-0 font-mono text-xs text-muted">{{ ev.agentId }}</span>
            <span class="min-w-0 truncate text-muted">{{ ev.detail }}</span>
            <span class="ml-auto shrink-0 text-xs text-muted">
              {{ fmtTokens(ev.tokens) }} · {{ fmtCost(ev.cost) }}
            </span>
          </button>
          <div v-if="!(history?.events?.length)" class="text-sm text-muted">
            No brain events yet.
          </div>
        </div>
      </div>

      <!-- Drill-in -->
      <div class="rounded-lg border p-4 flex flex-col gap-3">
        <div class="font-medium">Drill-in</div>

        <div v-if="!selectedEvent" class="text-sm text-muted">
          Select an event to inspect its context and LLM-call timeline.
        </div>

        <template v-else>
          <div class="text-sm">
            <div class="font-mono text-xs text-muted">{{ selectedEvent.sessionId }}</div>
            <div class="font-medium">{{ selectedEvent.type }}</div>
            <div class="text-muted">{{ selectedEvent.detail }}</div>
          </div>

          <div v-if="drillLoading" class="text-sm text-muted">Loading…</div>
          <div v-if="drillError" class="text-sm text-red-500">{{ drillError }}</div>

          <!-- Why -->
          <div v-if="whyNarration" class="flex flex-col gap-1">
            <div class="text-xs text-muted uppercase tracking-wide">Why</div>
            <p class="text-sm">{{ whyNarration }}</p>
            <span
              v-if="whyAnomaly"
              class="text-xs rounded-full bg-red-500 text-white px-2 py-0.5 self-start"
            >
              anomaly
            </span>
          </div>

          <!-- Timeline -->
          <div v-if="timeline?.phases?.length" class="flex flex-col gap-2">
            <div class="text-xs text-muted uppercase tracking-wide">
              LLM call timeline
              <span v-if="timeline.reasoning" class="text-muted">· reasoning</span>
            </div>
            <div class="flex flex-col gap-1.5">
              <div
                v-for="phase in timeline.phases"
                :key="`${phase.phase}-${phase.ms}`"
                class="flex items-center gap-2 text-sm"
              >
                <span class="shrink-0 font-mono text-xs text-muted">{{ phase.ms }}ms</span>
                <span class="min-w-0 truncate">{{ phase.phase }}</span>
                <span
                  v-if="phase.tokens !== null && phase.tokens !== undefined"
                  class="ml-auto shrink-0 text-xs text-muted"
                >
                  {{ fmtTokens(phase.tokens) }} tok
                </span>
                <span
                  v-if="phase.estimated"
                  class="shrink-0 text-xs text-muted"
                >
                  (est.)
                </span>
              </div>
            </div>
          </div>
        </template>
      </div>
    </div>
  </div>
</template>
