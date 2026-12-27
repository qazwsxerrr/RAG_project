<template>
  <div class="bg-white border border-slate-200/90 rounded-xl p-5 shadow-sm flex flex-col h-[540px]">
    <!-- 控制台顶栏 -->
    <div class="flex items-center justify-between pb-3 border-b border-slate-100 shrink-0">
      <div class="flex items-center gap-2">
        <h4 class="text-xs font-bold text-slate-900 tracking-tight">处理日志</h4>
      </div>

      <div class="flex items-center space-x-2 text-[11px]">
        <button
          type="button"
          @click="emit('clear')"
          class="text-slate-400 hover:text-slate-700 px-1.5 py-0.5 rounded hover:bg-slate-100 transition-colors cursor-pointer"
        >
          清空
        </button>
      </div>
    </div>

    <!-- 日志流列表 -->
    <div
      ref="logsContainerRef"
      class="flex-1 overflow-y-auto space-y-2 pt-3 font-mono text-[11px] pr-1 select-text"
    >
      <div
        v-for="log in logs"
        :key="log.id"
        class="flex items-start gap-2 leading-relaxed"
      >
        <span class="text-slate-400 shrink-0 text-[10px]">{{ log.time }}</span>
        <span
          class="px-1.5 py-0.5 rounded text-[10px] shrink-0 font-medium"
          :class="log.tagClass"
        >
          {{ log.tag }}
        </span>
        <span class="text-slate-700 break-all">{{ log.message }}</span>
      </div>

      <div v-if="logs.length === 0" class="py-16 text-center text-xs text-slate-400">
        暂无处理日志
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, watch, nextTick } from 'vue';
import type { ConsoleLog } from '@/composables/usePipelineMonitor';

const props = defineProps<{
  logs: ConsoleLog[];
}>();

const emit = defineEmits<{
  (e: 'clear'): void;
}>();

const logsContainerRef = ref<HTMLElement | null>(null);

watch(
  () => props.logs[props.logs.length - 1]?.id,
  (lastId) => {
    if (!lastId) return;
    void nextTick(() => {
      if (logsContainerRef.value) {
        logsContainerRef.value.scrollTop = logsContainerRef.value.scrollHeight;
      }
    });
  }
);
</script>
