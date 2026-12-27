"""backend/src/rag_kb/api/admin/knowledge_bases.py —— 极简知识库 CRUD 与单库例外 ACL 治理路由。

原则：
1. 对某知识库拥有有效 kb:manage 权限（且密级达标、未被 DENY）即可管理该库元数据与该库 ACL；
2. 仅 ORG 范围管理者可创建或转换全员公共库 (PUBLIC)；
3. 保留防自锁底线（禁止增删 ACL 导致当前操作者失去本库 kb:manage）。
"""

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.api.admin.common import (
    VALID_GRANT_EFFECTS,
    VALID_KB_ACTIONS,
    VALID_KB_STATUSES,
    VALID_SUBJECT_TYPES,
    VALID_VISIBILITIES,
    commit_admin_tx,
    iso_dt,
    load_active_department,
    parse_uuid,
    require_any_perm,
    validate_levels,
)
from rag_kb.api.admin.schemas import CreateKbGrantReq, CreateKbReq, UpdateKbReq
from rag_kb.api.deps import EffectiveAuthzContext, get_current_user_with_db
from rag_kb.core.authz.guards import assert_kb_access
from rag_kb.core.authz.models import RoleAuthorizationUnit, is_path_under_prefix, normalize_dept_path
from rag_kb.core.authz.sql_filters import build_kb_access_condition
from rag_kb.core.constants import Permissions, Scope
from rag_kb.db.models import Document, KbGrant, KnowledgeBase, Role, SysUser
from rag_kb.db.session import get_db

router = APIRouter()


def _ser_kb(kb: KnowledgeBase) -> Dict[str, Any]:
    return {
        "id": str(kb.id),
        "tenantId": kb.tenant_id,
        "name": kb.name,
        "description": kb.description,
        "ownerDepartmentId": str(kb.owner_department_id) if kb.owner_department_id else None,
        "ownerDeptPath": kb.owner_dept_path,
        "visibility": kb.visibility,
        "minClassificationLevel": int(kb.min_classification_level),
        "defaultDocLevel": int(kb.default_doc_level),
        "maxDocLevel": int(kb.max_doc_level),
        "status": kb.status,
        "createdBy": kb.created_by,
        "createdAt": iso_dt(kb.created_at),
        "updatedAt": iso_dt(kb.updated_at),
    }


def _ser_grant(g: KbGrant) -> Dict[str, Any]:
    return {
        "id": str(g.id),
        "tenantId": g.tenant_id,
        "kbId": str(g.kb_id),
        "subjectType": g.subject_type,
        "subjectId": g.subject_id,
        "subjectDeptPath": g.subject_dept_path,
        "includeSubDepts": bool(g.include_sub_depts),
        "action": g.action,
        "effect": g.effect,
        "expiresAt": iso_dt(g.expires_at),
        "reason": g.reason,
        "grantedBy": g.granted_by,
        "createdAt": iso_dt(g.created_at),
    }


def _matching_create_units(
    user: EffectiveAuthzContext, *, dept_path: str, visibility: str, min_level: int
) -> List[RoleAuthorizationUnit]:
    ceiling = int(user.user_clearance_ceiling or 0)
    norm_target = normalize_dept_path(dept_path)
    matched: List[RoleAuthorizationUnit] = []
    for u in user.units_for_action(Permissions.KB_MANAGE.value):
        if min(int(u.effective_clearance or 0), ceiling) < min_level:
            continue
        if visibility == "PUBLIC":
            if u.scope == Scope.ORG.value:
                matched.append(u)
        elif u.scope == Scope.ORG.value or (
            u.scope == Scope.DEPARTMENT.value and u.department_path and norm_target and is_path_under_prefix(norm_target, u.department_path)
        ):
            matched.append(u)
    return matched


async def _load_managed_kb(
    db: AsyncSession, user: EffectiveAuthzContext, kb_id: str, *, for_update: bool = False
) -> KnowledgeBase:
    stmt = select(KnowledgeBase).where(KnowledgeBase.tenant_id == user.tenant_id, KnowledgeBase.id == parse_uuid(kb_id, "kb_id"))
    if for_update:
        stmt = stmt.with_for_update()
    kb = (await db.execute(stmt)).scalar_one_or_none()
    if kb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定的知识库不存在或不属于当前租户")
    return await assert_kb_access(db, user, kb, Permissions.KB_MANAGE.value)


