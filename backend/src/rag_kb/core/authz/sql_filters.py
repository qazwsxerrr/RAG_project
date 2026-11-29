"""src/rag_kb/core/authz/sql_filters.py —— 带范围 RBAC + 少量 ABAC 密级 + 极简单库 ACL 过滤谓词单一事实源 (SSOT)。

核心公式：
  Allow(u, a, r) = Active(u, r) ∧ ¬GlobalDeny(u, a, r) ∧ [∃ g ∈ Assignments(u) :
      Action(g, a) ∧ Clearance(g, r) ∧ (Scope(g, a, r) ∨ UnitAclAllow(u, g, a, r))
  ]
"""

import uuid
from typing import Any, List, Optional, Sequence
from sqlalchemy import and_, case, exists, false, func, literal, not_, or_, select

from rag_kb.core.authz.models import RoleAuthorizationUnit, normalize_dept_path
from rag_kb.core.constants import KB_ACL_ACTIONS, Permissions, Scope
from rag_kb.db.models import Document, KbGrant, KnowledgeBase


def _dept_grant_match(dept_ids: Sequence[str], dept_paths: Sequence[str]):
    conds: List[Any] = []
    clean_ids = [str(d).strip() for d in dept_ids if d]
    clean_paths = [p for p in (normalize_dept_path(x) for x in dept_paths) if p]
    if clean_ids or clean_paths:
        exact: List[Any] = []
        if clean_ids:
            exact.append(KbGrant.subject_id.in_(clean_ids))
        if clean_paths:
            exact.append(KbGrant.subject_dept_path.in_(clean_paths))
        conds.append(and_(KbGrant.subject_type == "DEPARTMENT", KbGrant.include_sub_depts.is_(False), or_(*exact)))
    if clean_paths:
        sub_conds = [
            or_(
                KbGrant.subject_dept_path == up,
                func.starts_with(literal(up), KbGrant.subject_dept_path + literal("/")),
            )
            for up in clean_paths
        ]
        conds.append(
            and_(
                KbGrant.subject_type == "DEPARTMENT",
                KbGrant.include_sub_depts.is_(True),
                KbGrant.subject_dept_path.isnot(None),
                or_(*sub_conds),
            )
        )
    return conds


def _build_global_deny_exists(ctx: Any, action_perm: str):
    subject_conds: List[Any] = [and_(KbGrant.subject_type == "USER", KbGrant.subject_id == str(ctx.user_id))]
    active_roles = sorted({u.role_code for u in (getattr(ctx, "role_assignments", None) or []) if u.status == "ACTIVE" and u.role_code})
    if active_roles:
        subject_conds.append(and_(KbGrant.subject_type == "ROLE", KbGrant.subject_id.in_(active_roles)))
    subject_conds.extend(_dept_grant_match(getattr(ctx, "dept_ids", None) or [], getattr(ctx, "dept_paths", None) or []))

    return exists(
        select(literal(1)).where(
            KbGrant.tenant_id == KnowledgeBase.tenant_id,
            KbGrant.kb_id == KnowledgeBase.id,
            KbGrant.action == action_perm,
            KbGrant.effect == "DENY",
            or_(KbGrant.expires_at.is_(None), KbGrant.expires_at > func.now()),
            or_(*subject_conds),
        )
    )


def _build_unit_acl_allow_exists(ctx: Any, unit: RoleAuthorizationUnit, action_perm: str):
    """单分配闭环 ALLOW 匹配（USER 匹配本人；ROLE/DEPARTMENT 仅匹配本分配自身角色与部门，杜绝跨分配拼权）"""
    subject_conds: List[Any] = [
        and_(KbGrant.subject_type == "USER", KbGrant.subject_id == str(ctx.user_id)),
        and_(KbGrant.subject_type == "ROLE", KbGrant.subject_id == str(unit.role_code)),
    ]
    subject_conds.extend(
        _dept_grant_match(
            [unit.department_id] if unit.department_id else [],
            [unit.department_path] if unit.department_path else [],
        )
    )
    return exists(
        select(literal(1)).where(
            KbGrant.tenant_id == KnowledgeBase.tenant_id,
            KbGrant.kb_id == KnowledgeBase.id,
            KbGrant.action == action_perm,
            KbGrant.effect == "ALLOW",
            or_(KbGrant.expires_at.is_(None), KbGrant.expires_at > func.now()),
            or_(*subject_conds),
        )
    )


def _build_unit_dept_scope_match(unit: RoleAuthorizationUnit):
    sc = str(unit.scope or "").upper().strip()
    if sc == Scope.ORG.value:
        return literal(True)
    if sc == Scope.DEPARTMENT.value:
        dept_path = normalize_dept_path(unit.department_path)
        if not dept_path:
            return false()
        return or_(
            KnowledgeBase.owner_dept_path == dept_path,
            func.starts_with(KnowledgeBase.owner_dept_path, dept_path + "/"),
        )
    return false()


def _unit_matches_public(unit: RoleAuthorizationUnit, action_perm: str) -> bool:
    if action_perm == Permissions.KB_RETRIEVE.value:
        return True
    return str(unit.scope or "").upper().strip() == Scope.ORG.value


