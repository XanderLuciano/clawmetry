<script setup lang="ts">
import { z } from 'zod'
import { useApi, parseOrThrow } from '~/composables/useApi'
import {
  alertsActiveSchema,
  alertsHistorySchema,
  alertsRulesSchema,
  alertChannelsSchema,
  alertVelocitySchema,
  budgetResponseSchema,
  budgetStatusSchema,
  alertRuleCreateSchema,
  alertRuleCreateResponseSchema,
  alertChannelsRequestSchema,
  alertChannelsSaveResponseSchema,
  alertChannelsTestRequestSchema,
  alertChannelsTestResponseSchema,
  budgetConfigRequestSchema,
  budgetConfigSaveResponseSchema,
  budgetPauseResponseSchema,
  budgetResumeResponseSchema,
  type AlertsActive,
  type AlertsHistory,
  type AlertsRules,
  type AlertChannels,
  type AlertVelocity,
  type BudgetResponse,
  type BudgetStatus
} from '~/schemas/alerts'

const api = useApi()

// ── Read state ─────────────────────────────────────────────────────────────
const velocity = ref<AlertVelocity | null>(null)
const active = ref<AlertsActive | null>(null)
const history = ref<AlertsHistory | null>(null)
const rules = ref<AlertsRules | null>(null)
const channels = ref<AlertChannels | null>(null)
const budget = ref<BudgetResponse | null>(null)
const budgetStatus = ref<BudgetStatus | null>(null)
const loadError = ref<string | null>(null)

// ── Helpers ────────────────────────────────────────────────────────────────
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

function fmtUsd(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  return `$${n.toFixed(2)}`
}

function fmtPct(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  return `${n.toFixed(0)}%`
}

function fmtTs(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—'
  return new Date(n * 1000).toLocaleString()
}

async function loadAll(): Promise<void> {
  loadError.value = null
  try {
    const [v, a, h, r, c, b, s] = await Promise.all([
      api.get('/alerts/velocity', alertVelocitySchema),
      api.get('/alerts/active', alertsActiveSchema),
      api.get('/alerts/history', alertsHistorySchema),
      api.get('/alerts/rules', alertsRulesSchema),
      api.get('/alert-channels', alertChannelsSchema),
      api.get('/budget', budgetResponseSchema),
      api.get('/budget/status', budgetStatusSchema)
    ])
    velocity.value = v
    active.value = a
    history.value = h
    rules.value = r
    channels.value = c
    budget.value = b
    budgetStatus.value = s
  } catch (err: unknown) {
    loadError.value = fmtError(err)
  }
}

onMounted(loadAll)

// ── Create rule form ───────────────────────────────────────────────────────
const ruleType = ref<string>('threshold')
const ruleThreshold = ref<string>('')
const ruleChannels = ref<string>('banner')
const ruleCooldown = ref<string>('30')
const ruleMessage = ref<string | null>(null)
const ruleError = ref<string | null>(null)

async function createRule(): Promise<void> {
  ruleMessage.value = null
  ruleError.value = null
  const parsed = alertRuleCreateSchema.safeParse({
    type: ruleType.value,
    threshold: Number(ruleThreshold.value),
    channels: ruleChannels.value
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean),
    cooldown_min: Number(ruleCooldown.value),
    enabled: true
  })
  if (!parsed.success) {
    ruleError.value = fmtError(parsed.error)
    return
  }
  try {
    const res = await postJson('/alerts/rules', alertRuleCreateResponseSchema, parsed.data)
    if (res.ok) {
      ruleMessage.value = `Rule created (id: ${res.id ?? '?'})`
      await loadAll()
    } else {
      ruleError.value = res.error ?? 'Failed to create rule'
    }
  } catch (err: unknown) {
    ruleError.value = fmtError(err)
  }
}

// ── Channel config form ────────────────────────────────────────────────────
const chMinSeverity = ref<string>('warning')
const chWebhook = ref<string>('')
const chSlack = ref<string>('')
const chDiscord = ref<string>('')
const chCostSpike = ref<boolean>(true)
const chErrorRate = ref<boolean>(true)
const chPosture = ref<boolean>(true)
const chMessage = ref<string | null>(null)
const chError = ref<string | null>(null)
const chTestTarget = ref<string>('all')
const chTestSeverity = ref<string>('warning')

