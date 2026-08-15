<script setup lang="ts">
import { z } from 'zod'
import { useApi, parseOrThrow } from '~/composables/useApi'
import {
  cronsResponseSchema,
  cronHealthSummaryResponseSchema,
  cronRunsResponseSchema,
  cronRunLogResponseSchema,
  cronCommandResponseSchema,
  cronCreateInputSchema,
  cronUpdateInputSchema,
  cronToggleInputSchema,
  cronIdInputSchema,
  type CronsResponse,
  type CronHealthSummaryResponse,
  type CronRunsResponse,
  type CronRunLogResponse,
  type CronCommandResponse,
  type CronJob,
  type CronRunRecord
} from '~/schemas/crons'

const { apiBase, get } = useApi()

const jobs = ref<CronsResponse | null>(null)
const healthSummary = ref<CronHealthSummaryResponse | null>(null)
const loading = ref(true)
const errorMessage = ref<string | null>(null)

// Per-action busy state (job id → label) so buttons disable individually.
const busyKey = ref<string | null>(null)
const flash = ref<{ kind: 'ok' | 'err'; text: string } | null>(null)

function showFlash(kind: 'ok' | 'err', text: string): void {
  flash.value = { kind, text }
  window.setTimeout(() => {
    if (flash.value?.text === text) flash.value = null
  }, 4000)
}

/**
 * POST a JSON body and parse the response through a Zod schema. Uses
 * `ignoreResponseError` so the backend's non-2xx JSON error bodies
 * ({ok:false,error} / {error}) are parsed and surfaced instead of throwing.
 */
async function postJson<S extends z.ZodType>(
  path: string,
  schema: S,
  body: unknown
): Promise<z.infer<S>> {
  const raw: unknown = await $fetch<unknown>(path, {
    baseURL: apiBase,
    method: 'POST',
    body,
    ignoreResponseError: true
  })
  return parseOrThrow(path, schema, raw)
}

async function loadJobs(): Promise<void> {
  try {
    jobs.value = await get('/crons', cronsResponseSchema)
    errorMessage.value = null
  } catch (err: unknown) {
    errorMessage.value = err instanceof Error ? err.message : String(err)
  }
}

async function loadHealth(): Promise<void> {
  try {
    healthSummary.value = await get('/cron/health-summary', cronHealthSummaryResponseSchema)
  } catch (err: unknown) {
    // Health summary is auxiliary; a failure shouldn't blank the jobs table.
    healthSummary.value = null
  }
}

onMounted(async () => {
  loading.value = true
  await Promise.all([loadJobs(), loadHealth()])
  loading.value = false
})

// ── Schedule / time formatting ──────────────────────────────────────────────
function scheduleText(sched: CronJob['schedule']): string {
  if (!sched) return '—'
  if (sched.kind === 'at') return `At ${sched.at ?? ''}`
  if (sched.kind === 'cron') {
    const tz = sched.tz ? ` (${sched.tz})` : ''
    return `${sched.expr ?? ''}${tz}`
  }
  if (sched.kind === 'every' || sched.kind === 'interval') {
    if (sched.everyMs) return `Every ${sched.everyMs}ms`
    return `Every ${sched.expr ?? ''}`
  }
  return sched.kind ?? '—'
}

function fmtMs(ms: number | null | undefined): string {
  if (!ms) return '—'
  const d = new Date(ms)
  if (Number.isNaN(d.getTime())) return '—'
  return d.toLocaleString()
}

function healthColor(health: string | null | undefined): string {
  switch (health) {
    case 'ok':
      return 'bg-green-500'
    case 'warning':
      return 'bg-yellow-500'
    case 'error':
      return 'bg-red-500'
    case 'silent':
      return 'bg-slate-400'
    case 'disabled':
      return 'bg-gray-300 dark:bg-gray-600'
    default:
      return 'bg-gray-400'
  }
}

function lastStatusColor(status: string | null | undefined): string {
  if (status === 'error' || status === 'failed') return 'text-red-500'
  if (status === 'pending') return 'text-muted'
  return 'text-green-600 dark:text-green-400'
}

