<script setup lang="ts">
import { versionResponseSchema, type VersionResponse } from '~/schemas'
import {
  gatewayConfigSchema,
  installAgeResponseSchema,
  selfconfigResponseSchema,
  versionImpactResponseSchema,
  type GatewayConfig,
  type InstallAgeResponse,
  type SelfconfigResponse,
  type VersionImpactResponse
} from '~/schemas/settings'

const version = ref<VersionResponse | null>(null)
const installAge = ref<InstallAgeResponse | null>(null)
const impact = ref<VersionImpactResponse | null>(null)
const selfconfig = ref<SelfconfigResponse | null>(null)
const gw = ref<GatewayConfig | null>(null)

const errors = ref<Record<string, string>>({})

function toMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

async function loadVersion(): Promise<void> {
  try {
    version.value = await useApi().get('/version', versionResponseSchema)
  } catch (err: unknown) {
    errors.value.version = toMessage(err)
  }
}

async function loadInstallAge(): Promise<void> {
  try {
    installAge.value = await useApi().get('/install-age', installAgeResponseSchema)
  } catch (err: unknown) {
    errors.value.installAge = toMessage(err)
  }
}

async function loadImpact(): Promise<void> {
  try {
    impact.value = await useApi().get('/version-impact', versionImpactResponseSchema)
  } catch (err: unknown) {
    errors.value.versionImpact = toMessage(err)
  }
}

async function loadSelfconfig(): Promise<void> {
  try {
    selfconfig.value = await useApi().get('/selfconfig', selfconfigResponseSchema)
  } catch (err: unknown) {
    errors.value.selfconfig = toMessage(err)
  }
}

async function loadGateway(): Promise<void> {
  try {
    gw.value = await useApi().get('/gw/config', gatewayConfigSchema)
  } catch (err: unknown) {
    errors.value.gateway = toMessage(err)
  }
}

function formatDate(ts: number | null | undefined): string {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  if (Number.isNaN(d.getTime())) return '—'
  return d.toISOString().replace('T', ' ').slice(0, 16)
}

