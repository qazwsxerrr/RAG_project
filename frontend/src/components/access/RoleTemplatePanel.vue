<template>
  <div class="bg-white border border-slate-200 rounded-2xl p-5 shadow-sm space-y-4">
    <div class="border-b border-slate-100 pb-3">
      <h3 class="text-sm font-bold text-slate-900">RBAC 角色模板 (sys_roles)</h3>
      <p class="text-xs text-slate-500 mt-0.5">
        角色只回答「能做什么」与「最大生效范围」；具体作用部门在员工分配时直接指定
      </p>
    </div>

    <div v-if="errorMsg" class="p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-700">{{ errorMsg }}</div>
    <div v-if="successMsg" class="p-2.5 rounded-lg bg-emerald-50 border border-emerald-200 text-xs text-emerald-700">{{ successMsg }}</div>

    <div class="border border-slate-200 rounded-xl overflow-hidden overflow-x-auto">
      <table class="w-full text-left text-xs">
        <thead class="bg-slate-50 text-[11px] text-slate-500 border-b border-slate-200 whitespace-nowrap">
          <tr>
            <th class="py-2.5 px-3">角色编码 / 名称</th>
            <th class="py-2.5 px-3">最大范围 (maxScope)</th>
            <th class="py-2.5 px-3">原子权限点（7 选）</th>
            <th class="py-2.5 px-3">职级门槛</th>
            <th class="py-2.5 px-3 text-right">操作</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-slate-100 align-top">
          <tr v-for="r in editableRoles" :key="r.roleCode" :data-role-row="r.roleCode" class="hover:bg-slate-50/70">
            <td class="py-3 px-3 whitespace-nowrap space-y-1">
              <div class="font-mono font-semibold text-slate-800">{{ r.roleCode }}</div>
              <input v-model="r.roleName" type="text" class="p-1 rounded border border-slate-200 bg-white w-28 text-xs outline-none" />
            </td>
            <td class="py-3 px-3 whitespace-nowrap">
              <select v-model="r.maxScope" class="p-1.5 rounded border border-slate-200 bg-white text-xs outline-none">
                <option value="ORG">全公司 (ORG)</option>
                <option value="DEPARTMENT">部门及下级 (DEPARTMENT)</option>
                <option value="ACL_ONLY">仅指定库例外 (ACL_ONLY)</option>
              </select>
            </td>
            <td class="py-3 px-3 text-[11px] text-slate-600">{{ formatPermissions(r.permissions) }}</td>
            <td class="py-3 px-3 text-[11px] font-mono text-slate-500 whitespace-nowrap">
              {{ r.allowedPositions && r.allowedPositions.length > 0 ? r.allowedPositions.join(', ') : '不限' }}
            </td>
            <td class="py-3 px-3 text-right whitespace-nowrap">
              <button
                type="button"
                :disabled="savingRoleCode === r.roleCode"
                @click="saveRole(r)"
                class="px-3 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 text-white text-xs font-medium disabled:opacity-50 cursor-pointer"
              >
                {{ savingRoleCode === r.roleCode ? '保存中...' : '保存' }}
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue';
import { toast } from 'vue-sonner';
import { accessControlApi } from '../../api/accessControl';
import { getErrorMessage } from '../../utils/errors';
import type { AdminRole, Scope } from '../../types/authz';

interface EditableRoleRow {
  roleCode: string;
  roleName: string;
  maxScope: Scope;
  permissions: string[];
  allowedPositions: string[] | null;
}

const PERM_LABEL_MAP: Record<string, string> = {
  'kb:retrieve': '知识检索',
  'doc:upload': '文档上传',
  'doc:review': '解析审核',
  'doc:delete': '文档删除',
  'kb:manage': '知识库管理与授权',
  'doc:classify': '文档调密',
  'system:admin': '系统管理',
};

const props = defineProps<{ roles: AdminRole[] }>();
const emit = defineEmits<{ (e: 'changed'): void }>();

const editableRoles = ref<EditableRoleRow[]>([]);
const savingRoleCode = ref('');
const errorMsg = ref('');
const successMsg = ref('');

watch(
  () => props.roles,
  (list) => {
    editableRoles.value = list.map((r) => ({
      roleCode: r.roleCode,
      roleName: r.roleName,
      maxScope: r.maxScope,
      permissions: Array.isArray(r.permissions) ? [...r.permissions] : [],
      allowedPositions: Array.isArray(r.allowedPositions) ? [...r.allowedPositions] : null,
    }));
  },
  { immediate: true, deep: true }
);

const formatPermissions = (perms: string[]) => perms.map((p) => PERM_LABEL_MAP[p] || p).join('、') || '-';

const saveRole = async (row: EditableRoleRow) => {
  savingRoleCode.value = row.roleCode;
  errorMsg.value = '';
  successMsg.value = '';
  try {
    await accessControlApi.upsertRole({
      roleCode: row.roleCode,
      roleName: row.roleName.trim() || row.roleCode,
      maxScope: row.maxScope,
      permissions: row.permissions,
      allowedPositions: row.allowedPositions,
      reason: `治理中心更新角色模板 ${row.roleCode}`,
    });
    const okText = `角色模板 ${row.roleName || row.roleCode} (${row.roleCode}) 已保存。`;
    successMsg.value = okText;
    toast.success(okText);
    emit('changed');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, `保存角色模板 ${row.roleCode} 失败`);
    errorMsg.value = msg;
    toast.error(msg);
  } finally {
    savingRoleCode.value = '';
  }
};
</script>
