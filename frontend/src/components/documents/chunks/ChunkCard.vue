<template>
  <div class="border border-slate-200 rounded-xl p-4 bg-white hover:border-slate-300 transition-all space-y-3 shadow-sm">
    <!-- 切片标头与元数据 -->
    <div class="flex flex-wrap items-center justify-between gap-2 text-xs pb-2.5 border-b border-slate-100">
      <div class="flex items-center flex-wrap gap-2">
        <span class="font-bold text-slate-800 font-mono">{{ chunk.chunk_label || `第 ${chunk.chunk_index} 片` }}</span>
        <span class="text-slate-300">·</span>
        <span class="text-slate-600 bg-slate-100 px-2 py-0.5 rounded text-[11px]">第 {{ chunk.display_page || chunk.page_idx + 1 }} 页</span>
        <span v-if="mediaMeta" :class="mediaMeta.badgeClass" class="px-2 py-0.5 rounded border text-[11px] font-medium flex items-center gap-1">
          <span class="w-1.5 h-1.5 rounded-full" :class="mediaMeta.dotClass"></span>{{ mediaMeta.label }}
        </span>
      </div>
      <div class="text-[11px] text-slate-400 font-mono">字符数: {{ chunk.content.length }}</div>
    </div>

    <!-- 章节面包屑 -->
    <div v-if="chunk.breadcrumb && chunk.breadcrumb.length > 0" class="text-[11px] text-slate-500 flex items-center gap-1 flex-wrap">
      <span class="text-slate-400">章节层级:</span>
      <span v-for="(crumb, idx) in chunk.breadcrumb" :key="idx" class="flex items-center gap-1">
        <span class="text-slate-600 font-medium">{{ crumb }}</span>
        <span v-if="idx < chunk.breadcrumb.length - 1" class="text-slate-300">/</span>
      </span>
    </div>

    <!-- 分区一：原文档富媒体内容 -->
    <div v-if="mediaMeta" :class="mediaMeta.panelClass" class="rounded-xl border p-3 space-y-2.5">
      <div class="flex items-center justify-between gap-2 text-xs">
        <div class="flex items-center gap-1.5 font-semibold" :class="mediaMeta.titleClass">
          <GitBranch v-if="mediaKind === 'flowchart'" class="w-3.5 h-3.5" />
          <Table2 v-else-if="mediaKind === 'table'" class="w-3.5 h-3.5 text-amber-700" />
          <Code2 v-else-if="mediaKind === 'code'" class="w-3.5 h-3.5 text-sky-700" />
          <ImageIcon v-else class="w-3.5 h-3.5 text-purple-700" />
          <span>{{ mediaMeta.label }}</span>
          <span v-if="mediaKind === 'code'" class="px-1.5 py-0.5 bg-sky-100 text-sky-700 rounded text-[10px] font-mono uppercase font-bold">
            {{ codeDetails.lang }}
          </span>
        </div>

        <!-- 流程图 / 表格切换 Tab -->
        <div v-if="viewTabs.length > 0" class="flex items-center gap-1 bg-white p-0.5 rounded-lg border border-slate-200 text-[11px]">
          <button
            v-for="tab in viewTabs"
            :key="tab.key"
            type="button"
            @click="$emit('changeTab', tab.key)"
            :class="activeTab === tab.key ? mediaMeta.activeTabClass : 'text-slate-600 hover:text-slate-900'"
            class="px-2 py-0.5 rounded transition-colors cursor-pointer"
          >{{ tab.label }}</button>
        </div>

        <!-- 代码块复制按钮 -->
        <button
          v-else-if="mediaKind === 'code'"
          type="button"
          @click="handleCopy(codeDetails.code)"
          class="bg-white hover:bg-slate-100 border border-slate-200 text-slate-700 text-[11px] px-2.5 py-1 rounded-lg flex items-center gap-1 transition-colors shadow-sm font-medium cursor-pointer"
        >
          <Check v-if="copied" class="w-3.5 h-3.5 text-emerald-600" />
          <Copy v-else class="w-3.5 h-3.5 text-slate-400" />
          <span>{{ copied ? '已复制代码' : '复制代码' }}</span>
        </button>

        <!-- 配图新标签打开 -->
        <button
          v-else-if="mediaKind === 'image' && chunk.asset_url"
          type="button"
          @click="$emit('openAssetNewTab', assetBlobUrl || chunk.asset_url)"
          class="text-[11px] text-purple-700 hover:text-purple-800 font-medium flex items-center gap-1 cursor-pointer"
        >
          <span>在新标签打开</span>
          <ExternalLink class="w-3 h-3" />
        </button>
      </div>

      <!-- 流程图：矢量 SVG / 源码视图 -->
      <template v-if="mediaKind === 'flowchart'">
        <div v-show="activeTab === 'render'" class="bg-white rounded-lg border border-slate-200 p-4 min-h-[120px] flex items-center justify-center">
          <div v-if="mermaidSvg" class="mermaid-svg-container w-full overflow-x-auto flex justify-center" v-html="mermaidSvg"></div>
          <div v-else-if="mermaidError" class="w-full p-3 bg-amber-50 border border-amber-200 rounded-lg text-amber-800 text-xs space-y-1">
            <div class="font-semibold flex items-center gap-1.5">
              <AlertTriangle class="w-4 h-4 text-amber-600 shrink-0" />
              <span>流程图图形渲染失败，以下为原始定义：</span>
            </div>
            <pre class="bg-white p-2.5 rounded border border-amber-200 font-mono text-[11px] overflow-x-auto text-slate-800">{{ mermaidCode }}</pre>
          </div>
          <div v-else class="text-xs text-slate-400 py-6 flex items-center gap-2">
            <Loader2 class="w-4 h-4 animate-spin text-emerald-600" />
            <span>正在加载流程图...</span>
          </div>
        </div>

        <div v-show="activeTab === 'source'" class="relative">
          <pre class="bg-slate-900 text-emerald-400 p-3.5 rounded-lg text-xs font-mono overflow-x-auto max-h-64 leading-relaxed selection:bg-emerald-900 selection:text-white">{{ mermaidCode }}</pre>
          <button
            type="button"
            @click="handleCopy(mermaidCode)"
            class="absolute top-2.5 right-2.5 bg-slate-800/80 hover:bg-slate-700 text-slate-300 hover:text-white text-[11px] px-2 py-1 rounded flex items-center gap-1 transition-colors backdrop-blur-sm cursor-pointer"
          >
            <Check v-if="copied" class="w-3.5 h-3.5 text-emerald-400" />
            <Copy v-else class="w-3.5 h-3.5" />
            <span>{{ copied ? '已复制' : '复制语法' }}</span>
          </button>
        </div>
      </template>

      <!-- 表格：结构化 HTML 视图 -->
      <div
        v-else-if="mediaKind === 'table' && chunk.table_html && activeTab === 'render'"
        class="rendered-table-container bg-white border border-slate-200 rounded-lg p-2.5 overflow-x-auto max-h-72"
        v-html="renderedTableHtml"
      ></div>

      <!-- 代码块：语法高亮源码 -->
      <pre
        v-else-if="mediaKind === 'code'"
        class="hljs bg-slate-900 text-slate-100 p-3.5 rounded-lg text-xs font-mono overflow-x-auto max-h-64 leading-relaxed selection:bg-sky-900 selection:text-white"
      ><code v-html="highlightedCodeHtml"></code></pre>

      <!-- 公共受控切图/配图预览框 -->
      <div
        v-if="showAssetPreview && chunk.asset_url"
        class="relative group bg-white border border-slate-200 rounded-lg p-3 flex justify-center overflow-hidden"
      >
        <img
          v-if="assetBlobUrl"
          :src="assetBlobUrl"
          :alt="assetAltText"
          class="max-h-72 object-contain rounded cursor-zoom-in transition-transform duration-150 group-hover:scale-[1.01]"
          @click="$emit('openLightbox', assetBlobUrl)"
          loading="lazy"
        />
        <div v-else-if="assetError" class="flex flex-col items-center gap-1.5 py-5 text-xs text-amber-700">
          <span>{{ mediaKind === 'image' ? '配图' : '切图' }}加载失败：{{ assetError }}</span>
          <button
            type="button"
            @click="$emit('retryAsset', chunk.asset_url)"
            class="px-2.5 py-0.5 rounded bg-amber-100 hover:bg-amber-200 text-[11px] cursor-pointer"
          >重试</button>
        </div>
        <span v-else class="text-xs text-slate-400 py-6">正在加载{{ mediaKind === 'image' ? '配图' : '切图' }}...</span>
        <div class="absolute bottom-3 right-3 opacity-0 group-hover:opacity-100 transition-opacity bg-slate-900/80 text-white text-[11px] px-2.5 py-1 rounded flex items-center gap-1 pointer-events-none">
          <ZoomIn class="w-3 h-3" />
          <span>{{ mediaKind === 'image' ? '点击全屏放大' : '点击放大' }}</span>
        </div>
      </div>
    </div>

    <!-- 分区二：切片内容 (安全 Markdown 渲染) -->
    <div class="space-y-1.5 pt-1">
      <div class="flex items-center text-[11px] font-semibold text-slate-500">
        <span class="flex items-center gap-1.5">
          <Box class="w-3.5 h-3.5 text-blue-600" />
          切片内容
        </span>
      </div>
      <div
        class="text-xs text-slate-800 leading-relaxed bg-slate-50/70 p-3.5 rounded-lg border border-slate-200/90 max-h-60 overflow-y-auto select-text markdown-body"
        v-html="renderedContentHtml"
      ></div>
    </div>

    <!-- 关联原图链接 -->
    <div v-if="chunk.asset_url && mediaKind !== 'image'" class="flex items-center justify-end text-xs pt-1">
      <button
        type="button"
        @click="$emit('openAssetNewTab', assetBlobUrl || chunk.asset_url)"
        class="text-blue-600 hover:text-blue-700 font-medium flex items-center gap-1 transition-colors text-[11px] cursor-pointer"
      >
        <span>查看原图</span>
        <ExternalLink class="w-3 h-3" />
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import { useClipboard } from '@vueuse/core';
import { toast } from 'vue-sonner';
import {
  AlertTriangle, Box, Check, Code2, Copy, ExternalLink,
  GitBranch, Image as ImageIcon, Loader2, Table2, ZoomIn,
} from 'lucide-vue-next';
import {
  getCleanMermaid, getCodeDetails, isCodeChunk,
  isFlowchartChunk, isImageChunk, isTableChunk,
} from '@/utils/chunkFormatting';
import { getErrorMessage } from '@/utils/errors';
import { highlightCodeBlock, renderSafeMarkdown, renderTableCellsMarkdown } from '@/utils/markdown';
import type { ChunkItem } from '@/types';

