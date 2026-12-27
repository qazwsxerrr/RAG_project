"""backend/src/rag_kb/api/admin/users.py —— 部门目录、员工直接角色分配、账号停用恢复与审计日志路由。"""

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, desc, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.api.admin.common import (
    commit_admin_tx,
    iso_dt,
    load_active_department,
    parse_uuid,
    require_any_perm,
    validate_position_registered,
    validate_scope,
)
from rag_kb.api.admin.schemas import CreateUserAssignmentReq, RevokeUserRequest
from rag_kb.api.deps import (
    EffectiveAuthzContext,
    get_current_user_with_db,
    restore_user_access,
    revoke_user_access,
)
from rag_kb.core.authz.models import is_path_under_prefix, normalize_dept_path
from rag_kb.core.constants import Permissions, Scope, is_scope_within
from rag_kb.db.models import AuditLog, Department, Position, Role, SysUser, UserDepartment, UserRoleAssignment
from rag_kb.db.session import get_db

router = APIRouter()


@router.get("/departments")
async def list_admin_departments(
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.KB_MANAGE, Permissions.SYSTEM_ADMIN)
    rows = (
        await db.execute(
            select(Department).where(Department.tenant_id == user.tenant_id).order_by(Department.sort_order.asc(), Department.path.asc())
        )
    ).scalars().all()
    return [
        {
            "id": str(d.id),
            "tenantId": d.tenant_id,
            "parentId": str(d.parent_id) if d.parent_id else None,
            "name": d.name,
            "path": d.path,
            "sortOrder": int(d.sort_order or 0),
            "status": d.status,
            "createdAt": iso_dt(d.created_at),
        }
        for d in rows
    ]


async def _load_user_assignments_view(
    db: AsyncSession,
    tenant_id: str,
    user_ids: List[uuid.UUID],
    *,
    pos_map: Optional[Dict[str, Position]] = None,
    user_map: Optional[Dict[uuid.UUID, SysUser]] = None,
) -> Dict[uuid.UUID, List[Dict[str, Any]]]:
    if not user_ids:
        return {}
    assigns = (
        await db.execute(
            select(UserRoleAssignment)
            .where(UserRoleAssignment.tenant_id == tenant_id, UserRoleAssignment.user_id.in_(user_ids))
            .order_by(UserRoleAssignment.created_at.asc())
        )
    ).scalars().all()
    if not assigns:
        return {}

    dept_map = {d.id: d for d in (await db.execute(select(Department).where(Department.tenant_id == tenant_id))).scalars().all()}
    role_map = {r.role_code: r for r in (await db.execute(select(Role).where(Role.tenant_id == tenant_id))).scalars().all()}
    if pos_map is None:
        pos_map = {p.position_code: p for p in (await db.execute(select(Position).where(Position.tenant_id == tenant_id))).scalars().all()}
    if user_map is None:
        user_map = {
            u.id: u
            for u in (await db.execute(select(SysUser).where(SysUser.tenant_id == tenant_id, SysUser.id.in_(user_ids)))).scalars().all()
        }

    result: Dict[uuid.UUID, List[Dict[str, Any]]] = {}
    for a in assigns:
        u_obj = user_map.get(a.user_id)
        u_pos = pos_map.get(u_obj.position_code) if u_obj else None
        role = role_map.get(a.role_code)
        eff_dept = dept_map.get(a.department_id) if a.department_id else None
        result.setdefault(a.user_id, []).append({
            "assignmentId": str(a.id),
            "userId": str(a.user_id),
            "roleCode": a.role_code,
            "roleName": role.role_name if role else a.role_code,
            "scope": a.scope,
            "departmentId": str(eff_dept.id) if eff_dept else None,
            "departmentPath": eff_dept.path if eff_dept else None,
            "positionCode": u_obj.position_code if u_obj else "",
            "effectiveClearance": int(u_pos.default_clearance_level) if u_pos else 1,
            "permissions": list(role.permissions or []) if role else [],
            "source": a.source,
            "status": a.status,
            "expiresAt": iso_dt(a.expires_at),
            "reason": a.reason,
            "grantedBy": a.granted_by,
            "createdAt": iso_dt(a.created_at),
        })
    return result


