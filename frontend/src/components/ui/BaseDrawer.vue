<template>
  <DialogRoot :open="open" @update:open="handleOpenChange">
    <DialogPortal>
      <DialogOverlay
        :class="cn('fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-sm', overlayClass)"
      />
      <DialogContent
        aria-modal="true"
        :class="
          cn(
            'fixed inset-y-0 right-0 z-50 w-full max-w-2xl bg-white h-full shadow-2xl border-l border-slate-200 flex flex-col focus:outline-none',
            contentClass
          )
        "
        @pointer-down-outside="handleOutsideInteract"
        @interact-outside="handleOutsideInteract"
        @escape-key-down="handleEscapeKeyDown"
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
              type="button"
              aria-label="关闭抽屉"
              class="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 hover:bg-slate-100 transition-colors cursor-pointer shrink-0"
            >
              <X class="w-4 h-4" />
            </DialogClose>
          </div>
        </template>
        <template v-else>
          <DialogTitle class="sr-only">{{ title || ariaLabel || '侧边抽屉' }}</DialogTitle>
          <DialogDescription class="sr-only">
            {{ description || title || ariaLabel || '侧边抽屉内容' }}
          </DialogDescription>
          <slot name="header" />
        </template>

        <slot />
        <slot name="footer" />
      </DialogContent>
    </DialogPortal>
  </DialogRoot>
</template>

<script setup lang="ts">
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

const props = withDefaults(
  defineProps<{
    open: boolean;
    title?: string;
    description?: string;
    ariaLabel?: string;
    contentClass?: string;
    overlayClass?: string;
    preventOutsideClose?: boolean;
    preventEscapeClose?: boolean;
  }>(),
  {
    preventOutsideClose: false,
    preventEscapeClose: false,
  }
);

const emit = defineEmits<{
  (e: 'update:open', val: boolean): void;
  (e: 'close'): void;
}>();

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
};
</script>
