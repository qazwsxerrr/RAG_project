<template>
  <div class="space-y-5">
    <div v-if="canManageKb" class="bg-white border border-slate-200 rounded-2xl p-5 shadow-sm space-y-4">
      <div class="text-xs font-bold text-slate-800">创建知识库容器</div>
      <div class="grid grid-cols-1 md:grid-cols-6 gap-3 text-xs">
        <input v-model="kbForm.name" type="text" placeholder="知识库名称（如：业财数字化协作库）" class="md:col-span-2 p-2 rounded-lg border border-slate-200 outline-none" />
        <select v-model="kbForm.ownerDepartmentId" class="p-2 rounded-lg border border-slate-200 bg-white outline-none">
          <option v-if="canManageAllOrg" value="">公共/全员可见 (/public)</option>
          <option v-for="d in manageableDepartments" :key="d.id" :value="d.id">{{ d.name }} ({{ d.path }})</option>
        </select>
        <select v-model="kbForm.visibility" class="p-2 rounded-lg border border-slate-200 bg-white outline-none">
          <option value="DEPARTMENT">部门专属知识库</option>
          <option v-if="canManageAllOrg" value="PUBLIC">全员公开知识库</option>
          <option value="RESTRICTED">指定授权知识库</option>
        </select>
        <div class="flex items-center gap-1">
          <select
            v-model.number="kbForm.minClassificationLevel"
            :disabled="kbForm.visibility === 'PUBLIC'"
            class="flex-1 p-2 rounded-lg border border-slate-200 bg-white outline-none disabled:bg-slate-50 disabled:text-slate-400"
          >
            <option :value="1">最低L1</option>
            <option :value="2">最低L2</option>
            <option :value="3">最低L3</option>
            <option :value="4">最低L4</option>
          </select>
          <select
            v-model.number="kbForm.maxDocLevel"
            :disabled="kbForm.visibility === 'PUBLIC'"
            class="flex-1 p-2 rounded-lg border border-slate-200 bg-white outline-none disabled:bg-slate-50 disabled:text-slate-400"
          >
            <option :value="1">最高L1</option>
            <option :value="2">最高L2</option>
            <option :value="3">最高L3</option>
            <option :value="4">最高L4</option>
          </select>
        </div>
        <button
          type="button"
          :disabled="creatingKb || !kbForm.name.trim()"
          @click="handleCreateKb"
          class="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold disabled:opacity-50 cursor-pointer"
        >
          {{ creatingKb ? '创建中...' : '+ 新建知识库' }}
        </button>
      </div>
    </div>

    <div class="bg-white border border-slate-200 rounded-2xl overflow-hidden shadow-sm overflow-x-auto">
      <table class="w-full text-left text-xs">
        <thead class="bg-slate-50 text-[11px] text-slate-500 border-b border-slate-200 whitespace-nowrap">
          <tr>
            <th class="py-3 px-4">知识库名称</th>
            <th class="py-3 px-4">归属部门路径</th>
            <th class="py-3 px-4">可见性</th>
            <th class="py-3 px-4">密级范围</th>
            <th class="py-3 px-4 text-right">操作</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-slate-100">
          <tr v-for="kb in knowledgeBases" :key="kb.id" class="hover:bg-slate-50/70">
            <td class="py-3 px-4 font-semibold text-slate-900 whitespace-nowrap">{{ kb.name }}</td>
            <td class="py-3 px-4 font-mono text-[11px] text-slate-600 whitespace-nowrap">{{ kb.ownerDeptPath }}</td>
            <td class="py-3 px-4 text-[11px] text-slate-600 whitespace-nowrap">{{ VISIBILITY_LABEL[kb.visibility] || kb.visibility }}</td>
            <td class="py-3 px-4 whitespace-nowrap">
              <div class="flex items-center gap-1">
                <ClassificationBadge :level="kb.minClassificationLevel" />
                <span class="text-slate-400">~</span>
                <ClassificationBadge :level="kb.maxDocLevel" />
              </div>
            </td>
            <td class="py-3 px-4 text-right space-x-2 whitespace-nowrap">
              <button type="button" @click="emit('openAcl', kb)" class="px-2.5 py-1 rounded-lg bg-indigo-50 hover:bg-indigo-100 text-indigo-700 font-medium cursor-pointer">
                访问授权
              </button>
              <button v-if="canManageKb" type="button" @click="handleDeleteKb(kb)" class="px-2.5 py-1 rounded-lg text-rose-600 hover:bg-rose-50 font-medium cursor-pointer">
                删除
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue';
import { toast } from 'vue-sonner';
import { z } from 'zod';
import { accessControlApi } from '../../api/accessControl';
import { useAuthStore } from '../../stores/auth';
import { confirmAction } from '../../composables/useConfirm';
import { getErrorMessage } from '../../utils/errors';
import type { AdminDepartment, AdminKnowledgeBase, KbVisibility } from '../../types/authz';
import ClassificationBadge from '../common/ClassificationBadge.vue';

const props = defineProps<{
  knowledgeBases: AdminKnowledgeBase[];
  departments: AdminDepartment[];
  canManageKb: boolean;
  canManageAllOrg: boolean;
}>();