// ── Control actions ─────────────────────────────────────────────────────────
async function runJob(jobId: string): Promise<void> {
  const input = cronIdInputSchema.safeParse({ jobId })
  if (!input.success) {
    showFlash('err', 'Invalid job id')
    return
  }
  busyKey.value = `run:${jobId}`
  try {
    const res = await postJson('/cron/run', cronCommandResponseSchema, input.data)
    handleCommand(res, 'Job triggered')
  } catch (err: unknown) {
    showFlash('err', err instanceof Error ? err.message : 'Request failed')
  } finally {
    busyKey.value = null
  }
}

async function toggleJob(job: CronJob, enabled: boolean): Promise<void> {
  if (!job.id) return
  const input = cronToggleInputSchema.safeParse({ jobId: job.id, enabled })
  if (!input.success) {
    showFlash('err', 'Invalid toggle input')
    return
  }
  busyKey.value = `toggle:${job.id}`
  try {
    const res = await postJson('/cron/toggle', cronCommandResponseSchema, input.data)
    handleCommand(res, enabled ? 'Job enabled' : 'Job disabled')
  } catch (err: unknown) {
    showFlash('err', err instanceof Error ? err.message : 'Request failed')
  } finally {
    busyKey.value = null
  }
}

async function killJob(jobId: string): Promise<void> {
  const input = cronIdInputSchema.safeParse({ jobId })
  if (!input.success) {
    showFlash('err', 'Invalid job id')
    return
  }
  busyKey.value = `kill:${jobId}`
  try {
    // The kill route is path-parameterised: POST /api/cron/<id>/kill.
    const res = await postJson(
      `/cron/${input.data.jobId}/kill`,
      cronCommandResponseSchema,
      {}
    )
    handleCommand(res, 'Job killed')
  } catch (err: unknown) {
    showFlash('err', err instanceof Error ? err.message : 'Request failed')
  } finally {
    busyKey.value = null
  }
}

async function deleteJob(jobId: string): Promise<void> {
  const input = cronIdInputSchema.safeParse({ jobId })
  if (!input.success) {
    showFlash('err', 'Invalid job id')
    return
  }
  if (!window.confirm('Delete this cron job?')) return
  busyKey.value = `delete:${jobId}`
  try {
    const res = await postJson('/cron/delete', cronCommandResponseSchema, input.data)
    handleCommand(res, 'Job deleted')
  } catch (err: unknown) {
    showFlash('err', err instanceof Error ? err.message : 'Request failed')
  } finally {
    busyKey.value = null
  }
}

function handleCommand(res: CronCommandResponse, okText: string): void {
  if (res.ok) {
    showFlash('ok', res.message ?? okText)
    void Promise.all([loadJobs(), loadHealth()])
  } else {
    showFlash('err', res.error ?? 'Command failed')
    if (res.scope_pending) showFlash('err', 'Approve the device pairing, then retry')
  }
}

// ── Create / edit form ──────────────────────────────────────────────────────
type ScheduleKind = 'cron' | 'every' | 'at'

interface EditorState {
  open: boolean
  mode: 'create' | 'edit'
  jobId: string
  name: string
  kind: ScheduleKind
  expr: string
  tz: string
  everyMs: string
  interval: string
  at: string
  enabled: boolean
  prompt: string
  channel: string
  model: string
  description: string
}

const editor = ref<EditorState>({
  open: false,
  mode: 'create',
  jobId: '',
  name: '',
  kind: 'cron',
  expr: '',
  tz: '',
  everyMs: '',
  interval: '',
  at: '',
  enabled: true,
  prompt: '',
  channel: '',
  model: '',
  description: ''
})

function openCreate(): void {
  editor.value = {
    open: true,
    mode: 'create',
    jobId: '',
    name: '',
    kind: 'cron',
    expr: '',
    tz: '',
    everyMs: '',
    interval: '',
    at: '',
    enabled: true,
    prompt: '',
    channel: '',
    model: '',
    description: ''
  }
}

