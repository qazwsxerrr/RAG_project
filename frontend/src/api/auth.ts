import axios from 'axios';
import type { RoleAuthorizationUnit } from '../types/authz';

export const adminClient = axios.create({
  baseURL: '/api/admin',
  timeout: 15000,
  withCredentials: true,
  headers: {
    'Content-Type': 'application/json',
  },
});

export interface TokenResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
}

export interface UserProfile {
  user_id: string;
  tenant_id: string;
  username: string;
  dept_path: string;
  dept_paths: string[];
  position_code: string;
  user_clearance_ceiling: number;
  effective_clearance?: number;
  clearance_level: number;
  role_assignments: RoleAuthorizationUnit[];
  authz_ver: number;
  policy_epoch: number;
  roles: string[];
  perms: string[];
  is_to_c: boolean;
  cv: number;
}

/** 凭会话 Cookie 向 Java 认证中心换取最小身份 JWT (10min) */
export async function fetchToken(): Promise<TokenResponse> {
  const resp = await adminClient.post<TokenResponse>('/auth/token');
  return resp.data;
}

/** 凭最小身份 JWT 向 Python 权限真源拉取当前登录员工实时权限上下文 */
export async function fetchMyProfile(accessToken: string): Promise<UserProfile> {
  const resp = await axios.get<UserProfile>('/api/v1/auth/me', {
    timeout: 15000,
    headers: {
      Authorization: `Bearer ${accessToken}`,
      'Content-Type': 'application/json',
    },
  });
  return resp.data;
}

export interface LogoutResponse {
  code?: number;
  message?: string;
  logout_url?: string;
}

/** 登出会话（返回 Keycloak RP-Initiated Logout 地址） */
export async function logout(): Promise<LogoutResponse> {
  const resp = await adminClient.post<LogoutResponse>('/auth/logout');
  return resp.data || {};
}
