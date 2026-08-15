<script setup lang="ts">
import type {
  SubagentsResponse,
  OrchestrationResponse,
  RunLedgerResponse,
  TaskRunsResponse,
  DelegationTreeResponse
} from '~/schemas/subagents'
import {
  subagentsResponseSchema,
  orchestrationResponseSchema,
  runLedgerResponseSchema,
  taskRunsResponseSchema,
  delegationTreeResponseSchema
} from '~/schemas/subagents'

const { fmtUsd, fmtTokens, fmtInt, fmtMs, fmtDateMs } = useFormat()

const subagents = ref<SubagentsResponse | null>(null)
const orchestration = ref<OrchestrationResponse | null>(null)
const runLedger = ref<RunLedgerResponse | null>(null)
const taskRuns = ref<TaskRunsResponse | null>(null)
const delegationTree = ref<DelegationTreeResponse | null>(null)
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
        subagents.value = await api.get('/subagents', subagentsResponseSchema)
      } catch (e: unknown) {
        errs.push(`subagents: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        orchestration.value = await api.get('/orchestration', orchestrationResponseSchema)
      } catch (e: unknown) {
        errs.push(`orchestration: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        runLedger.value = await api.get('/run-ledger', runLedgerResponseSchema)
      } catch (e: unknown) {
        errs.push(`run-ledger: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        taskRuns.value = await api.get('/task-runs', taskRunsResponseSchema)
      } catch (e: unknown) {
        errs.push(`task-runs: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        delegationTree.value = await api.get('/delegation-tree', delegationTreeResponseSchema)
      } catch (e: unknown) {
        errs.push(`delegation-tree: ${errorText(e)}`)
      }
    })()
  ]
  await Promise.all(jobs)
  errors.value = errs
  loading.value = false
})

const counts = computed(() => subagents.value?.counts ?? {})

