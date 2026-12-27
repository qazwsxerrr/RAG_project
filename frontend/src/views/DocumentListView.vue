<template>
  <div class="document-list-view h-full overflow-y-auto py-8 px-4 sm:px-8 max-w-7xl mx-auto space-y-6">
    <!-- 顶部文档统计栏 -->
    <div class="bg-white border border-slate-200/90 rounded-xl p-4 shadow-sm flex flex-wrap items-center justify-between gap-4">
      <div class="flex flex-wrap items-center divide-x divide-slate-100 text-xs">
        <div class="px-4 first:pl-0">
          <div class="text-[11px] text-slate-400 font-medium">已入库文档</div>
          <div class="mt-1 flex items-baseline gap-1.5">
            <span class="text-xl font-bold text-slate-900 font-mono">
              {{ documentStore.loading && documentStore.documents.length === 0 ? '-' : completedDocCount }}
            </span>
            <span class="text-[11px] text-slate-500">篇</span>
          </div>
        </div>

        <div class="px-4">
          <div class="text-[11px] text-slate-400 font-medium">知识切片</div>
          <div class="mt-1 flex items-baseline gap-1.5">
            <span class="text-xl font-bold text-slate-900 font-mono">
              {{ documentStore.loading && documentStore.documents.length === 0 ? '-' : totalChunkCount }}
            </span>
            <span class="text-[11px] text-slate-500">条</span>
          </div>
        </div>

        <div class="px-4">
          <div class="text-[11px] text-slate-400 font-medium">可见知识库</div>
          <div class="mt-1 flex items-baseline gap-1.5">
            <span class="text-xl font-bold text-slate-900 font-mono">
              {{ loadingKbs && accessibleKbs.length === 0 ? '-' : accessibleKbs.length }}
            </span>
            <span class="text-[11px] text-slate-500">个</span>
          </div>
        </div>
      </div>

      <!-- 右侧操作栏 -->
      <div class="flex items-center space-x-2">
        <button
          type="button"
          @click="handleRefresh"
          class="p-1.5 text-slate-400 hover:text-slate-700 hover:bg-slate-100 rounded-lg transition-colors cursor-pointer"
          title="刷新文档列表"
          aria-label="刷新文档列表"
        >
          <RefreshCw class="w-4 h-4" :class="{ 'animate-spin': documentStore.loading }" />
        </button>

        <router-link
          v-if="authStore.hasPermission(PERMISSIONS.DOC_UPLOAD)"
          to="/documents/new"
          class="px-3.5 py-1.5 bg-blue-600 hover:bg-blue-700 text-white text-xs font-medium rounded-lg transition-colors flex items-center gap-1.5 shadow-sm"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>提交文档入库</span>
        </router-link>
      </div>
    </div>

    <!-- 过滤器 -->
    <DocumentFilters
      :knowledgeBases="accessibleKbs"
      :categoryOptions="categoryOptions"
      @change="handleFilterChange"
    />

    <!-- 并行加载独立报错聚合卡片 -->
    <div
      v-if="loadErrors.length > 0"
      role="alert"
      class="p-3.5 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 flex items-center justify-between gap-3"
    >
      <div class="space-y-1">
        <p v-for="(err, idx) in loadErrors" :key="idx">{{ err }}</p>
      </div>
      <button
        type="button"
        @click="handleRefresh"
        class="px-2.5 py-1 rounded-lg bg-white border border-rose-200 text-rose-700 hover:bg-rose-50 font-medium cursor-pointer shrink-0"
      >
        重试
      </button>
    </div>

    <!-- 文档表格 (TanStack Table 内置排序与分页) -->
    <DocumentTable
      :documents="filteredDocuments"
      :filterKey="filterResetKey"
      :canDelete="authStore.hasPermission(PERMISSIONS.DOC_DELETE)"
      :loading="documentStore.loading"
      @previewDoc="handlePreviewDoc"
      @viewChunks="openChunksModal"
      @viewProgress="goToProgress"
      @reclassifyDoc="openReclassifyModal"
      @deleteDoc="handleDeleteDoc"
    />

    <!-- 切片下钻抽屉模态框 -->
    <DocumentChunksModal
      :visible="chunksModalVisible"
      :docId="selectedDocId"
      :fileName="selectedDocFileName"
      @close="chunksModalVisible = false"
    />

    <!-- Markdown 文档页内排版预览模态框 -->
    <MarkdownPreviewModal
      :visible="mdPreviewModalVisible"
      :docId="mdPreviewDocId"
      :fileName="mdPreviewFileName"
      @close="mdPreviewModalVisible = false"
    />

    <!-- 单篇文档在线改密弹窗 -->
    <ReclassifyDialog
      :visible="reclassifyModalVisible"
      :doc="reclassifyTargetDoc"
      @close="reclassifyModalVisible = false"
      @success="handleReclassifySuccess"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { useRouter } from 'vue-router';
import { Plus, RefreshCw } from 'lucide-vue-next';
import { toast } from 'vue-sonner';
import { useDocumentStore } from '@/stores/document';
import { useAuthStore, PERMISSIONS } from '@/stores/auth';
import { accessControlApi } from '@/api/accessControl';
import { confirmAction } from '@/composables/useConfirm';
import { getErrorMessage } from '@/utils/errors';
import { openDocumentPreviewWithTicket } from '@/utils/secureMedia';
import type { AccessibleKnowledgeBase, DocumentItem } from '@/types';
import DocumentFilters, { type DocumentFilterState } from '@/components/documents/DocumentFilters.vue';
import DocumentTable from '@/components/documents/DocumentTable.vue';
import DocumentChunksModal from '@/components/documents/DocumentChunksModal.vue';
import MarkdownPreviewModal from '@/components/documents/MarkdownPreviewModal.vue';
import ReclassifyDialog from '@/components/documents/ReclassifyDialog.vue';

