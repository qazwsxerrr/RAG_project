<template>
  <div class="pipeline-container space-y-5">
    <!-- 主卡片：文档处理进度轴 -->
    <PipelineTimeline
      :docId="docId"
      :fileName="fileName"
      :steps="steps"
      :overallStatus="overallStatus"
      :currentStepIndex="currentStepIndex"
      :currentStepName="currentStepName"
      :currentStatusText="currentStatusText"
      :isReconnecting="isReconnecting"
      :isRetrying="isRetrying"
      :errorMessage="errorMessage"
      :currentFailedDetail="currentFailedDetail"
      :snapshotError="snapshotError"
      :matchedDocId="matchedDocId"
      @reconnect="reconnect"
      @retryCurrentStep="handleRetryCurrentStep"
      @duplicateWarning="handleDuplicateWarning"
    />

    <!-- 底部双栏监控面板 -->
    <div class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <div class="lg:col-span-7">
        <PipelineMultimodalPanel
          :overallStatus="overallStatus"
          :currentStepIndex="currentStepIndex"
          :isRetrying="isRetrying"
          :errorMessage="errorMessage"
          :currentFailedDetail="currentFailedDetail"
          :pendingReviews="pendingReviews"
          :matchedDocId="matchedDocId"
          :getThumbUrl="getReviewThumbUrl"
          :getThumbError="getReviewThumbError"
          @reviewRequired="handleReviewRequired"
          @duplicateWarning="handleDuplicateWarning"
          @retryCurrentStep="handleRetryCurrentStep"
          @retryThumb="retryReviewThumb"
        />
      </div>

      <div class="lg:col-span-5">
        <PipelineLogConsole :logs="consoleLogs" @clear="clearLogs" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import type { ReviewItem } from '@/types';
import { usePipelineMonitor } from '@/composables/usePipelineMonitor';
import PipelineTimeline from '@/components/documents/pipeline/PipelineTimeline.vue';
import PipelineMultimodalPanel from '@/components/documents/pipeline/PipelineMultimodalPanel.vue';
import PipelineLogConsole from '@/components/documents/pipeline/PipelineLogConsole.vue';

const props = defineProps<{
  docId: string;
  fileName?: string;
  autoConnect?: boolean;
}>();

const emit = defineEmits<{
  (e: 'reviewRequired', items: ReviewItem[], initialIndex?: number): void;
  (e: 'reviewCompleted'): void;
  (e: 'duplicateWarning', matchedDocId?: string): void;
  (e: 'completed', docId: string): void;
  (e: 'failed', error: string): void;
  (e: 'statusChange', status: string): void;
  (e: 'fileNameChange', fileName: string): void;
}>();

const {
  steps,
  overallStatus,
  currentStepIndex,
  currentStepName,
  currentFailedDetail,
  currentStatusText,
  isReconnecting,
  isRetrying,
  errorMessage,
  snapshotError,
  pendingReviews,
  matchedDocId,
  consoleLogs,
  getReviewThumbUrl,
  getReviewThumbError,
  retryReviewThumb,
  clearLogs,
  syncFromSnapshot,
  reconnect,
  handleRetryCurrentStep,
  isStreamConnected,
} = usePipelineMonitor(() => props.docId, {
  autoConnect: () => props.autoConnect,
  callbacks: {
    onReviewRequired: (items, initialIndex) => emit('reviewRequired', items, initialIndex),
    onReviewCompleted: () => emit('reviewCompleted'),
    onDuplicateWarning: (id) => emit('duplicateWarning', id),
    onCompleted: (id) => emit('completed', id),
    onFailed: (err) => emit('failed', err),
    onStatusChange: (status) => emit('statusChange', status),
    onFileNameChange: (name) => emit('fileNameChange', name),
  },
});

const handleReviewRequired = (items: ReviewItem[], initialIndex?: number) => {
  emit('reviewRequired', items, initialIndex);
};

const handleDuplicateWarning = (id?: string) => {
  emit('duplicateWarning', id);
};

defineExpose({
  reconnect,
  syncFromSnapshot,
  handleRetryCurrentStep,
  isStreamConnected,
});
</script>
