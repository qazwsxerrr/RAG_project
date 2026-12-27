<template>
  <div class="document-upload-view h-full overflow-y-auto py-6 px-4 sm:px-8 max-w-7xl mx-auto space-y-5">
    <!-- 顶部状态栏与操作导航 -->
    <div class="flex flex-wrap items-center justify-between gap-3 pb-2 border-b border-slate-200/80">
      <div class="flex items-center space-x-3">
        <!-- 返回文档大盘按钮 -->
        <router-link
          to="/documents"
          class="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-slate-200/80 bg-white hover:bg-slate-50 text-slate-700 text-xs font-medium transition-all shadow-sm cursor-pointer"
        >
          <ChevronLeft class="w-3.5 h-3.5" :stroke-width="2.5" />
          <span>返回</span>
        </router-link>

        <!-- 当前文件标题 -->
        <h2 class="text-sm sm:text-base font-bold text-slate-900 tracking-tight truncate max-w-xs sm:max-w-md">
          {{ (currentDocId && !showFormAgain) ? (currentFileName || '文档处理进度') : '提交文档入库' }}
        </h2>

        <!-- 状态胶囊徽标 (动态联动当前最新执行状态) -->
        <span
          v-if="currentDocId && !showFormAgain"
          class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-medium transition-all"
          :class="[
            currentStatus === 'queued' ? 'bg-amber-50 text-amber-700 border border-amber-200/70' :
            currentStatus === 'pending_review' ? 'bg-purple-50 text-purple-700 border border-purple-200/70' :
            currentStatus === 'duplicate_warning' ? 'bg-orange-50 text-orange-700 border border-orange-200/70' :
            currentStatus === 'completed' || currentStatus === 'active' ? 'bg-emerald-50 text-emerald-700 border border-emerald-200/70' :
            currentStatus === 'failed' ? 'bg-rose-50 text-rose-700 border border-rose-200/70' :
            currentStatus === 'cancelled' ? 'bg-slate-100 text-slate-600 border border-slate-200' :
            'bg-blue-50 text-blue-700 border border-blue-200/70'
          ]"
        >
          <span
            class="w-1.5 h-1.5 rounded-full"
            :class="[
              currentStatus === 'queued' ? 'bg-amber-500 animate-pulse' :
              currentStatus === 'pending_review' ? 'bg-purple-500 animate-ping' :
              currentStatus === 'duplicate_warning' ? 'bg-orange-500 animate-pulse' :
              currentStatus === 'completed' || currentStatus === 'active' ? 'bg-emerald-600' :
              currentStatus === 'failed' ? 'bg-rose-600' :
              currentStatus === 'cancelled' ? 'bg-slate-400' :
              'bg-blue-600 animate-pulse'
            ]"
          ></span>
          <span>
            {{
              currentStatus === 'queued' ? '排队中' :
              currentStatus === 'pending_review' ? '待审核' :
              currentStatus === 'duplicate_warning' ? '待处理重复' :
              currentStatus === 'completed' || currentStatus === 'active' ? '已完成' :
              currentStatus === 'failed' ? '异常' :
              currentStatus === 'cancelled' ? '已取消' : '处理中'
            }}
          </span>
        </span>

        <!-- 文档 ID 胶囊卡片 -->
        <div
          v-if="currentDocId && !showFormAgain"
          class="hidden md:inline-flex items-center gap-1 px-2 py-0.5 rounded-lg bg-slate-100 border border-slate-200/70 text-[11px] font-mono text-slate-600"
        >
          <span>UID {{ currentDocId.slice(0, 8) }}...</span>
          <button
            type="button"
            @click="copyDocId"
            aria-label="复制完整文档 ID"
            class="text-slate-400 hover:text-slate-700 cursor-pointer p-0.5"
            title="复制完整文档 ID"
          >
            <Check v-if="copied" class="w-3 h-3 text-emerald-600" />
            <Copy v-else class="w-3 h-3" />
          </button>
          <span v-if="copied" class="text-emerald-600 font-sans text-[10px]">已复制</span>
        </div>
      </div>

      <!-- 右侧快速操作按钮组 -->
      <div class="flex items-center space-x-2">
        <div
          v-if="authStore.currentUser && authStore.hasPermission(PERMISSIONS.DOC_UPLOAD)"
          class="hidden sm:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-50 border border-slate-200/80 text-[11px] text-slate-600"
        >
          <span>可上传库 {{ loadingKbs ? '-' : uploadableKbs.length }} 个</span>
          <span class="text-slate-300">|</span>
          <span>密级上限</span>
          <ClassificationBadge :level="authStore.currentUser.clearance_level" />
        </div>

        <button
          v-if="currentDocId && !showFormAgain && authStore.hasPermission(PERMISSIONS.DOC_UPLOAD)"
          type="button"
          @click="showFormAgain = true"
          class="px-3 py-1.5 bg-blue-600 hover:bg-blue-700 text-white rounded-xl text-xs font-medium shadow-sm flex items-center gap-1.5 transition-colors cursor-pointer"
        >
          <Plus class="w-3.5 h-3.5" :stroke-width="2.5" />
          <span>录入新文件</span>
        </button>

        <button
          v-if="showFormAgain && currentDocId"
          type="button"
          @click="showFormAgain = false"
          class="px-3 py-1.5 bg-white hover:bg-slate-50 border border-slate-200/80 text-slate-700 rounded-xl text-xs font-medium shadow-sm flex items-center gap-1.5 transition-colors cursor-pointer"
        >
          <span>查看处理进度</span>
          <ArrowRight class="w-3.5 h-3.5" />
        </button>
      </div>
    </div>

    <!-- 上传表单卡片 (仅具备 doc:upload 权限时渲染) -->
    <DocumentForm
      v-if="(!currentDocId || showFormAgain) && authStore.hasPermission(PERMISSIONS.DOC_UPLOAD)"
      :uploadableKbs="uploadableKbs"
      :loadingKbs="loadingKbs"
      :kbLoadError="kbLoadError"
      @retryLoadKbs="loadUploadableKbs"
      @submitted="handleSubmitted"
    />

    <!-- 无上传权限且未指定 doc_id 时的安全兜底提示 -->
    <div
      v-else-if="!currentDocId && !authStore.hasPermission(PERMISSIONS.DOC_UPLOAD)"
      class="bg-white border border-slate-200 rounded-2xl p-10 text-center space-y-3 max-w-lg mx-auto"
    >
      <div class="text-sm font-bold text-slate-800">暂无文档上传权限</div>
      <p class="text-xs text-slate-500">当前账号仅支持查阅与检索知识文档，如需上传新文档请联系管理员开通权限。</p>
      <router-link
        to="/documents"
        class="inline-flex items-center gap-1 px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white text-xs font-medium rounded-xl transition-colors"
      >
        返回文档列表
      </router-link>
    </div>

    <!-- 关键流转节点监控看板与实时控制台 -->
    <div v-if="currentDocId && !showFormAgain" class="space-y-5">
      <PipelineSteps
        ref="pipelineStepsRef"
        :docId="currentDocId"
        :fileName="currentFileName"
        :autoConnect="true"
        @statusChange="handleStatusChange"
        @fileNameChange="handleFileNameChange"
        @reviewRequired="handleReviewRequired"
        @reviewCompleted="handleReviewCompleted"
        @duplicateWarning="handleDuplicateWarning"
        @completed="handleCompleted"
        @failed="handleFailed"
      />
    </div>

    <!-- 第 7 步表格人工审核模态框 -->
    <ReviewDialog
      :visible="reviewModalVisible"
      :docId="currentDocId"
      :items="pendingReviews"
      :initialIndex="reviewInitialIndex"
      :submitting="reviewSubmitting"
      @confirm="handleReviewConfirm"
      @close="reviewModalVisible = false"
    />

    <!-- 第 11 步防重冲突预警决策模态框 -->
    <DuplicateDialog
      :visible="duplicateModalVisible"
      :docId="currentDocId"
      :fileName="currentFileName"
      :matchedDocId="matchedDocId"
      @resolved="handleDuplicateResolved"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, watch, onMounted } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useClipboard } from '@vueuse/core';
