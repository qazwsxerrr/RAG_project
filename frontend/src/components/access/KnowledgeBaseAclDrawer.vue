<template>
  <BaseDrawer
    :open="visible && Boolean(knowledgeBase)"
    title="知识库访问授权管理"
    :description="knowledgeBase ? `${knowledgeBase.name} · ${knowledgeBase.ownerDeptPath}` : undefined"
    @close="$emit('close')"
  >
    <div v-if="knowledgeBase" class="flex-1 overflow-y-auto p-6 space-y-6">
      <div
        v-if="!canGrant"
        class="p-3.5 rounded-xl bg-amber-50 border border-amber-200 text-xs text-amber-800"
      >
        当前账号仅具备本知识库授权规则的只读查看权限，如需新增或撤销访问规则，请联系具备 <span class="font-mono font-semibold">kb:manage</span> 权限的管理员。
      </div>

      <!-- 新增授权表单 -->
      <div v-if="canGrant" class="p-4 rounded-xl bg-slate-50 border border-slate-200 space-y-4">
        <div class="text-xs font-bold text-slate-800">新增访问规则（禁止优先于允许）</div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
          <div class="space-y-1">
            <label class="font-medium text-slate-600">主体类型</label>
            <select v-model="grantForm.subjectType" class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none">
              <option value="DEPARTMENT">部门</option>
              <option value="USER">指定员工</option>
              <option value="ROLE">角色</option>
            </select>
          </div>

          <div class="space-y-1">
            <label class="font-medium text-slate-600">目标主体</label>
            <select
              v-if="grantForm.subjectType === 'DEPARTMENT'"
              v-model="grantForm.subjectId"
              class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none"
            >
              <option value="">请选择部门...</option>
              <option v-for="d in activeDepartments" :key="d.id" :value="d.id">{{ d.name }} ({{ d.path }})</option>
            </select>
            <select
              v-else-if="grantForm.subjectType === 'USER'"
              v-model="grantForm.subjectId"
              class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none"
            >
              <option value="">请选择员工...</option>
              <option v-for="u in users" :key="u.userId" :value="u.userId">
                {{ u.username }} ({{ u.primaryDeptPath || '-' }})
              </option>
            </select>
            <select
              v-else
              v-model="grantForm.subjectId"
              class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none"
            >
              <option value="">请选择角色...</option>
              <option v-for="r in roles" :key="r.roleCode" :value="r.roleCode">{{ r.roleName }} ({{ r.roleCode }})</option>
            </select>
          </div>

          <div v-if="grantForm.subjectType === 'ROLE'" class="space-y-1">
            <label class="font-medium text-slate-600">限定部门（绑定角色作用域）</label>
            <select
              v-model="grantForm.subjectDepartmentId"
              class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none"
            >
              <option value="">{{ isOrgKbManager ? '全公司同名角色 (ORG 管理员可选)' : '请选择限定部门（必选）...' }}</option>
              <option v-for="d in activeDepartments" :key="d.id" :value="d.id">{{ d.name }} ({{ d.path }})</option>
            </select>
          </div>

          <div class="space-y-1">
            <label class="font-medium text-slate-600">动作权限</label>
            <select v-model="grantForm.action" class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none">
              <option value="kb:retrieve">查阅与检索 (kb:retrieve)</option>
              <option value="doc:upload">上传入库 (doc:upload)</option>
              <option value="doc:review">人工审核 (doc:review)</option>
              <option value="doc:delete">删除文档 (doc:delete)</option>
              <option value="kb:manage">管理与调密 (kb:manage)</option>
            </select>
          </div>

          <div class="space-y-1">
            <label class="font-medium text-slate-600">规则效力</label>
            <select v-model="grantForm.effect" class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none">
              <option value="ALLOW">允许访问</option>
              <option value="DENY">禁止访问（优先拦截）</option>
            </select>
          </div>

          <div class="space-y-1">
            <label class="font-medium text-slate-600">过期时间（可选，留空为长期）</label>
            <input
              v-model="grantForm.expiresAtLocal"
              type="datetime-local"
              class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none"
            />
          </div>

          <div class="space-y-1 flex flex-col justify-end">
            <label
              v-if="grantForm.subjectType === 'DEPARTMENT' || (grantForm.subjectType === 'ROLE' && grantForm.subjectDepartmentId)"
              class="inline-flex items-center gap-2 py-2 cursor-pointer"
            >
              <input type="checkbox" v-model="grantForm.includeSubDepts" class="rounded border-slate-300 text-blue-600" />
              <span class="text-slate-700">包含所有下级子部门</span>
            </label>
          </div>

          <div class="sm:col-span-2 space-y-1">
            <label class="font-medium text-slate-600">授权原因（审计留痕）</label>
            <input
              v-model="grantForm.reason"
              type="text"
              placeholder="例如：跨部门项目组联调只读授权"
              class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none"
            />
          </div>
        </div>

        <div v-if="errorMsg" class="p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-700">
          {{ errorMsg }}
        </div>

        <div class="flex justify-end">
          <button
            type="button"
            :disabled="submitting || !canSubmitGrant"
            @click="handleAddGrant"
            class="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-xs font-semibold disabled:opacity-50 cursor-pointer"
          >
            {{ submitting ? '写入中...' : '+ 添加授权规则' }}
          </button>
        </div>
      </div>

      <!-- 已有规则列表 -->
      <div class="space-y-2.5">
        <div class="flex items-center justify-between">
          <span class="text-xs font-bold text-slate-800">当前及历史授权规则 ({{ grants.length }})</span>
          <button type="button" @click="loadGrants" class="text-xs text-blue-600 hover:text-blue-800 cursor-pointer">刷新</button>
        </div>

        <div v-if="loading" class="py-8 text-center text-xs text-slate-400">正在加载授权规则...</div>
        <div v-else-if="grants.length === 0" class="py-8 text-center text-xs text-slate-400 border border-dashed border-slate-200 rounded-xl">
          当前知识库暂无专项授权规则
        </div>

        <div v-else class="border border-slate-200 rounded-xl overflow-hidden">
          <table class="w-full text-left text-xs">
            <thead class="bg-slate-50 text-[11px] text-slate-500 border-b border-slate-200">
              <tr>
                <th class="py-2.5 px-3">主体</th>
                <th class="py-2.5 px-3">动作</th>
                <th class="py-2.5 px-3">效力</th>
                <th class="py-2.5 px-3">过期时间</th>
                <th v-if="canGrant" class="py-2.5 px-3 text-right">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100">
              <tr v-for="g in grants" :key="g.id" class="hover:bg-slate-50/70">
                <td class="py-2.5 px-3">
                  <div class="font-medium text-slate-800">{{ formatSubjectLabel(g) }}</div>
                  <div class="text-[10px] text-slate-400">
                    {{ g.subjectType }}
                    <span v-if="g.subjectType === 'ROLE' && g.subjectDeptPath"> · {{ g.subjectDeptPath }}</span>
                    <span v-else-if="g.subjectType === 'ROLE'"> · 全公司</span>
                    <span v-if="(g.subjectType === 'DEPARTMENT' || g.subjectType === 'ROLE') && g.includeSubDepts"> · 含子部门</span>
                    <span v-if="g.reason"> · {{ g.reason }}</span>
                  </div>
                </td>
                <td class="py-2.5 px-3">
                  <div class="text-slate-700 font-medium">{{ KB_ACTION_LABELS[g.action] || g.action }}</div>
                  <div class="font-mono text-[10px] text-slate-400">{{ g.action }}</div>
                </td>
                <td class="py-2.5 px-3">
                  <span
                    class="px-2 py-0.5 rounded text-[11px] font-semibold"
                    :class="g.effect === 'DENY' ? 'bg-rose-50 text-rose-700 border border-rose-200' : 'bg-emerald-50 text-emerald-700 border border-emerald-200'"
                  >
                    {{ g.effect }}
                  </span>
                </td>
                <td class="py-2.5 px-3 text-[11px] text-slate-500 font-mono">
                  {{ g.expiresAt ? new Date(g.expiresAt).toLocaleString('zh-CN') : '长期有效' }}
                </td>
                <td v-if="canGrant" class="py-2.5 px-3 text-right">
                  <button
                    type="button"
                    @click="handleDeleteGrant(g)"
                    class="text-rose-600 hover:text-rose-800 text-xs font-medium cursor-pointer"
                  >
                    撤销
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </BaseDrawer>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue';
import { toast } from 'vue-sonner';
import { accessControlApi } from '../../api/accessControl';
import { PERMISSIONS, useAuthStore } from '../../stores/auth';
import { confirmAction } from '../../composables/useConfirm';
import { getErrorMessage } from '../../utils/errors';
import { KB_ACTION_LABELS } from '../../types/authz';
import type {
  AdminDepartment,
  AdminKbGrant,
  AdminKnowledgeBase,
  AdminRole,
  AdminUserDirectoryItem,
  GrantEffect,
  GrantSubjectType,
  KbAction,
} from '../../types/authz';
import BaseDrawer from '../ui/BaseDrawer.vue';

