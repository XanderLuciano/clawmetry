<script setup lang="ts">
import { fleetNodesResponseSchema, type FleetNodesResponse } from '~/schemas/fleet'

type CheckStatus = 'checking' | 'available' | 'single'

const status = ref<CheckStatus>('checking')
const nodes = ref<FleetNodesResponse | null>(null)
const errorMsg = ref<string | null>(null)

onMounted(async () => {
  try {
    nodes.value = await useApi().get('/nodes', fleetNodesResponseSchema)
    status.value = 'available'
  } catch (err: unknown) {
    // The multi-node fleet surface (`routes/fleet_history.py`, `bp_fleet`,
    // `/api/nodes/*`) was removed in the local-only refactor and now 404s.
    status.value = 'single'
    errorMsg.value = err instanceof Error ? err.message : String(err)
  }
})

function lastSeen(ts: number | null | undefined): string {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  if (Number.isNaN(d.getTime())) return '—'
  return d.toISOString().replace('T', ' ').slice(0, 16)
}
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Fleet</h1>
      <p class="text-muted">
        Multi-node radar for machines reporting into this Clawlytics instance.
      </p>
    </div>

    <!-- Single-machine placeholder: /api/nodes is gone in the local-only build. -->
    <div v-if="status === 'single'" class="max-w-xl">
      <UCard>
        <template #header>
          <div class="flex items-center gap-2 font-medium">
            <UIcon name="i-lucide-radar" />
            Single machine
          </div>
        </template>
        <div class="flex flex-col gap-2 text-sm">
          <p>
            This build is running on a single machine. The multi-node fleet API
            (<code class="font-mono text-xs">GET /api/nodes</code>) is not available —
            it returns <span class="font-mono text-xs">404</span>.
          </p>
          <p class="text-muted">
            Fleet sonar was part of the SaaS/multi-node surface and was removed in
            the local-only refactor. All local diagnostics (Overview, Flow, Brain,
            Dives, etc.) operate on this machine's own data store.
          </p>
          <p v-if="errorMsg" class="text-xs text-muted break-all">{{ errorMsg }}</p>
        </div>
      </UCard>
    </div>

    <div v-else-if="status === 'checking'" class="text-sm text-muted">
      Checking fleet…
    </div>

    <!-- Radar (rendered only if the endpoint is ever restored). -->
    <div v-else class="flex flex-col gap-4">
      <div class="grid grid-cols-2 gap-3 md:grid-cols-4">
        <UCard>
          <div class="text-xs text-muted">Nodes</div>
          <div class="text-2xl font-semibold">{{ nodes?.fleet_summary?.total_nodes ?? 0 }}</div>
        </UCard>
        <UCard>
          <div class="text-xs text-muted">Online</div>
          <div class="text-2xl font-semibold text-green-500">{{ nodes?.fleet_summary?.online ?? 0 }}</div>
        </UCard>
        <UCard>
          <div class="text-xs text-muted">Offline</div>
          <div class="text-2xl font-semibold text-muted">{{ nodes?.fleet_summary?.offline ?? 0 }}</div>
        </UCard>
        <UCard>
          <div class="text-xs text-muted">Cost today</div>
          <div class="text-2xl font-semibold">${{ nodes?.fleet_summary?.total_cost_today ?? 0 }}</div>
        </UCard>
      </div>

      <div v-if="nodes && nodes.nodes.length" class="flex flex-col gap-2">
        <div
          v-for="(node, i) in nodes.nodes"
          :key="i"
          class="flex items-center gap-3 rounded-lg border p-3"
        >
          <span
            class="h-2.5 w-2.5 rounded-full"
            :class="node.status === 'online' ? 'bg-green-500' : 'bg-gray-400'"
          />
          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-2 font-medium">
              {{ node.name ?? node.node_id }}
              <UBadge v-if="node.is_local" variant="subtle" size="xs">local</UBadge>
            </div>
            <div class="text-xs text-muted">{{ node.status }} · {{ lastSeen(node.last_seen_ts) }}</div>
          </div>
        </div>
      </div>
      <div v-else class="text-sm text-muted">No nodes registered.</div>
    </div>
  </div>
</template>
