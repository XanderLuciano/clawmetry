<script setup lang="ts">
import { z } from 'zod'
import { useApi, parseOrThrow } from '~/composables/useApi'
import {
  toolPolicyResponseSchema,
  approvalsAuditResponseSchema,
  policyReplayRequestSchema,
  policyReplayResponseSchema,
  type ToolPolicyResponse,
  type ApprovalsAuditResponse,
  type PolicyReplayResponse
} from '~/schemas/toolPolicy'

const api = useApi()

const policy = ref<ToolPolicyResponse | null>(null)
const audit = ref<ApprovalsAuditResponse | null>(null)
const loadError = ref<string | null>(null)

function fmtError(err: unknown): string {
  if (err instanceof z.ZodError) {
    return err.issues
      .map((i) => `${i.path.join('.') || 'value'}: ${i.message}`)
      .join('; ')
  }
  return err instanceof Error ? err.message : String(err)
}

async function loadAll(): Promise<void> {
  loadError.value = null
  try {
    const [p, a] = await Promise.all([
      api.get('/tool-policy', toolPolicyResponseSchema),
      api.get('/approvals-audit', approvalsAuditResponseSchema)
    ])
    policy.value = p
    audit.value = a
  } catch (err: unknown) {
    loadError.value = fmtError(err)
  }
}

onMounted(loadAll)

// ── Policy replay ──────────────────────────────────────────────────────────
const replayPolicyText = ref<string>('{"tool": "exec", "match": {"command_regex": "rm -rf"}}')
const replayDays = ref<string>('14')
const replayResult = ref<PolicyReplayResponse | null>(null)
const replayError = ref<string | null>(null)
const replayBusy = ref<boolean>(false)

async function runReplay(): Promise<void> {
  replayError.value = null
  replayResult.value = null
  let policyValue: unknown
  try {
    policyValue = JSON.parse(replayPolicyText.value)
  } catch (err: unknown) {
    replayError.value = `Invalid JSON: ${err instanceof Error ? err.message : String(err)}`
    return
  }
  const parsed = policyReplayRequestSchema.safeParse({
    policy: policyValue,
    days: replayDays.value === '' ? undefined : Number(replayDays.value)
  })
  if (!parsed.success) {
    replayError.value = fmtError(parsed.error)
    return
  }
  replayBusy.value = true
  try {
    const raw: unknown = await $fetch<unknown>('/policy/replay', {
      baseURL: api.apiBase,
      method: 'POST',
      body: parsed.data
    })
    replayResult.value = parseOrThrow('/policy/replay', policyReplayResponseSchema, raw)
  } catch (err: unknown) {
    replayError.value = fmtError(err)
  } finally {
    replayBusy.value = false
  }
}

function modeClass(mode: string | null | undefined): string {
  if (mode === 'all') return 'text-red-600 dark:text-red-400'
  if (mode === 'non-main' || mode === 'nonmain') return 'text-orange-600 dark:text-orange-400'
  return 'text-green-600 dark:text-green-400'
}

const sectionClass =
  'rounded-lg border border-gray-200 dark:border-gray-800 p-4 flex flex-col gap-3'