const props = defineProps<{
  visible: boolean;
  knowledgeBase: AdminKnowledgeBase | null;
  departments: AdminDepartment[];
  users: AdminUserDirectoryItem[];
  roles: AdminRole[];
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'changed'): void;
}>();

const authStore = useAuthStore();
const canGrant = computed(() => authStore.hasPermission(PERMISSIONS.KB_MANAGE));
const isOrgKbManager = computed(() => authStore.isOrgWideKbOperator());
const activeDepartments = computed(() => props.departments.filter((d) => d.status === 'ACTIVE'));

const grants = ref<AdminKbGrant[]>([]);
const loading = ref(false);
const submitting = ref(false);
const errorMsg = ref('');
let requestSeq = 0;

const grantForm = reactive<{
  subjectType: GrantSubjectType;
  subjectId: string;
  subjectDepartmentId: string;
  includeSubDepts: boolean;
  action: KbAction;
  effect: GrantEffect;
  expiresAtLocal: string;
  reason: string;
}>({
  subjectType: 'DEPARTMENT',
  subjectId: '',
  subjectDepartmentId: '',
  includeSubDepts: true,
  action: 'kb:retrieve',
  effect: 'ALLOW',
  expiresAtLocal: '',
  reason: '',
});

const loadGrants = async () => {
  const kbId = props.knowledgeBase?.id;
  if (!kbId) return;
  const seq = ++requestSeq;
  loading.value = true;
  errorMsg.value = '';
  try {
    const list = await accessControlApi.listKbGrants(kbId);
    if (seq !== requestSeq || props.knowledgeBase?.id !== kbId) return;
    grants.value = list;
  } catch (err: unknown) {
    if (seq !== requestSeq) return;
    const msg = getErrorMessage(err, '加载 ACL 失败');
    errorMsg.value = msg;
    toast.error(msg);
  } finally {
    if (seq === requestSeq) {
      loading.value = false;
    }
  }
};

