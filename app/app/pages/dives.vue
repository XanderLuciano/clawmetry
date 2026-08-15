<script setup lang="ts">
import {
  diveDetailResponseSchema,
  diveQueryRequestSchema,
  diveQueryResponseSchema,
  diveSaveRequestSchema,
  divesHistoryResponseSchema,
  divesListResponseSchema,
  type DiveDetailResponse,
  type DiveQueryResponse,
  type DivesHistoryResponse,
  type DivesListResponse
} from '~/schemas/dives'

type Tab = 'chat' | 'history' | 'saved'

const api = useApi()

const tab = ref<Tab>('chat')
const question = ref('')
const saveName = ref('')
const running = ref(false)
const result = ref<DiveQueryResponse | null>(null)
const runError = ref<string | null>(null)

const history = ref<DivesHistoryResponse | null>(null)
const saved = ref<DivesListResponse | null>(null)
const viewing = ref<DiveDetailResponse | null>(null)

function toMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

/**
 * Extract a human-readable message from a failed `$fetch` call. ofetch wraps
 * the HTTP error body on `err.data`; prefer the backend's own `message` /
 * `detail` / `error` field when present.
 */
function extractError(err: unknown): string {
  if (err instanceof Error) {
    const data = (err as { data?: unknown }).data
    if (data && typeof data === 'object') {
      const body = data as { message?: unknown; detail?: unknown; error?: unknown }
      const msg = body.message ?? body.detail ?? body.error
      if (typeof msg === 'string' && msg.length > 0) return msg
    }
    return err.message
  }
  return String(err)
}

async function runQuery(): Promise<void> {
  const parsed = diveQueryRequestSchema.safeParse({ question: question.value })
  if (!parsed.success) {
    runError.value = parsed.error.issues[0]?.message ?? 'Invalid question'
    return
  }
  running.value = true
  runError.value = null
  result.value = null
  try {
    const raw = await $fetch<unknown>('/dives/query', {
      baseURL: api.apiBase,
      method: 'POST',
      body: parsed.data
    })
    result.value = parseOrThrow('/dives/query', diveQueryResponseSchema, raw)
    await Promise.all([loadHistory(), loadSaved()])
  } catch (err: unknown) {
    runError.value = extractError(err)
  } finally {
    running.value = false
  }
}

async function saveDive(): Promise<void> {
  const r = result.value
  if (!r?.sql || !question.value.trim()) return
  const parsed = diveSaveRequestSchema.safeParse({
    question: question.value,
    sql: r.sql,
    chart_spec: r.chart_spec ?? undefined,
    name: saveName.value.trim() || undefined
  })
  if (!parsed.success) {
    runError.value = parsed.error.issues[0]?.message ?? 'Invalid dive'
    return
  }
  try {
    await $fetch<unknown>('/dives/save', {
      baseURL: api.apiBase,
      method: 'POST',
      body: parsed.data
    })
    saveName.value = ''
    await loadSaved()
  } catch (err: unknown) {
    runError.value = extractError(err)
  }
}

async function viewDive(slug: string): Promise<void> {
  try {
    viewing.value = await api.get(
      `/dives/${encodeURIComponent(slug)}`,
      diveDetailResponseSchema
    )
  } catch (err: unknown) {
    runError.value = toMessage(err)
  }
}

async function deleteDive(slug: string): Promise<void> {
  try {
    await $fetch<unknown>(`/dives/${encodeURIComponent(slug)}`, {
      baseURL: api.apiBase,
      method: 'DELETE'
    })
    if (viewing.value?.slug === slug) viewing.value = null
    await loadSaved()
  } catch (err: unknown) {
    runError.value = extractError(err)
  }
}

async function loadHistory(): Promise<void> {
  try {
    history.value = await api.get('/dives/history', divesHistoryResponseSchema)
  } catch (err: unknown) {
    runError.value = toMessage(err)
  }
}

async function loadSaved(): Promise<void> {
  try {
    saved.value = await api.get('/dives', divesListResponseSchema)
  } catch (err: unknown) {
    runError.value = toMessage(err)
  }
}

const resultColumns = computed<string[]>(() => {
  const rows = result.value?.rows ?? []
  const keys = new Set<string>()
  for (const row of rows) {
    for (const key of Object.keys(row)) keys.add(key)
  }
  return Array.from(keys)
})

function cellText(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return JSON.stringify(value)
}

