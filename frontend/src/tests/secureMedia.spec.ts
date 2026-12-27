import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { createSecureBlobCache, fetchAuthorizedBlob } from '../utils/secureMedia';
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

describe('createSecureBlobCache', () => {
  const originalFetch = globalThis.fetch;
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;

  let blobCounter = 0;
  let createObjectUrlMock: ReturnType<typeof vi.fn<(obj: Blob | MediaSource) => string>>;
  let revokeObjectUrlMock: ReturnType<typeof vi.fn<(url: string) => void>>;

  beforeEach(() => {
    setActivePinia(createPinia());
    const authStore = useAuthStore();
    authStore.token = makeValidJwt('media-user');

    blobCounter = 0;
    createObjectUrlMock = vi.fn(() => `blob:http://localhost/obj-${++blobCounter}`);
    revokeObjectUrlMock = vi.fn();
    URL.createObjectURL = createObjectUrlMock;
    URL.revokeObjectURL = revokeObjectUrlMock;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    URL.createObjectURL = originalCreateObjectURL;
    URL.revokeObjectURL = originalRevokeObjectURL;
  });

  it('deduplicates concurrent ensureLoaded calls for the same URL into a single fetch', async () => {
    let resolveFetch!: (resp: Response) => void;
    const pendingFetch = new Promise<Response>((resolve) => {
      resolveFetch = resolve;
    });

    const fetchMock = vi.fn<typeof fetch>().mockReturnValueOnce(pendingFetch);
    globalThis.fetch = fetchMock;

    const cache = createSecureBlobCache();
    const url = '/api/v1/documents/doc-1/assets/chart.png';

    const p1 = cache.ensureLoaded(url);
    const p2 = cache.ensureLoaded(url);

    resolveFetch(new Response(new Blob(['img-bytes'], { type: 'image/png' }), { status: 200 }));

    const [blobUrl1, blobUrl2] = await Promise.all([p1, p2]);
    expect(blobUrl1).toBe('blob:http://localhost/obj-1');
    expect(blobUrl2).toBe('blob:http://localhost/obj-1');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(cache.getUrl(url)).toBe('blob:http://localhost/obj-1');

    // Subsequent call returns cached blob URL without another fetch
    const cached = await cache.ensureLoaded(url);
    expect(cached).toBe('blob:http://localhost/obj-1');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('records real errors on failure and recovers cleanly via retry()', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: '无权访问该受控图表' }), { status: 403 })
      )
      .mockResolvedValueOnce(
        new Response(new Blob(['ok-png'], { type: 'image/png' }), { status: 200 })
      );
    globalThis.fetch = fetchMock;

    const cache = createSecureBlobCache();
    const url = '/api/v1/documents/doc-2/assets/diagram.png';

    await expect(cache.ensureLoaded(url)).rejects.toThrow('无权访问该受控图表');
    expect(cache.getError(url)).toBe('无权访问该受控图表');
    expect(cache.getUrl(url)).toBe('');

    const recovered = await cache.retry(url);
    expect(recovered).toBe('blob:http://localhost/obj-1');
    expect(cache.getUrl(url)).toBe('blob:http://localhost/obj-1');
    expect(cache.getError(url)).toBe('');
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('aborts in-flight requests and revokes all cached ObjectURLs on revokeAll()', async () => {
    let inflightSignal: AbortSignal | undefined;

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response(new Blob(['a']), { status: 200 }))
      .mockResolvedValueOnce(new Response(new Blob(['b']), { status: 200 }))
      .mockImplementationOnce((_input, init) => {
        inflightSignal = init?.signal ?? undefined;
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => {
            reject(new DOMException('Aborted', 'AbortError'));
          });
        });
      });
    globalThis.fetch = fetchMock;

    const cache = createSecureBlobCache();
    const urlA = '/api/v1/documents/d/assets/a.png';
    const urlB = '/api/v1/documents/d/assets/b.png';
    const urlPending = '/api/v1/documents/d/assets/pending.png';

    await cache.ensureLoaded(urlA);
    await cache.ensureLoaded(urlB);

    const inflightPromise = cache.ensureLoaded(urlPending);
    // Let ensureLoaded advance past token check to fetch()
    await vi.waitFor(() => {
      expect(inflightSignal).toBeDefined();
    });

    cache.revokeAll();

    await expect(inflightPromise).rejects.toThrow();
    expect(inflightSignal?.aborted).toBe(true);
    expect(revokeObjectUrlMock).toHaveBeenCalledTimes(2);
    expect(revokeObjectUrlMock).toHaveBeenCalledWith('blob:http://localhost/obj-1');
    expect(revokeObjectUrlMock).toHaveBeenCalledWith('blob:http://localhost/obj-2');
    expect(cache.getUrl(urlA)).toBe('');
    expect(cache.getUrl(urlB)).toBe('');
    expect(cache.getError(urlPending)).toBe('');
  });

  it('keeps external abort and timeout active while reading resp.blob() body', async () => {
    vi.useFakeTimers();
    let capturedSignal: AbortSignal | undefined;

    const slowResponse = {
      ok: true,
      status: 200,
      headers: new Headers({ 'X-Total-Pages': '12' }),
      blob: () =>
        new Promise<Blob>((_resolve, reject) => {
          capturedSignal?.addEventListener('abort', () => {
            reject(new DOMException('Aborted during body read', 'AbortError'));
          });
        }),
    } as unknown as Response;

    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockImplementation((_input, init) => {
        capturedSignal = init?.signal ?? undefined;
        return Promise.resolve(slowResponse);
      });

    // External abort during blob()
    const extController = new AbortController();
    const abortPromise = fetchAuthorizedBlob('/api/v1/documents/d/pages/1', extController.signal, 5000);
    await Promise.resolve();
    await Promise.resolve();
    extController.abort();
    await expect(abortPromise).rejects.toMatchObject({ name: 'AbortError' });
    expect(capturedSignal?.aborted).toBe(true);

    // Timeout during blob()
    const timeoutPromise = fetchAuthorizedBlob('/api/v1/documents/d/pages/2', undefined, 50);
    const assertion = expect(timeoutPromise).rejects.toThrow('加载超时');
    await vi.advanceTimersByTimeAsync(60);
    await assertion;
    expect(capturedSignal?.aborted).toBe(true);
    vi.useRealTimers();
  });
});
