import { defineStore } from 'pinia';
import { ref } from 'vue';
import { fetchMyProfile, fetchToken, logout as apiLogout, type UserProfile } from '../api/auth';
import { getErrorMessage } from '../utils/errors';

export const PERMISSIONS = {
  KB_RETRIEVE: 'kb:retrieve',
  DOC_UPLOAD: 'doc:upload',
  DOC_REVIEW: 'doc:review',
  DOC_DELETE: 'doc:delete',
  KB_MANAGE: 'kb:manage',
  DOC_CLASSIFY: 'doc:classify',
  SYSTEM_ADMIN: 'system:admin',
} as const;

export const GOVERNANCE_PERMISSIONS = [
  PERMISSIONS.KB_MANAGE,
  PERMISSIONS.SYSTEM_ADMIN,
] as const;

export function parseJwtPayload(token: string): Record<string, unknown> | null {
  try {
    const parts = token.split('.');
    if (parts.length !== 3) return null;
    const base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    const jsonPayload = decodeURIComponent(
      atob(base64)
        .split('')
        .map((c) => '%' + ('00' + c.charCodeAt(0).toString(16)).slice(-2))
        .join('')
    );
    const parsed: unknown = JSON.parse(jsonPayload);
    return typeof parsed === 'object' && parsed !== null
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

export function isTokenExpired(token: string, offsetSeconds = 60): boolean {
  if (!token || !token.trim()) return true;
  const payload = parseJwtPayload(token);
  if (!payload || typeof payload.exp !== 'number') return true;
  return payload.exp <= Math.floor(Date.now() / 1000) + offsetSeconds;
}

let refreshPromise: Promise<string> | null = null;

const SSO_LOOP_STORAGE_KEY = 'rag_sso_redirect_timestamps';
const SSO_LOOP_WINDOW_MS = 15000;
const SSO_MAX_REDIRECTS_IN_WINDOW = 2;

export interface AuthErrorState {
  status: number | null;
  message: string;
  isLoopBlocked?: boolean;
}

export interface RefreshTokenOptions {
  redirectOnUnauthorized?: boolean;
}

function readRecentSsoRedirects(): number[] {
  try {
    const raw = sessionStorage.getItem(SSO_LOOP_STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const cutoff = Date.now() - SSO_LOOP_WINDOW_MS;
    return parsed.map(Number).filter((ts) => Number.isFinite(ts) && ts >= cutoff);
  } catch {
    return [];
  }
}

function extractAuthErrorInfo(err: unknown): { status: number | null; message: string } {
  let status: number | null = null;
  if (typeof err === 'object' && err !== null && 'response' in err) {
    const resp = (err as { response?: unknown }).response;
    if (typeof resp === 'object' && resp !== null && 'status' in resp) {
      const rawStatus = (resp as { status?: unknown }).status;
      if (typeof rawStatus === 'number') {
        status = rawStatus;
      }
    }
  }
  const fallback = status
    ? `鉴权服务返回异常状态 (HTTP ${status})`
    : '无法连接鉴权服务，请检查网络或服务状态';
  const message = getErrorMessage(err, fallback);
  return { status, message };
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref<string>('');
  const currentUser = ref<UserProfile | null>(null);
  const interceptAlert = ref<string>('');
  const isPermissionDenied = ref<boolean>(false);
  const authError = ref<AuthErrorState | null>(null);

  const clearSsoLoopGuard = () => {
    try {
      sessionStorage.removeItem(SSO_LOOP_STORAGE_KEY);
    } catch {
      // ignore
    }
  };

  const redirectToSso = (options?: { redirectPath?: string }): boolean => {
    if (options?.redirectPath && options.redirectPath !== '/auth/callback') {
      sessionStorage.setItem('rag_auth_redirect', options.redirectPath);
    }
    const recent = readRecentSsoRedirects();
    if (recent.length >= SSO_MAX_REDIRECTS_IN_WINDOW) {
      authError.value = {
        status: authError.value?.status ?? 401,
        message: '检测到连续 SSO 登录重定向循环，已自动停止跳转。请点击“重新登录 / 切换账号”或检查浏览器 Cookie 与鉴权服务状态。',
        isLoopBlocked: true,
      };
      return false;
    }
    try {
      sessionStorage.setItem(SSO_LOOP_STORAGE_KEY, JSON.stringify([...recent, Date.now()]));
    } catch {
      // ignore
    }
    window.location.href = '/oauth2/authorization/corp-sso';
    return true;
  };

  const refreshToken = async (options?: RefreshTokenOptions): Promise<string> => {
    if (refreshPromise) return refreshPromise;

    const shouldRedirectOn401 =
      options?.redirectOnUnauthorized !== false &&
      window.location.pathname !== '/auth/callback';

    refreshPromise = (async () => {
      try {
        const resp = await fetchToken();
        if (!resp?.access_token) {
          throw new Error('鉴权中心未返回有效 access_token');
        }
        const profile = await fetchMyProfile(resp.access_token);
        if (!profile || !profile.user_id) {
          throw new Error('权限服务返回的实时权限上下文缺少必要身份字段');
        }
        const ceiling = Number(profile.user_clearance_ceiling ?? profile.effective_clearance ?? 1);
        const deptPaths = Array.isArray(profile.dept_paths) ? profile.dept_paths.map(String) : [];

        token.value = resp.access_token;
        isPermissionDenied.value = false;
        authError.value = null;
        clearSsoLoopGuard();
        currentUser.value = {
          user_id: String(profile.user_id),
          tenant_id: String(profile.tenant_id || 'default_tenant'),
          username: String(profile.username || ''),
          dept_path: profile.dept_path || deptPaths[0] || '',
          dept_paths: deptPaths,
          position_code: String(profile.position_code || ''),
          user_clearance_ceiling: ceiling,
          effective_clearance: ceiling,
          clearance_level: ceiling,
          role_assignments: Array.isArray(profile.role_assignments) ? profile.role_assignments : [],
          authz_ver: Number(profile.authz_ver ?? 1),
          policy_epoch: Number(profile.policy_epoch ?? 1),
          roles: Array.isArray(profile.roles) ? profile.roles.map(String) : [],
          perms: Array.isArray(profile.perms) ? profile.perms.map(String) : [],
          is_to_c: Boolean(profile.is_to_c),
          cv: Number(profile.cv ?? 1),
        };
        return resp.access_token;
      } catch (err: unknown) {
        const { status, message } = extractAuthErrorInfo(err);
        authError.value = { status, message };
        if (status === 401 || status === 403) {
          token.value = '';
          currentUser.value = null;
        }
        if (shouldRedirectOn401 && status === 401) {
          redirectToSso({ redirectPath: window.location.pathname + window.location.search });
        }
        throw err;
      } finally {
        refreshPromise = null;
      }
    })();

    return refreshPromise;
  };

  const logout = async () => {
    let rpLogoutUrl = '';
    try {
      const resp = await apiLogout();
      if (resp && typeof resp.logout_url === 'string' && resp.logout_url.trim()) {
        rpLogoutUrl = resp.logout_url.trim();
      }
    } catch {
      // ignore
    } finally {
      token.value = '';
      currentUser.value = null;
      interceptAlert.value = '';
      isPermissionDenied.value = false;
      localStorage.removeItem('rag_active_session_id');
      sessionStorage.removeItem('rag_auth_redirect');
      clearSsoLoopGuard();
      window.location.href = rpLogoutUrl || '/oauth2/authorization/corp-sso';
    }
  };

  const hasPermission = (perm: string): boolean => {
    const units = currentUser.value?.role_assignments || [];
    if (units.length > 0) {
      return units.some((u) => u.status === 'ACTIVE' && u.permissions.includes(perm));
    }
    return (currentUser.value?.perms || []).includes(perm);
  };

  const hasAnyPermission = (permsToCheck: readonly string[]): boolean =>
    permsToCheck.some((p) => hasPermission(p));

  const canAccessGovernance = (): boolean => hasAnyPermission(GOVERNANCE_PERMISSIONS);

  const isOrgWideKbOperator = (): boolean => {
    const units = currentUser.value?.role_assignments || [];
    return units.some(
      (u) => u.status === 'ACTIVE' && u.scope === 'ORG' && u.permissions.includes(PERMISSIONS.KB_MANAGE)
    );
  };

  const manageableDeptPrefixes = (): string[] => {
    const units = currentUser.value?.role_assignments || [];
    const prefixes: string[] = [];
    for (const u of units) {
      if (u.status !== 'ACTIVE' || !u.permissions.includes(PERMISSIONS.KB_MANAGE)) continue;
      if (u.scope === 'DEPARTMENT' && u.department_path && !prefixes.includes(u.department_path)) {
        prefixes.push(u.department_path);
      }
    }
    return prefixes;
  };

  return {
    token,
    currentUser,
    interceptAlert,
    isPermissionDenied,
    authError,
    hasPermission,
    hasAnyPermission,
    canAccessGovernance,
    isOrgWideKbOperator,
    manageableDeptPrefixes,
    refreshToken,
    logout,
    redirectToSso,
  };
});