async function saveChannels(): Promise<void> {
  chMessage.value = null
  chError.value = null
  const parsed = alertChannelsRequestSchema.safeParse({
    webhook_url: chWebhook.value,
    slack_webhook_url: chSlack.value,
    discord_webhook_url: chDiscord.value,
    cost_spike_alerts: chCostSpike.value,
    agent_error_rate_alerts: chErrorRate.value,
    security_posture_changes: chPosture.value,
    min_severity: chMinSeverity.value
  })
  if (!parsed.success) {
    chError.value = fmtError(parsed.error)
    return
  }
  try {
    const res = await postJson('/alert-channels', alertChannelsSaveResponseSchema, parsed.data)
    if (res.ok) {
      chMessage.value = 'Channels saved'
      await loadAll()
    } else {
      chError.value = res.error ?? 'Failed to save channels'
    }
  } catch (err: unknown) {
    chError.value = fmtError(err)
  }
}

async function testChannels(): Promise<void> {
  chMessage.value = null
  chError.value = null
  const parsed = alertChannelsTestRequestSchema.safeParse({
    target: chTestTarget.value,
    severity: chTestSeverity.value
  })
  if (!parsed.success) {
    chError.value = fmtError(parsed.error)
    return
  }
  try {
    const res = await postJson('/alert-channels/test', alertChannelsTestResponseSchema, parsed.data)
    if (res.ok) {
      chMessage.value = `Test sent to: ${(res.sent ?? []).join(', ') || 'none'}`
    } else {
      chError.value = res.error ?? 'Test failed'
    }
  } catch (err: unknown) {
    chError.value = fmtError(err)
  }
}

// ── Budget config form ─────────────────────────────────────────────────────
const bgDaily = ref<string>('')
const bgWeekly = ref<string>('')
const bgMonthly = ref<string>('')
const bgWarningPct = ref<string>('')
const bgMessage = ref<string | null>(null)
const bgError = ref<string | null>(null)

async function saveBudget(): Promise<void> {
  bgMessage.value = null
  bgError.value = null
  const parsed = budgetConfigRequestSchema.safeParse({
    daily_limit: bgDaily.value === '' ? null : Number(bgDaily.value),
    weekly_limit: bgWeekly.value === '' ? null : Number(bgWeekly.value),
    monthly_limit: bgMonthly.value === '' ? null : Number(bgMonthly.value),
    warning_threshold_pct: bgWarningPct.value === '' ? null : Number(bgWarningPct.value)
  })
  if (!parsed.success) {
    bgError.value = fmtError(parsed.error)
    return
  }
  try {
    const res = await postJson('/budget/config', budgetConfigSaveResponseSchema, parsed.data)
    if (res.ok) {
      bgMessage.value = 'Budget config saved'
      await loadAll()
    } else if (res.auto_pause_pro_required) {
      bgMessage.value = res.message ?? 'Auto-pause requires Pro'
      await loadAll()
    } else {
      bgError.value = res.error ?? 'Failed to save budget config'
    }
  } catch (err: unknown) {
    bgError.value = fmtError(err)
  }
}

async function pauseBudget(): Promise<void> {
  bgMessage.value = null
  bgError.value = null
  try {
    const res = await postJson('/budget/pause', budgetPauseResponseSchema, {})
    bgMessage.value = res.ok ? 'Gateway paused' : 'Pause failed'
    await loadAll()
  } catch (err: unknown) {
    bgError.value = fmtError(err)
  }
}

async function resumeBudget(): Promise<void> {
  bgMessage.value = null
  bgError.value = null
  try {
    const res = await postJson('/budget/resume', budgetResumeResponseSchema, {})
    bgMessage.value = res.ok ? 'Gateway resumed' : 'Resume failed'
    await loadAll()
  } catch (err: unknown) {
    bgError.value = fmtError(err)
  }
}

const velocityActive = computed<boolean>(() => velocity.value?.active === true)

const sectionClass =
  'rounded-lg border border-gray-200 dark:border-gray-800 p-4 flex flex-col gap-3'