async def _assert_retains_manage(
    db: AsyncSession, user: EffectiveAuthzContext, kb: KnowledgeBase, *, detail: str, error_status: int = status.HTTP_409_CONFLICT
) -> None:
    still_ok = (
        await db.execute(select(KnowledgeBase.id).where(KnowledgeBase.id == kb.id, build_kb_access_condition(ctx=user, action=Permissions.KB_MANAGE.value)))
    ).scalar_one_or_none()
    if still_ok is None:
        await db.rollback()
        raise HTTPException(status_code=error_status, detail=detail)


@router.get("/knowledge-bases")
async def list_admin_knowledge_bases(
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.KB_MANAGE)
    stmt = select(KnowledgeBase).where(
        KnowledgeBase.tenant_id == user.tenant_id,
        build_kb_access_condition(ctx=user, action=Permissions.KB_MANAGE.value),
    )
    rows = (await db.execute(stmt.order_by(KnowledgeBase.visibility.asc(), KnowledgeBase.name.asc()))).scalars().all()
    return [_ser_kb(kb) for kb in rows]


@router.post("/knowledge-bases", status_code=status.HTTP_201_CREATED)
async def create_knowledge_base(
    req: CreateKbReq,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    require_any_perm(user, Permissions.KB_MANAGE)
    vis = req.visibility.strip().upper()
    if vis not in VALID_VISIBILITIES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"无效的可见性 visibility: {vis}")
    validate_levels(req.minClassificationLevel, req.defaultDocLevel, req.maxDocLevel, vis)

    if req.ownerDepartmentId and req.ownerDepartmentId.strip():
        dept = await load_active_department(db, user.tenant_id, dept_id=parse_uuid(req.ownerDepartmentId, "ownerDepartmentId"))
    elif req.ownerDeptPath and req.ownerDeptPath.strip():
        dept = await load_active_department(db, user.tenant_id, dept_path=req.ownerDeptPath)
    elif user.dept_path:
        dept = await load_active_department(db, user.tenant_id, dept_path=user.dept_path)
    else:
        dept = None
    if dept is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="未在当前租户中找到启用状态的有效归属部门")

    creating_units = _matching_create_units(user, dept_path=dept.path, visibility=vis, min_level=req.minClassificationLevel)
    if not creating_units:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【越权拦截】无同时满足部门 [{dept.path}] 范围、可见性 ({vis}) 与最低密级 L{req.minClassificationLevel} 的有效管理角色",
        )

    kb = KnowledgeBase(
        id=uuid.uuid4(),
        tenant_id=user.tenant_id,
        name=req.name.strip(),
        description=req.description,
        owner_department_id=dept.id,
        owner_dept_path=dept.path,
        visibility=vis,
        min_classification_level=req.minClassificationLevel,
        default_doc_level=req.defaultDocLevel,
        max_doc_level=req.maxDocLevel,
        status="ACTIVE",
        created_by=user.user_id,
    )
    db.add(kb)

    # 受限库创建者开箱默认权限：仅取实际获准建库的 creating_units 所拥有的动作，绝不借用其他部门角色的动作
    if vis == "RESTRICTED":
        actions_to_grant = {Permissions.KB_MANAGE.value}
        for u in creating_units:
            for act in VALID_KB_ACTIONS:
                if u.has_action(act):
                    actions_to_grant.add(act)
        for act in sorted(actions_to_grant):
            db.add(
                KbGrant(
                    id=uuid.uuid4(),
                    tenant_id=user.tenant_id,
                    kb_id=kb.id,
                    subject_type="USER",
                    subject_id=user.user_id,
                    action=act,
                    effect="ALLOW",
                    reason="受限库创建者默认权限",
                    granted_by=user.user_id,
                )
            )

    await commit_admin_tx(
        db,
        user,
        "ADMIN_KB_CREATE",
        str(kb.id),
        {"kb_name": kb.name, "owner_dept_path": kb.owner_dept_path, "visibility": kb.visibility, "levels": [kb.min_classification_level, kb.default_doc_level, kb.max_doc_level], "reason": req.reason},
        conflict_msg=f"知识库名称 [{req.name.strip()}] 在当前租户下已存在",
    )
    return _ser_kb(kb)


