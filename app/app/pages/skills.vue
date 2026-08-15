<script setup lang="ts">
import {
  skillDetailSchema,
  skillFileContentSchema,
  skillsFidelityResponseSchema,
  skillsResponseSchema,
  type Skill,
  type SkillDetail,
  type SkillFileContent,
  type SkillsFidelityResponse,
  type SkillsResponse
} from '~/schemas/skills'

type BadgeColor = 'primary' | 'secondary' | 'success' | 'info' | 'warning' | 'error' | 'neutral'

const skills = ref<SkillsResponse | null>(null)
const fidelity = ref<SkillsFidelityResponse | null>(null)
const detail = ref<SkillDetail | null>(null)
const fileContent = ref<SkillFileContent | null>(null)

const errorMsg = ref<string | null>(null)
const detailError = ref<string | null>(null)
const loadingDetail = ref(false)

function toMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

async function loadSkills(): Promise<void> {
  try {
    skills.value = await useApi().get('/skills', skillsResponseSchema)
  } catch (err: unknown) {
    errorMsg.value = toMessage(err)
  }
}

async function loadFidelity(): Promise<void> {
  try {
    fidelity.value = await useApi().get('/skills/fidelity', skillsFidelityResponseSchema)
  } catch {
    // Fidelity is supplementary — a failure here shouldn't blank the page.
    fidelity.value = null
  }
}

async function selectSkill(skill: Skill): Promise<void> {
  const name = skill.name
  if (!name) return
  loadingDetail.value = true
  detailError.value = null
  fileContent.value = null
  detail.value = null
  try {
    detail.value = await useApi().get(
      `/skills/${encodeURIComponent(name)}`,
      skillDetailSchema
    )
  } catch (err: unknown) {
    detailError.value = toMessage(err)
  } finally {
    loadingDetail.value = false
  }
}

async function openFile(path: string): Promise<void> {
  const name = detail.value?.name
  if (!name) return
  try {
    fileContent.value = await useApi().get(
      `/skills/${encodeURIComponent(name)}/file`,
      skillFileContentSchema,
      { query: { path } }
    )
  } catch (err: unknown) {
    detailError.value = toMessage(err)
  }
}

