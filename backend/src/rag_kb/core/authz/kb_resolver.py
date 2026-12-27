"""src/rag_kb/core/authz/kb_resolver.py —— 知识库能力矩阵解析、上传目标库校验与检索收窄校验。

全部知识库可见性与五动作能力矩阵均单条 SQL 复用 sql_filters.py 谓词计算 (SSOT)。
"""

import uuid
from typing import List, Optional, Sequence, Tuple
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.core.authz.guards import assert_kb_access, get_kb_max_clearance
from rag_kb.core.authz.models import AccessibleKnowledgeBase, EffectiveAuthzContext
from rag_kb.core.authz.sql_filters import (
    build_kb_access_condition,
    build_kb_max_clearance_expr,
    build_kb_source_type_expr,
)
from rag_kb.core.constants import KB_ACL_ACTIONS, Permissions
from rag_kb.core.logging.audit import record_denial_audit
from rag_kb.db.models import KnowledgeBase


async def list_accessible_kbs(
    db: AsyncSession,
    ctx: EffectiveAuthzContext,
    action: str = Permissions.KB_RETRIEVE.value,
) -> List[AccessibleKnowledgeBase]:
    """单条 SQL 返回当前员工对指定动作有权访问的全部知识库及逐库五动作能力矩阵"""
    action_perm = str(action or "").strip()
    if action_perm not in KB_ACL_ACTIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"不支持的 action 参数: {action}，仅支持 {sorted(KB_ACL_ACTIONS)}",
        )
    stmt = (
        select(
            KnowledgeBase,
            build_kb_source_type_expr(ctx, action_perm).label("source_type"),
            build_kb_access_condition(ctx, Permissions.KB_RETRIEVE.value).label("can_read"),
            build_kb_access_condition(ctx, Permissions.DOC_UPLOAD.value).label("can_upload"),
            build_kb_access_condition(ctx, Permissions.DOC_REVIEW.value).label("can_review"),
            build_kb_access_condition(ctx, Permissions.DOC_DELETE.value).label("can_delete"),
            build_kb_access_condition(ctx, Permissions.KB_MANAGE.value).label("can_manage"),
            build_kb_access_condition(
                ctx,
                Permissions.KB_MANAGE.value,
                required_extra_perms=[Permissions.DOC_CLASSIFY.value],
            ).label("can_classify"),
            build_kb_max_clearance_expr(ctx, Permissions.DOC_UPLOAD.value).label("max_upload_clearance"),
        )
        .where(build_kb_access_condition(ctx, action_perm))
        .order_by(KnowledgeBase.visibility.asc(), KnowledgeBase.name.asc())
    )
    rows = (await db.execute(stmt)).all()

    results: List[AccessibleKnowledgeBase] = []
    for kb, source_type, can_read, can_upload, can_review, can_delete, can_manage, can_classify, kb_max_clr in rows:
        allowed_levels: List[int] = []
        kb_upload_ceiling = int(kb_max_clr or 0)
        if can_upload and kb_upload_ceiling >= 1:
            upper = min(int(kb.max_doc_level), kb_upload_ceiling)
            if upper >= int(kb.min_classification_level):
                allowed_levels = list(range(int(kb.min_classification_level), upper + 1))

        results.append(
            AccessibleKnowledgeBase(
                kb=kb,
                source_type=str(source_type or "SHARED_ACL"),
                can_read=bool(can_read),
                can_upload=bool(can_upload),
                can_review=bool(can_review),
                can_delete=bool(can_delete),
                can_manage=bool(can_manage),
                allowed_upload_levels=allowed_levels,
                can_classify=bool(can_classify),
            )
        )
    return results


def validate_doc_classification_on_write(
    ctx: EffectiveAuthzContext,
    kb: KnowledgeBase,
    requested_level: Optional[int],
    *,
    max_upload_clearance: Optional[int] = None,
) -> int:
    """上传定密校验：落入 [kb.min, kb.max] 且 <= 目标库实际命中授权分支的有效密级上限"""
    level = int(requested_level) if requested_level is not None else int(kb.default_doc_level)
    if level < 1 or level > 4:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="文档密级必须在 1..4 (L1-L4) 之间")
    if level < int(kb.min_classification_level) or level > int(kb.max_doc_level):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【密级边界拦截】文档密级 L{level} 不在目标知识库 [{kb.name}] 允许区间 [L{kb.min_classification_level}, L{kb.max_doc_level}] 内",
        )
    eff_ceiling = int(max_upload_clearance) if max_upload_clearance is not None else int(ctx.user_clearance_ceiling or 0)
    if level > eff_ceiling:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【密级边界拦截】拟上传文档密级 L{level} 超出您对目标库 [{kb.name}] 授权的有效密级上限 L{eff_ceiling}",
        )
    return level