@router.get("/users/directory")
async def list_user_directory(
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """脱敏选人目录（仅供单库 ACL 授权抽屉跨部门选人，严禁返回工号、密级与角色分配明细）"""
    require_any_perm(user, Permissions.KB_MANAGE, Permissions.SYSTEM_ADMIN)
    tid = user.tenant_id
    users = (
        await db.execute(select(SysUser).where(SysUser.tenant_id == tid, SysUser.is_active.is_(True)).order_by(SysUser.real_name.asc()))
    ).scalars().all()
    dept_rows = (
        await db.execute(
            select(UserDepartment.user_id, Department.path, UserDepartment.is_primary)
            .select_from(UserDepartment)
            .join(Department, and_(Department.tenant_id == UserDepartment.tenant_id, Department.id == UserDepartment.department_id))
            .where(UserDepartment.tenant_id == tid, Department.status == "ACTIVE")
            .order_by(UserDepartment.is_primary.desc(), Department.path.asc())
        )
    ).all()
    primary_by_user: Dict[uuid.UUID, str] = {}
    for uid, raw_path, is_primary in dept_rows:
        norm = normalize_dept_path(raw_path)
        if norm and (is_primary or uid not in primary_by_user):
            primary_by_user[uid] = norm
    return [
        {
            "userId": str(u.id),
            "username": u.real_name,
            "primaryDeptPath": primary_by_user.get(u.id, ""),
        }
        for u in users
    ]


@router.get("/users")
async def list_synced_users(
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.KB_MANAGE, Permissions.SYSTEM_ADMIN)
    is_org_admin = user.has_org_permission(Permissions.SYSTEM_ADMIN)
    managed_paths = [] if is_org_admin else list(dict.fromkeys(
        user.managed_dept_paths(Permissions.SYSTEM_ADMIN) + user.managed_dept_paths(Permissions.KB_MANAGE)
    ))
    if not is_org_admin and not managed_paths:
        return []

    tid = user.tenant_id
    pos_map = {p.position_code: p for p in (await db.execute(select(Position).where(Position.tenant_id == tid))).scalars().all()}
    users = (await db.execute(select(SysUser).where(SysUser.tenant_id == tid).order_by(SysUser.created_at.desc()))).scalars().all()
    dept_rows = (
        await db.execute(
            select(UserDepartment.user_id, Department.path, UserDepartment.is_primary)
            .select_from(UserDepartment)
            .join(Department, and_(Department.tenant_id == UserDepartment.tenant_id, Department.id == UserDepartment.department_id))
            .where(UserDepartment.tenant_id == tid, Department.status == "ACTIVE")
            .order_by(UserDepartment.is_primary.desc(), Department.path.asc())
        )
    ).all()

    depts_by_user: Dict[uuid.UUID, List[str]] = {}
    primary_by_user: Dict[uuid.UUID, str] = {}
    for uid, raw_path, is_primary in dept_rows:
        norm = normalize_dept_path(raw_path)
        if not norm:
            continue
        if is_primary and uid not in primary_by_user:
            primary_by_user[uid] = norm
        bucket = depts_by_user.setdefault(uid, [])
        if norm not in bucket:
            bucket.append(norm)

    if not is_org_admin:
        users = [
            u for u in users
            if any(is_path_under_prefix(dp, mp) for dp in depts_by_user.get(u.id, []) for mp in managed_paths)
        ]

    user_map = {u.id: u for u in users}
    assigns_by_user = await _load_user_assignments_view(db, tid, list(user_map.keys()), pos_map=pos_map, user_map=user_map)
    if not is_org_admin:
        for uid, items in assigns_by_user.items():
            assigns_by_user[uid] = [
                a for a in items
                if a.get("departmentPath") and any(is_path_under_prefix(a["departmentPath"], mp) for mp in managed_paths)
            ]

    return [
        {
            "userId": str(u.id),
            "tenantId": u.tenant_id,
            "externalId": u.external_id if is_org_admin else None,
            "username": u.real_name,
            "isActive": bool(u.is_active),
            "positionCode": u.position_code,
            "positionName": pos_map[u.position_code].position_name if u.position_code in pos_map else u.position_code,
            "userClearanceCeiling": int(pos_map[u.position_code].default_clearance_level) if u.position_code in pos_map else 1,
            "effectiveClearanceLevel": int(pos_map[u.position_code].default_clearance_level) if u.position_code in pos_map else 1,
            "authzVersion": int(u.authz_version),
            "primaryDeptPath": primary_by_user.get(u.id, ""),
            "effectiveDeptPaths": (
                depts_by_user.get(u.id, [])
                if is_org_admin
                else [dp for dp in depts_by_user.get(u.id, []) if any(is_path_under_prefix(dp, mp) for mp in managed_paths)]
            ),
            "roleAssignments": assigns_by_user.get(u.id, []),
            "lastLoginAt": iso_dt(u.last_login_at),
            "createdAt": iso_dt(u.created_at),
        }
        for u in users
    ]


@router.get("/users/{user_id}/assignments")
async def list_user_assignments(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.SYSTEM_ADMIN, Permissions.KB_MANAGE)
    is_org_admin = user.has_org_permission(Permissions.SYSTEM_ADMIN)
    target_uid = parse_uuid(user_id, "user_id")
    target = (await db.execute(select(SysUser).where(SysUser.tenant_id == user.tenant_id, SysUser.id == target_uid))).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="目标员工不存在或不属于当前租户")
    items = (await _load_user_assignments_view(db, user.tenant_id, [target_uid], user_map={target_uid: target})).get(target_uid, [])
    if is_org_admin:
        return items

    managed_paths = list(dict.fromkeys(
        user.managed_dept_paths(Permissions.SYSTEM_ADMIN) + user.managed_dept_paths(Permissions.KB_MANAGE)
    ))
    target_depts = [
        normalize_dept_path(dp)
        for dp in (
            await db.execute(
                select(Department.path)
                .select_from(UserDepartment)
                .join(Department, and_(Department.tenant_id == UserDepartment.tenant_id, Department.id == UserDepartment.department_id))
                .where(UserDepartment.tenant_id == user.tenant_id, UserDepartment.user_id == target_uid, Department.status == "ACTIVE")
            )
        ).scalars().all()
        if normalize_dept_path(dp)
    ]
    if not any(is_path_under_prefix(dp, mp) for dp in target_depts for mp in managed_paths):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【范围隔离拦截】无权查看非管辖部门员工的角色分配明细")
    return [
        a for a in items
        if a.get("departmentPath") and any(is_path_under_prefix(a["departmentPath"], mp) for mp in managed_paths)
    ]


