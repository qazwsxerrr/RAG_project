<template>
  <div class="bg-white border border-slate-200/90 rounded-xl p-5 sm:p-6 shadow-sm">
    <!-- 顶栏状态与说明 -->
    <div class="flex flex-wrap items-center justify-between gap-3 pb-4 mb-4 border-b border-slate-100">
      <div class="flex items-center space-x-3">
        <div class="w-3 h-3 rounded-full" :class="overallStatusDotClass"></div>
        <div>
          <div class="flex items-center gap-2">
            <h3 class="text-sm font-bold text-slate-900 tracking-tight">文档处理进度</h3>
            <StatusTag :status="overallStatus" :custom-text="currentStatusText" variant="pill" />
          </div>
          <div v-if="docId" class="text-[11px] text-slate-400 font-mono mt-0.5 flex items-center gap-2">
            <span>文档 ID: <span class="text-slate-700 font-medium">{{ docId }}</span></span>
            <span v-if="fileName" class="text-slate-500 font-sans">· {{ fileName }}</span>
          </div>
        </div>
      </div>

      <div class="flex items-center space-x-2">
        <!-- 若处于防重预警挂起状态，在顶栏放置醒目的处理决策按钮 -->
        <button
          v-if="overallStatus === 'duplicate_warning'"
          type="button"
          @click="emit('duplicateWarning', matchedDocId)"
          class="text-xs text-white bg-orange-600 hover:bg-orange-700 border border-orange-700 px-3 py-1.5 rounded-lg flex items-center gap-1.5 font-medium shadow-sm transition-all cursor-pointer animate-pulse"
        >
          <AlertTriangle class="w-3.5 h-3.5" />
          <span>处理相似文档</span>
        </button>

        <!-- 刷新状态 -->
        <button
          type="button"
          @click="emit('reconnect')"
          :disabled="isReconnecting"
          class="text-xs text-blue-700 hover:text-blue-800 bg-blue-50 hover:bg-blue-100/80 border border-blue-200 px-3 py-1.5 rounded-lg flex items-center gap-1.5 font-medium transition-all disabled:opacity-50 cursor-pointer"
        >
          <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': isReconnecting }" />
          <span>刷新状态</span>
        </button>
      </div>
    </div>

    <!-- 快照同步失败提示与重试条 -->
    <div
      v-if="snapshotError"
      role="alert"
      class="mb-4 p-3 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-800 flex items-center justify-between gap-3"
    >
      <div class="flex items-center gap-2 min-w-0">
        <AlertCircle class="w-4 h-4 text-rose-600 shrink-0" />
        <span class="truncate">同步进度快照失败：{{ snapshotError }}</span>
      </div>
      <button
        type="button"
        @click="emit('reconnect')"
        :disabled="isReconnecting"
        class="px-2.5 py-1 rounded-lg bg-white hover:bg-rose-100/70 border border-rose-200 text-rose-700 text-[11px] font-medium transition-colors shrink-0 cursor-pointer disabled:opacity-50"
      >
        重试同步
      </button>
    </div>

    <!-- 11 节点全量流转轴 -->
    <div class="relative py-4 overflow-x-auto min-w-[880px]">
      <!-- 导轨连线 (贯穿 11 个节点中心) -->
      <div class="absolute left-10 right-10 top-8 h-0.5 bg-slate-200 -z-0"></div>

      <div class="flex items-start justify-between relative z-10 w-full px-2">
        <div
          v-for="step in steps"
          :key="step.index"
          class="flex flex-col items-center text-center group cursor-default w-20 shrink-0"
        >
          <!-- 节点圆形徽标 -->
          <div
            class="w-8 h-8 rounded-full flex items-center justify-center text-xs font-bold transition-all duration-300 relative bg-white shadow-sm"
            :class="getNodeClass(step)"
          >
            <Check v-if="step.status === 'finish'" class="w-4 h-4 text-emerald-600" :stroke-width="3" />
            <Minus v-else-if="step.status === 'skipped'" class="w-3.5 h-3.5 text-slate-400" :stroke-width="2.5" />
            <span v-else-if="step.status === 'process'" class="relative flex items-center justify-center">
              <span class="animate-ping absolute w-4 h-4 rounded-full bg-blue-400 opacity-60"></span>
              <span class="w-2.5 h-2.5 rounded-full bg-blue-600"></span>
            </span>
            <span v-else-if="step.status === 'warning'" class="relative flex items-center justify-center">
              <span class="animate-ping absolute w-4 h-4 rounded-full bg-orange-400 opacity-60"></span>
              <AlertTriangle class="w-4 h-4 text-orange-600 relative z-10" :stroke-width="2.5" />
            </span>
            <AlertCircle v-else-if="step.status === 'error'" class="w-4 h-4 text-rose-600" :stroke-width="2.5" />
            <span v-else class="text-[11px] text-slate-400 font-mono">{{ step.index }}</span>
          </div>

          <!-- 节点名称与状态 -->
          <div class="mt-2.5 w-full">
            <div
              class="text-xs font-semibold tracking-tight whitespace-nowrap transition-colors"
              :class="[
                step.status === 'process' ? 'text-blue-600' :
                step.status === 'finish' ? 'text-emerald-700' :
                step.status === 'skipped' ? 'text-slate-400' :
                step.status === 'warning' ? 'text-orange-600 font-bold' :
                step.status === 'error' ? 'text-rose-600 font-bold' : 'text-slate-600'
              ]"
            >
              {{ step.name }}
            </div>
            <div
              class="text-[10px] mt-0.5 font-mono truncate px-1"
              :class="
                step.status === 'finish'
                  ? 'text-emerald-600 font-medium'
                  : step.status === 'warning'
                    ? 'text-orange-600 font-bold'
                    : 'text-slate-400'
              "
              :title="step.detail"
            >
              {{ getStepStatusLabel(step) }}
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 错误详情呈现面板 (支持复制与断点重试续跑) -->
    <div
      v-if="overallStatus === 'failed'"
      class="mt-4 p-4 rounded-xl bg-rose-50/90 border border-rose-200 text-xs text-rose-900 shadow-sm"
    >
      <div class="flex items-start gap-3">
        <div class="w-7 h-7 rounded-lg bg-rose-100 flex items-center justify-center shrink-0 text-rose-600 mt-0.5">
          <AlertCircle class="w-4 h-4" :stroke-width="2.5" />
        </div>
        <div class="flex-1 min-w-0">
          <div class="flex items-center justify-between gap-2">
            <span class="font-bold text-rose-800 text-xs sm:text-sm">
              第 {{ currentStepIndex }} 步 [{{ currentStepName }}] 执行异常
            </span>
            <div class="flex items-center gap-2 shrink-0">
              <button
                type="button"
                @click="copyError"
                class="px-2.5 py-1 rounded-md bg-rose-100 hover:bg-rose-200 text-rose-700 text-[11px] font-medium transition-colors cursor-pointer flex items-center gap-1"
              >
                <Check v-if="copied" class="w-3 h-3" />
                <Copy v-else class="w-3 h-3" />
                <span>{{ copied ? '已复制' : '复制错误' }}</span>
              </button>
              <button
                type="button"
                :disabled="isRetrying"
                @click="emit('retryCurrentStep')"
                class="px-3 py-1 rounded-md bg-rose-600 hover:bg-rose-700 text-white text-[11px] font-medium transition-colors shadow-sm flex items-center gap-1.5 cursor-pointer disabled:opacity-50"
              >
                <Loader2 v-if="isRetrying" class="w-3 h-3 animate-spin" />
                <RotateCw v-else class="w-3 h-3" />
                <span>{{ isRetrying ? '正在重试...' : '重试当前步骤' }}</span>
              </button>
            </div>
          </div>
          <p class="mt-2 font-mono text-[11px] leading-relaxed text-rose-700 bg-white/80 p-3 rounded-lg border border-rose-200/80 break-all whitespace-pre-wrap select-text">
            {{ errorMessage || currentFailedDetail || '当前步骤执行异常，可尝试点击「重试当前步骤」从断点续跑。' }}
          </p>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import { useClipboard } from '@vueuse/core';
