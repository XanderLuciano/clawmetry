<script setup lang="ts">
import { z } from 'zod'
import { useApi } from '~/composables/useApi'
import {
  securityThreatsResponseSchema,
  securitySignaturesResponseSchema,
  securityPostureResponseSchema,
  securityPolicyEventsResponseSchema,
  securityIntegritySchema,
  securityAuditResponseSchema,
  securityCredentialScanResponseSchema,
  type SecurityThreatsResponse,
  type SecuritySignaturesResponse,
  type SecurityPostureResponse,
  type SecurityPolicyEventsResponse,
  type SecurityIntegrity,
  type SecurityAuditResponse,
  type SecurityCredentialScanResponse
} from '~/schemas/security'

const api = useApi()

const threats = ref<SecurityThreatsResponse | null>(null)
const signatures = ref<SecuritySignaturesResponse | null>(null)
const posture = ref<SecurityPostureResponse | null>(null)
const policyEvents = ref<SecurityPolicyEventsResponse | null>(null)
const integrity = ref<SecurityIntegrity | null>(null)
const audit = ref<SecurityAuditResponse | null>(null)
const credentialScan = ref<SecurityCredentialScanResponse | null>(null)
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
    const [t, s, p, pe, ig, au, cs] = await Promise.all([
      api.get('/security/threats', securityThreatsResponseSchema),
      api.get('/security/signatures', securitySignaturesResponseSchema),
      api.get('/security/posture', securityPostureResponseSchema),
      api.get('/security/policy-events', securityPolicyEventsResponseSchema),
      api.get('/security/integrity', securityIntegritySchema),
      api.get('/security/audit', securityAuditResponseSchema),
      api.get('/security/credential-scan', securityCredentialScanResponseSchema)
    ])
    threats.value = t
    signatures.value = s
    posture.value = p
    policyEvents.value = pe
    integrity.value = ig
    audit.value = au
    credentialScan.value = cs
  } catch (err: unknown) {
    loadError.value = fmtError(err)
  }
}

onMounted(loadAll)

function severityClass(severity: string | null | undefined): string {
  if (severity === 'critical') return 'text-red-600 dark:text-red-400'
  if (severity === 'high') return 'text-orange-600 dark:text-orange-400'
  if (severity === 'medium') return 'text-yellow-600 dark:text-yellow-400'
  if (severity === 'low') return 'text-green-600 dark:text-green-400'
  return 'text-muted'
}

function statusClass(status: string | null | undefined): string {
  if (status === 'pass') return 'text-green-600 dark:text-green-400'
  if (status === 'warn') return 'text-yellow-600 dark:text-yellow-400'
  if (status === 'fail') return 'text-red-600 dark:text-red-400'
  return 'text-muted'
}

const integrityClass = computed<string>(() => {
  const s = integrity.value?.status
  if (s === 'valid') return 'text-green-600 dark:text-green-400'
  if (s === 'invalid') return 'text-red-600 dark:text-red-400'
  return 'text-muted'
})

const sectionClass =
  'rounded-lg border border-gray-200 dark:border-gray-800 p-4 flex flex-col gap-3'
