"""backend/src/rag_kb/api/admin/common.py —— 权限治理公共校验与强审计原子提交 helper。"""

import uuid
from datetime import datetime
from typing import Any, Dict, Optional
from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.api.deps import EffectiveAuthzContext, publish_user_permission_changed_to_redis
from rag_kb.core.authz.models import normalize_dept_path
from rag_kb.core.constants import KB_ACL_ACTIONS, Permissions, VALID_SCOPES
from rag_kb.core.logging.audit import AuditWriteError
from rag_kb.db.models import Department, Position

VALID_VISIBILITIES = {"PUBLIC", "DEPARTMENT", "RESTRICTED"}
VALID_KB_STATUSES = {"ACTIVE", "ARCHIVED"}
VALID_SUBJECT_TYPES = {"USER", "DEPARTMENT", "ROLE"}
VALID_KB_ACTIONS = set(KB_ACL_ACTIONS)
VALID_GRANT_EFFECTS = {"ALLOW", "DENY"}


def require_any_perm(user: EffectiveAuthzContext, *perms: Permissions) -> None:
    if not any(user.has_permission(p) for p in perms):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【权限不足】需要以下任一权限点: [{', '.join(p.value for p in perms)}]",
        )


def iso_dt(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def parse_uuid(raw: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw).strip())
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"无效的 {label} UUID")


def validate_levels(min_lvl: int, default_lvl: int, max_lvl: int, visibility: Optional[str] = None) -> None:
    if not (1 <= min_lvl <= default_lvl <= max_lvl <= 4):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"密级区间非法，必须满足 1 <= min({min_lvl}) <= default({default_lvl}) <= max({max_lvl}) <= 4",
        )
    if visibility == "PUBLIC" and (min_lvl, default_lvl, max_lvl) != (1, 1, 1):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="全员公开知识库 (PUBLIC) 仅允许 L1 文档，密级区间必须为 [1, 1, 1]",
        )


def validate_scope(raw_scope: str) -> str:
    sc = str(raw_scope or "").strip().upper()
    if sc not in VALID_SCOPES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"无效的 scope: {sc}，仅支持 {sorted(VALID_SCOPES)}")
    return sc


async def load_active_department(
    db: AsyncSession,
    tenant_id: str,
    *,
    dept_id: Optional[uuid.UUID] = None,
    dept_path: Optional[str] = None,
) -> Optional[Department]:
    stmt = select(Department).where(Department.tenant_id == tenant_id, Department.status == "ACTIVE")
    if dept_id is not None:
        stmt = stmt.where(Department.id == dept_id)
    elif dept_path is not None:
        stmt = stmt.where(Department.path == normalize_dept_path(dept_path))
    else:
        return None
    return (await db.execute(stmt)).scalar_one_or_none()


async def validate_position_registered(db: AsyncSession, tenant_id: str, position_code: str) -> Position:
    code = str(position_code or "").strip().upper()
    pos = await db.get(Position, (tenant_id, code))
    if pos is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"职级 [{code}] 未在 sys_positions 注册")
    if not (int(pos.min_clearance) <= int(pos.default_clearance_level) <= int(pos.max_clearance)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【密级配置异常】职级 [{code}] 默认密级 L{pos.default_clearance_level} 超出区间 [L{pos.min_clearance}, L{pos.max_clearance}]",
        )
    return pos


async def commit_admin_tx(
    db: AsyncSession,
    user: EffectiveAuthzContext,
    action: str,
    resource_id: str,
    details: Dict[str, Any],
    *,
    target_uid: Optional[uuid.UUID] = None,
    precomputed_ver: Optional[int] = None,
    conflict_msg: Optional[str] = None,
) -> int:
    """统一原子提交治理变更：flush -> 递增 policy_epoch 或单用户 authz_version -> 强审计 -> commit"""
    import rag_kb.api.admin as admin_pkg

    try:
        await db.flush()
        if target_uid is not None:
            if precomputed_ver is not None:
                version_val = precomputed_ver
            else:
                row = (
                    await db.execute(
                        text("UPDATE sys_users SET authz_version = authz_version + 1 WHERE tenant_id = :tid AND id = :uid RETURNING authz_version"),
                        {"tid": user.tenant_id, "uid": target_uid},
                    )
                ).first()
                assert row is not None, f"目标员工 {target_uid} 版本推进失败"
                version_val = int(row[0])
            audit_extra = {"operator": user.username, "authz_version": version_val}
        else:
            row = (
                await db.execute(
                    text(
                        "INSERT INTO sys_tenant_policy_epochs (tenant_id, policy_epoch, updated_at) VALUES (:tid, 2, NOW()) "
                        "ON CONFLICT (tenant_id) DO UPDATE SET policy_epoch = sys_tenant_policy_epochs.policy_epoch + 1, updated_at = NOW() "
                        "RETURNING policy_epoch"
                    ),
                    {"tid": user.tenant_id},
                )
            ).first()
            version_val = int(row[0])
            audit_extra = {"operator": user.username, "policy_epoch": version_val}

        await admin_pkg.record_security_audit_in_tx(
            db=db,
            action=action,
            resource_id=resource_id,
            status="SUCCESS",
            details={**details, **audit_extra},
            tenant_id=user.tenant_id,
            user_id=user.user_id,
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict_msg or "记录已存在，违反唯一约束")
    except AuditWriteError as ae:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(ae))
    except Exception:
        await db.rollback()
        raise

    if target_uid is not None and precomputed_ver is None:
        await publish_user_permission_changed_to_redis(str(target_uid), authz_version=version_val)
    return version_val