@router.patch("/knowledge-bases/{kb_id}")
async def update_knowledge_base(
    kb_id: str,
    req: UpdateKbReq,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    kb = await _load_managed_kb(db, user, kb_id)
    next_vis = req.visibility.strip().upper() if req.visibility else kb.visibility
    next_status = req.status.strip().upper() if req.status else kb.status
    if next_vis not in VALID_VISIBILITIES or next_status not in VALID_KB_STATUSES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="无效的 visibility 或 status")

    next_min = req.minClassificationLevel if req.minClassificationLevel is not None else int(kb.min_classification_level)
    next_def = req.defaultDocLevel if req.defaultDocLevel is not None else int(kb.default_doc_level)
    next_max = req.maxDocLevel if req.maxDocLevel is not None else int(kb.max_doc_level)
    validate_levels(next_min, next_def, next_max, next_vis)

    if next_vis == "PUBLIC" and kb.visibility != "PUBLIC":
        if not _matching_create_units(user, dept_path=kb.owner_dept_path, visibility="PUBLIC", min_level=next_min):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅全公司管理范围的角色分配可将知识库转为全员公共知识库 (PUBLIC)")

    out_cnt = (
        await db.execute(
            select(func.count(Document.id)).where(
                Document.tenant_id == user.tenant_id,
                Document.kb_id == kb.id,
                (Document.classification_level < next_min) | (Document.classification_level > next_max),
            )
        )
    ).scalar_one()
    if int(out_cnt or 0) > 0:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"该知识库下存在 {out_cnt} 篇文档的密级不在新区间 [L{next_min}, L{next_max}] 内")

    if req.name and req.name.strip():
        kb.name = req.name.strip()
    if req.description is not None:
        kb.description = req.description
    kb.visibility = next_vis
    kb.min_classification_level, kb.default_doc_level, kb.max_doc_level = next_min, next_def, next_max
    await db.flush()
    await _assert_retains_manage(
        db,
        user,
        kb,
        detail=f"【越权拦截】修改后知识库最低密级 L{next_min} 或可见性 ({next_vis}) 超出当前操作者有效管理范围",
        error_status=status.HTTP_403_FORBIDDEN,
    )
    kb.status = next_status
    kb.updated_at = datetime.now(timezone.utc)

    await commit_admin_tx(
        db,
        user,
        "ADMIN_KB_UPDATE",
        str(kb.id),
        {"kb_name": kb.name, "visibility": kb.visibility, "levels": [next_min, next_def, next_max], "status": kb.status, "reason": req.reason},
        conflict_msg="知识库名称在当前租户下已存在",
    )
    return _ser_kb(kb)


@router.delete("/knowledge-bases/{kb_id}")
async def delete_knowledge_base(
    kb_id: str,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    kb = await _load_managed_kb(db, user, kb_id)
    doc_count = (await db.execute(select(func.count(Document.id)).where(Document.tenant_id == user.tenant_id, Document.kb_id == kb.id))).scalar_one()
    if int(doc_count or 0) > 0:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"该知识库下仍有 {doc_count} 篇文档，请先清理文档或将其归档")

    kb_name = kb.name
    await db.delete(kb)
    new_epoch = await commit_admin_tx(db, user, "ADMIN_KB_DELETE", str(kb.id), {"kb_name": kb_name})
    return {"status": "deleted", "kbId": str(kb.id), "policyEpoch": new_epoch}