onMounted(() => {
  void Promise.all([loadHistory(), loadSaved()])
})
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Dives</h1>
      <p class="text-muted">
        Ask a question in plain English; it becomes SQL against your local data
        store and returns a result set. Answers stay on this machine.
      </p>
    </div>

    <div class="flex items-center gap-1.5">
      <button
        v-for="t in (['chat', 'history', 'saved'] as Tab[])"
        :key="t"
        class="rounded-md px-3 py-1.5 text-sm capitalize"
        :class="tab === t ? 'bg-primary-500 text-white' : 'text-muted hover:bg-muted/50'"
        @click="tab = t"
      >
        {{ t }}
      </button>
    </div>

    <!-- Chat -->
    <div v-if="tab === 'chat'" class="flex flex-col gap-4">
      <div class="flex flex-col gap-2">
        <UTextarea
          v-model="question"
          :rows="3"
          placeholder="e.g. How many sessions ran yesterday, and what was the total token cost?"
          :disabled="running"
        />
        <div class="flex items-center gap-2">
          <UButton :loading="running" :disabled="!question.trim() || running" @click="runQuery">
            Ask
          </UButton>
          <span class="text-xs text-muted">Max 1,000 characters</span>
        </div>
      </div>

      <div v-if="runError" class="rounded-lg border border-red-500 p-4 text-sm">
        {{ runError }}
      </div>

      <div v-if="result" class="flex flex-col gap-4">
        <div v-if="result.error && !result.sql" class="rounded-lg border p-4 text-sm">
          {{ result.error }}
        </div>

        <template v-else>
          <UCard>
            <template #header>
              <div class="flex items-center justify-between gap-2">
                <span class="font-medium">{{ result.chart_spec?.title ?? 'Result' }}</span>
                <span class="text-xs text-muted">{{ result.ms ?? 0 }} ms</span>
              </div>
            </template>
            <div class="flex flex-col gap-2 text-sm">
              <div class="flex flex-wrap gap-2 text-xs text-muted">
                <span class="rounded bg-muted px-2 py-0.5">chart: {{ result.chart_spec?.chart_type ?? 'table' }}</span>
                <span v-if="result.chart_spec?.x" class="rounded bg-muted px-2 py-0.5">x: {{ result.chart_spec.x }}</span>
                <span v-if="result.chart_spec?.y" class="rounded bg-muted px-2 py-0.5">y: {{ result.chart_spec.y }}</span>
              </div>
              <div v-if="result.chart_spec?.description" class="text-xs text-muted">
                {{ result.chart_spec.description }}
              </div>
              <pre class="overflow-auto rounded bg-muted/30 p-3 font-mono text-xs"><code>{{ result.sql }}</code></pre>
            </div>
          </UCard>

          <UCard>
            <template #header>
              <div class="flex items-center justify-between gap-2">
                <span class="font-medium">Rows</span>
                <span class="text-xs text-muted">{{ result.rows?.length ?? 0 }}</span>
              </div>
            </template>
            <div v-if="result.rows && result.rows.length" class="overflow-x-auto">
              <table class="w-full text-left text-sm">
                <thead>
                  <tr>
                    <th
                      v-for="col in resultColumns"
                      :key="col"
                      class="border-b px-2 py-1.5 font-mono text-xs text-muted"
                    >
                      {{ col }}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(row, i) in result.rows" :key="i">
                    <td
                      v-for="col in resultColumns"
                      :key="col"
                      class="border-b px-2 py-1.5 font-mono text-xs"
                    >
                      {{ cellText(row[col]) }}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-else class="text-sm text-muted">No rows returned.</div>
          </UCard>

          <div class="flex items-center gap-2">
            <UInput v-model="saveName" placeholder="Dive name (optional)" class="max-w-xs" />
            <UButton variant="outline" :disabled="!result.sql" @click="saveDive">Save dive</UButton>
          </div>
        </template>
      </div>
    </div>

    <!-- History -->
    <div v-else-if="tab === 'history'" class="flex flex-col gap-2">
      <div v-if="history && history.history.length">
        <div
          v-for="(entry, i) in history.history"
          :key="i"
          class="flex flex-col gap-1 rounded-lg border p-3 text-sm"
        >
          <div class="font-medium">{{ entry.question }}</div>
          <div class="text-xs text-muted">{{ entry.ts }}</div>
          <pre class="overflow-auto rounded bg-muted/30 p-2 font-mono text-xs"><code>{{ entry.sql }}</code></pre>
        </div>
      </div>
      <div v-else class="text-sm text-muted">No dive history yet.</div>
    </div>

    <!-- Saved -->
    <div v-else class="flex flex-col gap-4">
      <div v-if="saved && saved.dives.length" class="flex flex-col gap-2">
        <div
          v-for="(dive, i) in saved.dives"
          :key="i"
          class="flex items-center gap-3 rounded-lg border p-3"
        >
          <div class="min-w-0 flex-1">
            <div class="font-medium">{{ dive.name }}</div>
            <div class="truncate text-xs text-muted">{{ dive.question }}</div>
            <div class="text-xs text-muted">
              {{ dive.chart_type ?? 'table' }} · {{ dive.saved_at }}
            </div>
          </div>
          <div class="flex shrink-0 gap-2">
            <UButton size="xs" variant="outline" @click="viewDive(dive.slug ?? '')">View</UButton>
            <UButton size="xs" variant="outline" color="error" @click="deleteDive(dive.slug ?? '')">Delete</UButton>
          </div>
        </div>
      </div>
      <div v-else class="text-sm text-muted">No saved dives.</div>

      <UCard v-if="viewing">
        <template #header>
          <div class="font-medium">{{ viewing.name }}</div>
        </template>
        <div class="flex flex-col gap-2 text-sm">
          <pre class="overflow-auto rounded bg-muted/30 p-3 font-mono text-xs"><code>{{ viewing.sql }}</code></pre>
          <div v-if="viewing.run_error" class="text-xs text-red-500">{{ viewing.run_error }}</div>
          <div v-else class="text-xs text-muted">{{ viewing.rows?.length ?? 0 }} rows (live re-run)</div>
        </div>
      </UCard>
    </div>
  </div>
</template>
