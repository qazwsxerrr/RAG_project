"""src/rag_kb/core/authz/sql_filters.py —— 带范围 RBAC + 密级 ABAC + 单库例外 ACL 过滤谓词单一事实源 (SSOT)。

核心公式（三条正交路径，杜绝跨单元拼权）：
  Allow(u, a, r) = Active(u, r) ∧ ¬Deny(u, a, r) ∧ (
      [∃ g ∈ Assignments(u) : Action(g, a) ∧ ExtraPerms(g) ∧ Clearance(g, r) ∧ ScopeMatch(g, a, r)]
    ∨ [∃ g ∈ Assignments(u) : ExtraPerms(g) ∧ Clearance(g, r) ∧ RoleAclAllow(g, a, r)]
    ∨ [¬ExtraPerms ∧ Clearance(u, r) ∧ DirectAclAllow(u, a, r)]
  )
"""

import uuid
from typing import Any, List, Optional, Sequence, Tuple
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


def _role_grant_match(unit: RoleAuthorizationUnit):
    """ROLE 型规则严格绑定 (role_code, department_path) 二元组，防止同名角色跨部门穿透"""
    dept_conds: List[Any] = [KbGrant.subject_dept_path.is_(None)]
    norm_path = normalize_dept_path(unit.department_path)
    if norm_path:
        dept_conds.append(
            and_(
                KbGrant.subject_dept_path == norm_path,
                KbGrant.include_sub_depts.is_(False),
            )
        )
        dept_conds.append(
            and_(
                KbGrant.subject_dept_path.isnot(None),
                KbGrant.include_sub_depts.is_(True),
                or_(
                    KbGrant.subject_dept_path == norm_path,
                    func.starts_with(literal(norm_path), KbGrant.subject_dept_path + literal("/")),
                ),
            )
        )
    return and_(
        KbGrant.subject_type == "ROLE",
        KbGrant.subject_id == str(unit.role_code),
        or_(*dept_conds),
    )


def _active_units(ctx: Any) -> List[RoleAuthorizationUnit]:
    return [u for u in (getattr(ctx, "role_assignments", None) or []) if u.status == "ACTIVE"]


def _grant_exists(action_perm: str, effect: str, subject_conds: Sequence[Any]):
    if not subject_conds:
        return false()
    return exists(
        select(literal(1)).where(
            KbGrant.tenant_id == KnowledgeBase.tenant_id,
            KbGrant.kb_id == KnowledgeBase.id,
            KbGrant.action == action_perm,
            KbGrant.effect == effect,
            or_(KbGrant.expires_at.is_(None), KbGrant.expires_at > func.now()),
            or_(*subject_conds),
        )
    )


def _build_global_deny_exists(ctx: Any, action_perm: str):
    subject_conds: List[Any] = [and_(KbGrant.subject_type == "USER", KbGrant.subject_id == str(ctx.user_id))]
    for u in _active_units(ctx):
        if u.role_code:
            subject_conds.append(_role_grant_match(u))
    subject_conds.extend(_dept_grant_match(getattr(ctx, "dept_ids", None) or [], getattr(ctx, "dept_paths", None) or []))
    return _grant_exists(action_perm, "DENY", subject_conds)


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


def _iter_allow_branches(
    ctx: Any,
    action_perm: str,
    required_extra_perms: Optional[Sequence[str]] = None,
) -> List[Tuple[Any, int]]:
    """枚举当前上下文的所有正交放行分支，返回 [(branch_predicate, effective_clearance), ...]。"""
    if action_perm not in KB_ACL_ACTIONS:
        return []
    ceiling = int(getattr(ctx, "user_clearance_ceiling", 0) or 0)
    if ceiling < 1:
        return []

    branches: List[Tuple[Any, int]] = []
    for u in _active_units(ctx):
        if required_extra_perms and not all(u.has_permission(p) for p in required_extra_perms):
            continue
        eff_clr = min(int(u.effective_clearance or 0), ceiling)
        if eff_clr < 1:
            continue

        unit_preds: List[Any] = []
        if u.has_action(action_perm):
            if _unit_matches_public(u, action_perm):
                unit_preds.append(KnowledgeBase.visibility == "PUBLIC")
            dept_scope = _build_unit_dept_scope_match(u)
            if dept_scope is not false():
                unit_preds.append(and_(KnowledgeBase.visibility == "DEPARTMENT", dept_scope))
            if u.role_code:
                unit_preds.append(_grant_exists(action_perm, "ALLOW", [_role_grant_match(u)]))
            if u.department_id or u.department_path:
                unit_dept_conds = _dept_grant_match(
                    [u.department_id] if u.department_id else [],
                    [u.department_path] if u.department_path else [],
                )
                if unit_dept_conds:
                    unit_preds.append(_grant_exists(action_perm, "ALLOW", unit_dept_conds))

        if unit_preds:
            branches.append((or_(*unit_preds), eff_clr))

    if not required_extra_perms:
        direct_subjects: List[Any] = [and_(KbGrant.subject_type == "USER", KbGrant.subject_id == str(ctx.user_id))]
        direct_subjects.extend(
            _dept_grant_match(getattr(ctx, "dept_ids", None) or [], getattr(ctx, "dept_paths", None) or [])
        )
        branches.append((_grant_exists(action_perm, "ALLOW", direct_subjects), ceiling))

    return branches