function statusBadge(status: string | null | undefined): string {
  const s = (status ?? 'unknown').toLowerCase()
  if (s === 'active' || s === 'running') return 'bg-green-500/15 text-green-600 dark:text-green-400'
  if (s === 'idle' || s === 'succeeded' || s === 'success' || s === 'done') return 'bg-yellow-500/15 text-yellow-600 dark:text-yellow-400'
  if (s === 'failed' || s === 'error') return 'bg-red-500/15 text-red-600 dark:text-red-400'
  if (s === 'stale' || s === 'pending') return 'bg-gray-500/15 text-gray-500'
  return 'bg-gray-500/15 text-gray-500'
}
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Sub agents</h1>
      <p class="text-muted">
        Sub-agent runs, orchestration status, background run ledger, task
        registry and the delegation tree.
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
      <div class="grid grid-cols-2 md:grid-cols-5 gap-3">
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">Total</div>
          <div class="text-2xl font-semibold">{{ fmtInt(counts.total) }}</div>
        </div>
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">Active</div>
          <div class="text-2xl font-semibold text-green-600 dark:text-green-400">{{ fmtInt(counts.active) }}</div>
        </div>
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">Idle</div>
          <div class="text-2xl font-semibold">{{ fmtInt(counts.idle) }}</div>
        </div>
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">Stale</div>
          <div class="text-2xl font-semibold text-gray-500">{{ fmtInt(counts.stale) }}</div>
        </div>
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">Failed</div>
          <div class="text-2xl font-semibold text-red-600 dark:text-red-400">{{ fmtInt(counts.failed) }}</div>
        </div>
      </div>

      <!-- Subagents table -->
      <div class="rounded-lg border p-4">
        <h2 class="font-medium mb-3">
          Sub-agent runs
          <span v-if="orchestration?.summary" class="text-sm text-muted font-normal">
            · {{ fmtInt(orchestration.summary.active) }} active · {{ fmtUsd(orchestration.summary.total_cost_usd) }} cost
          </span>
        </h2>
        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-xs uppercase tracking-widest text-muted">
                <th class="py-1.5">Name</th>
                <th class="py-1.5">Status</th>
                <th class="py-1.5">Model</th>
                <th class="py-1.5 text-right">Depth</th>
                <th class="py-1.5 text-right">Tokens</th>
                <th class="py-1.5 text-right">Cost</th>
                <th class="py-1.5 text-right">Runtime</th>
                <th class="py-1.5 text-right">Started</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in subagents?.subagents ?? []" :key="s.key ?? s.sessionId ?? 'subagent'" class="border-t border-gray-200 dark:border-gray-700">
                <td class="py-1.5">
                  <div class="font-medium">{{ s.displayName ?? s.key ?? '—' }}</div>
                  <div v-if="s.error" class="text-xs text-red-600 dark:text-red-400 truncate max-w-[16rem]">{{ s.error }}</div>
                </td>
                <td class="py-1.5">
                  <span class="inline-block rounded-full px-2 py-0.5 text-xs font-medium" :class="statusBadge(s.status)">
                    {{ s.status ?? 'unknown' }}
                  </span>
                </td>
                <td class="py-1.5 font-mono text-xs">{{ s.model ?? '—' }}</td>
                <td class="py-1.5 text-right">{{ s.depth ?? '—' }}</td>
                <td class="py-1.5 text-right">{{ fmtTokens(s.totalTokens) }}</td>
                <td class="py-1.5 text-right">{{ fmtUsd(s.costUsd) }}</td>
                <td class="py-1.5 text-right">{{ fmtMs(s.runtimeMs) }}</td>
                <td class="py-1.5 text-right text-xs text-muted">{{ fmtDateMs(s.startedAt) }}</td>
              </tr>
              <tr v-if="!(subagents?.subagents?.length)">
                <td colspan="8" class="py-2 text-muted">No sub-agents recorded yet.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Delegation tree -->
      <div class="rounded-lg border p-4">
        <h2 class="font-medium mb-3">
          Delegation tree
          <span class="text-sm text-muted font-normal">
            · {{ fmtInt(delegationTree?.total_subagents) }} sub-agents · {{ fmtUsd(delegationTree?.total_chain_cost_usd) }} total
          </span>
        </h2>
        <div class="flex flex-col gap-3">
          <div
            v-for="chain in delegationTree?.chains ?? []"
            :key="chain.parent_key ?? 'chain'"
            class="rounded bg-gray-100 dark:bg-gray-800/60 p-3"
          >
            <div class="flex items-center justify-between">
              <div class="font-medium">{{ chain.parent_display ?? chain.parent_key ?? '—' }}</div>
              <div class="text-sm text-muted">{{ fmtTokens(chain.chain_tokens) }} tok · {{ fmtUsd(chain.chain_cost_usd) }}</div>
            </div>
            <div class="mt-2 flex flex-col gap-1.5 pl-4 border-l-2 border-gray-200 dark:border-gray-700">
              <div
                v-for="c in chain.children ?? []"
                :key="c.key ?? 'child'"
                class="flex items-center justify-between text-sm"
              >
                <span class="min-w-0 truncate">
                  <span class="inline-block rounded-full px-2 py-0.5 text-xs font-medium mr-1" :class="statusBadge(c.status)">
                    {{ c.status ?? 'unknown' }}
                  </span>
                  <span class="font-mono text-xs">{{ c.label ?? '—' }}</span>
                </span>
                <span class="text-muted text-xs">{{ fmtTokens(c.total_tokens) }} · {{ fmtUsd(c.cost_usd) }}</span>
              </div>
            </div>
          </div>
          <div v-if="!(delegationTree?.chains?.length)" class="text-sm text-muted">
            No delegation chains recorded yet.
          </div>
        </div>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <!-- Run ledger lanes -->
        <div class="rounded-lg border p-4">
          <h2 class="font-medium mb-3">Run ledger lanes</h2>
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-xs uppercase tracking-widest text-muted">
                <th class="py-1.5">Lane</th>
                <th class="py-1.5 text-right">Total</th>
                <th class="py-1.5 text-right">Running</th>
                <th class="py-1.5 text-right">Queued</th>
                <th class="py-1.5 text-right">Failed</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="lane in runLedger?.lanes ?? []" :key="lane.lane ?? 'lane'" class="border-t border-gray-200 dark:border-gray-700">
                <td class="py-1.5 font-mono text-xs">{{ lane.lane ?? '—' }}</td>
                <td class="py-1.5 text-right">{{ fmtInt(lane.total) }}</td>
                <td class="py-1.5 text-right">{{ fmtInt(lane.running) }}</td>
                <td class="py-1.5 text-right">{{ fmtInt(lane.queued) }}</td>
                <td class="py-1.5 text-right">{{ fmtInt(lane.failed) }}</td>
              </tr>
              <tr v-if="!(runLedger?.lanes?.length)">
                <td colspan="5" class="py-2 text-muted">No lanes yet.</td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Task runs -->
        <div class="rounded-lg border p-4">
          <h2 class="font-medium mb-3">Task runs</h2>
          <div v-if="taskRuns?.note" class="text-sm text-muted mb-2">{{ taskRuns.note }}</div>
          <div v-if="taskRuns?.error" class="text-sm text-red-600 dark:text-red-400 mb-2">{{ taskRuns.error }}</div>
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-xs uppercase tracking-widest text-muted">
                <th class="py-1.5">Task</th>
                <th class="py-1.5">Status</th>
                <th class="py-1.5 text-right">Duration</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="t in (taskRuns?.tasks ?? []).slice(0, 20)" :key="t.task_id ?? 'task'" class="border-t border-gray-200 dark:border-gray-700">
                <td class="py-1.5 font-mono text-xs truncate max-w-[14rem]">{{ t.label ?? t.task_id ?? '—' }}</td>
                <td class="py-1.5">
                  <span class="inline-block rounded-full px-2 py-0.5 text-xs font-medium" :class="statusBadge(t.status)">
                    {{ t.status ?? 'unknown' }}
                  </span>
                </td>
                <td class="py-1.5 text-right">{{ fmtMs(t.duration_ms) }}</td>
              </tr>
              <tr v-if="!(taskRuns?.tasks?.length)">
                <td colspan="3" class="py-2 text-muted">No task runs yet.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>
  </div>
</template>
