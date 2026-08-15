<script setup lang="ts">
import { useApi } from '~/composables/useApi'
import {
  memoryResponseSchema,
  memoryAnalyticsResponseSchema,
  memoryAccessResponseSchema,
  memoryRagResponseSchema,
  memoryFileContentSchema,
  type MemoryResponse,
  type MemoryAnalyticsResponse,
  type MemoryAccessResponse,
  type MemoryRagResponse,
  type MemoryFileContent
} from '~/schemas/memory'

const { get } = useApi()

const files = ref<MemoryResponse | null>(null)
const analytics = ref<MemoryAnalyticsResponse | null>(null)
const accesses = ref<MemoryAccessResponse | null>(null)
const rag = ref<MemoryRagResponse | null>(null)

const loading = ref(true)
const errorMessage = ref<string | null>(null)

async function load(): Promise<void> {
  loading.value = true
  errorMessage.value = null
  try {
    const [f, a, ac, r] = await Promise.all([
      get('/memory-files', memoryResponseSchema),
      get('/memory-analytics', memoryAnalyticsResponseSchema),
      get('/memory-access', memoryAccessResponseSchema),
      get('/memory-rag', memoryRagResponseSchema)
    ])
    files.value = f
    analytics.value = a
    accesses.value = ac
    rag.value = r
  } catch (err: unknown) {
    errorMessage.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

onMounted(load)

// ── File viewer ─────────────────────────────────────────────────────────────
const viewing = ref<MemoryFileContent | null>(null)
const viewLoading = ref(false)
const viewPath = ref('')

async function viewFile(path: string | null | undefined): Promise<void> {
  if (!path) return
  viewPath.value = path
  viewing.value = null
  viewLoading.value = true
  try {
    viewing.value = await get('/file', memoryFileContentSchema, { query: { path } })
  } catch (err: unknown) {
    viewing.value = null
    errorMessage.value = err instanceof Error ? err.message : String(err)
  } finally {
    viewLoading.value = false
  }
}

function fmtBytes(n: number | null | undefined): string {
  if (!n) return '0 B'
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

function fmtTs(ts: string | null | undefined): string {
  if (!ts) return '—'
  const d = new Date(ts)
  if (Number.isNaN(d.getTime())) return ts
  return d.toLocaleString()
}

function budgetStatusColor(status: string | null | undefined): string {
  if (status === 'critical') return 'text-red-600'
  if (status === 'warning') return 'text-yellow-600'
  return 'text-green-600 dark:text-green-400'
}

function fileStatusColor(status: string | null | undefined): string {
  if (status === 'critical') return 'bg-red-500'
  if (status === 'warning') return 'bg-yellow-500'
  return 'bg-green-500'
}
</script>

<template>
  <div class="p-6">
    <div class="flex items-center justify-between mb-1">
      <h1 class="text-2xl font-bold">Memory</h1>
      <button class="rounded-lg border px-3 py-1.5 text-sm hover:bg-muted" :disabled="loading" @click="load()">
        Refresh
      </button>
    </div>
    <p class="text-muted mb-5">Persistent memory files, context budget, RAG index and access history.</p>

    <div v-if="errorMessage" class="mb-4 rounded-lg border border-red-500 p-3 text-sm text-red-600">
      {{ errorMessage }}
    </div>

    <p v-if="loading" class="text-muted">Loading…</p>

    <template v-else>
      <!-- Summary -->
      <div class="mb-5 flex flex-wrap gap-3">
        <div class="rounded-lg border px-4 py-2">
          <div class="text-[10px] uppercase tracking-widest text-muted">files</div>
          <div class="text-xl font-bold">{{ analytics?.fileCount ?? files?.files.length ?? 0 }}</div>
        </div>
        <div class="rounded-lg border px-4 py-2">
          <div class="text-[10px] uppercase tracking-widest text-muted">size</div>
          <div class="text-xl font-bold">{{ analytics?.totalKB != null ? `${analytics.totalKB} KB` : '—' }}</div>
        </div>
        <div class="rounded-lg border px-4 py-2">
          <div class="text-[10px] uppercase tracking-widest text-muted">est. tokens</div>
          <div class="text-xl font-bold">{{ analytics?.estTokens ?? 0 }}</div>
        </div>
        <div class="rounded-lg border px-4 py-2" :class="analytics?.hasBloat ? 'border-red-500' : ''">
          <div class="text-[10px] uppercase tracking-widest text-muted">bloat</div>
          <div class="text-xl font-bold" :class="analytics?.hasBloat ? 'text-red-600' : ''">
            {{ analytics?.hasBloat ? 'yes' : 'no' }}
          </div>
        </div>
        <div class="rounded-lg border px-4 py-2" :class="analytics?.hasWarnings ? 'border-yellow-500' : ''">
          <div class="text-[10px] uppercase tracking-widest text-muted">warnings</div>
          <div class="text-xl font-bold" :class="analytics?.hasWarnings ? 'text-yellow-600' : ''">
            {{ analytics?.hasWarnings ? 'yes' : 'no' }}
          </div>
        </div>
      </div>

      <!-- Context budgets -->
      <h2 class="mb-2 text-sm font-semibold uppercase tracking-wider text-muted">Context budget</h2>
      <div class="mb-5 grid grid-cols-1 gap-3 sm:grid-cols-3">
        <div v-for="(budget, name) in analytics?.contextBudgets ?? {}" :key="name" class="rounded-lg border p-3">
          <div class="font-mono text-xs text-muted">{{ name }}</div>
          <div class="text-lg font-bold">{{ budget.percentUsed }}%</div>
          <div class="text-xs" :class="budgetStatusColor(budget.status)">
            {{ budget.memoryTokens }} / {{ budget.limit }} tokens · {{ budget.status }}
          </div>
        </div>
      </div>

      <!-- RAG -->
      <h2 class="mb-2 text-sm font-semibold uppercase tracking-wider text-muted">RAG index</h2>
      <div class="mb-5 rounded-lg border p-3 text-sm">
        <div class="flex items-center gap-2">
          <span class="h-2 w-2 rounded-full" :class="rag?.available ? 'bg-green-500' : 'bg-gray-400'" />
          <span class="font-medium">{{ rag?.available ? 'Indexed' : 'Not indexed' }}</span>
        </div>
        <div v-if="rag?.available && rag.stats" class="mt-2 flex flex-wrap gap-4 text-xs text-muted">
          <span>{{ rag.stats.fileCount ?? 0 }} files</span>
          <span>{{ fmtBytes(rag.stats.totalBytes) }}</span>
          <span>{{ rag.stats.chunkCount ?? 0 }} chunks</span>
        </div>
        <div v-if="rag?.error" class="mt-1 text-xs text-red-500">{{ rag.error }}</div>
      </div>

      <div class="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <!-- File list -->
        <div>
          <h2 class="mb-2 text-sm font-semibold uppercase tracking-wider text-muted">Files</h2>
          <div class="overflow-hidden rounded-lg border">
            <table class="w-full text-sm">
              <thead>
                <tr class="border-b text-left text-xs uppercase tracking-wider text-muted">
                  <th class="px-3 py-2">Path</th>
                  <th class="px-3 py-2 text-right">Size</th>
                  <th class="px-3 py-2 text-right">Tokens</th>
                </tr>
              </thead>
              <tbody>
                <tr v-if="(files?.files ?? []).length === 0">
                  <td colspan="3" class="px-3 py-4 text-muted">No memory files found.</td>
                </tr>
                <tr
                  v-for="f in files?.files ?? []"
                  :key="f.path"
                  class="cursor-pointer border-b last:border-0 hover:bg-muted"
                  @click="viewFile(f.path)"
                >
                  <td class="px-3 py-2 font-mono text-xs">{{ f.path }}</td>
                  <td class="px-3 py-2 text-right text-xs">{{ fmtBytes(f.size) }}</td>
                  <td class="px-3 py-2 text-right text-xs">{{ f.size ? Math.floor(f.size / 4) : 0 }}</td>
                </tr>
              </tbody>
            </table>
          </div>

          <!-- Top files + recommendations -->
          <h2 class="mt-5 mb-2 text-sm font-semibold uppercase tracking-wider text-muted">Largest files</h2>
          <div class="flex flex-col gap-1.5">
            <div v-if="(analytics?.topFiles ?? []).length === 0" class="text-sm text-muted">—</div>
            <div v-for="f in analytics?.topFiles ?? []" :key="f.path" class="flex items-center gap-2 text-sm">
              <span class="h-2 w-2 shrink-0 rounded-full" :class="fileStatusColor(f.status)" />
              <span class="font-mono text-xs">{{ f.path }}</span>
              <span class="text-xs text-muted">{{ f.sizeKB }} KB · {{ f.estTokens }} tok</span>
            </div>
          </div>

          <template v-if="(analytics?.recommendations ?? []).length">
            <h2 class="mt-5 mb-2 text-sm font-semibold uppercase tracking-wider text-muted">Recommendations</h2>
            <div class="flex flex-col gap-1.5">
              <div
                v-for="(rec, i) in analytics?.recommendations ?? []"
                :key="i"
                class="rounded-lg border p-2 text-sm"
                :class="rec.severity === 'critical' ? 'border-red-500' : 'border-yellow-500'"
              >
                <div class="font-mono text-xs">{{ rec.file }}</div>
                <div class="text-xs text-muted">{{ rec.message }}</div>
              </div>
            </div>
          </template>
        </div>

        <!-- Access timeline -->
        <div>
          <h2 class="mb-2 text-sm font-semibold uppercase tracking-wider text-muted">Memory access</h2>
          <p v-if="!accesses?.available" class="mb-3 text-sm text-muted">Access history unavailable.</p>
          <div v-else class="flex max-h-[480px] flex-col gap-1.5 overflow-y-auto">
            <div v-if="(accesses.accesses ?? []).length === 0" class="text-sm text-muted">No accesses recorded.</div>
            <div v-for="(a, i) in accesses?.accesses ?? []" :key="i" class="rounded-lg border p-2 text-sm">
              <div class="flex items-center gap-2">
                <span class="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px]">{{ a.op }}</span>
                <span class="truncate font-mono text-xs">{{ a.target }}</span>
              </div>
              <div class="mt-1 text-xs text-muted">{{ fmtTs(a.ts) }}</div>
            </div>
          </div>
        </div>
      </div>
    </template>

    <!-- File viewer -->
    <div v-if="viewPath" class="mt-6 rounded-lg border p-4">
      <div class="mb-3 flex items-center justify-between">
        <h2 class="text-lg font-semibold font-mono text-sm">{{ viewPath }}</h2>
        <button class="text-muted hover:text-foreground" @click="viewPath = ''; viewing = null">✕</button>
      </div>
      <p v-if="viewLoading" class="text-muted">Loading…</p>
      <pre v-else-if="viewing" class="max-h-[60vh] overflow-auto whitespace-pre-wrap rounded-lg bg-muted p-3 text-xs">{{ viewing.content }}</pre>
    </div>
  </div>
</template>