def _combine_branches(branches: Sequence[Tuple[Any, int]], *, include_doc_level: bool):
    clauses = []
    for pred, eff_clr in branches:
        clr_cond = (
            func.greatest(KnowledgeBase.min_classification_level, Document.classification_level) <= eff_clr
            if include_doc_level
            else KnowledgeBase.min_classification_level <= eff_clr
        )
        clauses.append(and_(clr_cond, pred))
    return or_(*clauses) if clauses else false()


def build_kb_access_condition(
    ctx: Any,
    action: str = Permissions.KB_RETRIEVE.value,
    kb_ids: Optional[Sequence[uuid.UUID]] = None,
    required_extra_perms: Optional[Sequence[str]] = None,
):
    if not getattr(ctx, "is_active", False):
        return false()
    action_perm = str(action or "").strip()
    branches = _iter_allow_branches(ctx, action_perm, required_extra_perms=required_extra_perms)
    if not branches:
        return false()
    conds = [
        KnowledgeBase.tenant_id == ctx.tenant_id,
        KnowledgeBase.status == "ACTIVE",
        not_(_build_global_deny_exists(ctx, action_perm)),
        _combine_branches(branches, include_doc_level=False),
    ]
    if kb_ids:
        conds.append(KnowledgeBase.id.in_(list(kb_ids)))
    return and_(*conds)


def build_kb_max_clearance_expr(
    ctx: Any,
    action: str = Permissions.DOC_UPLOAD.value,
    required_extra_perms: Optional[Sequence[str]] = None,
):
    """逐知识库计算实际命中授权分支的有效密级上限（杜绝跨部门/跨单元全局 max 拉平）"""
    if not getattr(ctx, "is_active", False):
        return literal(0)
    action_perm = str(action or "").strip()
    branches = _iter_allow_branches(ctx, action_perm, required_extra_perms=required_extra_perms)
    if not branches:
        return literal(0)

    base_ok = and_(
        KnowledgeBase.tenant_id == ctx.tenant_id,
        KnowledgeBase.status == "ACTIVE",
        not_(_build_global_deny_exists(ctx, action_perm)),
    )
    clr_exprs = [
        case((and_(base_ok, KnowledgeBase.min_classification_level <= eff_clr, pred), literal(eff_clr)), else_=literal(0))
        for pred, eff_clr in branches
    ]
    if len(clr_exprs) == 1:
        return clr_exprs[0]
    return func.greatest(*clr_exprs)


def build_kb_source_type_expr(ctx: Any, action: str = Permissions.KB_RETRIEVE.value):
    action_perm = str(action or "").strip()
    ceiling = int(getattr(ctx, "user_clearance_ceiling", 0) or 0)
    action_units = [
        u for u in _active_units(ctx)
        if u.has_action(action_perm) and min(int(u.effective_clearance or 0), ceiling) >= 1
    ]
    if not action_units:
        return literal("SHARED_ACL")
    public_match = any(_unit_matches_public(u, action_perm) for u in action_units)
    dept_clauses = [
        and_(
            KnowledgeBase.min_classification_level <= min(int(u.effective_clearance), ceiling),
            _build_unit_dept_scope_match(u),
        )
        for u in action_units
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
    branches = _iter_allow_branches(ctx, action_perm, required_extra_perms=required_extra_perms)
    if not branches:
        return false()
    conds = [
        Document.tenant_id == ctx.tenant_id,
        Document.kb_id == KnowledgeBase.id,
        Document.tenant_id == KnowledgeBase.tenant_id,
        KnowledgeBase.tenant_id == ctx.tenant_id,
        KnowledgeBase.status == "ACTIVE",
        not_(_build_global_deny_exists(ctx, action_perm)),
        _combine_branches(branches, include_doc_level=True),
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
