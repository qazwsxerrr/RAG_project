<template>
  <BaseDialog
    :open="visible"
    @close="handleCancel"
    contentClass="max-w-4xl p-6 text-slate-800"
    ariaLabel="图表与代码内容审核"
  >
    <template #header>
      <div class="flex items-center justify-between pb-4 border-b border-slate-100 shrink-0">
        <div class="flex items-center space-x-3">
          <div class="w-8 h-8 rounded-xl bg-amber-50 border border-amber-200 flex items-center justify-center text-amber-600 shrink-0">
            <FileText class="w-4 h-4" />
          </div>
          <div>
            <h3 class="text-base font-bold text-slate-900 flex items-center gap-2">
              {{ headerTitle }}
              <span class="text-xs font-normal text-slate-500">
                （共 {{ items.length }} 项待审核{{ items.length > 0 ? `，当前第 ${currentIndex + 1} 项` : '' }}）
              </span>
            </h3>
            <p class="text-xs text-amber-700 mt-0.5">
              核对图表或代码的内容描述，可直接修改说明或填写备注，确认后继续入库。
            </p>
          </div>
        </div>
        <button
          type="button"
          @click="handleCancel"
          aria-label="关闭审核弹窗"
          class="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 hover:bg-slate-100 transition-colors cursor-pointer shrink-0"
        >
          <X class="w-4 h-4" />
        </button>
      </div>
    </template>

    <!-- 审核内容主体 -->
    <div v-if="currentItem" class="overflow-y-auto py-4 space-y-4 flex-1 pr-1">
      <div class="flex items-center justify-between text-xs text-slate-500 font-mono bg-slate-50 px-3.5 py-2 rounded-xl border border-slate-200">
        <span>项 ID: {{ currentItem.item_id }}</span>
        <span>
          位置: 第 {{ currentItem.display_page || currentItem.page_idx + 1 }} 页 ·
          {{ currentItem.location_info || currentItem.title || '图元资产' }}
          {{ currentItem.line_number ? `(行号: ${currentItem.line_number})` : '' }}
        </span>
      </div>

      <!-- 原始图元/表格/代码/流程图渲染预览 -->
      <div class="space-y-1.5">
        <label class="text-xs font-medium text-slate-700 flex items-center gap-1.5">
          <Table2 v-if="currentItem.type === 'table'" class="w-3.5 h-3.5 text-blue-600" />
          <Code2 v-else-if="currentItem.type === 'code'" class="w-3.5 h-3.5 text-blue-600" />
          <GitBranch v-else-if="currentItem.type === 'flowchart'" class="w-3.5 h-3.5 text-blue-600" />
          <ImageIcon v-else class="w-3.5 h-3.5 text-blue-600" />
          <span>{{ previewLabel }}</span>
        </label>

        <!-- 表格 HTML 安全预览 -->
        <div
          v-if="isTableHtmlPreview"
          class="border border-slate-200 rounded-xl overflow-x-auto p-4 bg-slate-50/50 max-h-64 text-xs text-slate-800 markdown-body"
          v-html="safeTableHtml"
        ></div>

        <!-- 代码块语法高亮预览 -->
        <div
          v-else-if="currentItem.type === 'code'"
          class="border border-slate-700 rounded-xl overflow-hidden bg-slate-900 text-xs shadow-inner"
        >
          <div class="flex items-center justify-between px-3.5 py-1.5 bg-slate-800 border-b border-slate-700 text-[11px] font-mono text-slate-400">
            <span class="flex items-center gap-1.5">
              <span class="w-2 h-2 rounded-full bg-emerald-400"></span>
              <span>语言: {{ currentItem.language || 'text' }}</span>
            </span>
          </div>
          <pre class="hljs p-3.5 overflow-x-auto max-h-56 font-mono leading-relaxed whitespace-pre"><code v-html="highlightedCode"></code></pre>
        </div>

        <!-- Mermaid 文本流程图安全图形预览（渲染失败自动回退源码显示） -->
        <div
          v-else-if="isTextFlowchartPreview"
          class="border border-slate-200 rounded-xl overflow-hidden bg-slate-50 text-xs"
        >
          <div class="flex items-center justify-between px-3.5 py-1.5 bg-slate-100 border-b border-slate-200 text-[11px] text-slate-500 font-sans">
            <span class="font-medium text-slate-700">Mermaid 流程图预览</span>
            <span v-if="mermaidError" class="text-amber-700">图形渲染失败，已回退源码</span>
          </div>
          <div v-if="mermaidRendering" class="p-6 flex items-center justify-center gap-2 text-xs text-slate-500">
            <Loader2 class="w-4 h-4 animate-spin text-blue-600" />
            <span>正在安全渲染流程图...</span>
          </div>
          <div
            v-else-if="mermaidSvg && !mermaidError"
            class="p-4 overflow-auto max-h-64 bg-white flex justify-center"
            v-html="mermaidSvg"
          ></div>
          <pre
            v-else
            class="p-3.5 overflow-x-auto max-h-56 font-mono text-slate-700 leading-relaxed whitespace-pre text-[11px]"
          >{{ currentItem.raw_content }}</pre>
        </div>

        <!-- 图片或切图预览 -->
        <div
          v-else-if="currentItem.asset_url"
          class="border border-slate-200 rounded-xl overflow-hidden bg-slate-50 flex flex-col items-center justify-center p-2 min-h-48"
        >
          <img
            v-if="currentBlobUrl && !imageLoadError"
            :src="currentBlobUrl"
            :alt="currentItem.title || '审核资产截图'"
            class="max-h-56 object-contain rounded shadow-sm"
            @error="imageLoadError = true"
            @load="imageLoadError = false"
          />
          <div v-else-if="!imageLoadError" class="text-xs text-slate-400 py-8">正在安全加载切图...</div>
          <div v-if="imageLoadError" class="text-xs text-amber-700 flex flex-col items-center gap-2 py-6 text-center">
            <div class="flex items-center gap-1.5">
              <AlertCircle class="w-4 h-4 shrink-0" />
              <span>{{ imageErrorMsg || '图片加载失败，请检查服务连接' }}</span>
            </div>
            <button
              type="button"
              @click="retryCurrentAsset"
              class="px-3 py-1 rounded-lg bg-amber-100 hover:bg-amber-200 text-amber-800 text-[11px] font-medium cursor-pointer"
            >
              重试加载
            </button>
          </div>
        </div>

        <div v-else class="text-xs text-slate-400 italic p-3 bg-slate-50 rounded-lg">
          暂无原生图元或 HTML 结构，依据提取文本进行复核。
        </div>
      </div>

      <!-- 语义描述编辑 -->
      <div class="space-y-1.5">
        <div class="flex items-center justify-between">
          <label class="text-xs font-medium text-slate-700 flex items-center gap-1.5">
            <Pencil class="w-3.5 h-3.5 text-emerald-600" />
            <span>内容描述（可修改）：</span>
          </label>
          <span class="text-[11px] text-slate-500">
            已编辑 {{ editableDescriptions[currentItem.item_id]?.length || 0 }} 字
          </span>
        </div>
        <textarea
          v-model="editableDescriptions[currentItem.item_id]"
          rows="5"
          class="w-full text-xs font-mono p-3 rounded-xl border border-slate-200 bg-white text-slate-800 placeholder-slate-400 focus:border-blue-500 focus:ring-1 focus:ring-blue-500/20 outline-none transition-all resize-y shadow-sm"
          :placeholder="descriptionPlaceholder"
        ></textarea>
      </div>

      <!-- 备注信息输入 -->
      <div class="space-y-1.5">
        <label class="text-xs font-medium text-slate-600">审核备注 (可选)：</label>
        <input
          v-model="remarks[currentItem.item_id]"
          type="text"
          placeholder="填写人工核对意见，如：核对无误、修改了第二行数值等"
          class="w-full text-xs p-2.5 rounded-xl border border-slate-200 bg-white text-slate-800 placeholder-slate-400 focus:border-blue-500 outline-none shadow-sm"
        />
      </div>
    </div>

    <!-- 待审核项为空时的防空白占位提示 -->
    <div v-else class="flex flex-col items-center justify-center py-16 text-slate-400 space-y-3 flex-1">
      <FileSearch class="w-12 h-12 text-slate-300 animate-pulse" />
      <div class="text-center">
        <p class="text-sm font-medium text-slate-600">正在同步审核数据或无待核对项</p>
        <p class="text-xs text-slate-400 mt-1">若长时间无响应，可点击右上角“刷新状态”获取最新内容</p>
      </div>
    </div>

    <template #footer>
      <div class="pt-4 border-t border-slate-100 flex items-center justify-between shrink-0">
        <div class="flex items-center space-x-2">
          <button
            v-if="currentIndex > 0"
            type="button"
            @click="currentIndex--"
            class="px-3 py-1.5 bg-slate-100 hover:bg-slate-200 text-slate-700 text-xs rounded-lg transition-colors cursor-pointer"
          >
            上一项
          </button>
          <button
            v-if="currentIndex < items.length - 1"
            type="button"
            @click="currentIndex++"
            class="px-3 py-1.5 bg-slate-100 hover:bg-slate-200 text-slate-700 text-xs rounded-lg transition-colors cursor-pointer"
          >
            下一项
          </button>
        </div>

        <div class="flex items-center space-x-3">
          <button
            type="button"
            @click="handleCancel"
            class="px-4 py-2 bg-slate-100 hover:bg-slate-200 text-slate-700 text-xs font-medium rounded-xl transition-all cursor-pointer"
          >
            稍后审核
          </button>
          <button
            type="button"
            @click="handleConfirm"
            :disabled="!currentItem || submitting"
            class="px-5 py-2 bg-blue-600 hover:bg-blue-700 text-white text-xs font-semibold rounded-xl shadow-sm shadow-blue-500/20 transition-all flex items-center gap-1.5 disabled:opacity-50 cursor-pointer"
          >
            <Loader2 v-if="submitting" class="w-3.5 h-3.5 animate-spin" />
            <span>确认并继续</span>
          </button>
        </div>
      </div>
    </template>
  </BaseDialog>
