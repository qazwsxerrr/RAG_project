<template>
  <DialogRoot :open="open" @update:open="handleOpenChange">
    <DialogPortal>
      <DialogOverlay
        :class="cn('fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-sm', overlayClass)"
      />
      <DialogContent
        aria-modal="true"
        :class="cn(variantConfig.contentClass, contentClass)"
        @interact-outside="handleOutsideInteract"
        @escape-key-down="handleEscapeKeyDown"
        @open-auto-focus="(e) => emit('openAutoFocus', e)"
      >
        <template v-if="title && !$slots.header">
          <div class="px-6 py-4 border-b border-slate-100 flex items-start justify-between gap-4 shrink-0">
            <div class="min-w-0">
              <DialogTitle class="text-base font-bold text-slate-900 truncate">
                {{ title }}
              </DialogTitle>
              <DialogDescription v-if="description" class="text-xs text-slate-500 mt-0.5">
                {{ description }}
              </DialogDescription>
              <DialogDescription v-else class="sr-only">
                {{ title }}
              </DialogDescription>
            </div>
            <DialogClose
              v-if="showCloseButton"
              type="button"
              :aria-label="variantConfig.closeLabel"
              class="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 hover:bg-slate-100 transition-colors cursor-pointer shrink-0"
            >
              <X class="w-4 h-4" />
            </DialogClose>
          </div>
        </template>
        <template v-else>
          <DialogTitle class="sr-only">{{ title || ariaLabel || variantConfig.fallbackTitle }}</DialogTitle>
          <DialogDescription class="sr-only">
            {{ description || title || ariaLabel || variantConfig.fallbackDescription }}
          </DialogDescription>
          <slot name="header" />
        </template>

        <slot />
        <slot name="footer" />
      </DialogContent>
    </DialogPortal>
  </DialogRoot>
</template>

<script lang="ts">
export interface BaseDialogProps {
  open: boolean;
  title?: string;
  description?: string;
  ariaLabel?: string;
  contentClass?: string;
  overlayClass?: string;
  preventOutsideClose?: boolean;
  preventEscapeClose?: boolean;
  showCloseButton?: boolean;
  variant?: 'dialog' | 'drawer';
}
</script>

<script setup lang="ts">
import { computed } from 'vue';
import {
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogOverlay,
  DialogPortal,
  DialogRoot,
  DialogTitle,
} from 'reka-ui';
import { X } from 'lucide-vue-next';
import { cn } from '../../lib/utils';

const VARIANT_CONFIG = {
  dialog: {
    contentClass:
      'fixed left-1/2 top-1/2 z-50 -translate-x-1/2 -translate-y-1/2 w-[calc(100%-2rem)] max-w-lg max-h-[90vh] rounded-2xl bg-white border border-slate-200 shadow-2xl flex flex-col overflow-hidden focus:outline-none',
    closeLabel: '关闭弹窗',
    fallbackTitle: '对话框',
    fallbackDescription: '对话框内容',
  },
  drawer: {
    contentClass:
      'fixed inset-y-0 right-0 z-50 w-full max-w-2xl bg-white h-full shadow-2xl border-l border-slate-200 flex flex-col focus:outline-none',
    closeLabel: '关闭抽屉',
    fallbackTitle: '侧边抽屉',
    fallbackDescription: '侧边抽屉内容',
  },
} as const;

const props = withDefaults(defineProps<BaseDialogProps>(), {
  preventOutsideClose: false,
  preventEscapeClose: false,
  showCloseButton: true,
  variant: 'dialog',
});

const emit = defineEmits<{
  (e: 'update:open', val: boolean): void;
  (e: 'close'): void;
  (e: 'escapeKeyDown', event: KeyboardEvent): void;
  (e: 'openAutoFocus', event: Event): void;
}>();

const variantConfig = computed(() => VARIANT_CONFIG[props.variant]);

const handleOpenChange = (val: boolean) => {
  emit('update:open', val);
  if (!val) {
    emit('close');
  }
};

const handleOutsideInteract = (event: Event) => {
  if (props.preventOutsideClose) {
    event.preventDefault();
  }
};

const handleEscapeKeyDown = (event: KeyboardEvent) => {
  if (props.preventEscapeClose) {
    event.preventDefault();
  }
  emit('escapeKeyDown', event);
};
</script>
