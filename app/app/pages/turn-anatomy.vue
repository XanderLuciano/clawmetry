<script setup lang="ts">
import { sessionsResponseSchema, type Session, type SessionsResponse } from '~/schemas'
import {
  turnAnatomyResponseSchema,
  stalledTurnsResponseSchema,
  type TurnAnatomyResponse,
  type StalledTurnsResponse
} from '~/schemas/turnAnatomy'
import { sessionIdSchema } from '~/schemas/tracing'
import { formatCost, formatEpochMs, formatIdle, formatIso, formatMs, formatTokens } from '~/utils/format'

const sessions = ref<SessionsResponse | null>(null)
const stalled = ref<StalledTurnsResponse | null>(null)
const anatomy = ref<TurnAnatomyResponse | null>(null)

const selectedSessionId = ref<string>('')
const loadingSessions = ref(true)
const loadingAnatomy = ref(false)
const errorMessage = ref<string | null>(null)
const anatomyError = ref<string | null>(null)

function toMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

onMounted(async () => {
  const api = useApi()
  try {
    const [s, st] = await Promise.all([
      api.get('/sessions', sessionsResponseSchema),
      api.get('/turn-anatomy/stalled', stalledTurnsResponseSchema)
    ])
    sessions.value = s
    stalled.value = st
  } catch (err: unknown) {
    errorMessage.value = toMessage(err)
  } finally {
    loadingSessions.value = false
  }
})

watch(selectedSessionId, async (id) => {
  if (!id) {
    anatomy.value = null
    anatomyError.value = null
    return
  }
  // Validate the picker value through Zod before issuing the request.
  const parsed = sessionIdSchema.safeParse(id)
  if (!parsed.success) {
    anatomyError.value = 'Invalid session id.'
    anatomy.value = null
    return
  }
  const api = useApi()
  loadingAnatomy.value = true
  anatomyError.value = null
  try {
    anatomy.value = await api.get('/turn-anatomy', turnAnatomyResponseSchema, {
      query: { session_id: parsed.data }
    })
  } catch (err: unknown) {
    anatomyError.value = toMessage(err)
  } finally {
    loadingAnatomy.value = false
  }
})

const pickableSessions = computed<Session[]>(() =>
  (sessions.value?.sessions ?? []).filter((s) => Boolean(s.session_id))
)

function sessionLabel(s: Session): string {
  const head = s.title || s.subject || s.session_id || '—'
  const started = s.started_at ? formatIso(s.started_at) : ''
  return started ? `${head} · ${started}` : head
}

function statusClass(status: string | null | undefined): string {
  if (status === 'ok') return 'bg-green-100 text-green-800 dark:bg-green-900/40 dark:text-green-300'
  if (status === 'error') return 'bg-red-100 text-red-800 dark:bg-red-900/40 dark:text-red-300'
  return 'bg-gray-100 text-gray-700 dark:bg-gray-800 dark:text-gray-300'
}
</script>