</template>

<script setup lang="ts">
import { ref, watch, computed, onUnmounted } from 'vue';
import {
  AlertCircle,
  Code2,
  FileSearch,
  FileText,
  GitBranch,
  Image as ImageIcon,
  Loader2,
  Pencil,
  Table2,
  X,
} from 'lucide-vue-next';
import BaseDialog from '@/components/ui/BaseDialog.vue';
import { useMermaidRenderer } from '@/composables/useMermaidRenderer';
import type { ReviewItem } from '@/types';
import { getErrorMessage } from '@/utils/errors';
import { highlightCodeBlock, renderTableCellsMarkdown } from '@/utils/markdown';
import { createSecureBlobCache } from '@/utils/secureMedia';

export interface ReviewConfirmPayloadItem {
  item_id: string;
  user_description: string;
  remark?: string;
  approved?: boolean;
}

const props = withDefaults(
  defineProps<{
    visible: boolean;
    docId: string;
    items: ReviewItem[];
    initialIndex?: number;
    submitting?: boolean;
  }>(),
  {
    initialIndex: 0,
    submitting: false,
  }
);

const emit = defineEmits<{
  (e: 'confirm', payload: ReviewConfirmPayloadItem[]): void;
  (e: 'close'): void;
}>();

const { renderMermaid } = useMermaidRenderer();
const currentIndex = ref(0);
const editableDescriptions = ref<Record<string, string>>({});
const remarks = ref<Record<string, string>>({});
const imageLoadError = ref(false);
const imageErrorMsg = ref('');
const mermaidSvg = ref('');
const mermaidError = ref('');
const mermaidRendering = ref(false);
let loadSeq = 0;
let mermaidSeq = 0;
const blobCache = createSecureBlobCache();