const labelClass = 'text-[10px] font-semibold uppercase tracking-widest text-muted'
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Tool policy</h1>
      <p class="text-muted">
        Per-agent sandbox posture, exec-approval audit, and policy replay.
      </p>
    </div>

    <div v-if="loadError" class="rounded-lg border border-red-500 bg-red-500/10 p-4 text-sm">
      Failed to load: {{ loadError }}
    </div>

    <!-- Summary -->
    <section v-if="policy?.summary" :class="sectionClass">
      <h2 class="font-medium">Governance posture</h2>
      <dl class="grid grid-cols-2 gap-3 text-sm sm:grid-cols-5">
        <div>
          <dt :class="labelClass">Agents</dt>
          <dd class="font-mono">{{ policy.summary.agent_count }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Sandboxed</dt>
          <dd class="font-mono">{{ policy.summary.sandboxed_agents }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Strongest mode</dt>
          <dd class="font-mono" :class="modeClass(policy.summary.strongest_mode)">{{ policy.summary.strongest_mode }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Allowed tools</dt>
          <dd class="font-mono">{{ policy.summary.total_allowed_tools }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Denied tools</dt>
          <dd class="font-mono">{{ policy.summary.total_denied_tools }}</dd>
        </div>
      </dl>
    </section>

    <!-- Agents -->
    <section :class="sectionClass">
      <h2 class="font-medium">Agents ({{ policy?.agents.length ?? 0 }})</h2>
      <ul class="flex flex-col gap-2">
        <li
          v-for="(agent, i) in policy?.agents ?? []"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex flex-col gap-2"
        >
          <div class="flex items-center gap-2">
            <span class="font-mono font-medium">{{ agent.agent_id }}</span>
            <span class="text-muted">sandbox: <span :class="modeClass(agent.sandbox_mode)">{{ agent.sandbox_mode }}</span></span>
            <span class="text-muted">· elevated: {{ agent.elevated_enabled ? 'enabled' : 'off' }}</span>
            <span class="text-muted">· allow {{ agent.allow_count }} / deny {{ agent.deny_count }}</span>
          </div>
          <div v-if="agent.deny?.length" class="flex flex-wrap gap-1">
            <span
              v-for="tool in agent.deny"
              :key="tool"
              class="rounded-full bg-gray-100 dark:bg-gray-800 px-2 py-0.5 text-xs font-mono text-muted"
            >
              {{ tool }}
            </span>
          </div>
        </li>
      </ul>
    </section>

    <!-- Approvals audit -->
    <section :class="sectionClass">
      <h2 class="font-medium">Exec-approval audit</h2>
      <dl v-if="audit?.summary" class="grid grid-cols-2 gap-3 text-sm sm:grid-cols-5">
        <div><dt :class="labelClass">Total</dt><dd class="font-mono">{{ audit.summary.total }}</dd></div>
        <div><dt :class="labelClass">Pending</dt><dd class="font-mono">{{ audit.summary.pending }}</dd></div>
        <div><dt :class="labelClass">Approved</dt><dd class="font-mono">{{ audit.summary.approved }}</dd></div>
        <div><dt :class="labelClass">Denied</dt><dd class="font-mono">{{ audit.summary.denied }}</dd></div>
        <div><dt :class="labelClass">Simulated</dt><dd class="font-mono">{{ audit.summary.simulated }}</dd></div>
      </dl>
      <ul v-if="audit?.decisions.length" class="flex flex-col gap-2">
        <li
          v-for="(d, i) in audit.decisions"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex flex-col gap-1"
        >
          <div class="flex items-center gap-2">
            <span class="font-mono text-xs text-muted">{{ d.action }}</span>
            <span class="font-mono text-xs">{{ d.status }}</span>
            <span v-if="d.decision" class="font-mono text-xs">{{ d.decision }}</span>
          </div>
          <div v-if="d.args_preview" class="font-mono text-xs text-muted truncate">{{ d.args_preview }}</div>
        </li>
      </ul>
      <p v-else class="text-sm text-muted">No approval decisions recorded.</p>
    </section>

    <!-- Policy replay -->
    <section :class="sectionClass">
      <h2 class="font-medium">Policy replay</h2>
      <p class="text-sm text-muted">
        Replay a candidate policy over recent tool-call history to preview what
        it would have paused. Pure read — nothing is created or blocked.
      </p>
      <textarea
        v-model="replayPolicyText"
        rows="3"
        class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm font-mono"
      />
      <div class="flex items-center gap-2">
        <input v-model="replayDays" type="number" min="1" max="30" class="rounded-md border border-gray-300 dark:border-gray-700 bg-transparent px-2 py-1.5 text-sm" />
        <button
          type="button"
          class="rounded-md border px-3 py-1.5 text-sm hover:bg-gray-100 dark:hover:bg-gray-800 disabled:opacity-50"
          :disabled="replayBusy"
          @click="runReplay"
        >
          {{ replayBusy ? 'Replaying…' : 'Run replay' }}
        </button>
      </div>
      <p v-if="replayError" class="text-sm text-red-600 dark:text-red-400">{{ replayError }}</p>
      <div v-if="replayResult" class="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
        <div>
          <dt :class="labelClass">Scanned events</dt>
          <dd class="font-mono">{{ replayResult.scanned_events ?? '—' }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Tool calls</dt>
          <dd class="font-mono">{{ replayResult.scanned_tool_calls ?? '—' }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Matches</dt>
          <dd class="font-mono">{{ replayResult.matches ?? '—' }}</dd>
        </div>
        <div>
          <dt :class="labelClass">Policy</dt>
          <dd class="font-mono truncate">{{ replayResult.policy ?? '—' }}</dd>
        </div>
      </div>
    </section>
  </div>
</template>
