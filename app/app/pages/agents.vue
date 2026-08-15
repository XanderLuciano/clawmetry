<script setup lang="ts">
import { z } from 'zod'
import { useApi, parseOrThrow } from '~/composables/useApi'
import {
  inventoryResponseSchema,
  inventoryOwnerResponseSchema,
  inventoryOwnerInputSchema,
  type InventoryResponse,
  type InventoryAgent,
  type InventoryOwnerResponse
} from '~/schemas/inventory'

const { apiBase, get } = useApi()

const inventory = ref<InventoryResponse | null>(null)
const loading = ref(true)
const errorMessage = ref<string | null>(null)
const flash = ref<{ kind: 'ok' | 'err'; text: string } | null>(null)

function showFlash(kind: 'ok' | 'err', text: string): void {
  flash.value = { kind, text }
  window.setTimeout(() => {
    if (flash.value?.text === text) flash.value = null
  }, 4000)
}

async function postJson<S extends z.ZodType>(
  path: string,
  schema: S,
  body: unknown
): Promise<z.infer<S>> {
  const raw: unknown = await $fetch<unknown>(path, {
    baseURL: apiBase,
    method: 'POST',
    body,
    ignoreResponseError: true
  })
  return parseOrThrow(path, schema, raw)
}

async function load(): Promise<void> {
  loading.value = true
  errorMessage.value = null
  try {
    inventory.value = await get('/inventory', inventoryResponseSchema)
  } catch (err: unknown) {
    errorMessage.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

onMounted(load)

// ── Owner editing ───────────────────────────────────────────────────────────
const editingKey = ref<string | null>(null)
const ownerInput = ref('')
const notesInput = ref('')
const savingOwner = ref(false)

function openOwnerEdit(agent: InventoryAgent): void {
  if (!agent.agentKey) return
  editingKey.value = agent.agentKey
  ownerInput.value = agent.owner ?? ''
  notesInput.value = agent.notes ?? ''
}

function cancelOwnerEdit(): void {
  editingKey.value = null
}

async function saveOwner(): Promise<void> {
  if (!editingKey.value) return
  const parsed = inventoryOwnerInputSchema.safeParse({
    owner: ownerInput.value || null,
    notes: notesInput.value || null
  })
  if (!parsed.success) {
    showFlash('err', 'Invalid owner input')
    return
  }
  savingOwner.value = true
  try {
    const res: InventoryOwnerResponse = await postJson(
      `/inventory/${editingKey.value}/owner`,
      inventoryOwnerResponseSchema,
      parsed.data
    )
    if (res.ok) {
      showFlash('ok', 'Owner updated')
      editingKey.value = null
      await load()
    } else {
      showFlash('err', res.error ?? 'Update failed')
    }
  } finally {
    savingOwner.value = false
  }
}

function fmtUsd(n: number | null | undefined): string {
  if (n == null) return '—'
  return `$${n.toFixed(4)}`
}

function fmtInt(n: number | null | undefined): string {
  if (n == null) return '—'
  return n.toLocaleString()
}

function badgeClass(flag: boolean | null | undefined): string {
  return flag ? 'bg-green-500' : 'bg-gray-400'
}
</script>

<template>
  <div class="p-6">
    <div class="flex items-center justify-between mb-1">
      <h1 class="text-2xl font-bold">Agents</h1>
      <button class="rounded-lg border px-3 py-1.5 text-sm hover:bg-muted" :disabled="loading" @click="load()">
        Refresh
      </button>
    </div>
    <p class="text-muted mb-5">Node-wide agent roster, cost and ownership.</p>

    <div v-if="flash" class="mb-4 rounded-lg border p-3 text-sm" :class="flash.kind === 'ok' ? 'border-green-500 text-green-600' : 'border-red-500 text-red-600'">
      {{ flash.text }}
    </div>

    <div v-if="errorMessage" class="mb-4 rounded-lg border border-red-500 p-3 text-sm text-red-600">
      {{ errorMessage }}
    </div>

    <p v-if="loading" class="text-muted">Loading…</p>

    <template v-else>
      <div v-if="inventory?.nodeId" class="mb-3 text-sm text-muted">
        Node <span class="font-mono">{{ inventory.nodeId }}</span> · {{ inventory.total ?? 0 }} agents
      </div>

      <div class="overflow-x-auto rounded-lg border">
        <table class="w-full text-sm">
          <thead>
            <tr class="border-b text-left text-xs uppercase tracking-wider text-muted">
              <th class="px-3 py-2">Agent</th>
              <th class="px-3 py-2">Status</th>
              <th class="px-3 py-2 text-right">Sessions</th>
              <th class="px-3 py-2 text-right">Turns</th>
              <th class="px-3 py-2 text-right">Tokens</th>
              <th class="px-3 py-2 text-right">Cost</th>
              <th class="px-3 py-2 text-right">24h cost</th>
              <th class="px-3 py-2">Model</th>
              <th class="px-3 py-2">Owner</th>
              <th class="px-3 py-2 text-right">Actions</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="(inventory?.agents ?? []).length === 0">
              <td colspan="10" class="px-3 py-4 text-muted">No agents found on this node.</td>
            </tr>
            <tr v-for="agent in inventory?.agents ?? []" :key="agent.agentKey" class="border-b last:border-0">
              <td class="px-3 py-2">
                <div class="font-medium">{{ agent.displayName || agent.agentKey }}</div>
                <div class="font-mono text-xs text-muted">{{ agent.agentKey }}</div>
                <div v-if="agent.workspace" class="truncate font-mono text-[10px] text-muted">{{ agent.workspace }}</div>
              </td>
              <td class="px-3 py-2">
                <div class="flex items-center gap-1.5">
                  <span class="h-2 w-2 rounded-full" :class="badgeClass(agent.running)" />
                  <span class="text-xs">{{ agent.running ? 'running' : 'stopped' }}</span>
                  <span v-if="agent.detected" class="text-xs text-muted">· detected</span>
                  <span v-if="agent.otlp" class="text-xs text-muted">· otlp</span>
                </div>
              </td>
              <td class="px-3 py-2 text-right">{{ fmtInt(agent.sessions) }}</td>
              <td class="px-3 py-2 text-right">{{ fmtInt(agent.turns) }}</td>
              <td class="px-3 py-2 text-right">{{ fmtInt(agent.tokens) }}</td>
              <td class="px-3 py-2 text-right">{{ fmtUsd(agent.costUsd) }}</td>
              <td class="px-3 py-2 text-right">{{ fmtUsd(agent.cost24hUsd) }}</td>
              <td class="px-3 py-2 font-mono text-xs">{{ agent.primaryModel || '—' }}</td>
              <td class="px-3 py-2">
                <div class="text-xs">{{ agent.owner || '—' }}</div>
                <div v-if="agent.notes" class="truncate text-[10px] text-muted">{{ agent.notes }}</div>
              </td>
              <td class="px-3 py-2 text-right">
                <button class="rounded border px-2 py-1 text-xs hover:bg-muted" @click="openOwnerEdit(agent)">Edit owner</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- Owner edit panel -->
      <div v-if="editingKey" class="mt-6 rounded-lg border p-4">
        <div class="mb-3 flex items-center justify-between">
          <h2 class="text-lg font-semibold">Edit owner <span class="font-mono text-xs text-muted">{{ editingKey }}</span></h2>
          <button class="text-muted hover:text-foreground" @click="cancelOwnerEdit()">✕</button>
        </div>
        <div class="flex flex-col gap-3 sm:flex-row">
          <label class="flex flex-1 flex-col gap-1 text-sm">
            <span class="text-muted">Owner</span>
            <input v-model="ownerInput" class="rounded-lg border px-3 py-1.5" placeholder="e.g. Xander" />
          </label>
          <label class="flex flex-1 flex-col gap-1 text-sm">
            <span class="text-muted">Notes</span>
            <input v-model="notesInput" class="rounded-lg border px-3 py-1.5" placeholder="Optional note" />
          </label>
        </div>
        <div class="mt-4 flex gap-2">
          <button class="rounded-lg bg-primary-500 px-4 py-1.5 text-sm font-medium text-white hover:bg-primary-600" :disabled="savingOwner" @click="saveOwner()">
            Save
          </button>
          <button class="rounded-lg border px-4 py-1.5 text-sm hover:bg-muted" @click="cancelOwnerEdit()">Cancel</button>
        </div>
      </div>
    </template>
  </div>
</template>
