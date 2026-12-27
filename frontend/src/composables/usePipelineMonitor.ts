import { ref, computed, watch, onUnmounted, toValue, type MaybeRefOrGetter } from 'vue';
import type { PipelineStep, PipelineStepStatus, ReviewItem } from '@/types';
import { DEFAULT_PIPELINE_STEPS } from '@/types';
import { documentsApi, type ManagedPipelineStream, type PipelineEventPayload } from '@/api/documents';
import { getErrorMessage } from '@/utils/errors';
import { createSecureBlobCache } from '@/utils/secureMedia';

export interface ConsoleLog { id: string; time: string; tag: string; tagClass: string; message: string; }

export interface PipelineMonitorCallbacks {
  onReviewRequired?: (items: ReviewItem[], initialIndex?: number) => void;
  onReviewCompleted?: () => void;
  onDuplicateWarning?: (matchedDocId?: string) => void;
  onCompleted?: (docId: string) => void;
  onFailed?: (error: string) => void;
  onStatusChange?: (status: string) => void;
  onFileNameChange?: (fileName: string) => void;
}

export interface UsePipelineMonitorOptions {
  autoConnect?: MaybeRefOrGetter<boolean | undefined>;
  callbacks?: PipelineMonitorCallbacks;
}

type StatePayload = Pick<
  PipelineEventPayload,
  'overall_status' | 'current_step_index' | 'matched_doc_id' | 'steps' | 'error' | 'pending_reviews' | 'is_duplicate_warning'
>;

const SNAPSHOT_STATUS_LABELS: Record<string, string> = {
  completed: '已完成', active: '已完成', queued: '排队中', running: '处理中',
  pending_review: '待人工审核', duplicate_warning: '待确认相似文档', failed: '异常', cancelled: '已取消',
};

const STEP_STATUS_MAP: Record<string, PipelineStepStatus> = {
  completed: 'finish', finish: 'finish', skipped: 'skipped',
  running: 'process', process: 'process', pending_review: 'process',
  duplicate_warning: 'warning', warning: 'warning', failed: 'error', error: 'error',
};

const OVERALL_STATUS_TEXT: Record<string, string> = {
  wait: '待启动', queued: '排队等待处理...', pending: '排队等待处理...',
  pending_review: '等待人工审核', duplicate_warning: '相似文档待确认',
  completed: '入库完成', cancelled: '已取消入库',
};

const TERMINAL_STATUSES = new Set(['completed', 'active', 'failed', 'cancelled']);
const normalizeStatus = (status?: string): PipelineStepStatus => (status ? STEP_STATUS_MAP[status] ?? 'wait' : 'wait');
const isTerminalStatus = (status?: string): boolean => Boolean(status && TERMINAL_STATUSES.has(status));
const resolveStepIndex = (data: PipelineEventPayload, fallback: number): number =>
  typeof data.step_index === 'number' ? data.step_index : typeof data.step === 'number' ? data.step : fallback;

