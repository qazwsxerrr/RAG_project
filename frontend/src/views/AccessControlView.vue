<template>
  <div class="access-control-view h-full overflow-y-auto py-6 px-4 sm:px-8 max-w-7xl mx-auto space-y-6">
    <div class="bg-white border border-slate-200/90 rounded-2xl p-5 shadow-sm flex flex-wrap items-center justify-between gap-4">
      <h1 class="text-base font-bold text-slate-900 tracking-tight">知识库权限治理中心</h1>
      <button
        type="button"
        @click="refreshAll"
        :disabled="loading"
        class="px-3.5 py-2 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 text-xs font-medium text-slate-700 cursor-pointer disabled:opacity-50"
      >
        {{ loading ? '刷新中...' : '刷新数据' }}
      </button>
    </div>

    <div v-if="globalError" class="p-3.5 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700">{{ globalError }}</div>

    <div v-if="tabs.length > 1" class="flex flex-wrap items-center gap-2 border-b border-slate-200 pb-2 text-xs font-medium">
      <button
        v-for="t in tabs"
        :key="t.key"
        type="button"
        @click="activeTab = t.key"
        class="px-4 py-2 rounded-xl transition-colors cursor-pointer"
        :class="activeTab === t.key ? 'bg-slate-900 text-white shadow-sm' : 'bg-white text-slate-600 hover:bg-slate-100 border border-slate-200'"
      >
        {{ t.label }}
      </button>
    </div>

    <KnowledgeBasePanel
      v-if="activeTab === 'kbs'"
      :knowledgeBases="knowledgeBases"
      :departments="departments"
      :canManageKb="canManageKb"
      :canManageAllOrg="canManageAllOrg"
      @openAcl="openAclDrawer"
      @changed="refreshAfterPolicyChange"
      @error="(msg) => (globalError = msg)"
    />

    <div v-if="activeTab === 'policy' && isSystemAdmin" class="space-y-6">
      <RoleTemplatePanel :roles="roles" @changed="refreshAfterPolicyChange" />
      <PositionLevelPanel :positions="positions" @changed="refreshAfterPolicyChange" />
      <div class="bg-white border border-slate-200 rounded-2xl p-5 shadow-sm space-y-3">
        <div class="flex items-center justify-between">
          <h3 class="text-sm font-bold text-slate-900">企业部门目录</h3>
          <span class="text-xs text-slate-400">共 {{ departments.length }} 个部门</span>
        </div>
        <div class="flex flex-wrap gap-2 text-xs">
          <span v-for="d in departments" :key="d.id" class="px-2.5 py-1 rounded-lg bg-slate-100 text-slate-700 font-mono">
            {{ d.name }} · {{ d.path }}
          </span>
        </div>
      </div>
    </div>

    <UsersAndAuditPanel
      v-if="activeTab === 'audit' && isSystemAdmin"
      :users="users"
      :auditLogs="auditLogs"
      @openAssignments="openAssignmentDrawer"
      @queryAudit="loadAuditLogs"
      @refreshUsers="refreshAll"
      @error="(msg) => (globalError = msg)"
    />

    <KnowledgeBaseAclDrawer
      :visible="aclDrawerVisible"
      :knowledgeBase="selectedKb"
      :departments="departments"
      :users="userDirectory"
      :roles="roles"
      @close="aclDrawerVisible = false"
      @changed="refreshAfterPolicyChange"
    />

    <UserAssignmentDrawer
      :visible="assignDrawerVisible"
      :targetUser="selectedAssignUser"
      :departments="departments"
      :roles="roles"
      @close="assignDrawerVisible = false"
      @changed="refreshAfterPolicyChange"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { accessControlApi } from '../api/accessControl';
import { PERMISSIONS, useAuthStore } from '../stores/auth';
import { getErrorMessage } from '../utils/errors';
import type {
  AdminAuditLog,
  AdminDepartment,
  AdminKnowledgeBase,
  AdminPosition,
  AdminRole,
  AdminUserDirectoryItem,
  AdminUserSummary,
} from '../types/authz';
import KnowledgeBaseAclDrawer from '../components/access/KnowledgeBaseAclDrawer.vue';
import KnowledgeBasePanel from '../components/access/KnowledgeBasePanel.vue';
import PositionLevelPanel from '../components/access/PositionLevelPanel.vue';
import RoleTemplatePanel from '../components/access/RoleTemplatePanel.vue';
import UserAssignmentDrawer from '../components/access/UserAssignmentDrawer.vue';
import UsersAndAuditPanel from '../components/access/UsersAndAuditPanel.vue';

type GovernanceTabKey = 'kbs' | 'policy' | 'audit';

