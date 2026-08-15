<script setup lang="ts">
import { parseOrThrow } from '~/composables/useApi'
import {
  flowLanesResponseSchema,
  flowResponseSchema,
  flowRunsResponseSchema,
  logStreamFrameSchema,
  type FlowLanesResponse,
  type FlowResponse,
  type FlowRunsResponse
} from '~/schemas/flow'

const api = useApi()

const flowEvents = ref<FlowResponse | null>(null)
const runs = ref<FlowRunsResponse | null>(null)
const lanes = ref<FlowLanesResponse | null>(null)
const loadError = ref<string | null>(null)

interface LogEntry {
  time: string | null
  level: string | null
  message: string
}

const liveLogs = ref<LogEntry[]>([])

function parseLogLine(line: string): LogEntry {
  let time: string | null = null
  let level: string | null = null
  let message = line
  try {
    const parsed: unknown = JSON.parse(line)
    if (parsed !== null && typeof parsed === 'object') {
      const rec = parsed as Record<string, unknown>
      if (typeof rec.time === 'string') time = rec.time
      if (typeof rec.message === 'string') message = rec.message
      const meta: unknown = rec._meta
      if (meta !== null && typeof meta === 'object') {
        const metaRec = meta as Record<string, unknown>
        if (typeof metaRec.logLevelName === 'string') level = metaRec.logLevelName
      }
    }
  } catch {
    // non-JSON line — keep the raw string
  }
  return { time, level, message }
}

function handleStreamMessage(event: MessageEvent): void {
  try {
    const raw: unknown = JSON.parse(event.data as string)
    const frame = parseOrThrow('/logs-stream', logStreamFrameSchema, raw)
    liveLogs.value = [parseLogLine(frame.line), ...liveLogs.value].slice(0, 120)
  } catch {
    // ignore malformed / non-JSON frames — the stream keeps flowing
  }
}

const stream = useEventSource('/logs-stream', {
  onMessage: handleStreamMessage,
  onError: () => {
    // SSE failed — the 3s polling fallback below keeps the flow data fresh.
  }
})

// 3s polling fallback — refreshes the flow snapshot when SSE is down or as a
// steady backstop for the events list.
const flowPoll = usePolling(
  () => api.get('/flow', flowResponseSchema),
  3000,
  {
    onError: (err: unknown) => {
      loadError.value = err instanceof Error ? err.message : String(err)
    }
  }
)

async function loadStatic(): Promise<void> {
  try {
    const [ev, r, l] = await Promise.all([
      api.get('/flow-events', flowResponseSchema),
      api.get('/flow/runs', flowRunsResponseSchema),
      api.get('/flow/lanes', flowLanesResponseSchema)
    ])
    // `/api/flow` itself is polled live via `flowPoll`; `/api/flow-events` is
    // the one-shot snapshot kept here as an immediate/fallback render source.
    flowEvents.value = ev
    runs.value = r
    lanes.value = l
  } catch (err: unknown) {
    loadError.value = err instanceof Error ? err.message : String(err)
  }
}

onMounted(() => {
  void loadStatic()
  stream.connect()
  flowPoll.start()
})

const streamStatusLabel = computed<string>(() => {
  switch (stream.status.value) {
    case 'open':
      return 'live'
    case 'connecting':
      return 'connecting…'
    case 'error':
      return 'stream error (polling fallback)'
    case 'closed':
      return 'closed'
    default:
      return 'idle'
  }
})

const streamStatusDot = computed<string>(() => {
  if (stream.status.value === 'open') return 'bg-green-500'
  if (stream.status.value === 'connecting') return 'bg-yellow-500'
  if (stream.status.value === 'error') return 'bg-red-500'
  return 'bg-gray-400'
})

