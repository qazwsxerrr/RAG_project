import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { AxiosError, AxiosHeaders, type AxiosAdapter, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios';
import { apiClient, readResponseErrorMessage } from '../api/client';
import { useAuthStore } from '../stores/auth';

function encodeBase64Url(input: string): string {
  const bytes = new TextEncoder().encode(input);
  let binary = '';
  for (const b of bytes) {
    binary += String.fromCharCode(b);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '');
}

function makeValidJwt(tag: string): string {
  const exp = Math.floor(Date.now() / 1000) + 600;
  return `${encodeBase64Url(JSON.stringify({ alg: 'RS256' }))}.${encodeBase64Url(JSON.stringify({ sub: tag, exp }))}.sig`;
}

function makeHttpError(
  config: InternalAxiosRequestConfig,
  status: number,
  detail: string,
  headers?: Record<string, string>
): AxiosError<{ detail?: string }> {
  const response: AxiosResponse<{ detail?: string }> = {
    data: { detail },
    status,
    statusText: String(status),
    headers: headers ?? {},
    config,
  };
  return new AxiosError<{ detail?: string }>(detail, 'ERR_BAD_REQUEST', config, undefined, response);
}

describe('apiClient interceptors', () => {
  const originalAdapter = apiClient.defaults.adapter;

  beforeEach(() => {
    setActivePinia(createPinia());
  });

  afterEach(() => {
    apiClient.defaults.adapter = originalAdapter;
    vi.useRealTimers();
  });

  it('performs a single silent refresh and replays the request on 401', async () => {
    const authStore = useAuthStore();
    const oldToken = makeValidJwt('old');
    const newToken = makeValidJwt('new');
    authStore.token = oldToken;

    const refreshSpy = vi.spyOn(authStore, 'refreshToken').mockImplementation(async () => {
      authStore.token = newToken;
      return newToken;
    });

    const authHeaders: string[] = [];
    const adapter: AxiosAdapter = async (config) => {
      const authHeader = String(config.headers.get('Authorization') ?? '');
      authHeaders.push(authHeader);
      if (authHeaders.length === 1) {
        throw makeHttpError(config, 401, 'Token expired');
      }
      return {
        data: { items: ['ok'] },
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      };
    };

    apiClient.defaults.adapter = adapter;

    const result = await apiClient.get<{ items: string[] }>('/documents');
    expect(result).toEqual({ items: ['ok'] });
    expect(refreshSpy).toHaveBeenCalledTimes(1);
    expect(authHeaders).toEqual([`Bearer ${oldToken}`, `Bearer ${newToken}`]);
  });

  it('reuses a concurrently refreshed token on 401 without triggering a second refreshToken', async () => {
    const authStore = useAuthStore();
    const oldToken = makeValidJwt('old');
    const concurrentToken = makeValidJwt('concurrent');
    authStore.token = oldToken;

    const refreshSpy = vi.spyOn(authStore, 'refreshToken');

    const authHeaders: string[] = [];
    const adapter: AxiosAdapter = async (config) => {
      const authHeader = String(config.headers.get('Authorization') ?? '');
      authHeaders.push(authHeader);
      if (authHeaders.length === 1) {
        // Simulate another concurrent request already updating authStore.token
        authStore.token = concurrentToken;
        throw makeHttpError(config, 401, 'Stale token');
      }
      return {
        data: { reused: true },
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      };
    };

    apiClient.defaults.adapter = adapter;

    const result = await apiClient.get<{ reused: boolean }>('/knowledge-bases');
    expect(result).toEqual({ reused: true });
    expect(refreshSpy).not.toHaveBeenCalled();
    expect(authHeaders).toEqual([`Bearer ${oldToken}`, `Bearer ${concurrentToken}`]);
  });

  it('marks isPermissionDenied on 403 with zero retries and no token refresh', async () => {
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');
    const refreshSpy = vi.spyOn(authStore, 'refreshToken');

    let calls = 0;
    apiClient.defaults.adapter = async (config) => {
      calls += 1;
      throw makeHttpError(config, 403, '您无权访问财务机密知识库');
    };

    await expect(apiClient.get('/admin/users')).rejects.toThrow('您无权访问财务机密知识库');
    expect(calls).toBe(1);
    expect(refreshSpy).not.toHaveBeenCalled();
    expect(authStore.isPermissionDenied).toBe(true);
    expect(authStore.interceptAlert).toBe('您无权访问财务机密知识库');
  });

  it('propagates Retry-After on 429 into error message and interceptAlert', async () => {
    vi.useFakeTimers();
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');

    apiClient.defaults.adapter = async (config) => {
      throw makeHttpError(config, 429, '触发并发限流保护', { 'retry-after': '12' });
    };

    await expect(apiClient.post('/retrieval/chat', {})).rejects.toThrow(
      '触发并发限流保护（建议等待 12 秒后重试）'
    );
    expect(authStore.interceptAlert).toBe('触发并发限流保护（建议等待 12 秒后重试）');

    vi.advanceTimersByTime(4500);
    expect(authStore.interceptAlert).toBe('');
  });

  it('preserves plain-text response data and avoids duplicating Retry-After hint', async () => {
    vi.useFakeTimers();
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');

    apiClient.defaults.adapter = async (config) => {
      throw new AxiosError(
        'Request failed',
        'ERR_BAD_RESPONSE',
        config,
        undefined,
        {
          data: '  Gateway Timeout from upstream  ',
          status: 504,
          statusText: 'Gateway Timeout',
          headers: {},
          config,
        }
      );
    };
    await expect(apiClient.get('/documents')).rejects.toThrow('Gateway Timeout from upstream');

    apiClient.defaults.adapter = async (config) => {
      throw makeHttpError(config, 429, '请等待 30 秒后重试', { 'retry-after': '30' });
    };
    await expect(apiClient.post('/retrieval/chat', {})).rejects.toThrow('请等待 30 秒后重试');
    expect(authStore.interceptAlert).toBe('请等待 30 秒后重试');
  });
});

describe('readResponseErrorMessage', () => {
  it('reads body once and supports JSON fields, plain text, empty body, and fallback', async () => {
    const createStreamResponse = (body: string, status = 500) =>
      new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(new TextEncoder().encode(body));
            controller.close();
          },
        }),
        { status }
      );

    const jsonDetailResp = createStreamResponse(JSON.stringify({ detail: '详情错误' }));
    const detailTextSpy = vi.spyOn(jsonDetailResp, 'text');
    const detailJsonSpy = vi.spyOn(jsonDetailResp, 'json');
    expect(await readResponseErrorMessage(jsonDetailResp, 'fallback')).toBe('详情错误');
    expect(detailTextSpy).toHaveBeenCalledTimes(1);
    expect(detailJsonSpy).not.toHaveBeenCalled();

    expect(
      await readResponseErrorMessage(createStreamResponse(JSON.stringify({ message: '消息错误' })), 'fallback')
    ).toBe('消息错误');
    expect(
      await readResponseErrorMessage(createStreamResponse(JSON.stringify({ error: '通用错误' })), 'fallback')
    ).toBe('通用错误');
    expect(
      await readResponseErrorMessage(createStreamResponse(JSON.stringify({})), 'fallback')
    ).toBe('fallback');
    expect(
      await readResponseErrorMessage(createStreamResponse('  纯文本错误内容  '), 'fallback')
    ).toBe('纯文本错误内容');
    expect(
      await readResponseErrorMessage(createStreamResponse('   '), 'fallback')
    ).toBe('fallback');
  });
});