const labelClass = 'text-[10px] font-semibold uppercase tracking-widest text-muted'
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Alerts &amp; Budget</h1>
      <p class="text-muted">
        Alert rules, active alerts, notification channels, and budget caps.
      </p>
    </div>

    <div v-if="loadError" class="rounded-lg border border-red-500 bg-red-500/10 p-4 text-sm">
      Failed to load: {{ loadError }}
    </div>

    <!-- Velocity -->
    <section :class="sectionClass">
      <div class="flex items-center justify-between">
        <h2 class="font-medium">Token velocity</h2>
        <span
          class="rounded-full px-2 py-0.5 text-xs font-medium"
          :class="velocityActive ? 'bg-red-500/15 text-red-600 dark:text-red-400' : 'bg-green-500/15 text-green-600 dark:text-green-400'"
        >
          {{ velocityActive ? 'threshold breached' : 'nominal' }}
        </span>
      </div>
      <dl v-if="velocity" class="grid grid-cols-2 gap-3 text-sm sm:grid-cols-3">
        <div>
          <dt :class="labelClass">Tokens / 2 min</dt>
          <dd class="font-mono">{{ velocity.tokensIn2Min?.toLocaleString() ?? '—' }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Cost / min</dt>
          <dd class="font-mono">{{ fmtUsd(velocity.costPerMin) }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Consecutive tools</dt>
          <dd class="font-mono">{{ velocity.maxConsecutiveTools ?? '—' }}</dd>
        </div>
      </dl>
      <ul v-if="velocity?.reasons?.length" class="flex flex-col gap-1 text-sm text-muted">
        <li v-for="reason in velocity.reasons" :key="reason">{{ reason }}</li>
      </ul>
    </section>

    <!-- Budget -->
    <section :class="sectionClass">
      <div class="flex items-center justify-between">
        <h2 class="font-medium">Budget</h2>
        <span
          class="rounded-full px-2 py-0.5 text-xs font-medium"
          :class="budgetStatus?.paused ? 'bg-red-500/15 text-red-600 dark:text-red-400' : 'bg-green-500/15 text-green-600 dark:text-green-400'"
        >
          {{ budgetStatus?.paused ? 'paused' : 'active' }}
        </span>
      </div>

      <dl v-if="budgetStatus" class="grid grid-cols-2 gap-3 text-sm sm:grid-cols-3">
        <div>
          <dt :class="labelClass">Daily</dt>
          <dd class="font-mono">{{ fmtUsd(budgetStatus.daily_spent) }} / {{ fmtUsd(budgetStatus.daily_limit) }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Weekly</dt>
          <dd class="font-mono">{{ fmtUsd(budgetStatus.weekly_spent) }} / {{ fmtUsd(budgetStatus.weekly_limit) }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Monthly</dt>
          <dd class="font-mono">{{ fmtUsd(budgetStatus.monthly_spent) }} / {{ fmtUsd(budgetStatus.monthly_limit) }}</dd>
        </div>
      </dl>

      <div class="flex flex-wrap gap-2">
        <button
          type="button"
          class="rounded-md border border-red-500/40 px-3 py-1.5 text-sm text-red-600 dark:text-red-400 hover:bg-red-500/10"
          @click="pauseBudget"
        >
          Pause gateway
        </button>
        <button
          type="button"
          class="rounded-md border px-3 py-1.5 text-sm hover:bg-gray-100 dark:hover:bg-gray-800"
          @click="resumeBudget"
        >
          Resume gateway
        </button>
      </div>
      <p v-if="bgMessage" class="text-sm text-green-600 dark:text-green-400">{{ bgMessage }}</p>
      <p v-if="bgError" class="text-sm text-red-600 dark:text-red-400">{{ bgError }}</p>

      <div class="flex flex-col gap-2 border-t border-gray-200 dark:border-gray-800 pt-3">
        <h3 class="text-sm font-medium">Limits</h3>
        <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
          <input v-model="bgDaily" type="number" placeholder="Daily limit" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
          <input v-model="bgWeekly" type="number" placeholder="Weekly limit" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
          <input v-model="bgMonthly" type="number" placeholder="Monthly limit" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
          <input v-model="bgWarningPct" type="number" placeholder="Warning %" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
        </div>
        <button
          type="button"
          class="self-start rounded-md border px-3 py-1.5 text-sm hover:bg-gray-100 dark:hover:bg-gray-800"
          @click="saveBudget"
        >
          Save budget
        </button>
      </div>
    </section>

    <!-- Active alerts -->
    <section :class="sectionClass">
      <h2 class="font-medium">Active alerts</h2>
      <p v-if="!active?.alerts.length" class="text-sm text-muted">No active (unacknowledged) alerts.</p>
      <ul v-else class="flex flex-col gap-2">
        <li
          v-for="(alert, i) in active.alerts"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex flex-col gap-1"
        >
          <div class="flex items-center gap-2">
            <span class="font-mono text-xs text-muted">{{ alert.type }}</span>
            <span class="text-muted">{{ fmtTs(alert.fired_at) }}</span>
          </div>
          <div>{{ alert.message }}</div>
        </li>
      </ul>
    </section>

    <!-- Rules -->
    <section :class="sectionClass">
      <h2 class="font-medium">Alert rules</h2>
      <p v-if="!rules?.rules.length" class="text-sm text-muted">No alert rules configured.</p>
      <ul v-else class="flex flex-col gap-2">
        <li
          v-for="(rule, i) in rules.rules"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex items-center justify-between"
        >
          <span class="font-mono text-xs">{{ String(rule.id ?? rule.type ?? 'rule') }}</span>
          <span class="text-muted">{{ String(rule.type ?? '') }}</span>
        </li>
      </ul>

      <div class="flex flex-col gap-2 border-t border-gray-200 dark:border-gray-800 pt-3">
        <h3 class="text-sm font-medium">New rule</h3>
        <div class="grid grid-cols-2 gap-2 sm:grid-cols-4">
          <select v-model="ruleType" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm">
            <option value="threshold">threshold</option>
            <option value="spike">spike</option>
            <option value="token_spike">token_spike</option>
            <option value="anomaly">anomaly</option>
            <option value="agent_down">agent_down</option>
            <option value="unproductive_burn">unproductive_burn</option>
          </select>
          <input v-model="ruleThreshold" type="number" placeholder="Threshold" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
          <input v-model="ruleChannels" type="text" placeholder="channels (comma)" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
          <input v-model="ruleCooldown" type="number" placeholder="Cooldown min" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
        </div>
        <button
          type="button"
          class="self-start rounded-md border px-3 py-1.5 text-sm hover:bg-gray-100 dark:hover:bg-gray-800"
          @click="createRule"
        >
          Create rule
        </button>
        <p v-if="ruleMessage" class="text-sm text-green-600 dark:text-green-400">{{ ruleMessage }}</p>
        <p v-if="ruleError" class="text-sm text-red-600 dark:text-red-400">{{ ruleError }}</p>
      </div>
    </section>

    <!-- Channels -->
    <section :class="sectionClass">
      <h2 class="font-medium">Notification channels</h2>
      <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <input v-model="chWebhook" type="text" placeholder="Webhook URL" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
        <input v-model="chSlack" type="text" placeholder="Slack webhook" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
        <input v-model="chDiscord" type="text" placeholder="Discord webhook" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
        <select v-model="chMinSeverity" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm">
          <option value="info">info</option>
          <option value="warning">warning</option>
          <option value="critical">critical</option>
        </select>
      </div>
      <div class="flex flex-wrap gap-4 text-sm">
        <label class="flex items-center gap-2"><input v-model="chCostSpike" type="checkbox" /> Cost spike</label>
        <label class="flex items-center gap-2"><input v-model="chErrorRate" type="checkbox" /> Agent error rate</label>
        <label class="flex items-center gap-2"><input v-model="chPosture" type="checkbox" /> Security posture</label>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <button type="button" class="rounded-md border px-3 py-1.5 text-sm hover:bg-gray-100 dark:hover:bg-gray-800" @click="saveChannels">
          Save channels
        </button>
        <select v-model="chTestTarget" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm">
          <option value="all">all</option>
          <option value="generic">generic</option>
          <option value="slack">slack</option>
          <option value="discord">discord</option>
        </select>
        <button type="button" class="rounded-md border px-3 py-1.5 text-sm hover:bg-gray-100 dark:hover:bg-gray-800" @click="testChannels">
          Send test
        </button>
      </div>
      <p v-if="chMessage" class="text-sm text-green-600 dark:text-green-400">{{ chMessage }}</p>
      <p v-if="chError" class="text-sm text-red-600 dark:text-red-400">{{ chError }}</p>
    </section>
  </div>
</template>
