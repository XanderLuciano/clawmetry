<script setup lang="ts">
import {
  healthResponseSchema,
  type HealthResponse
} from '~/schemas/health'
import {
  overviewActivityTodaySchema,
  overviewActivityHeatmapResponseSchema,
  overviewResponseSchema,
  overviewTimelineResponseSchema,
  type OverviewActivityToday,
  type OverviewActivityHeatmapResponse,
  type OverviewResponse,
  type OverviewTimelineResponse
} from '~/schemas/overview'

type CheckStatus = 'checking' | 'connected' | 'error'

const health = ref<HealthResponse | null>(null)
const healthStatus = ref<CheckStatus>('checking')
const healthError = ref<string | null>(null)

const overview = ref<OverviewResponse | null>(null)
const timeline = ref<OverviewTimelineResponse | null>(null)
const activityToday = ref<OverviewActivityToday | null>(null)
const heatmap = ref<OverviewActivityHeatmapResponse | null>(null)

const loadError = ref<string | null>(null)

onMounted(async () => {
  const api = useApi()

  // Health check (secondary) — resolves independently so it never blocks the
  // richer overview panels.
  void api
    .get('/health', healthResponseSchema)
    .then((data) => {
      health.value = data
      healthStatus.value = 'connected'
    })
    .catch((err: unknown) => {
      healthStatus.value = 'error'
      healthError.value = err instanceof Error ? err.message : String(err)
    })

  try {
    const [ov, tl, at, hm] = await Promise.all([
      api.get('/overview', overviewResponseSchema),
      api.get('/timeline', overviewTimelineResponseSchema),
      api.get('/activity-today', overviewActivityTodaySchema),
      api.get('/activity-heatmap', overviewActivityHeatmapResponseSchema)
    ])
    overview.value = ov
    timeline.value = tl
    activityToday.value = at
    heatmap.value = hm
  } catch (err: unknown) {
    loadError.value = err instanceof Error ? err.message : String(err)
  }
})

// ---- health card helpers ----
const statusIcon = computed<string>(() => {
  if (healthStatus.value === 'connected') return '●'
  if (healthStatus.value === 'error') return '✕'
  return '…'
})

const statusBorder = computed<string>(() => {
  if (healthStatus.value === 'connected') return 'border-green-500'
  if (healthStatus.value === 'error') return 'border-red-500'
  return 'border-gray-300 dark:border-gray-600'
})

const healthyCount = computed<number>(
  () => health.value?.checks.filter((c) => c.status === 'healthy').length ?? 0
)

function dotClass(color: string | null | undefined): string {
  if (color === 'green') return 'bg-green-500'
  if (color === 'yellow') return 'bg-yellow-500'
  if (color === 'red') return 'bg-red-500'
  return 'bg-gray-400'
}

// ---- formatting helpers ----
function fmt(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  return n.toLocaleString()
}

