<script setup lang="ts">
import {
  tracesResponseSchema,
  localAgentGraphResponseSchema,
  agentsResponseSchema,
  type TracesResponse,
  type LocalAgentGraphResponse,
  type AgentsResponse
} from '~/schemas/tracing'
import { formatCost, formatEpochMs, formatMs, formatTokens } from '~/utils/format'

const traces = ref<TracesResponse | null>(null)
const agentGraph = ref<LocalAgentGraphResponse | null>(null)
const agents = ref<AgentsResponse | null>(null)
const loading = ref(true)
const errorMessage = ref<string | null>(null)

function toMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

onMounted(async () => {
  const api = useApi()
  loading.value = true
  try {
    const [t, g, a] = await Promise.all([
      api.get('/traces', tracesResponseSchema),
      api.get('/local/agent-graph', localAgentGraphResponseSchema),
      api.get('/agents', agentsResponseSchema)
    ])
    traces.value = t
    agentGraph.value = g
    agents.value = a
  } catch (err: unknown) {
    errorMessage.value = toMessage(err)
  } finally {
    loading.value = false
  }
})

function traceHref(traceId: string | null | undefined): string {
  return traceId ? `/tracing/${traceId}` : ''
}

function statusClass(status: string | null | undefined): string {
  if (status === 'ok') return 'bg-green-100 text-green-800 dark:bg-green-900/40 dark:text-green-300'
  if (status === 'error') return 'bg-red-100 text-red-800 dark:bg-red-900/40 dark:text-red-300'
  return 'bg-gray-100 text-gray-700 dark:bg-gray-800 dark:text-gray-300'
}

function runningClass(running: boolean | null | undefined): string {
  if (running === true) return 'text-green-600 dark:text-green-400'
  return 'text-muted'
}
</script>

<template>
  <div class="p-6">
    <h1 class="text-2xl font-bold mb-1">Tracing</h1>
    <p class="text-muted mb-6">
      Trace summaries, the OpenClaw agent graph, and registered agents. Select a
      trace to inspect its span waterfall.
    </p>

    <div v-if="loading" class="text-muted text-sm">Loading…</div>
    <div v-else-if="errorMessage" class="rounded-lg border border-red-300 bg-red-50 p-4 text-sm text-red-700 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300">
      {{ errorMessage }}
    </div>

    <template v-else>
      <!-- Agent graph -->
      <section class="mb-6">
        <h2 class="text-lg font-semibold mb-3">Agent graph</h2>
        <div v-if="agentGraph" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
          <div
            v-for="node in agentGraph.nodes"
            :key="node.id ?? node.agent_id"
            class="rounded-lg border p-4"
          >
            <div class="flex items-center justify-between mb-2">
              <span class="font-medium truncate">{{ node.label ?? node.id ?? '—' }}</span>
              <span class="font-mono text-xs text-muted">{{ node.agent_type ?? '—' }}</span>
            </div>
            <dl class="grid grid-cols-2 gap-x-3 gap-y-1 text-sm">
              <dt class="text-muted">Sessions</dt>
              <dd class="text-right font-mono">{{ node.session_count ?? '—' }}</dd>
              <dt class="text-muted">Spans</dt>
              <dd class="text-right font-mono">{{ node.span_count ?? '—' }}</dd>
              <dt class="text-muted">Tokens</dt>
              <dd class="text-right font-mono">{{ formatTokens(node.total_tokens) }}</dd>
              <dt class="text-muted">Cost</dt>
              <dd class="text-right font-mono">{{ formatCost(node.cost_usd) }}</dd>
            </dl>
          </div>
          <div v-if="agentGraph.nodes.length === 0" class="text-muted text-sm">
            No agent nodes reported.
          </div>
        </div>
        <div v-if="agentGraph && (agentGraph.edges?.length ?? 0) > 0" class="mt-2 text-xs text-muted">
          {{ agentGraph.edges?.length }} graph edge(s) reported.
        </div>
      </section>

      <!-- Agents -->
      <section class="mb-6">
        <h2 class="text-lg font-semibold mb-3">Agents</h2>
        <div v-if="agents" class="flex flex-col gap-2">
          <div
            v-for="agent in agents.agents"
            :key="agent.name ?? agent.displayName"
            class="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg border px-4 py-3"
          >
            <div class="min-w-0">
              <div class="font-medium">{{ agent.displayName ?? agent.name ?? '—' }}</div>
              <div class="font-mono text-xs text-muted">{{ agent.name ?? '—' }}</div>
            </div>
            <span class="text-sm" :class="runningClass(agent.running)">
              {{ agent.running ? '● running' : '○ stopped' }}
            </span>
            <span class="text-xs text-muted">{{ agent.sessionCount ?? 0 }} sessions</span>
            <span class="text-xs text-muted truncate">{{ agent.workspace ?? '—' }}</span>
            <div class="ml-auto flex flex-wrap gap-1">
              <span
                v-for="cap in agent.capabilities ?? []"
                :key="cap"
                class="rounded bg-gray-100 px-1.5 py-0.5 text-[10px] font-mono text-gray-600 dark:bg-gray-800 dark:text-gray-300"
              >
                {{ cap }}
              </span>
            </div>
          </div>
        </div>
      </section>

      <!-- Traces table -->
      <section>
        <div class="flex items-center justify-between mb-3">
          <h2 class="text-lg font-semibold">Traces</h2>
          <span class="text-xs text-muted">{{ traces?.total ?? traces?.traces.length ?? 0 }} total</span>
        </div>
        <div class="overflow-x-auto rounded-lg border">
          <table class="w-full text-sm">
            <thead class="bg-muted text-left text-xs uppercase tracking-wide text-muted">
              <tr>
                <th class="px-3 py-2">Trace</th>
                <th class="px-3 py-2">Model</th>
                <th class="px-3 py-2">Status</th>
                <th class="px-3 py-2 text-right">Spans</th>
                <th class="px-3 py-2 text-right">Duration</th>
                <th class="px-3 py-2 text-right">Tokens</th>
                <th class="px-3 py-2 text-right">Cost</th>
                <th class="px-3 py-2">Started</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-200 dark:divide-gray-700">
              <tr v-for="trace in traces?.traces ?? []" :key="trace.trace_id ?? trace.name">
                <td class="px-3 py-2 max-w-xs">
                  <NuxtLink
                    :to="traceHref(trace.trace_id)"
                    class="font-mono text-xs text-primary-600 hover:underline dark:text-primary-400"
                  >
                    {{ (trace.trace_id ?? trace.name ?? '—').slice(0, 12) }}…
                  </NuxtLink>
                  <div class="text-xs text-muted truncate" :title="trace.title ?? ''">
                    {{ trace.title ?? '—' }}
                  </div>
                </td>
                <td class="px-3 py-2 font-mono text-xs">{{ trace.model ?? '—' }}</td>
                <td class="px-3 py-2">
                  <span class="rounded px-1.5 py-0.5 text-xs" :class="statusClass(trace.status)">
                    {{ trace.status ?? '—' }}
                  </span>
                </td>
                <td class="px-3 py-2 text-right font-mono">{{ trace.span_count ?? '—' }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatMs(trace.duration_ms) }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatTokens(trace.total_tokens) }}</td>
                <td class="px-3 py-2 text-right font-mono">{{ formatCost(trace.total_cost_usd) }}</td>
                <td class="px-3 py-2 text-xs text-muted">{{ formatEpochMs(trace.start_ms) }}</td>
              </tr>
              <tr v-if="(traces?.traces.length ?? 0) === 0">
                <td colspan="8" class="px-3 py-4 text-center text-muted">No traces.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </div>
</template>
