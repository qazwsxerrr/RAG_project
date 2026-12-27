<template>
  <BaseDrawer
    :open="visible && Boolean(targetUser)"
    title="员工直接角色分配（角色 + 范围）"
    :description="targetUser ? `${targetUser.username} · ${targetUser.positionName} (密级上限 L${targetUser.userClearanceCeiling})` : undefined"
    @close="$emit('close')"
  >
    <div v-if="targetUser" class="flex-1 overflow-y-auto p-6 space-y-6">
      <div class="p-3 rounded-xl bg-slate-50 border border-slate-200 text-xs text-slate-600">
        <span class="font-semibold text-slate-800">可信组织归属：</span>
        <span class="font-mono">{{ targetUser.effectiveDeptPaths.join('、') || '无' }}</span>
      </div>

      <!-- 一步式直接分配表单 -->
      <div class="p-4 rounded-xl bg-slate-50 border border-slate-200 space-y-3 text-xs">
        <div class="font-bold text-slate-800">新增角色分配（每条独立生效、独立撤销、互不串用）</div>
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div class="space-y-1">
            <label class="font-medium text-slate-600">角色模板</label>
            <select v-model="form.roleCode" class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none">
              <option value="">请选择角色...</option>
              <option v-for="r in roles" :key="r.roleCode" :value="r.roleCode">
                {{ r.roleName }} ({{ r.roleCode }} · 上限 {{ r.maxScope }})
              </option>
            </select>
          </div>

          <div class="space-y-1">
            <label class="font-medium text-slate-600">生效范围</label>
            <select v-model="form.scope" class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none">
              <option value="DEPARTMENT" :disabled="!isScopeAllowed('DEPARTMENT')">部门及下级 (DEPARTMENT)</option>
              <option value="ORG" :disabled="!isScopeAllowed('ORG')">全公司 (ORG)</option>
              <option value="ACL_ONLY" :disabled="!isScopeAllowed('ACL_ONLY')">仅指定库例外 (ACL_ONLY)</option>
            </select>
          </div>

          <div v-if="form.scope === 'DEPARTMENT'" class="space-y-1 sm:col-span-2">
            <label class="font-medium text-slate-600">授权部门（仅该部门及下级有效）</label>
            <select v-model="form.departmentId" class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none">
              <option value="">请选择部门...</option>
              <option v-for="d in selectableDepartments" :key="d.id" :value="d.id">
                {{ d.name }} ({{ d.path }})
              </option>
            </select>
          </div>

          <div class="space-y-1">
            <label class="font-medium text-slate-600">过期时间（可选，留空长期有效）</label>
            <input v-model="form.expiresAtLocal" type="datetime-local" class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none" />
          </div>

          <div class="space-y-1">
            <label class="font-medium text-slate-600">审批原因</label>
            <input v-model="form.reason" type="text" placeholder="如：技术部研发日常授权" class="w-full p-2 rounded-lg border border-slate-200 bg-white outline-none" />
          </div>
        </div>

        <div v-if="errorMsg" class="p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-rose-700">{{ errorMsg }}</div>

        <div class="flex justify-end">
          <button
            type="button"
            :disabled="submitting || !canSubmit"
            @click="handleAssign"
            class="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold disabled:opacity-50 cursor-pointer"
          >
            {{ submitting ? '保存中...' : '+ 保存角色分配' }}
          </button>
        </div>
      </div>

      <!-- 已有角色分配列表 -->
      <div class="space-y-2.5">
        <div class="flex items-center justify-between">
          <span class="text-xs font-bold text-slate-800">当前及历史角色分配 ({{ assignments.length }})</span>
          <button type="button" @click="loadAssignments" class="text-xs text-blue-600 hover:underline cursor-pointer">刷新</button>
        </div>

        <div v-if="loading" class="py-8 text-center text-xs text-slate-400">正在加载角色分配...</div>
        <div v-else-if="assignments.length === 0" class="py-8 text-center text-xs text-slate-400 border border-dashed border-slate-200 rounded-xl">
          该员工暂无任何角色分配
        </div>
        <div v-else class="border border-slate-200 rounded-xl overflow-hidden">
          <table class="w-full text-left text-xs">
            <thead class="bg-slate-50 text-[11px] text-slate-500 border-b border-slate-200">
              <tr>
                <th class="py-2.5 px-3">角色</th>
                <th class="py-2.5 px-3">生效范围</th>
                <th class="py-2.5 px-3">密级上限</th>
                <th class="py-2.5 px-3">状态</th>
                <th class="py-2.5 px-3 text-right">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100">
              <tr v-for="a in assignments" :key="a.assignmentId" class="hover:bg-slate-50/70">
                <td class="py-2.5 px-3">
                  <div class="font-semibold text-slate-900">{{ a.roleName || a.roleCode }}</div>
                  <div class="text-[10px] text-slate-400 font-mono">{{ a.roleCode }}</div>
                </td>
                <td class="py-2.5 px-3 font-mono text-[11px] text-slate-600">
                  <div>{{ a.departmentPath || (a.scope === 'ORG' ? '全公司 (ORG)' : '仅指定库 (ACL_ONLY)') }}</div>
                  <div class="text-[10px] text-slate-400">{{ a.scope }}</div>
                </td>
                <td class="py-2.5 px-3">
                  <ClassificationBadge :level="a.effectiveClearance" compact />
                </td>
                <td class="py-2.5 px-3">
                  <span
                    class="px-2 py-0.5 rounded text-[11px] font-semibold"
                    :class="a.status === 'ACTIVE' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'"
                  >
                    {{ a.status }}
                  </span>
                </td>
                <td class="py-2.5 px-3 text-right">
                  <button
                    v-if="a.status === 'ACTIVE'"
                    type="button"
                    @click="handleRevoke(a)"
                    class="text-rose-600 hover:underline font-medium cursor-pointer"
                  >
                    撤销
                  </button>
                  <span v-else class="text-[11px] text-slate-400">-</span>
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
import { confirmAction } from '../../composables/useConfirm';
import { getErrorMessage } from '../../utils/errors';
import type {
  AdminDepartment,
  AdminRole,
  AdminUserRoleAssignment,
  AdminUserSummary,
  Scope,
} from '../../types/authz';
import BaseDrawer from '../ui/BaseDrawer.vue';
import ClassificationBadge from '../common/ClassificationBadge.vue';

