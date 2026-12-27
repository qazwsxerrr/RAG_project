export type Scope = 'ACL_ONLY' | 'DEPARTMENT' | 'ORG';
export type KbAction = 'kb:retrieve' | 'doc:upload' | 'doc:review' | 'doc:delete' | 'kb:manage';
export type KbVisibility = 'PUBLIC' | 'DEPARTMENT' | 'RESTRICTED';

export const SCOPE_LABELS: Record<Scope, string> = {
  ORG: '全公司 (ORG)',
  DEPARTMENT: '部门及下级 (DEPARTMENT)',
  ACL_ONLY: '仅指定库例外 (ACL_ONLY)',
};

export const KB_ACTION_LABELS: Record<KbAction, string> = {
  'kb:retrieve': '查阅与检索',
  'doc:upload': '上传入库',
  'doc:review': '人工审核',
  'doc:delete': '删除文档',
  'kb:manage': '管理与授权',
};

export type KbSourceType = 'PUBLIC' | 'DEPARTMENT' | 'SHARED_ACL';
export type GrantSubjectType = 'USER' | 'DEPARTMENT' | 'ROLE';
export type GrantEffect = 'ALLOW' | 'DENY';

export interface RoleAuthorizationUnit {
  assignment_id: string;
  role_code: string;
  role_name?: string;
  scope: Scope;
  department_id?: string | null;
  department_path?: string | null;
  position_code: string;
  effective_clearance: number;
  permissions: string[];
  status: string;
  expires_at?: string | null;
}

export interface AccessibleKnowledgeBase {
  id: string;
  tenant_id: string;
  name: string;
  description?: string | null;
  owner_department_id?: string | null;
  owner_dept_path: string;
  visibility: KbVisibility;
  source_type: KbSourceType;
  min_classification_level: number;
  default_doc_level: number;
  max_doc_level: number;
  status: string;
  can_read: boolean;
  can_upload: boolean;
  can_review: boolean;
  can_delete: boolean;
  can_manage: boolean;
  allowed_upload_levels: number[];
}

export interface AdminDepartment {
  id: string;
  tenantId: string;
  parentId?: string | null;
  name: string;
  path: string;
  sortOrder: number;
  status: 'ACTIVE' | 'DISABLED';
  createdAt?: string;
}

export interface AdminPosition {
  tenantId: string;
  positionCode: string;
  positionName: string;
  rankOrder: number;
  defaultClearanceLevel: number;
  minClearance: number;
  maxClearance: number;
  isLocked: boolean;
  description?: string | null;
  updatedAt?: string;
}

export interface AdminRole {
  tenantId: string;
  roleCode: string;
  roleName: string;
  maxScope: Scope;
  permissions: string[];
  permissionsJson: string;
  allowedPositions?: string[] | null;
}

export interface AdminUserRoleAssignment {
  assignmentId: string;
  userId: string;
  roleCode: string;
  roleName?: string | null;
  scope: Scope;
  departmentId?: string | null;
  departmentPath?: string | null;
  positionCode: string;
  effectiveClearance: number;
  permissions: string[];
  source: string;
  status: 'ACTIVE' | 'REVOKED' | 'SUSPENDED';
  expiresAt?: string | null;
  reason?: string | null;
  grantedBy?: string | null;
  createdAt?: string;
}

export interface AdminUserDirectoryItem {
  userId: string;
  username: string;
  primaryDeptPath: string;
}

export interface AdminUserSummary {
  userId: string;
  tenantId: string;
  externalId?: string | null;
  username: string;
  isActive: boolean;
  positionCode: string;
  positionName: string;
  userClearanceCeiling: number;
  effectiveClearanceLevel: number;
  authzVersion: number;
  primaryDeptPath: string;
  effectiveDeptPaths: string[];
  roleAssignments: AdminUserRoleAssignment[];
  lastLoginAt?: string | null;
  createdAt?: string;
}

export interface AdminKnowledgeBase {
  id: string;
  tenantId: string;
  name: string;
  description?: string | null;
  ownerDepartmentId?: string | null;
  ownerDeptPath: string;
  visibility: KbVisibility;
  minClassificationLevel: number;
  defaultDocLevel: number;
  maxDocLevel: number;
  status: 'ACTIVE' | 'ARCHIVED';
  createdBy?: string | null;
  createdAt?: string;
  updatedAt?: string;
}

export interface AdminKbGrant {
  id: string;
  tenantId: string;
  kbId: string;
  subjectType: GrantSubjectType;
  subjectId: string;
  subjectDeptPath?: string | null;
  includeSubDepts: boolean;
  action: KbAction;
  effect: GrantEffect;
  expiresAt?: string | null;
  reason?: string | null;
  grantedBy?: string | null;
  createdAt?: string;
}

export interface AdminAuditLog {
  id: string;
  requestId: string;
  tenantId: string;
  userId?: string | null;
  action: string;
  resourceId?: string | null;
  durationMs: number;
  status: string;
  errorMsg?: string | null;
  detailsJson: string;
  createdAt?: string;
}

export const CLASSIFICATION_META: Record<number, { code: string; label: string; short: string }> = {
  1: { code: 'L1', label: 'L1 全员公开', short: '公开' },
  2: { code: 'L2', label: 'L2 部门内部', short: '内部' },
  3: { code: 'L3', label: 'L3 管理层机密', short: '机密' },
  4: { code: 'L4', label: 'L4 核心绝密', short: '绝密' },
};
