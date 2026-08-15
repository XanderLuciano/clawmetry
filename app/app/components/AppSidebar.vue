<script setup lang="ts">
// Sidebar nav — grouped LIVE / HISTORY / CONTROL, mirroring the v1 left-nav
// IA (PLAN-FRONTEND.md §3.1). Feature pages are added by other agents; these
// routes exist as the contract now and resolve once the page lands.

interface NavLink {
  label: string
  icon: string
  to: string
}

interface NavGroup {
  label: string
  items: NavLink[]
}

const groups: NavGroup[] = [
  {
    label: 'LIVE',
    items: [
      { label: 'Overview', icon: 'i-lucide-activity', to: '/' },
      { label: 'Flow', icon: 'i-lucide-zap', to: '/flow' },
      { label: 'Brain', icon: 'i-lucide-brain', to: '/brain' },
      { label: 'Context', icon: 'i-lucide-layers', to: '/context' },
      { label: 'Context $', icon: 'i-lucide-gauge', to: '/context-economics' },
      { label: 'Tracing', icon: 'i-lucide-git-branch', to: '/tracing' },
      { label: 'Turn anatomy', icon: 'i-lucide-scan-search', to: '/turn-anatomy' }
    ]
  },
  {
    label: 'HISTORY',
    items: [
      { label: 'Cost / Tokens', icon: 'i-lucide-coins', to: '/cost' },
      { label: 'Sub agents', icon: 'i-lucide-share-2', to: '/subagents' },
      { label: 'Session replay', icon: 'i-lucide-messages-square', to: '/sessions' },
      { label: 'Dives', icon: 'i-lucide-message-circle-question', to: '/dives' },
      { label: 'Tool catalog', icon: 'i-lucide-wrench', to: '/tools' }
    ]
  },
  {
    label: 'CONTROL',
    items: [
      { label: 'Agents', icon: 'i-lucide-server', to: '/agents' },
      { label: 'Crons', icon: 'i-lucide-clock', to: '/crons' },
      { label: 'Memory', icon: 'i-lucide-database', to: '/memory' },
      { label: 'Alerts', icon: 'i-lucide-bell', to: '/alerts' },
      { label: 'Security', icon: 'i-lucide-shield', to: '/security' },
      { label: 'Tool policy', icon: 'i-lucide-shield-check', to: '/tool-policy' },
      { label: 'Skills', icon: 'i-lucide-puzzle', to: '/skills' },
      { label: 'Approvals', icon: 'i-lucide-hand', to: '/approvals' },
      { label: 'Fleet', icon: 'i-lucide-radar', to: '/fleet' },
      { label: 'Settings', icon: 'i-lucide-settings', to: '/settings' }
    ]
  }
]
</script>

<template>
  <div class="flex flex-col gap-3 px-2 py-2">
    <div v-for="group in groups" :key="group.label" class="flex flex-col gap-0.5">
      <div class="px-3 pt-3 pb-1.5 text-[10px] font-semibold uppercase tracking-widest text-muted">
        {{ group.label }}
      </div>
      <UNavigationMenu
        :items="group.items"
        orientation="vertical"
        :ui="{ root: 'w-full' }"
      />
    </div>
  </div>
</template>
