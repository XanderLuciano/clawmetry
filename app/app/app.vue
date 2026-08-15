<script setup lang="ts">
useHead({
  meta: [
    { name: 'viewport', content: 'width=device-width, initial-scale=1' }
  ],
  link: [
    { rel: 'icon', href: '/favicon.ico' }
  ],
  htmlAttrs: {
    lang: 'en'
  }
})

const title = 'ClawScope'
const description = 'Local-only OpenClaw diagnostics and analytics.'

useSeoMeta({
  title,
  description,
  ogTitle: title,
  ogDescription: description
})
</script>

<template>
  <UApp>
    <UDashboardGroup>
      <UDashboardSidebar>
        <template #header>
          <NuxtLink to="/" class="flex items-center gap-2 px-1">
            <ClawMark :size="26" />
            <span class="font-display text-xl leading-none tracking-tight bg-gradient-to-r from-primary-500 to-primary-400 bg-clip-text text-transparent">
              clawscope
            </span>
          </NuxtLink>
        </template>

        <AppSidebar />

        <template #footer>
          <UColorModeButton size="xs" />
        </template>
      </UDashboardSidebar>

      <UDashboardPanel>
        <template #header>
          <UDashboardNavbar title="ClawScope" />
        </template>

        <template #body>
          <NuxtPage />
        </template>
      </UDashboardPanel>
    </UDashboardGroup>
  </UApp>
</template>
