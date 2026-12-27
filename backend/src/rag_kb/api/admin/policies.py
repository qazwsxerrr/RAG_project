"""backend/src/rag_kb/api/admin/policies.py —— 极简职级密级与 RBAC 角色模板治理路由。"""

import json
from datetime import datetime, timezone
from typing import Any, Dict, List
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.api.admin.common import (
    commit_admin_tx,
    iso_dt,
    require_any_perm,
    validate_position_registered,
    validate_scope,
)
from rag_kb.api.admin.schemas import UpsertPositionReq, UpsertRoleReq
from rag_kb.api.deps import EffectiveAuthzContext, get_current_user_with_db
from rag_kb.core.constants import KNOWN_PERMISSION_VALUES, Permissions, SCOPE_WEIGHTS
from rag_kb.db.models import Position, Role
from rag_kb.db.session import get_db

router = APIRouter()


def _ser_position(p: Position) -> Dict[str, Any]:
    return {
        "tenantId": p.tenant_id,
        "positionCode": p.position_code,
        "positionName": p.position_name,
        "rankOrder": int(p.rank_order),
        "defaultClearanceLevel": int(p.default_clearance_level),
        "minClearance": int(p.min_clearance),
        "maxClearance": int(p.max_clearance),
        "isLocked": bool(p.is_locked),
        "description": p.description,
        "updatedAt": iso_dt(p.updated_at),
    }


def _ser_role(r: Role) -> Dict[str, Any]:
    return {
        "tenantId": r.tenant_id,
        "roleCode": r.role_code,
        "roleName": r.role_name,
        "maxScope": r.max_scope,
        "permissions": list(r.permissions or []),
        "permissionsJson": json.dumps(r.permissions or [], ensure_ascii=False),
        "allowedPositions": list(r.allowed_positions) if r.allowed_positions is not None else None,
    }


@router.get("/positions")
async def list_positions(
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.SYSTEM_ADMIN)
    rows = (
        await db.execute(
            select(Position).where(Position.tenant_id == user.tenant_id).order_by(Position.rank_order.asc(), Position.position_code.asc())
        )
    ).scalars().all()
    return [_ser_position(p) for p in rows]


@router.put("/positions")
async def upsert_position(
    req: UpsertPositionReq,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.SYSTEM_ADMIN)
    code = req.positionCode.strip().upper()
    existing = await db.get(Position, (user.tenant_id, code))
    if existing is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【安全拦截】职级 [{code}] 未注册，禁止新增未审批职级")

    old_level = int(existing.default_clearance_level)
    if code == user.position_code.upper() and req.defaultClearanceLevel > old_level:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【防自提权拦截】禁止上调自身所属职级 [{code}] 的默认密级")
    if existing.is_locked and req.defaultClearanceLevel != old_level:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【密级硬锁拦截】职级 [{code}] 已锁定为 L{old_level}，禁止修改")
    if not (int(existing.min_clearance) <= req.defaultClearanceLevel <= int(existing.max_clearance)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【密级上限拦截】职级 [{code}] 默认密级 L{req.defaultClearanceLevel} 超出允许区间 [L{existing.min_clearance}, L{existing.max_clearance}]",
        )

    existing.position_name = req.positionName.strip()
    existing.rank_order = req.rankOrder
    existing.default_clearance_level = req.defaultClearanceLevel
    existing.description = req.description
    existing.updated_at = datetime.now(timezone.utc)

    await commit_admin_tx(
        db,
        user,
        "ADMIN_POSITION_UPSERT",
        code,
        {"position_code": code, "previous_clearance": old_level, "new_clearance": req.defaultClearanceLevel, "reason": req.reason},
    )
    return _ser_position(existing)


@router.get("/roles")
async def list_roles(
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.KB_MANAGE, Permissions.SYSTEM_ADMIN)
    rows = (await db.execute(select(Role).where(Role.tenant_id == user.tenant_id).order_by(Role.role_code.asc()))).scalars().all()
    return [_ser_role(r) for r in rows]


@router.put("/roles")
async def upsert_role(
    req: UpsertRoleReq,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    if not user.has_org_permission(Permissions.SYSTEM_ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【范围越权拦截】维护租户级角色模板需要 ORG 范围的 system:admin 权限")
    code = req.roleCode.strip()
    max_scope = validate_scope(req.maxScope)

    clean_perms: List[str] = sorted({str(p).strip() for p in (req.permissions or []) if str(p).strip()})
    unknown = [p for p in clean_perms if p not in KNOWN_PERMISSION_VALUES]
    if unknown:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"包含未知或已下线权限点: {unknown}，仅支持 {sorted(KNOWN_PERMISSION_VALUES)}")

    missing = [p for p in clean_perms if not user.has_permission_with_min_scope(p, max_scope)]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【防越权授信拦截】禁止授予自身在 [{max_scope}] 及以上范围未持有的权限点: {missing}",
        )

    clean_allowed_positions = None
    if req.allowedPositions is not None:
        cleaned = sorted({str(p).strip().upper() for p in req.allowedPositions if str(p).strip()})
        for pcode in cleaned:
            await validate_position_registered(db, user.tenant_id, pcode)
        clean_allowed_positions = cleaned or None

    existing = await db.get(Role, (user.tenant_id, code))
    if existing is not None and code in (user.roles or []):
        if SCOPE_WEIGHTS.get(max_scope, 0) > SCOPE_WEIGHTS.get(existing.max_scope, 0):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【防自提权拦截】禁止扩大自身持有角色 [{code}] 的最大范围上界")

    if existing:
        existing.role_name = req.roleName.strip()
        existing.max_scope = max_scope
        existing.permissions = clean_perms
        existing.allowed_positions = clean_allowed_positions
        role = existing
    else:
        role = Role(
            tenant_id=user.tenant_id,
            role_code=code,
            role_name=req.roleName.strip(),
            max_scope=max_scope,
            permissions=clean_perms,
            allowed_positions=clean_allowed_positions,
        )
        db.add(role)

    await commit_admin_tx(
        db,
        user,
        "ADMIN_ROLE_UPSERT",
        code,
        {"role_code": code, "max_scope": max_scope, "permissions": clean_perms, "allowed_positions": clean_allowed_positions, "reason": req.reason},
    )
    return _ser_role(role)
