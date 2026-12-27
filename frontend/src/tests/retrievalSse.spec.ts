import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { retrievalApi } from '../api/retrieval';
import { useAuthStore } from '../stores/auth';
import type { ThinkingProcess } from '../types';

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

function createTrackedSseResponse(
  chunks: Uint8Array[],
  options?: { status?: number; headers?: Record<string, string> }
) {
  const cancelSpy = vi.fn();
  const releaseLockSpy = vi.fn();

  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(chunk);
      }
      controller.close();
    },
    cancel() {
      cancelSpy();
    },
  });

  const originalGetReader = stream.getReader.bind(stream);
  vi.spyOn(stream, 'getReader').mockImplementation(() => {
    const reader = originalGetReader();
    const originalRelease = reader.releaseLock.bind(reader);
    reader.releaseLock = () => {
      releaseLockSpy();
      originalRelease();
    };
    const originalCancel = reader.cancel.bind(reader);
    reader.cancel = (reason?: unknown) => {
      cancelSpy();
      return originalCancel(reason);
    };
    return reader;
  });

  const response = new Response(stream, {
    status: options?.status ?? 200,
    headers: { 'Content-Type': 'text/event-stream', ...(options?.headers ?? {}) },
  });

  return { response, cancelSpy, releaseLockSpy };
}

