<template>
  <div class="app-layout h-screen w-screen flex overflow-hidden text-slate-800 relative selection:bg-indigo-500 selection:text-white bg-[#FAFBFD]">
    <!-- 窄屏移动端抽屉遮罩 -->
    <div
      v-if="isMobileMenuOpen"
      @click="isMobileMenuOpen = false"
      class="fixed inset-0 bg-slate-900/35 backdrop-blur-sm z-30 lg:hidden transition-opacity"
    ></div>

    <!-- 左侧全局导航侧边栏：桌面端支持收起，窄屏(<1024px)自动转为滑动抽屉 -->
    <aside
      class="h-screen bg-white border-r border-slate-200/80 flex flex-col justify-between shrink-0 select-none z-40 transition-all duration-200 fixed inset-y-0 left-0 lg:static"
      :class="[
        isMobileMenuOpen ? 'translate-x-0 w-60 shadow-2xl' : '-translate-x-full lg:translate-x-0',
        isSidebarCollapsed ? 'lg:w-16' : 'lg:w-56'
      ]"
    >
      <div class="flex-1 flex flex-col overflow-hidden">
        <!-- 侧边栏顶部：应用品牌 -->
        <div
          class="h-14 px-3.5 flex items-center border-b border-slate-100"
          :class="isSidebarCollapsed ? 'lg:justify-center justify-between' : 'justify-between'"
        >
          <div v-show="!isSidebarCollapsed || isMobileMenuOpen" class="flex items-center space-x-2.5 min-w-0">
            <div class="w-7 h-7 rounded-lg bg-blue-600 flex items-center justify-center text-white shrink-0">
              <Layers class="w-4 h-4" />
            </div>
            <h1 class="text-sm font-bold text-slate-900 tracking-tight truncate">企业知识库</h1>
          </div>

          <!-- 桌面端折叠/展开按钮 -->
          <button
            type="button"
            @click="isSidebarCollapsed = !isSidebarCollapsed"
            class="hidden lg:flex text-slate-400 hover:text-slate-700 p-1.5 rounded-lg hover:bg-slate-100 transition-colors cursor-pointer"
            :title="isSidebarCollapsed ? '展开侧边栏' : '收起侧边栏'"
            :aria-label="isSidebarCollapsed ? '展开侧边栏' : '收起侧边栏'"
          >
            <PanelLeft class="w-4 h-4" />
          </button>

          <!-- 窄屏关闭抽屉按钮 -->
          <button
            type="button"
            @click="isMobileMenuOpen = false"
            class="lg:hidden text-slate-400 hover:text-slate-700 p-1.5 rounded-lg hover:bg-slate-100 transition-colors cursor-pointer"
            title="关闭导航"
            aria-label="关闭导航"
          >
            <X class="w-4 h-4" />
          </button>
        </div>

        <!-- 导航分组 1：功能菜单 -->
        <div class="px-2.5 pt-3 pb-1 space-y-0.5">
          <div v-show="!isSidebarCollapsed || isMobileMenuOpen" class="px-2 py-1 text-[11px] font-semibold text-slate-400">
            功能导航
          </div>

          <router-link
            to="/retrieval"
            @click="isMobileMenuOpen = false"
            class="flex items-center px-2.5 py-2 rounded-lg text-xs transition-colors"
            :class="[
              isSidebarCollapsed && !isMobileMenuOpen ? 'justify-center' : 'space-x-2.5',
              route.path === '/retrieval' ? 'bg-blue-50 text-blue-600 font-semibold' : 'text-slate-600 hover:bg-slate-100/70 hover:text-slate-900'
            ]"
            title="智能问答"
          >
            <MessageSquare class="w-4 h-4 shrink-0" />
            <span v-show="!isSidebarCollapsed || isMobileMenuOpen">智能问答</span>
          </router-link>

          <router-link
            to="/documents"
            @click="isMobileMenuOpen = false"
            class="flex items-center px-2.5 py-2 rounded-lg text-xs transition-colors"
            :class="[
              isSidebarCollapsed && !isMobileMenuOpen ? 'justify-center' : 'space-x-2.5',
              route.path === '/documents' ? 'bg-blue-50 text-blue-600 font-semibold' : 'text-slate-600 hover:bg-slate-100/70 hover:text-slate-900'
            ]"
            title="文档列表"
          >
            <FileText class="w-4 h-4 shrink-0" />
            <span v-show="!isSidebarCollapsed || isMobileMenuOpen">文档列表</span>
          </router-link>

          <router-link
            v-if="authStore.hasPermission(PERMISSIONS.DOC_UPLOAD)"
            to="/documents/new"
            @click="isMobileMenuOpen = false"
            class="flex items-center px-2.5 py-2 rounded-lg text-xs transition-colors"
            :class="[
              isSidebarCollapsed && !isMobileMenuOpen ? 'justify-center' : 'space-x-2.5',
              route.path.startsWith('/documents/new') ? 'bg-blue-50 text-blue-600 font-semibold' : 'text-slate-600 hover:bg-slate-100/70 hover:text-slate-900'
            ]"
            title="提交入库"
          >
            <Upload class="w-4 h-4 shrink-0" />
            <span v-show="!isSidebarCollapsed || isMobileMenuOpen">提交入库</span>
          </router-link>

          <router-link
            v-if="authStore.canAccessGovernance()"
            to="/access-control"
            @click="isMobileMenuOpen = false"
            class="flex items-center px-2.5 py-2 rounded-lg text-xs transition-colors"
            :class="[
              isSidebarCollapsed && !isMobileMenuOpen ? 'justify-center' : 'space-x-2.5',
              route.path === '/access-control' ? 'bg-blue-50 text-blue-600 font-semibold' : 'text-slate-600 hover:bg-slate-100/70 hover:text-slate-900'
            ]"
            title="权限治理"
          >
            <Shield class="w-4 h-4 shrink-0" />
            <span v-show="!isSidebarCollapsed || isMobileMenuOpen">权限治理</span>
          </router-link>
        </div>

        <!-- 导航分组 2：问答会话管理 -->
        <div v-if="route.path === '/retrieval' && (!isSidebarCollapsed || isMobileMenuOpen)" class="flex-1 flex flex-col min-h-0 px-2.5 pt-3">
          <div class="px-2 py-1 flex items-center justify-between text-[11px] font-semibold text-slate-400">
            <span>会话记录</span>
            <button
              type="button"
              @click="handleNewChat"
              class="text-blue-600 hover:text-blue-700 text-xs font-medium cursor-pointer"
            >
              + 新建
            </button>
          </div>

          <div class="flex-1 overflow-y-auto space-y-0.5 pt-1">
            <div
              v-for="session in chatStore.sessions"
              :key="session.id"
              @click="handleSelectSession(session.id)"
              class="group px-2.5 py-1.5 rounded-lg cursor-pointer transition-colors text-xs flex items-center justify-between gap-1"
              :class="[
                chatStore.currentSessionId === session.id
                  ? 'bg-slate-100 text-slate-900 font-medium'
                  : 'text-slate-600 hover:bg-slate-50 hover:text-slate-900'
              ]"
            >
              <input
                v-if="editingSessionId === session.id"
                :ref="setRenameInputRef"
                v-model="editingSessionTitle"
                @click.stop
                @keydown.enter.stop.prevent="commitRename(session.id, $event)"
                @keydown.esc.stop.prevent="cancelRename"
                @blur="commitRename(session.id, $event)"
                class="flex-1 min-w-0 bg-white border border-blue-400 rounded px-1.5 py-0.5 text-xs text-slate-800 outline-none select-text"
              />
              <span
                v-else
                @dblclick.stop="startRename(session.id, session.title)"
                class="truncate flex-1"
                :title="session.title"
              >
                {{ session.title }}
              </span>

              <div v-if="editingSessionId !== session.id" class="flex items-center gap-0.5 opacity-0 group-hover:opacity-100 transition-opacity shrink-0">
                <button
                  type="button"
                  @click.stop="startRename(session.id, session.title)"
                  class="text-slate-400 hover:text-blue-600 p-0.5 rounded"
                  title="重命名会话"
                  aria-label="重命名会话"
                >
                  <Pencil class="w-3 h-3" />
                </button>
                <button
                  type="button"
                  @click.stop="handleDeleteSession(session.id)"
                  class="text-slate-400 hover:text-rose-600 p-0.5 rounded"
                  title="删除会话"
                  aria-label="删除会话"
                >
                  <Trash2 class="w-3.5 h-3.5" />
                </button>
              </div>
            </div>
          </div>
        </div>

        <div v-else class="flex-1"></div>
      </div>

      <!-- 侧边栏底部：当前登录员工多维身份卡片（用户名、职级、L1-L4 密级与多部门归属） -->
      <div v-if="authStore.currentUser" class="border-t border-slate-100 bg-slate-50/60 p-3">
        <div v-if="!isSidebarCollapsed || isMobileMenuOpen" class="space-y-2">
          <div class="flex items-center justify-between gap-1.5">
            <div class="flex items-center gap-1.5 min-w-0">
              <span class="w-2 h-2 rounded-full bg-indigo-500 shrink-0"></span>
              <span class="text-xs font-bold text-slate-800 truncate">{{ authStore.currentUser.username }}</span>
            </div>
            <ClassificationBadge :level="authStore.currentUser.clearance_level" compact />
          </div>
          <div class="flex items-center justify-between gap-1.5 text-[10px] text-slate-500">
            <span class="px-1.5 py-0.5 rounded bg-indigo-50 text-indigo-600 font-medium truncate">
              {{ formatPositionLabel(authStore.currentUser.position_code) }}
            </span>
            <span class="truncate text-slate-400" :title="formatAssignmentsTooltip(authStore.currentUser.role_assignments, authStore.currentUser.roles)">
              {{ formatAssignmentsShort(authStore.currentUser.role_assignments, authStore.currentUser.roles, authStore.currentUser.position_code) }}
            </span>
          </div>
          <div class="flex items-center justify-between gap-2">
            <span
              class="text-[11px] text-slate-500 truncate"
              :title="(authStore.currentUser.dept_paths || []).join(' | ') || authStore.currentUser.dept_path"
            >
              {{ formatMultiDeptShort(authStore.currentUser.dept_paths, authStore.currentUser.dept_path) }}
            </span>
            <button
              type="button"
              @click="authStore.logout()"
              class="px-2 py-0.5 rounded text-[11px] font-medium text-slate-600 hover:text-rose-600 hover:bg-rose-50 border border-slate-200/80 hover:border-rose-200 transition-colors shrink-0 cursor-pointer"
              title="退出当前账号并切换登录身份"
            >
              切换账号
            </button>
          </div>
        </div>

        <div v-else class="flex flex-col items-center gap-2">
          <div
            class="w-7 h-7 rounded-full bg-indigo-50 text-indigo-600 text-xs font-bold flex items-center justify-center uppercase"
            :title="`${authStore.currentUser.username} (${authStore.currentUser.dept_path})`"
          >
            {{ authStore.currentUser.username.slice(0, 1) }}
          </div>
          <button
            type="button"
            @click="authStore.logout()"
            class="p-1.5 rounded-lg text-slate-400 hover:text-rose-600 hover:bg-rose-50 transition-colors cursor-pointer"
            title="切换账号"
            aria-label="切换账号"
          >
            <LogOut class="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </aside>

    <!-- 右侧主应用视窗 -->
    <main class="flex-1 min-w-0 h-screen overflow-hidden flex flex-col relative z-10">
      <SciFiBackground />

      <!-- 窄屏(<1024px)非问答页公共轻顶栏（智能问答页已在自身顶栏内嵌汉堡按钮） -->
      <div
        v-if="route.path !== '/retrieval' && route.path !== '/auth/callback'"
        class="lg:hidden h-12 px-4 bg-white border-b border-slate-200/80 flex items-center justify-between shrink-0 z-20"
      >
        <button
          type="button"
          @click="isMobileMenuOpen = true"
          class="p-1.5 -ml-1 rounded-lg text-slate-600 hover:bg-slate-100 transition-colors cursor-pointer"
          title="打开菜单"
          aria-label="打开菜单"
        >
          <Menu class="w-5 h-5" />
        </button>
        <span class="text-xs font-bold text-slate-800">{{ route.meta.title || '企业知识库' }}</span>
        <div class="w-6"></div>
      </div>

      <!-- 页面视图渲染 -->
      <div class="flex-1 h-full overflow-hidden">
        <router-view />
      </div>
    </main>

    <!-- 全局非阻塞 Toast 与可访问确认弹窗 -->
    <Toaster position="top-right" rich-colors close-button />
    <ConfirmDialog />
  </div>