@router.get("/knowledge-bases/{kb_id}/grants")
async def list_kb_grants(
    kb_id: str,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    kb = await _load_managed_kb(db, user, kb_id)
    rows = (
        await db.execute(select(KbGrant).where(KbGrant.tenant_id == user.tenant_id, KbGrant.kb_id == kb.id).order_by(KbGrant.created_at.desc()))
    ).scalars().all()
    return [_ser_grant(g) for g in rows]


@router.post("/knowledge-bases/{kb_id}/grants", status_code=status.HTTP_201_CREATED)
async def create_kb_grant(
    kb_id: str,
    req: CreateKbGrantReq,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    kb = await _load_managed_kb(db, user, kb_id, for_update=True)
    stype, action, effect, sid = req.subjectType.strip().upper(), req.action.strip(), req.effect.strip().upper(), req.subjectId.strip()
    if stype not in VALID_SUBJECT_TYPES or action not in VALID_KB_ACTIONS or effect not in VALID_GRANT_EFFECTS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"无效的 ACL 主体类型、动作或效果（action 仅允许 {sorted(VALID_KB_ACTIONS)}）")

    if effect == "ALLOW":
        await assert_kb_access(db, user, kb, action, audit_denial=True)

    subject_dept_path: Optional[str] = None
    include_sub_depts = False
    if stype == "USER":
        if (await db.execute(select(SysUser.id).where(SysUser.tenant_id == user.tenant_id, SysUser.id == parse_uuid(sid, "subjectId")))).scalar_one_or_none() is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="目标员工不存在或不属于当前租户")
    elif stype == "DEPARTMENT":
        dept = await load_active_department(db, user.tenant_id, dept_id=parse_uuid(sid, "subjectId"))
        if dept is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="目标部门不存在、已停用或不属于当前租户")
        subject_dept_path = dept.path
        include_sub_depts = bool(req.includeSubDepts)
    else:
        if await db.get(Role, (user.tenant_id, sid)) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"目标角色 [{sid}] 不存在或不属于当前租户")
        if req.subjectDepartmentId and req.subjectDepartmentId.strip():
            dept = await load_active_department(db, user.tenant_id, dept_id=parse_uuid(req.subjectDepartmentId, "subjectDepartmentId"))
            if dept is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定的角色限定部门不存在、已停用或不属于当前租户")
            subject_dept_path = dept.path
            include_sub_depts = bool(req.includeSubDepts)
        elif not user.has_org_permission(Permissions.KB_MANAGE):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="【范围隔离拦截】非全公司范围管理员配置 ROLE 类型规则时必须指定 subjectDepartmentId 限定部门，禁止跨部门穿透",
            )

    grant = KbGrant(
        id=uuid.uuid4(),
        tenant_id=user.tenant_id,
        kb_id=kb.id,
        subject_type=stype,
        subject_id=sid,
        subject_dept_path=subject_dept_path,
        include_sub_depts=include_sub_depts,
        action=action,
        effect=effect,
        expires_at=req.expiresAt,
        reason=req.reason,
        granted_by=user.user_id,
    )
    db.add(grant)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="相同主体、动作与效果的 ACL 规则已存在")

    await _assert_retains_manage(db, user, kb, detail="禁止新增会导致当前操作者失去该知识库管理权限 (kb:manage) 的规则，避免自锁")
    await commit_admin_tx(
        db,
        user,
        "ADMIN_KB_GRANT_CREATE",
        str(grant.id),
        {"kb_id": str(kb.id), "kb_name": kb.name, "subject_type": stype, "subject_id": sid, "action": action, "effect": effect, "reason": req.reason},
        conflict_msg="相同主体、动作与效果的 ACL 规则已存在",
    )
    return _ser_grant(grant)


@router.delete("/knowledge-bases/{kb_id}/grants/{grant_id}")
async def delete_kb_grant(
    kb_id: str,
    grant_id: str,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    kb = await _load_managed_kb(db, user, kb_id, for_update=True)
    guid = parse_uuid(grant_id, "grant_id")
    grant = (
        await db.execute(select(KbGrant).where(KbGrant.tenant_id == user.tenant_id, KbGrant.kb_id == kb.id, KbGrant.id == guid))
    ).scalar_one_or_none()
    if grant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定的 ACL 授权记录不存在")

    snapshot = _ser_grant(grant)
    await db.delete(grant)
    await db.flush()
    await _assert_retains_manage(db, user, kb, detail="禁止撤销会导致当前操作者失去该知识库唯一有效管理权限 (kb:manage) 的规则，避免自锁")
    new_epoch = await commit_admin_tx(db, user, "ADMIN_KB_GRANT_DELETE", str(guid), {"deleted_grant": snapshot})
    return {"status": "deleted", "grantId": str(guid), "policyEpoch": new_epoch}
