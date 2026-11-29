"""src/rag_kb/core/authz/context_loader.py —— 极简实时权限上下文加载器（直查 PostgreSQL 单一事实源，无进程内缓存）。"""

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence
from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.core.authz.models import (
    EffectiveAuthzContext,
    RoleAuthorizationUnit,
    is_path_under_prefix,
    normalize_dept_path,
)
from rag_kb.core.constants import KNOWN_PERMISSION_VALUES, Permissions, Scope, is_scope_within
from rag_kb.db.models import (
    Department,
    Document,
    Position,
    Role,
    SysUser,
    TenantPolicyEpoch,
    UserDepartment,
    UserRoleAssignment,
)

logger = logging.getLogger("rag_kb.authz.context_loader")


def invalidate_authz_cache(tenant_id: Optional[str] = None, user_id: Optional[str] = None) -> None:
    """兼容空函数：已移除进程内权限缓存，始终实时直查 PostgreSQL。"""
    return None


def _clean_perms(raw: Optional[Sequence[str]]) -> List[str]:
    out: List[str] = []
    seen = set()
    for p in raw or []:
        s = str(p).strip()
        if s and s in KNOWN_PERMISSION_VALUES and s not in seen:
            seen.add(s)
            out.append(s)
    return out


async def _validate_position_clearance(db: AsyncSession, tenant_id: str, position_code: str) -> int:
    pos_code = str(position_code or "").strip().upper()
    if not pos_code:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【权限拒绝】员工缺少有效职级编码 position_code")
    pos_row = await db.get(Position, (tenant_id, pos_code))
    if pos_row is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【权限拒绝】员工职级 [{pos_code}] 未在 sys_positions 注册")
    def_lvl, min_lvl, max_lvl = int(pos_row.default_clearance_level), int(pos_row.min_clearance), int(pos_row.max_clearance)
    if pos_code == "INTERN_EXT" and (def_lvl != 1 or min_lvl != 1 or max_lvl != 1 or not pos_row.is_locked):
        logger.error("[SECURITY_ALERT] tenant=%s INTERN_EXT clearance configuration corrupted", tenant_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【安全拦截】实习生职级 (INTERN_EXT) 密级配置异常，必须锁定 L1")
    if def_lvl < min_lvl or def_lvl > max_lvl:
        logger.error("[SECURITY_ALERT] tenant=%s position=%s default_clearance=L%s violates [L%s, L%s]", tenant_id, pos_code, def_lvl, min_lvl, max_lvl)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【安全拦截】职级 [{pos_code}] 默认密级 L{def_lvl} 超出安全上限区间 [L{min_lvl}, L{max_lvl}]")
    return def_lvl


async def _resolve_valid_units(
    db: AsyncSession,
    *,
    tenant_id: str,
    user_uuid: uuid.UUID,
    user_position_code: str,
    user_clearance_ceiling: int,
    active_dept_paths: Sequence[str],
    now_utc: datetime,
) -> List[RoleAuthorizationUnit]:
    raw_assignments = (
        await db.execute(
            select(UserRoleAssignment)
            .where(
                UserRoleAssignment.tenant_id == tenant_id,
                UserRoleAssignment.user_id == user_uuid,
                UserRoleAssignment.status == "ACTIVE",
                or_(UserRoleAssignment.expires_at.is_(None), UserRoleAssignment.expires_at > now_utc),
            )
            .order_by(UserRoleAssignment.created_at.asc())
        )
    ).scalars().all()
    if not raw_assignments:
        return []

    role_codes = {a.role_code for a in raw_assignments if a.role_code}
    roles_by_code: Dict[str, Role] = {
        r.role_code: r
        for r in (await db.execute(select(Role).where(Role.tenant_id == tenant_id, Role.role_code.in_(role_codes)))).scalars().all()
    }

    dept_ids_needed = {a.department_id for a in raw_assignments if a.department_id is not None}
    depts_by_id: Dict[uuid.UUID, Department] = (
        {
            d.id: d
            for d in (
                await db.execute(
                    select(Department).where(
                        Department.tenant_id == tenant_id,
                        Department.id.in_(dept_ids_needed),
                        Department.status == "ACTIVE",
                    )
                )
            ).scalars().all()
        }
        if dept_ids_needed
        else {}
    )

    valid_units: List[RoleAuthorizationUnit] = []
    for assign in raw_assignments:
        role = roles_by_code.get(assign.role_code)
        if role is None:
            continue

        scope = str(assign.scope or "").strip().upper()
        if not is_scope_within(scope, role.max_scope):
            logger.warning("[AUTHZ_UNIT_REJECT] assignment=%s scope=%s exceeds role=%s max_scope=%s", assign.id, scope, role.role_code, role.max_scope)
            continue

        allowed_positions = [str(p).strip().upper() for p in (role.allowed_positions or []) if str(p).strip()]
        if allowed_positions and user_position_code not in allowed_positions:
            logger.warning("[AUTHZ_UNIT_REJECT] assignment=%s pos=%s not in allowed=%s", assign.id, user_position_code, allowed_positions)
            continue

        eff_dept_id_str: Optional[str] = None
        eff_dept_path: Optional[str] = None
        if scope == Scope.DEPARTMENT.value:
            if assign.department_id is None:
                continue
            eff_dept = depts_by_id.get(assign.department_id)
            norm_eff = normalize_dept_path(eff_dept.path) if eff_dept is not None else ""
            if not norm_eff:
                continue
            # 部门范围角色要求员工当前仍在籍该部门或其任一上级部门（离岗调动自动失效）
            if not any(is_path_under_prefix(norm_eff, user_dp) for user_dp in active_dept_paths):
                logger.warning("[AUTHZ_UNIT_REJECT] assignment=%s dept=%s outside active user depts", assign.id, norm_eff)
                continue
            eff_dept_id_str = str(eff_dept.id)
            eff_dept_path = norm_eff
        elif assign.department_id is not None:
            continue

        valid_units.append(
            RoleAuthorizationUnit(
                assignment_id=str(assign.id),
                role_code=role.role_code,
                role_name=role.role_name,
                scope=scope,
                department_id=eff_dept_id_str,
                department_path=eff_dept_path,
                position_code=user_position_code,
                effective_clearance=user_clearance_ceiling,
                permissions=_clean_perms(role.permissions),
                status="ACTIVE",
                expires_at=assign.expires_at.isoformat() if assign.expires_at else None,
            )
        )
    return valid_units


async def load_effective_authz_context(
    db: AsyncSession,
    user_id: str,
    tenant_id: str,
    username: str,
    token_authz_ver: int,
    token_policy_epoch: int,
    token_iat_ms: int,
    token_exp: int,
    delegated_agent_id: Optional[str] = None,
) -> EffectiveAuthzContext:
    """实时核对 PostgreSQL 账号状态、双版本号并构建 EffectiveAuthzContext (cv=1)"""
    try:
        user_uuid = uuid.UUID(str(user_id).strip())
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="【鉴权失败】JWT sub 不是合法的员工 UUID",
            headers={"WWW-Authenticate": "Bearer"},
        )

    db_user = (
        await db.execute(select(SysUser).where(SysUser.tenant_id == tenant_id, SysUser.id == user_uuid))
    ).scalar_one_or_none()
    if db_user is None or not db_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="【鉴权失败】员工账号不存在、跨租户或已停用",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if int(db_user.authz_version) != int(token_authz_ver):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="【凭据已失效】个人授权版本已变更，请重新换取最新业务令牌",
            headers={"WWW-Authenticate": "Bearer"},
        )

    epoch_row = await db.get(TenantPolicyEpoch, tenant_id)
    current_policy_epoch = int(epoch_row.policy_epoch) if epoch_row is not None else 1
    if current_policy_epoch != int(token_policy_epoch):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="【凭据已失效】租户安全策略版本已变更，请重新换取最新业务令牌",
            headers={"WWW-Authenticate": "Bearer"},
        )

    pos_code_clean = str(db_user.position_code or "").strip().upper()
    user_clearance_ceiling = await _validate_position_clearance(db, tenant_id, pos_code_clean)

    db_now = (await db.execute(select(func.now()))).scalar_one()
    now_utc = db_now if db_now.tzinfo else db_now.replace(tzinfo=timezone.utc)

    dept_join_rows = (
        await db.execute(
            select(UserDepartment, Department)
            .join(Department, and_(Department.tenant_id == UserDepartment.tenant_id, Department.id == UserDepartment.department_id))
            .where(UserDepartment.tenant_id == tenant_id, UserDepartment.user_id == user_uuid, Department.status == "ACTIVE")
            .order_by(UserDepartment.is_primary.desc(), UserDepartment.created_at.asc())
        )
    ).all()

    dedup_dept_paths: List[str] = []
    dedup_dept_ids: List[str] = []
    seen_dept_ids = set()
    primary_dept_path = ""
    for ud, dept in dept_join_rows:
        norm_p = normalize_dept_path(dept.path)
        if not norm_p:
            continue
        if ud.is_primary and not primary_dept_path:
            primary_dept_path = norm_p
        if dept.id not in seen_dept_ids:
            seen_dept_ids.add(dept.id)
            dedup_dept_ids.append(str(dept.id))
            dedup_dept_paths.append(norm_p)

    valid_units = await _resolve_valid_units(
        db,
        tenant_id=tenant_id,
        user_uuid=user_uuid,
        user_position_code=pos_code_clean,
        user_clearance_ceiling=user_clearance_ceiling,
        active_dept_paths=dedup_dept_paths,
        now_utc=now_utc,
    )
    if not valid_units:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【权限拒绝】员工当前无任何有效的角色授权分配")

    roles_summary = list(dict.fromkeys(u.role_code for u in valid_units))
    perms_summary = list(dict.fromkeys(p for u in valid_units for p in u.permissions))

    return EffectiveAuthzContext(
        user_id=str(user_uuid),
        tenant_id=tenant_id,
        username=db_user.real_name or username,
        is_active=True,
        dept_path=primary_dept_path,
        dept_paths=dedup_dept_paths,
        dept_ids=dedup_dept_ids,
        position_code=pos_code_clean,
        user_clearance_ceiling=user_clearance_ceiling,
        role_assignments=valid_units,
        roles=roles_summary,
        perms=perms_summary,
        authz_ver=int(db_user.authz_version),
        policy_epoch=current_policy_epoch,
        is_to_c=False,
        cv=1,
        token_iat_ms=token_iat_ms,
        token_exp=token_exp,
        delegated_agent_id=delegated_agent_id,
    )


