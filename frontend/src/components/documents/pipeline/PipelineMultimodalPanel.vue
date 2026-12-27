<template>
  <div class="bg-white border border-slate-200/90 rounded-xl p-5 shadow-sm flex flex-col h-[540px]">
    <!-- 顶栏：标题与操作 -->
    <div class="flex items-center justify-between pb-3 border-b border-slate-100 shrink-0">
      <h4 class="text-xs font-bold text-slate-900 tracking-tight">图表与代码明细</h4>

      <button
        v-if="overallStatus === 'pending_review' && pendingReviews.length > 0"
        type="button"
        @click="emit('reviewRequired', pendingReviews)"
        class="px-3 py-1.5 bg-amber-500 hover:bg-amber-600 text-white rounded-lg text-xs font-medium shadow-sm flex items-center gap-1.5 transition-colors cursor-pointer"
      >
        <FileText class="w-3.5 h-3.5" />
        <span>打开人工审核 ({{ pendingReviews.length }})</span>
      </button>
      <button
        v-else-if="overallStatus === 'pending_review' && pendingReviews.length === 0"
        type="button"
        @click="emit('retryCurrentStep')"
        :disabled="isRetrying"
        class="px-3 py-1.5 bg-blue-600 hover:bg-blue-700 text-white rounded-lg text-xs font-medium shadow-sm flex items-center gap-1.5 transition-colors cursor-pointer disabled:opacity-50"
      >
        <span>{{ isRetrying ? '提交中...' : '重新解析入库' }}</span>
      </button>
      <button
        v-else-if="overallStatus === 'duplicate_warning'"
        type="button"
        @click="emit('duplicateWarning', matchedDocId)"
        class="px-3 py-1.5 bg-orange-600 hover:bg-orange-700 text-white rounded-lg text-xs font-medium shadow-sm flex items-center gap-1.5 transition-colors cursor-pointer animate-pulse"
      >
        <AlertTriangle class="w-3.5 h-3.5" />
        <span>处理相似文档确认</span>
      </button>
      <div v-else-if="pendingReviews.length > 0" class="text-[11px] text-slate-500 font-mono">
        共提取 <span class="font-bold text-slate-800">{{ pendingReviews.length }}</span> 项
      </div>
    </div>

    <!-- 多模态图元分类筛选分段器 -->
    <div class="flex items-center gap-1.5 p-1 bg-slate-100/90 rounded-xl my-3 shrink-0 text-xs overflow-x-auto">
      <button
        v-for="tab in multimodalTabs"
        :key="tab.key"
        type="button"
        @click="selectedMultimodalTab = tab.key"
        class="px-3 py-1.5 rounded-lg font-medium transition-all flex items-center gap-1.5 whitespace-nowrap cursor-pointer text-xs"
        :class="selectedMultimodalTab === tab.key ? 'bg-white text-slate-900 shadow-sm font-semibold' : 'text-slate-500 hover:text-slate-800 hover:bg-slate-200/50'"
      >
        <span>{{ tab.label }}</span>
        <span
          class="px-1.5 py-0.5 rounded-full text-[10px] font-mono"
          :class="selectedMultimodalTab === tab.key ? 'bg-blue-50 text-blue-700 font-semibold' : 'bg-slate-200/60 text-slate-500'"
        >
          {{ tab.count }}
        </span>
      </button>
    </div>

    <!-- 状态提示横幅：待审核 / 审核上下文过期 / 防重预警 -->
    <div
      v-if="overallStatus === 'pending_review' && pendingReviews.length > 0"
      class="mb-3 p-3 rounded-lg bg-amber-50/90 border border-amber-200 text-xs text-amber-900 flex items-start gap-2.5 shrink-0"
    >
      <span class="w-4 h-4 rounded-md bg-amber-200 text-amber-800 flex items-center justify-center shrink-0 mt-0.5 text-[11px] font-bold">!</span>
      <div class="flex-1 text-[11px] leading-relaxed">
        <span class="font-bold text-amber-900">等待人工审核确认。</span>
        请点击右上角按钮核对提取的图表与代码说明，确认后继续完成入库。
      </div>
    </div>

    <div
      v-else-if="overallStatus === 'pending_review' && pendingReviews.length === 0"
      class="mb-3 p-3 rounded-lg bg-rose-50/90 border border-rose-200 text-xs text-rose-900 flex items-start gap-2.5 shrink-0"
    >
      <span class="w-4 h-4 rounded-md bg-rose-200 text-rose-800 flex items-center justify-center shrink-0 mt-0.5 text-[11px] font-bold">!</span>
      <div class="flex-1 text-[11px] leading-relaxed">
        <span class="font-bold text-rose-900">待审核运行上下文已过期（后端服务曾重启）。</span>
        当前已无待审明细，请点击右上角“重新解析入库”恢复处理流程。
      </div>
    </div>

    <div
      v-if="overallStatus === 'duplicate_warning'"
      class="mb-3 p-3.5 rounded-lg bg-orange-50/95 border border-orange-200 text-xs text-orange-950 flex items-center justify-between gap-3 shrink-0"
    >
      <div class="flex items-start gap-2.5">
        <span class="w-4 h-4 rounded-md bg-orange-200 text-orange-800 flex items-center justify-center shrink-0 mt-0.5 text-[11px] font-bold">!</span>
        <div class="flex-1 text-[11px] leading-relaxed">
          <span class="font-bold text-orange-900">检测到知识库中已存在相似文档，入库已暂停。</span>
          请选择覆盖更新原文档或作为新文档独立入库。
        </div>
      </div>
      <button
        type="button"
        @click="emit('duplicateWarning', matchedDocId)"
        class="shrink-0 px-3.5 py-1.5 bg-orange-600 hover:bg-orange-700 text-white rounded-lg text-xs font-medium shadow-sm transition-colors cursor-pointer inline-flex items-center gap-1"
      >
        <span>立即处理</span>
        <ArrowRight class="w-3.5 h-3.5" />
      </button>
    </div>

    <!-- 可滚动内容区：条目列表 或 5 种真实状态反馈 -->
    <div class="flex-1 overflow-y-auto pr-1 space-y-2.5">
      <div v-if="filteredPendingReviews.length > 0" class="space-y-2.5">
        <div
          v-for="(item, idx) in filteredPendingReviews"
          :key="item.item_id"
          class="p-3 rounded-xl border border-slate-200/90 bg-white hover:border-slate-300 transition-all space-y-2.5 shadow-sm"
        >
          <div class="flex items-center justify-between text-xs gap-2">
            <div class="flex items-center gap-2 min-w-0">
              <span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-medium border shrink-0" :class="getTypeMeta(item.type).badgeClass">
                {{ getTypeMeta(item.type).label }}
              </span>
              <span class="font-bold text-slate-800 truncate text-xs">{{ item.title || `条目 ${idx + 1}` }}</span>
            </div>
            <div class="flex items-center gap-2 text-[11px] text-slate-400 font-mono shrink-0">
              <span>第 {{ item.display_page || item.page_idx + 1 }} 页</span>
              <span
                class="px-1.5 py-0.5 rounded text-[10px]"
                :class="item.status === 'approved' || item.status === 'modified' ? 'bg-emerald-50 text-emerald-600 border border-emerald-200' : 'bg-slate-100 text-slate-600'"
              >
                {{ getItemStatusLabel(item) }}
              </span>
              <button
                v-if="overallStatus === 'pending_review'"
                type="button"
                @click.stop="emit('reviewRequired', pendingReviews, getReviewItemIndex(item.item_id))"
                class="text-[10px] font-sans text-amber-700 hover:text-amber-800 bg-amber-50 hover:bg-amber-100 px-2 py-0.5 rounded border border-amber-200 transition-colors cursor-pointer inline-flex items-center gap-0.5"
              >
                <span>核对此项</span>
                <ArrowRight class="w-3 h-3" />
              </button>
            </div>
          </div>

          <!-- 缩略图 + 安全 Markdown 说明 -->
          <div class="bg-slate-50/70 p-2.5 rounded-lg border border-slate-100" :class="{ 'flex items-start gap-3': Boolean(item.asset_url) }">
            <template v-if="item.asset_url">
              <img
                v-if="getThumbUrl(item.asset_url)"
                :src="getThumbUrl(item.asset_url)"
                :alt="item.title || '图元缩略图'"
                class="h-16 w-auto max-w-[120px] object-contain rounded border border-slate-200/80 bg-white shrink-0 cursor-pointer"
                loading="lazy"
                @click="emit('reviewRequired', pendingReviews, getReviewItemIndex(item.item_id))"
                title="点击查看详情"
              />
              <button
                v-else-if="getThumbError(item.asset_url)"
                type="button"
                @click.stop="emit('retryThumb', item.asset_url)"
                :title="getThumbError(item.asset_url)"
                class="h-16 w-20 rounded border border-amber-200 bg-amber-50 shrink-0 flex flex-col items-center justify-center text-[10px] text-amber-700 hover:bg-amber-100 cursor-pointer px-1"
              >
                <span>加载失败</span>
                <span class="underline">重试</span>
              </button>
              <div
                v-else
                class="h-16 w-20 rounded border border-slate-200/80 bg-white shrink-0 flex items-center justify-center text-[10px] text-slate-400"
              >
                加载中
              </div>
            </template>

            <div class="flex-1 min-w-0">
              <div
                :class="isItemExpanded(item.item_id) ? 'max-h-56 overflow-y-auto pr-1' : item.asset_url ? 'line-clamp-2' : 'line-clamp-3'"
                class="text-xs text-slate-700 leading-relaxed break-words select-text markdown-body"
                v-html="renderedDescriptionMap[item.item_id] || ''"
              ></div>
              <div
                v-if="shouldShowExpand(item)"
                class="flex items-center justify-end"
                :class="item.asset_url ? 'pt-1' : 'pt-1.5 border-t border-slate-200/60 mt-1.5'"
              >
                <button
                  type="button"
                  @click.stop="toggleExpandItem(item.item_id)"
                  class="text-[10px] text-blue-600 hover:text-blue-700 font-sans font-medium flex items-center gap-0.5 cursor-pointer"
                >
                  <span>{{ isItemExpanded(item.item_id) ? '收起' : '展开全文' }}</span>
                  <ChevronUp v-if="isItemExpanded(item.item_id)" class="w-3 h-3" />
                  <ChevronDown v-else class="w-3 h-3" />
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div v-else-if="pendingReviews.length > 0" class="py-16 text-center text-xs text-slate-400">
        当前分类下暂无内容
      </div>

      <!-- 5 种真实空态 / 处理中态 -->
      <div v-else class="h-full flex flex-col items-center justify-center text-center p-6 space-y-2.5 text-slate-400">
        <template v-if="overallStatus === 'failed'">
          <div class="w-10 h-10 rounded-full bg-rose-50 text-rose-600 flex items-center justify-center border border-rose-200">
            <XCircle class="w-5 h-5" />
          </div>
          <div class="text-xs font-bold text-rose-700">文档处理中断</div>
          <p class="text-[11px] text-rose-600/90 max-w-[320px] font-mono break-all line-clamp-3">
            {{ errorMessage || currentFailedDetail || '当前步骤执行异常，处理流程已停止。' }}
          </p>
        </template>

        <template v-else-if="isMultimodalPhase">
          <div class="w-9 h-9 rounded-full border-2 border-blue-600 border-t-transparent animate-spin mb-1"></div>
          <div class="text-xs font-bold text-slate-800 flex items-center gap-1.5">
            <span class="inline-block w-2 h-2 rounded-full bg-blue-600 animate-ping"></span>
            <span>正在解析文档版面与图表...</span>
          </div>
          <p class="text-[11px] text-slate-500 max-w-[320px] leading-relaxed">{{ multimodalProcessingText }}</p>
          <div class="text-[10px] text-slate-400 font-mono mt-1">提取完成后将在此展示表格、图表与代码明细</div>
        </template>

        <template v-else-if="overallStatus === 'completed'">
          <div class="w-10 h-10 rounded-full bg-slate-100 text-slate-500 flex items-center justify-center">
            <FileText class="w-5 h-5" />
          </div>
          <div class="text-xs font-bold text-slate-700">纯文本文档 · 无图表或代码</div>
          <p class="text-[11px] text-slate-400 max-w-[280px]">该文档已完成入库，未包含独立表格或配图。</p>
        </template>

        <template v-else-if="currentStepIndex >= 8">
          <div class="w-10 h-10 rounded-full bg-slate-100 text-slate-400 flex items-center justify-center">
            <BookOpen class="w-5 h-5" />
          </div>
          <div class="text-xs font-bold text-slate-700">纯文本文档处理中</div>
          <p class="text-[11px] text-slate-400 max-w-[280px]">未包含独立表格或配图，正在执行文本切分与索引构建。</p>
        </template>

        <template v-else>
          <div class="w-8 h-8 rounded-full bg-slate-100 text-slate-400 flex items-center justify-center">
            <Clock class="w-4 h-4" />
          </div>
          <div class="text-xs font-bold text-slate-600">排队等待处理</div>
          <p class="text-[11px] text-slate-400 max-w-[260px]">任务开始后将依次解析文档版面并提取内容。</p>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue';
