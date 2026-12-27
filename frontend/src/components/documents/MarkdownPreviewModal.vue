<template>
  <BaseDialog
    :open="visible"
    contentClass="max-w-4xl h-[86vh]"
    ariaLabel="Markdown 文档预览"
    @close="$emit('close')"
  >
    <div class="px-5 py-3.5 border-b border-slate-200 bg-slate-50/80 flex items-center justify-between gap-3 shrink-0">
      <h3 class="text-sm font-bold text-slate-900 truncate" :title="fileName">{{ fileName }}</h3>
      <div class="flex items-center gap-2 shrink-0">
        <button
          type="button"
          @click="openDocumentPreviewWithTicket(docId)"
          class="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 text-xs font-medium cursor-pointer"
          title="在新标签页打开原始文本"
        >
          <span>新标签打开</span>
          <ExternalLink class="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          @click="$emit('close')"
          aria-label="关闭预览"
          title="关闭预览 (Esc)"
          class="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 hover:bg-slate-200/60 cursor-pointer"
        >
          <X class="w-4 h-4" />
        </button>
      </div>
    </div>

    <div class="flex-1 overflow-y-auto px-6 sm:px-8 py-6 bg-white">
      <div v-if="loading" class="h-full flex items-center justify-center text-xs text-slate-500 gap-2">
        <Loader2 class="w-4 h-4 text-blue-500 animate-spin" />
        <span>正在加载文档...</span>
      </div>

      <div
        v-else-if="errorMsg"
        role="alert"
        class="p-4 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 space-y-2"
      >
        <div class="font-semibold">文档预览加载失败：{{ errorMsg }}</div>
        <button
          type="button"
          @click="loadMarkdown"
          class="px-3 py-1 rounded-lg bg-white border border-rose-200 text-rose-700 hover:bg-rose-50 font-medium cursor-pointer"
        >
          重试
        </button>
      </div>

      <article v-else class="markdown-body select-text" v-html="renderedHtml"></article>
    </div>
  </BaseDialog>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';
import { ExternalLink, Loader2, X } from 'lucide-vue-next';
import BaseDialog from '@/components/ui/BaseDialog.vue';
import { documentsApi } from '@/api/documents';
import { getErrorMessage } from '@/utils/errors';
import { renderSafeMarkdown } from '@/utils/markdown';
import { openDocumentPreviewWithTicket } from '@/utils/secureMedia';

const props = defineProps<{
  visible: boolean;
  docId: string;
  fileName: string;
}>();

defineEmits<{
  (e: 'close'): void;
}>();

const loading = ref(false);
const errorMsg = ref('');
const rawMarkdown = ref('');
let loadSeq = 0;
let activeController: AbortController | null = null;

const renderedHtml = computed(() => renderSafeMarkdown(rawMarkdown.value));

const isAbortError = (err: unknown): boolean =>
  typeof err === 'object' &&
  err !== null &&
  'name' in err &&
  (err as { name?: unknown }).name === 'AbortError';

const abortActiveRequest = () => {
  if (activeController) {
    activeController.abort();
    activeController = null;
  }
};

const loadMarkdown = async () => {
  if (!props.docId) return;
  abortActiveRequest();
  const controller = new AbortController();
  activeController = controller;
  const seq = ++loadSeq;
  loading.value = true;
  errorMsg.value = '';
  rawMarkdown.value = '';

  try {
    const ticketResp = await documentsApi.createStreamTicket(props.docId, 'preview');
    if (controller.signal.aborted || seq !== loadSeq) return;
    const url = `/api/v1/documents/${encodeURIComponent(props.docId)}/preview?ticket=${encodeURIComponent(ticketResp.ticket)}`;
    const resp = await fetch(url, { credentials: 'include', signal: controller.signal });
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const body: unknown = await resp.json();
        if (
          typeof body === 'object' &&
          body !== null &&
          'detail' in body &&
          (body as { detail?: unknown }).detail
        ) {
          detail = String((body as { detail: unknown }).detail);
        }
      } catch {
        // ignore non-JSON body
      }
      throw new Error(detail);
    }
    const text = await resp.text();
    if (!controller.signal.aborted && seq === loadSeq) {
      rawMarkdown.value = text;
    }
  } catch (err: unknown) {
    if (controller.signal.aborted || isAbortError(err) || seq !== loadSeq) return;
    errorMsg.value = getErrorMessage(err, '无法加载文档内容');
  } finally {
    if (activeController === controller) {
      activeController = null;
    }
    if (seq === loadSeq) {
      loading.value = false;
    }
  }
};

watch(
  () => [props.visible, props.docId] as const,
  ([vis, id]) => {
    if (vis && id) {
      void loadMarkdown();
    } else {
      ++loadSeq;
      abortActiveRequest();
      loading.value = false;
      rawMarkdown.value = '';
      errorMsg.value = '';
    }
  },
  { immediate: true }
);

onUnmounted(() => {
  ++loadSeq;
  abortActiveRequest();
});
</script>
