<script setup lang="ts">
withDefaults(defineProps<{
  variant?: 'outline' | 'ghost'
  size?: 'default' | 'icon'
}>(), { variant: 'outline', size: 'default' })
</script>

<template>
  <button
    type="button"
    class="inline-flex shrink-0 cursor-pointer items-center justify-center gap-2 whitespace-nowrap rounded-lg text-sm font-medium transition-colors hover:bg-[var(--quiet)] disabled:pointer-events-none disabled:opacity-50 [&_svg]:size-4"
    :class="[
      variant === 'outline' ? 'border border-[var(--line)] bg-[var(--surface)]' : 'text-[var(--muted)] hover:text-[var(--ink)]',
      size === 'icon' ? 'size-9' : 'h-9 px-3',
    ]"
  >
    <slot />
  </button>
</template>