function openEdit(job: CronJob): void {
  if (!job.id) return
  const sched = job.schedule ?? null
  const rawKind = sched?.kind
  const kind: ScheduleKind =
    rawKind === 'at'
      ? 'at'
      : rawKind === 'every' || rawKind === 'interval'
        ? 'every'
        : 'cron'
  editor.value = {
    open: true,
    mode: 'edit',
    jobId: job.id,
    name: job.name ?? '',
    kind,
    expr: sched?.expr ?? '',
    tz: sched?.tz ?? '',
    everyMs: sched?.everyMs ? String(sched.everyMs) : '',
    interval: '',
    at: sched?.at ?? '',
    enabled: job.enabled ?? true,
    prompt: job.task ?? '',
    channel: '',
    model: '',
    description: ''
  }
}

function buildSchedule(): Record<string, unknown> {
  if (editor.value.kind === 'cron') {
    return { kind: 'cron', expr: editor.value.expr, tz: editor.value.tz || null }
  }
  if (editor.value.kind === 'every') {
    const everyMs = editor.value.everyMs ? Number(editor.value.everyMs) : null
    return {
      kind: 'every',
      interval: editor.value.interval || null,
      everyMs: everyMs && !Number.isNaN(everyMs) ? everyMs : null
    }
  }
  return { kind: 'at', at: editor.value.at || null }
}

async function submitEditor(): Promise<void> {
  const schedule = buildSchedule()
  if (editor.value.mode === 'create') {
    const parsed = cronCreateInputSchema.safeParse({
      name: editor.value.name,
      schedule,
      enabled: editor.value.enabled,
      prompt: editor.value.prompt || null,
      channel: editor.value.channel || null,
      model: editor.value.model || null,
      description: editor.value.description || null
    })
    if (!parsed.success) {
      showFlash('err', firstIssue(parsed.error))
      return
    }
    busyKey.value = 'editor'
    try {
      const res = await postJson('/cron/create', cronCommandResponseSchema, parsed.data)
      if (res.ok) {
        editor.value.open = false
        showFlash('ok', res.message ?? 'Job created')
        void Promise.all([loadJobs(), loadHealth()])
      } else {
        showFlash('err', res.error ?? 'Create failed')
      }
    } finally {
      busyKey.value = null
    }
  } else {
    const parsed = cronUpdateInputSchema.safeParse({
      jobId: editor.value.jobId,
      patch: {
        name: editor.value.name || null,
        schedule,
        enabled: editor.value.enabled,
        prompt: editor.value.prompt || null,
        channel: editor.value.channel || null,
        model: editor.value.model || null,
        description: editor.value.description || null
      }
    })
    if (!parsed.success) {
      showFlash('err', firstIssue(parsed.error))
      return
    }
    busyKey.value = 'editor'
    try {
      const res = await postJson('/cron/update', cronCommandResponseSchema, parsed.data)
      if (res.ok) {
        editor.value.open = false
        showFlash('ok', res.message ?? 'Job updated')
        void Promise.all([loadJobs(), loadHealth()])
      } else {
        showFlash('err', res.error ?? 'Update failed')
      }
    } finally {
      busyKey.value = null
    }
  }
}

function firstIssue(err: z.ZodError): string {
  const first = err.issues[0]
  return first ? `${first.path.join('.') || 'input'}: ${first.message}` : 'Invalid input'
}

// ── Runs history ────────────────────────────────────────────────────────────
const runsFor = ref<string | null>(null)
const runs = ref<CronRunsResponse | null>(null)
const runsLoading = ref(false)

async function openRuns(jobId: string): Promise<void> {
  runsFor.value = jobId
  runs.value = null
  runsLoading.value = true
  try {
    runs.value = await get(`/crons/${jobId}/runs`, cronRunsResponseSchema)
  } catch (err: unknown) {
    runs.value = null
    showFlash('err', err instanceof Error ? err.message : String(err))
  } finally {
    runsLoading.value = false
  }
}

function fmtRunStatus(r: CronRunRecord): string {
  return r.status ?? 'unknown'
}

// ── Run log (session transcript) ────────────────────────────────────────────
const logOpen = ref(false)
const logSessionId = ref('')
const runLog = ref<CronRunLogResponse | null>(null)
const logLoading = ref(false)

