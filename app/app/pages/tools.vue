<script setup lang="ts">
import type { ToolCatalogResponse, ToolCallsResponse, McpServersResponse } from '~/schemas/toolCatalog'
import {
  toolCatalogResponseSchema,
  toolCallsResponseSchema,
  mcpServersResponseSchema
} from '~/schemas/toolCatalog'

const { fmtUsd, fmtTokens, fmtInt, fmtMs, fmtPct, fmtDateMs } = useFormat()

const catalog = ref<ToolCatalogResponse | null>(null)
const mcpServers = ref<McpServersResponse | null>(null)
const toolCalls = ref<ToolCallsResponse | null>(null)
const selectedTool = ref<string | null>(null)
const callsLoading = ref(false)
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
        catalog.value = await api.get('/tool-catalog', toolCatalogResponseSchema)
      } catch (e: unknown) {
        errs.push(`tool-catalog: ${errorText(e)}`)
      }
    })(),
    (async () => {
      try {
        mcpServers.value = await api.get('/mcp-servers', mcpServersResponseSchema)
      } catch (e: unknown) {
        errs.push(`mcp-servers: ${errorText(e)}`)
      }
    })()
  ]
  await Promise.all(jobs)
  errors.value = errs
  loading.value = false
})

async function openTool(name: string): Promise<void> {
  const api = useApi()
  selectedTool.value = name
  toolCalls.value = null
  callsLoading.value = true
  try {
    toolCalls.value = await api.get(
      `/tool-catalog/${encodeURIComponent(name)}/calls`,
      toolCallsResponseSchema
    )
  } catch (e: unknown) {
    errors.value = [`tool calls: ${errorText(e)}`]
  } finally {
    callsLoading.value = false
  }
}

