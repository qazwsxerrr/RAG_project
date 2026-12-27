<template>
  <BaseDialog
    :open="visible"
    contentClass="max-w-5xl p-6 max-h-[92vh]"
    ariaLabel="文档切片详情"
    @close="$emit('close')"
  >
    <!-- 弹窗顶栏 -->
    <div class="flex items-center justify-between pb-3.5 border-b border-slate-100 shrink-0 gap-3">
      <div class="min-w-0">
        <div class="flex items-center gap-3 flex-wrap">
          <h3 class="text-base font-bold text-slate-900 flex items-center gap-2">
            <FileText class="w-4 h-4 text-blue-600 shrink-0" />
            <span>文档切片详情</span>
          </h3>
          <span class="text-xs text-slate-400 font-mono">
            {{ loading ? '加载中...' : loadError ? '加载失败' : `共 ${chunks.length} 个切片` }}
          </span>
        </div>
        <p class="text-xs text-slate-500 mt-1 font-mono truncate max-w-2xl" :title="fileName">
          文档: <span class="text-slate-700 font-medium">{{ fileName }}</span>
        </p>
      </div>
      <button
        type="button" aria-label="关闭弹窗" title="关闭弹窗"
        class="text-slate-400 hover:text-slate-700 w-8 h-8 rounded-lg flex items-center justify-center hover:bg-slate-100 transition-colors cursor-pointer shrink-0"
        @click="$emit('close')"
      ><X class="w-4 h-4" /></button>
    </div>

    <!-- 切片类型筛选栏 -->
    <div v-if="!loading && !loadError && chunks.length > 0" class="pt-3 pb-1 flex flex-wrap items-center justify-between gap-2 shrink-0 text-xs">
      <div class="inline-flex items-center gap-1 p-1 bg-slate-100 rounded-xl overflow-x-auto">
        <button
          v-for="tab in filterTabs"
          :key="tab.key"
          type="button"
          class="px-2.5 py-1 rounded-lg font-medium transition-all flex items-center gap-1.5 whitespace-nowrap cursor-pointer"
          :class="selectedType === tab.key ? 'bg-white text-slate-900 shadow-sm font-semibold' : 'text-slate-500 hover:text-slate-800'"
          @click="selectFilterType(tab.key)"
        >
          <span>{{ tab.label }}</span>
          <span class="text-[10px] font-mono px-1.5 py-0.5 rounded-full" :class="selectedType === tab.key ? 'bg-blue-50 text-blue-700' : 'bg-slate-200/70 text-slate-500'">
            {{ tab.count }}
          </span>
        </button>
      </div>
      <span v-if="filteredChunks.length > pageSize" class="text-[11px] text-slate-400 font-mono">
        第 {{ currentPage }} / {{ totalPages }} 页（每页 {{ pageSize }} 条）
      </span>
    </div>

    <!-- 切片列表滚动区域 -->
    <div ref="scrollBodyRef" class="overflow-y-auto py-4 space-y-4 flex-1 pr-1.5">
      <div v-if="loading" class="text-center py-16 text-xs text-slate-500 flex flex-col items-center gap-3">
        <Loader2 class="w-6 h-6 animate-spin text-blue-600" />
        <span>正在加载切片内容...</span>
      </div>

      <div v-else-if="loadError" role="alert" class="p-5 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 flex flex-col items-center justify-center gap-3 text-center my-6">
        <div class="flex items-center gap-2 font-semibold text-rose-800">
          <AlertTriangle class="w-4 h-4 text-rose-600 shrink-0" />
          <span>文档切片加载失败</span>
        </div>
        <p class="text-rose-700 max-w-lg">{{ loadError }}</p>
        <button type="button" class="px-3.5 py-1.5 rounded-lg bg-white border border-rose-200 text-rose-700 hover:bg-rose-100/60 font-medium transition-colors cursor-pointer" @click="loadChunks(docId)">重试</button>
      </div>

      <div v-else-if="filteredChunks.length === 0" class="text-center py-16 text-xs text-slate-400">
        {{ chunks.length === 0 ? '暂未找到切片数据或文档尚在处理中' : '当前筛选分类下暂无切片' }}
      </div>

      <ChunkCard
        v-else
        v-for="chunk in pagedChunks"
        :key="chunk.chunk_index"
        :chunk="chunk"
        :activeTab="activeTabs[chunk.chunk_index] || 'render'"
        :mermaidSvg="mermaidSvgs[chunk.chunk_index]"
        :mermaidError="mermaidErrors[chunk.chunk_index]"
        :assetBlobUrl="assetBlobCache.getUrl(chunk.asset_url)"
        :assetError="assetBlobCache.getError(chunk.asset_url)"
        @changeTab="setTab(chunk.chunk_index, $event)"
        @openLightbox="lightboxUrl = $event"
        @retryAsset="retryAsset"
        @openAssetNewTab="openProtectedImageInNewTab"
      />
    </div>

    <!-- 底部分页与关闭栏 -->
    <div class="pt-3 border-t border-slate-100 flex items-center justify-between shrink-0">
      <div v-if="!loadError && filteredChunks.length > pageSize" class="flex items-center gap-2 text-xs">
        <button type="button" :disabled="currentPage <= 1" class="px-3 py-1.5 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 disabled:opacity-40 disabled:cursor-not-allowed transition-colors cursor-pointer" @click="goPage(currentPage - 1)">上一页</button>
        <span class="text-slate-500 font-mono text-[11px]">{{ currentPage }} / {{ totalPages }}</span>
        <button type="button" :disabled="currentPage >= totalPages" class="px-3 py-1.5 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 disabled:opacity-40 disabled:cursor-not-allowed transition-colors cursor-pointer" @click="goPage(currentPage + 1)">下一页</button>
      </div>
      <div v-else></div>
      <button type="button" class="px-5 py-2 bg-slate-100 hover:bg-slate-200 text-slate-700 text-xs font-medium rounded-xl transition-colors cursor-pointer" @click="$emit('close')">关闭</button>
    </div>
  </BaseDialog>

  <!-- 嵌套 Reka BaseDialog 图片大图灯箱（独立焦点陷阱与原生分层 Esc） -->
  <BaseDialog
    :open="Boolean(lightboxUrl)"
    ariaLabel="大图预览"
    overlayClass="z-[60] bg-slate-950/85 backdrop-blur-md"
    contentClass="z-[60] max-w-5xl max-h-[92vh] w-auto bg-transparent border-0 shadow-none p-4 sm:p-6 overflow-visible items-center justify-center"
    @close="lightboxUrl = null"
  >
    <div v-if="lightboxUrl" class="relative flex flex-col items-center">
      <div class="w-full flex items-center justify-end gap-3 pb-3 text-white text-xs">
        <a
          :href="lightboxUrl"
          target="_blank"
          rel="noopener noreferrer"
          class="hover:underline flex items-center gap-1 bg-white/20 px-2.5 py-1 rounded backdrop-blur-sm"
        >
          <span>新标签打开原图</span>
          <ExternalLink class="w-3.5 h-3.5" />
        </a>
        <button
          type="button"
          aria-label="关闭大图"
          title="关闭大图 (Esc)"
          class="hover:text-slate-300 w-8 h-8 flex items-center justify-center rounded-full bg-white/10 hover:bg-white/20 transition-colors cursor-pointer"
          @click="lightboxUrl = null"
        >
          <X class="w-4 h-4" />
        </button>
      </div>
      <img :src="lightboxUrl" alt="大图预览" class="max-w-full max-h-[82vh] object-contain rounded-xl shadow-2xl border border-white/10" />
    </div>
  </BaseDialog>
