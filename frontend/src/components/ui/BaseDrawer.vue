<template>
  <BaseDialog
    v-bind="props"
    variant="drawer"
    @update:open="(val) => emit('update:open', val)"
    @close="emit('close')"
  >
    <template v-if="$slots.header" #header>
      <slot name="header" />
    </template>
    <slot />
    <template v-if="$slots.footer" #footer>
      <slot name="footer" />
    </template>
  </BaseDialog>
</template>

<script setup lang="ts">
import BaseDialog, { type BaseDialogProps } from './BaseDialog.vue';

const props = defineProps<Omit<BaseDialogProps, 'variant' | 'showCloseButton'>>();

const emit = defineEmits<{
  (e: 'update:open', val: boolean): void;
  (e: 'close'): void;
}>();
</script>
