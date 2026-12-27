import { createParser, type EventSourceMessage, type ParseError } from 'eventsource-parser';
import type { ThinkingProcess, CitationSource } from '../types';
import { useAuthStore, isTokenExpired } from '../stores/auth';
import { getErrorMessage } from '../utils/errors';

export interface ChatQueryPayload {
  query: string;
  conversation_id?: string;
  kb_ids?: string[];
  category_scope?: string;
  tags_scope?: string[];
  scene_type?: string;
  enable_hyde?: boolean;
  stream?: boolean;
  history?: Array<{ role: string; content: string }>;
}

export interface StreamDoneMeta {
  total_overall_ms: number;
  total_retrieve_ms: number;
}

export interface StreamChatCallbacks {
  onThinking?: (thinking: ThinkingProcess) => void;
  onCitations?: (citations: CitationSource[]) => void;
  onReasoning?: (token: string) => void;
  onMessage?: (token: string) => void;
  onDone?: (meta: StreamDoneMeta) => void;
  onError?: (error: Error) => void;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function isAbortError(err: unknown): boolean {
  return isRecord(err) && err.name === 'AbortError';
}

function extractDetail(payload: unknown): string {
  if (!isRecord(payload)) return '';
  const detail = payload.detail;
  return typeof detail === 'string' && detail.trim() ? detail.trim() : '';
}

function setInterceptAlert(
  authStore: ReturnType<typeof useAuthStore>,
  msg: string,
  durationMs: number
): void {
  authStore.interceptAlert = msg;
  setTimeout(() => {
    if (authStore.interceptAlert === msg) {
      authStore.interceptAlert = '';
    }
  }, durationMs);
}

export const retrievalApi = {
  /** 阶段 1 ~ 阶段 8 全流程智能问答流式打字机接口 (POST SSE 协议) */
  async streamChat(
    payload: ChatQueryPayload,
    callbacks: StreamChatCallbacks,
    abortSignal?: AbortSignal
  ): Promise<void> {
    try {
      const authStore = useAuthStore();
      let token = authStore.token;
      // 前置检查：若内存中 Token 缺失或已接近过期，提前自动静默续期
      if (!token || isTokenExpired(token)) {
        try {
          token = await authStore.refreshToken();
        } catch (e: unknown) {
          console.warn('[Retrieval] 前置静默换签异常:', e);
        }
      }

      const headers: Record<string, string> = {
        'Content-Type': 'application/json',
      };
      if (token) {
        headers['Authorization'] = `Bearer ${token}`;
      }

      const requestBody = JSON.stringify({
        ...payload,
        stream: true,
      });

      let response = await fetch('/api/v1/retrieval/chat', {
        method: 'POST',
        headers,
        body: requestBody,
        signal: abortSignal,
      });

      // 遇到 401 凭据失效（例如长时间休眠后被掐断），自动静默换卡并透明重发一次；
      // 换签失败直接抛出真实异常，严禁吞错穿透为模糊 HTTP 401
      if (response.status === 401) {
        console.warn('[Retrieval] 检测到 401 凭据失效，自动触发静默续签并重试...');
        const newToken = await authStore.refreshToken();
        headers['Authorization'] = `Bearer ${newToken}`;
        response = await fetch('/api/v1/retrieval/chat', {
          method: 'POST',
          headers,
          body: requestBody,
          signal: abortSignal,
        });
      }

      if (response.status === 429) {
        let errorDetail = '请求过于频繁，请稍后重试';
        try {
          const errJson: unknown = await response.json();
          const detail = extractDetail(errJson);
          if (detail) {
            errorDetail = detail;
          }
        } catch {
          // ignore non-json body
        }
        const rawRetryAfter = response.headers.get('retry-after');
        const retryAfter = rawRetryAfter ? rawRetryAfter.trim() : '';
        const msg =
          retryAfter && !errorDetail.includes('秒后重试')
            ? `${errorDetail}（建议等待 ${retryAfter} 秒后重试）`
            : errorDetail;
        setInterceptAlert(authStore, msg, 4500);
        throw new Error(msg);
      }

      if (response.status === 403) {
        let errorMsg = '您当前无权查阅所选部门资料，如需访问请联系管理员开通权限。';
        try {
          const errJson: unknown = await response.json();
          const detail = extractDetail(errJson);
          if (detail) {
            errorMsg = detail;
          }
        } catch {
          // ignore non-json body
        }
        authStore.isPermissionDenied = true;
        setInterceptAlert(authStore, errorMsg, 5000);
        throw new Error(errorMsg);
      }

      if (!response.ok) {
        let errorMsg = `HTTP ${response.status}`;
        try {
          const errJson: unknown = await response.json();
          const detail = extractDetail(errJson);
          if (detail) {
            errorMsg = detail;
          }
        } catch {
          try {
            const text = await response.text();
            if (text.trim()) {
              errorMsg = text.trim();
            }
          } catch {
            // ignore body read error
          }
        }
        throw new Error(errorMsg);
      }

      if (!response.body) {
        throw new Error('问答服务未返回数据流');
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let terminalAuthAction: 'expired' | 'revoked' | null = null;
      let receivedTerminalEvent = false;

      const handleParsedEvent = (event: EventSourceMessage): void => {
        if (terminalAuthAction) return;

        const eventName = event.event ?? 'message';
        if (eventName === 'auth_expired') {
          terminalAuthAction = 'expired';
          receivedTerminalEvent = true;
          return;
        }
        if (eventName === 'auth_revoked') {
          terminalAuthAction = 'revoked';
          receivedTerminalEvent = true;
          return;
        }

        let parsed: unknown;
        try {
          parsed = JSON.parse(event.data);
        } catch (err: unknown) {
          console.warn('[SSE JSON 解析异常]', eventName, err);
          return;
        }

        switch (eventName) {
          case 'thinking':
            callbacks.onThinking?.(parsed as ThinkingProcess);
            break;
          case 'citations':
            callbacks.onCitations?.(parsed as CitationSource[]);
            break;
          case 'reasoning':
            if (isRecord(parsed) && typeof parsed.content === 'string' && parsed.content) {
              callbacks.onReasoning?.(parsed.content);
            }
            break;
          case 'message':
            if (isRecord(parsed) && typeof parsed.content === 'string' && parsed.content) {
              callbacks.onMessage?.(parsed.content);
            }
            break;
          case 'done':
            receivedTerminalEvent = true;
            callbacks.onDone?.(parsed as StreamDoneMeta);
            break;
          case 'error': {
            receivedTerminalEvent = true;
            const errText =
              isRecord(parsed) && typeof parsed.error === 'string' && parsed.error.trim()
                ? parsed.error.trim()
                : '大模型推理失败';
            callbacks.onError?.(new Error(errText));
            break;
          }
          default:
            break;
        }
      };

      const parser = createParser({
        onEvent: handleParsedEvent,
        onError(parseErr: ParseError) {
          console.warn('[SSE 解析告警]', parseErr.type, parseErr.message);
        },
      });

      const flushTerminalAuthAction = async (): Promise<boolean> => {
        if (terminalAuthAction === 'expired') {
          await reader.cancel();
          await authStore.refreshToken();
          callbacks.onError?.(new Error('访问凭据已续期，本次回答已中断，请重新发送问题。'));
          return true;
        }
        if (terminalAuthAction === 'revoked') {
          await reader.cancel();
          await authStore.logout();
          return true;
        }
        return false;
      };

      try {
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;

          const chunk = decoder.decode(value, { stream: true });
          if (chunk) {
            parser.feed(chunk);
            if (await flushTerminalAuthAction()) {
              return;
            }
          }
        }

        const trailing = decoder.decode();
        if (trailing) {
          parser.feed(trailing);
          if (await flushTerminalAuthAction()) {
            return;
          }
        }

        // 流末尾冲刷可能缺少尾换行的最后一个完整事件，随后重置解析器状态
        parser.feed('\n\n');
        parser.reset({ consume: true });
        if (await flushTerminalAuthAction()) {
          return;
        }
        if (!receivedTerminalEvent && !abortSignal?.aborted) {
          callbacks.onError?.(
            new Error('问答数据流意外中断，未收到完整结束信号，请重新发送问题。')
          );
        }
      } finally {
        reader.releaseLock();
      }
    } catch (err: unknown) {
      if (isAbortError(err)) {
        return;
      }
      callbacks.onError?.(
        err instanceof Error ? err : new Error(getErrorMessage(err, '问答请求发生异常'))
      );
    }
  },
};
