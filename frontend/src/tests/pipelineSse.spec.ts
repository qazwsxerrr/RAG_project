import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { documentsApi, type PipelineEventPayload } from '../api/documents';
import { useAuthStore } from '../stores/auth';

class MockEventSource {
  static instances: MockEventSource[] = [];

  readonly url: string;
  closed = false;
  onopen: ((ev: Event) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  private listeners = new Map<string, Set<(ev: MessageEvent) => void>>();

  constructor(url: string) {
    this.url = url;
    MockEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (ev: MessageEvent) => void): void {
    const set = this.listeners.get(type) ?? new Set();
    set.add(listener);
    this.listeners.set(type, set);
  }

  emit(type: string, data: string, lastEventId = ''): void {
    const set = this.listeners.get(type);
    if (!set) return;
    const event = new MessageEvent(type, { data, lastEventId });
    for (const listener of set) {
      listener(event);
    }
  }

  triggerError(): void {
    this.onerror?.(new Event('error'));
  }

  close(): void {
    this.closed = true;
  }
}

describe('documentsApi.createPipelineEventSource', () => {
  const originalEventSource = globalThis.EventSource;

  beforeEach(() => {
    setActivePinia(createPinia());
    MockEventSource.instances = [];
    globalThis.EventSource = MockEventSource as unknown as typeof EventSource;
  });

  afterEach(() => {
    globalThis.EventSource = originalEventSource;
    vi.useRealTimers();
  });

  it('connects using only a 60s stream ticket without exposing JWT in URL', async () => {
    const authStore = useAuthStore();
    authStore.token = 'secret-jwt-should-never-appear-in-url';

    const ticketSpy = vi.spyOn(documentsApi, 'createStreamTicket').mockResolvedValueOnce({
      ticket: 'tkt-first-001',
      doc_id: 'doc-42',
      purpose: 'events',
      expires_in: 60,
    });

    const stream = await documentsApi.createPipelineEventSource('doc-42', vi.fn());

    expect(ticketSpy).toHaveBeenCalledWith('doc-42', 'events');
    expect(MockEventSource.instances).toHaveLength(1);
    const url = MockEventSource.instances[0].url;
    expect(url).toBe('/api/v1/documents/doc-42/events?ticket=tkt-first-001');
    expect(url).not.toContain('secret-jwt');
    expect(url).not.toContain('token=');

    stream.close();
    expect(MockEventSource.instances[0].closed).toBe(true);
  });

  it('renews stream ticket and resumes with last_event_id on auth_expired', async () => {
    vi.spyOn(documentsApi, 'createStreamTicket')
      .mockResolvedValueOnce({
        ticket: 'tkt-1',
        doc_id: 'doc-9',
        purpose: 'events',
        expires_in: 60,
      })
      .mockResolvedValueOnce({
        ticket: 'tkt-2',
        doc_id: 'doc-9',
        purpose: 'events',
        expires_in: 60,
      });

    const received: Array<{ event: string; payload: PipelineEventPayload }> = [];
    const stream = await documentsApi.createPipelineEventSource('doc-9', (event, payload) => {
      received.push({ event, payload });
    });

    const firstSource = MockEventSource.instances[0];
    firstSource.emit('step_progress', JSON.stringify({ step: 3, detail: 'parsing' }), '17');
    firstSource.emit('auth_expired', '{}');

    await vi.waitFor(() => {
      expect(MockEventSource.instances).toHaveLength(2);
    });

    expect(firstSource.closed).toBe(true);
    expect(MockEventSource.instances[1].url).toBe(
      '/api/v1/documents/doc-9/events?ticket=tkt-2&last_event_id=17'
    );
    expect(received).toHaveLength(1);
    stream.close();
  });

  it('reconnects with exponential backoff on transient errors and invokes onFatalError after max retries', async () => {
    vi.useFakeTimers();
    let seq = 0;
    const ticketSpy = vi.spyOn(documentsApi, 'createStreamTicket').mockImplementation(async (docId) => ({
      ticket: `tkt-${++seq}`,
      doc_id: docId,
      purpose: 'events',
      expires_in: 60,
    }));

    const onFatalError = vi.fn();
    await documentsApi.createPipelineEventSource('doc-retry', vi.fn(), onFatalError);
    expect(MockEventSource.instances).toHaveLength(1);

    const expectedDelays = [1000, 2000, 4000, 8000, 10000];
    for (let i = 0; i < expectedDelays.length; i++) {
      const current = MockEventSource.instances[i];
      current.triggerError();
      expect(current.closed).toBe(true);

      await vi.advanceTimersByTimeAsync(expectedDelays[i] - 1);
      expect(MockEventSource.instances).toHaveLength(i + 1);

      await vi.advanceTimersByTimeAsync(1);
      expect(MockEventSource.instances).toHaveLength(i + 2);
    }

    // 6th error exceeds maxRetries (5) -> stops reconnecting and notifies onFatalError
    const lastSource = MockEventSource.instances[MockEventSource.instances.length - 1];
    lastSource.triggerError();
    expect(lastSource.closed).toBe(true);
    expect(onFatalError).toHaveBeenCalledTimes(1);
    expect(ticketSpy).toHaveBeenCalledTimes(6);
  });

  it('closes stream and invokes authStore.logout() on auth_revoked', async () => {
    const authStore = useAuthStore();
    const logoutSpy = vi.spyOn(authStore, 'logout').mockResolvedValue();

    vi.spyOn(documentsApi, 'createStreamTicket').mockResolvedValueOnce({
      ticket: 'tkt-rev',
      doc_id: 'doc-rev',
      purpose: 'events',
      expires_in: 60,
    });

    await documentsApi.createPipelineEventSource('doc-rev', vi.fn());
    const source = MockEventSource.instances[0];
    source.emit('auth_revoked', '{}');

    expect(source.closed).toBe(true);
    expect(logoutSpy).toHaveBeenCalledTimes(1);
  });

  it('automatically closes EventSource upon receiving terminal pipeline events', async () => {
    vi.spyOn(documentsApi, 'createStreamTicket')
      .mockResolvedValueOnce({
        ticket: 'tkt-done',
        doc_id: 'doc-done',
        purpose: 'events',
        expires_in: 60,
      })
      .mockResolvedValueOnce({
        ticket: 'tkt-init',
        doc_id: 'doc-init',
        purpose: 'events',
        expires_in: 60,
      });

    const onEvent1 = vi.fn();
    await documentsApi.createPipelineEventSource('doc-done', onEvent1);
    MockEventSource.instances[0].emit('pipeline_completed', JSON.stringify({ step: 11, status: 'completed' }));
    expect(MockEventSource.instances[0].closed).toBe(true);
    expect(onEvent1).toHaveBeenCalledWith('pipeline_completed', { step: 11, status: 'completed' });

    const onEvent2 = vi.fn();
    await documentsApi.createPipelineEventSource('doc-init', onEvent2);
    MockEventSource.instances[1].emit(
      'initial_state',
      JSON.stringify({ step: 11, overall_status: 'completed' })
    );
    expect(MockEventSource.instances[1].closed).toBe(true);
    expect(onEvent2).toHaveBeenCalledTimes(1);
  });
});