async def get_db_version_and_expiry_error(
    db: AsyncSession,
    ctx: EffectiveAuthzContext,
    watched_doc_ids: Optional[Sequence[uuid.UUID]] = None,
) -> Optional[str]:
    """SSE 长连接发送受保护事件前的实时双版本与目标文档权限复核（天然感知 ACL 与分配自然到期）"""
    from rag_kb.core.authz.guards import assert_doc_access

    if ctx.token_exp and int(time.time()) >= int(ctx.token_exp):
        return "auth_expired"
    try:
        refreshed = await load_effective_authz_context(
            db=db,
            user_id=ctx.user_id,
            tenant_id=ctx.tenant_id,
            username=ctx.username,
            token_authz_ver=ctx.authz_ver,
            token_policy_epoch=ctx.policy_epoch,
            token_iat_ms=ctx.token_iat_ms,
            token_exp=ctx.token_exp,
            delegated_agent_id=ctx.delegated_agent_id,
        )
    except HTTPException:
        return "auth_revoked"

    if not refreshed.has_permission(Permissions.KB_RETRIEVE.value):
        return "auth_revoked"
    if watched_doc_ids:
        for did in watched_doc_ids:
            doc = await db.get(Document, did)
            if doc is None:
                return "auth_revoked"
            try:
                await assert_doc_access(db, refreshed, doc, Permissions.KB_RETRIEVE.value, audit_denial=False)
            except HTTPException:
                return "auth_revoked"
    return None