describe('retrievalApi.streamChat SSE & auth protocol', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    setActivePinia(createPinia());
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.useRealTimers();
  });

  it('parses chunked CRLF SSE, multi-line data, default message fallback, and EOF without trailing newline', async () => {
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');

    const encoder = new TextEncoder();
    const fullSse =
      'event: thinking\r\n' +
      'data: {"total_retrieve_ms":18,"total_overall_ms":0,"steps":[]}\r\n\r\n' +
      // No event: header after blank line -> must fall back to "message"
      'data: {"content":\r\n' +
      'data: "企业级知识库"}\r\n\r\n' +
      // EOF without trailing newline
      'event: done\r\n' +
      'data: {"total_overall_ms":120,"total_retrieve_ms":18}';

    const rawBytes = encoder.encode(fullSse);
    // Deliberately split into tiny 7-byte slices to cut across CRLF and multi-byte UTF-8 chars
    const chunks: Uint8Array[] = [];
    for (let i = 0; i < rawBytes.length; i += 7) {
      chunks.push(rawBytes.slice(i, i + 7));
    }

    const { response, releaseLockSpy } = createTrackedSseResponse(chunks);
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValueOnce(response);

    const thinkingEvents: ThinkingProcess[] = [];
    const messages: string[] = [];
    const doneMetas: Array<{ total_overall_ms: number; total_retrieve_ms: number }> = [];
    const onError = vi.fn();

    await retrievalApi.streamChat(
      { query: '测试问题' },
      {
        onThinking: (t) => thinkingEvents.push(t),
        onMessage: (m) => messages.push(m),
        onDone: (meta) => doneMetas.push(meta),
        onError,
      }
    );

    expect(onError).not.toHaveBeenCalled();
    expect(thinkingEvents).toHaveLength(1);
    expect(thinkingEvents[0].total_retrieve_ms).toBe(18);
    expect(messages).toEqual(['企业级知识库']);
    expect(doneMetas).toEqual([{ total_overall_ms: 120, total_retrieve_ms: 18 }]);
    expect(releaseLockSpy).toHaveBeenCalledTimes(1);
  });

  it('silently refreshes token once on 401 and succeeds on retry', async () => {
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('old');
    const refreshedToken = makeValidJwt('fresh');

    const refreshSpy = vi.spyOn(authStore, 'refreshToken').mockImplementation(async () => {
      authStore.token = refreshedToken;
      return refreshedToken;
    });

    const sseBytes = new TextEncoder().encode(
      'data: {"content":"重试成功"}\n\nevent: done\ndata: {"total_overall_ms":42,"total_retrieve_ms":10}\n\n'
    );
    const { response: okResp } = createTrackedSseResponse([sseBytes]);

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'expired' }), { status: 401 }))
      .mockResolvedValueOnce(okResp);
    globalThis.fetch = fetchMock;

    const messages: string[] = [];
    const onError = vi.fn();

    await retrievalApi.streamChat({ query: 'hello' }, { onMessage: (t) => messages.push(t), onError });

    expect(refreshSpy).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const secondCallInit = fetchMock.mock.calls[1][1];
    expect((secondCallInit?.headers as Record<string, string>).Authorization).toBe(
      `Bearer ${refreshedToken}`
    );
    expect(messages).toEqual(['重试成功']);
    expect(onError).not.toHaveBeenCalled();
  });

  it('propagates the real refreshToken error when 401 retry fails instead of vague HTTP 401', async () => {
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('old');

    vi.spyOn(authStore, 'refreshToken').mockRejectedValueOnce(new Error('SSO 会话已过期，请重新登录'));

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'Unauthorized' }), { status: 401 }));
    globalThis.fetch = fetchMock;

    const onError = vi.fn();
    await retrievalApi.streamChat({ query: 'hello' }, { onError });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledTimes(1);
    expect((onError.mock.calls[0][0] as Error).message).toBe('SSO 会话已过期，请重新登录');
  });

  it('handles 403 and 429 fail-fast while syncing authStore state', async () => {
    vi.useFakeTimers();
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: '无权查阅机密知识库' }), { status: 403 })
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: '并发请求超限' }), {
          status: 429,
          headers: { 'retry-after': '9' },
        })
      );
    globalThis.fetch = fetchMock;

    const onError403 = vi.fn();
    await retrievalApi.streamChat({ query: 'q1' }, { onError: onError403 });
    expect(authStore.isPermissionDenied).toBe(true);
    expect(authStore.interceptAlert).toBe('无权查阅机密知识库');
    expect((onError403.mock.calls[0][0] as Error).message).toBe('无权查阅机密知识库');

    const onError429 = vi.fn();
    await retrievalApi.streamChat({ query: 'q2' }, { onError: onError429 });
    expect(authStore.interceptAlert).toBe('并发请求超限（建议等待 9 秒后重试）');
    expect((onError429.mock.calls[0][0] as Error).message).toBe('并发请求超限（建议等待 9 秒后重试）');

    vi.advanceTimersByTime(4500);
    expect(authStore.interceptAlert).toBe('');
  });

  it('handles auth_expired and auth_revoked SSE control events cleanly', async () => {
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');

    const refreshSpy = vi.spyOn(authStore, 'refreshToken').mockResolvedValue(makeValidJwt('renewed'));
    const logoutSpy = vi.spyOn(authStore, 'logout').mockResolvedValue();

    const expiredPayload = new TextEncoder().encode(
      'event: auth_expired\ndata: {}\n\nevent: message\ndata: {"content":"ignored"}\n\n'
    );
    const expiredStream = createTrackedSseResponse([expiredPayload]);

    const revokedPayload = new TextEncoder().encode(
      'event: auth_revoked\ndata: {}\n\nevent: message\ndata: {"content":"ignored"}\n\n'
    );
    const revokedStream = createTrackedSseResponse([revokedPayload]);

    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(expiredStream.response)
      .mockResolvedValueOnce(revokedStream.response);

    const expiredMessages: string[] = [];
    const expiredError = vi.fn();
    await retrievalApi.streamChat(
      { query: 'q-exp' },
      { onMessage: (m) => expiredMessages.push(m), onError: expiredError }
    );

    expect(expiredStream.cancelSpy).toHaveBeenCalled();
    expect(expiredStream.releaseLockSpy).toHaveBeenCalledTimes(1);
    expect(refreshSpy).toHaveBeenCalledTimes(1);
    expect(expiredMessages).toEqual([]);
    expect((expiredError.mock.calls[0][0] as Error).message).toContain('访问凭据已续期');

    const revokedMessages: string[] = [];
    const revokedError = vi.fn();
    await retrievalApi.streamChat(
      { query: 'q-rev' },
      { onMessage: (m) => revokedMessages.push(m), onError: revokedError }
    );

    expect(revokedStream.cancelSpy).toHaveBeenCalled();
    expect(revokedStream.releaseLockSpy).toHaveBeenCalledTimes(1);
    expect(logoutSpy).toHaveBeenCalledTimes(1);
    expect(revokedMessages).toEqual([]);
    expect(revokedError).not.toHaveBeenCalled();
  });

  it('emits onError on unexpected EOF without terminal event or truncated done JSON', async () => {
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');

    const missingDone = createTrackedSseResponse([
      new TextEncoder().encode('data: {"content":"半截回答"}\n\n'),
    ]);
    const truncatedDone = createTrackedSseResponse([
      new TextEncoder().encode('data: {"content":"完整正文"}\n\nevent: done\ndata: {"total_overall_ms":'),
    ]);

    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(missingDone.response)
      .mockResolvedValueOnce(truncatedDone.response);

    const onError1 = vi.fn();
    await retrievalApi.streamChat({ query: 'eof-1' }, { onError: onError1 });
    expect(onError1).toHaveBeenCalledTimes(1);
    expect((onError1.mock.calls[0][0] as Error).message).toContain('意外中断');

    const onError2 = vi.fn();
    await retrievalApi.streamChat({ query: 'eof-2' }, { onError: onError2 });
    expect(onError2).toHaveBeenCalledTimes(1);
    expect((onError2.mock.calls[0][0] as Error).message).toContain('意外中断');
  });

  it('exits silently without calling onError when aborted via AbortSignal', async () => {
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');
    const controller = new AbortController();

    globalThis.fetch = vi.fn<typeof fetch>().mockImplementation((_input, init) => {
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          reject(new DOMException('The operation was aborted.', 'AbortError'));
        });
      });
    });

    const onError = vi.fn();
    const runPromise = retrievalApi.streamChat({ query: 'abort me' }, { onError }, controller.signal);
    controller.abort();
    await runPromise;

    expect(onError).not.toHaveBeenCalled();
  });

  it('reads plain-text error response body only once without losing message', async () => {
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');

    const plainErrorResponse = new Response(
      new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('Bad Gateway: upstream unavailable'));
          controller.close();
        },
      }),
      { status: 502, headers: { 'Content-Type': 'text/plain' } }
    );
    const textSpy = vi.spyOn(plainErrorResponse, 'text');
    const jsonSpy = vi.spyOn(plainErrorResponse, 'json');

    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValueOnce(plainErrorResponse);

    const onError = vi.fn();
    await retrievalApi.streamChat({ query: 'plain-502' }, { onError });

    expect(textSpy).toHaveBeenCalledTimes(1);
    expect(jsonSpy).not.toHaveBeenCalled();
    expect(onError).toHaveBeenCalledTimes(1);
    expect((onError.mock.calls[0][0] as Error).message).toBe('Bad Gateway: upstream unavailable');
  });

  it('handles plain-text 429/403, JSON message field, and empty/unrecognized error bodies', async () => {
    vi.useFakeTimers();
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('user');

    const makeTextResp = (text: string, status: number, headers?: Record<string, string>) =>
      new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(new TextEncoder().encode(text));
            controller.close();
          },
        }),
        { status, headers }
      );

    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeTextResp('触发网关限流', 429, { 'retry-after': '7' }))
      .mockResolvedValueOnce(makeTextResp('禁止访问该部门资料', 403))
      .mockResolvedValueOnce(makeTextResp(JSON.stringify({ message: '模型队列繁忙' }), 503))
      .mockResolvedValueOnce(makeTextResp('{}', 500))
      .mockResolvedValueOnce(makeTextResp('   ', 429));

    const err429 = vi.fn();
    await retrievalApi.streamChat({ query: 'q-429' }, { onError: err429 });
    expect((err429.mock.calls[0][0] as Error).message).toBe('触发网关限流（建议等待 7 秒后重试）');
    expect(authStore.interceptAlert).toBe('触发网关限流（建议等待 7 秒后重试）');

    const err403 = vi.fn();
    await retrievalApi.streamChat({ query: 'q-403' }, { onError: err403 });
    expect(authStore.isPermissionDenied).toBe(true);
    expect(authStore.interceptAlert).toBe('禁止访问该部门资料');
    expect((err403.mock.calls[0][0] as Error).message).toBe('禁止访问该部门资料');

    const errMsgJson = vi.fn();
    await retrievalApi.streamChat({ query: 'q-503' }, { onError: errMsgJson });
    expect((errMsgJson.mock.calls[0][0] as Error).message).toBe('模型队列繁忙');

    const errEmptyObj = vi.fn();
    await retrievalApi.streamChat({ query: 'q-500' }, { onError: errEmptyObj });
    expect((errEmptyObj.mock.calls[0][0] as Error).message).toBe('HTTP 500');

    const errEmpty429 = vi.fn();
    await retrievalApi.streamChat({ query: 'q-429-empty' }, { onError: errEmpty429 });
    expect((errEmpty429.mock.calls[0][0] as Error).message).toBe('请求过于频繁，请稍后重试');
  });
});