const router = useRouter();
const documentStore = useDocumentStore();
const authStore = useAuthStore();

const accessibleKbs = ref<AccessibleKnowledgeBase[]>([]);
const loadingKbs = ref(false);
const docsError = ref('');
const kbError = ref('');

const loadErrors = computed(() => [docsError.value, kbError.value].filter(Boolean));

const activeFilters = ref<DocumentFilterState>({
  keyword: '',
  kbId: '',
  classificationLevel: '',
  category: '',
  status: '',
});

const filterResetKey = computed(() => JSON.stringify(activeFilters.value));

// 切片弹窗
const chunksModalVisible = ref(false);
const selectedDocId = ref('');
const selectedDocFileName = ref('');

// Markdown 页内预览弹窗
const mdPreviewModalVisible = ref(false);
const mdPreviewDocId = ref('');
const mdPreviewFileName = ref('');

// 调密弹窗
const reclassifyModalVisible = ref(false);
const reclassifyTargetDoc = ref<DocumentItem | null>(null);

const categoryOptions = computed(() => {
  const cats = new Set<string>();
  documentStore.documents.forEach((d: DocumentItem) => {
    if (d.category) cats.add(d.category);
  });
  return Array.from(cats);
});

const completedDocCount = computed(() => {
  return documentStore.documents.filter((d: DocumentItem) => {
    const s = (d.status || '').toLowerCase();
    return s === 'active' || s === 'completed';
  }).length;
});

const totalChunkCount = computed(() => {
  return documentStore.documents.reduce((acc, doc: DocumentItem) => acc + (doc.chunk_count ?? 0), 0);
});

const filteredDocuments = computed(() => {
  return documentStore.documents.filter((doc: DocumentItem) => {
    if (activeFilters.value.keyword) {
      const kw = activeFilters.value.keyword.toLowerCase();
      const matchName = doc.file_name.toLowerCase().includes(kw);
      const matchKb = (doc.kb_name || '').toLowerCase().includes(kw);
      const matchTags = doc.tags?.some((t: string) => t.toLowerCase().includes(kw));
      if (!matchName && !matchKb && !matchTags) return false;
    }
    if (activeFilters.value.kbId && doc.kb_id !== activeFilters.value.kbId) {
      return false;
    }
    if (activeFilters.value.classificationLevel) {
      const lvl = doc.effective_classification_level ?? doc.classification_level;
      if (String(lvl) !== activeFilters.value.classificationLevel) return false;
    }
    if (activeFilters.value.category && doc.category !== activeFilters.value.category) {
      return false;
    }
    if (activeFilters.value.status) {
      const s = (doc.status || '').toLowerCase();
      const target = activeFilters.value.status.toLowerCase();
      if (target === 'queued' && s !== 'queued') return false;
      if (target === 'completed' && !(s === 'completed' || s === 'active')) return false;
      if (target === 'running' && !(s === 'running' || s === 'process')) return false;
      if (target === 'pending_review' && s !== 'pending_review') return false;
      if (target === 'failed' && s !== 'failed') return false;
    }
    return true;
  });
});

const handleFilterChange = (filters: DocumentFilterState) => {
  activeFilters.value = filters;
};

const handlePreviewDoc = async (doc: DocumentItem) => {
  if (/\.(md|markdown)$/i.test(doc.file_name || '')) {
    mdPreviewDocId.value = doc.doc_id;
    mdPreviewFileName.value = doc.file_name;
    mdPreviewModalVisible.value = true;
    return;
  }
  await openDocumentPreviewWithTicket(doc.doc_id);
};

const loadAccessibleKbs = async () => {
  loadingKbs.value = true;
  kbError.value = '';
  try {
    accessibleKbs.value = await accessControlApi.listAccessibleKnowledgeBases('kb:retrieve');
  } catch (err: unknown) {
    console.warn('获取可见知识库目录失败:', err);
    kbError.value = getErrorMessage(err, '获取可见知识库目录失败');
  } finally {
    loadingKbs.value = false;
  }
};

const loadDocumentsSafe = async () => {
  docsError.value = '';
  try {
    await documentStore.fetchDocuments();
  } catch (err: unknown) {
    docsError.value = getErrorMessage(err, '加载文档列表失败，请点击重试');
  }
};

const handleRefresh = async () => {
  await Promise.all([loadDocumentsSafe(), loadAccessibleKbs()]);
};

const openChunksModal = (doc: DocumentItem) => {
  selectedDocId.value = doc.doc_id;
  selectedDocFileName.value = doc.file_name;
  chunksModalVisible.value = true;
};

const openReclassifyModal = (doc: DocumentItem) => {
  reclassifyTargetDoc.value = doc;
  reclassifyModalVisible.value = true;
};

const handleReclassifySuccess = () => {
  void loadDocumentsSafe();
};

const goToProgress = (doc: DocumentItem) => {
  router.push({ path: '/documents/new', query: { doc_id: doc.doc_id } });
};

const handleDeleteDoc = async (doc: DocumentItem) => {
  const confirmed = await confirmAction({
    title: '确认永久删除文档',
    description: `确定要永久删除文档《${doc.file_name}》吗？删除后无法恢复。`,
    confirmText: '确认删除',
    cancelText: '取消',
    variant: 'danger',
  });
  if (!confirmed) return;

  try {
    await documentStore.deleteDoc(doc.doc_id);
    toast.success(`已删除文档《${doc.file_name}》`);
  } catch (err: unknown) {
    toast.error(`删除失败: ${getErrorMessage(err)}`);
  }
};

onMounted(() => {
  void handleRefresh();
});
</script>