</template>

<script setup lang="ts">
import { ref, provide, nextTick, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useEventListener } from '@vueuse/core';
import { Toaster, toast } from 'vue-sonner';
import 'vue-sonner/style.css';
import {
  Layers,
  PanelLeft,
  X,
  MessageSquare,
  FileText,
  Upload,
  Shield,
  Pencil,
  Trash2,
  LogOut,
  Menu,
} from 'lucide-vue-next';
import { useChatStore } from './stores/chat';
import { useAuthStore, PERMISSIONS } from './stores/auth';
import { confirmAction } from './composables/useConfirm';
import { getErrorMessage, isImeComposing } from './utils/errors';
import SciFiBackground from './components/retrieval/SciFiBackground.vue';
import ClassificationBadge from './components/common/ClassificationBadge.vue';
import ConfirmDialog from './components/ui/ConfirmDialog.vue';

const route = useRoute();
const router = useRouter();
const chatStore = useChatStore();
const authStore = useAuthStore();

const isSidebarCollapsed = ref(false);
const isMobileMenuOpen = ref(false);
provide('openMobileMenu', () => {
  isMobileMenuOpen.value = true;
});

watch(
  () => authStore.interceptAlert,
  (msg) => {
    if (msg) {
      toast.warning(msg);
    }
  }
);