import {
  AlertTriangle, ArrowRight, BookOpen, ChevronDown, ChevronUp, Clock, FileText, XCircle,
} from 'lucide-vue-next';
import type { ReviewItem } from '@/types';
import { renderSafeMarkdown } from '@/utils/markdown';

const TYPE_META_MAP: Record<string, { label: string; badgeClass: string }> = {
  table: { label: '表格', badgeClass: 'bg-blue-50 text-blue-700 border-blue-200' },
  image: { label: '配图', badgeClass: 'bg-purple-50 text-purple-700 border-purple-200' },
  flowchart: { label: '流程图', badgeClass: 'bg-emerald-50 text-emerald-700 border-emerald-200' },
  code: { label: '代码块', badgeClass: 'bg-slate-100 text-slate-700 border-slate-200' },
};

const STEP_PROCESSING_HINTS: Record<number, string> = {
  2: '正在解析文档版面与图表...',
  3: '正在提取文档正文结构与版面信息...',
  4: '正在保存文档图表与截图...',
  5: '正在生成图表与配图内容说明...',
  6: '正在整理表格、代码块与流程图结构...',
  7: '正在整理待审核明细...',
};

const props = defineProps<{
  overallStatus: string;
  currentStepIndex: number;
  isRetrying: boolean;
  errorMessage: string;
  currentFailedDetail: string;
  pendingReviews: ReviewItem[];
  matchedDocId?: string;
  getThumbUrl: (assetUrl?: string) => string;
  getThumbError: (assetUrl?: string) => string;
}>();