async def resolve_authorized_target_kb(
    db: AsyncSession,
    ctx: EffectiveAuthzContext,
    kb_id: Optional[str] = None,
    classification_level: Optional[int] = None,
) -> Tuple[KnowledgeBase, int]:
    """解析上传目标知识库并强制执行 AllowKB(doc:upload) + 定密边界校验"""
    target_kb: Optional[KnowledgeBase] = None

    if kb_id and str(kb_id).strip():
        try:
            kb_uuid = uuid.UUID(str(kb_id).strip())
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="无效的 kb_id UUID 格式")
        target_kb = (
            await db.execute(
                select(KnowledgeBase).where(KnowledgeBase.tenant_id == ctx.tenant_id, KnowledgeBase.id == kb_uuid)
            )
        ).scalar_one_or_none()
        if target_kb is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定的知识库不存在或不属于当前租户")
    else:
        uploadable = await list_accessible_kbs(db, ctx, action=Permissions.DOC_UPLOAD.value)
        if not uploadable:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【越权访问拦截】您当前没有任何具备 doc:upload 权限的知识库")
        primary_dept_kbs = [
            item.kb
            for item in uploadable
            if ctx.dept_path
            and item.kb.visibility == "DEPARTMENT"
            and item.kb.owner_dept_path == ctx.dept_path
        ]
        if len(primary_dept_kbs) != 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="无法确定唯一的主部门默认上传知识库，请显式指定 kb_id",
            )
        target_kb = primary_dept_kbs[0]

    await assert_kb_access(db, ctx, target_kb, Permissions.DOC_UPLOAD.value, audit_denial=True)
    kb_upload_ceiling = await get_kb_max_clearance(db, ctx, target_kb, Permissions.DOC_UPLOAD.value)
    validated_level = validate_doc_classification_on_write(
        ctx, target_kb, classification_level, max_upload_clearance=kb_upload_ceiling
    )
    return target_kb, validated_level


async def validate_requested_kb_ids(
    db: AsyncSession,
    ctx: EffectiveAuthzContext,
    raw_kb_ids: Optional[Sequence[str]],
    action: str = Permissions.KB_RETRIEVE.value,
) -> Optional[List[uuid.UUID]]:
    """校验检索或列表接口显式传入的 kb_ids，任一无权或跨租户立即 403 并记审计"""
    action_perm = str(action or "").strip()
    if action_perm not in KB_ACL_ACTIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"不支持的 action 参数: {action}，仅支持 {sorted(KB_ACL_ACTIONS)}",
        )
    if not raw_kb_ids:
        return None

    parsed_ids: List[uuid.UUID] = []
    seen = set()
    for raw in raw_kb_ids:
        s = str(raw or "").strip()
        if not s:
            continue
        try:
            u = uuid.UUID(s)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"无效的知识库 ID: {s}")
        if u not in seen:
            seen.add(u)
            parsed_ids.append(u)

    if not parsed_ids:
        return None

    for kb_uuid in parsed_ids:
        kb = (
            await db.execute(
                select(KnowledgeBase).where(KnowledgeBase.tenant_id == ctx.tenant_id, KnowledgeBase.id == kb_uuid)
            )
        ).scalar_one_or_none()
        if kb is None:
            await record_denial_audit(
                action=f"AUTHZ_KB_{action_perm}_DENIED",
                resource_id=str(kb_uuid),
                error_msg="请求的知识库不存在或跨租户越权",
                details={"requested_kb_id": str(kb_uuid)},
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"【越权访问拦截】无权访问指定的知识库: {kb_uuid}")
        await assert_kb_access(db, ctx, kb, action_perm, audit_denial=True)

    return parsed_ids
