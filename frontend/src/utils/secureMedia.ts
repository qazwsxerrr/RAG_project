import { ref } from 'vue';
import { toast } from 'vue-sonner';
import { useAuthStore, isTokenExpired } from '../stores/auth';
import { documentsApi } from '../api/documents';
import { getErrorMessage } from './errors';

function isAbortError(err: unknown): boolean {
  return (
    typeof err === 'object' &&
    err !== null &&
    'name' in err &&
    (err as { name?: unknown }).name === 'AbortError'
  );
}

/**
 * 使用内存态 Authorization: Bearer 发起受保护资源请求并读取完整响应体 Blob
 * （前置换签、超时控制与外部 AbortSignal 全程覆盖 fetch 响应头及 resp.blob() 读取阶段）。
 */
export async function fetchAuthorizedBlob(
  url: string,
  signal?: AbortSignal,
  timeoutMs: number = 15000
): Promise<{ blob: Blob; headers: Headers }> {
  const authStore = useAuthStore();
  let currentToken = authStore.token;
  if (!currentToken || isTokenExpired(currentToken)) {
    currentToken = await authStore.refreshToken();
  }

  const doFetchAndRead = async (
    tk: string,
    allowRetry401: boolean
  ): Promise<{ retry401: true } | { retry401: false; blob: Blob; headers: Headers }> => {
    const reqController = new AbortController();
    let timedOut = false;
    const onExternalAbort = () => reqController.abort();
    if (signal) {
      if (signal.aborted) {
        reqController.abort();
      } else {
        signal.addEventListener('abort', onExternalAbort, { once: true });
      }
    }
    const timer = setTimeout(() => {
      timedOut = true;
      reqController.abort();
    }, timeoutMs);

    try {
      const resp = await fetch(url, {
        headers: { Authorization: `Bearer ${tk}` },
        signal: reqController.signal,
      });

      if (resp.status === 401 && allowRetry401) {
        void resp.body?.cancel().catch(() => {});
        return { retry401: true };
      }

      if (!resp.ok) {
        let detail = `HTTP ${resp.status}`;
        try {
          const errJson: unknown = await resp.json();
          if (
            typeof errJson === 'object' &&
            errJson !== null &&
            'detail' in errJson &&
            typeof (errJson as { detail?: unknown }).detail === 'string' &&
            (errJson as { detail: string }).detail.trim()
          ) {
            detail = (errJson as { detail: string }).detail.trim();
          }
        } catch {
          // ignore non-json body
        }
        throw new Error(detail);
      }

      const blob = await resp.blob();
      return { retry401: false, blob, headers: resp.headers };
    } catch (err: unknown) {
      if (timedOut) {
        throw new Error('加载超时，请点击重试或检查后端服务连接');
      }
      throw err;
    } finally {
      clearTimeout(timer);
      if (signal) {
        signal.removeEventListener('abort', onExternalAbort);
      }
    }
  };

  let result = await doFetchAndRead(currentToken, true);
  if (result.retry401) {
    const refreshed = await authStore.refreshToken();
    result = await doFetchAndRead(refreshed, false);
  }
  if (result.retry401) {
    throw new Error('HTTP 401');
  }
  return { blob: result.blob, headers: result.headers };
}

/**
 * 使用内存态 Authorization: Bearer 请求受保护的后端图片资源并生成局部 ObjectURL，
 * 彻底杜绝将通用业务 JWT 拼入 URL 查询参数。
 */
export async function fetchAuthorizedObjectUrl(
  url: string,
  signal?: AbortSignal,
  timeoutMs: number = 15000
): Promise<string> {
  const { blob } = await fetchAuthorizedBlob(url, signal, timeoutMs);
  return URL.createObjectURL(blob);
}

/**
 * 组件级受控图片 ObjectURL 缓存池：按源 URL 去重并发拉取，记录失败状态并支持一键释放全部 Blob 内存。
 */