</template>

<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from 'vue';
import { AlertTriangle, ExternalLink, FileText, Loader2, X } from 'lucide-vue-next';
import BaseDialog from '@/components/ui/BaseDialog.vue';
import ChunkCard from '@/components/documents/chunks/ChunkCard.vue';
import { documentsApi } from '@/api/documents';
import { useMermaidRenderer } from '@/composables/useMermaidRenderer';
import {
  buildChunkFilterTabs,
  filterChunksByType,
  getCleanMermaid,
  isFlowchartChunk,
  type ChunkFilterKey,
} from '@/utils/chunkFormatting';
import { getErrorMessage } from '@/utils/errors';
import { createSecureBlobCache, openProtectedImageInNewTab } from '@/utils/secureMedia';
import type { ChunkItem } from '@/types';

type ChunkViewTab = 'render' | 'source' | 'asset';

const props = defineProps<{ visible: boolean; docId: string; fileName: string }>();
defineEmits<{ (e: 'close'): void }>();

const { renderMermaid } = useMermaidRenderer();
const assetBlobCache = createSecureBlobCache();

const pageSize = 20;
const chunks = ref<ChunkItem[]>([]);
const loading = ref(false);
const loadError = ref('');
const scrollBodyRef = ref<HTMLElement | null>(null);
const currentPage = ref(1);
const selectedType = ref<ChunkFilterKey>('all');
const activeTabs = ref<Record<number, ChunkViewTab>>({});
const mermaidSvgs = ref<Record<number, string>>({});
const mermaidErrors = ref<Record<number, string>>({});
const lightboxUrl = ref<string | null>(null);
let chunkLoadSeq = 0;

