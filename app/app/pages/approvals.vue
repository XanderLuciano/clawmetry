<script setup lang="ts">
import { z } from 'zod'
import { useApi, parseOrThrow } from '~/composables/useApi'
import {
  hitlPendingResponseSchema,
  hitlStatusResponseSchema,
  hitlFlagRequestSchema,
  hitlFlagResponseSchema,
  hitlDecideRequestSchema,
  hitlDecideResponseSchema,
  approvalsQueueResponseSchema,
  type HitlPendingResponse,
  type HitlStatusResponse,
  type ApprovalsQueueResponse
} from '~/schemas/approvals'

const api = useApi()

const pending = ref<HitlPendingResponse | null>(null)
const queue = ref<ApprovalsQueueResponse | null>(null)
const loadError = ref<string | null>(null)

function fmtError(err: unknown): string {
  if (err instanceof z.ZodError) {
    return err.issues
      .map((i) => `${i.path.join('.') || 'value'}: ${i.message}`)
      .join('; ')
  }
  return err instanceof Error ? err.message : String(err)
}

async function postJson<Resp>(
  path: string,
  schema: z.ZodType<Resp>,
  body: unknown
): Promise<Resp> {
  const raw: unknown = await $fetch<unknown>(path, {
    baseURL: api.apiBase,
    method: 'POST',
    body
  })
  return parseOrThrow(path, schema, raw)
}

async function loadAll(): Promise<void> {
  loadError.value = null
  try {
    const [p, q] = await Promise.all([
      api.get('/hitl/pending', hitlPendingResponseSchema),
      api.get('/approvals', approvalsQueueResponseSchema)
    ])
    pending.value = p
    queue.value = q
  } catch (err: unknown) {
    loadError.value = fmtError(err)
  }
}

onMounted(loadAll)

function fmtTs(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  return new Date(n * 1000).toLocaleString()
}

// ── Flag ───────────────────────────────────────────────────────────────────
const flagSession = ref<string>('')
const flagReason = ref<string>('')
const flagMessage = ref<string | null>(null)
const flagError = ref<string | null>(null)

async function flagSessionNow(): Promise<void> {
  flagMessage.value = null
  flagError.value = null
  const parsed = hitlFlagRequestSchema.safeParse({
    session_id: flagSession.value,
    reason: flagReason.value || undefined
  })
  if (!parsed.success) {
    flagError.value = fmtError(parsed.error)
    return
  }
  try {
    const res = await postJson('/hitl/flag', hitlFlagResponseSchema, parsed.data)
    if (res.flagged) {
      flagMessage.value = `Session ${res.session_id} flagged for review`
      await loadAll()
    } else {
      flagError.value = res.error ?? 'Flag failed'
    }
  } catch (err: unknown) {
    flagError.value = fmtError(err)
  }
}

// ── Decide ─────────────────────────────────────────────────────────────────
const decideSession = ref<string>('')
const decideDecision = ref<string>('approve')
const decideReason = ref<string>('')
const decideMessage = ref<string | null>(null)
const decideError = ref<string | null>(null)

async function decideSessionNow(): Promise<void> {
  decideMessage.value = null
  decideError.value = null
  const parsed = hitlDecideRequestSchema.safeParse({
    session_id: decideSession.value,
    decision: decideDecision.value,
    reason: decideReason.value || undefined
  })
  if (!parsed.success) {
    decideError.value = fmtError(parsed.error)
    return
  }
  try {
    const res = await postJson('/hitl/decide', hitlDecideResponseSchema, parsed.data)
    if (res.decided) {
      decideMessage.value = `Session ${res.session_id} → ${res.decision}`
      await loadAll()
    } else {
      decideError.value = res.error ?? 'Decision failed'
    }
  } catch (err: unknown) {
    decideError.value = fmtError(err)
  }
}

// ── Status lookup ──────────────────────────────────────────────────────────
const statusSession = ref<string>('')
const statusResult = ref<HitlStatusResponse | null>(null)
const statusError = ref<string | null>(null)

async function checkStatus(): Promise<void> {
  statusError.value = null
  statusResult.value = null
  const sid = statusSession.value.trim()
  if (!sid) {
    statusError.value = 'session_id required'
    return
  }
  try {
    statusResult.value = await api.get(
      `/hitl/status/${encodeURIComponent(sid)}`,
      hitlStatusResponseSchema
    )
  } catch (err: unknown) {
    statusError.value = fmtError(err)
  }
}

const sectionClass =
  'rounded-lg border border-gray-200 dark:border-gray-800 p-4 flex flex-col gap-3'