function fmtTokens(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`
  return String(n)
}

function fmtBytes(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  if (n >= 1_048_576) return `${(n / 1_048_576).toFixed(1)} MB`
  if (n >= 1_024) return `${(n / 1_024).toFixed(1)} KB`
  return `${n} B`
}

function fmtPct(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  return `${(n * 100).toFixed(0)}%`
}

function systemDot(color: string | null | undefined): string {
  if (color === 'green') return 'bg-green-500'
  if (color === 'yellow') return 'bg-yellow-500'
  if (color === 'red') return 'bg-red-500'
  return 'bg-gray-400'
}

// ---- timeline bars ----
const timelineMax = computed<number>(() => {
  const days = timeline.value?.days ?? []
  if (days.length === 0) return 0
  return Math.max(...days.map((d) => d.events ?? 0), 1)
})

// ---- heatmap intensity ----
const heatmapMaxTokens = computed<number>(() => {
  const days = heatmap.value?.days ?? []
  if (days.length === 0) return 0
  return Math.max(...days.map((d) => d.tokens ?? 0), 1)
})

function heatmapClass(tokens: number | null | undefined): string {
  const t = tokens ?? 0
  const max = heatmapMaxTokens.value
  if (t <= 0 || max <= 0) return 'bg-gray-100 dark:bg-gray-800'
  const ratio = t / max
  if (ratio > 0.66) return 'bg-red-500'
  if (ratio > 0.33) return 'bg-red-400'
  return 'bg-red-200 dark:bg-red-900'
}

// ---- stat cards ----
interface Stat {
  label: string
  value: string
  sub?: string
}

const stats = computed<Stat[]>(() => {
  const o = overview.value
  return [
    {
      label: 'Active sessions',
      value: fmt(o?.activeSessions),
      sub: `${fmt(o?.sessionCount)} total`
    },
    { label: 'Model', value: o?.model ?? '—', sub: o?.provider ?? '' },
    {
      label: 'Context window',
      value: `${fmtTokens(o?.currentContextTokens)} / ${fmtTokens(o?.contextWindow)}`,
      sub: `${fmt(o?.skillHeaderTokens)} skill header tokens`
    },
    { label: 'Main session', value: fmtTokens(o?.mainTokens) + ' tok', sub: 'tokens this session' },
    { label: 'Memory', value: `${fmt(o?.memoryCount)} files`, sub: fmtBytes(o?.memorySize) },
    {
      label: 'Crons',
      value: `${fmt(o?.cronEnabled)} on / ${fmt(o?.cronDisabled)} off`,
      sub: `${fmt(o?.cronCount)} total`
    },
    {
      label: 'Autonomy',
      value: fmtPct(o?.autonomy?.autonomy_ratio),
      sub: `${fmt(o?.autonomy?.sample_size_7d)} samples (7d)`
    },
    {
      label: 'Heartbeat',
      value: o?.heartbeat?.status ?? '—',
      sub: o?.heartbeat?.expected_cadence_seconds
        ? `every ${o.heartbeat.expected_cadence_seconds}s`
        : undefined
    }
  ]
})
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Overview</h1>
      <p class="text-muted">
        Live trace of the local OpenClaw node — sessions, model, context and
        today's activity.
      </p>
    </div>

    <div v-if="loadError" class="rounded-lg border border-red-500 p-4 text-sm text-red-500">
      Failed to load overview: {{ loadError }}
    </div>

    <!-- Stat grid -->
    <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
      <div
        v-for="s in stats"
        :key="s.label"
        class="rounded-lg border p-4 flex flex-col gap-0.5"
      >
        <div class="text-xs text-muted uppercase tracking-wide">{{ s.label }}</div>
        <div class="text-xl font-semibold leading-tight">{{ s.value }}</div>
        <div v-if="s.sub" class="text-xs text-muted">{{ s.sub }}</div>
      </div>
    </div>

    <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <!-- Infra -->
      <div class="rounded-lg border p-4 flex flex-col gap-3">
        <div class="font-medium">Infra</div>
        <dl v-if="overview?.infra" class="grid grid-cols-2 gap-x-4 gap-y-1 text-sm">
          <div>
            <dt class="text-xs text-muted">Machine</dt>
            <dd>{{ overview.infra.machine ?? '—' }}</dd>
          </div>
          <div>
            <dt class="text-xs text-muted">Network</dt>
            <dd>{{ overview.infra.network ?? '—' }}</dd>
          </div>
          <div>
            <dt class="text-xs text-muted">Runtime</dt>
            <dd class="truncate">{{ overview.infra.runtime ?? '—' }}</dd>
          </div>
          <div>
            <dt class="text-xs text-muted">Storage</dt>
            <dd>{{ overview.infra.storage ?? '—' }}</dd>
          </div>
          <div>
            <dt class="text-xs text-muted">User</dt>
            <dd>{{ overview.infra.userName ?? '—' }}</dd>
          </div>
          <div>
            <dt class="text-xs text-muted">Updated</dt>
            <dd class="truncate">{{ overview.mainSessionUpdated ?? '—' }}</dd>
          </div>
        </dl>

        <div class="border-t pt-3 flex flex-col gap-1.5">
          <div
            v-for="row in overview?.system ?? []"
            :key="row[0]"
            class="flex items-center gap-2 text-sm"
          >
            <span class="h-2 w-2 shrink-0 rounded-full" :class="systemDot(row[2])" />
            <span class="font-mono text-xs">{{ row[0] }}</span>
            <span class="text-muted">{{ row[1] }}</span>
          </div>
        </div>
      </div>

      <!-- Activity today -->
      <div class="rounded-lg border p-4 flex flex-col gap-3">
        <div class="font-medium">Today's activity</div>
        <div class="grid grid-cols-2 gap-2 text-sm">
          <div class="rounded-md bg-gray-50 dark:bg-gray-900 p-3">
            <div class="text-2xl font-semibold">{{ fmt(activityToday?.tool_calls_today) }}</div>
            <div class="text-xs text-muted">Tool calls</div>
          </div>
          <div class="rounded-md bg-gray-50 dark:bg-gray-900 p-3">
            <div class="text-2xl font-semibold">{{ fmt(activityToday?.exec_calls_today) }}</div>
            <div class="text-xs text-muted">Exec calls</div>
          </div>
          <div class="rounded-md bg-gray-50 dark:bg-gray-900 p-3">
            <div class="text-2xl font-semibold">{{ fmt(activityToday?.browser_actions_today) }}</div>
            <div class="text-xs text-muted">Browser actions</div>
          </div>
          <div class="rounded-md bg-gray-50 dark:bg-gray-900 p-3">
            <div class="text-2xl font-semibold">{{ fmt(activityToday?.messages_today) }}</div>
            <div class="text-xs text-muted">Messages</div>
          </div>
          <div class="rounded-md bg-gray-50 dark:bg-gray-900 p-3 col-span-2">
            <div class="text-2xl font-semibold">{{ fmt(activityToday?.unique_tools_today) }}</div>
            <div class="text-xs text-muted">Unique tools</div>
          </div>
        </div>

        <!-- Timeline -->
        <div class="border-t pt-3">
          <div class="text-xs text-muted uppercase tracking-wide mb-2">
            Activity (7 days)
          </div>
          <div class="flex items-end gap-1 h-24">
            <div
              v-for="day in timeline?.days ?? []"
              :key="day.date"
              class="flex-1 flex flex-col items-center gap-1 min-w-0"
            >
              <div
                class="w-full rounded-sm bg-red-500"
                :style="{ height: `${Math.max(4, ((day.events ?? 0) / timelineMax) * 100)}%` }"
                :title="`${day.label}: ${day.events ?? 0} events`"
              />
            </div>
          </div>
          <div class="flex gap-1 mt-1">
            <div
              v-for="day in timeline?.days ?? []"
              :key="day.date"
              class="flex-1 text-center text-[10px] text-muted truncate min-w-0"
            >
              {{ day.label?.slice(0, 3) }}
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Heatmap -->
    <div class="rounded-lg border p-4 flex flex-col gap-3">
      <div class="font-medium">Cost / token heatmap (30 days)</div>
      <div class="grid grid-cols-10 gap-1">
        <div
          v-for="day in heatmap?.days ?? []"
          :key="day.date"
          class="h-8 rounded-sm"
          :class="heatmapClass(day.tokens)"
          :title="`${day.label}: ${day.sessions ?? 0} sessions · ${fmtTokens(day.tokens)} tokens · $${(day.cost ?? 0).toFixed(4)}`"
        />
      </div>
      <div class="text-xs text-muted">
        Brightness tracks tokens per day (0 → {{ fmtTokens(heatmapMaxTokens) }}).
      </div>
    </div>

    <!-- Health check (secondary) -->
    <div class="rounded-lg border p-4 flex flex-col gap-2 max-w-2xl" :class="statusBorder">
      <div class="flex items-center gap-3">
        <span class="text-2xl leading-none" aria-hidden="true">{{ statusIcon }}</span>
        <div class="min-w-0">
          <div class="font-medium">Health check</div>
          <div class="text-sm text-muted">
            <template v-if="healthStatus === 'checking'">Checking /api/health…</template>
            <template v-else-if="healthStatus === 'connected'">
              {{ healthyCount }}/{{ health?.checks.length }} checks healthy
            </template>
            <template v-else>Unreachable — {{ healthError }}</template>
          </div>
        </div>
      </div>

      <div v-if="health && health.checks.length" class="flex flex-col gap-1.5">
        <div
          v-for="check in health.checks"
          :key="check.id"
          class="flex items-center gap-2 text-sm"
        >
          <span class="h-2 w-2 shrink-0 rounded-full" :class="dotClass(check.color)" />
          <span class="font-mono text-xs">{{ check.id }}</span>
          <span class="text-muted">{{ check.status }}</span>
          <span class="text-muted truncate">{{ check.detail }}</span>
        </div>
      </div>
    </div>
  </div>
</template>
