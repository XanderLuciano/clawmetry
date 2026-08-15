<script setup lang="ts">
// ClawMark — a minimal claw-only mark (port of `ClawMark` from
// frontend/src/mascot.tsx), used for the sidebar wordmark lockup and any
// tight/favicon-scale placement.
const props = withDefaults(defineProps<{
  size?: number
  color?: string
}>(), {
  size: 32,
  color: 'var(--claw-red)'
})
</script>

<template>
  <svg :width="props.size" :height="props.size" viewBox="0 0 32 32" aria-hidden="true">
    <path d="M16 4 L23 8 L23 15 Q23 22 16 26 Q9 22 9 15 L9 8 Z" :fill="props.color" />
    <path d="M14 10 L18 10 L18 14 L14 14 Z" fill="#FFF8EE" />
    <circle cx="12" cy="18" r="1.6" fill="#FFF8EE" />
    <circle cx="20" cy="18" r="1.6" fill="#FFF8EE" />
  </svg>
</template>