const labelClass = 'text-[10px] font-semibold uppercase tracking-widest text-muted'
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Approvals</h1>
      <p class="text-muted">
        Local human-in-the-loop: flag, review, and decide on paused sessions.
      </p>
    </div>

    <div v-if="loadError" class="rounded-lg border border-red-500 bg-red-500/10 p-4 text-sm">
      Failed to load: {{ loadError }}
    </div>

    <!-- Pending -->
    <section :class="sectionClass">
      <h2 class="font-medium">Pending review ({{ pending?.count ?? 0 }})</h2>
      <p v-if="!pending?.sessions.length" class="text-sm text-muted">No sessions pending review.</p>
      <ul v-else class="flex flex-col gap-2">
        <li
          v-for="(s, i) in pending.sessions"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex flex-col gap-1"
        >
          <div class="flex items-center gap-2">
            <span class="font-mono font-medium">{{ s.session_id }}</span>
            <span class="text-muted">{{ s.status }}</span>
            <span class="text-muted">{{ fmtTs(s.flagged_at) }}</span>
          </div>
          <div v-if="s.reason" class="text-muted">{{ s.reason }}</div>
          <div v-if="s.operator" class="text-xs text-muted">by {{ s.operator }}</div>
        </li>
      </ul>
    </section>

    <!-- Flag -->
    <section :class="sectionClass">
      <h2 class="font-medium">Flag a session</h2>
      <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <input v-model="flagSession" type="text" placeholder="session_id" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm font-mono" />
        <input v-model="flagReason" type="text" placeholder="reason" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
      </div>
      <button type="button" class="self-start rounded-md border px-3 py-1.5 text-sm hover:bg-gray-100 dark:hover:bg-gray-800" @click="flagSessionNow">
        Flag for review
      </button>
      <p v-if="flagMessage" class="text-sm text-green-600 dark:text-green-400">{{ flagMessage }}</p>
      <p v-if="flagError" class="text-sm text-red-600 dark:text-red-400">{{ flagError }}</p>
    </section>

    <!-- Decide -->
    <section :class="sectionClass">
      <h2 class="font-medium">Decide</h2>
      <div class="grid grid-cols-1 gap-2 sm:grid-cols-3">
        <input v-model="decideSession" type="text" placeholder="session_id" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm font-mono" />
        <select v-model="decideDecision" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm">
          <option value="approve">approve</option>
          <option value="reject">reject</option>
        </select>
        <input v-model="decideReason" type="text" placeholder="reason" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
      </div>
      <button type="button" class="self-start rounded-md border px-3 py-1.5 text-sm hover:bg-gray-100 dark:hover:bg-gray-800" @click="decideSessionNow">
        Submit decision
      </button>
      <p v-if="decideMessage" class="text-sm text-green-600 dark:text-green-400">{{ decideMessage }}</p>
      <p v-if="decideError" class="text-sm text-red-600 dark:text-red-400">{{ decideError }}</p>
    </section>

    <!-- Status lookup -->
    <section :class="sectionClass">
      <h2 class="font-medium">Session status</h2>
      <div class="flex items-center gap-2">
        <input v-model="statusSession" type="text" placeholder="session_id" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm font-mono" />
        <button type="button" class="rounded-md border px-3 py-1.5 text-sm hover:bg-gray-100 dark:hover:bg-gray-800" @click="checkStatus">
          Check
        </button>
      </div>
      <div v-if="statusResult" class="flex items-center gap-3 text-sm">
        <span class="font-mono">{{ statusResult.session_id }}</span>
        <span :class="statusResult.paused ? 'text-red-600 dark:text-red-400' : 'text-green-600 dark:text-green-400'">
          {{ statusResult.paused ? 'paused' : 'not paused' }}
        </span>
        <span v-if="statusResult.reason" class="text-muted">{{ statusResult.reason }}</span>
      </div>
      <p v-if="statusError" class="text-sm text-red-600 dark:text-red-400">{{ statusError }}</p>
    </section>

    <!-- Approvals queue -->
    <section :class="sectionClass">
      <h2 class="font-medium">Approvals queue ({{ queue?.count ?? 0 }})</h2>
      <p v-if="!queue?.approvals.length" class="text-sm text-muted">No pending approvals.</p>
      <ul v-else class="flex flex-col gap-2">
        <li
          v-for="(a, i) in queue.approvals"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex flex-col gap-1"
        >
          <div class="flex items-center gap-2">
            <span class="font-mono text-xs text-muted">{{ a.action }}</span>
            <span class="font-mono text-xs">{{ a.status }}</span>
          </div>
          <div v-if="a.args_preview" class="font-mono text-xs text-muted truncate">{{ a.args_preview }}</div>
        </li>
      </ul>
    </section>
  </div>
</template>