import { toast } from 'vue-sonner';
import { ArrowRight, Check, ChevronLeft, Copy, Plus } from 'lucide-vue-next';
import DocumentForm from '@/components/documents/DocumentForm.vue';
import PipelineSteps from '@/components/documents/PipelineSteps.vue';
import ReviewDialog, { type ReviewConfirmPayloadItem } from '@/components/documents/ReviewDialog.vue';
import DuplicateDialog from '@/components/documents/DuplicateDialog.vue';
import ClassificationBadge from '@/components/common/ClassificationBadge.vue';
import type { AccessibleKnowledgeBase, ReviewItem } from '@/types';
import { documentsApi } from '@/api/documents';
import { accessControlApi } from '@/api/accessControl';
import { useAuthStore, PERMISSIONS } from '@/stores/auth';
import { getErrorMessage } from '@/utils/errors';

const route = useRoute();
const router = useRouter();
const authStore = useAuthStore();
const pipelineStepsRef = ref<InstanceType<typeof PipelineSteps> | null>(null);
const uploadableKbs = ref<AccessibleKnowledgeBase[]>([]);
const loadingKbs = ref<boolean>(false);
const kbLoadError = ref<string>('');

const loadUploadableKbs = async () => {
  if (!authStore.hasPermission(PERMISSIONS.DOC_UPLOAD)) {
    uploadableKbs.value = [];
    return;
  }
  loadingKbs.value = true;
  kbLoadError.value = '';
  try {
    const kbs = await accessControlApi.listAccessibleKnowledgeBases('doc:upload');
    uploadableKbs.value = kbs.filter((k) => k.can_upload);
  } catch (err: unknown) {
    uploadableKbs.value = [];
    kbLoadError.value = getErrorMessage(err, '加载可上传知识库失败');
  } finally {
    loadingKbs.value = false;
  }
};