const labelClass = 'text-[10px] font-semibold uppercase tracking-widest text-muted'
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Security</h1>
      <p class="text-muted">
        Threat scan, config posture, content policy, integrity, and credential
        leak detection.
      </p>
    </div>

    <div v-if="loadError" class="rounded-lg border border-red-500 bg-red-500/10 p-4 text-sm">
      Failed to load: {{ loadError }}
    </div>

    <!-- Posture -->
    <section :class="sectionClass">
      <div class="flex items-center justify-between">
        <h2 class="font-medium">Configuration posture</h2>
        <span v-if="posture" class="font-mono text-2xl font-bold" :style="{ color: posture.score_color ?? undefined }">
          {{ posture.score }}
        </span>
      </div>
      <p v-if="posture" class="text-sm text-muted">
        {{ posture.passed }} passed · {{ posture.warnings }} warnings · {{ posture.failed }} failed
        ({{ posture.score_pct?.toFixed(0) }}%) — {{ posture.score_label }}
      </p>
      <ul v-if="posture?.checks.length" class="flex flex-col gap-1.5">
        <li
          v-for="(check, i) in posture.checks"
          :key="i"
          class="flex items-start gap-2 text-sm"
        >
          <span class="font-mono text-xs" :class="statusClass(check.status)">
            {{ check.status }}
          </span>
          <div class="min-w-0 flex-1">
            <div class="font-medium">{{ check.label }}</div>
            <div class="text-muted truncate">{{ check.detail }}</div>
          </div>
          <span class="text-xs text-muted">{{ check.severity }}</span>
        </li>
      </ul>
    </section>

    <!-- Threats -->
    <section :class="sectionClass">
      <h2 class="font-medium">Threat scan</h2>
      <p v-if="threats" class="text-sm text-muted">
        {{ threats.counts.total }} threats across {{ threats.counts.sessions_scanned }} sessions
        ({{ threats.scanned_events }} events scanned)
      </p>
      <ul v-if="threats?.threats.length" class="flex flex-col gap-2">
        <li
          v-for="(t, i) in threats.threats"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex flex-col gap-1"
        >
          <div class="flex items-center gap-2">
            <span class="font-mono text-xs" :class="severityClass(t.severity)">{{ t.severity }}</span>
            <span class="font-mono text-xs text-muted">{{ t.rule_id }}</span>
            <span class="text-muted">{{ t.time }}</span>
          </div>
          <div class="font-medium">{{ t.description }}</div>
          <div class="text-muted truncate">{{ t.detail }}</div>
        </li>
      </ul>
      <p v-else class="text-sm text-muted">No threats detected.</p>
    </section>

    <!-- Integrity -->
    <section :class="sectionClass">
      <h2 class="font-medium">Hash-chain integrity</h2>
      <div v-if="integrity" class="flex items-center gap-3 text-sm">
        <span class="font-mono font-medium" :class="integrityClass">{{ integrity.status }}</span>
        <span class="text-muted">chain length: {{ integrity.chain_length }}</span>
      </div>
      <p v-if="integrity?.first_break !== null && integrity?.first_break !== undefined" class="text-sm text-muted">
        First break: {{ String(integrity.first_break) }}
      </p>
      <p v-if="integrity?.error" class="text-sm text-red-600 dark:text-red-400">{{ integrity.error }}</p>
    </section>

    <!-- Policy events -->
    <section :class="sectionClass">
      <h2 class="font-medium">Content policy events</h2>
      <p v-if="policyEvents" class="text-sm text-muted">
        PII: {{ policyEvents.counts.PII }} · Injection: {{ policyEvents.counts.INJECT }} ·
        Leak: {{ policyEvents.counts.LEAK }} ({{ policyEvents.scanned_events }} events scanned)
      </p>
      <ul v-if="policyEvents?.hits.length" class="flex flex-col gap-2">
        <li
          v-for="(h, i) in policyEvents.hits"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex flex-col gap-1"
        >
          <div class="flex items-center gap-2">
            <span class="font-mono text-xs" :class="severityClass(h.severity)">{{ h.type }}</span>
            <span class="font-mono text-xs text-muted">{{ h.rule_id }}</span>
          </div>
          <div>{{ h.description }}</div>
          <div class="font-mono text-xs text-muted">{{ h.matched }}</div>
        </li>
      </ul>
      <p v-else class="text-sm text-muted">No policy events detected.</p>
    </section>

    <!-- Credential scan -->
    <section :class="sectionClass">
      <h2 class="font-medium">Credential scan</h2>
      <p v-if="credentialScan" class="text-sm text-muted">
        {{ credentialScan.count }} potential leaks found.
      </p>
      <ul v-if="credentialScan?.leaks.length" class="flex flex-col gap-2">
        <li
          v-for="(leak, i) in credentialScan.leaks"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex items-center gap-2"
        >
          <span class="font-mono text-xs text-red-600 dark:text-red-400">{{ leak.pattern }}</span>
          <span class="text-muted truncate">{{ leak.file }}</span>
          <span class="font-mono text-xs">{{ leak.redacted }}</span>
        </li>
      </ul>
      <p v-else class="text-sm text-muted">No credentials detected.</p>
    </section>

    <!-- Signatures -->
    <section :class="sectionClass">
      <h2 class="font-medium">Signature catalog ({{ signatures?.total ?? 0 }})</h2>
      <ul v-if="signatures?.signatures.length" class="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <li
          v-for="(sig, i) in signatures.signatures"
          :key="i"
          class="rounded-md border border-gray-200 dark:border-gray-800 p-3 text-sm flex flex-col gap-1"
        >
          <div class="flex items-center gap-2">
            <span class="font-mono text-xs text-muted">{{ sig.id }}</span>
            <span class="font-mono text-xs" :class="severityClass(sig.severity)">{{ sig.severity }}</span>
          </div>
          <div>{{ sig.description }}</div>
          <div class="font-mono text-xs text-muted truncate">{{ sig.pattern }}</div>
        </li>
      </ul>
    </section>

    <!-- Audit -->
    <section :class="sectionClass">
      <h2 class="font-medium">Audit log</h2>
      <p class="text-sm text-muted">
        {{ audit?.count ?? 0 }} entries
        <span v-if="audit?.event_types?.length">· {{ audit.event_types.join(', ') }}</span>
      </p>
      <p v-if="!audit?.count" class="text-sm text-muted">
        No audit entries recorded (append-only Enterprise audit store is not present in this local build).
      </p>
    </section>
  </div>
</template>