const authStore = useAuthStore();
const isSystemAdmin = computed(() => authStore.hasPermission(PERMISSIONS.SYSTEM_ADMIN));
const canManageKb = computed(() => authStore.hasPermission(PERMISSIONS.KB_MANAGE));
const canManageAllOrg = computed(() => authStore.isOrgWideKbOperator());

const tabs = computed<Array<{ key: GovernanceTabKey; label: string }>>(() => {
  const list: Array<{ key: GovernanceTabKey; label: string }> = [{ key: 'kbs', label: '知识库与 ACL' }];
  if (isSystemAdmin.value) {
    list.push({ key: 'policy', label: '角色与密级' }, { key: 'audit', label: '员工分配与审计' });
  }
  return list;
});

const activeTab = ref<GovernanceTabKey>('kbs');
const loading = ref(false);
const globalError = ref('');

const departments = ref<AdminDepartment[]>([]);
const positions = ref<AdminPosition[]>([]);
const roles = ref<AdminRole[]>([]);
const users = ref<AdminUserSummary[]>([]);
const userDirectory = ref<AdminUserDirectoryItem[]>([]);
const knowledgeBases = ref<AdminKnowledgeBase[]>([]);
const auditLogs = ref<AdminAuditLog[]>([]);

const aclDrawerVisible = ref(false);
const selectedKb = ref<AdminKnowledgeBase | null>(null);
const assignDrawerVisible = ref(false);
const selectedAssignUser = ref<AdminUserSummary | null>(null);

const lastAuditQuery = ref({ action: '', status: '' });
let refreshSeq = 0;
let auditSeq = 0;

const loadAuditLogs = async (query = lastAuditQuery.value) => {
  lastAuditQuery.value = query;
  const seq = ++auditSeq;
  if (!isSystemAdmin.value) {
    auditLogs.value = [];
    return;
  }
  try {
    const logs = await accessControlApi.listAuditLogs({
      action: query.action || undefined,
      status: query.status || undefined,
      limit: 100,
    });
    if (seq !== auditSeq) return;
    auditLogs.value = logs;
  } catch (err: unknown) {
    if (seq !== auditSeq) return;
    globalError.value = getErrorMessage(err, '加载审计日志失败');
  }
};

const refreshAll = async () => {
  const seq = ++refreshSeq;
  loading.value = true;
  globalError.value = '';
  try {
    const [depts, roleList, directoryList, userList, kbList, posList] = await Promise.all([
      accessControlApi.listDepartments(),
      accessControlApi.listRoles(),
      accessControlApi.listUserDirectory(),
      isSystemAdmin.value ? accessControlApi.listUsers() : Promise.resolve<AdminUserSummary[]>([]),
      accessControlApi.listKnowledgeBases(),
      isSystemAdmin.value ? accessControlApi.listPositions() : Promise.resolve<AdminPosition[]>([]),
    ]);
    if (seq !== refreshSeq) return;

    departments.value = depts;
    roles.value = roleList;
    userDirectory.value = directoryList;
    users.value = userList;
    knowledgeBases.value = kbList;
    positions.value = posList;

    if (selectedKb.value) {
      const updatedKb = kbList.find((kb) => kb.id === selectedKb.value?.id) || null;
      selectedKb.value = updatedKb;
      if (!updatedKb) {
        aclDrawerVisible.value = false;
      }
    }

    if (selectedAssignUser.value) {
      const updatedUser =
        userList.find((u) => u.userId === selectedAssignUser.value?.userId) || null;
      selectedAssignUser.value = updatedUser;
      if (!updatedUser) {
        assignDrawerVisible.value = false;
      }
    }

    if (isSystemAdmin.value) {
      await loadAuditLogs();
    } else {
      auditLogs.value = [];
      if (activeTab.value !== 'kbs') activeTab.value = 'kbs';
    }
  } catch (err: unknown) {
    if (seq !== refreshSeq) return;
    globalError.value = getErrorMessage(err, '加载治理数据失败');
  } finally {
    if (seq === refreshSeq) {
      loading.value = false;
    }
  }
};

const refreshAfterPolicyChange = async () => {
  try {
    await authStore.refreshToken();
  } catch (err: unknown) {
    console.warn('[AccessControl] 策略变更后预刷新业务令牌失败:', getErrorMessage(err));
  }
  await refreshAll();
};

const openAclDrawer = (kb: AdminKnowledgeBase) => {
  selectedKb.value = kb;
  aclDrawerVisible.value = true;
};

const openAssignmentDrawer = (u: AdminUserSummary) => {
  selectedAssignUser.value = u;
  assignDrawerVisible.value = true;
};

onMounted(() => {
  void refreshAll();
});
</script>
