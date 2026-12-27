import { apiClient } from './client';
import type {
  AccessibleKnowledgeBase,
  AdminAuditLog,
  AdminDepartment,
  AdminKbGrant,
  AdminKnowledgeBase,
  AdminPosition,
  AdminRole,
  AdminUserDirectoryItem,
  AdminUserRoleAssignment,
  AdminUserSummary,
  GrantEffect,
  GrantSubjectType,
  KbAction,
  KbVisibility,
  Scope,
} from '../types/authz';

export interface AccessControlActionResult {
  status?: string;
  message?: string;
  [key: string]: unknown;
}

export const accessControlApi = {
  async listAccessibleKnowledgeBases(action: KbAction = 'kb:retrieve'): Promise<AccessibleKnowledgeBase[]> {
    return apiClient.get('/knowledge-bases', { params: { action } });
  },

  async listDepartments(): Promise<AdminDepartment[]> {
    return apiClient.get('/admin/departments');
  },
  async listUsers(): Promise<AdminUserSummary[]> {
    return apiClient.get('/admin/users');
  },
  async listUserDirectory(): Promise<AdminUserDirectoryItem[]> {
    return apiClient.get('/admin/users/directory');
  },
  async revokeUser(userId: string, reason?: string): Promise<AccessControlActionResult> {
    return apiClient.post(`/admin/users/${userId}/revoke`, { reason });
  },
  async restoreUser(userId: string): Promise<AccessControlActionResult> {
    return apiClient.delete(`/admin/users/${userId}/revoke`);
  },

  async listPositions(): Promise<AdminPosition[]> {
    return apiClient.get('/admin/positions');
  },
  async upsertPosition(payload: {
    positionCode: string;
    positionName: string;
    rankOrder: number;
    defaultClearanceLevel: number;
    description?: string;
    reason?: string;
  }): Promise<AdminPosition> {
    return apiClient.put('/admin/positions', payload);
  },

  async listRoles(): Promise<AdminRole[]> {
    return apiClient.get('/admin/roles');
  },
  async upsertRole(payload: {
    roleCode: string;
    roleName: string;
    maxScope: Scope;
    permissions: string[];
    allowedPositions?: string[] | null;
    reason?: string;
  }): Promise<AdminRole> {
    return apiClient.put('/admin/roles', payload);
  },

  async listUserAssignments(userId: string): Promise<AdminUserRoleAssignment[]> {
    return apiClient.get(`/admin/users/${userId}/assignments`);
  },
  async createUserAssignment(
    userId: string,
    payload: {
      roleCode: string;
      scope: Scope;
      departmentId?: string;
      expiresAt?: string | null;
      reason?: string;
    }
  ): Promise<AdminUserRoleAssignment> {
    return apiClient.post(`/admin/users/${userId}/assignments`, payload);
  },
  async revokeUserAssignment(userId: string, assignmentId: string): Promise<AccessControlActionResult> {
    return apiClient.delete(`/admin/users/${userId}/assignments/${assignmentId}`);
  },

  async listKnowledgeBases(): Promise<AdminKnowledgeBase[]> {
    return apiClient.get('/admin/knowledge-bases');
  },
  async createKnowledgeBase(payload: {
    name: string;
    description?: string;
    ownerDepartmentId?: string;
    ownerDeptPath?: string;
    visibility: KbVisibility;
    minClassificationLevel: number;
    defaultDocLevel: number;
    maxDocLevel: number;
    reason?: string;
  }): Promise<AdminKnowledgeBase> {
    return apiClient.post('/admin/knowledge-bases', payload);
  },
  async deleteKnowledgeBase(kbId: string): Promise<AccessControlActionResult> {
    return apiClient.delete(`/admin/knowledge-bases/${kbId}`);
  },
  async listKbGrants(kbId: string): Promise<AdminKbGrant[]> {
    return apiClient.get(`/admin/knowledge-bases/${kbId}/grants`);
  },
  async createKbGrant(
    kbId: string,
    payload: {
      subjectType: GrantSubjectType;
      subjectId: string;
      subjectDepartmentId?: string | null;
      includeSubDepts?: boolean;
      action: KbAction;
      effect: GrantEffect;
      expiresAt?: string | null;
      reason?: string;
    }
  ): Promise<AdminKbGrant> {
    return apiClient.post(`/admin/knowledge-bases/${kbId}/grants`, payload);
  },
  async deleteKbGrant(kbId: string, grantId: string): Promise<AccessControlActionResult> {
    return apiClient.delete(`/admin/knowledge-bases/${kbId}/grants/${grantId}`);
  },

  async listAuditLogs(params?: { action?: string; status?: string; limit?: number }): Promise<AdminAuditLog[]> {
    return apiClient.get('/admin/audit-logs', { params });
  },
};