@router.post("/users/{user_id}/assignments", status_code=status.HTTP_201_CREATED)
async def create_user_assignment(
    user_id: str,
    req: CreateUserAssignmentReq,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """直接给员工分配「角色 + 范围」"""
    require_any_perm(user, Permissions.SYSTEM_ADMIN)
    target_uid = parse_uuid(user_id, "user_id")
    target = (await db.execute(select(SysUser).where(SysUser.tenant_id == user.tenant_id, SysUser.id == target_uid))).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="目标员工不存在或不属于当前租户")

    await validate_position_registered(db, user.tenant_id, target.position_code)
    target_pos = str(target.position_code or "").strip().upper()

    r_code = req.roleCode.strip()
    role = await db.get(Role, (user.tenant_id, r_code))
    if role is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"角色模板 [{r_code}] 不存在")

    scope = validate_scope(req.scope)
    if not is_scope_within(scope, role.max_scope):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【范围越界拦截】分配范围 [{scope}] 超出角色 [{r_code}] 上界 [{role.max_scope}]")

    if scope == Scope.ORG.value and not user.has_org_permission(Permissions.SYSTEM_ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【范围越权拦截】分配 ORG 范围角色需要 ORG 级 system:admin 权限")
    missing_role_perms = [p for p in (role.permissions or []) if not user.has_permission_with_min_scope(p, scope)]
    if missing_role_perms:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【防越权授信拦截】禁止分配包含自身在 [{scope}] 及以上范围未持有权限的角色: {missing_role_perms}",
        )

    allowed_pos = [str(p).strip().upper() for p in (role.allowed_positions or []) if str(p).strip()]
    if allowed_pos and target_pos not in allowed_pos:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【职级门槛拦截】员工职级 [{target_pos}] 不在角色 [{r_code}] 允许职级 {allowed_pos} 内")

    eff_dept: Optional[Department] = None
    if scope == Scope.DEPARTMENT.value:
        if not req.departmentId or not req.departmentId.strip():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="DEPARTMENT 范围必须明确指定 departmentId")
        eff_dept = await load_active_department(db, user.tenant_id, dept_id=parse_uuid(req.departmentId, "departmentId"))
        if eff_dept is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定的授权部门不存在或已停用")
        if not user.has_org_permission(Permissions.SYSTEM_ADMIN):
            admin_depts = user.managed_dept_paths(Permissions.SYSTEM_ADMIN)
            if not any(is_path_under_prefix(eff_dept.path, dp) for dp in admin_depts):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【范围隔离拦截】无权为非管辖部门 [{eff_dept.path}] 分配角色")

        user_dept_paths = [
            normalize_dept_path(dp)
            for dp in (
                await db.execute(
                    select(Department.path)
                    .select_from(UserDepartment)
                    .join(Department, and_(Department.tenant_id == UserDepartment.tenant_id, Department.id == UserDepartment.department_id))
                    .where(UserDepartment.tenant_id == user.tenant_id, UserDepartment.user_id == target_uid, Department.status == "ACTIVE")
                )
            ).scalars().all()
            if normalize_dept_path(dp)
        ]
        if not any(is_path_under_prefix(eff_dept.path, udp) for udp in user_dept_paths):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【部门归属拦截】员工不属于部门 [{eff_dept.path}] 或其上级部门")
    elif req.departmentId and req.departmentId.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"范围 [{scope}] 不允许指定 departmentId")

    assign = UserRoleAssignment(
        id=uuid.uuid4(),
        tenant_id=user.tenant_id,
        user_id=target_uid,
        role_code=r_code,
        scope=scope,
        department_id=eff_dept.id if eff_dept else None,
        source="ADMIN",
        status="ACTIVE",
        expires_at=req.expiresAt,
        reason=req.reason,
        granted_by=user.username,
    )
    db.add(assign)
    await commit_admin_tx(
        db,
        user,
        "ADMIN_USER_ASSIGNMENT_CREATE",
        str(assign.id),
        {
            "assignment_id": str(assign.id),
            "target_user_id": str(target_uid),
            "target_username": target.real_name,
            "role_code": r_code,
            "scope": scope,
            "department_path": eff_dept.path if eff_dept else None,
            "expires_at": iso_dt(assign.expires_at),
            "reason": req.reason,
        },
        target_uid=target_uid,
        conflict_msg="该员工已持有相同角色与范围的活跃分配",
    )
    items = (await _load_user_assignments_view(db, user.tenant_id, [target_uid], user_map={target_uid: target})).get(target_uid, [])
    return next((item for item in items if item["assignmentId"] == str(assign.id)), {"assignmentId": str(assign.id), "status": "ACTIVE"})