type MediaKind = 'flowchart' | 'table' | 'code' | 'image';
type ViewTab = 'render' | 'source' | 'asset';

const MEDIA_META: Record<MediaKind, { label: string; badgeClass: string; dotClass: string; panelClass: string; titleClass: string; activeTabClass: string }> = {
  flowchart: { label: '流程图', badgeClass: 'bg-emerald-50 text-emerald-700 border-emerald-200', dotClass: 'bg-emerald-500', panelClass: 'border-emerald-200/80 bg-emerald-50/20', titleClass: 'text-emerald-800', activeTabClass: 'bg-emerald-600 text-white font-medium' },
  table: { label: '表格', badgeClass: 'bg-amber-50 text-amber-700 border-amber-200', dotClass: 'bg-amber-500', panelClass: 'border-amber-200/80 bg-amber-50/20', titleClass: 'text-amber-900', activeTabClass: 'bg-amber-600 text-white font-medium' },
  code: { label: '代码块', badgeClass: 'bg-sky-50 text-sky-700 border-sky-200', dotClass: 'bg-sky-500', panelClass: 'border-sky-200/80 bg-sky-50/20', titleClass: 'text-sky-900', activeTabClass: '' },
  image: { label: '配图', badgeClass: 'bg-purple-50 text-purple-700 border-purple-200', dotClass: 'bg-purple-500', panelClass: 'border-purple-200/80 bg-purple-50/20', titleClass: 'text-purple-900', activeTabClass: '' },
};