useEventListener(window, 'keydown', (event: KeyboardEvent) => {
  if (event.key === 'Escape' && isMobileMenuOpen.value) {
    isMobileMenuOpen.value = false;
  }
});

const editingSessionId = ref<string>('');
const editingSessionTitle = ref<string>('');
const renameInputEl = ref<HTMLInputElement | null>(null);
let isCommittingRename = false;

const setRenameInputRef = (el: unknown) => {
  if (el instanceof HTMLInputElement) {
    renameInputEl.value = el;
  } else if (!editingSessionId.value) {
    renameInputEl.value = null;
  }
};

const POSITION_LABEL_MAP: Record<string, string> = {
  INTERN_EXT: '实习 / 外部协作',
  STAFF: '普通员工',
  SUPERVISOR: '部门主管',
  MANAGER: '部门经理',
  DIRECTOR: '总监',
  EXECUTIVE: '公司高管',
};

const ROLE_LABEL_MAP: Record<string, string> = {
  admin: '系统管理员',
  security_admin: '安全合规管理员',
  dept_manager: '部门经理',
  developer: '研发工程师',
  accountant: '财务人员',
  executive: '公司高管',
  employee: '普通员工',
};

const formatPositionLabel = (code?: string): string => {
  const key = String(code || 'STAFF').toUpperCase();
  return POSITION_LABEL_MAP[key] || key;
};