@router.delete("/users/{user_id}/assignments/{assignment_id}")
async def revoke_user_assignment(
    user_id: str,
    assignment_id: str,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.SYSTEM_ADMIN)
    target_uid, aid = parse_uuid(user_id, "user_id"), parse_uuid(assignment_id, "assignment_id")
    assign = (
        await db.execute(
            select(UserRoleAssignment).where(
                UserRoleAssignment.tenant_id == user.tenant_id,
                UserRoleAssignment.user_id == target_uid,
                UserRoleAssignment.id == aid,
            )
        )
    ).scalar_one_or_none()
    if assign is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定的角色分配不存在")
    if str(target_uid) == str(user.user_id) and assign.role_code == "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="禁止撤销当前操作者自身的系统管理员角色分配")

    assign.status = "REVOKED"
    assign.updated_at = datetime.now(timezone.utc)
    new_ver = await commit_admin_tx(
        db,
        user,
        "ADMIN_USER_ASSIGNMENT_REVOKE",
        str(aid),
        {"assignment_id": str(aid), "target_user_id": str(target_uid), "role_code": assign.role_code, "scope": assign.scope},
        target_uid=target_uid,
    )
    return {"status": "revoked", "assignmentId": str(aid), "authzVersion": new_ver}


async def _set_user_active_state(
    db: AsyncSession,
    user: EffectiveAuthzContext,
    target_uid: uuid.UUID,
    *,
    is_active: bool,
    ttl_seconds: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    row = (
        await db.execute(
            text(
                "UPDATE sys_users SET is_active = :act, authz_version = authz_version + 1 "
                "WHERE id = :uid AND tenant_id = :tid RETURNING real_name, authz_version"
            ),
            {"act": is_active, "uid": target_uid, "tid": user.tenant_id},
        )
    ).first()
    if row is None:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"未在当前租户中找到员工账号 [{target_uid}]")

    target_name, new_ver = row[0], int(row[1])
    await commit_admin_tx(
        db,
        user,
        "AUTH_USER_RESTORE" if is_active else "AUTH_USER_REVOKE",
        str(target_uid),
        {"target_username": target_name, "db_is_active": is_active, "ttl_seconds": ttl_seconds, "reason": reason},
        target_uid=target_uid,
        precomputed_ver=new_ver,
    )
    if is_active:
        removed = await restore_user_access(str(target_uid), authz_version=new_ver)
        return {"status": "restored", "user_id": str(target_uid), "is_active": True, "authz_version": new_ver, "removed": removed}
    await revoke_user_access(str(target_uid), ttl_seconds=ttl_seconds, authz_version=new_ver)
    return {"status": "revoked", "user_id": str(target_uid), "is_active": False, "authz_version": new_ver, "message": f"账号 [{target_name}] 已停用并执行秒级令牌吊销"}