const props = defineProps<{
  chunk: ChunkItem;
  activeTab: ViewTab;
  mermaidSvg?: string;
  mermaidError?: string;
  assetBlobUrl?: string;
  assetError?: string;
}>();

defineEmits<{
  (e: 'changeTab', tab: ViewTab): void;
  (e: 'openLightbox', url: string): void;
  (e: 'retryAsset', assetUrl: string): void;
  (e: 'openAssetNewTab', url: string): void;
}>();

const mediaKind = computed<MediaKind | null>(() => {
  if (isFlowchartChunk(props.chunk)) return 'flowchart';
  if (isTableChunk(props.chunk)) return 'table';
  if (isCodeChunk(props.chunk)) return 'code';
  if (isImageChunk(props.chunk)) return 'image';
  return null;
});

const mediaMeta = computed(() => (mediaKind.value ? MEDIA_META[mediaKind.value] : null));

const viewTabs = computed<Array<{ key: ViewTab; label: string }>>(() => {
  if (mediaKind.value === 'flowchart') {
    const tabs: Array<{ key: ViewTab; label: string }> = [
      { key: 'render', label: '图形预览' },
      { key: 'source', label: 'Mermaid 语法' },
    ];
    if (props.chunk.asset_url) tabs.push({ key: 'asset', label: '原图' });
    return tabs;
  }
  if (mediaKind.value === 'table' && props.chunk.table_html && props.chunk.asset_url) {
    return [
      { key: 'render', label: '表格视图' },
      { key: 'asset', label: '原文截图' },
    ];
  }
  return [];
});