const formatAssignmentsShort = (
  units?: Array<{ role_code: string; role_name?: string; scope?: string; department_path?: string | null }>,
  roles?: string[],
  positionCode?: string
): string => {
  if (units && units.length > 0) {
    const labels = units.map((u) => {
      const deptPart = u.department_path ? u.department_path.split('/').filter(Boolean).pop() : '';
      const rolePart = u.role_name || ROLE_LABEL_MAP[u.role_code] || u.role_code;
      return deptPart ? `${deptPart}·${rolePart}` : rolePart;
    });
    return labels.slice(0, 2).join(' / ');
  }
  if (!roles || roles.length === 0) return '员工';
  const posLabel = formatPositionLabel(positionCode);
  const mapped = [...new Set(roles.map((r) => ROLE_LABEL_MAP[r] || r))];
  const filtered = mapped.filter((label) => label !== posLabel);
  return (filtered.length > 0 ? filtered : mapped).slice(0, 2).join(' · ');
};

const formatAssignmentsTooltip = (
  units?: Array<{ role_code: string; role_name?: string; scope?: string; department_path?: string | null; effective_clearance?: number }>,
  roles?: string[]
): string => {
  if (units && units.length > 0) {
    return units
      .map((u) => `${u.role_name || ROLE_LABEL_MAP[u.role_code] || u.role_code}(${u.department_path || (u.scope === 'ORG' ? '全公司' : '仅ACL')}·L${u.effective_clearance ?? '?'})`)
      .join(' | ');
  }
  if (!roles || roles.length === 0) return '员工';
  return roles.map((r) => ROLE_LABEL_MAP[r] || r).join('、');
};

