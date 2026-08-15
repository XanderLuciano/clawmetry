<script setup lang="ts">
import {
  contextAnatomyResponseSchema,
  modelAttributionResponseSchema,
  type ContextAnatomyResponse,
  type ModelAttributionResponse
} from '~/schemas/context'

const api = useApi()

const anatomy = ref<ContextAnatomyResponse | null>(null)
const attribution = ref<ModelAttributionResponse | null>(null)
const loadError = ref<string | null>(null)

onMounted(async () => {
  try {
    const [a, m] = await Promise.all([
      api.get('/context-anatomy', contextAnatomyResponseSchema),
      api.get('/model-attribution', modelAttributionResponseSchema)
    ])
    anatomy.value = a
    attribution.value = m
  } catch (err: unknown) {
    loadError.value = err instanceof Error ? err.message : String(err)
  }
})

const anatomyMaxTokens = computed<number>(() => {
  const buckets = anatomy.value?.buckets ?? []
  if (buckets.length === 0) return 0
  return Math.max(...buckets.map((b) => b.tokens ?? 0), 1)
})

const gaugeWidth = computed<string>(() => {
  const pct = anatomy.value?.pct_used ?? 0
  return `${Math.max(0, Math.min(100, pct))}%`
})

function fmtTokens(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`
  return String(n)
}

function bucketWidth(tokens: number | null | undefined): string {
  const t = tokens ?? 0
  const max = anatomyMaxTokens.value
  if (max <= 0) return '0%'
  return `${Math.max(2, (t / max) * 100)}%`
}

function bucketColor(color: string | null | undefined): string {
  return color ?? '#6b7280'
}

function shareWidth(pct: number | null | undefined): string {
  return `${Math.max(0, Math.min(100, pct ?? 0))}%`
}
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Context</h1>
      <p class="text-muted">
        Token budget anatomy and per-model attribution.
      </p>
    </div>

    <div v-if="loadError" class="rounded-lg border border-red-500 p-4 text-sm text-red-500">
      {{ loadError }}
    </div>

    <div class="grid grid-cols-1 lg:grid-cols-2 gap-4 items-start">
      <!-- Context anatomy -->
      <div class="rounded-lg border p-4 flex flex-col gap-3">
        <div class="font-medium">Context anatomy</div>

        <div>
          <div class="flex items-baseline justify-between text-sm">
            <span class="text-muted">Estimated usage</span>
            <span class="font-semibold">
              {{ fmtTokens(anatomy?.total_estimated) }}
              <span class="text-muted font-normal">/ {{ fmtTokens(anatomy?.context_limit) }}</span>
            </span>
          </div>
          <div class="mt-1 h-2 w-full rounded-full bg-gray-100 dark:bg-gray-800 overflow-hidden">
            <div class="h-full rounded-full bg-red-500" :style="{ width: gaugeWidth }" />
          </div>
          <div class="mt-1 text-xs text-muted">
            {{ anatomy?.pct_used?.toFixed(1) ?? '0.0' }}% of context window used
          </div>
        </div>

        <div class="flex flex-col gap-2">
          <div
            v-for="bucket in anatomy?.buckets ?? []"
            :key="bucket.label"
            class="flex flex-col gap-1"
          >
            <div class="flex items-center justify-between text-sm">
              <span class="min-w-0 truncate">{{ bucket.label }}</span>
              <span class="ml-auto shrink-0 text-muted">{{ fmtTokens(bucket.tokens) }}</span>
            </div>
            <div class="h-1.5 w-full rounded-full bg-gray-100 dark:bg-gray-800 overflow-hidden">
              <div
                class="h-full rounded-full"
                :style="{ width: bucketWidth(bucket.tokens), backgroundColor: bucketColor(bucket.color) }"
              />
            </div>
          </div>
        </div>
      </div>

      <!-- Model attribution -->
      <div class="rounded-lg border p-4 flex flex-col gap-3">
        <div class="font-medium">Model attribution</div>

        <div class="text-sm">
          <span class="text-muted">Primary model:</span>
          <span class="font-semibold">{{ attribution?.primary_model ?? '—' }}</span>
          <span class="text-muted">
            · {{ attribution?.model_count ?? 0 }} models ·
            {{ attribution?.switch_count ?? 0 }} switches
          </span>
        </div>

        <div class="flex flex-col gap-2">
          <div
            v-for="model in attribution?.models ?? []"
            :key="model.model"
            class="flex flex-col gap-1"
          >
            <div class="flex items-center justify-between text-sm">
              <span class="min-w-0 truncate font-mono text-xs">{{ model.model }}</span>
              <span class="ml-auto shrink-0 text-muted">
                {{ model.share_pct?.toFixed(1) ?? '0.0' }}% · {{ model.turns ?? 0 }} turns
              </span>
            </div>
            <div class="h-1.5 w-full rounded-full bg-gray-100 dark:bg-gray-800 overflow-hidden">
              <div
                class="h-full rounded-full bg-purple-500"
                :style="{ width: shareWidth(model.share_pct) }"
              />
            </div>
          </div>
        </div>

        <div v-if="attribution?.switches?.length" class="border-t pt-3 flex flex-col gap-1">
          <div class="text-xs text-muted uppercase tracking-wide">
            Recent switches
          </div>
          <div
            v-for="(sw, i) in attribution.switches.slice(0, 15)"
            :key="`${sw.session}-${sw.from_model}-${sw.to_model}-${i}`"
            class="flex items-center gap-2 text-xs font-mono"
          >
            <span class="truncate text-muted">{{ sw.from_model }}</span>
            <span class="text-muted">→</span>
            <span class="truncate">{{ sw.to_model }}</span>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