const resetGrantForm = () => {
  grantForm.subjectType = 'DEPARTMENT';
  grantForm.subjectId = '';
  grantForm.subjectDepartmentId = '';
  grantForm.includeSubDepts = true;
  grantForm.action = 'kb:retrieve';
  grantForm.effect = 'ALLOW';
  grantForm.expiresAtLocal = '';
  grantForm.reason = '';
};

const isValidActiveDept = (deptId: string): boolean =>
  activeDepartments.value.some((d) => d.id === deptId);

const canSubmitGrant = computed(() => {
  if (!canGrant.value || !props.knowledgeBase || !grantForm.subjectId) return false;
  if (grantForm.subjectType === 'ROLE') {
    if (!grantForm.subjectDepartmentId) {
      return isOrgKbManager.value;
    }
    return isValidActiveDept(grantForm.subjectDepartmentId);
  }
  return true;
});

watch(activeDepartments, () => {
  if (grantForm.subjectDepartmentId && !isValidActiveDept(grantForm.subjectDepartmentId)) {
    grantForm.subjectDepartmentId = '';
  }
});

watch(
  [() => props.visible, () => props.knowledgeBase?.id],
  ([vis, kbId], [prevVis, prevKbId]) => {
    if (vis && kbId) {
      if (!prevVis || kbId !== prevKbId) {
        grants.value = [];
        resetGrantForm();
        void loadGrants();
      }
    } else if (!vis) {
      requestSeq++;
      loading.value = false;
    }
  }
);