const showAssetPreview = computed(() => {
  if (!props.chunk.asset_url) return false;
  if (mediaKind.value === 'image') return true;
  if (mediaKind.value === 'flowchart') return props.activeTab === 'asset';
  if (mediaKind.value === 'table') return !props.chunk.table_html || props.activeTab === 'asset';
  return false;
});

const assetAltText = computed(() => {
  if (mediaKind.value === 'flowchart') return '流程图原文档截取';
  if (mediaKind.value === 'table') return '表格原文档截取';
  return props.chunk.chunk_label || '文档配图';
});

const mermaidCode = computed(() => (mediaKind.value === 'flowchart' ? getCleanMermaid(props.chunk.table_html) : ''));
const codeDetails = computed(() => (mediaKind.value === 'code' ? getCodeDetails(props.chunk) : { code: '', lang: 'code' }));
const highlightedCodeHtml = computed(() => (mediaKind.value === 'code' ? highlightCodeBlock(codeDetails.value.code, codeDetails.value.lang) : ''));
const renderedTableHtml = computed(() => (mediaKind.value === 'table' && props.chunk.table_html ? renderTableCellsMarkdown(props.chunk.table_html) : ''));
const renderedContentHtml = computed(() => renderSafeMarkdown(props.chunk.content));

const { copy, copied, isSupported } = useClipboard({ legacy: true, copiedDuring: 2000 });

async function handleCopy(text: string): Promise<void> {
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
}
</script>

<style scoped>
.rendered-table-container :deep(table) { width: 100% !important; border-collapse: collapse !important; font-size: 0.8125rem !important; line-height: 1.5 !important; background-color: #ffffff !important; }
.rendered-table-container :deep(th) { background-color: #f8fafc !important; color: #334155 !important; font-weight: 600 !important; text-align: left !important; padding: 0.5rem 0.75rem !important; border: 1px solid #e2e8f0 !important; white-space: nowrap !important; }
.rendered-table-container :deep(td) { padding: 0.5rem 0.75rem !important; border: 1px solid #f1f5f9 !important; color: #1e293b !important; }
.rendered-table-container :deep(tr:nth-child(even) td) { background-color: #fafbfc !important; }
.rendered-table-container :deep(tr:hover td) { background-color: #f1f5f9 !important; }
.mermaid-svg-container :deep(svg) { max-width: 100% !important; height: auto !important; display: block !important; margin: 0 auto !important; }
</style>
