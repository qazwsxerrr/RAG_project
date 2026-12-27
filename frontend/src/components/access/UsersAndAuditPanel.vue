<template>
  <div class="space-y-6">
    <div class="bg-white border border-slate-200 rounded-2xl p-5 shadow-sm space-y-3">
      <h3 class="text-sm font-bold text-slate-900">员工账号、角色分配与应急停用</h3>
      <div class="border border-slate-200 rounded-xl overflow-hidden overflow-x-auto">
        <table class="w-full text-left text-xs">
          <thead class="bg-slate-50 text-[11px] text-slate-500 border-b border-slate-200 whitespace-nowrap">
            <tr>
              <th class="py-2.5 px-4">员工账号</th>
              <th class="py-2.5 px-4">职级与密级上限</th>
              <th class="py-2.5 px-4">真实归属部门</th>
              <th class="py-2.5 px-4">有效角色分配（角色 @ 范围）</th>
              <th class="py-2.5 px-4">状态</th>
              <th class="py-2.5 px-4 text-right">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-for="u in users" :key="u.userId">
              <td class="py-2.5 px-4 font-semibold text-slate-900 whitespace-nowrap">{{ u.username }}</td>
              <td class="py-2.5 px-4 whitespace-nowrap">
                <div class="flex items-center gap-2">
                  <span>{{ u.positionName }}</span>
                  <ClassificationBadge :level="u.userClearanceCeiling" />
                </div>
              </td>
              <td class="py-2.5 px-4 font-mono text-[11px] text-slate-500 whitespace-nowrap">{{ u.effectiveDeptPaths.join(', ') || '-' }}</td>
              <td class="py-2.5 px-4">
                <div class="flex flex-wrap gap-1.5">
                  <span
                    v-for="a in activeUnits(u)"
                    :key="a.assignmentId"
                    class="px-2 py-0.5 rounded-md bg-indigo-50 text-indigo-700 text-[11px] font-medium whitespace-nowrap"
                  >
                    {{ a.roleName || a.roleCode }}
                    <span class="text-indigo-400">@ {{ a.departmentPath ? shortDept(a.departmentPath) : (a.scope === 'ORG' ? '全公司' : '仅ACL') }}</span>
                    (L{{ a.effectiveClearance }})
                  </span>
                  <span v-if="activeUnits(u).length === 0" class="text-[11px] text-slate-400">未分配</span>
                </div>
              </td>
              <td class="py-2.5 px-4 text-[11px] font-medium whitespace-nowrap" :class="u.isActive ? 'text-emerald-600' : 'text-rose-600'">
                {{ u.isActive ? '正常' : '已停用' }}
              </td>
              <td class="py-2.5 px-4 text-right space-x-2 whitespace-nowrap">
                <button type="button" @click="emit('openAssignments', u)" class="px-2.5 py-1 rounded-lg bg-indigo-50 hover:bg-indigo-100 text-indigo-700 font-medium cursor-pointer">
                  角色分配
                </button>
                <button v-if="u.isActive" type="button" @click="handleRevoke(u)" class="text-rose-600 hover:underline font-medium cursor-pointer">停用吊销</button>
                <button v-else type="button" @click="handleRestore(u)" class="text-emerald-600 hover:underline font-medium cursor-pointer">恢复启用</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="bg-white border border-slate-200 rounded-2xl p-4 shadow-sm space-y-3">
      <div class="flex flex-wrap items-center gap-3 text-xs">
        <input
          v-model="filter.action"
          type="text"
          placeholder="按操作类型过滤（支持模糊搜索，如 ADMIN_USER_ASSIGNMENT）..."
          @input="debouncedEmitQuery"
          @keydown.enter="handleSearchEnter"
          class="flex-1 min-w-[220px] p-2 rounded-lg border border-slate-200 outline-none"
        />
        <select
          v-model="filter.status"
          @change="emitQuery"
          class="p-2 rounded-lg border border-slate-200 bg-white outline-none"
        >
          <option value="">全部结果</option>
          <option value="SUCCESS">成功</option>
          <option value="DENIED">已拒绝 / 拦截</option>
          <option value="FAILED">失败</option>
        </select>
        <button type="button" @click="emitQuery" class="px-4 py-2 rounded-lg bg-slate-900 text-white font-semibold cursor-pointer">查询审计</button>
      </div>

      <div class="border border-slate-200 rounded-xl overflow-hidden overflow-x-auto">
        <table class="w-full text-left text-xs">
          <thead class="bg-slate-50 text-[11px] text-slate-500 border-b border-slate-200 whitespace-nowrap">
            <tr>
              <th class="py-2.5 px-4">时间</th>
              <th class="py-2.5 px-4">动作</th>
              <th class="py-2.5 px-4">操作人</th>
              <th class="py-2.5 px-4">状态</th>
              <th class="py-2.5 px-4">详情</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-if="auditLogs.length === 0">
              <td colspan="5" class="py-8 text-center text-slate-400">暂无审计记录</td>
            </tr>
            <tr v-for="log in auditLogs" :key="log.id">
              <td class="py-2.5 px-4 font-mono text-[11px] text-slate-500 whitespace-nowrap">{{ log.createdAt ? new Date(log.createdAt).toLocaleString('zh-CN') : '-' }}</td>
              <td class="py-2.5 px-4 font-mono font-medium text-slate-800 whitespace-nowrap">{{ log.action }}</td>
              <td class="py-2.5 px-4 text-[11px] text-slate-700 whitespace-nowrap" :title="log.userId || ''">{{ formatOperator(log.userId) }}</td>
              <td class="py-2.5 px-4 text-[11px] font-medium whitespace-nowrap" :class="statusClass(log.status)">{{ AUDIT_STATUS_LABEL[String(log.status || '').toUpperCase()] || log.status }}</td>
              <td class="py-2.5 px-4 text-[11px] text-slate-500 max-w-md truncate" :title="log.errorMsg || log.detailsJson">{{ log.errorMsg || log.detailsJson }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive } from 'vue';