const currentItem = computed<ReviewItem | null>(() => props.items[currentIndex.value] || null);
const currentBlobUrl = computed(() => blobCache.getUrl(currentItem.value?.asset_url));

const headerTitle = computed(() => {
  switch (currentItem.value?.type) {
    case 'image':
      return '配图说明审核';
    case 'table':
      return '表格说明审核';
    case 'flowchart':
      return '流程图说明审核';
    case 'code':
      return '代码块说明审核';
    default:
      return '图表与代码内容审核';
  }
});

const previewLabel = computed(() => {
  const item = currentItem.value;
  if (!item) return '图元预览：';
  if (item.type === 'image') return '原始配图预览：';
  if (item.type === 'table') return '原始表格/切图预览：';
  if (item.type === 'flowchart') return '原始流程图/架构图预览：';
  if (item.type === 'code') return `原始代码块 (${item.language || 'code'}) 预览：`;
  return '图元预览：';
});

const descriptionPlaceholder = computed(() => {
  switch (currentItem.value?.type) {
    case 'code':
      return '在此编辑校正代码块的功能与核心逻辑语义描述...';
    case 'flowchart':
      return '在此编辑校正流程图/架构图的流转与节点语义描述...';
    case 'table':
      return '在此编辑校正表格的标准纯文本语义序列化描述...';
    default:
      return '在此编辑校正配图语义描述...';
  }
});

const isTableHtmlPreview = computed(() => {
  const item = currentItem.value;
  return Boolean(item && item.type === 'table' && (item.html_table || item.raw_content?.includes('<table')));
});