function fmtTokens(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`
  return String(n)
}

function fmtDuration(s: number | null | undefined): string {
  if (s === null || s === undefined) return '—'
  if (s < 60) return `${s.toFixed(0)}s`
  if (s < 3600) return `${(s / 60).toFixed(1)}m`
  return `${(s / 3600).toFixed(1)}h`
}

function fmtCost(c: number | null | undefined): string {
  if (c === null || c === undefined) return '—'
  return `$${c.toFixed(4)}`
}

function eventBadge(type: string | null | undefined): string {
  if (type === 'msg_in') return 'bg-blue-500'
  if (type === 'msg_out') return 'bg-purple-500'
  if (type === 'tool_call') return 'bg-amber-500'
  if (type === 'tool_result') return 'bg-emerald-500'
  return 'bg-gray-500'
}
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div class="flex items-center gap-3">
      <div>
        <h1 class="text-2xl font-bold mb-1">Flow</h1>
        <p class="text-muted">Live session lanes, runs and message flow.</p>
      </div>
      <div class="ml-auto flex items-center gap-2 text-sm text-muted">
        <span class="h-2 w-2 rounded-full" :class="streamStatusDot" />
        {{ streamStatusLabel }}
      </div>
    </div>

    <div v-if="loadError" class="rounded-lg border border-red-500 p-4 text-sm text-red-500">
      {{ loadError }}
    </div>

    <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <!-- Lanes -->
      <div class="rounded-lg border p-4 flex flex-col gap-2">
        <div class="font-medium">Active lanes</div>
        <div class="flex flex-col gap-1.5">
          <div
            v-for="lane in lanes?.lanes ?? []"
            :key="lane.session_id"
            class="flex items-center gap-2 text-sm"
          >
            <span
              class="h-2 w-2 shrink-0 rounded-full"
              :class="lane.status === 'active' ? 'bg-green-500' : 'bg-gray-400'"
            />
            <span class="font-mono text-xs">{{ lane.session_short }}</span>
            <span class="text-muted">{{ lane.channel }}</span>
            <span class="ml-auto text-muted">{{ lane.event_count }} events</span>
          </div>
          <div v-if="!(lanes?.lanes?.length)" class="text-sm text-muted">
            No active lanes.
          </div>
        </div>
      </div>

      <!-- Live log stream -->
      <div class="rounded-lg border p-4 flex flex-col gap-2">
        <div class="font-medium">Live logs (SSE)</div>
        <div class="max-h-72 overflow-y-auto flex flex-col gap-1 font-mono text-xs">
          <div
            v-for="(log, i) in liveLogs"
            :key="i"
            class="flex gap-2 border-b border-gray-100 dark:border-gray-800 py-1"
          >
            <span class="shrink-0 text-muted">{{ log.time ? log.time.slice(11, 19) : '—' }}</span>
            <span v-if="log.level" class="shrink-0 uppercase text-muted">{{ log.level }}</span>
            <span class="min-w-0 break-all">{{ log.message }}</span>
          </div>
          <div v-if="liveLogs.length === 0" class="text-muted">Waiting for log frames…</div>
        </div>
      </div>
    </div>

    <!-- Flow events -->
    <div class="rounded-lg border p-4 flex flex-col gap-2">
      <div class="font-medium">
        Message flow
        <span class="text-xs text-muted font-normal">
          — {{ flowPoll.data?.events.length ?? 0 }} recent events
        </span>
      </div>
      <div class="flex flex-col gap-1 max-h-96 overflow-y-auto">
        <div
          v-for="ev in flowPoll.data?.events ?? flowEvents?.events ?? []"
          :key="`${ev.session_id}-${ev.ts}`"
          class="flex items-center gap-2 text-sm"
        >
          <span class="h-2 w-2 shrink-0 rounded-full" :class="eventBadge(ev.type)" />
          <span class="font-mono text-xs">{{ ev.type }}</span>
          <span class="font-mono text-xs text-muted truncate">{{ ev.session_id }}</span>
          <span class="ml-auto text-xs text-muted">{{ ev.ts?.slice(11, 19) }}</span>
        </div>
        <div v-if="!(flowPoll.data?.events?.length ?? flowEvents?.events?.length)" class="text-sm text-muted">
          No flow events yet.
        </div>
      </div>
    </div>

    <!-- Runs -->
    <div class="rounded-lg border p-4 flex flex-col gap-2">
      <div class="font-medium">Runs (24h)</div>
      <div class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-xs text-muted uppercase">
              <th class="pr-3 py-1">Session</th>
              <th class="pr-3 py-1">Agent</th>
              <th class="pr-3 py-1">Model</th>
              <th class="pr-3 py-1 text-right">Duration</th>
              <th class="pr-3 py-1 text-right">Tokens</th>
              <th class="pr-3 py-1 text-right">Cost</th>
              <th class="py-1">Status</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="run in runs?.runs ?? []"
              :key="`${run.session_id}-${run.started_at}`"
              class="border-t border-gray-100 dark:border-gray-800"
            >
              <td class="pr-3 py-1.5 font-mono text-xs truncate">{{ run.session_id }}</td>
              <td class="pr-3 py-1.5">{{ run.agent_id }}</td>
              <td class="pr-3 py-1.5 text-muted truncate">{{ run.models?.join(', ') }}</td>
              <td class="pr-3 py-1.5 text-right">{{ fmtDuration(run.duration_seconds) }}</td>
              <td class="pr-3 py-1.5 text-right">{{ fmtTokens(run.token_count) }}</td>
              <td class="pr-3 py-1.5 text-right">{{ fmtCost(run.total_cost) }}</td>
              <td class="py-1.5">{{ run.status }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>
