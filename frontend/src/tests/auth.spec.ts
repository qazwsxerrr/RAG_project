import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { isTokenExpired, parseJwtPayload, useAuthStore } from '../stores/auth';
import * as authApi from '../api/auth';

vi.mock('../api/auth', () => ({
  fetchToken: vi.fn(),
  fetchMyProfile: vi.fn(),
  logout: vi.fn(),
}));

function encodeBase64Url(input: string): string {
  const bytes = new TextEncoder().encode(input);
  let binary = '';
  for (const b of bytes) {
    binary += String.fromCharCode(b);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '');
}

function createJwt(payload: Record<string, unknown>): string {
  const header = encodeBase64Url(JSON.stringify({ alg: 'RS256', typ: 'JWT' }));
  const body = encodeBase64Url(JSON.stringify(payload));
  return `${header}.${body}.signature`;
}

function createMockProfile(overrides?: Partial<authApi.UserProfile>): authApi.UserProfile {
  return {
    user_id: 'u-100',
    tenant_id: 'default_tenant',
    username: 'alice',
    dept_path: '/corp/tech',
    dept_paths: ['/corp/tech'],
    position_code: 'STAFF',
    user_clearance_ceiling: 2,
    effective_clearance: 2,
    clearance_level: 2,
    role_assignments: [],
    authz_ver: 3,
    policy_epoch: 5,
    roles: ['developer'],
    perms: ['kb:retrieve'],
    is_to_c: false,
    cv: 1,
    ...overrides,
  };
}

describe('auth store security invariants', () => {
  const originalLocation = window.location;
  let mockLocation: { href: string; pathname: string; search: string };

  beforeEach(() => {
    setActivePinia(createPinia());
    sessionStorage.clear();
    localStorage.clear();
    mockLocation = { href: 'http://localhost/retrieval', pathname: '/retrieval', search: '' };
    Object.defineProperty(window, 'location', {
      configurable: true,
      writable: true,
      value: mockLocation,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    Object.defineProperty(window, 'location', {
      configurable: true,
      writable: true,
      value: originalLocation,
    });
  });

  it('decodes JWT payloads and enforces isTokenExpired offset window', () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const validToken = createJwt({ sub: 'u-1', name: '张工', exp: nowSec + 300 });
    const nearExpiryToken = createJwt({ sub: 'u-1', exp: nowSec + 30 });
    const expiredToken = createJwt({ sub: 'u-1', exp: nowSec - 10 });

    const decoded = parseJwtPayload(validToken);
    expect(decoded?.sub).toBe('u-1');
    expect(decoded?.name).toBe('张工');

    expect(parseJwtPayload('not-a-jwt')).toBeNull();
    expect(isTokenExpired(validToken)).toBe(false);
    expect(isTokenExpired(nearExpiryToken)).toBe(true);
    expect(isTokenExpired(nearExpiryToken, 10)).toBe(false);
    expect(isTokenExpired(expiredToken)).toBe(true);
    expect(isTokenExpired('')).toBe(true);
  });

  it('deduplicates concurrent refreshToken calls into a single fetchToken flight', async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const issuedToken = createJwt({ sub: 'u-100', exp: nowSec + 600 });

    let resolveToken!: (val: authApi.TokenResponse) => void;
    const deferredToken = new Promise<authApi.TokenResponse>((resolve) => {
      resolveToken = resolve;
    });

    vi.mocked(authApi.fetchToken).mockReturnValueOnce(deferredToken);
    vi.mocked(authApi.fetchMyProfile).mockResolvedValueOnce(createMockProfile());

    const authStore = useAuthStore();
    const p1 = authStore.refreshToken();
    const p2 = authStore.refreshToken();

    resolveToken({ access_token: issuedToken, token_type: 'Bearer', expires_in: 600 });

    const [t1, t2] = await Promise.all([p1, p2]);
    expect(t1).toBe(issuedToken);
    expect(t2).toBe(issuedToken);
    expect(authApi.fetchToken).toHaveBeenCalledTimes(1);
    expect(authApi.fetchMyProfile).toHaveBeenCalledTimes(1);
    expect(authStore.token).toBe(issuedToken);
    expect(authStore.currentUser?.username).toBe('alice');
    expect(authStore.authError).toBeNull();
  });

  it('blocks SSO redirect loop after 2 redirects within a 15-second window', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));

    const authStore = useAuthStore();

    expect(authStore.redirectToSso({ redirectPath: '/retrieval' })).toBe(true);
    expect(mockLocation.href).toBe('/oauth2/authorization/corp-sso');

    mockLocation.href = 'http://localhost/retrieval';
    vi.advanceTimersByTime(5000);
    expect(authStore.redirectToSso({ redirectPath: '/retrieval' })).toBe(true);
    expect(mockLocation.href).toBe('/oauth2/authorization/corp-sso');

    mockLocation.href = 'http://localhost/retrieval';
    vi.advanceTimersByTime(5000);
    expect(authStore.redirectToSso({ redirectPath: '/retrieval' })).toBe(false);
    expect(authStore.authError?.isLoopBlocked).toBe(true);
    expect(mockLocation.href).toBe('http://localhost/retrieval');

    // Past the 15s window, redirects recover
    vi.advanceTimersByTime(16000);
    expect(authStore.redirectToSso({ redirectPath: '/retrieval' })).toBe(true);
    expect(mockLocation.href).toBe('/oauth2/authorization/corp-sso');
  });

  it('clears in-memory credentials when refreshToken encounters 401 or 403', async () => {
    const authStore = useAuthStore();
    authStore.token = 'stale-token';
    authStore.currentUser = createMockProfile();

    vi.mocked(authApi.fetchToken).mockRejectedValueOnce({
      response: { status: 401, data: { detail: 'Session expired' } },
    });

    await expect(authStore.refreshToken({ redirectOnUnauthorized: false })).rejects.toBeDefined();
    expect(authStore.token).toBe('');
    expect(authStore.currentUser).toBeNull();
    expect(authStore.authError?.status).toBe(401);

    authStore.token = 'another-token';
    authStore.currentUser = createMockProfile();
    vi.mocked(authApi.fetchToken).mockRejectedValueOnce({
      response: { status: 403, data: { detail: 'Account revoked' } },
    });

    await expect(authStore.refreshToken({ redirectOnUnauthorized: false })).rejects.toBeDefined();
    expect(authStore.token).toBe('');
    expect(authStore.currentUser).toBeNull();
    expect(authStore.authError?.status).toBe(403);
  });
});