@router.post("/users/{user_id}/revoke")
async def admin_revoke_user(
    user_id: str,
    req: Optional[RevokeUserRequest] = None,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.SYSTEM_ADMIN)
    target_uuid = parse_uuid(user_id, "user_id")
    if str(target_uuid) == str(user.user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="禁止停用当前操作者本人账号")
    return await _set_user_active_state(db, user, target_uuid, is_active=False, ttl_seconds=req.ttl_seconds if req else None, reason=req.reason if req else None)


@router.delete("/users/{user_id}/revoke")
async def admin_restore_user(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.SYSTEM_ADMIN)
    return await _set_user_active_state(db, user, parse_uuid(user_id, "user_id"), is_active=True)


@router.get("/audit-logs")
async def list_audit_logs(
    action: Optional[str] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.SYSTEM_ADMIN)
    stmt = select(AuditLog).where(AuditLog.tenant_id == user.tenant_id)
    if action and action.strip():
        stmt = stmt.where(AuditLog.action.ilike(f"%{action.strip()}%"))
    if status_filter and status_filter.strip():
        norm_st = status_filter.strip().upper()
        stmt = stmt.where(
            AuditLog.status.in_(["FORBIDDEN", "BLOCKED", "UNAUTHORIZED", "REVOKED"]) if norm_st == "DENIED" else AuditLog.status == norm_st
        )
    rows = (await db.execute(stmt.order_by(desc(AuditLog.created_at)).limit(limit))).scalars().all()
    return [
        {
            "id": str(a.id),
            "requestId": a.request_id,
            "tenantId": a.tenant_id,
            "userId": a.user_id,
            "action": a.action,
            "resourceId": a.resource_id,
            "durationMs": int(a.duration_ms or 0),
            "status": a.status,
            "errorMsg": a.error_msg,
            "detailsJson": json.dumps(a.details or {}, ensure_ascii=False),
            "createdAt": iso_dt(a.created_at),
        }
        for a in rows
    ]