import { toast } from 'vue-sonner';
import {
  AlertCircle,
  AlertTriangle,
  Check,
  Copy,
  Loader2,
  Minus,
  RefreshCw,
  RotateCw,
} from 'lucide-vue-next';
import type { PipelineStep } from '@/types';
import StatusTag from '@/components/documents/StatusTag.vue';
import { getErrorMessage } from '@/utils/errors';

const props = defineProps<{
  docId: string;
  fileName?: string;
  steps: PipelineStep[];
  overallStatus: string;
  currentStepIndex: number;
  currentStepName: string;
  currentStatusText: string;
  isReconnecting: boolean;
  isRetrying: boolean;
  errorMessage: string;
  currentFailedDetail: string;
  snapshotError: string;
  matchedDocId?: string;
}>();

const emit = defineEmits<{
  (e: 'reconnect'): void;
  (e: 'retryCurrentStep'): void;
  (e: 'duplicateWarning', matchedDocId?: string): void;
}>();

const { copy, copied, isSupported } = useClipboard({ legacy: true, copiedDuring: 2000 });

const overallStatusDotClass = computed(() => {
  switch (props.overallStatus) {
    case 'completed':
      return 'bg-emerald-500 shadow-[0_0_6px_rgba(16,185,129,0.5)]';
    case 'queued':
    case 'pending':
      return 'bg-indigo-500 animate-pulse shadow-[0_0_6px_rgba(99,102,241,0.5)]';
    case 'running':
      return 'bg-blue-500 animate-pulse shadow-[0_0_6px_rgba(59,130,246,0.5)]';
    case 'pending_review':
      return 'bg-amber-500 animate-ping';
    case 'duplicate_warning':
      return 'bg-orange-500 animate-ping';
    case 'failed':
      return 'bg-rose-500';
    default:
      return 'bg-slate-400';
  }
});

