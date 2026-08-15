<script setup lang="ts">
import {
  type UsageResponse,
  type UsageByModelResponse,
  type UsageAnomaliesResponse,
  type UsageForecastResponse,
  type EfficiencyResponse,
  type CostOptimizerResponse,
  type ModelAttributionResponse,
  usageResponseSchema,
  usageByModelResponseSchema,
  usageAnomaliesResponseSchema,
  usageForecastResponseSchema,
  efficiencyResponseSchema,
  costOptimizerResponseSchema,
  modelAttributionResponseSchema
} from '~/schemas/usage'

const { fmtUsd, fmtTokens, fmtInt, fmtPct, fmtDateMs } = useFormat()

const usage = ref<UsageResponse | null>(null)
const byModel = ref<UsageByModelResponse | null>(null)
const anomalies = ref<UsageAnomaliesResponse | null>(null)
const forecast = ref<UsageForecastResponse | null>(null)
const efficiency = ref<EfficiencyResponse | null>(null)
const optimizer = ref<CostOptimizerResponse | null>(null)
const attribution = ref<ModelAttributionResponse | null>(null)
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
        usage.value = await api.get('/usage', usageResponseSchema)
      } catch (e: unknown) {
        errs.push(`usage: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        byModel.value = await api.get('/usage/by-model', usageByModelResponseSchema)
      } catch (e: unknown) {
        errs.push(`usage/by-model: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        anomalies.value = await api.get('/usage/anomalies', usageAnomaliesResponseSchema)
      } catch (e: unknown) {
        errs.push(`usage/anomalies: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        forecast.value = await api.get('/usage/forecast', usageForecastResponseSchema)
      } catch (e: unknown) {
        errs.push(`usage/forecast: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        efficiency.value = await api.get('/efficiency', efficiencyResponseSchema)
      } catch (e: unknown) {
        errs.push(`efficiency: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        optimizer.value = await api.get('/cost-optimizer', costOptimizerResponseSchema)
      } catch (e: unknown) {
        errs.push(`cost-optimizer: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        attribution.value = await api.get('/model-attribution', modelAttributionResponseSchema)
      } catch (e: unknown) {
        errs.push(`model-attribution: ${errorText(e)}`)
      }
    })()
  ]

  await Promise.all(jobs)
  errors.value = errs
  loading.value = false
})

const days = computed(() => usage.value?.days ?? [])
const maxDayTokens = computed<number>(() => {
  let m = 0
  for (const d of days.value) {
    const t = d.tokens ?? 0
    if (t > m) m = t
  }
  return m
})

function barHeight(tokens: number | null | undefined): string {
  const t = tokens ?? 0
  if (maxDayTokens.value <= 0) return '0%'
  return `${Math.max(2, Math.round((t / maxDayTokens.value) * 100))}%`
}