export function usePipelineMonitor(
  docIdSource: MaybeRefOrGetter<string>,
  options: UsePipelineMonitorOptions = {}
) {
  const callbacks = options.callbacks ?? {};
  const steps = ref<PipelineStep[]>(structuredClone(DEFAULT_PIPELINE_STEPS));
  const overallStatus = ref<string>('wait');
  const currentStepIndex = ref<number>(1);
  const isReconnecting = ref<boolean>(false);
  const isRetrying = ref<boolean>(false);
  const errorMessage = ref<string>('');
  const snapshotError = ref<string>('');
  const pendingReviews = ref<ReviewItem[]>([]);
  const matchedDocId = ref<string | undefined>(undefined);
  const consoleLogs = ref<ConsoleLog[]>([]);

  const reviewThumbCache = createSecureBlobCache();
  let eventSource: ManagedPipelineStream | null = null;
  let lifecycleSeq = 0;
  let isUnmounted = false;
  let reconnectCooldownTimer: ReturnType<typeof setTimeout> | null = null;
  let retryCooldownTimer: ReturnType<typeof setTimeout> | null = null;

  const isActive = (seq: number, expectedDocId: string): boolean =>
    !isUnmounted && seq === lifecycleSeq && toValue(docIdSource) === expectedDocId;

  const currentStepName = computed(() => steps.value.find((s) => s.index === currentStepIndex.value)?.name || '');
  const currentFailedDetail = computed(() => steps.value.find((s) => s.index === currentStepIndex.value)?.detail || '');
  const currentStatusText = computed(() => {
    if (overallStatus.value === 'running') return `第 ${currentStepIndex.value} 步处理中...`;
    if (overallStatus.value === 'failed') {
      return String(errorMessage.value).includes('FORMAT_INVALID') ? '格式校验未通过（请整理后重传）' : '处理异常';
    }
    return OVERALL_STATUS_TEXT[overallStatus.value] ?? overallStatus.value;
  });

  const clearTimer = (t: ReturnType<typeof setTimeout> | null): null => { if (t !== null) clearTimeout(t); return null; };
  const closeStream = () => { if (eventSource) { eventSource.close(); eventSource = null; } };
  const clearLogs = () => { consoleLogs.value = []; };
  const getSkippedReviewDetail = (): string => (pendingReviews.value.length > 0 ? '已跳过人工审核' : '无图表项，无需审核');

  const addLog = (tag: string, tagClass: string, message: string) => {
    const d = new Date();
    const pad = (n: number) => n.toString().padStart(2, '0');
    consoleLogs.value.push({
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      time: `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`,
      tag, tagClass, message,
    });
    if (consoleLogs.value.length > 100) consoleLogs.value.shift();
  };

  const setStepStatus = (index: number, status: PipelineStepStatus, detail?: string) => {
    const step = steps.value.find((s) => s.index === index);
    if (!step) return;
    step.status = status;
    const defaultDetails: Partial<Record<PipelineStepStatus, string>> = {
      process: `正在执行：${step.name}...`, finish: '已完成', skipped: '已跳过人工审核', wait: '',
    };
    if (detail !== undefined) step.detail = detail;
    else if (defaultDetails[status] !== undefined) step.detail = defaultDetails[status];
  };

  const applySkippedStepNormalization = (docStatus?: string) => {
    if (docStatus === 'completed' || docStatus === 'active' || currentStepIndex.value >= 8) {
      const step7 = steps.value.find((s) => s.index === 7);
      if (step7 && (step7.status === 'wait' || step7.status === 'skipped')) {
        setStepStatus(7, 'skipped', getSkippedReviewDetail());
      }
    }
  };

  const applyStatePayload = (payload: StatePayload, replaceEmptyReviews: boolean) => {
    if (payload.overall_status) overallStatus.value = payload.overall_status;
    if (payload.current_step_index) currentStepIndex.value = payload.current_step_index;
    if (payload.matched_doc_id) matchedDocId.value = payload.matched_doc_id;
    if (Array.isArray(payload.steps)) {
      for (const s of payload.steps) {
        const idx = s.step_index ?? s.index;
        const st = normalizeStatus(s.status);
        const detail = s.error || s.detail;
        setStepStatus(idx, st, detail);
        if (st === 'error' && detail) errorMessage.value = detail;
      }
    }
    if (payload.overall_status === 'failed' && !errorMessage.value && payload.error) {
      errorMessage.value = payload.error;
    }
    if (Array.isArray(payload.pending_reviews)) pendingReviews.value = payload.pending_reviews;
    else if (replaceEmptyReviews) pendingReviews.value = [];
    applySkippedStepNormalization(payload.overall_status);
    if (payload.overall_status === 'duplicate_warning' || payload.is_duplicate_warning) {
      overallStatus.value = 'duplicate_warning';
      callbacks.onDuplicateWarning?.(payload.matched_doc_id);
    }
  };

  const markPriorStepsCompleted = (upToIndex: number, includeBoundary: boolean) => {
    const end = includeBoundary ? upToIndex : upToIndex - 1;
    for (let i = 1; i <= end; i++) {
      if (i === 7 && upToIndex > 7) {
        const step7 = steps.value.find((s) => s.index === 7);
        if (step7 && step7.status === 'wait') {
          setStepStatus(7, 'skipped', getSkippedReviewDetail());
          continue;
        }
      }
      const step = steps.value.find((s) => s.index === i);
      if (step && step.status !== 'skipped') setStepStatus(i, 'finish');
    }
  };

  const recordStepFailure = (idx: number, errMsg: string, logMessage: string, terminate: boolean) => {
    currentStepIndex.value = idx;
    markPriorStepsCompleted(idx, false);
    setStepStatus(idx, 'error', errMsg);
    overallStatus.value = 'failed';
    errorMessage.value = errMsg;
    callbacks.onFailed?.(errMsg);
    addLog('失败', 'bg-rose-100 text-rose-700', logMessage);
    if (terminate) closeStream();
  };

  const syncFromSnapshot = async (expectedSeq?: number): Promise<string | null> => {
    const docId = toValue(docIdSource);
    if (!docId) return null;
    const seq = expectedSeq ?? lifecycleSeq;
    snapshotError.value = '';
    try {
      const snap = await documentsApi.getPipelineStatus(docId);
      if (!isActive(seq, docId)) return null;
      currentStepIndex.value = snap.current_step_index || 1;
      if (snap.file_name) callbacks.onFileNameChange?.(snap.file_name);
      applyStatePayload(snap, true);
      if (snap.requires_review && snap.pending_reviews?.length > 0) callbacks.onReviewRequired?.(snap.pending_reviews);
      const statusText = SNAPSHOT_STATUS_LABELS[snap.overall_status] || snap.overall_status;
      addLog('状态', 'bg-slate-100 text-slate-700', `已同步文档进度 · 当前状态: ${statusText}`);
      return snap.overall_status;
    } catch (err: unknown) {
      if (!isActive(seq, docId)) return null;
      const msg = getErrorMessage(err, '获取文档处理进度失败，请检查网络连接或重试');
      snapshotError.value = msg;
      addLog('状态', 'bg-rose-100 text-rose-700', `获取文档处理进度失败: ${msg}`);
      return null;
    }
  };

  const handlePipelineEvent = (docId: string, eventName: string, data: PipelineEventPayload) => {
    if (eventName === 'initial_state') {
      applyStatePayload(data, false);
      if (isTerminalStatus(data.overall_status)) closeStream();
    } else if (eventName === 'pipeline_queued') {
      overallStatus.value = 'queued';
      errorMessage.value = '';
      addLog('排队', 'bg-indigo-100 text-indigo-700', data.message || '文档已提交，正在排队等待处理...');
    } else if (eventName === 'step_started') {
      const idx = resolveStepIndex(data, currentStepIndex.value);
      const msg = data.detail || `正在执行第 ${idx} 步 [${data.name || ''}]`;
      currentStepIndex.value = idx;
      setStepStatus(idx, 'process', msg);
      markPriorStepsCompleted(idx, false);
      addLog(`步骤 ${idx}`, 'bg-blue-100 text-blue-700', msg);
    } else if (eventName === 'step_progress') {
      const idx = resolveStepIndex(data, 0);
      if (!idx) return;
      currentStepIndex.value = idx;
      const st = normalizeStatus(data.status || 'running');
      if (st === 'process') {
        errorMessage.value = '';
        if (['queued', 'wait', 'pending'].includes(overallStatus.value)) overallStatus.value = 'running';
      }
      setStepStatus(idx, st, data.error || data.detail);
      if (st === 'finish') markPriorStepsCompleted(idx, true);
      if (data.detail) addLog(`步骤 ${idx}`, 'bg-blue-50 text-blue-600', data.detail);
    } else if (eventName === 'step_completed') {
      const idx = resolveStepIndex(data, currentStepIndex.value);
      const msg = data.detail || '已完成';
      setStepStatus(idx, 'finish', msg);
      addLog(`步骤 ${idx}`, 'bg-emerald-100 text-emerald-700', msg);
    } else if (eventName === 'step_failed') {
      const idx = resolveStepIndex(data, currentStepIndex.value);
      const errMsg = data.error || data.detail || '步骤执行失败';
      recordStepFailure(idx, errMsg, `第 ${idx} 步异常: ${errMsg}`, false);
    } else if (eventName === 'review_required') {
      const items = Array.isArray(data.pending_reviews) ? data.pending_reviews : [];
      overallStatus.value = 'pending_review';
      setStepStatus(7, 'process', '待人工审核');
      pendingReviews.value = items;
      callbacks.onReviewRequired?.(items);
      addLog('审核', 'bg-amber-100 text-amber-800', `等待人工核对（共 ${items.length} 项）`);
    } else if (eventName === 'review_completed') {
      overallStatus.value = 'running';
      setStepStatus(7, 'finish', '人工审核已确认');
      if (Array.isArray(data.pending_reviews) && data.pending_reviews.length > 0) {
        pendingReviews.value = data.pending_reviews;
      } else if (pendingReviews.value.length > 0) {
        pendingReviews.value = pendingReviews.value.map((item) => ({
          ...item, status: item.status === 'pending' ? 'approved' : item.status,
        }));
      }
      callbacks.onReviewCompleted?.();
      addLog('审核', 'bg-emerald-100 text-emerald-700', '人工审核已确认，继续完成入库');
    } else if (eventName === 'duplicate_warning') {
      overallStatus.value = 'duplicate_warning';
      if (data.matched_doc_id) matchedDocId.value = data.matched_doc_id;
      setStepStatus(11, 'warning', data.message || '检测到相似文档待确认');
      callbacks.onDuplicateWarning?.(data.matched_doc_id);
      addLog('提示', 'bg-orange-100 text-orange-800', `检测到相似文档 (ID: ${data.matched_doc_id || ''})`);
    } else if (eventName === 'pipeline_resumed') {
      const idx = typeof data.from_step === 'number' ? data.from_step : currentStepIndex.value;
      overallStatus.value = 'running';
      errorMessage.value = '';
      currentStepIndex.value = idx;
      setStepStatus(idx, 'process', data.detail || '继续处理中');
      for (let i = idx + 1; i <= 11; i++) setStepStatus(i, 'wait', '');
      addLog('恢复', 'bg-blue-100 text-blue-700', `继续执行第 ${idx} 步`);
    } else if (eventName === 'pipeline_completed') {
      overallStatus.value = 'completed';
      steps.value.forEach((s) => {
        if (s.index === 7 && s.status === 'wait') { s.status = 'skipped'; s.detail = getSkippedReviewDetail(); }
        else if (s.status !== 'skipped') s.status = 'finish';
      });
      callbacks.onCompleted?.(docId);
      addLog('完成', 'bg-emerald-100 text-emerald-700', '文档已成功入库');
      closeStream();
    } else if (eventName === 'pipeline_cancelled') {
      overallStatus.value = 'cancelled';
      addLog('取消', 'bg-slate-100 text-slate-600', data.message || '已取消本次入库');
      closeStream();
    } else if (eventName === 'pipeline_failed') {
      const idx = resolveStepIndex(data, currentStepIndex.value);
      const errMsg = data.error || data.detail || '处理执行异常';
      recordStepFailure(idx, errMsg, `处理中止: ${errMsg}`, true);
    }
  };

  const connectSSE = async (expectedSeq?: number) => {
    const docId = toValue(docIdSource);
    if (!docId || isUnmounted) return;
    const seq = expectedSeq ?? ++lifecycleSeq;
    if (!isActive(seq, docId)) return;
    closeStream();
    addLog('进度流', 'bg-blue-100 text-blue-700', '已连接实时进度通知');
    try {
      const created = await documentsApi.createPipelineEventSource(
        docId,
        (eventName, data) => {
          if (!isActive(seq, docId)) return;
          handlePipelineEvent(docId, eventName, data);
        },
        (err) => {
          if (!isActive(seq, docId)) return;
          closeStream();
          if (!isTerminalStatus(overallStatus.value)) {
            addLog('异常', 'bg-rose-100 text-rose-700', `进度流重连失败: ${getErrorMessage(err, '请点击刷新状态重试')}`);
          }
        }
      );
      if (!isActive(seq, docId)) { created.close(); return; }
      eventSource = created;
    } catch (err: unknown) {
      if (isActive(seq, docId)) {
        addLog('异常', 'bg-rose-100 text-rose-700', `建立实时进度连接失败: ${getErrorMessage(err, '请稍后刷新')}`);
      }
    }
  };

  const reconnect = async (force = false) => {
    const docId = toValue(docIdSource);
    if (!docId || isUnmounted) return;
    if (!force && isReconnecting.value) return;
    isReconnecting.value = true;
    const seq = ++lifecycleSeq;
    reconnectCooldownTimer = clearTimer(reconnectCooldownTimer);
    closeStream();
    reviewThumbCache.revokeAll();
    const snapStatus = await syncFromSnapshot(seq);
    if (!isActive(seq, docId)) return;
    const isStaleEmptyReview = snapStatus === 'pending_review' && pendingReviews.value.length === 0;
    if (snapStatus && !isTerminalStatus(snapStatus) && !isStaleEmptyReview) await connectSSE(seq);
    if (!isActive(seq, docId)) return;
    reconnectCooldownTimer = clearTimer(reconnectCooldownTimer);
    reconnectCooldownTimer = setTimeout(() => {
      if (!isUnmounted && seq === lifecycleSeq) isReconnecting.value = false;
      reconnectCooldownTimer = null;
    }, 400);
  };

  const handleRetryCurrentStep = async () => {
    const docId = toValue(docIdSource);
    if (!docId || isRetrying.value || isUnmounted) return;
    const seq = ++lifecycleSeq;
    closeStream();
    try {
      isRetrying.value = true;
      errorMessage.value = '';
      snapshotError.value = '';
      const retryRes = await documentsApi.retryPipeline(docId, currentStepIndex.value || 1);
      if (!isActive(seq, docId)) return;
      const fromStep = retryRes?.from_step || 1;
      currentStepIndex.value = fromStep;
      for (let i = fromStep; i <= 11; i++) setStepStatus(i, 'wait', '');
      overallStatus.value = retryRes?.status === 'queued' ? 'queued' : 'running';
      addLog('队列', 'bg-indigo-100 text-indigo-700', retryRes?.message || `已重新提交处理，将从第 ${fromStep} 步继续执行`);
      await connectSSE(seq);
    } catch (err: unknown) {
      if (!isActive(seq, docId)) return;
      const msg = getErrorMessage(err, '发起重试请求失败');
      errorMessage.value = msg;
      setStepStatus(currentStepIndex.value, 'error', msg);
      overallStatus.value = 'failed';
      addLog('异常', 'bg-rose-100 text-rose-700', `重试发起失败: ${msg}`);
    } finally {
      if (isActive(seq, docId)) {
        retryCooldownTimer = clearTimer(retryCooldownTimer);
        retryCooldownTimer = setTimeout(() => {
          if (!isUnmounted && seq === lifecycleSeq) isRetrying.value = false;
          retryCooldownTimer = null;
        }, 800);
      }
    }
  };

  const getReviewThumbUrl = (url?: string): string => reviewThumbCache.getUrl(url);
  const getReviewThumbError = (url?: string): string => reviewThumbCache.getError(url);
  const retryReviewThumb = (url?: string) => { if (url) void reviewThumbCache.retry(url).catch(() => {}); };

  watch(overallStatus, (val) => { if (val) callbacks.onStatusChange?.(val); }, { immediate: true });
  watch(pendingReviews, (items) => {
    items.forEach((item) => { if (item.asset_url) void reviewThumbCache.ensureLoaded(item.asset_url).catch(() => {}); });
  }, { deep: true });
  watch(() => toValue(docIdSource), (newId, oldId) => {
    if (newId !== oldId) {
      lifecycleSeq++;
      closeStream();
      reconnectCooldownTimer = clearTimer(reconnectCooldownTimer);
      retryCooldownTimer = clearTimer(retryCooldownTimer);
      isReconnecting.value = false;
      isRetrying.value = false;
      reviewThumbCache.revokeAll();
      steps.value = structuredClone(DEFAULT_PIPELINE_STEPS);
      overallStatus.value = 'wait'; currentStepIndex.value = 1; errorMessage.value = '';
      snapshotError.value = ''; pendingReviews.value = []; matchedDocId.value = undefined; consoleLogs.value = [];
    }
    if (newId && toValue(options.autoConnect) !== false) void reconnect(true);
  }, { immediate: true });

  onUnmounted(() => {
    isUnmounted = true;
    lifecycleSeq++;
    closeStream();
    reconnectCooldownTimer = clearTimer(reconnectCooldownTimer);
    retryCooldownTimer = clearTimer(retryCooldownTimer);
    reviewThumbCache.revokeAll();
  });

  return {
    steps, overallStatus, currentStepIndex, currentStepName, currentFailedDetail, currentStatusText,
    isReconnecting, isRetrying, errorMessage, snapshotError, pendingReviews, matchedDocId, consoleLogs,
    reviewThumbCache, getReviewThumbUrl, getReviewThumbError, retryReviewThumb, clearLogs,
    syncFromSnapshot, connectSSE, reconnect, handleRetryCurrentStep, isStreamConnected: () => Boolean(eventSource),
  };
}