const emit = defineEmits<{
  (e: 'reviewRequired', items: ReviewItem[], initialIndex?: number): void;
  (e: 'duplicateWarning', matchedDocId?: string): void;
  (e: 'retryCurrentStep'): void;
  (e: 'retryThumb', assetUrl?: string): void;
}>();

const selectedMultimodalTab = ref<string>('all');
const expandedItemIds = ref<Set<string>>(new Set());

const toggleExpandItem = (itemId: string) => {
  const next = new Set(expandedItemIds.value);
  if (next.has(itemId)) next.delete(itemId);
  else next.add(itemId);
  expandedItemIds.value = next;
};

const isItemExpanded = (itemId: string) => expandedItemIds.value.has(itemId);
const getReviewItemIndex = (itemId: string) => Math.max(0, props.pendingReviews.findIndex((r) => r.item_id === itemId));

const multimodalTabs = computed(() => [
  { key: 'all', label: '全部', count: props.pendingReviews.length },
  { key: 'table', label: '表格', count: props.pendingReviews.filter((r) => r.type === 'table').length },
  { key: 'flowchart', label: '流程图', count: props.pendingReviews.filter((r) => r.type === 'flowchart').length },
  { key: 'code', label: '代码块', count: props.pendingReviews.filter((r) => r.type === 'code').length },
  { key: 'image', label: '配图', count: props.pendingReviews.filter((r) => r.type === 'image').length },
]);

