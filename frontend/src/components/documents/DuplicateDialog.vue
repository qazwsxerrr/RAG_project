<template>
  <BaseDialog
    :open="visible"
    :preventOutsideClose="true"
    :preventEscapeClose="true"
    contentClass="max-w-lg border-amber-300 p-6 text-slate-800"
    ariaLabel="检测到相似文档"
    @openAutoFocus="handleOpenAutoFocus"
  >
    <template #header>
      <div
        ref="headerRef"
        tabindex="-1"
        class="flex items-center space-x-3 pb-3.5 border-b border-slate-100 focus:outline-none"
      >
        <div class="w-9 h-9 rounded-xl bg-amber-50 border border-amber-200 flex items-center justify-center text-amber-600 shrink-0">
          <AlertTriangle class="w-5 h-5" />
        </div>
        <div>
          <h3 class="text-base font-bold text-slate-900">检测到相似文档</h3>
          <p class="text-xs text-amber-700 mt-0.5">知识库中已存在标题或内容相似的文档</p>
        </div>
      </div>
    </template>

    <div class="py-4 space-y-3 text-xs text-slate-600">
      <div
        v-if="errorMessage"
        role="alert"
        class="p-3 rounded-xl bg-rose-50 border border-rose-200 text-rose-800 flex items-start gap-2"
      >
        <AlertCircle class="w-4 h-4 text-rose-600 shrink-0 mt-0.5" />
        <span class="flex-1 leading-relaxed">{{ errorMessage }}</span>
      </div>

      <p class="bg-slate-50 p-3.5 rounded-xl border border-slate-200 leading-relaxed font-mono">
        当前待入库文档：<span class="text-blue-700 font-semibold">{{ fileName }}</span><br />
        <span v-if="matchedDocId" class="text-slate-500">匹配到的已有文档 ID: {{ matchedDocId }}</span>
      </p>
      <p class="text-slate-500">
        请明确选择处理方式（需点击下方操作按钮确认）：
      </p>
    </div>

    <div class="space-y-2.5 pt-1">
      <button
        type="button"
        @click="handleAction('overwrite')"
        :disabled="loading"
        class="w-full flex items-center justify-between p-3.5 rounded-xl border border-blue-200 bg-blue-50/70 hover:bg-blue-50 text-left transition-all group disabled:opacity-50 cursor-pointer"
      >
        <div>
          <div class="text-xs font-semibold text-blue-900 flex items-center gap-1.5">
            <span>覆盖更新原文档（推荐）</span>
          </div>
          <div class="text-[11px] text-blue-700/80 mt-0.5">归档原文档版本，使用当前文件更新知识库内容</div>
        </div>
        <Loader2 v-if="loading && activeAction === 'overwrite'" class="w-4 h-4 text-blue-600 animate-spin shrink-0" />
        <ArrowRight v-else class="w-4 h-4 text-blue-600 group-hover:translate-x-1 transition-transform shrink-0" />
      </button>

      <button
        type="button"
        @click="handleAction('create_new')"
        :disabled="loading"
        class="w-full flex items-center justify-between p-3.5 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 text-left transition-all group disabled:opacity-50 shadow-sm cursor-pointer"
      >
        <div>
          <div class="text-xs font-semibold text-slate-800">作为新文档独立入库</div>
          <div class="text-[11px] text-slate-500 mt-0.5">保留原文档，将当前文件作为新文档入库</div>
        </div>
        <Loader2 v-if="loading && activeAction === 'create_new'" class="w-4 h-4 text-slate-500 animate-spin shrink-0" />
        <ArrowRight v-else class="w-4 h-4 text-slate-500 group-hover:translate-x-1 transition-transform shrink-0" />
      </button>

      <button
        type="button"
        @click="handleAction('cancel')"
        :disabled="loading"
        class="w-full py-2.5 text-center text-xs text-rose-600 hover:text-rose-700 hover:bg-rose-50 rounded-xl transition-all font-medium disabled:opacity-50 cursor-pointer inline-flex items-center justify-center gap-1.5"
      >
        <Loader2 v-if="loading && activeAction === 'cancel'" class="w-3.5 h-3.5 animate-spin" />
        <span>取消并放弃本次入库</span>
      </button>
    </div>
  </BaseDialog>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue';
import { toast } from 'vue-sonner';
import { AlertCircle, AlertTriangle, ArrowRight, Loader2 } from 'lucide-vue-next';
import BaseDialog from '@/components/ui/BaseDialog.vue';
import { documentsApi } from '@/api/documents';
import { getErrorMessage } from '@/utils/errors';

type DuplicateAction = 'overwrite' | 'create_new' | 'cancel';

const props = defineProps<{
  visible: boolean;
  docId: string;
  fileName: string;
  matchedDocId?: string;
}>();

const emit = defineEmits<{
  (e: 'resolved', action: DuplicateAction): void;
}>();

const headerRef = ref<HTMLElement | null>(null);
const loading = ref(false);
const activeAction = ref<DuplicateAction | null>(null);
const errorMessage = ref('');

const handleOpenAutoFocus = (event: Event) => {
  event.preventDefault();
  headerRef.value?.focus();
};

watch(
  () => props.visible,
  (isOpen) => {
    if (isOpen) {
      errorMessage.value = '';
      activeAction.value = null;
    }
  }
);

const handleAction = async (action: DuplicateAction) => {
  if (loading.value) return;
  loading.value = true;
  activeAction.value = action;
  errorMessage.value = '';
  try {
    await documentsApi.resolveDuplicate(props.docId, action, props.matchedDocId);
    emit('resolved', action);
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '处理相似文档失败，请稍后重试');
    errorMessage.value = msg;
    toast.error(`处理失败: ${msg}`);
  } finally {
    loading.value = false;
    activeAction.value = null;
  }
};
</script>