import { useDebounceFn } from '@vueuse/core';
import { toast } from 'vue-sonner';
import { accessControlApi } from '../../api/accessControl';
import { confirmAction } from '../../composables/useConfirm';
import { getErrorMessage, isImeComposing } from '../../utils/errors';
import type { AdminAuditLog, AdminUserSummary } from '../../types/authz';
import ClassificationBadge from '../common/ClassificationBadge.vue';

const AUDIT_STATUS_LABEL: Record<string, string> = {
  SUCCESS: '成功',
  DENIED: '已拒绝',
  FORBIDDEN: '权限拒绝',
  BLOCKED: '安全拦截',
  UNAUTHORIZED: '未认证',
  REVOKED: '已吊销',
  RATE_LIMITED: '已限流',
  SWITCHED: '渠道切换',
  FAILED: '失败',
};

const props = defineProps<{
  users: AdminUserSummary[];
  auditLogs: AdminAuditLog[];
}>();

const emit = defineEmits<{
  (e: 'openAssignments', u: AdminUserSummary): void;
  (e: 'queryAudit', payload: { action: string; status: string }): void;
  (e: 'refreshUsers'): void;
  (e: 'error', msg: string): void;
}>();

const filter = reactive({ action: '', status: '' });
const userNameById = computed(() => new Map(props.users.map((u) => [u.userId, u.username])));
const activeUnits = (u: AdminUserSummary) => u.roleAssignments.filter((x) => x.status === 'ACTIVE');
const shortDept = (path?: string | null) => (path ? path.split('/').filter(Boolean).pop() || path : '');
const formatOperator = (uid?: string | null) => (uid ? userNameById.value.get(uid) || uid : '-');

const statusClass = (s: string) => {
  const k = String(s || '').toUpperCase();
  if (k === 'SUCCESS') return 'text-emerald-600';
  if (k === 'SWITCHED') return 'text-blue-600';
  if (['FORBIDDEN', 'DENIED', 'BLOCKED', 'UNAUTHORIZED', 'RATE_LIMITED'].includes(k)) return 'text-amber-600';
  return 'text-rose-600';
};

const emitQuery = () => emit('queryAudit', { action: filter.action.trim(), status: filter.status });
const debouncedEmitQuery = useDebounceFn(emitQuery, 350);

const handleSearchEnter = (event: KeyboardEvent) => {
  if (isImeComposing(event)) return;
  emitQuery();
};

const handleRevoke = async (u: AdminUserSummary) => {
  const confirmed = await confirmAction({
    title: '应急停用账号',
    description: `确认应急停用并吊销员工 ${u.username} 的在线会话吗？停用后该员工将被立即强制下线。`,
    confirmText: '确认停用',
    cancelText: '取消',
    variant: 'danger',
  });
  if (!confirmed) return;
  try {
    await accessControlApi.revokeUser(u.userId, '应急离职/风控封禁');
    toast.success(`已停用并吊销员工 ${u.username} 的会话`);
    emit('refreshUsers');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '停用账号失败');
    toast.error(msg);
    emit('error', msg);
  }
};

const handleRestore = async (u: AdminUserSummary) => {
  try {
    await accessControlApi.restoreUser(u.userId);
    toast.success(`已恢复启用员工 ${u.username}`);
    emit('refreshUsers');
  } catch (err: unknown) {
    const msg = getErrorMessage(err, '恢复账号失败');
    toast.error(msg);
    emit('error', msg);
  }
};
</script>
