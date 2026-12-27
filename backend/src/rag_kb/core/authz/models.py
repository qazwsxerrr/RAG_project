"""src/rag_kb/core/authz/models.py —— 极简带范围 RBAC 授权单元与权限上下文模型。"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, computed_field

from rag_kb.core.constants import KB_ACL_ACTIONS, SCOPE_WEIGHTS, Permissions, Scope
from rag_kb.db.models import KnowledgeBase


class RoleAuthorizationUnit(BaseModel):
    """单个有效的「角色 + 范围」直接授权单元"""

    assignment_id: str
    role_code: str
    role_name: str = ""
    scope: str  # ACL_ONLY | DEPARTMENT | ORG
    department_id: Optional[str] = None
    department_path: Optional[str] = None
    position_code: str = ""
    effective_clearance: int = 1
    permissions: List[str] = Field(default_factory=list)
    status: str = "ACTIVE"
    expires_at: Optional[str] = None

    def has_permission(self, permission: Any) -> bool:
        perm_val = permission.value if isinstance(permission, Permissions) else str(permission)
        return perm_val in self.permissions

    def has_action(self, action: str) -> bool:
        act = str(action or "").strip()
        return act in KB_ACL_ACTIONS and self.has_permission(act)


class EffectiveAuthzContext(BaseModel):
    """经 PostgreSQL 实时核验后的员工有效权限上下文 (cv=1)"""

    user_id: str
    tenant_id: str = "default_tenant"
    username: str
    is_active: bool = True
    dept_path: str = ""
    dept_paths: List[str] = Field(default_factory=list)
    dept_ids: List[str] = Field(default_factory=list)
    position_code: str = ""
    user_clearance_ceiling: int = 1
    role_assignments: List[RoleAuthorizationUnit] = Field(default_factory=list)
    roles: List[str] = Field(default_factory=list)
    perms: List[str] = Field(default_factory=list)
    authz_ver: int = 1
    policy_epoch: int = 1
    is_to_c: bool = False
    cv: int = 1
    token_iat_ms: int = 0
    token_exp: int = 0
    delegated_agent_id: Optional[str] = None

    @computed_field
    @property
    def effective_clearance(self) -> int:
        return int(self.user_clearance_ceiling)

    def has_permission(self, permission: Any) -> bool:
        """全局并集判断（仅限 UI 展示摘要或非范围型判定；严禁用于对象级或带范围的治理鉴权）"""
        perm_val = permission.value if isinstance(permission, Permissions) else str(permission)
        return any(u.status == "ACTIVE" and u.has_permission(perm_val) for u in self.role_assignments)

    def has_permission_with_min_scope(self, permission: Any, min_scope: str) -> bool:
        """带范围下界校验：存在至少一个 ACTIVE 授权单元同时持有该权限且 scope >= min_scope"""
        perm_val = permission.value if isinstance(permission, Permissions) else str(permission)
        min_w = SCOPE_WEIGHTS.get(str(min_scope or "").strip().upper(), 0)
        if min_w <= 0:
            return False
        return any(
            u.status == "ACTIVE"
            and u.has_permission(perm_val)
            and SCOPE_WEIGHTS.get(str(u.scope or "").strip().upper(), 0) >= min_w
            for u in self.role_assignments
        )

    def has_org_permission(self, permission: Any) -> bool:
        return self.has_permission_with_min_scope(permission, Scope.ORG.value)

    def managed_dept_paths(self, permission: Any) -> List[str]:
        """返回持有指定权限点且 scope == DEPARTMENT 的所有活跃部门路径（去重）"""
        perm_val = permission.value if isinstance(permission, Permissions) else str(permission)
        paths: List[str] = []
        seen = set()
        for u in self.role_assignments:
            if u.status != "ACTIVE" or not u.has_permission(perm_val):
                continue
            if str(u.scope or "").strip().upper() != Scope.DEPARTMENT.value:
                continue
            norm = normalize_dept_path(u.department_path)
            if norm and norm not in seen:
                seen.add(norm)
                paths.append(norm)
        return paths

    def units_for_action(self, action: str) -> List[RoleAuthorizationUnit]:
        act = str(action or "").strip()
        if act not in KB_ACL_ACTIONS:
            return []
        return [u for u in self.role_assignments if u.status == "ACTIVE" and u.has_action(act)]

    def to_ticket_snapshot(self) -> Dict[str, Any]:
        return {
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "username": self.username,
            "authz_ver": self.authz_ver,
            "policy_epoch": self.policy_epoch,
            "cv": 1,
            "token_iat_ms": self.token_iat_ms,
            "token_exp": self.token_exp,
            "delegated_agent_id": self.delegated_agent_id,
        }


@dataclass
class AccessibleKnowledgeBase:
    kb: KnowledgeBase
    source_type: str  # PUBLIC | DEPARTMENT | SHARED_ACL
    can_read: bool
    can_upload: bool
    can_review: bool
    can_delete: bool
    can_manage: bool
    allowed_upload_levels: List[int]
    can_classify: bool = False


def normalize_dept_path(raw_path: Optional[str]) -> str:
    if not raw_path:
        return ""
    trimmed = str(raw_path).strip()
    if not trimmed or trimmed == "/" or not trimmed.startswith("/"):
        return ""
    parts = [seg for seg in trimmed.split("/") if seg]
    return "/" + "/".join(parts) if parts else ""


def is_path_under_prefix(path: Optional[str], prefix: Optional[str]) -> bool:
    """按完整路径段校验 path 是否等于 prefix 或位于 prefix 子树下，杜绝 '/技术部' 误匹配 '/技术部2'"""
    norm_path = normalize_dept_path(path)
    norm_prefix = normalize_dept_path(prefix)
    if not norm_path or not norm_prefix:
        return False
    return norm_path == norm_prefix or norm_path.startswith(norm_prefix + "/")


def format_kb_full_path(dept_path: Optional[str], kb_name: Optional[str]) -> str:
    norm_dept = normalize_dept_path(dept_path)
    clean_kb = str(kb_name or "").strip().strip("/")
    if norm_dept and clean_kb:
        return f"{norm_dept}/{clean_kb}"
    return norm_dept or clean_kb