export function createSecureBlobCache() {
  const blobMap = ref<Record<string, string>>({});
  const errorMap = ref<Record<string, string>>({});
  const inflight = new Map<string, Promise<string>>();
  let activeController = new AbortController();

  const clearError = (rawUrl: string) => {
    if (errorMap.value[rawUrl]) {
      const next = { ...errorMap.value };
      delete next[rawUrl];
      errorMap.value = next;
    }
  };

  const ensureLoaded = (rawUrl?: string | null): Promise<string> => {
    if (!rawUrl || !rawUrl.startsWith('/api/')) {
      return Promise.resolve(rawUrl || '');
    }
    if (blobMap.value[rawUrl]) {
      return Promise.resolve(blobMap.value[rawUrl]);
    }
    const existing = inflight.get(rawUrl);
    if (existing) {
      return existing;
    }

    clearError(rawUrl);
    const controller = activeController;
    const p = fetchAuthorizedObjectUrl(rawUrl, controller.signal)
      .then((objUrl) => {
        if (controller.signal.aborted) {
          URL.revokeObjectURL(objUrl);
          return '';
        }
        clearError(rawUrl);
        blobMap.value = { ...blobMap.value, [rawUrl]: objUrl };
        return objUrl;
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted && !isAbortError(err)) {
          errorMap.value = {
            ...errorMap.value,
            [rawUrl]: getErrorMessage(err, '图片加载失败'),
          };
        }
        throw err;
      })
      .finally(() => {
        inflight.delete(rawUrl);
      });

    inflight.set(rawUrl, p);
    return p;
  };

  const retry = (rawUrl?: string | null): Promise<string> => {
    if (!rawUrl) return Promise.resolve('');
    clearError(rawUrl);
    return ensureLoaded(rawUrl);
  };

  const getUrl = (rawUrl?: string | null): string => {
    if (!rawUrl) return '';
    if (!rawUrl.startsWith('/api/')) return rawUrl;
    return blobMap.value[rawUrl] || '';
  };

  const getError = (rawUrl?: string | null): string => {
    if (!rawUrl) return '';
    return errorMap.value[rawUrl] || '';
  };

  const revokeAll = () => {
    activeController.abort();
    activeController = new AbortController();
    inflight.clear();
    for (const objUrl of Object.values(blobMap.value)) {
      if (objUrl.startsWith('blob:')) {
        URL.revokeObjectURL(objUrl);
      }
    }
    blobMap.value = {};
    errorMap.value = {};
  };

  return {
    ensureLoaded,
    retry,
    getUrl,
    getError,
    revokeAll,
  };
}

/**
 * 在新标签页安全打开小体积切图原图（使用一次性受控 ObjectURL，关闭后延迟回收）
 */
export async function openProtectedImageInNewTab(url?: string | null): Promise<void> {
  if (!url) return;
  const popup = window.open('about:blank', '_blank');
  try {
    const blobUrl = url.startsWith('blob:') ? url : await fetchAuthorizedObjectUrl(url);
    if (popup) {
      popup.location.replace(blobUrl);
    } else {
      window.open(blobUrl, '_blank', 'noopener,noreferrer');
    }
    if (!url.startsWith('blob:')) {
      setTimeout(() => URL.revokeObjectURL(blobUrl), 60000);
    }
  } catch (err: unknown) {
    if (popup) popup.close();
    toast.error(`加载图片失败: ${getErrorMessage(err, '请检查访问权限')}`);
  }
}

/**
 * 在新标签页使用 60 秒单文档受限短票打开原生流式 PDF/文档预览（完整保留 HTTP Range 206 分片秒开）
 */
export async function openDocumentPreviewWithTicket(
  docId: string,
  pageAnchor?: number
): Promise<void> {
  if (!docId) return;
  const popup = window.open('about:blank', '_blank');
  try {
    const res = await documentsApi.createStreamTicket(docId, 'preview');
    const hash = pageAnchor && pageAnchor > 0 ? `#page=${pageAnchor}` : '';
    const targetUrl = `/api/v1/documents/${encodeURIComponent(docId)}/preview?ticket=${encodeURIComponent(res.ticket)}${hash}`;
    if (popup) {
      popup.location.replace(targetUrl);
    } else {
      const link = document.createElement('a');
      link.href = targetUrl;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
    }
  } catch (err: unknown) {
    if (popup) popup.close();
    toast.error(`打开文档预览失败: ${getErrorMessage(err, '无权访问该文档')}`);
  }
}
