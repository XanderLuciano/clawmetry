<script setup lang="ts">
// Clawbert — the ClawMetry mascot, ported verbatim from
// frontend/src/mascot.tsx. Inline SVG so it can be tinted, posed, and reused
// anywhere in the system.

type Mood = 'calm' | 'happy' | 'wink' | 'worried'
type Tool = 'wrench' | 'magnifier' | 'clipboard' | null

const props = withDefaults(defineProps<{
  size?: number
  mood?: Mood
  tool?: Tool
  color?: string
  shadow?: string
}>(), {
  size: 120,
  mood: 'happy',
  tool: 'wrench',
  color: 'var(--claw-red)',
  shadow: 'var(--claw-red-deep)'
})

// Per-instance gradient ids so multiple Clawbert instances on a page don't
// collide on `#cb-body` / `#cb-claw`.
const id = useId()
const bodyGradientId = `${id}-cb-body`
const clawGradientId = `${id}-cb-claw`
</script>

<template>
  <svg :width="props.size" :height="props.size" viewBox="-100 -100 200 200" aria-hidden="true">
    <defs>
      <linearGradient :id="bodyGradientId" x1="0" x2="0" y1="0" y2="1">
        <stop offset="0" :stop-color="props.color" />
        <stop offset="1" :stop-color="props.shadow" />
      </linearGradient>
      <linearGradient :id="clawGradientId" x1="0" x2="1" y1="0" y2="1">
        <stop offset="0" :stop-color="props.color" />
        <stop offset="1" :stop-color="props.shadow" />
      </linearGradient>
    </defs>

    <!-- left claw arm -->
    <path d="M-30 10 Q-55 -10 -60 -45" :stroke="`url(#${clawGradientId})`" stroke-width="10" fill="none" stroke-linecap="round" />
    <path d="M-30 22 L-22 14 M-30 30 L-22 22" :stroke="props.shadow" stroke-width="2" />
    <!-- right claw arm -->
    <path d="M30 10 Q55 -10 60 -45" :stroke="`url(#${clawGradientId})`" stroke-width="10" fill="none" stroke-linecap="round" />
    <path d="M30 22 L22 14 M30 30 L22 22" :stroke="props.shadow" stroke-width="2" />

    <!-- left claw -->
    <g transform="translate(-60 -50) rotate(-15)">
      <ellipse cx="0" cy="0" rx="22" ry="26" :fill="`url(#${clawGradientId})`" />
      <path d="M-15 -10 Q-8 -22 4 -18 Q12 -10 6 -2 Q0 -8 -8 -6 Z" fill="#FFF8EE" opacity="0.95" />
      <ellipse cx="0" cy="-2" rx="14" ry="18" fill="none" :stroke="props.shadow" stroke-width="1.5" opacity="0.5" />
    </g>
    <!-- right claw -->
    <g transform="translate(60 -50) rotate(15)">
      <ellipse cx="0" cy="0" rx="22" ry="26" :fill="`url(#${clawGradientId})`" />
      <path d="M15 -10 Q8 -22 -4 -18 Q-12 -10 -6 -2 Q0 -8 8 -6 Z" fill="#FFF8EE" opacity="0.95" />
      <ellipse cx="0" cy="-2" rx="14" ry="18" fill="none" :stroke="props.shadow" stroke-width="1.5" opacity="0.5" />
    </g>

    <!-- body -->
    <ellipse cx="0" cy="10" rx="34" ry="40" :fill="`url(#${bodyGradientId})`" />
    <!-- segments -->
    <path d="M-30 24 Q0 32 30 24" :stroke="props.shadow" stroke-width="2.5" fill="none" stroke-linecap="round" opacity="0.7" />
    <path d="M-26 38 Q0 46 26 38" :stroke="props.shadow" stroke-width="2.5" fill="none" stroke-linecap="round" opacity="0.7" />
    <!-- tail flare -->
    <path d="M-22 50 Q0 60 22 50 L18 56 Q0 64 -18 56 Z" :fill="`url(#${bodyGradientId})`" />
    <!-- head bump -->
    <circle cx="0" cy="-10" r="22" :fill="`url(#${bodyGradientId})`" />
    <!-- antennae -->
    <path d="M-6 -28 Q-10 -38 -8 -45" :stroke="props.shadow" stroke-width="1.6" fill="none" stroke-linecap="round" />
    <path d="M6 -28 Q10 -38 8 -45" :stroke="props.shadow" stroke-width="1.6" fill="none" stroke-linecap="round" />
    <circle cx="-8" cy="-45" r="1.8" :fill="props.shadow" />
    <circle cx="8" cy="-45" r="1.8" :fill="props.shadow" />

    <!-- face -->
    <ellipse v-if="props.mood === 'wink'" cx="-7" cy="-2" rx="3" ry="0.5" fill="#1A1816" />
    <ellipse v-else-if="props.mood === 'worried'" cx="-7" cy="-2" rx="2.2" ry="2.8" fill="#1A1816" />
    <ellipse v-else cx="-7" cy="-2" rx="2.2" ry="2.6" fill="#1A1816" />
    <ellipse cx="7" cy="-2" rx="2.2" ry="2.6" fill="#1A1816" />
    <path v-if="props.mood === 'happy'" d="M-4 6 Q0 9 4 6" stroke="#1A1816" stroke-width="1.5" fill="none" stroke-linecap="round" />
    <path v-else-if="props.mood === 'worried'" d="M-4 8 Q0 5 4 8" stroke="#1A1816" stroke-width="1.5" fill="none" stroke-linecap="round" />
    <path v-else d="M-4 6 L4 6" stroke="#1A1816" stroke-width="1.5" fill="none" stroke-linecap="round" />
    <!-- cheek highlight -->
    <ellipse cx="-10" cy="4" rx="3" ry="2" fill="#FFF8EE" opacity="0.35" />

    <!-- optional tool -->
    <g v-if="props.tool === 'wrench'" transform="translate(-66 -55) rotate(-30)">
      <rect x="-2" y="-22" width="4" height="28" fill="#4A4640" />
      <circle cx="0" cy="-26" r="6" fill="#4A4640" />
      <circle cx="0" cy="-26" r="2.5" fill="var(--paper)" />
    </g>
    <g v-else-if="props.tool === 'magnifier'" transform="translate(70 -55) rotate(20)">
      <circle cx="0" cy="0" r="14" fill="rgba(183,217,225,0.4)" stroke="#4A4640" stroke-width="3" />
      <line x1="10" y1="10" x2="22" y2="22" stroke="#4A4640" stroke-width="4" stroke-linecap="round" />
    </g>
    <g v-else-if="props.tool === 'clipboard'" transform="translate(-60 0) rotate(-12)">
      <rect x="-12" y="-16" width="24" height="32" rx="2" fill="#FFF8EE" stroke="#4A4640" stroke-width="1.5" />
      <rect x="-6" y="-19" width="12" height="6" rx="1" fill="#4A4640" />
      <line x1="-7" y1="-6" x2="7" y2="-6" stroke="#4A4640" stroke-width="1" />
      <line x1="-7" y1="0" x2="7" y2="0" stroke="#4A4640" stroke-width="1" />
      <line x1="-7" y1="6" x2="3" y2="6" stroke="#4A4640" stroke-width="1" />
    </g>
  </svg>
</template>
