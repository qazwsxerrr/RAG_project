<template>
  <AlertDialogRoot :open="state.open" @update:open="handleOpenChange">
    <AlertDialogPortal>
      <AlertDialogOverlay class="fixed inset-0 z-[100] bg-slate-900/40 backdrop-blur-sm" />
      <AlertDialogContent
        aria-modal="true"
        class="fixed left-1/2 top-1/2 z-[101] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 rounded-2xl bg-white border border-slate-200 p-6 shadow-2xl focus:outline-none"
        @escape-key-down="handleCancel"
      >
        <AlertDialogTitle class="text-base font-bold text-slate-900">
          {{ state.title }}
        </AlertDialogTitle>
        <AlertDialogDescription class="mt-2 text-sm leading-relaxed text-slate-600 whitespace-pre-line">
          {{ state.description }}
        </AlertDialogDescription>
        <div class="mt-6 flex items-center justify-end gap-2.5">
          <AlertDialogCancel
            type="button"
            @click="handleCancel"
            class="px-4 py-2 rounded-lg text-xs font-medium bg-white border border-slate-200 text-slate-700 hover:bg-slate-50 transition-colors cursor-pointer"
          >
            {{ state.cancelText || '取消' }}
          </AlertDialogCancel>
          <AlertDialogAction
            type="button"
            @click="handleConfirm"
            :class="
              cn(
                'px-4 py-2 rounded-lg text-xs font-semibold text-white transition-colors cursor-pointer',
                state.variant === 'primary'
                  ? 'bg-blue-600 hover:bg-blue-700'
                  : 'bg-rose-600 hover:bg-rose-700'
              )
            "
          >
            {{ state.confirmText || '确认' }}
          </AlertDialogAction>
        </div>
      </AlertDialogContent>
    </AlertDialogPortal>
  </AlertDialogRoot>
</template>

<script setup lang="ts">
import {
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogOverlay,
  AlertDialogPortal,
  AlertDialogRoot,
  AlertDialogTitle,
} from 'reka-ui';
import { cn } from '../../lib/utils';
import { resolveConfirm, useConfirmState } from '../../composables/useConfirm';

const state = useConfirmState();

const handleConfirm = () => {
  resolveConfirm(true);
};

const handleCancel = () => {
  resolveConfirm(false);
};

const handleOpenChange = (val: boolean) => {
  if (!val) {
    state.open = false;
    queueMicrotask(() => {
      if (!state.open) {
        resolveConfirm(false);
      }
    });
  }
};
</script>
