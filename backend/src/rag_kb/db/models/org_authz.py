"""src/rag_kb/db/models/org_authz.py —— 极简带范围 RBAC + 少量 ABAC 核心组织与权限 ORM 模型。

6 张核心权限表（单一职责，零岗位/套娃策略表）：
1. sys_departments: 多租户组织树
2. sys_positions: 职级默认密级与受控安全上下限 (min/max/is_locked)
3. sys_roles: 角色模板（7 原子权限点 + max_scope + 少数敏感角色 allowed_positions）
4. sys_users: 员工可信档案（position_code, is_active, authz_version）
5. sys_user_departments: 员工 IdP 可信部门归属
6. user_role_assignments: 员工直接角色分配（role_code + scope + department_id）
"""

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from rag_kb.db.base import Base


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _created_col(*, index: bool = False) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), default=_utc_now, index=index)


def _updated_col() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)


class TenantPolicyEpoch(Base):
    __tablename__ = "sys_tenant_policy_epochs"

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    policy_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    updated_at: Mapped[datetime] = _updated_col()


class Department(Base):
    __tablename__ = "sys_departments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_sys_departments_tenant_id"),
        UniqueConstraint("tenant_id", "path", name="uq_sys_departments_tenant_path"),
        ForeignKeyConstraint(
            ["tenant_id", "parent_id"],
            ["sys_departments.tenant_id", "sys_departments.id"],
            name="fk_sys_departments_tenant_parent",
        ),
        CheckConstraint("status IN ('ACTIVE', 'DISABLED')", name="chk_sys_departments_status"),
        Index("idx_sys_departments_tenant_path", "tenant_id", "path"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default_tenant", index=True)
    parent_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    path: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = _created_col()

    documents = relationship("Document", back_populates="department_rel")


class Position(Base):
    """职级字典与密级安全边界（内聚上下限与实习生硬锁，不再拆分独立策略表）"""

    __tablename__ = "sys_positions"
    __table_args__ = (
        CheckConstraint("default_clearance_level BETWEEN 1 AND 4", name="chk_sys_positions_level"),
        CheckConstraint("min_clearance BETWEEN 1 AND 4", name="chk_sys_positions_min_clearance"),
        CheckConstraint("max_clearance BETWEEN 1 AND 4", name="chk_sys_positions_max_clearance"),
        CheckConstraint("min_clearance <= max_clearance", name="chk_sys_positions_bounds"),
        CheckConstraint(
            "position_code <> 'INTERN_EXT' OR (min_clearance = 1 AND max_clearance = 1 AND is_locked = TRUE)",
            name="chk_sys_positions_intern_locked",
        ),
    )

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True, default="default_tenant")
    position_code: Mapped[str] = mapped_column(String(50), primary_key=True)
    position_name: Mapped[str] = mapped_column(String(100), nullable=False)
    rank_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    default_clearance_level: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    min_clearance: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    max_clearance: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=4)
    is_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = _updated_col()


class Role(Base):
    """RBAC 角色模板：定义动作清单、最大范围与少数敏感角色的职级准入"""

    __tablename__ = "sys_roles"
    __table_args__ = (
        CheckConstraint("max_scope IN ('ACL_ONLY', 'DEPARTMENT', 'ORG')", name="chk_sys_roles_max_scope"),
    )

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True, default="default_tenant")
    role_code: Mapped[str] = mapped_column(String(50), primary_key=True)
    role_name: Mapped[str] = mapped_column(String(100), nullable=False)
    max_scope: Mapped[str] = mapped_column(String(20), nullable=False, default="DEPARTMENT")
    permissions: Mapped[List[str]] = mapped_column(JSONB, nullable=False, default=list)
    allowed_positions: Mapped[Optional[List[str]]] = mapped_column(JSONB, nullable=True)


class UserRoleAssignment(Base):
    """员工直接角色分配（唯一授权单元）：谁 + 什么角色 + 在什么范围生效"""

    __tablename__ = "user_role_assignments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_ura_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["sys_users.tenant_id", "sys_users.id"],
            ondelete="CASCADE",
            name="fk_ura_user",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "role_code"],
            ["sys_roles.tenant_id", "sys_roles.role_code"],
            name="fk_ura_role",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "department_id"],
            ["sys_departments.tenant_id", "sys_departments.id"],
            name="fk_ura_dept",
        ),
        CheckConstraint("scope IN ('ACL_ONLY', 'DEPARTMENT', 'ORG')", name="chk_ura_scope"),
        CheckConstraint("source IN ('SEED', 'ADMIN')", name="chk_ura_source"),
        CheckConstraint("status IN ('ACTIVE', 'REVOKED', 'SUSPENDED')", name="chk_ura_status"),
        CheckConstraint("scope <> 'DEPARTMENT' OR department_id IS NOT NULL", name="chk_ura_dept_required"),
        CheckConstraint("scope = 'DEPARTMENT' OR department_id IS NULL", name="chk_ura_non_dept_null"),
        Index("idx_ura_tenant_user_status", "tenant_id", "user_id", "status"),
        Index(
            "uq_ura_active_direct",
            "tenant_id",
            "user_id",
            "role_code",
            "scope",
            text("COALESCE(department_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default_tenant")
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    role_code: Mapped[str] = mapped_column(String(50), nullable=False)
    scope: Mapped[str] = mapped_column(String(20), nullable=False)
    department_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="ADMIN")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    granted_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = _created_col()
    updated_at: Mapped[datetime] = _updated_col()


class SysUser(Base):
    __tablename__ = "sys_users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_sys_users_tenant_id"),
        UniqueConstraint("tenant_id", "id_source", "external_id", name="uq_sys_users_tenant_source_ext"),
        ForeignKeyConstraint(
            ["tenant_id", "position_code"],
            ["sys_positions.tenant_id", "sys_positions.position_code"],
            name="fk_sys_users_tenant_position",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default_tenant", index=True)
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    id_source: Mapped[str] = mapped_column(String(32), nullable=False)
    real_name: Mapped[str] = mapped_column(String(50), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    position_code: Mapped[str] = mapped_column(String(50), nullable=False)
    authz_version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created_col()


class UserDepartment(Base):
    __tablename__ = "sys_user_departments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", "department_id", name="uq_user_dept"),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["sys_users.tenant_id", "sys_users.id"],
            ondelete="CASCADE",
            name="fk_user_dept_user",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "department_id"],
            ["sys_departments.tenant_id", "sys_departments.id"],
            ondelete="CASCADE",
            name="fk_user_dept_dept",
        ),
        Index("idx_sys_user_departments_tenant_user", "tenant_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default_tenant")
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    department_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    dept_path: Mapped[str] = mapped_column(String(255), nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = _created_col()


class AuditLog(Base):
    __tablename__ = "sys_audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default_tenant", index=True)
    user_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    resource_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="SUCCESS", index=True)
    error_msg: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    details: Mapped[Dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = _created_col(index=True)
