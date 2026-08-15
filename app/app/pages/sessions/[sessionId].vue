<script setup lang="ts">
import type { TranscriptResponse, TranscriptEventsResponse } from '~/schemas/sessions'
import { transcriptResponseSchema, transcriptEventsResponseSchema } from '~/schemas/sessions'

const { fmtInt, fmtDateMs } = useFormat()

const route = useRoute()
const sessionId = computed<string>(() => String(route.params.sessionId ?? ''))

const transcript = ref<TranscriptResponse | null>(null)
const events = ref<TranscriptEventsResponse | null>(null)
const errors = ref<string[]>([])
const loading = ref(true)

function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

onMounted(async () => {
  const api = useApi()
  const errs: string[] = []
  const id = sessionId.value

  const jobs: Promise<void>[] = [
    (async () => {
      try {
        transcript.value = await api.get(`/transcript/${id}`, transcriptResponseSchema)
      } catch (e: unknown) {
        errs.push(`transcript: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        events.value = await api.get(`/transcript-events/${id}`, transcriptEventsResponseSchema)
      } catch (e: unknown) {
        errs.push(`transcript-events: ${errorText(e)}`)
      }
    })()
  ]
  await Promise.all(jobs)
  errors.value = errs
  loading.value = false
})

function roleBadge(role: string | null | undefined): string {
  const r = (role ?? 'unknown').toLowerCase()
  if (r === 'user') return 'bg-blue-500/15 text-blue-600 dark:text-blue-400'
  if (r === 'assistant') return 'bg-green-500/15 text-green-600 dark:text-green-400'
  if (r === 'system') return 'bg-gray-500/15 text-gray-500'
  if (r === 'tool') return 'bg-amber-500/15 text-amber-600 dark:text-amber-400'
  return 'bg-gray-500/15 text-gray-500'
}
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div class="flex items-center gap-3">
      <NuxtLink to="/sessions" class="text-sm text-muted hover:underline">← Sessions</NuxtLink>
      <h1 class="text-2xl font-bold">Session replay</h1>
    </div>

    <div class="flex items-center gap-4 text-sm text-muted">
      <span class="font-mono text-xs">{{ sessionId }}</span>
      <span v-if="transcript?.model">model: {{ transcript.model }}</span>
      <span v-if="transcript?.duration">duration: {{ transcript.duration }}</span>
      <span>{{ fmtInt(transcript?.messageCount) }} messages</span>
      <span v-if="events?.totalEvents">{{ fmtInt(events.totalEvents) }} events</span>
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
      <div v-if="transcript?.messages?.length" class="flex flex-col gap-3">
        <div
          v-for="(m, i) in transcript.messages"
          :key="i"
          class="rounded-lg border p-3"
        >
          <div class="flex items-center gap-2 mb-1.5">
            <span class="inline-block rounded-full px-2 py-0.5 text-xs font-medium" :class="roleBadge(m.role)">
              {{ m.role ?? 'unknown' }}
            </span>
            <span class="text-xs text-muted">{{ fmtDateMs(m.timestamp) }}</span>
          </div>
          <pre class="whitespace-pre-wrap font-sans text-sm text-gray-900 dark:text-gray-100">{{ m.content ?? '' }}</pre>
        </div>
      </div>
      <div v-else class="rounded-lg border p-6 text-center text-muted">
        No messages for this transcript.
      </div>
    </template>
  </div>
</template>
