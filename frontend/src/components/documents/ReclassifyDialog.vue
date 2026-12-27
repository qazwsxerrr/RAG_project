<template>
  <BaseDialog
    :open="visible"
    title="调整文档密级"
    contentClass="max-w-md"
    :preventOutsideClose="saving"
    :preventEscapeClose="saving"
    @close="handleClose"
  >
    <form v-if="doc" class="flex flex-col overflow-hidden" @submit.prevent="submitReclassify">
      <div class="px-6 py-4 space-y-3 text-xs overflow-y-auto">
        <div class="p-3 rounded-xl bg-slate-50 border border-slate-100 space-y-1">
          <div class="font-semibold text-slate-800 truncate" :title="doc.file_name">
            {{ doc.file_name }}
          </div>
          <div class="text-slate-500 flex items-center flex-wrap gap-2">
            <span>所属库：{{ doc.kb_name || '-' }}</span>
            <span>当前密级：</span>
            <ClassificationBadge
              :level="doc.effective_classification_level ?? doc.classification_level"
            />
          </div>
        </div>

        <div class="space-y-1">
          <label for="reclassify-level" class="font-semibold text-slate-700 block">
            目标密级
          </label>
          <select
            id="reclassify-level"
            v-model.number="form.level"
            :disabled="saving"
            class="w-full p-2.5 rounded-xl border border-slate-200 bg-white text-slate-800 outline-none focus:border-blue-500 disabled:opacity-60"
          >
            <option :value="1">L1 全员公开</option>
            <option :value="2">L2 部门内部</option>
            <option :value="3">L3 管理层机密</option>
            <option :value="4">L4 核心绝密</option>
          </select>
          <p class="text-[11px] text-slate-400">
            提高密级后，低密级员工将立即无法查阅或预览该文档；降低密级需具备相应安全审批权限。
          </p>
        </div>

        <div class="space-y-1">
          <div class="flex items-center justify-between">
            <label for="reclassify-reason" class="font-semibold text-slate-700">
              变更原因（写入安全审计日志）
            </label>
            <span
              class="text-[11px] font-mono"
              :class="form.reason.trim().length > 200 ? 'text-rose-600' : 'text-slate-400'"
            >
              {{ form.reason.trim().length }}/200
            </span>
          </div>
          <input
            id="reclassify-reason"
            v-model="form.reason"
            type="text"
            :disabled="saving"
            placeholder="例如：架构评审涉及核心容量指标，升级为管理层机密"
            class="w-full p-2.5 rounded-xl border border-slate-200 bg-white text-slate-800 outline-none focus:border-blue-500 disabled:opacity-60"
          />
        </div>

        <div
          v-if="errorMsg"
          role="alert"
          class="p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-rose-700"
        >
          {{ errorMsg }}
        </div>
      </div>

      <div
        class="px-6 py-3.5 border-t border-slate-100 flex items-center justify-end gap-2 bg-slate-50/40 shrink-0"
      >
        <button
          type="button"
          :disabled="saving"
          @click="handleClose"
          class="px-4 py-2 rounded-xl border border-slate-200 bg-white text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50 cursor-pointer"
        >
          取消
        </button>
        <button
          type="submit"
          :disabled="saving"
          class="px-4 py-2 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white text-xs font-semibold disabled:opacity-50 cursor-pointer"
        >
          {{ saving ? '提交中...' : '确认调密' }}
        </button>
      </div>
    </form>
  </BaseDialog>
</template>

<script setup lang="ts">
import { reactive, ref, watch } from 'vue';
import { z } from 'zod';
import { toast } from 'vue-sonner';
import BaseDialog from '@/components/ui/BaseDialog.vue';
import ClassificationBadge from '@/components/common/ClassificationBadge.vue';
import { documentsApi } from '@/api/documents';
import { getErrorMessage } from '@/utils/errors';
import type { DocumentItem } from '@/types';

const props = defineProps<{
  visible: boolean;
  doc: DocumentItem | null;
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'success'): void;
}>();

const reclassifySchema = z.object({
  level: z.coerce
    .number()
    .int('目标密级必须为 1 至 4 的整数')
    .min(1, '目标密级不能低于 L1')
    .max(4, '目标密级不能高于 L4'),
  reason: z.string().trim().max(200, '变更原因最多 200 字').optional(),
});

const saving = ref(false);
const errorMsg = ref('');
const form = reactive({
  level: 2,
  reason: '',
});

watch(
  () => [props.visible, props.doc] as const,
  ([vis, target]) => {
    if (vis && target) {
      form.level = target.classification_level ?? 2;
      form.reason = '';
      errorMsg.value = '';
    }
  },
  { immediate: true }
);

const handleClose = () => {
  if (saving.value) return;
  emit('close');
};

const submitReclassify = async () => {
  if (!props.doc || saving.value) return;

  const parsed = reclassifySchema.safeParse({
    level: form.level,
    reason: form.reason,
  });
  if (!parsed.success) {
    errorMsg.value = parsed.error.issues[0]?.message || '请检查输入参数';
    return;
  }

  saving.value = true;
  errorMsg.value = '';
  try {
    const res = await documentsApi.updateDocumentClassification(
      props.doc.doc_id,
      parsed.data.level,
      parsed.data.reason || undefined
    );
    toast.success(
      res.message || `已将《${props.doc.file_name}》密级调整为 L${parsed.data.level}`
    );
    emit('success');
    emit('close');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '调整密级失败');
    errorMsg.value = msg;
    toast.error(msg);
  } finally {
    saving.value = false;
  }
};
</script>
