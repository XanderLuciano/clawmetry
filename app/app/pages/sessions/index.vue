<script setup lang="ts">
import type { TranscriptsResponse, SessionsResponse } from '~/schemas/sessions'
import { transcriptsResponseSchema, sessionsResponseSchema } from '~/schemas/sessions'

const { fmtUsd, fmtTokens, fmtInt, fmtDateMs, fmtDateIso } = useFormat()

const transcripts = ref<TranscriptsResponse | null>(null)
const sessions = ref<SessionsResponse | null>(null)
const errors = ref<string[]>([])
const loading = ref(true)

function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

onMounted(async () => {
  const api = useApi()
  const errs: string[] = []
  const jobs: Promise<void>[] = [
    (async () => {
      try {
        transcripts.value = await api.get('/transcripts', transcriptsResponseSchema)
      } catch (e: unknown) {
        errs.push(`transcripts: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        sessions.value = await api.get('/sessions', sessionsResponseSchema)
      } catch (e: unknown) {
        errs.push(`sessions: ${errorText(e)}`)
      }
    })()
  ]
  await Promise.all(jobs)
  errors.value = errs
  loading.value = false
})

function sessionStatusBadge(status: string | null | undefined): string {
  const s = (status ?? 'unknown').toLowerCase()
  if (s === 'active' || s === 'running') return 'bg-green-500/15 text-green-600 dark:text-green-400'
  if (s === 'completed' || s === 'done') return 'bg-gray-500/15 text-gray-500'
  return 'bg-gray-500/15 text-gray-500'
}
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Session replay</h1>
      <p class="text-muted">
        Conversations across channels. Pick a transcript to replay its
        messages, or inspect the session index for cost/token metadata.
      </p>
    </div>

    <UAlert
      v-if="errors.length"
      color="error"
      variant="subtle"
      title="Some endpoints failed to load"
      :description="errors.join(' · ')"
    />

    <div v-if="loading" class="text-muted text-sm">Loading…</div>

    <template v-else>
      <!-- Transcripts (replayable) -->
      <div class="rounded-lg border p-4">
        <h2 class="font-medium mb-3">Transcripts</h2>
        <div class="flex flex-col gap-1.5">
          <NuxtLink
            v-for="t in transcripts?.transcripts ?? []"
            :key="t.id ?? 'transcript'"
            :to="`/sessions/${t.id ?? ''}`"
            class="flex items-center justify-between rounded bg-gray-100 dark:bg-gray-800/60 p-3 hover:bg-gray-200 dark:hover:bg-gray-700/60 transition-colors"
          >
            <div class="min-w-0">
              <div class="font-medium truncate">{{ t.title || t.name || t.id || '—' }}</div>
              <div class="text-xs text-muted font-mono">{{ (t.id ?? '').slice(0, 20) }}…</div>
            </div>
            <div class="text-right text-sm text-muted shrink-0">
              <div>{{ fmtInt(t.messages) }} messages</div>
              <div class="text-xs">{{ fmtDateMs(t.modified) }}</div>
            </div>
          </NuxtLink>
          <div v-if="!(transcripts?.transcripts?.length)" class="text-sm text-muted">
            No transcripts found.
          </div>
        </div>
      </div>

      <!-- Sessions index -->
      <div class="rounded-lg border p-4">
        <h2 class="font-medium mb-3">Sessions</h2>
        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-xs uppercase tracking-widest text-muted">
                <th class="py-1.5">Title</th>
                <th class="py-1.5">Model</th>
                <th class="py-1.5">Status</th>
                <th class="py-1.5 text-right">Tokens</th>
                <th class="py-1.5 text-right">Cost</th>
                <th class="py-1.5 text-right">Msgs</th>
                <th class="py-1.5 text-right">Started</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in sessions?.sessions ?? []" :key="s.session_id ?? 'session'" class="border-t border-gray-200 dark:border-gray-700">
                <td class="py-1.5">
                  <NuxtLink :to="`/sessions/${s.session_id ?? ''}`" class="font-medium hover:underline">
                    {{ s.title || s.subject || s.session_id || '—' }}
                  </NuxtLink>
                </td>
                <td class="py-1.5 font-mono text-xs">{{ s.model ?? '—' }}</td>
                <td class="py-1.5">
                  <span class="inline-block rounded-full px-2 py-0.5 text-xs font-medium" :class="sessionStatusBadge(s.status)">
                    {{ s.status ?? 'unknown' }}
                  </span>
                </td>
                <td class="py-1.5 text-right">{{ fmtTokens(s.total_tokens) }}</td>
                <td class="py-1.5 text-right">{{ fmtUsd(s.total_cost) }}</td>
                <td class="py-1.5 text-right">{{ fmtInt(s.message_count) }}</td>
                <td class="py-1.5 text-right text-xs text-muted">{{ fmtDateIso(s.started_at) }}</td>
              </tr>
              <tr v-if="!(sessions?.sessions?.length)">
                <td colspan="7" class="py-2 text-muted">No sessions recorded yet.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>
  </div>
</template>