watch(
  () => grantForm.subjectType,
  () => {
    grantForm.subjectId = '';
    grantForm.subjectDepartmentId = '';
  }
);

const formatSubjectLabel = (g: AdminKbGrant): string => {
  if (g.subjectType === 'DEPARTMENT') {
    const dept = props.departments.find((d) => d.id === g.subjectId);
    return dept ? `${dept.name} (${dept.path})` : g.subjectDeptPath || g.subjectId;
  }
  if (g.subjectType === 'USER') {
    const u = props.users.find((item) => item.userId === g.subjectId);
    return u ? `${u.username} (${u.primaryDeptPath || '-'})` : g.subjectId;
  }
  const r = props.roles.find((item) => item.roleCode === g.subjectId);
  return r ? `${r.roleName} (${r.roleCode})` : g.subjectId;
};

const handleAddGrant = async () => {
  if (!canSubmitGrant.value || !props.knowledgeBase) {
    if (
      grantForm.subjectType === 'ROLE' &&
      !isOrgKbManager.value &&
      (!grantForm.subjectDepartmentId || !isValidActiveDept(grantForm.subjectDepartmentId))
    ) {
      errorMsg.value = '非全公司管理员为角色授权时必须选择有效的限定部门';
    }
    return;
  }
  submitting.value = true;
  errorMsg.value = '';
  try {
    await accessControlApi.createKbGrant(props.knowledgeBase.id, {
      subjectType: grantForm.subjectType,
      subjectId: grantForm.subjectId,
      subjectDepartmentId:
        grantForm.subjectType === 'ROLE' && grantForm.subjectDepartmentId
          ? grantForm.subjectDepartmentId
          : null,
      includeSubDepts:
        grantForm.subjectType === 'DEPARTMENT' ||
        (grantForm.subjectType === 'ROLE' && Boolean(grantForm.subjectDepartmentId))
          ? grantForm.includeSubDepts
          : false,
      action: grantForm.action,
      effect: grantForm.effect,
      expiresAt: grantForm.expiresAtLocal ? new Date(grantForm.expiresAtLocal).toISOString() : null,
      reason: grantForm.reason.trim() || undefined,
    });
    grantForm.reason = '';
    grantForm.expiresAtLocal = '';
    toast.success('授权规则已添加');
    await loadGrants();
    emit('changed');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '添加 ACL 规则失败');
    errorMsg.value = msg;
    toast.error(msg);
  } finally {
    submitting.value = false;
  }
};

const handleDeleteGrant = async (g: AdminKbGrant) => {
  if (!canGrant.value || !props.knowledgeBase) return;
  const confirmed = await confirmAction({
    title: '撤销访问授权规则',
    description: `确认撤销该 ${g.effect} ${g.action} 授权规则吗？撤销后将立即生效。`,
    confirmText: '确认撤销',
    cancelText: '取消',
    variant: 'danger',
  });
  if (!confirmed) return;
  errorMsg.value = '';
  try {
    await accessControlApi.deleteKbGrant(props.knowledgeBase.id, g.id);
    toast.success('授权规则已撤销');
    await loadGrants();
    emit('changed');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '撤销 ACL 失败');
    errorMsg.value = msg;
    toast.error(msg);
  }
};
</script>