const filteredPendingReviews = computed(() =>
  selectedMultimodalTab.value === 'all'
    ? props.pendingReviews
    : props.pendingReviews.filter((r) => r.type === selectedMultimodalTab.value)
);

const isMultimodalPhase = computed(() => props.overallStatus === 'running' && props.currentStepIndex <= 7);
const multimodalProcessingText = computed(() => STEP_PROCESSING_HINTS[props.currentStepIndex] || '正在处理文档内容...');

const getTypeMeta = (type: string) =>
  TYPE_META_MAP[type] || { label: type || '条目', badgeClass: 'bg-slate-100 text-slate-700 border-slate-200' };

const getItemStatusLabel = (item: ReviewItem) => {
  if (item.status === 'modified') return '已修订';
  if (item.status === 'approved') return '已核对';
  return props.overallStatus === 'pending_review' ? '待核对' : '已提取';
};

const getItemDescription = (item: ReviewItem) =>
  item.user_description || item.vlm_description || (item.asset_url ? '' : item.raw_content || '') || '暂无说明';

const renderedDescriptionMap = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {};
  for (const item of props.pendingReviews) {
    map[item.item_id] = renderSafeMarkdown(getItemDescription(item));
  }
  return map;
});

const shouldShowExpand = (item: ReviewItem) => {
  const raw = item.asset_url
    ? item.vlm_description || item.user_description || ''
    : item.vlm_description || item.user_description || item.raw_content || '';
  return raw.length > (item.asset_url ? 70 : 90);
};
</script>