function formatBytes(n: number | null | undefined): string {
  if (n == null) return '—'
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / (1024 * 1024)).toFixed(1)} MB`
}

function stringifyLoose(record: Record<string, unknown> | null | undefined): string {
  if (!record || Object.keys(record).length === 0) return ''
  return JSON.stringify(record, null, 2)
}

onMounted(() => {
  void Promise.all([
    loadVersion(),
    loadInstallAge(),
    loadImpact(),
    loadSelfconfig(),
    loadGateway()
  ])
})
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Settings</h1>
      <p class="text-muted">
        Installed version, update status, version history, and tracked
        self-configuration files.
      </p>
    </div>

    <!-- Version + update check -->
    <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
      <UCard>
        <template #header>
          <div class="font-medium">Version</div>
        </template>
        <div v-if="version" class="flex flex-col gap-2">
          <div class="flex items-baseline gap-2">
            <span class="text-2xl font-semibold">{{ version.current }}</span>
            <span v-if="version.latest" class="text-sm text-muted">latest {{ version.latest }}</span>
          </div>
          <div>
            <UBadge v-if="version.update_available" color="warning">Update available</UBadge>
            <UBadge v-else color="success">Up to date</UBadge>
          </div>
        </div>
        <div v-else-if="errors.version" class="text-sm text-red-500">{{ errors.version }}</div>
        <div v-else class="text-sm text-muted">Loading…</div>
      </UCard>

      <UCard>
        <template #header>
          <div class="font-medium">Install age</div>
        </template>
        <div v-if="installAge" class="flex flex-col gap-1 text-sm">
          <div>
            Installed
            <span class="font-mono">{{ installAge.exists ? formatDate(installAge.ctime) : '—' }}</span>
          </div>
          <div>
            Last modified
            <span class="font-mono">{{ installAge.exists ? formatDate(installAge.mtime) : '—' }}</span>
          </div>
          <div class="text-xs text-muted">
            From <code class="font-mono">~/.clawscope/config.json</code>
          </div>
        </div>
        <div v-else-if="errors.installAge" class="text-sm text-red-500">{{ errors.installAge }}</div>
        <div v-else class="text-sm text-muted">Loading…</div>
      </UCard>
    </div>

    <!-- Gateway config -->
    <UCard>
      <template #header>
        <div class="font-medium">Gateway</div>
      </template>
      <div v-if="gw" class="flex flex-wrap gap-4 text-sm">
        <span>
          Status:
          <UBadge :color="gw.configured ? 'success' : 'neutral'" variant="subtle">
            {{ gw.configured ? 'configured' : 'not configured' }}
          </UBadge>
        </span>
        <span>
          Token:
          <UBadge :color="gw.hasToken ? 'success' : 'neutral'" variant="subtle">
            {{ gw.hasToken ? 'present' : 'missing' }}
          </UBadge>
        </span>
        <span class="font-mono text-xs text-muted">{{ gw.url || '—' }}</span>
      </div>
      <div v-else-if="errors.gateway" class="text-sm text-red-500">{{ errors.gateway }}</div>
      <div v-else class="text-sm text-muted">Loading…</div>
    </UCard>

    <!-- Version impact -->
    <UCard>
      <template #header>
        <div class="font-medium">Version impact</div>
      </template>
      <div v-if="impact" class="flex flex-col gap-3 text-sm">
        <div>
          Current runtime version:
          <span class="font-mono">{{ impact.current_version ?? 'unknown' }}</span>
          <span v-if="!impact.version_detected" class="text-muted"> (not detected)</span>
        </div>

        <div v-if="impact.version_history && impact.version_history.length">
          <div class="text-xs font-semibold text-muted uppercase tracking-wide mb-1">History</div>
          <div class="flex flex-col gap-1">
            <div v-for="(entry, i) in impact.version_history" :key="i" class="flex gap-2">
              <span class="font-mono">{{ entry.version }}</span>
              <span class="text-muted">{{ entry.detected_at }}</span>
            </div>
          </div>
        </div>

        <div v-if="impact.transitions && impact.transitions.length">
          <div class="text-xs font-semibold text-muted uppercase tracking-wide mb-1">Transitions</div>
          <div class="flex flex-col gap-3">
            <div
              v-for="(t, i) in impact.transitions"
              :key="i"
              class="rounded-lg border p-3"
            >
              <div class="font-medium">
                {{ t.from_version }} → {{ t.to_version }}
              </div>
              <div class="text-xs text-muted">{{ t.upgraded_at }}</div>
              <pre v-if="stringifyLoose(t.diff)" class="mt-2 overflow-auto rounded bg-muted/30 p-2 font-mono text-xs"><code>{{ stringifyLoose(t.diff) }}</code></pre>
            </div>
          </div>
        </div>

        <div v-if="!impact.version_history?.length && !impact.transitions?.length" class="text-muted">
          No version transitions recorded yet.
        </div>
      </div>
      <div v-else-if="errors.versionImpact" class="text-sm text-red-500">{{ errors.versionImpact }}</div>
      <div v-else class="text-sm text-muted">Loading…</div>
    </UCard>

    <!-- Selfconfig files -->
    <UCard>
      <template #header>
        <div class="font-medium">Tracked self-config files</div>
      </template>
      <div v-if="selfconfig" class="flex flex-col gap-2">
        <div class="overflow-x-auto">
          <table class="w-full text-left text-sm">
            <thead>
              <tr>
                <th class="border-b px-2 py-1.5 text-xs text-muted">File</th>
                <th class="border-b px-2 py-1.5 text-xs text-muted">Exists</th>
                <th class="border-b px-2 py-1.5 text-xs text-muted">Size</th>
                <th class="border-b px-2 py-1.5 text-xs text-muted">Revisions</th>
                <th class="border-b px-2 py-1.5 text-xs text-muted">Last modified</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(f, i) in selfconfig.files" :key="i">
                <td class="border-b px-2 py-1.5 font-mono text-xs">{{ f.name }}</td>
                <td class="border-b px-2 py-1.5 text-xs">{{ f.exists ? '✓' : '—' }}</td>
                <td class="border-b px-2 py-1.5 font-mono text-xs">{{ formatBytes(f.size) }}</td>
                <td class="border-b px-2 py-1.5 font-mono text-xs">{{ f.revision_count ?? 0 }}</td>
                <td class="border-b px-2 py-1.5 font-mono text-xs">{{ formatDate(f.last_modified_ts) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="text-xs text-muted">Storage: {{ selfconfig.storage_path }}</div>
      </div>
      <div v-else-if="errors.selfconfig" class="text-sm text-red-500">{{ errors.selfconfig }}</div>
      <div v-else class="text-sm text-muted">Loading…</div>
    </UCard>
  </div>
</template>