const filterTabs = computed(() => buildChunkFilterTabs(chunks.value));
const filteredChunks = computed(() => filterChunksByType(chunks.value, selectedType.value));
const totalPages = computed(() => Math.max(1, Math.ceil(filteredChunks.value.length / pageSize)));
const pagedChunks = computed(() => {
  const start = (currentPage.value - 1) * pageSize;
  return filteredChunks.value.slice(start, start + pageSize);
});

const retryAsset = (assetUrl: string) => { assetBlobCache.retry(assetUrl).catch(() => {}); };

const preloadVisibleChunkAssets = () => {
  for (const c of pagedChunks.value) {
    if (c.asset_url) assetBlobCache.ensureLoaded(c.asset_url).catch(() => {});
  }
};

const setTab = (chunkIndex: number, tab: ChunkViewTab) => {
  activeTabs.value[chunkIndex] = tab;
  if (tab === 'asset') {
    const found = chunks.value.find((c) => c.chunk_index === chunkIndex);
    if (found?.asset_url) assetBlobCache.ensureLoaded(found.asset_url).catch(() => {});
  }
};

const renderVisibleFlowcharts = async (expectedSeq: number) => {
  const pending = pagedChunks.value.filter(
    (c) => isFlowchartChunk(c) && !mermaidSvgs.value[c.chunk_index] && !mermaidErrors.value[c.chunk_index]
  );
  for (const chunk of pending) {
    if (expectedSeq !== chunkLoadSeq) return;
    const code = getCleanMermaid(chunk.table_html);
    if (!code) continue;
    try {
      const svg = await renderMermaid(code, `chunk_${chunk.chunk_index}`);
      if (expectedSeq !== chunkLoadSeq) return;
      mermaidSvgs.value[chunk.chunk_index] = svg;
    } catch (err: unknown) {
      if (expectedSeq !== chunkLoadSeq) return;
      mermaidErrors.value[chunk.chunk_index] = getErrorMessage(err, 'Mermaid 流程图解析失败');
    }
  }
};

const refreshPageMedia = () => {
  const seq = chunkLoadSeq;
  nextTick(() => {
    if (seq !== chunkLoadSeq) return;
    if (scrollBodyRef.value) scrollBodyRef.value.scrollTop = 0;
    preloadVisibleChunkAssets();
    void renderVisibleFlowcharts(seq);
  });
};

const selectFilterType = (type: ChunkFilterKey) => {
  selectedType.value = type;
  currentPage.value = 1;
  refreshPageMedia();
};

const goPage = (p: number) => {
  const target = Math.max(1, Math.min(totalPages.value, p));
  if (target === currentPage.value) return;
  currentPage.value = target;
  refreshPageMedia();
};

const resetState = () => {
  chunks.value = [];
  loadError.value = '';
  currentPage.value = 1;
  selectedType.value = 'all';
  mermaidSvgs.value = {};
  mermaidErrors.value = {};
  activeTabs.value = {};
  lightboxUrl.value = null;
  assetBlobCache.revokeAll();
};

const loadChunks = async (docId: string) => {
  if (!docId) return;
  const seq = ++chunkLoadSeq;
  resetState();
  loading.value = true;
  try {
    const res = await documentsApi.getDocumentChunks(docId);
    if (seq !== chunkLoadSeq) return;
    chunks.value = res;
    await nextTick();
    if (seq !== chunkLoadSeq) return;
    preloadVisibleChunkAssets();
    await renderVisibleFlowcharts(seq);
  } catch (err: unknown) {
    if (seq !== chunkLoadSeq) return;
    loadError.value = getErrorMessage(err, '加载文档切片失败，请稍后重试');
    chunks.value = [];
  } finally {
    if (seq === chunkLoadSeq) loading.value = false;
  }
};

watch(
  () => [props.visible, props.docId] as const,
  ([vis, newId]) => {
    if (!vis) {
      ++chunkLoadSeq;
      loading.value = false;
      resetState();
      return;
    }
    if (newId) void loadChunks(newId);
  },
  { immediate: true }
);

onUnmounted(() => {
  ++chunkLoadSeq;
  assetBlobCache.revokeAll();
});
</script>