function gradeColor(grade: string | null | undefined): string {
  if (!grade) return 'bg-gray-400'
  const g = grade.toUpperCase()
  if (g.startsWith('A') || g.startsWith('B')) return 'bg-green-500'
  if (g.startsWith('C')) return 'bg-yellow-500'
  return 'bg-red-500'
}
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Cost / Tokens</h1>
      <p class="text-muted">
        Token spend and cost across days, models, sessions and the optimizer's
        local-model recommendations.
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
      <!-- KPI row -->
      <div class="grid grid-cols-2 md:grid-cols-3 gap-3">
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">Today</div>
          <div class="text-2xl font-semibold">{{ fmtUsd(usage?.todayCost) }}</div>
          <div class="text-sm text-muted">{{ fmtTokens(usage?.today) }} tokens</div>
        </div>
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">This week</div>
          <div class="text-2xl font-semibold">{{ fmtUsd(usage?.weekCost) }}</div>
          <div class="text-sm text-muted">{{ fmtTokens(usage?.week) }} tokens</div>
        </div>
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">This month</div>
          <div class="text-2xl font-semibold">{{ fmtUsd(usage?.monthCost) }}</div>
          <div class="text-sm text-muted">{{ fmtTokens(usage?.month) }} tokens</div>
        </div>
      </div>

      <UAlert
        v-if="usage?.capped_at_24h"
        color="info"
        variant="subtle"
        title="History capped to 24h"
        description="The chart below is clamped to the last 24 hours on this install."
      />

      <!-- Daily chart -->
      <div class="rounded-lg border p-4">
        <h2 class="font-medium mb-3">Daily token volume</h2>
        <div class="flex items-end gap-1 h-40">
          <div
            v-for="d in days"
            :key="d.date ?? 'day'"
            class="flex-1 flex flex-col items-center justify-end gap-1 h-full"
            :title="`${d.date}: ${fmtTokens(d.tokens)} tokens · ${fmtUsd(d.cost)}`"
          >
            <div
              class="w-full rounded-t bg-red-500/70"
              :style="{ height: barHeight(d.tokens) }"
            />
          </div>
        </div>
        <div class="flex gap-1 mt-2">
          <div
            v-for="d in days"
            :key="(d.date ?? 'day') + '-label'"
            class="flex-1 text-center text-[10px] text-muted truncate"
          >
            {{ d.date ? d.date.slice(5) : '—' }}
          </div>
        </div>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <!-- Model cost breakdown -->
        <div class="rounded-lg border p-4">
          <h2 class="font-medium mb-3">Cost by model</h2>
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-xs uppercase tracking-widest text-muted">
                <th class="py-1.5">Model</th>
                <th class="py-1.5 text-right">Calls</th>
                <th class="py-1.5 text-right">Cost</th>
                <th class="py-1.5 text-right">Share</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in byModel?.models ?? []" :key="m.model ?? 'model'" class="border-t border-gray-200 dark:border-gray-700">
                <td class="py-1.5 font-mono text-xs">{{ m.model ?? '—' }}</td>
                <td class="py-1.5 text-right">{{ fmtInt(m.call_count) }}</td>
                <td class="py-1.5 text-right">{{ fmtUsd(m.cost_usd) }}</td>
                <td class="py-1.5 text-right">{{ fmtPct(m.pct_of_total_cost) }}</td>
              </tr>
              <tr v-if="!(byModel?.models?.length)">
                <td colspan="4" class="py-2 text-muted">No model data yet.</td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Efficiency -->
        <div class="rounded-lg border p-4">
          <h2 class="font-medium mb-3">Efficiency</h2>
          <div class="flex items-center gap-3 mb-3">
            <span
              class="inline-flex items-center justify-center h-10 w-10 rounded-lg text-lg font-semibold text-white"
              :class="gradeColor(efficiency?.grade)"
            >
              {{ efficiency?.grade ?? '—' }}
            </span>
            <div>
              <div class="text-sm font-medium">Score {{ efficiency?.score ?? '—' }}/100</div>
              <div class="text-xs text-muted">
                {{ fmtInt(efficiency?.metrics?.calls) }} calls · {{ fmtUsd(efficiency?.projected_monthly_cost_usd) }}/mo projected
              </div>
            </div>
          </div>
          <dl class="grid grid-cols-2 gap-2 text-sm">
            <div class="rounded bg-gray-100 dark:bg-gray-800/60 p-2">
              <dt class="text-xs text-muted">Cache hit rate</dt>
              <dd class="font-medium">{{ fmtPct(efficiency?.metrics?.cache_hit_rate_pct) }}</dd>
            </div>
            <div class="rounded bg-gray-100 dark:bg-gray-800/60 p-2">
              <dt class="text-xs text-muted">Cache saved/mo</dt>
              <dd class="font-medium">{{ fmtUsd(efficiency?.cache_saved_monthly_usd) }}</dd>
            </div>
            <div class="rounded bg-gray-100 dark:bg-gray-800/60 p-2">
              <dt class="text-xs text-muted">Cache read</dt>
              <dd class="font-medium">{{ fmtTokens(efficiency?.metrics?.cache_read) }}</dd>
            </div>
            <div class="rounded bg-gray-100 dark:bg-gray-800/60 p-2">
              <dt class="text-xs text-muted">Cache write</dt>
              <dd class="font-medium">{{ fmtTokens(efficiency?.metrics?.cache_write) }}</dd>
            </div>
          </dl>
        </div>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <!-- Anomalies -->
        <div class="rounded-lg border p-4">
          <h2 class="font-medium mb-3">Cost anomalies</h2>
          <div v-if="anomalies?.anomalies?.length" class="flex flex-col gap-2">
            <div
              v-for="a in anomalies.anomalies"
              :key="a.session_id ?? a.timestamp ?? 'anomaly'"
              class="rounded bg-gray-100 dark:bg-gray-800/60 p-2 text-sm"
            >
              <div class="flex justify-between">
                <span class="font-mono text-xs">{{ (a.session_id ?? '').slice(0, 12) }}…</span>
                <span class="font-medium">{{ fmtUsd(a.cost_usd) }}</span>
              </div>
              <div class="text-xs text-muted">
                {{ a.ratio?.toFixed(1) }}× rolling avg ({{ fmtUsd(a.rolling_avg_usd) }}) · {{ fmtDateMs(a.timestamp) }}
              </div>
            </div>
          </div>
          <div v-else class="text-sm text-muted">No anomalies detected.</div>
        </div>

        <!-- Forecast -->
        <div class="rounded-lg border p-4">
          <h2 class="font-medium mb-3">Forecast</h2>
          <dl class="grid grid-cols-2 gap-2 text-sm">
            <div class="rounded bg-gray-100 dark:bg-gray-800/60 p-2">
              <dt class="text-xs text-muted">Spent this month</dt>
              <dd class="font-medium">{{ fmtUsd(forecast?.cost_this_month_usd) }}</dd>
            </div>
            <div class="rounded bg-gray-100 dark:bg-gray-800/60 p-2">
              <dt class="text-xs text-muted">Projected month</dt>
              <dd class="font-medium">{{ fmtUsd(forecast?.projected_month_usd) }}</dd>
            </div>
            <div class="rounded bg-gray-100 dark:bg-gray-800/60 p-2">
              <dt class="text-xs text-muted">Daily rate</dt>
              <dd class="font-medium">{{ fmtUsd(forecast?.daily_rate_usd) }}</dd>
            </div>
            <div class="rounded bg-gray-100 dark:bg-gray-800/60 p-2">
              <dt class="text-xs text-muted">Days remaining</dt>
              <dd class="font-medium">{{ forecast?.days_remaining_in_month ?? '—' }}</dd>
            </div>
          </dl>
        </div>
      </div>

      <!-- Cost optimizer -->
      <div class="rounded-lg border p-4">
        <h2 class="font-medium mb-3">Cost optimizer</h2>
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
          <div>
            <div class="text-xs uppercase tracking-widest text-muted mb-2">Expensive ops</div>
            <div class="flex flex-col gap-1.5">
              <div
                v-for="(op, i) in (optimizer?.expensiveOps ?? []).slice(0, 8)"
                :key="`${op.model}-${op.timeAgo}-${i}`"
                class="flex items-center justify-between rounded bg-gray-100 dark:bg-gray-800/60 p-2 text-sm"
              >
                <div class="min-w-0">
                  <div class="font-mono text-xs truncate">{{ op.model }}</div>
                  <div class="text-xs text-muted">{{ op.tokens }} tok · {{ op.timeAgo }}</div>
                </div>
                <span class="font-medium">{{ fmtUsd(op.cost) }}</span>
              </div>
              <div v-if="!(optimizer?.expensiveOps?.length)" class="text-sm text-muted">None.</div>
            </div>
          </div>
          <div>
            <div class="text-xs uppercase tracking-widest text-muted mb-2">Recommendations</div>
            <div class="flex flex-col gap-2">
              <div
                v-for="r in optimizer?.taskRecommendations ?? []"
                :key="r.task"
                class="rounded bg-gray-100 dark:bg-gray-800/60 p-2 text-sm"
              >
                <div class="font-medium">{{ r.task }}</div>
                <div class="text-xs text-muted">{{ r.currentModel }} → {{ r.suggestedLocal ?? 'keep as-is' }}</div>
                <div class="text-xs text-muted">{{ r.estimatedSavings }} · {{ r.reason }}</div>
              </div>
              <div v-if="!(optimizer?.taskRecommendations?.length)" class="text-sm text-muted">
                No recommendations yet.
              </div>
            </div>
          </div>
          <div>
            <div class="text-xs uppercase tracking-widest text-muted mb-2">System</div>
            <dl class="text-sm flex flex-col gap-1">
              <div class="flex justify-between">
                <dt class="text-muted">CPU</dt>
                <dd class="font-mono text-xs">{{ optimizer?.system?.cpu ?? '—' }}</dd>
              </div>
              <div class="flex justify-between">
                <dt class="text-muted">Backend</dt>
                <dd>{{ optimizer?.system?.backend ?? '—' }}</dd>
              </div>
              <div class="flex justify-between">
                <dt class="text-muted">Cores / RAM</dt>
                <dd>{{ optimizer?.system?.cores ?? '—' }} / {{ optimizer?.system?.ram_gb ?? '—' }} GB</dd>
              </div>
              <div class="flex justify-between">
                <dt class="text-muted">Potential savings</dt>
                <dd>{{ optimizer?.potentialSavings ?? '—' }}</dd>
              </div>
            </dl>
          </div>
        </div>
      </div>

      <!-- Model attribution -->
      <div class="rounded-lg border p-4">
        <h2 class="font-medium mb-3">Model attribution</h2>
        <div class="text-sm text-muted mb-2">
          Primary model <span class="font-mono">{{ attribution?.primary_model ?? '—' }}</span>
          · {{ fmtInt(attribution?.switch_count) }} model switches
        </div>
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-xs uppercase tracking-widest text-muted">
              <th class="py-1.5">Model</th>
              <th class="py-1.5 text-right">Sessions</th>
              <th class="py-1.5 text-right">Turns</th>
              <th class="py-1.5 text-right">Share</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="m in attribution?.models ?? []" :key="m.model ?? 'attr-model'" class="border-t border-gray-200 dark:border-gray-700">
              <td class="py-1.5 font-mono text-xs">{{ m.model ?? '—' }}</td>
              <td class="py-1.5 text-right">{{ fmtInt(m.sessions) }}</td>
              <td class="py-1.5 text-right">{{ fmtInt(m.turns) }}</td>
              <td class="py-1.5 text-right">{{ fmtPct(m.share_pct) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </div>
</template>
