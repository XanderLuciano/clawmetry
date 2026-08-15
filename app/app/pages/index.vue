<script setup lang="ts">
import { healthResponseSchema, type HealthResponse } from '~/schemas'

type CheckStatus = 'checking' | 'connected' | 'error'

const status = ref<CheckStatus>('checking')
const health = ref<HealthResponse | null>(null)
const errorMessage = ref<string | null>(null)

onMounted(async () => {
  const api = useApi()
  try {
    health.value = await api.get('/health', healthResponseSchema)
    status.value = 'connected'
  } catch (err: unknown) {
    status.value = 'error'
    errorMessage.value = err instanceof Error ? err.message : String(err)
  }
})

const statusIcon = computed<string>(() => {
  if (status.value === 'connected') return '●'
  if (status.value === 'error') return '✕'
  return '…'
})

const statusBorder = computed<string>(() => {
  if (status.value === 'connected') return 'border-green-500'
  if (status.value === 'error') return 'border-red-500'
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
</script>

<template>
  <div class="p-6">
    <h1 class="text-2xl font-bold mb-1">Overview</h1>
    <p class="text-muted mb-6">
      Local OpenClaw diagnostics. This is the live-trace landing page; the
      scaffold verifies the API layer end-to-end with a health check below.
    </p>

    <div class="flex flex-col gap-4 max-w-2xl">
      <div class="flex items-center gap-3 rounded-lg border p-4" :class="statusBorder">
        <span class="text-2xl leading-none" aria-hidden="true">{{ statusIcon }}</span>
        <div class="min-w-0">
          <div class="font-medium">Backend API</div>
          <div class="text-sm text-muted">
            <template v-if="status === 'checking'">Checking /api/health…</template>
            <template v-else-if="status === 'connected'">
              Connected — {{ healthyCount }}/{{ health?.checks.length }} checks healthy
            </template>
            <template v-else>Unreachable — {{ errorMessage }}</template>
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