const emit = defineEmits<{
  (e: 'openAcl', kb: AdminKnowledgeBase): void;
  (e: 'changed'): void;
  (e: 'error', msg: string): void;
}>();

const VISIBILITY_LABEL: Record<string, string> = {
  PUBLIC: '全员公开',
  DEPARTMENT: '部门专属',
  RESTRICTED: '指定授权',
};

const createKbSchema = z
  .object({
    name: z.string().trim().min(1, '请输入知识库名称').max(80, '知识库名称不能超过 80 个字符'),
    visibility: z.enum(['PUBLIC', 'DEPARTMENT', 'RESTRICTED']),
    minClassificationLevel: z.number().int().min(1).max(4),
    maxDocLevel: z.number().int().min(1).max(4),
  })
  .refine((data) => data.minClassificationLevel <= data.maxDocLevel, {
    message: '最低密级不能高于最高密级',
  });

const authStore = useAuthStore();
const creatingKb = ref(false);
const kbForm = reactive<{
  name: string;
  ownerDepartmentId: string;
  visibility: KbVisibility;
  minClassificationLevel: number;
  maxDocLevel: number;
}>({
  name: '',
  ownerDepartmentId: '',
  visibility: 'DEPARTMENT',
  minClassificationLevel: 1,
  maxDocLevel: 4,
});

const isDeptUnderPrefix = (path: string, prefix: string) =>
  path === prefix || path.startsWith(prefix + '/');

const manageableDepartments = computed(() => {
  const active = props.departments.filter((d) => d.status === 'ACTIVE');
  if (props.canManageAllOrg) return active;
  const prefixes = authStore.manageableDeptPrefixes();
  return prefixes.length ? active.filter((d) => prefixes.some((p) => isDeptUnderPrefix(d.path, p))) : [];
});

watch(
  () => kbForm.visibility,
  (vis) => {
    if (vis === 'PUBLIC') {
      kbForm.minClassificationLevel = 1;
      kbForm.maxDocLevel = 1;
    } else if (kbForm.maxDocLevel === 1) {
      kbForm.maxDocLevel = 4;
    }
  }
);

watch(
  () => kbForm.minClassificationLevel,
  (minVal) => {
    if (kbForm.visibility === 'PUBLIC') return;
    if (minVal > kbForm.maxDocLevel) {
      kbForm.maxDocLevel = minVal;
      toast.info(`已自动将最高密级同步为 L${minVal}`);
    }
  }
);

watch(
  () => kbForm.maxDocLevel,
  (maxVal) => {
    if (kbForm.visibility === 'PUBLIC') return;
    if (maxVal < kbForm.minClassificationLevel) {
      kbForm.minClassificationLevel = maxVal;
      toast.info(`已自动将最低密级同步为 L${maxVal}`);
    }
  }
);

watch(
  manageableDepartments,
  (list) => {
    if (!props.canManageAllOrg && list.length > 0 && !list.some((d) => d.id === kbForm.ownerDepartmentId)) {
      kbForm.ownerDepartmentId = list[0].id;
    }
  },
  { immediate: true }
);

const handleCreateKb = async () => {
  const isPublic = kbForm.visibility === 'PUBLIC';
  const parsed = createKbSchema.safeParse({
    name: kbForm.name,
    visibility: kbForm.visibility,
    minClassificationLevel: isPublic ? 1 : kbForm.minClassificationLevel,
    maxDocLevel: isPublic ? 1 : kbForm.maxDocLevel,
  });

  if (!parsed.success) {
    const firstIssue = parsed.error.issues[0]?.message || '请检查知识库表单配置';
    toast.error(firstIssue);
    emit('error', firstIssue);
    return;
  }

  creatingKb.value = true;
  emit('error', '');
  try {
    const { name, visibility, minClassificationLevel: minL, maxDocLevel: maxL } = parsed.data;
    await accessControlApi.createKnowledgeBase({
      name,
      ownerDepartmentId: kbForm.ownerDepartmentId || undefined,
      ownerDeptPath: kbForm.ownerDepartmentId ? undefined : '/public',
      visibility,
      minClassificationLevel: minL,
      defaultDocLevel: isPublic ? 1 : Math.min(Math.max(2, minL), maxL),
      maxDocLevel: maxL,
      reason: '治理中心创建知识库',
    });
    kbForm.name = '';
    toast.success(`知识库《${name}》已创建`);
    emit('changed');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '创建知识库失败');
    toast.error(msg);
    emit('error', msg);
  } finally {
    creatingKb.value = false;
  }
};

const handleDeleteKb = async (kb: AdminKnowledgeBase) => {
  const confirmed = await confirmAction({
    title: '删除空知识库',
    description: `确认删除空知识库《${kb.name}》吗？删除后无法恢复。`,
    confirmText: '确认删除',
    cancelText: '取消',
    variant: 'danger',
  });
  if (!confirmed) return;
  try {
    await accessControlApi.deleteKnowledgeBase(kb.id);
    toast.success(`知识库《${kb.name}》已删除`);
    emit('changed');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '删除知识库失败');
    toast.error(msg);
    emit('error', msg);
  }
};
</script>