function provenanceBadge(prov: string | null | undefined): string {
  const p = (prov ?? 'unknown').toLowerCase()
  if (p === 'builtin') return 'bg-gray-500/15 text-gray-500'
  if (p === 'mcp') return 'bg-blue-500/15 text-blue-600 dark:text-blue-400'
  if (p === 'plugin') return 'bg-purple-500/15 text-purple-600 dark:text-purple-400'
  return 'bg-gray-500/15 text-gray-500'
}
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Tool catalog</h1>
      <p class="text-muted">
        Every tool by provenance, call count and latency, with per-call detail
        and a per-server MCP rollup.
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
      <!-- Totals -->
      <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">Tools</div>
          <div class="text-2xl font-semibold">{{ fmtInt(catalog?.totals?.tool_count) }}</div>
        </div>
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">Total calls</div>
          <div class="text-2xl font-semibold">{{ fmtInt(catalog?.totals?.total_calls) }}</div>
        </div>
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">Builtin universe</div>
          <div class="text-2xl font-semibold">{{ fmtInt(catalog?.totals?.builtin_universe) }}</div>
        </div>
        <div class="rounded-lg border p-4">
          <div class="text-xs uppercase tracking-widest text-muted">MCP servers</div>
          <div class="text-2xl font-semibold">{{ fmtInt(mcpServers?.totals?.server_count) }}</div>
        </div>
      </div>

      <!-- Tool catalog table -->
      <div class="rounded-lg border p-4">
        <h2 class="font-medium mb-3">Tools</h2>
        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-xs uppercase tracking-widest text-muted">
                <th class="py-1.5">Tool</th>
                <th class="py-1.5">Provenance</th>
                <th class="py-1.5">Provider</th>
                <th class="py-1.5 text-right">Calls</th>
                <th class="py-1.5 text-right">p50</th>
                <th class="py-1.5 text-right">p95</th>
                <th class="py-1.5 text-right">Errors</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="t in catalog?.tools ?? []" :key="t.name ?? 'tool'" class="border-t border-gray-200 dark:border-gray-700">
                <td class="py-1.5">
                  <button
                    type="button"
                    class="font-mono text-xs hover:underline text-left"
                    @click="openTool(t.name ?? '')"
                  >
                    {{ t.name ?? '—' }}
                  </button>
                </td>
                <td class="py-1.5">
                  <span class="inline-block rounded-full px-2 py-0.5 text-xs font-medium" :class="provenanceBadge(t.provenance)">
                    {{ t.provenance ?? '—' }}
                  </span>
                </td>
                <td class="py-1.5 font-mono text-xs">{{ t.provider ?? '—' }}</td>
                <td class="py-1.5 text-right">{{ fmtInt(t.calls) }}</td>
                <td class="py-1.5 text-right">{{ fmtMs(t.p50_ms) }}</td>
                <td class="py-1.5 text-right">{{ fmtMs(t.p95_ms) }}</td>
                <td class="py-1.5 text-right">{{ fmtInt(t.errors) }}</td>
              </tr>
              <tr v-if="!(catalog?.tools?.length)">
                <td colspan="7" class="py-2 text-muted">No tool calls recorded yet.</td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Drill-down -->
        <div v-if="selectedTool" class="mt-4 rounded bg-gray-100 dark:bg-gray-800/60 p-3">
          <div class="flex items-center justify-between mb-2">
            <div class="font-medium font-mono text-sm">{{ toolCalls?.name ?? selectedTool }}</div>
            <button type="button" class="text-xs text-muted hover:underline" @click="selectedTool = null">
              Close
            </button>
          </div>
          <div v-if="callsLoading" class="text-sm text-muted">Loading calls…</div>
          <div v-else-if="toolCalls?.calls?.length" class="flex flex-col gap-1">
            <div
              v-for="(c, i) in toolCalls.calls"
              :key="i"
              class="flex items-center justify-between text-sm"
            >
              <span class="text-xs text-muted">{{ fmtDateMs(c.ts_ms) }}</span>
              <span class="font-mono text-xs">{{ fmtMs(c.duration_ms) }}</span>
              <span
                class="inline-block rounded-full px-2 py-0.5 text-xs font-medium"
                :class="c.status === 'error' ? 'bg-red-500/15 text-red-600 dark:text-red-400' : 'bg-green-500/15 text-green-600 dark:text-green-400'"
              >
                {{ c.status ?? 'ok' }}
              </span>
            </div>
          </div>
          <div v-else class="text-sm text-muted">No recorded calls for this tool.</div>
        </div>
      </div>

      <!-- MCP servers -->
      <div class="rounded-lg border p-4">
        <h2 class="font-medium mb-3">MCP servers</h2>
        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-xs uppercase tracking-widest text-muted">
                <th class="py-1.5">Server</th>
                <th class="py-1.5 text-right">Calls</th>
                <th class="py-1.5 text-right">p95</th>
                <th class="py-1.5 text-right">Error rate</th>
                <th class="py-1.5 text-right">Tokens</th>
                <th class="py-1.5 text-right">Cost</th>
                <th class="py-1.5">Top tools</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in mcpServers?.servers ?? []" :key="s.server ?? 'server'" class="border-t border-gray-200 dark:border-gray-700">
                <td class="py-1.5">
                  <div class="font-mono text-xs">{{ s.server ?? '—' }}</div>
                  <div class="text-xs text-muted">{{ s.display_name }}</div>
                </td>
                <td class="py-1.5 text-right">{{ fmtInt(s.calls) }}</td>
                <td class="py-1.5 text-right">{{ fmtMs(s.p95_ms) }}</td>
                <td class="py-1.5 text-right">{{ fmtPct(s.error_rate, 2) }}</td>
                <td class="py-1.5 text-right">{{ fmtTokens(s.tokens) }}</td>
                <td class="py-1.5 text-right">{{ fmtUsd(s.cost_usd) }}</td>
                <td class="py-1.5 text-xs text-muted">
                  {{ (s.top_tools ?? []).map((t) => t.name).join(', ') || '—' }}
                </td>
              </tr>
              <tr v-if="!(mcpServers?.servers?.length)">
                <td colspan="7" class="py-2 text-muted">No MCP servers recorded yet.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>
  </div>
</template>