const getNodeClass = (step: PipelineStep) => {
  if (step.status === 'finish') return 'border-2 border-emerald-500 bg-emerald-50 text-emerald-600';
  if (step.status === 'skipped') return 'border-2 border-dashed border-slate-300 bg-slate-50 text-slate-400';
  if (step.status === 'process') return 'border-2 border-blue-600 bg-blue-50 text-blue-600 ring-4 ring-blue-100';
  if (step.status === 'error') return 'border-2 border-rose-600 bg-rose-50 text-rose-600 ring-4 ring-rose-100';
  if (step.status === 'warning') return 'border-2 border-orange-500 bg-orange-50 text-orange-600 ring-4 ring-orange-100';
  return 'border-2 border-slate-200 text-slate-300';
};

const getStepStatusLabel = (step: PipelineStep) => {
  if (step.status === 'finish') return '完成';
  if (step.status === 'skipped') {
    return step.detail && step.detail.includes('无需审核') ? '无需审核' : '已跳过';
  }
  if (step.status === 'process') return '执行中';
  if (step.status === 'warning') return '待确认';
  if (step.status === 'error') return '失败';
  return '等待';
};

const copyError = async () => {
  const text = props.errorMessage || props.currentFailedDetail;
  if (!text) return;
  if (!isSupported.value) {
    toast.error('当前浏览器环境不支持剪贴板复制');
    return;
  }
  try {
    await copy(text);
  } catch (err: unknown) {
    toast.error(`复制失败: ${getErrorMessage(err, '请手动复制内容')}`);
  }
};
</script>