<template>
  <div class="p-6">
    <h1 class="text-2xl font-bold mb-1">Turn anatomy</h1>
    <p class="text-muted mb-6">
      Reconstruct individual prompt → model → reply cycles for a session, and
      surface stalled sessions sitting idle past threshold.
    </p>

    <div v-if="loadingSessions" class="text-muted text-sm">Loading…</div>
    <div v-else-if="errorMessage" class="mb-6 rounded-lg border border-red-300 bg-red-50 p-4 text-sm text-red-700 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300">
      {{ errorMessage }}
    </div>

    <template v-else>
      <!-- Session picker -->
      <section class="mb-6">
        <label for="session-picker" class="mb-1 block text-sm font-medium">Session</label>
        <select
          id="session-picker"
          v-model="selectedSessionId"
          class="w-full max-w-xl rounded-lg border bg-white px-3 py-2 dark:bg-gray-900 text-sm"
        >
          <option value="" disabled>Select a session…</option>
          <option
            v-for="s in pickableSessions"
            :key="s.session_id ?? s.started_at"
            :value="s.session_id ?? ''"
          >
            {{ sessionLabel(s) }}
          </option>
        </select>
      </section>

      <!-- Turn anatomy -->
      <section class="mb-6">
        <h2 class="text-lg font-semibold mb-3">Turns</h2>
        <div v-if="!selectedSessionId" class="text-sm text-muted">
          Pick a session to reconstruct its turns.
        </div>
        <div v-else-if="loadingAnatomy" class="text-sm text-muted">Loading turns…</div>
        <div v-else-if="anatomyError" class="rounded-lg border border-red-300 bg-red-50 p-4 text-sm text-red-700 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300">
          {{ anatomyError }}
        </div>
        <div v-else-if="anatomy" class="flex flex-col gap-3">
          <div v-if="(anatomy.turns?.length ?? 0) === 0" class="text-sm text-muted">
            No turns for this session.
          </div>
          <div
            v-for="turn in anatomy.turns"
            :key="turn.turn ?? turn.started_ms"
            class="rounded-lg border p-4"
          >
            <div class="mb-3 flex flex-wrap items-center gap-x-4 gap-y-1">
              <span class="font-semibold">Turn {{ turn.turn ?? '—' }}</span>
              <span class="rounded px-1.5 py-0.5 text-xs" :class="statusClass(turn.status)">
                {{ turn.status ?? '—' }}
              </span>
              <span class="text-xs text-muted">{{ formatMs(turn.duration_ms) }}</span>
              <span class="text-xs text-muted">{{ formatTokens(turn.total_tokens) }} tokens</span>
              <span class="text-xs text-muted">{{ formatCost(turn.total_cost) }}</span>
              <span class="text-xs text-muted">{{ turn.tool_count ?? 0 }} tool(s)</span>
            </div>

            <p v-if="turn.prompt" class="mb-3 rounded bg-muted p-2 font-mono text-xs text-muted">
              {{ turn.prompt.slice(0, 400) }}{{ turn.prompt.length > 400 ? '…' : '' }}
            </p>

            <div class="overflow-x-auto rounded-lg border">
              <table class="w-full text-sm">
                <thead class="bg-muted text-left text-xs uppercase tracking-wide text-muted">
                  <tr>
                    <th class="px-3 py-2">Kind</th>
                    <th class="px-3 py-2">Label</th>
                    <th class="px-3 py-2">Model</th>
                    <th class="px-3 py-2 text-right">Duration</th>
                    <th class="px-3 py-2 text-right">Tokens</th>
                    <th class="px-3 py-2 text-right">Cost</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-gray-200 dark:divide-gray-700">
                  <tr v-for="(span, i) in turn.spans" :key="`${span.kind}-${span.started_ms}-${i}`">
                    <td class="px-3 py-2">
                      <span class="rounded bg-gray-100 px-1.5 py-0.5 text-[10px] font-mono text-gray-600 dark:bg-gray-800 dark:text-gray-300">
                        {{ span.kind ?? '—' }}
                      </span>
                    </td>
                    <td class="px-3 py-2 max-w-xs truncate" :title="span.label ?? ''">
                      {{ span.label ?? '—' }}
                    </td>
                    <td class="px-3 py-2 font-mono text-xs">{{ span.model ?? '—' }}</td>
                    <td class="px-3 py-2 text-right font-mono">{{ formatMs(span.duration_ms) }}</td>
                    <td class="px-3 py-2 text-right font-mono">{{ formatTokens(span.tokens) }}</td>
                    <td class="px-3 py-2 text-right font-mono">{{ formatCost(span.cost) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </section>

      <!-- Stalled sessions -->
      <section>
        <div class="mb-3 flex items-center justify-between">
          <h2 class="text-lg font-semibold">Stalled sessions</h2>
          <span class="text-xs text-muted">
            threshold {{ stalled?.threshold_min ?? '—' }} min · {{ stalled?.stalled.length ?? 0 }} sessions
          </span>
        </div>
        <div class="overflow-x-auto rounded-lg border">
          <table class="w-full text-sm">
            <thead class="bg-muted text-left text-xs uppercase tracking-wide text-muted">
              <tr>
                <th class="px-3 py-2">Session</th>
                <th class="px-3 py-2 text-right">Idle</th>
                <th class="px-3 py-2">Last kind</th>
                <th class="px-3 py-2 text-right">Events</th>
                <th class="px-3 py-2">Pending tool</th>
                <th class="px-3 py-2">Last event</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-200 dark:divide-gray-700">
              <tr v-for="s in stalled?.stalled ?? []" :key="s.session_id">
                <td class="px-3 py-2 font-mono text-xs">{{ s.session_id ?? '—' }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatIdle(s.idle_ms) }}</td>
                <td class="px-3 py-2 font-mono text-xs">{{ s.last_kind ?? '—' }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ s.event_count ?? '—' }}</td>
                <td class="px-3 py-2">
                  <span
                    class="rounded px-1.5 py-0.5 text-xs"
                    :class="s.pending_tool ? 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300' : 'bg-gray-100 text-gray-600 dark:bg-gray-800 dark:text-gray-300'"
                  >
                    {{ s.pending_tool ? 'yes' : 'no' }}
                  </span>
                </td>
                <td class="px-3 py-2 text-xs text-muted">{{ formatEpochMs(s.last_event_ms) }}</td>
              </tr>
              <tr v-if="(stalled?.stalled.length ?? 0) === 0">
                <td colspan="6" class="px-3 py-4 text-center text-muted">No stalled sessions.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </div>
</template>