async function openLog(sessionId?: string): Promise<void> {
  if (sessionId) logSessionId.value = sessionId
  logOpen.value = true
  runLog.value = null
  if (!logSessionId.value) return
  logLoading.value = true
  try {
    runLog.value = await get('/cron-run-log', cronRunLogResponseSchema, {
      query: { session_id: logSessionId.value }
    })
  } catch (err: unknown) {
    runLog.value = null
    showFlash('err', err instanceof Error ? err.message : String(err))
  } finally {
    logLoading.value = false
  }
}
</script>

<template>
  <div class="p-6">
    <div class="flex items-center justify-between mb-1">
      <h1 class="text-2xl font-bold">Crons</h1>
      <div class="flex items-center gap-2">
        <button
          class="rounded-lg border px-3 py-1.5 text-sm hover:bg-muted"
          :disabled="loading"
          @click="loadJobs(); loadHealth()"
        >
          Refresh
        </button>
        <button
          class="rounded-lg bg-primary-500 px-3 py-1.5 text-sm font-medium text-white hover:bg-primary-600"
          @click="openCreate()"
        >
          New cron
        </button>
      </div>
    </div>
    <p class="text-muted mb-5">Scheduled jobs and their run health on this node.</p>

    <div v-if="flash" class="mb-4 rounded-lg border p-3 text-sm" :class="flash.kind === 'ok' ? 'border-green-500 text-green-600' : 'border-red-500 text-red-600'">
      {{ flash.text }}
    </div>

    <div v-if="errorMessage" class="mb-4 rounded-lg border border-red-500 p-3 text-sm text-red-600">
      {{ errorMessage }}
    </div>

    <!-- Summary -->
    <div v-if="healthSummary?.totals" class="mb-5 flex flex-wrap gap-3">
      <div v-for="label in (['total','ok','error','silent','disabled','warning'] as const)" :key="label" class="rounded-lg border px-4 py-2">
        <div class="text-[10px] uppercase tracking-widest text-muted">{{ label }}</div>
        <div class="text-xl font-bold">{{ healthSummary.totals[label] ?? 0 }}</div>
      </div>
      <div class="rounded-lg border px-4 py-2" :class="healthSummary.hasAnomalies ? 'border-yellow-500' : ''">
        <div class="text-[10px] uppercase tracking-widest text-muted">anomalies</div>
        <div class="text-xl font-bold" :class="healthSummary.hasAnomalies ? 'text-yellow-600' : ''">
          {{ healthSummary.hasAnomalies ? 'yes' : 'no' }}
        </div>
      </div>
    </div>

    <!-- Jobs table -->
    <div class="overflow-x-auto rounded-lg border">
      <table class="w-full text-sm">
        <thead>
          <tr class="border-b text-left text-xs uppercase tracking-wider text-muted">
            <th class="px-3 py-2">Job</th>
            <th class="px-3 py-2">Schedule</th>
            <th class="px-3 py-2">Last status</th>
            <th class="px-3 py-2">Last run</th>
            <th class="px-3 py-2">Next run</th>
            <th class="px-3 py-2">Fails</th>
            <th class="px-3 py-2 text-right">Actions</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="loading" class="border-b">
            <td colspan="7" class="px-3 py-4 text-muted">Loading…</td>
          </tr>
          <tr v-else-if="!jobs || jobs.jobs.length === 0" class="border-b">
            <td colspan="7" class="px-3 py-4 text-muted">No cron jobs found.</td>
          </tr>
          <tr v-for="job in jobs?.jobs ?? []" :key="job.id" class="border-b last:border-0">
            <td class="px-3 py-2">
              <div class="font-medium">{{ job.name || job.id }}</div>
              <div class="flex items-center gap-1.5 text-xs text-muted">
                <span class="h-2 w-2 rounded-full" :class="healthColor(job.enabled ? 'ok' : 'disabled')" />
                {{ job.enabled ? 'enabled' : 'disabled' }}
                <span v-if="job.lastExitCode != null" class="ml-2">exit {{ job.lastExitCode }}</span>
              </div>
            </td>
            <td class="px-3 py-2 font-mono text-xs">{{ scheduleText(job.schedule) }}</td>
            <td class="px-3 py-2" :class="lastStatusColor(job.state?.lastStatus)">
              {{ job.state?.lastStatus ?? '—' }}
            </td>
            <td class="px-3 py-2 text-xs">{{ fmtMs(job.state?.lastRunAtMs) }}</td>
            <td class="px-3 py-2 text-xs">{{ fmtMs(job.state?.nextRunAtMs) }}</td>
            <td class="px-3 py-2 text-xs">{{ job.state?.consecutiveFailures ?? 0 }}</td>
            <td class="px-3 py-2">
              <div class="flex justify-end gap-1">
                <button class="rounded border px-2 py-1 text-xs hover:bg-muted" :disabled="busyKey === `run:${job.id}`" @click="runJob(job.id!)">Run</button>
                <button class="rounded border px-2 py-1 text-xs hover:bg-muted" :disabled="busyKey === `toggle:${job.id}`" @click="toggleJob(job, !job.enabled)">
                  {{ job.enabled ? 'Disable' : 'Enable' }}
                </button>
                <button class="rounded border px-2 py-1 text-xs hover:bg-muted" :disabled="busyKey === `kill:${job.id}`" @click="killJob(job.id!)">Kill</button>
                <button class="rounded border px-2 py-1 text-xs hover:bg-muted" @click="openRuns(job.id!)">Runs</button>
                <button class="rounded border px-2 py-1 text-xs hover:bg-muted" @click="openEdit(job)">Edit</button>
                <button class="rounded border px-2 py-1 text-xs text-red-600 hover:bg-red-50 dark:hover:bg-red-950" :disabled="busyKey === `delete:${job.id}`" @click="deleteJob(job.id!)">Delete</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- Create / edit panel -->
    <div v-if="editor.open" class="mt-6 rounded-lg border p-4">
      <div class="mb-3 flex items-center justify-between">
        <h2 class="text-lg font-semibold">{{ editor.mode === 'create' ? 'New cron' : 'Edit cron' }}</h2>
        <button class="text-muted hover:text-foreground" @click="editor.open = false">✕</button>
      </div>
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <label class="flex flex-col gap-1 text-sm">
          <span class="text-muted">Name</span>
          <input v-model="editor.name" class="rounded-lg border px-3 py-1.5" placeholder="Job name" />
        </label>
        <label class="flex flex-col gap-1 text-sm">
          <span class="text-muted">Schedule kind</span>
          <select v-model="editor.kind" class="rounded-lg border px-3 py-1.5">
            <option value="cron">cron expression</option>
            <option value="every">every (interval)</option>
            <option value="at">at (one-shot)</option>
          </select>
        </label>
        <template v-if="editor.kind === 'cron'">
          <label class="flex flex-col gap-1 text-sm">
            <span class="text-muted">Cron expression</span>
            <input v-model="editor.expr" class="rounded-lg border px-3 py-1.5 font-mono" placeholder="0 14 * * 0" />
          </label>
          <label class="flex flex-col gap-1 text-sm">
            <span class="text-muted">Timezone</span>
            <input v-model="editor.tz" class="rounded-lg border px-3 py-1.5" placeholder="America/Los_Angeles" />
          </label>
        </template>
        <template v-else-if="editor.kind === 'every'">
          <label class="flex flex-col gap-1 text-sm">
            <span class="text-muted">Interval (e.g. 1h, 30m)</span>
            <input v-model="editor.interval" class="rounded-lg border px-3 py-1.5 font-mono" placeholder="1h" />
          </label>
          <label class="flex flex-col gap-1 text-sm">
            <span class="text-muted">Every (ms)</span>
            <input v-model="editor.everyMs" class="rounded-lg border px-3 py-1.5 font-mono" placeholder="3600000" />
          </label>
        </template>
        <template v-else>
          <label class="flex flex-col gap-1 text-sm">
            <span class="text-muted">At (ISO timestamp)</span>
            <input v-model="editor.at" class="rounded-lg border px-3 py-1.5 font-mono" placeholder="2026-08-26T00:00:00Z" />
          </label>
        </template>
        <label class="flex flex-col gap-1 text-sm">
          <span class="text-muted">Prompt / message</span>
          <input v-model="editor.prompt" class="rounded-lg border px-3 py-1.5" placeholder="What to tell the agent" />
        </label>
        <label class="flex flex-col gap-1 text-sm">
          <span class="text-muted">Channel</span>
          <input v-model="editor.channel" class="rounded-lg border px-3 py-1.5" placeholder="telegram" />
        </label>
        <label class="flex flex-col gap-1 text-sm">
          <span class="text-muted">Model</span>
          <input v-model="editor.model" class="rounded-lg border px-3 py-1.5" placeholder="claude-sonnet-4-5" />
        </label>
        <label class="flex items-center gap-2 text-sm">
          <input v-model="editor.enabled" type="checkbox" class="h-4 w-4" />
          Enabled
        </label>
      </div>
      <div class="mt-4 flex gap-2">
        <button class="rounded-lg bg-primary-500 px-4 py-1.5 text-sm font-medium text-white hover:bg-primary-600" :disabled="busyKey === 'editor'" @click="submitEditor()">
          {{ editor.mode === 'create' ? 'Create' : 'Save' }}
        </button>
        <button class="rounded-lg border px-4 py-1.5 text-sm hover:bg-muted" @click="editor.open = false">Cancel</button>
      </div>
    </div>

    <!-- Runs panel -->
    <div v-if="runsFor" class="mt-6 rounded-lg border p-4">
      <div class="mb-3 flex items-center justify-between">
        <h2 class="text-lg font-semibold">Runs <span class="font-mono text-xs text-muted">{{ runsFor }}</span></h2>
        <button class="text-muted hover:text-foreground" @click="runsFor = null">✕</button>
      </div>
      <p v-if="runsLoading" class="text-muted">Loading…</p>
      <p v-else-if="!runs || runs.runs.length === 0" class="text-muted">No run history yet.</p>
      <table v-else class="w-full text-sm">
        <thead>
          <tr class="border-b text-left text-xs uppercase tracking-wider text-muted">
            <th class="px-2 py-1.5">Time</th>
            <th class="px-2 py-1.5">Status</th>
            <th class="px-2 py-1.5">Duration</th>
            <th class="px-2 py-1.5">Error</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(r, i) in runs.runs" :key="i" class="border-b last:border-0">
            <td class="px-2 py-1.5 text-xs">{{ fmtMs(r.ts) }}</td>
            <td class="px-2 py-1.5 text-xs" :class="lastStatusColor(r.status)">{{ fmtRunStatus(r) }}</td>
            <td class="px-2 py-1.5 text-xs">{{ r.duration_ms ? `${r.duration_ms}ms` : '—' }}</td>
            <td class="px-2 py-1.5 text-xs text-red-500">{{ r.error || '' }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- Run log -->
    <div v-if="logOpen" class="mt-6 rounded-lg border p-4">
      <div class="mb-3 flex items-center justify-between">
        <h2 class="text-lg font-semibold">Run log</h2>
        <button class="text-muted hover:text-foreground" @click="logOpen = false">✕</button>
      </div>
      <div class="mb-3 flex gap-2">
        <input v-model="logSessionId" class="flex-1 rounded-lg border px-3 py-1.5 font-mono text-sm" placeholder="session_id" />
        <button class="rounded-lg border px-3 py-1.5 text-sm hover:bg-muted" :disabled="logLoading" @click="openLog()">Load</button>
      </div>
      <p v-if="logLoading" class="text-muted">Loading…</p>
      <p v-else-if="!runLog" class="text-muted">Enter a session id to view its transcript.</p>
      <div v-else-if="runLog.events.length === 0" class="text-muted">No messages in this run.</div>
      <div v-else class="flex max-h-96 flex-col gap-2 overflow-y-auto">
        <div v-for="(ev, i) in runLog.events" :key="i" class="rounded-lg border p-2 text-sm">
          <div class="mb-1 flex items-center gap-2 text-xs text-muted">
            <span class="font-medium">{{ ev.role || 'unknown' }}</span>
            <span>{{ ev.timestamp }}</span>
          </div>
          <pre class="whitespace-pre-wrap text-xs">{{ ev.content }}</pre>
        </div>
      </div>
    </div>
  </div>
</template>