const safeTableHtml = computed(() => {
  const item = currentItem.value;
  if (!item) return '';
  return renderTableCellsMarkdown(item.html_table || item.raw_content);
});

const highlightedCode = computed(() => {
  const item = currentItem.value;
  if (!item || item.type !== 'code') return '';
  return highlightCodeBlock(item.raw_content || '', item.language);
});

const isTextFlowchartPreview = computed(() => {
  const item = currentItem.value;
  return Boolean(item && item.type === 'flowchart' && item.raw_content && !item.asset_url);
});

const renderCurrentFlowchart = async () => {
  const mySeq = ++mermaidSeq;
  mermaidSvg.value = '';
  mermaidError.value = '';
  mermaidRendering.value = false;

  const item = currentItem.value;
  if (!props.visible || !item || item.type !== 'flowchart' || !item.raw_content || item.asset_url) {
    return;
  }

  mermaidRendering.value = true;
  try {
    const svg = await renderMermaid(item.raw_content, `review_${item.item_id}`);
    if (mySeq !== mermaidSeq) return;
    if (svg) {
      mermaidSvg.value = svg;
    } else {
      mermaidError.value = '渲染结果为空';
    }
  } catch (err: unknown) {
    if (mySeq !== mermaidSeq) return;
    mermaidError.value = getErrorMessage(err, '流程图渲染失败');
  } finally {
    if (mySeq === mermaidSeq) {
      mermaidRendering.value = false;
    }
  }
};

const loadCurrentAsset = async (forceRetry = false) => {
  const mySeq = ++loadSeq;
  imageLoadError.value = false;
  imageErrorMsg.value = '';
  const targetUrl = currentItem.value?.asset_url;
  if (!props.visible || !targetUrl) return;
  try {
    const objUrl = forceRetry
      ? await blobCache.retry(targetUrl)
      : await blobCache.ensureLoaded(targetUrl);
    if (mySeq !== loadSeq) return;
    if (!objUrl) {
      imageLoadError.value = true;
      imageErrorMsg.value = '图片加载已中止，请点击重试';
    }
  } catch (err: unknown) {
    if (mySeq !== loadSeq) return;
    imageLoadError.value = true;
    imageErrorMsg.value = getErrorMessage(err, '图片加载失败，请检查服务连接');
  }
};

const retryCurrentAsset = () => {
  void loadCurrentAsset(true);
};

const syncCurrentItemPreview = () => {
  void loadCurrentAsset();
  void renderCurrentFlowchart();
};

watch(
  () => props.visible,
  (isOpen) => {
    if (isOpen) {
      currentIndex.value = Math.min(props.initialIndex || 0, Math.max(props.items.length - 1, 0));
    } else {
      loadSeq++;
      mermaidSeq++;
      mermaidSvg.value = '';
      mermaidError.value = '';
      mermaidRendering.value = false;
      blobCache.revokeAll();
    }
  }
);

watch(
  () => props.items,
  (newItems) => {
    if (newItems && newItems.length > 0) {
      newItems.forEach((item) => {
        if (!editableDescriptions.value[item.item_id]) {
          editableDescriptions.value[item.item_id] = item.user_description || item.vlm_description || '';
        }
        if (!remarks.value[item.item_id]) {
          remarks.value[item.item_id] = item.remark || '';
        }
      });
      if (currentIndex.value >= newItems.length) {
        currentIndex.value = Math.min(props.initialIndex || 0, newItems.length - 1);
      }
    } else {
      currentIndex.value = 0;
    }
  },
  { immediate: true, deep: true }
);

watch(
  [
    () => props.visible,
    () => currentItem.value?.item_id,
    () => currentItem.value?.asset_url,
    () => currentItem.value?.raw_content,
  ],
  ([isOpen, itemId]) => {
    if (isOpen && itemId) {
      syncCurrentItemPreview();
    }
  },
  { immediate: true }
);

onUnmounted(() => {
  loadSeq++;
  mermaidSeq++;
  blobCache.revokeAll();
});

const handleCancel = () => {
  emit('close');
};

const handleConfirm = () => {
  if (props.submitting) return;
  const payload: ReviewConfirmPayloadItem[] = props.items.map((item) => ({
    item_id: item.item_id,
    user_description: editableDescriptions.value[item.item_id] || item.vlm_description || '',
    remark: remarks.value[item.item_id] || '确认无误',
    approved: true,
  }));
  emit('confirm', payload);
};
</script>