function statusColor(status: string | null | undefined): BadgeColor {
  switch (status) {
    case 'dead':
      return 'error'
    case 'stuck':
      return 'warning'
    case 'orphan':
      return 'info'
    case 'healthy':
    case 'active':
      return 'success'
    case 'unused':
      return 'neutral'
    default:
      return 'neutral'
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

onMounted(() => {
  void loadSkills()
  void loadFidelity()
})
</script>

<template>
  <div class="p-6 flex flex-col gap-6">
    <div>
      <h1 class="text-2xl font-bold mb-1">Skills</h1>
      <p class="text-muted">
        Installed OpenClaw skills with header-token cost and 7-day fidelity
        telemetry. Dead skills are installed but never fetched — remove them to
        reclaim header tokens.
      </p>
    </div>

    <div v-if="errorMsg" class="rounded-lg border border-red-500 p-4 text-sm">
      {{ errorMsg }}
    </div>

    <!-- Summary -->
    <div v-if="skills" class="grid grid-cols-2 gap-3 md:grid-cols-5">
      <UCard>
        <div class="text-xs text-muted">Installed</div>
        <div class="text-2xl font-semibold">{{ skills.summary?.total_installed ?? 0 }}</div>
      </UCard>
      <UCard>
        <div class="text-xs text-muted">Header tokens</div>
        <div class="text-2xl font-semibold">{{ skills.summary?.total_header_tokens ?? 0 }}</div>
      </UCard>
      <UCard>
        <div class="text-xs text-muted">Dead</div>
        <div class="text-2xl font-semibold text-red-500">{{ skills.summary?.dead_count ?? 0 }}</div>
      </UCard>
      <UCard>
        <div class="text-xs text-muted">Stuck</div>
        <div class="text-2xl font-semibold text-amber-500">{{ skills.summary?.stuck_count ?? 0 }}</div>
      </UCard>
      <UCard>
        <div class="text-xs text-muted">Wasted tokens</div>
        <div class="text-2xl font-semibold text-red-500">{{ skills.summary?.wasted_header_tokens ?? 0 }}</div>
      </UCard>
    </div>

    <!-- Fidelity banner -->
    <div v-if="fidelity" class="rounded-lg border p-4 text-sm">
      <div class="font-medium mb-1">Fidelity classifier</div>
      <div class="text-muted mb-2">
        active {{ fidelity.active_count ?? 0 }} · dead {{ fidelity.dead_count ?? 0 }}
        · stuck {{ fidelity.stuck_count ?? 0 }} · orphan {{ fidelity.orphan_count ?? 0 }}
      </div>
      <div v-if="fidelity.note" class="text-xs text-muted">{{ fidelity.note }}</div>
    </div>

    <!-- Skill list + detail -->
    <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <UCard>
        <template #header>
          <div class="font-medium">Installed skills</div>
        </template>
        <div v-if="skills && skills.skills.length" class="flex flex-col gap-1.5">
          <button
            v-for="(skill, i) in skills.skills"
            :key="i"
            class="flex items-center gap-3 rounded-md border px-3 py-2 text-left transition-colors hover:bg-muted/50"
            :class="detail?.name === skill.name ? 'border-primary-500' : 'border-transparent'"
            @click="selectSkill(skill)"
          >
            <div class="min-w-0 flex-1">
              <div class="flex items-center gap-2">
                <span class="font-mono text-sm font-medium">{{ skill.name }}</span>
                <UBadge :color="statusColor(skill.status)" variant="subtle" size="xs">
                  {{ skill.status ?? 'unknown' }}
                </UBadge>
              </div>
              <div class="truncate text-xs text-muted">{{ skill.description ?? '' }}</div>
            </div>
            <div class="shrink-0 text-right text-xs text-muted">
              <div>{{ skill.header_tokens ?? 0 }} tok</div>
              <div>{{ formatDate(skill.last_used_ts) }}</div>
            </div>
          </button>
        </div>
        <div v-else-if="skills" class="text-sm text-muted">No skills installed.</div>
        <div v-else class="text-sm text-muted">Loading…</div>
      </UCard>

      <!-- Detail panel -->
      <UCard>
        <template #header>
          <div class="font-medium">Detail</div>
        </template>

        <div v-if="loadingDetail" class="text-sm text-muted">Loading…</div>

        <div v-else-if="detailError" class="text-sm text-red-500">{{ detailError }}</div>

        <div v-else-if="detail" class="flex flex-col gap-3">
          <div class="flex flex-wrap gap-2 text-xs text-muted">
            <span class="rounded bg-muted px-2 py-0.5">{{ detail.header_tokens ?? 0 }} header tokens</span>
            <span v-if="detail.has_body" class="rounded bg-muted px-2 py-0.5">has body</span>
            <span v-if="detail.has_linked_files" class="rounded bg-muted px-2 py-0.5">linked files</span>
          </div>
          <div class="font-mono text-xs break-all text-muted">{{ detail.skill_dir ?? '' }}</div>

          <div v-if="detail.files && detail.files.length" class="flex flex-col gap-0.5">
            <div class="text-xs font-semibold text-muted uppercase tracking-wide">Files</div>
            <button
              v-for="(f, i) in detail.files"
              :key="i"
              class="flex items-center gap-2 rounded px-2 py-1 text-left font-mono text-xs hover:bg-muted/50"
              @click="openFile(f.path ?? '')"
            >
              <span class="text-muted">{{ '  '.repeat(f.depth ?? 0) }}</span>
              <span class="min-w-0 truncate">{{ f.path }}</span>
              <span class="ml-auto shrink-0 text-muted">{{ formatBytes(f.size) }}</span>
            </button>
          </div>
          <div v-else class="text-xs text-muted">No files.</div>
        </div>

        <div v-else class="text-sm text-muted">Select a skill to inspect its files.</div>
      </UCard>
    </div>

    <!-- File content -->
    <UCard v-if="fileContent">
      <template #header>
        <div class="flex items-center gap-2 font-mono text-sm">
          <span>{{ fileContent.path }}</span>
          <span class="text-xs text-muted">{{ fileContent.language }} · {{ formatBytes(fileContent.size) }}</span>
        </div>
      </template>
      <pre class="max-h-96 overflow-auto rounded bg-muted/30 p-3 font-mono text-xs"><code>{{ fileContent.content }}</code></pre>
    </UCard>
  </div>
</template>