onMounted(() => {
  void loadUploadableKbs();
});

const currentDocId = ref<string>('');
const currentFileName = ref<string>('');
const currentStatus = ref<string>('running');
const showFormAgain = ref<boolean>(false);

const { copy: copyText, copied, isSupported: clipboardSupported } = useClipboard({
  legacy: true,
  copiedDuring: 2000,
});

const handleStatusChange = (status: string) => {
  currentStatus.value = status;
};

const handleFileNameChange = (fileName: string) => {
  if (fileName) {
    currentFileName.value = fileName;
  }
};

// 审核模态框状态
const reviewModalVisible = ref(false);
const reviewSubmitting = ref(false);
const pendingReviews = ref<ReviewItem[]>([]);
const reviewInitialIndex = ref<number>(0);

// 防重模态框状态
const duplicateModalVisible = ref(false);
const matchedDocId = ref<string | undefined>(undefined);

const copyDocId = async () => {
  if (!currentDocId.value) return;
  if (!clipboardSupported.value) {
    toast.error('当前浏览器环境不支持剪贴板复制');
    return;
  }
  try {
    await copyText(currentDocId.value);
  } catch (err: unknown) {
    toast.error(`复制失败: ${getErrorMessage(err, '请手动复制文档 ID')}`);
  }
};

const handleSubmitted = (docId: string, fileName: string) => {
  currentDocId.value = docId;
  currentFileName.value = fileName;
  currentStatus.value = 'queued';
  showFormAgain.value = false;
  router.replace({ path: '/documents/new', query: { doc_id: docId } });
};

const handleReviewRequired = (items: ReviewItem[], initialIndex: number = 0) => {
  pendingReviews.value = items;
  reviewInitialIndex.value = initialIndex || 0;
  reviewModalVisible.value = true;
};

const handleReviewCompleted = () => {
  reviewModalVisible.value = false;
};

const handleReviewConfirm = async (itemsPayload: ReviewConfirmPayloadItem[]) => {
  if (reviewSubmitting.value) return;
  reviewSubmitting.value = true;
  try {
    await documentsApi.submitReview(currentDocId.value, itemsPayload);
    reviewModalVisible.value = false;
    toast.success('审核已确认，继续完成入库');
    // SSE 在线时直接接收后续进度事件，避免立刻断连重拉快照；仅在未建连时兜底重连
    if (!pipelineStepsRef.value?.isStreamConnected?.()) {
      void pipelineStepsRef.value?.reconnect();
    }
  } catch (err: unknown) {
    toast.error(`审核提交失败: ${getErrorMessage(err, '请稍后重试')}`);
  } finally {
    reviewSubmitting.value = false;
  }
};

const handleDuplicateWarning = (oldId?: string) => {
  matchedDocId.value = oldId;
  duplicateModalVisible.value = true;
};

const handleDuplicateResolved = (action: 'overwrite' | 'create_new' | 'cancel') => {
  duplicateModalVisible.value = false;
  if (action === 'cancel') {
    currentStatus.value = 'cancelled';
  } else {
    void pipelineStepsRef.value?.reconnect();
  }
};

const handleCompleted = () => {
  currentStatus.value = 'completed';
};

const handleFailed = () => {
  currentStatus.value = 'failed';
};

// 监听路由 Query 参数变化：从带 doc_id 的进度页点击左侧“提交入库”切回 /documents/new 时重置为上传表单
watch(
  () => route.query.doc_id,
  (newDocId) => {
    const qDocId = typeof newDocId === 'string' ? newDocId.trim() : '';
    if (!qDocId) {
      currentDocId.value = '';
      currentFileName.value = '';
      currentStatus.value = 'running';
      showFormAgain.value = false;
      reviewModalVisible.value = false;
      duplicateModalVisible.value = false;
      pendingReviews.value = [];
      matchedDocId.value = undefined;
      return;
    }
    if (qDocId !== currentDocId.value) {
      currentDocId.value = qDocId;
      currentFileName.value = '';
      currentStatus.value = 'running';
      showFormAgain.value = false;
      reviewModalVisible.value = false;
      duplicateModalVisible.value = false;
      pendingReviews.value = [];
      matchedDocId.value = undefined;
    }
  },
  { immediate: true }
);
</script>