const SCOPE_WEIGHT: Record<Scope, number> = { ACL_ONLY: 10, DEPARTMENT: 20, ORG: 30 };

const props = defineProps<{
  visible: boolean;
  targetUser: AdminUserSummary | null;
  departments: AdminDepartment[];
  roles: AdminRole[];
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'changed'): void;
}>();

const assignments = ref<AdminUserRoleAssignment[]>([]);
const loading = ref(false);
const submitting = ref(false);
const errorMsg = ref('');
let requestSeq = 0;

const form = reactive<{
  roleCode: string;
  scope: Scope;
  departmentId: string;
  expiresAtLocal: string;
  reason: string;
}>({
  roleCode: '',
  scope: 'DEPARTMENT',
  departmentId: '',
  expiresAtLocal: '',
  reason: '',
});

const selectedRole = computed(() => props.roles.find((r) => r.roleCode === form.roleCode) || null);

const isScopeAllowed = (sc: Scope): boolean => {
  if (!selectedRole.value) return true;
  return SCOPE_WEIGHT[sc] <= SCOPE_WEIGHT[selectedRole.value.maxScope];
};

const isPathUnderPrefix = (path: string, prefix: string): boolean =>
  path === prefix || path.startsWith(prefix + '/');

const selectableDepartments = computed(() => {
  const active = props.departments.filter((d) => d.status === 'ACTIVE' && d.path !== '/public');
  if (!props.targetUser) return active;
  const userDepts = props.targetUser.effectiveDeptPaths || [];
  if (userDepts.length === 0) return active;
  const scoped = active.filter((d) => userDepts.some((prefix) => isPathUnderPrefix(d.path, prefix)));
  return scoped.length > 0 ? scoped : active;
});

watch(
  () => form.roleCode,
  () => {
    if (selectedRole.value && !isScopeAllowed(form.scope)) {
      form.scope = selectedRole.value.maxScope;
    }
  }
);

const canSubmit = computed(() => {
  if (!form.roleCode) return false;
  if (form.scope === 'DEPARTMENT' && !form.departmentId) return false;
  return true;
});

const loadAssignments = async () => {
  const userId = props.targetUser?.userId;
  if (!userId) return;
  const seq = ++requestSeq;
  loading.value = true;
  errorMsg.value = '';
  try {
    const list = await accessControlApi.listUserAssignments(userId);
    if (seq !== requestSeq || props.targetUser?.userId !== userId) return;
    assignments.value = list;
  } catch (err: unknown) {
    if (seq !== requestSeq) return;
    const msg = getErrorMessage(err, '加载角色分配失败');
    errorMsg.value = msg;
    toast.error(msg);
  } finally {
    if (seq === requestSeq) {
      loading.value = false;
    }
  }
};

watch(
  [() => props.visible, () => props.targetUser?.userId],
  ([vis, userId], [prevVis, prevUserId]) => {
    if (vis && userId) {
      if (!prevVis || userId !== prevUserId) {
        assignments.value = [];
        form.roleCode = '';
        form.scope = 'DEPARTMENT';
        form.departmentId = '';
        form.expiresAtLocal = '';
        form.reason = '';
        void loadAssignments();
      }
    } else if (!vis) {
      requestSeq++;
      loading.value = false;
    }
  }
);

const handleAssign = async () => {
  if (!props.targetUser || !canSubmit.value) return;
  submitting.value = true;
  errorMsg.value = '';
  try {
    await accessControlApi.createUserAssignment(props.targetUser.userId, {
      roleCode: form.roleCode,
      scope: form.scope,
      departmentId: form.scope === 'DEPARTMENT' ? form.departmentId : undefined,
      expiresAt: form.expiresAtLocal ? new Date(form.expiresAtLocal).toISOString() : null,
      reason: form.reason.trim() || undefined,
    });
    form.reason = '';
    form.expiresAtLocal = '';
    toast.success('角色分配已保存');
    await loadAssignments();
    emit('changed');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '保存角色分配失败');
    errorMsg.value = msg;
    toast.error(msg);
  } finally {
    submitting.value = false;
  }
};

const handleRevoke = async (a: AdminUserRoleAssignment) => {
  if (!props.targetUser) return;
  const label = `${a.roleName || a.roleCode} @ ${a.departmentPath || a.scope}`;
  const confirmed = await confirmAction({
    title: '撤销角色分配',
    description: `确认撤销员工 ${props.targetUser.username} 的 [${label}] 角色分配吗？`,
    confirmText: '确认撤销',
    cancelText: '取消',
    variant: 'danger',
  });
  if (!confirmed) return;
  errorMsg.value = '';
  try {
    await accessControlApi.revokeUserAssignment(props.targetUser.userId, a.assignmentId);
    toast.success('角色分配已撤销');
    await loadAssignments();
    emit('changed');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '撤销角色分配失败');
    errorMsg.value = msg;
    toast.error(msg);
  }
};
</script>