const formatMultiDeptShort = (deptPaths?: string[], primary?: string): string => {
  const paths = deptPaths && deptPaths.length > 0 ? deptPaths : primary ? [primary] : [];
  if (paths.length === 0) return '无归属部门';
  const shortNames = paths.map((p) => {
    const parts = p.split('/').filter(Boolean);
    return parts[parts.length - 1] || p;
  });
  return shortNames.length > 1 ? `${shortNames[0]} 等${shortNames.length}部门` : shortNames[0];
};

const handleNewChat = () => {
  chatStore.createNewSession();
  isMobileMenuOpen.value = false;
  if (route.path !== '/retrieval') {
    router.push('/retrieval');
  }
};

const handleSelectSession = (id: string) => {
  chatStore.switchSession(id);
  isMobileMenuOpen.value = false;
  if (route.path !== '/retrieval') {
    router.push('/retrieval');
  }
};

const startRename = async (id: string, currentTitle: string) => {
  editingSessionId.value = id;
  editingSessionTitle.value = currentTitle;
  await nextTick();
  if (renameInputEl.value) {
    renameInputEl.value.focus();
    renameInputEl.value.select();
  }
};

const cancelRename = () => {
  editingSessionId.value = '';
  editingSessionTitle.value = '';
};

const commitRename = async (id: string, event?: Event) => {
  if (event instanceof KeyboardEvent && isImeComposing(event)) {
    return;
  }
  if (isCommittingRename || editingSessionId.value !== id) return;
  isCommittingRename = true;
  const domVal =
    event?.target instanceof HTMLInputElement
      ? event.target.value
      : renameInputEl.value?.value;
  const nextTitle = (domVal ?? editingSessionTitle.value).trim();
  cancelRename();
  try {
    if (!nextTitle) return;
    await chatStore.renameSession(id, nextTitle);
  } catch (err: unknown) {
    toast.error(`重命名会话失败: ${getErrorMessage(err)}`);
  } finally {
    isCommittingRename = false;
  }
};

const handleDeleteSession = async (id: string) => {
  const confirmed = await confirmAction({
    title: '删除会话',
    description: '确认删除此问答会话吗？删除后该会话的历史记录将被永久移除。',
    confirmText: '确认删除',
    cancelText: '取消',
    variant: 'danger',
  });
  if (!confirmed) return;
  try {
    await chatStore.deleteSession(id);
  } catch (err: unknown) {
    toast.error(`删除会话失败: ${getErrorMessage(err)}`);
  }
};
</script>