def _iter_eligible_units(
    ctx: Any,
    action_perm: str,
    required_extra_perms: Optional[Sequence[str]] = None,
) -> List[RoleAuthorizationUnit]:
    if action_perm not in KB_ACL_ACTIONS:
        return []
    ceiling = int(getattr(ctx, "user_clearance_ceiling", 0) or 0)
    if ceiling < 1:
        return []
    return [
        unit
        for unit in (getattr(ctx, "role_assignments", None) or [])
        if unit.status == "ACTIVE"
        and unit.has_action(action_perm)
        and (not required_extra_perms or all(unit.has_permission(p) for p in required_extra_perms))
        and min(int(unit.effective_clearance or 0), ceiling) >= 1
    ]


def _build_unit_branch(ctx: Any, unit: RoleAuthorizationUnit, action_perm: str, *, include_doc_level: bool):
    eff_clearance = min(int(unit.effective_clearance or 0), int(getattr(ctx, "user_clearance_ceiling", 0) or 0))
    clearance_cond = (
        func.greatest(KnowledgeBase.min_classification_level, Document.classification_level) <= eff_clearance
        if include_doc_level
        else KnowledgeBase.min_classification_level <= eff_clearance
    )
    scope_or_acl: List[Any] = [_build_unit_acl_allow_exists(ctx, unit, action_perm)]
    if _unit_matches_public(unit, action_perm):
        scope_or_acl.append(KnowledgeBase.visibility == "PUBLIC")
    scope_or_acl.append(and_(KnowledgeBase.visibility == "DEPARTMENT", _build_unit_dept_scope_match(unit)))
    return and_(clearance_cond, or_(*scope_or_acl))


def build_kb_access_condition(
    ctx: Any,
    action: str = Permissions.KB_RETRIEVE.value,
    kb_ids: Optional[Sequence[uuid.UUID]] = None,
    required_extra_perms: Optional[Sequence[str]] = None,
):
    if not getattr(ctx, "is_active", False):
        return false()
    action_perm = str(action or "").strip()
    eligible_units = _iter_eligible_units(ctx, action_perm, required_extra_perms=required_extra_perms)
    if not eligible_units:
        return false()
    conds = [
        KnowledgeBase.tenant_id == ctx.tenant_id,
        KnowledgeBase.status == "ACTIVE",
        not_(_build_global_deny_exists(ctx, action_perm)),
        or_(*[_build_unit_branch(ctx, u, action_perm, include_doc_level=False) for u in eligible_units]),
    ]
    if kb_ids:
        conds.append(KnowledgeBase.id.in_(list(kb_ids)))
    return and_(*conds)


def build_kb_source_type_expr(ctx: Any, action: str = Permissions.KB_RETRIEVE.value):
    action_perm = str(action or "").strip()
    eligible_units = _iter_eligible_units(ctx, action_perm)
    if not eligible_units:
        return literal("SHARED_ACL")
    public_match = any(_unit_matches_public(u, action_perm) for u in eligible_units)
    dept_clauses = [
        and_(
            KnowledgeBase.min_classification_level <= min(int(u.effective_clearance), int(ctx.user_clearance_ceiling)),
            _build_unit_dept_scope_match(u),
        )
        for u in eligible_units
    ]
    return case(
        (and_(KnowledgeBase.visibility == "PUBLIC", literal(public_match)), literal("PUBLIC")),
        (and_(KnowledgeBase.visibility == "DEPARTMENT", or_(*dept_clauses)), literal("DEPARTMENT")),
        else_=literal("SHARED_ACL"),
    )


def build_document_access_condition(
    ctx: Any,
    action: str = Permissions.KB_RETRIEVE.value,
    kb_ids: Optional[Sequence[uuid.UUID]] = None,
    required_extra_perms: Optional[Sequence[str]] = None,
):
    if not getattr(ctx, "is_active", False):
        return false()
    action_perm = str(action or "").strip()
    eligible_units = _iter_eligible_units(ctx, action_perm, required_extra_perms=required_extra_perms)
    if not eligible_units:
        return false()
    conds = [
        Document.tenant_id == ctx.tenant_id,
        Document.kb_id == KnowledgeBase.id,
        Document.tenant_id == KnowledgeBase.tenant_id,
        KnowledgeBase.tenant_id == ctx.tenant_id,
        KnowledgeBase.status == "ACTIVE",
        not_(_build_global_deny_exists(ctx, action_perm)),
        or_(*[_build_unit_branch(ctx, u, action_perm, include_doc_level=True) for u in eligible_units]),
    ]
    if kb_ids:
        conds.append(KnowledgeBase.id.in_(list(kb_ids)))
    return and_(*conds)


def apply_document_authz_join_and_filter(
    stmt,
    ctx: Any,
    action: str = Permissions.KB_RETRIEVE.value,
    kb_ids: Optional[Sequence[uuid.UUID]] = None,
):
    stmt = stmt.join(KnowledgeBase, and_(Document.kb_id == KnowledgeBase.id, Document.tenant_id == KnowledgeBase.tenant_id))
    return stmt.where(build_document_access_condition(ctx=ctx, action=action, kb_ids=kb_ids))
