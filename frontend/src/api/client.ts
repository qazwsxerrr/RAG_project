import axios, {
  type AxiosError,
  type AxiosInstance,
  type AxiosRequestConfig,
  type InternalAxiosRequestConfig,
} from 'axios';
import { useAuthStore, isTokenExpired } from '../stores/auth';

interface RetryableRequestConfig extends InternalAxiosRequestConfig {
  _retry?: boolean;
}

/** 反映响应拦截器已解包 response.data 的强类型客户端，零 any 且不污染 api/auth.ts 的 adminClient */
export interface UnwrappedAxiosInstance
  extends Omit<
    AxiosInstance,
    'request' | 'get' | 'delete' | 'head' | 'options' | 'post' | 'put' | 'patch'
  > {
  <T = unknown, R = T, D = unknown>(config: AxiosRequestConfig<D>): Promise<R>;
  <T = unknown, R = T, D = unknown>(url: string, config?: AxiosRequestConfig<D>): Promise<R>;
  request<T = unknown, R = T, D = unknown>(config: AxiosRequestConfig<D>): Promise<R>;
  get<T = unknown, R = T, D = unknown>(url: string, config?: AxiosRequestConfig<D>): Promise<R>;
  delete<T = unknown, R = T, D = unknown>(url: string, config?: AxiosRequestConfig<D>): Promise<R>;
  head<T = unknown, R = T, D = unknown>(url: string, config?: AxiosRequestConfig<D>): Promise<R>;
  options<T = unknown, R = T, D = unknown>(url: string, config?: AxiosRequestConfig<D>): Promise<R>;
  post<T = unknown, R = T, D = unknown>(
    url: string,
    data?: D,
    config?: AxiosRequestConfig<D>
  ): Promise<R>;
  put<T = unknown, R = T, D = unknown>(
    url: string,
    data?: D,
    config?: AxiosRequestConfig<D>
  ): Promise<R>;
  patch<T = unknown, R = T, D = unknown>(
    url: string,
    data?: D,
    config?: AxiosRequestConfig<D>
  ): Promise<R>;
}

const rawClient = axios.create({
  baseURL: '/api/v1',
  timeout: 60000,
  headers: {
    'Content-Type': 'application/json',
  },
});

// 自动注入当前内存态业务 JWT 凭据 (Bearer Token)，前置预判并按需静默续签
rawClient.interceptors.request.use(async (config) => {
  const authStore = useAuthStore();
  let currentToken = authStore.token;

  if (currentToken && isTokenExpired(currentToken)) {
    try {
      currentToken = await authStore.refreshToken();
    } catch (e: unknown) {
      console.warn('[API 请求拦截] 前置换签异常:', e);
    }
  }

  if (currentToken) {
    config.headers.Authorization = `Bearer ${currentToken}`;
  }
  return config;
});

// Fail-Fast: 拦截并抛出真实错误信息；遇到 401 透明重试一次，遇到 403 明确标记无权限拒绝重试
rawClient.interceptors.response.use(
  (response) => response.data,
  async (error: AxiosError<{ detail?: string }>) => {
    const originalRequest = error.config as RetryableRequestConfig | undefined;
    const status = error.response?.status;
    const errorDetail = error.response?.data?.detail || error.message || '网络请求失败';
    const authStore = useAuthStore();

    // 遇到 429 高并发限流或并发护栏拦截：透传真实 Retry-After 冷却提示并弹顶栏提醒
    if (status === 429) {
      const rawRetryAfter = error.response?.headers?.['retry-after'];
      const retryAfter =
        rawRetryAfter !== undefined && rawRetryAfter !== null ? String(rawRetryAfter).trim() : '';
      const msg =
        retryAfter && !String(errorDetail).includes('秒后重试')
          ? `${errorDetail}（建议等待 ${retryAfter} 秒后重试）`
          : errorDetail;
      authStore.interceptAlert = msg;
      setTimeout(() => {
        if (authStore.interceptAlert === msg) {
          authStore.interceptAlert = '';
        }
      }, 4500);
      return Promise.reject(new Error(msg));
    }

    // 遇到 403 权限不足：标记 isPermissionDenied，绝不重试与换票 (§2.4 规范)
    if (status === 403) {
      authStore.isPermissionDenied = true;
      authStore.interceptAlert = errorDetail;
      setTimeout(() => {
        if (authStore.interceptAlert === errorDetail) {
          authStore.interceptAlert = '';
        }
      }, 5000);
      console.warn(`[API 权限拦截 403] 越权或缺乏权限: ${errorDetail}`);
      return Promise.reject(new Error(errorDetail));
    }

    // 遇到 401 且尚未重试过时，先比对是否已被并发请求换出新令牌，避免重复触发换票风暴
    if (status === 401 && originalRequest && !originalRequest._retry) {
      originalRequest._retry = true;
      try {
        const sentAuth = String(originalRequest.headers?.Authorization || '');
        const sentToken = sentAuth.startsWith('Bearer ') ? sentAuth.slice(7).trim() : '';
        let newToken = authStore.token;
        if (!newToken || newToken === sentToken) {
          console.warn(
            `[API 鉴权拦截 401] 凭据失效 (${originalRequest.url})，执行静默换票重试...`
          );
          newToken = await authStore.refreshToken();
        } else {
          console.info(
            `[API 鉴权拦截 401] 检测到并发请求已刷新令牌 (${originalRequest.url})，直接用最新令牌重放`
          );
        }
        originalRequest.headers.Authorization = `Bearer ${newToken}`;
        return rawClient(originalRequest);
      } catch (refreshErr: unknown) {
        console.error('[API 鉴权拦截] 静默换票失败:', refreshErr);
      }
    }

    console.error(`[API 错误] ${error.config?.url}:`, errorDetail);
    return Promise.reject(new Error(errorDetail));
  }
);

export const apiClient = rawClient as unknown as UnwrappedAxiosInstance;
