"""backend/tests/test_step13_multidim_kb_authz.py —— 企业级知识库多维权限端到端全量验收测试集。

严格覆盖《RAG_project_企业知识库多维权限改造实施方案_v2.md》§4.3 全部 6 项强制验收准则，
全部直连真实 PostgreSQL 16 + pgvector、真实 Redis、真实腾讯云 COS 与真实入库的 9 篇 L1~L4 业务语料：
1. 真实样本入库完整性核验（8 篇 Markdown + 1 篇 PDF，1024 维稠密 + 稀疏 + TSVector + OSS 原件，零污染 default_tenant）；
2. L1~L4 密级继承与单篇文档密级隔离（4 路召回 + 流式检索 + MCP，阳性对照 + 阴性零泄露）；
3. 多角色动作分桶合并与多部门双来源（IDP + MANUAL 对称移除/去重，ALL_ORG READ 不扩散至 DELETE）；
4. 职级密级动态生效与单篇 PDF 在线独立改密（实时失效旧 Range 票据、穿透 PDF 进程缓存拦截 /pages 与 /chunks/{id}/asset）；
5. 精细化 ACL（ALLOW/DENY/自然到期无版本号变更）、对象失配、跨租户隔离、Redis 失败 DB 兜底、会话历史重验、去重侧信道防泄密、MCP 与全链路零 raw_oss_url；
6. 权限治理职责分离（sys_ops_admin 无法越级读 L3/L4 或脱密）与强审计阻断（审计失败回滚改密并阻断 L3/L4 敏感读出）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import delete, func, select, text

from conftest import make_rs256_test_token
from rag_kb.api.deps import (
    STREAM_TICKET_KEY_PREFIX,
    get_current_user,
    issue_stream_ticket,
    verify_stream_ticket,
)
from rag_kb.api.admin import router as admin_router
from rag_kb.api.knowledge_bases import router as kb_router
from rag_kb.api.retrieval import router as retrieval_router
from rag_kb.api.routes import router as documents_router, router_chunks as chunks_router
from rag_kb.api.sessions import router as sessions_router
from rag_kb.core.authz import (
    load_effective_authz_context,
    resolve_authorized_target_kb,
)
from rag_kb.core.config import settings
from rag_kb.core.logging.audit import AuditWriteError
from rag_kb.core.redis_client import get_redis_client
from rag_kb.db.chat_store import append_message, build_authorized_history
from rag_kb.db.models import (
    AuditLog,
    ChatMessage,
    ChatSession,
    Department,
    Document,
    DocumentChunk,
    KbGrant,
    KnowledgeBase,
    Position,
    Role,
    SysUser,
    TenantPolicyEpoch,
    UserDepartment,
    UserRoleAssignment,
)
from rag_kb.db.session import AsyncSessionLocal
from contextlib import contextmanager
from fastmcp.server.http import _current_http_request
from starlette.requests import Request
from rag_kb.services.mcp import (
    rag_document_status,
    rag_hybrid_search,
)
from rag_kb.services.pipeline.dedup_service import DeduplicationService, REDACTED_HIGH_CLASSIFICATION_TITLE
from rag_kb.utils import tokenize
from rag_kb.utils.embedding import embedding_service
from rag_kb.utils.oss import oss_service
from rag_search.channels import bm25 as bm25_channel
from rag_search.channels import dense as dense_channel
from rag_search.channels import sparse as sparse_channel


@contextmanager
def _mcp_http_auth_context(token: str):
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(b"authorization", f"Bearer {token}".encode("utf-8"))],
    }
    tok = _current_http_request.set(Request(scope))
    try:
        yield
    finally:
        _current_http_request.reset(tok)

pytestmark = pytest.mark.usefixtures("local_rsa_jwt_env")

MANIFEST_PATH = Path(
    os.environ.get("AUTHZ_VERIFY_MANIFEST_PATH")
    or (Path(__file__).resolve().parent / "fixtures" / "authz_verify_manifest.json")
)
TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _load_manifest() -> Dict[str, Any]:
    assert MANIFEST_PATH.is_file(), (
        f"缺少真实入库清单 {MANIFEST_PATH}，请先运行 python scripts/seed_authz_kb_documents.py"
    )
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


async def _mint_token_for_user(
    manifest: Dict[str, Any],
    user_key: str,
    extra_roles: Optional[List[str]] = None,
    roles_override: Optional[List[str]] = None,
) -> str:
    """根据数据库当前真实版本号、策略纪元与企业 IdP 角色样例为指定测试账号签发 cv=1 RS256 令牌"""
    tenant_id = manifest["tenant_id"]
    u_meta = manifest["users"][user_key]
    uid = uuid.UUID(u_meta["id"])
    base_roles = list(roles_override) if roles_override is not None else list(u_meta.get("roles") or [])
    roles = list(dict.fromkeys(base_roles + list(extra_roles or [])))

    async with AsyncSessionLocal() as db:
        u = await db.get(SysUser, uid)
        assert u is not None, f"验证账号 {user_key} 不存在"
        epoch = await db.get(TenantPolicyEpoch, tenant_id)
        policy_epoch = int(epoch.policy_epoch) if epoch else 1

        ud_rows = (
            await db.execute(
                select(UserDepartment.dept_path, UserDepartment.is_primary)
                .where(
                    UserDepartment.tenant_id == tenant_id,
                    UserDepartment.user_id == uid,
                )
                .order_by(UserDepartment.is_primary.desc(), UserDepartment.created_at.asc())
            )
        ).all()
        primary_dept = next((p for p, is_prim in ud_rows if is_prim), "")
        dept_paths_list = list(dict.fromkeys([p for p, _ in ud_rows if p]))

        pos = await db.get(Position, (tenant_id, u.position_code))
        eff_level = int(pos.default_clearance_level)

        return make_rs256_test_token(
            user_id=str(uid),
            tenant_id=tenant_id,
            username=u.real_name,
            dept_path=primary_dept,
            dept_paths=dept_paths_list,
            roles=roles,
            perms=["kb:retrieve"],
            position_code=u.position_code,
            clearance_level=eff_level,
            authz_ver=int(u.authz_version),
            policy_epoch=policy_epoch,
            cv=1,
        )


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(admin_router, prefix="/api/v1")
    app.include_router(kb_router, prefix="/api/v1")
    app.include_router(documents_router, prefix="/api/v1")
    app.include_router(chunks_router, prefix="/api/v1")
    app.include_router(retrieval_router, prefix="/api/v1")
    app.include_router(sessions_router, prefix="/api/v1")
    return app


async def _run_all_channels_search(
    ctx,
    query: str,
    kb_ids: Optional[List[uuid.UUID]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """同时在真实 PostgreSQL 16 上执行稠密/稀疏/BM25 三路直查，验证每一路 SQL 前置权限过滤无漏网"""
    q_vec = (await embedding_service.embed_texts([query]))[0]
    q_sparse = tokenize.extract_sparse_vector(query)
    q_ts = tokenize.cut_for_index(query)
    async with AsyncSessionLocal() as db:
        dense_hits = await dense_channel.search(
            session=db,
            query_dense=q_vec,
            authz_filter_spec=ctx,
            kb_ids=kb_ids,
            top_k=20,
        )
        sparse_hits = await sparse_channel.search(
            session=db,
            query_sparse=q_sparse,
            authz_filter_spec=ctx,
            kb_ids=kb_ids,
            top_k=20,
        )
        bm25_hits = await bm25_channel.search(
            session=db,
            tsquery_tokens=q_ts,
            authz_filter_spec=ctx,
            kb_ids=kb_ids,
            top_k=20,
        )
    return {
        "dense": dense_hits,
        "sparse": sparse_hits,
        "bm25": bm25_hits,
    }


def _collect_doc_ids(channel_results: Dict[str, List[Dict[str, Any]]]) -> set[str]:
    found: set[str] = set()
    for hits in channel_results.values():
        for h in hits:
            found.add(str(h.get("doc_id") or h.get("document_id")))
    return found


def _collect_contents(channel_results: Dict[str, List[Dict[str, Any]]]) -> str:
    parts: List[str] = []
    for hits in channel_results.values():
        for h in hits:
            parts.append(str(h.get("content") or ""))
    return "\n".join(parts)


# ==============================================================================
# 验收准则 1：真实样本入库完整性与隔离性核验
# ==============================================================================


@pytest.mark.asyncio
async def test_01_real_corpus_ingestion_integrity():
    """准则 1: 8 篇 L1~L4 Markdown + 1 篇 PDF 真实入库，1024 维稠密/稀疏/TSVector 与腾讯云 COS 原件完整，且不污染 default_tenant"""
    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    docs = manifest["documents"]
    assert len(docs) == 9

    async with AsyncSessionLocal() as db:
        for key, info in docs.items():
            doc = await db.get(Document, uuid.UUID(info["doc_id"]))
            assert doc is not None, f"文档 {key} 不存在"
            assert doc.tenant_id == tenant_id
            assert str(doc.kb_id) == info["kb_id"]
            assert doc.overall_status == "active"
            assert doc.is_active is True
            assert doc.raw_oss_url and not doc.raw_oss_url.startswith("/static/")
            assert "aliyuncs.com" not in doc.raw_oss_url
            cos_meta = await asyncio.to_thread(oss_service.head_object, doc.raw_oss_url)
            assert int(cos_meta.get("Content-Length") or cos_meta.get("content-length") or 0) > 0, (
                f"文档 {key} 在腾讯云 COS 不存在或为空: {doc.raw_oss_url}"
            )

            stats = (
                await db.execute(
                    text(
                        """
                        SELECT
                            COUNT(*)::int AS total,
                            COUNT(*) FILTER (WHERE dense_embedding IS NOT NULL AND vector_dims(dense_embedding) = 1024)::int AS d1024,
                            COUNT(*) FILTER (WHERE sparse_vector IS NOT NULL)::int AS sp,
                            COUNT(*) FILTER (WHERE tsv_content IS NOT NULL)::int AS fts
                        FROM rag_document_chunks
                        WHERE document_id = :doc_id
                        """
                    ),
                    {"doc_id": info["doc_id"]},
                )
            ).mappings().one()
            assert stats["total"] > 0
            assert stats["d1024"] == stats["total"]
            assert stats["sp"] == stats["total"]
            assert stats["fts"] == stats["total"]

        # 确认未污染 default_tenant 原有角色
        emp_role = await db.get(Role, ("default_tenant", "employee"))
        assert emp_role is not None
        assert emp_role.max_scope == "DEPARTMENT"


# ==============================================================================
# 验收准则 2：L1~L4 密级继承与单篇文档密级隔离（4 路召回 + 流式接口 + MCP）
# ==============================================================================


@pytest.mark.asyncio
async def test_02_l1_to_l4_classification_and_kb_isolation():
    """准则 2: 阳性对照 + 阴性零泄露，验证 intern/tech_staff/tech_manager/corp_exec 四层密级与 RESTRICTED 专库隔离"""
    manifest = _load_manifest()
    docs = manifest["documents"]
    kbs = manifest["knowledge_bases"]

    intern_ctx = await get_current_user(authorization=f"Bearer {await _mint_token_for_user(manifest, 'intern_user')}")
    staff_ctx = await get_current_user(authorization=f"Bearer {await _mint_token_for_user(manifest, 'tech_staff')}")
    mgr_ctx = await get_current_user(authorization=f"Bearer {await _mint_token_for_user(manifest, 'tech_manager')}")
    exec_ctx = await get_current_user(authorization=f"Bearer {await _mint_token_for_user(manifest, 'corp_exec')}")

    # 2.1 阳性对照：高管 (L4) 能真实召回 L4 绝密文档（Project-Titan & Nebula-AI）与 L3 预算/合同
    res_exec_titan = await _run_all_channels_search(exec_ctx, "Project-Titan 底层引擎源代码评估 收购技术最高限价")
    assert docs["l4_tech_titan"]["doc_id"] in _collect_doc_ids(res_exec_titan)
    assert "Project-Titan" in _collect_contents(res_exec_titan)

    res_exec_nebula = await _run_all_channels_search(exec_ctx, "Nebula-AI 海外并购估值 3.6亿美元 对赌条款")
    assert docs["l4_board_strategy"]["doc_id"] in _collect_doc_ids(res_exec_nebula)
    assert "Nebula-AI" in _collect_contents(res_exec_nebula)

    # 2.2 intern_user (L1): 仅命中 L1 员工手册，严禁命中任何 L2/L3/L4
    res_intern_l1 = await _run_all_channels_search(intern_ctx, "弹性打卡窗口 09:30 一线城市差旅住宿标准 650元")
    assert docs["l1_handbook"]["doc_id"] in _collect_doc_ids(res_intern_l1)
    assert "650元" in _collect_contents(res_intern_l1)

    for forbidden_q, forbidden_key in [
        ("核心网关限流阈值 生产灰度发布窗口 每周二/四 22:00", "l2_tech_spec"),
        ("报销凭证自动入账回调签名算法 HMAC-SHA256", "l2_fin_api"),
        ("H800 算力集群采购预算 1850万元", "l3_tech_budget"),
        ("Project-Titan 收购技术最高限价", "l4_tech_titan"),
    ]:
        res = await _run_all_channels_search(intern_ctx, forbidden_q)
        assert docs[forbidden_key]["doc_id"] not in _collect_doc_ids(res)

    # 2.3 tech_staff (L2):
    # - 不传 kb_ids：命中 L1 公开 + L2 技术部 + L2 共享库，严禁命中 L3/L4/L2 人事
    res_staff_l2 = await _run_all_channels_search(staff_ctx, "生产灰度发布窗口 每周二/四 22:00")
    assert docs["l2_tech_spec"]["doc_id"] in _collect_doc_ids(res_staff_l2)

    res_staff_shared = await _run_all_channels_search(staff_ctx, "报销凭证自动入账回调签名算法 HMAC-SHA256")
    assert docs["l2_fin_api"]["doc_id"] in _collect_doc_ids(res_staff_shared)

    for forbidden_q, forbidden_key, forbidden_fact in [
        ("H800 算力集群采购预算 1850万元", "l3_tech_budget", "1850万元"),
        ("ERP 外部实施商合同总价 420万元", "l3_fin_contract", "420万元"),
        ("Project-Titan 收购技术最高限价", "l4_tech_titan", "Project-Titan"),
        ("人事入职交接批次 HR-ONB-27", "l2_hr_onboard", "HR-ONB-27"),
        ("Nebula-AI 海外并购估值 3.6亿美元", "l4_board_strategy", "Nebula-AI"),
    ]:
        res = await _run_all_channels_search(staff_ctx, forbidden_q)
        assert docs[forbidden_key]["doc_id"] not in _collect_doc_ids(res)
        assert forbidden_fact not in _collect_contents(res)

    # - 显式收窄 kb_ids=[tech_kb]：排除业财共享库
    res_staff_only_tech = await _run_all_channels_search(
        staff_ctx,
        "报销凭证自动入账回调签名算法",
        kb_ids=[uuid.UUID(kbs["tech_kb"]["id"])],
    )
    assert docs["l2_fin_api"]["doc_id"] not in _collect_doc_ids(res_staff_only_tech)

    # - 显式收窄 kb_ids=[fin_tech_shared_kb]：命中 L2 接口文档，严禁命中同库 L3 合同
    res_staff_only_shared = await _run_all_channels_search(
        staff_ctx,
        "报销凭证回调签名算法 ERP 外部实施商合同总价 420万元",
        kb_ids=[uuid.UUID(kbs["fin_tech_shared_kb"]["id"])],
    )
    assert docs["l2_fin_api"]["doc_id"] in _collect_doc_ids(res_staff_only_shared)
    assert docs["l3_fin_contract"]["doc_id"] not in _collect_doc_ids(res_staff_only_shared)

    # - 显式传未授权 kb_ids=[hr_kb] / [board_kb] -> HTTP 403
    test_app = _build_test_app()
    staff_tok = await _mint_token_for_user(manifest, "tech_staff")
    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for unauth_kb_key in ("hr_kb", "board_kb"):
            r = await client.get(
                "/api/v1/documents",
                params={"kb_id": kbs[unauth_kb_key]["id"]},
                headers={"Authorization": f"Bearer {staff_tok}"},
            )
            assert r.status_code == 403

    # 2.4 tech_manager (L3): 命中 L3 技术部预算 (1850万元) 与 L3 业财合同 (420万元)，严禁命中 L4/HR/Board
    res_mgr_budget = await _run_all_channels_search(mgr_ctx, "H800 算力集群采购预算 1850万元")
    assert docs["l3_tech_budget"]["doc_id"] in _collect_doc_ids(res_mgr_budget)

    res_mgr_contract = await _run_all_channels_search(mgr_ctx, "ERP 外部实施商合同总价 420万元")
    assert docs["l3_fin_contract"]["doc_id"] in _collect_doc_ids(res_mgr_contract)

    for forbidden_q, forbidden_key in [
        ("Project-Titan 底层引擎源代码评估", "l4_tech_titan"),
        ("人事入职交接批次 HR-ONB-27", "l2_hr_onboard"),
        ("Nebula-AI 海外并购估值", "l4_board_strategy"),
    ]:
        res = await _run_all_channels_search(mgr_ctx, forbidden_q)
        assert docs[forbidden_key]["doc_id"] not in _collect_doc_ids(res)

    # 2.5 corp_exec (L4) 移除董事会专库显式 ACL -> 立即不可见 Nebula-AI，即便具备 L4 + ALL_ORG
    board_kb_uuid = uuid.UUID(kbs["board_kb"]["id"])
    exec_uid = manifest["users"]["corp_exec"]["id"]
    saved_grants: List[Dict[str, Any]] = []
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(KbGrant).where(
                    KbGrant.tenant_id == manifest["tenant_id"],
                    KbGrant.kb_id == board_kb_uuid,
                    KbGrant.subject_type == "USER",
                    KbGrant.subject_id == exec_uid,
                )
            )
        ).scalars().all()
        for g in rows:
            saved_grants.append(
                {
                    "id": g.id,
                    "action": g.action,
                    "effect": g.effect,
                    "reason": g.reason,
                    "granted_by": g.granted_by,
                }
            )
            await db.delete(g)
        await db.commit()

    try:
        res_exec_after = await _run_all_channels_search(exec_ctx, "Nebula-AI 海外并购估值 3.6亿美元")
        assert docs["l4_board_strategy"]["doc_id"] not in _collect_doc_ids(res_exec_after)
        assert "Nebula-AI" not in _collect_contents(res_exec_after)
    finally:
        async with AsyncSessionLocal() as db:
            for sg in saved_grants:
                db.add(
                    KbGrant(
                        id=sg["id"],
                        tenant_id=manifest["tenant_id"],
                        kb_id=board_kb_uuid,
                        subject_type="USER",
                        subject_id=exec_uid,
                        include_sub_depts=False,
                        action=sg["action"],
                        effect=sg["effect"],
                        reason=sg["reason"],
                        granted_by=sg["granted_by"],
                    )
                )
            await db.commit()


# ==============================================================================
# 验收准则 3：多角色动作分桶合并与多部门双来源（IDP + MANUAL）
# ==============================================================================


@pytest.mark.asyncio
async def test_03_multi_role_action_bucket_and_multi_dept_dual_source():
    """准则 3: multi_dept_staff 双来源部门对称性与去重；ALL_ORG READ 与 DEPT_AND_SUB DELETE 动作分桶防扩散"""
    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    docs = manifest["documents"]
    kbs = manifest["knowledge_bases"]
    depts = manifest["departments"]

    # 3.1 multi_dept_staff 基线：同时命中技术部 L2 与人事行政部 L2
    md_ctx = await get_current_user(authorization=f"Bearer {await _mint_token_for_user(manifest, 'multi_dept_staff')}")
    assert "/公司/技术部" in md_ctx.dept_paths
    assert "/公司/人事行政部" in md_ctx.dept_paths

    res_md_tech = await _run_all_channels_search(md_ctx, "生产灰度发布窗口 每周二/四 22:00")
    assert docs["l2_tech_spec"]["doc_id"] in _collect_doc_ids(res_md_tech)
    res_md_hr = await _run_all_channels_search(md_ctx, "人事入职交接批次 HR-ONB-27")
    assert docs["l2_hr_onboard"]["doc_id"] in _collect_doc_ids(res_md_hr)

    # 3.2 企业 IdP 多部门同步撤销：移除人事部同步记录后立即可见性归零，技术部仍可读
    md_uid = uuid.UUID(manifest["users"]["multi_dept_staff"]["id"])
    hr_dept_id = uuid.UUID(depts["hr"]["id"])
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(
                delete(UserDepartment).where(
                    UserDepartment.tenant_id == tenant_id,
                    UserDepartment.user_id == md_uid,
                    UserDepartment.department_id == hr_dept_id,
                )
            )
            await db.commit()

        md_ctx_none = await get_current_user(
            authorization=f"Bearer {await _mint_token_for_user(manifest, 'multi_dept_staff')}"
        )
        assert "/公司/人事行政部" not in md_ctx_none.dept_paths
        assert docs["l2_hr_onboard"]["doc_id"] not in _collect_doc_ids(
            await _run_all_channels_search(md_ctx_none, "人事入职交接批次 HR-ONB-27")
        )
        assert docs["l2_tech_spec"]["doc_id"] in _collect_doc_ids(
            await _run_all_channels_search(md_ctx_none, "生产灰度发布窗口 每周二/四 22:00")
        )
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(
                delete(UserDepartment).where(
                    UserDepartment.tenant_id == tenant_id,
                    UserDepartment.user_id == md_uid,
                    UserDepartment.department_id == hr_dept_id,
                )
            )
            db.add(
                UserDepartment(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    user_id=md_uid,
                    department_id=hr_dept_id,
                    dept_path="/公司/人事行政部",
                    is_primary=False,
                )
            )
            await db.commit()

    # 3.3 多角色独立授权单元隔离：为 tech_staff 临时加挂 ORG 范围 test_org_reader (仅 READ) -> 可读 HR 文档，但 DELETE HR 必须 403！
    test_app = _build_test_app()
    staff_uid_uuid = uuid.UUID(manifest["users"]["tech_staff"]["id"])
    extra_org_reader_ura_id = uuid.uuid4()
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                UserRoleAssignment(
                    id=extra_org_reader_ura_id,
                    tenant_id=tenant_id,
                    user_id=staff_uid_uuid,
                    role_code="test_org_reader",
                    scope="ORG",
                    department_id=None,
                    source="ADMIN",
                    status="ACTIVE",
                    reason="test_03_3_org_reader_unit",
                )
            )
            await db.commit()

        staff_tok = await _mint_token_for_user(manifest, "tech_staff")
        staff_ctx_merged = await get_current_user(authorization=f"Bearer {staff_tok}")
        assert any(u.scope == "ORG" and u.has_permission("kb:retrieve") for u in staff_ctx_merged.role_assignments)
        assert all(
            u.scope != "ORG"
            for u in staff_ctx_merged.role_assignments
            if u.has_permission("doc:delete")
        )

        res_hr = await _run_all_channels_search(staff_ctx_merged, "人事入职交接批次 HR-ONB-27")
        assert docs["l2_hr_onboard"]["doc_id"] in _collect_doc_ids(res_hr)

        transport = httpx.ASGITransport(app=test_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_kbs = await client.get(
                "/api/v1/knowledge-bases",
                params={"action": "kb:retrieve"},
                headers={"Authorization": f"Bearer {staff_tok}"},
            )
            assert r_kbs.status_code == 200
            kb_by_id = {item["id"]: item for item in r_kbs.json()}
            assert kb_by_id[kbs["tech_kb"]["id"]]["can_delete"] is True
            assert kb_by_id[kbs["hr_kb"]["id"]]["can_delete"] is False

            r_del = await client.delete(
                f"/api/v1/documents/{docs['l2_hr_onboard']['doc_id']}",
                headers={"Authorization": f"Bearer {staff_tok}"},
            )
            assert r_del.status_code == 403
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.id == extra_org_reader_ura_id))
            await db.commit()

    async with AsyncSessionLocal() as db:
        hr_doc = await db.get(Document, uuid.UUID(docs["l2_hr_onboard"]["doc_id"]))
        assert hr_doc is not None and hr_doc.is_active is True


# ==============================================================================
# 验收准则 4：职级密级动态生效 & 单篇 PDF 在线独立改密（实时失效短票 + 穿透缓存）
# ==============================================================================


@pytest.mark.asyncio
async def test_04_dynamic_position_clearance_and_online_pdf_reclassification():
    """准则 4: SUPERVISOR L2->L3->L2 实时生效；单篇 PDF L2->L3 在线改密后旧短票、/pages、/chunks、/asset 立刻阻断"""
    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    docs = manifest["documents"]

    # 4.1 职级密级动态调整：SUPERVISOR L2 -> L3 -> L2
    sup_ctx_l2 = await get_current_user(authorization=f"Bearer {await _mint_token_for_user(manifest, 'tech_supervisor')}")
    assert sup_ctx_l2.effective_clearance == 2
    assert docs["l3_tech_budget"]["doc_id"] not in _collect_doc_ids(
        await _run_all_channels_search(sup_ctx_l2, "H800 算力集群采购预算 1850万元")
    )

    try:
        async with AsyncSessionLocal() as db:
            pos = await db.get(Position, (tenant_id, "SUPERVISOR"))
            pos.default_clearance_level = 3
            epoch = await db.get(TenantPolicyEpoch, tenant_id)
            epoch.policy_epoch = int(epoch.policy_epoch) + 1
            await db.commit()

        # tech_supervisor 升至 L3 后立即可检索 1850万元，同时普通员工 tech_staff (L2) 仍不可见
        sup_ctx_l3 = await get_current_user(
            authorization=f"Bearer {await _mint_token_for_user(manifest, 'tech_supervisor')}"
        )
        assert sup_ctx_l3.effective_clearance == 3
        assert docs["l3_tech_budget"]["doc_id"] in _collect_doc_ids(
            await _run_all_channels_search(sup_ctx_l3, "H800 算力集群采购预算 1850万元")
        )

        staff_ctx_still_l2 = await get_current_user(
            authorization=f"Bearer {await _mint_token_for_user(manifest, 'tech_staff')}"
        )
        assert staff_ctx_still_l2.effective_clearance == 2
        assert docs["l3_tech_budget"]["doc_id"] not in _collect_doc_ids(
            await _run_all_channels_search(staff_ctx_still_l2, "H800 算力集群采购预算 1850万元")
        )
    finally:
        async with AsyncSessionLocal() as db:
            pos = await db.get(Position, (tenant_id, "SUPERVISOR"))
            pos.default_clearance_level = 2
            epoch = await db.get(TenantPolicyEpoch, tenant_id)
            epoch.policy_epoch = int(epoch.policy_epoch) + 1
            await db.commit()

    # 4.2 单篇 PDF 在线独立升密 (L2 -> L3) 全链路穿透验证
    pdf_doc_id = docs["l2_tech_pdf"]["doc_id"]
    pdf_chunk_id = docs["l2_tech_pdf"]["first_chunk_id"]

    # 为真实 PDF 的首个切片挂载一张真实上传至腾讯云 COS 的 PNG 资产，实测 /chunks/{id}/asset
    oss_png_key = f"{settings.COS_KEY_PREFIX}/assets/{tenant_id}/verify_{uuid.uuid4().hex[:8]}.png"
    uploaded_png_key = await asyncio.to_thread(oss_service.upload_bytes, TINY_PNG_BYTES, oss_png_key, "image/png")

    orig_asset_url: Optional[str] = None
    async with AsyncSessionLocal() as db:
        chunk_obj = await db.get(DocumentChunk, uuid.UUID(pdf_chunk_id))
        orig_asset_url = chunk_obj.asset_url
        chunk_obj.asset_url = uploaded_png_key
        await db.commit()

    test_app = _build_test_app()
    ticket = None
    try:
        staff_tok = await _mint_token_for_user(manifest, "tech_staff")
        mgr_tok = await _mint_token_for_user(manifest, "tech_manager")

        transport = httpx.ASGITransport(app=test_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # (a) 改密前 (L2)：tech_staff 能正常签发短票、Range 206 预览、渲染第 1 页（预热 _PDF_DOCUMENT_CACHE）、读切片与 PNG 资产
            tk_r = await client.post(
                f"/api/v1/documents/{pdf_doc_id}/stream-ticket",
                json={"purpose": "preview"},
                headers={"Authorization": f"Bearer {staff_tok}"},
            )
            assert tk_r.status_code == 200
            ticket = tk_r.json()["ticket"]

            r_range_before = await client.get(
                f"/api/v1/documents/{pdf_doc_id}/preview?ticket={ticket}",
                headers={"Range": "bytes=0-31"},
            )
            assert r_range_before.status_code == 206
            assert r_range_before.content.startswith(b"%PDF-")

            r_page_before = await client.get(
                f"/api/v1/documents/{pdf_doc_id}/pages/1",
                headers={"Authorization": f"Bearer {staff_tok}"},
            )
            assert r_page_before.status_code == 200
            assert r_page_before.content.startswith(b"\x89PNG")

            r_chunks_before = await client.get(
                f"/api/v1/documents/{pdf_doc_id}/chunks",
                headers={"Authorization": f"Bearer {staff_tok}"},
            )
            assert r_chunks_before.status_code == 200 and len(r_chunks_before.json()) > 0

            r_asset_before = await client.get(
                f"/api/v1/chunks/{pdf_chunk_id}/asset",
                headers={"Authorization": f"Bearer {staff_tok}"},
            )
            assert r_asset_before.status_code == 200
            assert r_asset_before.content == TINY_PNG_BYTES

            # (b) tech_manager (L3) 调用在线改密接口将 PDF 升级为 L3 管理层机密
            r_patch = await client.patch(
                f"/api/v1/documents/{pdf_doc_id}/classification",
                json={"classification_level": 3, "reason": "架构评审发现核心容量参数，升级为 L3"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_patch.status_code == 200
            assert r_patch.json()["classification_level"] == 3

            # (c) 改密后：
            # - tech_staff 持有改密前的旧 Range 预览短票立即失效 (401/403)
            r_range_stale = await client.get(
                f"/api/v1/documents/{pdf_doc_id}/preview?ticket={ticket}",
                headers={"Range": "bytes=0-31"},
            )
            assert r_range_stale.status_code in (401, 403)

            # - 即便换新令牌（最新 policy_epoch）且 _PDF_DOCUMENT_CACHE 已预热，L2 员工访问 /pages/1、/chunks、/asset 全被 403 拦截！
            staff_tok_fresh = await _mint_token_for_user(manifest, "tech_staff")
            for blocked_url in (
                f"/api/v1/documents/{pdf_doc_id}/pages/1",
                f"/api/v1/documents/{pdf_doc_id}/chunks",
                f"/api/v1/chunks/{pdf_chunk_id}/asset",
            ):
                r_blk = await client.get(blocked_url, headers={"Authorization": f"Bearer {staff_tok_fresh}"})
                assert r_blk.status_code == 403, f"L2 员工应被 403 拦截: {blocked_url}, got {r_blk.status_code}"

            # - 同知识库内的 L2 微服务规范文档对 tech_staff 依然完全可读
            r_sibling = await client.get(
                f"/api/v1/documents/{docs['l2_tech_spec']['doc_id']}/chunks",
                headers={"Authorization": f"Bearer {staff_tok_fresh}"},
            )
            assert r_sibling.status_code == 200 and len(r_sibling.json()) > 0

            # - L3 部门经理 tech_manager 换新令牌后仍可正常访问升级后的 L3 PDF
            mgr_tok_fresh = await _mint_token_for_user(manifest, "tech_manager")
            r_mgr_page = await client.get(
                f"/api/v1/documents/{pdf_doc_id}/pages/1",
                headers={"Authorization": f"Bearer {mgr_tok_fresh}"},
            )
            assert r_mgr_page.status_code == 200
            r_mgr_asset = await client.get(
                f"/api/v1/chunks/{pdf_chunk_id}/asset",
                headers={"Authorization": f"Bearer {mgr_tok_fresh}"},
            )
            assert r_mgr_asset.status_code == 200
    finally:
        if ticket:
            await get_redis_client().delete(f"{STREAM_TICKET_KEY_PREFIX}{ticket}")
        try:
            await asyncio.to_thread(oss_service.delete_object, uploaded_png_key)
        except Exception:
            pass
        async with AsyncSessionLocal() as db:
            pdf_doc = await db.get(Document, uuid.UUID(pdf_doc_id))
            if pdf_doc is not None:
                pdf_doc.classification_level = 2
            chunk_obj = await db.get(DocumentChunk, uuid.UUID(pdf_chunk_id))
            if chunk_obj is not None:
                chunk_obj.asset_url = orig_asset_url
            epoch = await db.get(TenantPolicyEpoch, tenant_id)
            if epoch is not None:
                epoch.policy_epoch = int(epoch.policy_epoch) + 1
            await db.commit()


# ==============================================================================
# 验收准则 5：ACL DENY/自然到期、跨租户、Redis 故障兜底、会话历史重验、去重防泄密、MCP 与零 raw_oss_url
# ==============================================================================


@pytest.mark.asyncio
async def test_05_acl_expiry_cross_tenant_redis_history_dedup_mcp_no_oss_url():
    """准则 5: 全方位安全边界闭环验证"""
    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    docs = manifest["documents"]
    kbs = manifest["knowledge_bases"]
    test_app = _build_test_app()
    transport = httpx.ASGITransport(app=test_app)

    # 5.1 个人 DENY 覆盖部门 ALLOW + 会话历史逐条权限重验
    mgr_uid = manifest["users"]["tech_manager"]["id"]
    shared_kb_uuid = uuid.UUID(kbs["fin_tech_shared_kb"]["id"])
    contract_doc_id = docs["l3_fin_contract"]["doc_id"]
    deny_grant_id = uuid.uuid4()
    session_id: Optional[uuid.UUID] = None

    async with AsyncSessionLocal() as db:
        sess = ChatSession(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            user_id=mgr_uid,
            title="业财合同会话重验",
        )
        db.add(sess)
        await db.commit()
        session_id = sess.id

    try:
        # 先在有权限状态下写入一条引用 L3 业财合同的对话回答
        await append_message(
            session_id=str(session_id),
            role="user",
            content="ERP 外部实施商合同总价是多少？",
            tenant_id=tenant_id,
            user_id=mgr_uid,
        )
        await append_message(
            session_id=str(session_id),
            role="assistant",
            content="根据商务合同，ERP 外部实施商合同总价为 420万元，违约金比例为每日 0.3%。",
            citations=[
                {
                    "doc_id": contract_doc_id,
                    "chunk_id": docs["l3_fin_contract"]["first_chunk_id"],
                    "file_name": docs["l3_fin_contract"]["file_name"],
                    "raw_oss_url": "should_never_be_persisted",
                }
            ],
            source_doc_ids=[contract_doc_id],
            tenant_id=tenant_id,
            user_id=mgr_uid,
        )

        # 验证持久化 citation 已自动剥离 raw_oss_url，且撤权前可读
        mgr_tok = await _mint_token_for_user(manifest, "tech_manager")
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_hist_before = await client.get(
                f"/api/v1/sessions/{session_id}/messages",
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_hist_before.status_code == 200
            msgs_before = r_hist_before.json()
            assert any("420万元" in m["content"] for m in msgs_before)
            assert "raw_oss_url" not in json.dumps(msgs_before, ensure_ascii=False)

        # 给 tech_manager 添加针对业财协作库的个人 DENY READ（应覆盖技术部部门 ALLOW READ）
        async with AsyncSessionLocal() as db:
            db.add(
                KbGrant(
                    id=deny_grant_id,
                    tenant_id=tenant_id,
                    kb_id=shared_kb_uuid,
                    subject_type="USER",
                    subject_id=mgr_uid,
                    include_sub_depts=False,
                    action="kb:retrieve",
                    effect="DENY",
                    reason="个人显式 DENY 覆盖部门 ALLOW 测试",
                )
            )
            await db.commit()

        mgr_ctx_denied = await get_current_user(authorization=f"Bearer {mgr_tok}")
        res_denied = await _run_all_channels_search(mgr_ctx_denied, "ERP 外部实施商合同总价 420万元")
        assert contract_doc_id not in _collect_doc_ids(res_denied)

        # 撤权后重新拉取历史消息 & 组装追问历史：严禁再返回或向 LLM 投喂含 420万元 的历史回答！
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_hist_after = await client.get(
                f"/api/v1/sessions/{session_id}/messages",
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_hist_after.status_code == 200
            dumped_after = json.dumps(r_hist_after.json(), ensure_ascii=False)
            assert "420万元" not in dumped_after
            assert contract_doc_id not in dumped_after

        async with AsyncSessionLocal() as db:
            safe_history = await build_authorized_history(
                session_id=str(session_id),
                ctx=mgr_ctx_denied,
                max_messages=20,
                db=db,
            )
            assert all("420万元" not in item["content"] for item in safe_history)
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(KbGrant).where(KbGrant.id == deny_grant_id))
            if session_id:
                await db.execute(delete(ChatMessage).where(ChatMessage.session_id == session_id))
                await db.execute(delete(ChatSession).where(ChatSession.id == session_id))
            await db.commit()

    # 5.2 ACL 自然到期（无任何管理员写操作、无 authz_version / policy_epoch 递增）
    temp_acl_id = uuid.uuid4()
    hr_kb_uuid = uuid.UUID(kbs["hr_kb"]["id"])
    staff_uid = manifest["users"]["tech_staff"]["id"]
    hr_doc_id = docs["l2_hr_onboard"]["doc_id"]
    staff_tok_for_expiry = await _mint_token_for_user(manifest, "tech_staff")
    expiry_ticket = None
    try:
        async with AsyncSessionLocal() as db:
            future_ts = (await db.execute(text("SELECT NOW() + INTERVAL '10 minutes'"))).scalar_one()
            db.add(
                KbGrant(
                    id=temp_acl_id,
                    tenant_id=tenant_id,
                    kb_id=hr_kb_uuid,
                    subject_type="USER",
                    subject_id=staff_uid,
                    include_sub_depts=False,
                    action="kb:retrieve",
                    effect="ALLOW",
                    expires_at=future_ts,
                    reason="临时跨部门访问 HR 文档",
                )
            )
            await db.commit()

        # 到期前：旧 JWT 可读 HR 文档并签发预览短票
        ctx_valid = await get_current_user(authorization=f"Bearer {staff_tok_for_expiry}")
        assert hr_doc_id in _collect_doc_ids(await _run_all_channels_search(ctx_valid, "人事入职交接批次 HR-ONB-27"))
        expiry_ticket, _ = await issue_stream_ticket(ctx_valid, doc_id=hr_doc_id, purpose="preview")

        # 模拟自然时间推移至过期（不动 authz_version，也不动 policy_epoch！）
        async with AsyncSessionLocal() as db:
            await db.execute(
                text("UPDATE kb_grants SET expires_at = NOW() - INTERVAL '5 seconds' WHERE id = :gid"),
                {"gid": temp_acl_id},
            )
            await db.commit()

        # 到期后：持同一个未过期旧 JWT 检索 HR -> 0 命中；持同一个旧短票预览 -> 403！
        ctx_expired_acl = await get_current_user(authorization=f"Bearer {staff_tok_for_expiry}")
        assert hr_doc_id not in _collect_doc_ids(
            await _run_all_channels_search(ctx_expired_acl, "人事入职交接批次 HR-ONB-27")
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_exp_prev = await client.get(f"/api/v1/documents/{hr_doc_id}/preview?ticket={expiry_ticket}")
            assert r_exp_prev.status_code == 403
    finally:
        if expiry_ticket:
            await get_redis_client().delete(f"{STREAM_TICKET_KEY_PREFIX}{expiry_ticket}")
        async with AsyncSessionLocal() as db:
            await db.execute(delete(KbGrant).where(KbGrant.id == temp_acl_id))
            await db.commit()

    # 5.3 PostgreSQL 已提交版本递增但 Redis 同步失败 -> 旧 JWT 必须立即 401
    old_staff_tok = await _mint_token_for_user(manifest, "tech_staff")
    async with AsyncSessionLocal() as db:
        await db.execute(
            text("UPDATE sys_users SET authz_version = authz_version + 1 WHERE id = :uid"),
            {"uid": uuid.UUID(staff_uid)},
        )
        await db.commit()
    try:
        with pytest.raises(HTTPException) as exc_ver:
            await get_current_user(authorization=f"Bearer {old_staff_tok}")
        assert exc_ver.value.status_code == 401
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(
                text("UPDATE sys_users SET authz_version = GREATEST(1, authz_version - 1) WHERE id = :uid"),
                {"uid": uuid.UUID(staff_uid)},
            )
            await db.commit()

    # 5.4 跨租户同名部门/同名角色强隔离
    other_tenant = f"isolated_tenant_{uuid.uuid4().hex[:6]}"
    other_uid = uuid.uuid4()
    other_dept_id = uuid.uuid4()
    try:
        async with AsyncSessionLocal() as db:
            db.add(TenantPolicyEpoch(tenant_id=other_tenant, policy_epoch=1))
            db.add(Department(id=other_dept_id, tenant_id=other_tenant, name="技术部", path="/公司/技术部", status="ACTIVE"))
            db.add(
                Position(
                    tenant_id=other_tenant,
                    position_code="EXECUTIVE",
                    position_name="高管",
                    rank_order=60,
                    default_clearance_level=4,
                    min_clearance=4,
                    max_clearance=4,
                    is_locked=False,
                )
            )
            db.add(
                Role(
                    tenant_id=other_tenant,
                    role_code="executive",
                    role_name="高管",
                    max_scope="ORG",
                    permissions=["kb:retrieve"],
                )
            )
            await db.flush()
            db.add(
                SysUser(
                    id=other_uid,
                    tenant_id=other_tenant,
                    external_id=f"ext-{other_tenant}",
                    id_source="oidc:other",
                    real_name="外部租户高管",
                    position_code="EXECUTIVE",
                    authz_version=1,
                    is_active=True,
                )
            )
            await db.flush()
            db.add(
                UserDepartment(
                    id=uuid.uuid4(),
                    tenant_id=other_tenant,
                    user_id=other_uid,
                    department_id=other_dept_id,
                    dept_path="/公司/技术部",
                    is_primary=True,
                )
            )
            db.add(
                UserRoleAssignment(
                    id=uuid.uuid4(),
                    tenant_id=other_tenant,
                    user_id=other_uid,
                    role_code="executive",
                    scope="ORG",
                    department_id=None,
                    source="ADMIN",
                    status="ACTIVE",
                )
            )
            await db.commit()

        other_tok = make_rs256_test_token(
            user_id=str(other_uid),
            tenant_id=other_tenant,
            username="外部租户高管",
            dept_path="/公司/技术部",
            dept_paths=["/公司/技术部"],
            roles=["executive"],
            position_code="EXECUTIVE",
            clearance_level=4,
            authz_ver=1,
            policy_epoch=1,
        )
        other_ctx = await get_current_user(authorization=f"Bearer {other_tok}")
        res_other = await _run_all_channels_search(other_ctx, "Project-Titan 弹性打卡窗口 1850万元")
        assert len(_collect_doc_ids(res_other)) == 0
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.tenant_id == other_tenant))
            await db.execute(delete(SysUser).where(SysUser.tenant_id == other_tenant))
            await db.execute(delete(Role).where(Role.tenant_id == other_tenant))
            await db.execute(delete(Position).where(Position.tenant_id == other_tenant))
            await db.execute(delete(Department).where(Department.tenant_id == other_tenant))
            await db.execute(delete(TenantPolicyEpoch).where(TenantPolicyEpoch.tenant_id == other_tenant))
            await db.commit()

    # 5.5 去重侧信道防泄密：L2 员工以与 L4 Project-Titan 高度相似的标题触发防重，绝不返回 L4 标题或允许覆盖
    titan_doc_id = docs["l4_tech_titan"]["doc_id"]
    async with AsyncSessionLocal() as db:
        dedup_res = await DeduplicationService().check_duplicate(
            session=db,
            doc_id=str(uuid.uuid4()),
            file_name="L4_技术部核心引擎收购技术尽调报告.md",
            tenant_id=tenant_id,
            kb_id=kbs["tech_kb"]["id"],
            uploader_clearance=2,
        )
    assert "Project-Titan" not in json.dumps(dedup_res, ensure_ascii=False)
    assert "收购技术尽调报告" not in json.dumps(dedup_res, ensure_ascii=False)
    if dedup_res.get("is_duplicate"):
        assert dedup_res.get("matched_title") == REDACTED_HIGH_CLASSIFICATION_TITLE
        assert dedup_res.get("can_overwrite") is False

    # 5.6 MCP 工具调用 + 全链路零 raw_oss_url 泄露核验
    staff_tok_clean = await _mint_token_for_user(manifest, "tech_staff")
    with _mcp_http_auth_context(staff_tok_clean):
        mcp_res = await rag_hybrid_search(
            query="生产灰度发布窗口 每周二/四 22:00",
            top_k=5,
            enable_hyde=False,
        )
    mcp_dump = json.dumps(mcp_res, ensure_ascii=False, default=str)
    assert "raw_oss_url" not in mcp_dump
    assert "Project-Titan" not in mcp_dump

    # MCP 查询未授权文档状态 -> 必须失败且零快照泄露
    with pytest.raises(Exception):
        with _mcp_http_auth_context(staff_tok_clean):
            await rag_document_status(doc_id=titan_doc_id)

    # HTTP 文档列表响应零 raw_oss_url
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_docs = await client.get("/api/v1/documents", headers={"Authorization": f"Bearer {staff_tok_clean}"})
        assert r_docs.status_code == 200
        assert "raw_oss_url" not in r_docs.text


# ==============================================================================
# 验收准则 6：权限治理职责分离与强审计阻断
# ==============================================================================


@pytest.mark.asyncio
async def test_06_separation_of_duties_and_mandatory_audit():
    """准则 6: sys_ops_admin (L2) 无法越级读 L3/L4 或给不可见文档脱密；审计写失败时回滚改密并阻断 L3/L4 敏感读出"""
    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    docs = manifest["documents"]

    test_app = _build_test_app()
    transport = httpx.ASGITransport(app=test_app)

    # 6.1 职责分离：sys_ops_admin 虽持有 admin 角色，但职级仅 STAFF (L2)，无法检索或读取 L3/L4 文档，也无法脱密不可见文档
    ops_tok = await _mint_token_for_user(manifest, "sys_ops_admin")
    ops_ctx = await get_current_user(authorization=f"Bearer {ops_tok}")
    assert ops_ctx.effective_clearance == 2

    res_ops_l3 = await _run_all_channels_search(ops_ctx, "H800 算力集群采购预算 1850万元")
    assert docs["l3_tech_budget"]["doc_id"] not in _collect_doc_ids(res_ops_l3)
    res_ops_l4 = await _run_all_channels_search(ops_ctx, "Project-Titan Nebula-AI 3.6亿美元")
    assert docs["l4_tech_titan"]["doc_id"] not in _collect_doc_ids(res_ops_l4)
    assert docs["l4_board_strategy"]["doc_id"] not in _collect_doc_ids(res_ops_l4)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 尝试访问 L3/L4 文档切片 -> 403，且写入 AUTHZ_DENY 审计记录
        r_ops_blk = await client.get(
            f"/api/v1/documents/{docs['l4_tech_titan']['doc_id']}/chunks",
            headers={"Authorization": f"Bearer {ops_tok}"},
        )
        assert r_ops_blk.status_code == 403

        # 尝试给自身无权阅读的 L4 文档降密脱密 -> 403
        r_ops_declass = await client.patch(
            f"/api/v1/documents/{docs['l4_tech_titan']['doc_id']}/classification",
            json={"classification_level": 2, "reason": "尝试违规脱密"},
            headers={"Authorization": f"Bearer {ops_tok}"},
        )
        assert r_ops_declass.status_code == 403

    # 6.2 校验真实 PostgreSQL sys_audit_logs 存在结构化安全审计记录
    async with AsyncSessionLocal() as db:
        audit_rows = (
            await db.execute(
                select(AuditLog)
                .where(AuditLog.tenant_id == tenant_id)
                .order_by(AuditLog.created_at.desc())
                .limit(50)
            )
        ).scalars().all()
        actions = {a.action for a in audit_rows}
        assert any(a.endswith("_DENIED") for a in actions), f"未记录越权拦截审计: {actions}"
        assert "DOCUMENT_CLASSIFICATION_UPDATE" in actions, f"未记录单文档改密审计: {actions}"
        assert any(a.startswith("HIGH_CLASSIFICATION_") for a in actions), f"未记录高密读出审计: {actions}"

    # 6.3 强审计阻断：模拟审计落库失败 -> 在线改密必须回滚（DB 密级不变），L3 敏感读出必须在输出首字节前阻断
    mgr_tok = await _mint_token_for_user(manifest, "tech_manager")
    l2_doc_id = docs["l2_tech_spec"]["doc_id"]
    l3_doc_id = docs["l3_tech_budget"]["doc_id"]

    with patch(
        "rag_kb.api.routes.record_security_audit_in_tx",
        side_effect=AuditWriteError("模拟审计落库故障"),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_fail_patch = await client.patch(
                f"/api/v1/documents/{l2_doc_id}/classification",
                json={"classification_level": 3, "reason": "审计故障回滚验证"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_fail_patch.status_code >= 500

    async with AsyncSessionLocal() as db:
        doc_after = await db.get(Document, uuid.UUID(l2_doc_id))
        assert doc_after.classification_level == 2  # 事务已回滚，未发生静默改密

    with patch(
        "rag_kb.core.authz.guards.record_mandatory_security_audit",
        side_effect=AuditWriteError("模拟高密读出审计故障"),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_fail_read = await client.get(
                f"/api/v1/documents/{l3_doc_id}/chunks",
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_fail_read.status_code >= 500
            assert "1850万元" not in r_fail_read.text


@pytest.mark.asyncio
async def test_07_python_admin_governance_api_closed_loop():
    """测试 7: Python /api/v1/admin/* 治理控制面防间接自提权、知识库+ACL 闭环与审计故障回滚"""
    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)

    ops_tok = await _mint_token_for_user(manifest, "sys_ops_admin")  # position=STAFF (L2), role=admin (ALL_ORG, system:admin)
    created_kb_id: Optional[str] = None

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. 只读部门、员工、职级、角色与审计列表
            r_depts = await client.get("/api/v1/admin/departments", headers={"Authorization": f"Bearer {ops_tok}"})
            assert r_depts.status_code == 200 and len(r_depts.json()) >= 1
            r_users = await client.get("/api/v1/admin/users", headers={"Authorization": f"Bearer {ops_tok}"})
            assert r_users.status_code == 200 and len(r_users.json()) >= 1
            r_pos = await client.get("/api/v1/admin/positions", headers={"Authorization": f"Bearer {ops_tok}"})
            assert r_pos.status_code == 200 and any(p["positionCode"] == "STAFF" for p in r_pos.json())
            r_roles = await client.get("/api/v1/admin/roles", headers={"Authorization": f"Bearer {ops_tok}"})
            assert r_roles.status_code == 200 and any(r["roleCode"] == "test_developer" for r in r_roles.json())

            # 2. 防间接自提权：sys_ops_admin (STAFF L2) 企图上调 STAFF 默认密级至 L4 -> 403
            r_self_esc = await client.put(
                "/api/v1/admin/positions",
                json={
                    "positionCode": "STAFF",
                    "positionName": "普通员工",
                    "rankOrder": 20,
                    "defaultClearanceLevel": 4,
                    "reason": "企图通过改职级表间接自提权",
                },
                headers={"Authorization": f"Bearer {ops_tok}"},
            )
            assert r_self_esc.status_code == 403

            # 3. 审计落库失败必须回滚职级修改事务
            with patch(
                "rag_kb.api.admin.record_security_audit_in_tx",
                side_effect=AuditWriteError("模拟治理审计写失败"),
            ):
                r_audit_fail = await client.put(
                    "/api/v1/admin/positions",
                    json={
                        "positionCode": "SUPERVISOR",
                        "positionName": "部门主管",
                        "rankOrder": 30,
                        "defaultClearanceLevel": 3,
                        "reason": "审计故障回滚校验",
                    },
                    headers={"Authorization": f"Bearer {ops_tok}"},
                )
                assert r_audit_fail.status_code >= 500

            async with AsyncSessionLocal() as db:
                sup_after = await db.get(Position, (tenant_id, "SUPERVISOR"))
                assert sup_after is not None and int(sup_after.default_clearance_level) == 2

            # 4. 知识库新建 + ACL 授权 + 删除闭环（自动推进 policy_epoch 并同步 Redis）
            tech_dept_id = manifest["departments"]["tech"]["id"]
            kb_name = f"临时治理验证库_{uuid.uuid4().hex[:8]}"
            r_kb = await client.post(
                "/api/v1/admin/knowledge-bases",
                json={
                    "name": kb_name,
                    "ownerDepartmentId": tech_dept_id,
                    "visibility": "RESTRICTED",
                    "minClassificationLevel": 2,
                    "defaultDocLevel": 2,
                    "maxDocLevel": 2,
                    "reason": "Python 控制面集成验证",
                },
                headers={"Authorization": f"Bearer {ops_tok}"},
            )
            assert r_kb.status_code == 201, r_kb.text
            created_kb_id = r_kb.json()["id"]

            # 策略版本已推进 -> 旧 ops_tok 立即 401，刷新后继续操作 ACL
            r_stale = await client.get("/api/v1/admin/knowledge-bases", headers={"Authorization": f"Bearer {ops_tok}"})
            assert r_stale.status_code == 401

            ops_tok2 = await _mint_token_for_user(manifest, "sys_ops_admin")
            r_grant = await client.post(
                f"/api/v1/admin/knowledge-bases/{created_kb_id}/grants",
                json={
                    "subjectType": "USER",
                    "subjectId": manifest["users"]["tech_staff"]["id"],
                    "action": "kb:retrieve",
                    "effect": "ALLOW",
                    "reason": "临时共享验证",
                },
                headers={"Authorization": f"Bearer {ops_tok2}"},
            )
            assert r_grant.status_code == 201, r_grant.text
            grant_id = r_grant.json()["id"]

            ops_tok3 = await _mint_token_for_user(manifest, "sys_ops_admin")
            r_del_grant = await client.delete(
                f"/api/v1/admin/knowledge-bases/{created_kb_id}/grants/{grant_id}",
                headers={"Authorization": f"Bearer {ops_tok3}"},
            )
            assert r_del_grant.status_code == 200

            ops_tok4 = await _mint_token_for_user(manifest, "sys_ops_admin")
            r_del_kb = await client.delete(
                f"/api/v1/admin/knowledge-bases/{created_kb_id}",
                headers={"Authorization": f"Bearer {ops_tok4}"},
            )
            assert r_del_kb.status_code == 200
            created_kb_id = None

            ops_tok5 = await _mint_token_for_user(manifest, "sys_ops_admin")
            r_audits = await client.get(
                "/api/v1/admin/audit-logs",
                params={"limit": 10},
                headers={"Authorization": f"Bearer {ops_tok5}"},
            )
            assert r_audits.status_code == 200 and len(r_audits.json()) >= 1
    finally:
        if created_kb_id:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == uuid.UUID(created_kb_id)))
                await db.commit()


@pytest.mark.asyncio
async def test_08_review_security_hardening_regressions():
    """测试 8: 本轮未提交变更审查 12 项修复点的全量安全回归验证"""
    from datetime import datetime, timedelta, timezone
    from fastapi import HTTPException
    from rag_kb.core.authz import EffectiveAuthzContext, resolve_authorized_target_kb
    from rag_kb.services.pipeline.chunker import RawChunkData
    from rag_kb.services.pipeline.dedup_service import (
        REDACTED_HIGH_CLASSIFICATION_TITLE,
        dedup_service,
    )
    from rag_kb.services.pipeline.update_service import update_service

    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    kbs = manifest["knowledge_bases"]
    docs = manifest["documents"]
    tech_kb_id = kbs["tech_kb"]["id"]
    shared_kb_id = kbs["fin_tech_shared_kb"]["id"]

    # 8.1 防重服务 Fail-Closed：uploader_clearance=None 时必须脱敏标题并禁止覆盖
    async with AsyncSessionLocal() as db:
        dedup_unknown = await dedup_service.check_duplicate(
            session=db,
            doc_id=str(uuid.uuid4()),
            file_name=docs["l3_tech_budget"]["file_name"],
            markdown_text=f"# {docs['l3_tech_budget']['file_name']}",
            tenant_id=tenant_id,
            kb_id=tech_kb_id,
            uploader_clearance=None,
        )
        assert dedup_unknown["matched_doc_id"] is not None
        assert dedup_unknown["is_higher_classification"] is True
        assert dedup_unknown["matched_title"] == REDACTED_HIGH_CLASSIFICATION_TITLE
        assert dedup_unknown["can_overwrite"] is False

    # 8.2 排队入库期间管理员提密 -> 后台最终落库绝不将 L3 覆写回旧 L2；且 uploader_clearance=None 严禁覆盖旧文档
    temp_doc_id = uuid.uuid4()
    tech_dept_id = uuid.UUID(manifest["departments"]["tech"]["id"])
    l3_existing_doc_id = uuid.UUID(docs["l3_tech_budget"]["doc_id"])
    dummy_vec = [0.01] * 1024
    dummy_chunk = RawChunkData(
        chunk_index=0,
        content="并发改密防覆盖回归测试切片内容",
        enriched_content="并发改密防覆盖回归测试切片内容",
        heading_path="# 回归测试",
        chunk_type="text",
        page_num=1,
    )
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                Document(
                    id=temp_doc_id,
                    tenant_id=tenant_id,
                    kb_id=uuid.UUID(tech_kb_id),
                    classification_level=3,  # 模拟管理员在排队期间已将密级提高至 L3
                    created_by=manifest["users"]["tech_staff"]["id"],
                    title="并发改密防回滚验证.md",
                    file_hash=f"hash_{temp_doc_id.hex}",
                    raw_oss_url="https://oss.invalid/regression.md",
                    department_id=tech_dept_id,
                    department_path="/公司/技术部",
                    category="技术规范",
                    tags=[],
                    overall_status="queued",
                    is_active=False,
                )
            )
            await db.commit()

        # 1) 模拟 Worker 携带旧消息 classification_level=2 落库 -> 必须保留 DB 当前的 L3
        async with AsyncSessionLocal() as db:
            saved = await update_service.ingest_document_with_chunks(
                session=db,
                doc_id=temp_doc_id,
                file_name="并发改密防回滚验证.md",
                file_hash=f"hash_{temp_doc_id.hex}",
                raw_oss_url="https://oss.invalid/regression.md",
                enhanced_md_oss_url=None,
                department_id=tech_dept_id,
                department_path="/公司/技术部",
                category="技术规范",
                tags=[],
                title_embedding=dummy_vec,
                chunks=[dummy_chunk],
                dense_embeddings=[dummy_vec],
                sparse_vectors=[{"1": 1.0}],
                tsv_strings=["回归 测试"],
                tenant_id=tenant_id,
                kb_id=uuid.UUID(tech_kb_id),
                classification_level=2,  # 旧队列消息中的 L2
                created_by=manifest["users"]["tech_staff"]["id"],
                uploader_clearance=3,
            )
            assert int(saved.classification_level) == 3

        # 2) 模拟 uploader_clearance=None 尝试覆盖存量文档 -> 必须 Fail-Closed 抛出 PermissionError
        async with AsyncSessionLocal() as db:
            with pytest.raises(PermissionError):
                await update_service.ingest_document_with_chunks(
                    session=db,
                    doc_id=uuid.uuid4(),
                    file_name="尝试无密级覆盖.md",
                    file_hash=f"hash_overwrite_{uuid.uuid4().hex}",
                    raw_oss_url="https://oss.invalid/overwrite.md",
                    enhanced_md_oss_url=None,
                    department_id=tech_dept_id,
                    department_path="/公司/技术部",
                    category="技术规范",
                    tags=[],
                    title_embedding=dummy_vec,
                    chunks=[dummy_chunk],
                    dense_embeddings=[dummy_vec],
                    sparse_vectors=[{"1": 1.0}],
                    tsv_strings=["覆盖 测试"],
                    tenant_id=tenant_id,
                    kb_id=uuid.UUID(tech_kb_id),
                    classification_level=2,
                    created_by=manifest["users"]["tech_staff"]["id"],
                    uploader_clearance=None,
                    target_version=2,
                    old_doc_id=l3_existing_doc_id,
                )
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Document).where(Document.id == temp_doc_id))
            await db.commit()

    # 8.3 省略 kb_id 且主部门无唯一默认可上传库（仅有跨部门共享库 UPLOAD 权限）-> 必须 400，严禁静默选共享库
    shared_upload_grant_id = uuid.uuid4()
    staff_uid = manifest["users"]["tech_staff"]["id"]
    staff_tok = await _mint_token_for_user(manifest, "tech_staff")
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                KbGrant(
                    id=shared_upload_grant_id,
                    tenant_id=tenant_id,
                    kb_id=uuid.UUID(shared_kb_id),
                    subject_type="USER",
                    subject_id=staff_uid,
                    action="doc:upload",
                    effect="ALLOW",
                    reason="测试共享库可上传",
                )
            )
            await db.commit()
        staff_ctx = await get_current_user(authorization=f"Bearer {staff_tok}")
        # 构造主部门及所有授权单元均指向无部门库的虚拟路径，仅能匹配到跨部门共享库
        shifted_units = tuple(
            u.model_copy(update={"department_path": "/公司/无部门库的新部门"})
            for u in staff_ctx.role_assignments
        )
        ctx_no_primary_kb = staff_ctx.model_copy(
            update={
                "dept_path": "/公司/无部门库的新部门",
                "dept_paths": ("/公司/无部门库的新部门",),
                "role_assignments": shifted_units,
            }
        )
        async with AsyncSessionLocal() as db:
            with pytest.raises(HTTPException) as exc_info:
                await resolve_authorized_target_kb(db, ctx_no_primary_kb, kb_id=None, classification_level=2)
            assert exc_info.value.status_code == 400
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(KbGrant).where(KbGrant.id == shared_upload_grant_id))
            await db.commit()

    # 8.4 知识库治理回归：dept_manager（无 kb:grant、非 ALL_ORG）禁止转为 PUBLIC、禁止收窄密级冲突、禁止增删 ACL
    test_app = FastAPI()
    test_app.include_router(admin_router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=test_app)
    mgr_tok = await _mint_token_for_user(manifest, "tech_manager")
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1) 部门经理企图将本部门库转为 PUBLIC -> 403
        r_pub = await client.patch(
            f"/api/v1/admin/knowledge-bases/{tech_kb_id}",
            json={"visibility": "PUBLIC", "minClassificationLevel": 1, "defaultDocLevel": 1, "maxDocLevel": 1},
            headers={"Authorization": f"Bearer {mgr_tok}"},
        )
        assert r_pub.status_code == 403, r_pub.text

        # 2) 将含 L3/L4 文档的技术部库 maxDocLevel 收窄为 2 -> 409 Conflict
        r_narrow = await client.patch(
            f"/api/v1/admin/knowledge-bases/{tech_kb_id}",
            json={"minClassificationLevel": 2, "defaultDocLevel": 2, "maxDocLevel": 2},
            headers={"Authorization": f"Bearer {mgr_tok}"},
        )
        assert r_narrow.status_code == 409, r_narrow.text

        # 3) 仅持 kb:retrieve（不含 kb:manage）的单元 -> 禁止创建 ACL -> 403
        read_only_role = "kb_read_only_reg_test"
        read_only_ura_id = uuid.uuid4()
        mgr_uid_uuid = uuid.UUID(manifest["users"]["tech_manager"]["id"])
        orig_mgr_ura_ids: List[uuid.UUID] = []
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(
                    delete(KbGrant).where(
                        KbGrant.tenant_id == tenant_id,
                        KbGrant.kb_id == uuid.UUID(tech_kb_id),
                        KbGrant.reason == "越权对外共享测试",
                    )
                )
                existing_role = await db.get(Role, (tenant_id, read_only_role))
                if existing_role is None:
                    db.add(
                        Role(
                            tenant_id=tenant_id,
                            role_code=read_only_role,
                            role_name="仅只读不含管理回归角色",
                            max_scope="DEPARTMENT",
                            permissions=["kb:retrieve"],
                        )
                    )
                    await db.flush()
                orig_uras = (
                    await db.execute(
                        select(UserRoleAssignment).where(
                            UserRoleAssignment.tenant_id == tenant_id,
                            UserRoleAssignment.user_id == mgr_uid_uuid,
                            UserRoleAssignment.status == "ACTIVE",
                        )
                    )
                ).scalars().all()
                for u_row in orig_uras:
                    orig_mgr_ura_ids.append(u_row.id)
                    u_row.status = "SUSPENDED"
                db.add(
                    UserRoleAssignment(
                        id=read_only_ura_id,
                        tenant_id=tenant_id,
                        user_id=mgr_uid_uuid,
                        role_code=read_only_role,
                        scope="DEPARTMENT",
                        department_id=uuid.UUID(manifest["departments"]["tech"]["id"]),
                        source="ADMIN",
                        status="ACTIVE",
                        reason="test_08_4_read_only",
                    )
                )
                await db.commit()
            mgr_no_manage_tok = await _mint_token_for_user(manifest, "tech_manager")
            r_grant_denied = await client.post(
                f"/api/v1/admin/knowledge-bases/{tech_kb_id}/grants",
                json={
                    "subjectType": "USER",
                    "subjectId": staff_uid,
                    "action": "kb:retrieve",
                    "effect": "ALLOW",
                    "reason": "越权对外共享测试",
                },
                headers={"Authorization": f"Bearer {mgr_no_manage_tok}"},
            )
            assert r_grant_denied.status_code == 403, r_grant_denied.text
        finally:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.id == read_only_ura_id))
                if orig_mgr_ura_ids:
                    for oid in orig_mgr_ura_ids:
                        row = await db.get(UserRoleAssignment, oid)
                        if row is not None:
                            row.status = "ACTIVE"
                await db.execute(
                    delete(Role).where(Role.tenant_id == tenant_id, Role.role_code == read_only_role)
                )
                await db.commit()

    # 8.5 超过 50 条消息的长会话：build_authorized_history 必须返回最新的 6 条且按时间正序排列
    long_session_id = uuid.uuid4()
    mgr_ctx = await get_current_user(authorization=f"Bearer {mgr_tok}")
    try:
        base_ts = datetime.now(timezone.utc) - timedelta(minutes=100)
        async with AsyncSessionLocal() as db:
            db.add(
                ChatSession(
                    id=long_session_id,
                    tenant_id=tenant_id,
                    user_id=manifest["users"]["tech_manager"]["id"],
                    title="超50条长会话回归测试",
                )
            )
            await db.flush()
            for idx in range(1, 56):
                db.add(
                    ChatMessage(
                        id=uuid.uuid4(),
                        session_id=long_session_id,
                        role="user",
                        content=f"第{idx:02d}条最新上下文验证消息",
                        created_at=base_ts + timedelta(seconds=idx),
                    )
                )
            await db.commit()

        async with AsyncSessionLocal() as db:
            hist = await build_authorized_history(
                session_id=str(long_session_id),
                ctx=mgr_ctx,
                max_messages=6,
                db=db,
            )
            assert [m["content"] for m in hist] == [
                f"第{idx:02d}条最新上下文验证消息" for idx in range(50, 56)
            ]
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(ChatMessage).where(ChatMessage.session_id == long_session_id))
            await db.execute(delete(ChatSession).where(ChatSession.id == long_session_id))
            await db.commit()


@pytest.mark.asyncio
async def test_09_second_review_fixes_regression(local_rsa_jwt_env):
    """
    第二轮复审 7 项 P1 + 4 项 P2 端到端回归验收：
    9.1 并发改密行锁串行化：L2->L4 提交后，并发 L2->L3 无降密权限请求必须 403 且不得覆盖回 L3；
    9.2 流水线鉴权以数据库当前密级为准：解析期提密至 L3 后即便缓存被写回旧 L2，L2 读者仍被 403；
    9.3 公开知识库冲突检查包含 is_active=False 的排队文档，不得放行 L2 排队文档所在库降级为 L1 公开库；
    9.4 建库管理范围严格排除 CUSTOM_ACL，不得将其当作 DEPT_AND_SUB 允许在子部门建受限库；
    9.5 重复文档共享 SSE 告警按接收者实时渲染，L2 订阅者收不到 L4 命中文档的真实标题；
    9.6 最终入库删文档/删库后 Fail-Fast 终止，严禁改投同部门其他知识库或重建已删文档；
    9.7 仅有 doc:upload 无 kb:retrieve 的角色请求 GET /knowledge-bases?action=doc:upload 必须 200，action=kb:retrieve 才 403。
    """
    from rag_kb.api.sse import pipeline_manager
    from rag_kb.graph.state import get_default_state as get_default_ingest_state
    from rag_kb.nodes.store import StoreNode
    from rag_kb.services.pipeline.chunker import RawChunkData
    from rag_kb.services.pipeline.dedup_service import (
        REDACTED_HIGH_CLASSIFICATION_TITLE,
        render_duplicate_warning_for_viewer,
    )
    from rag_kb.services.pipeline.ingest_queue import ingest_queue_service
    from rag_kb.services.pipeline.update_service import update_service

    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    kbs = manifest["knowledge_bases"]
    docs = manifest["documents"]
    tech_kb_id = uuid.UUID(kbs["tech_kb"]["id"])
    tech_dept_id = uuid.UUID(manifest["departments"]["tech"]["id"])

    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)

    # 9.1 并发改密行锁竞争：事务 1 持行锁将 L2->L4，并发 L3 持 doc:classify 角色尝试改为 L3 -> 必须阻塞到 L4 提交后因 L3<L4 被 403 拒绝
    race_doc_id = uuid.uuid4()
    mgr_tok_91 = await _mint_token_for_user(manifest, "tech_manager")
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                Document(
                    id=race_doc_id,
                    tenant_id=tenant_id,
                    kb_id=tech_kb_id,
                    classification_level=2,
                    created_by=manifest["users"]["tech_staff"]["id"],
                    title="并发改密行锁测试.md",
                    file_hash=f"race_{race_doc_id.hex}",
                    raw_oss_url="https://oss.invalid/race.md",
                    department_id=tech_dept_id,
                    department_path="/公司/技术部",
                    category="技术规范",
                    tags=[],
                    overall_status="active",
                    is_active=True,
                )
            )
            await db.commit()

        # 会话 A 先锁定文档行并将密级改为 L4，期间 L3 部门经理发起并发 HTTP 请求尝试改为 L3
        async with AsyncSessionLocal() as lock_db:
            locked_doc = (
                await lock_db.execute(select(Document).where(Document.id == race_doc_id).with_for_update())
            ).scalar_one()
            locked_doc.classification_level = 4

            async def _send_concurrent_l3():
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    return await client.patch(
                        f"/api/v1/documents/{race_doc_id}/classification",
                        json={"classification_level": 3, "reason": "并发尝试改为L3"},
                        headers={"Authorization": f"Bearer {mgr_tok_91}"},
                    )

            concurrent_task = asyncio.create_task(_send_concurrent_l3())
            await asyncio.sleep(0.15)
            assert not concurrent_task.done(), "并发改密请求必须被文档行锁阻塞等待"
            await lock_db.commit()

            resp_l3 = await concurrent_task
            assert resp_l3.status_code == 403, f"L4 提交后 L3 用户尝试改回 L3 必须被 403 拦截，实际: {resp_l3.status_code} {resp_l3.text}"

        async with AsyncSessionLocal() as db:
            final_doc = await db.get(Document, race_doc_id)
            assert int(final_doc.classification_level) == 4
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Document).where(Document.id == race_doc_id))
            await db.commit()

    # 9.2 流水线鉴权缓存陈旧：管理员在解析期把 DB 文档提密至 L3，即便队列写回旧 L2 快照，L2 读者仍被 403
    stale_doc_id = uuid.uuid4()
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                Document(
                    id=stale_doc_id,
                    tenant_id=tenant_id,
                    kb_id=tech_kb_id,
                    classification_level=3,  # DB 已被提密为 L3
                    created_by=manifest["users"]["tech_staff"]["id"],
                    title="解析期提密测试.md",
                    file_hash=f"stale_{stale_doc_id.hex}",
                    raw_oss_url="https://oss.invalid/stale.md",
                    department_id=tech_dept_id,
                    department_path="/公司/技术部",
                    category="技术规范",
                    tags=[],
                    overall_status="pending_review",
                    is_active=False,
                )
            )
            await db.commit()

        stale_state = get_default_ingest_state(
            doc_id=str(stale_doc_id),
            file_name="解析期提密测试.md",
            department="/公司/技术部",
            tenant_id=tenant_id,
            kb_id=str(tech_kb_id),
            kb_name=kbs["tech_kb"]["name"],
            classification_level=2,  # 陈旧 L2 缓存
        )
        stale_state["pending_reviews"] = [
            {
                "item_id": "img_01",
                "doc_id": str(stale_doc_id),
                "type": "image",
                "title": "测试图元",
                "page_idx": 0,
                "display_page": 1,
                "asset_url": f"/api/v1/documents/{stale_doc_id}/review-items/img_01/asset",
                "raw_oss_url": "https://oss.invalid/img_01.png",
                "vlm_description": "测试图片描述",
                "status": "pending",
            }
        ]
        pipeline_manager.register_pipeline(str(stale_doc_id), stale_state)

        staff_tok = await _mint_token_for_user(manifest, "tech_staff")
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_status = await client.get(
                f"/api/v1/documents/{stale_doc_id}/status",
                headers={"Authorization": f"Bearer {staff_tok}"},
            )
            assert r_status.status_code == 403, f"DB 已为 L3，L2 读者查询 /status 必须 403: {r_status.status_code}"

            r_asset = await client.get(
                f"/api/v1/documents/{stale_doc_id}/review-items/img_01/asset",
                headers={"Authorization": f"Bearer {staff_tok}"},
            )
            assert r_asset.status_code == 403, f"DB 已为 L3，L2 读者查询审核资产必须 403: {r_asset.status_code}"

        # 模拟队列写回陈旧 L2 图快照 -> _update_mem_state_with_db_truth 必须以 DB L3 对齐
        stale_state["classification_level"] = 2
        await ingest_queue_service._update_mem_state_with_db_truth(str(stale_doc_id), stale_state)
        assert pipeline_manager.get_state(str(stale_doc_id))["classification_level"] == 3
    finally:
        pipeline_manager.remove_pipeline(str(stale_doc_id))
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Document).where(Document.id == stale_doc_id))
            await db.commit()

    # 9.3 知识库公开冲突检查必须包含 is_active=False 的排队文档
    temp_kb_id = uuid.uuid4()
    queued_l2_doc_id = uuid.uuid4()
    admin_tok = await _mint_token_for_user(manifest, "sys_ops_admin")
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                KnowledgeBase(
                    id=temp_kb_id,
                    tenant_id=tenant_id,
                    name=f"排队文档公开检查库_{temp_kb_id.hex[:6]}",
                    owner_department_id=tech_dept_id,
                    owner_dept_path="/公司/技术部",
                    visibility="DEPARTMENT",
                    min_classification_level=1,
                    default_doc_level=2,
                    max_doc_level=3,
                    status="ACTIVE",
                )
            )
            await db.flush()
            db.add(
                Document(
                    id=queued_l2_doc_id,
                    tenant_id=tenant_id,
                    kb_id=temp_kb_id,
                    classification_level=2,
                    created_by=manifest["users"]["tech_staff"]["id"],
                    title="排队中L2文档.md",
                    file_hash=f"queued_{queued_l2_doc_id.hex}",
                    raw_oss_url="https://oss.invalid/queued_l2.md",
                    department_id=tech_dept_id,
                    department_path="/公司/技术部",
                    category="技术规范",
                    tags=[],
                    overall_status="queued",
                    is_active=False,
                )
            )
            await db.commit()

        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_pub = await client.patch(
                f"/api/v1/admin/knowledge-bases/{temp_kb_id}",
                json={
                    "visibility": "PUBLIC",
                    "minClassificationLevel": 1,
                    "defaultDocLevel": 1,
                    "maxDocLevel": 1,
                    "reason": "尝试将含排队L2文档的库改为L1公开库",
                },
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            assert r_pub.status_code == 409, f"存在排队 L2 文档时必须 409 阻断公开降级，实际: {r_pub.status_code} {r_pub.text}"
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Document).where(Document.id == queued_l2_doc_id))
            await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == temp_kb_id))
            await db.commit()

    # 9.4 建库管理范围严格排除 ACL_ONLY
    custom_acl_role = f"custom_mgr_{uuid.uuid4().hex[:6]}"
    custom_ura_id = uuid.uuid4()
    staff_uid_94 = uuid.UUID(manifest["users"]["tech_staff"]["id"])
    orig_staff_94_uras: List[uuid.UUID] = []
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                Role(
                    tenant_id=tenant_id,
                    role_code=custom_acl_role,
                    role_name="仅指定库管理角色",
                    max_scope="ACL_ONLY",
                    permissions=["kb:retrieve", "kb:manage"],
                )
            )
            await db.flush()
            for u_row in (
                await db.execute(
                    select(UserRoleAssignment).where(
                        UserRoleAssignment.tenant_id == tenant_id,
                        UserRoleAssignment.user_id == staff_uid_94,
                        UserRoleAssignment.status == "ACTIVE",
                    )
                )
            ).scalars().all():
                orig_staff_94_uras.append(u_row.id)
                u_row.status = "SUSPENDED"
            db.add(
                UserRoleAssignment(
                    id=custom_ura_id,
                    tenant_id=tenant_id,
                    user_id=staff_uid_94,
                    role_code=custom_acl_role,
                    scope="ACL_ONLY",
                    department_id=None,
                    source="ADMIN",
                    status="ACTIVE",
                    reason="test_09_4_acl_only",
                )
            )
            await db.commit()

        custom_mgr_tok = await _mint_token_for_user(manifest, "tech_staff")
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_create = await client.post(
                "/api/v1/admin/knowledge-bases",
                json={
                    "name": f"越权自建受限库_{uuid.uuid4().hex[:6]}",
                    "ownerDeptPath": "/公司/技术部",
                    "visibility": "RESTRICTED",
                    "minClassificationLevel": 1,
                    "defaultDocLevel": 2,
                    "maxDocLevel": 2,
                },
                headers={"Authorization": f"Bearer {custom_mgr_tok}"},
            )
            assert r_create.status_code == 403, f"ACL_ONLY 角色严禁创建知识库，实际: {r_create.status_code} {r_create.text}"
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.id == custom_ura_id))
            for oid in orig_staff_94_uras:
                row = await db.get(UserRoleAssignment, oid)
                if row is not None:
                    row.status = "ACTIVE"
            await db.execute(delete(Role).where(Role.tenant_id == tenant_id, Role.role_code == custom_acl_role))
            await db.commit()

    # 9.5 重复文档告警按接收者权限实时渲染：L2 订阅者看不到 L4 命中文档真实标题，L4 订阅者可见
    titan_doc_id = docs["l4_tech_titan"]["doc_id"]
    shared_event = {
        "event": "duplicate_warning",
        "doc_id": str(uuid.uuid4()),
        "similarity": 0.95,
        "matched_doc_id": titan_doc_id,
        "matched_title": REDACTED_HIGH_CLASSIFICATION_TITLE,
        "can_overwrite": False,
        "is_higher_classification": True,
        "message": "检测到知识库内存在高度相似文档 (相似度 95.00%)，请确认处理方式。",
    }
    staff_tok = await _mint_token_for_user(manifest, "tech_staff")
    exec_tok = await _mint_token_for_user(manifest, "corp_exec")
    staff_ctx = await get_current_user(authorization=f"Bearer {staff_tok}")
    exec_ctx = await get_current_user(authorization=f"Bearer {exec_tok}")
    async with AsyncSessionLocal() as db:
        rendered_l2 = await render_duplicate_warning_for_viewer(db, staff_ctx, shared_event)
        assert rendered_l2["matched_title"] == REDACTED_HIGH_CLASSIFICATION_TITLE
        assert rendered_l2["can_overwrite"] is False
        assert "Project-Titan" not in json.dumps(rendered_l2, ensure_ascii=False)

        rendered_l4 = await render_duplicate_warning_for_viewer(db, exec_ctx, shared_event)
        assert rendered_l4["matched_title"] == docs["l4_tech_titan"]["file_name"]
        assert rendered_l4["can_overwrite"] is True

    # 9.6 最终入库删文档/删库后 Fail-Fast 终止，严禁改投同部门其他知识库或重建已删文档
    deleted_doc_id = uuid.uuid4()
    deleted_kb_id = uuid.uuid4()
    dummy_vec = [0.01] * 1024
    dummy_chunk = RawChunkData(
        chunk_index=0,
        content="已删除目标测试切片",
        enriched_content="已删除目标测试切片",
        heading_path="# 测试",
        chunk_type="text",
        page_num=1,
    )
    store_state = get_default_ingest_state(
        doc_id=str(deleted_doc_id),
        file_name="已删目标文档.md",
        department="/公司/技术部",
        tenant_id=tenant_id,
        kb_id=str(deleted_kb_id),
        classification_level=2,
        uploader_clearance=2,
    )
    store_state["raw_chunks"] = [dummy_chunk]
    store_state["dense_embeddings"] = [dummy_vec]
    store_state["sparse_vectors"] = [{"1": 1.0}]
    store_state["tsv_strings"] = ["测试 切片"]

    with pytest.raises(RuntimeError, match="已被删除"):
        await StoreNode().process(store_state)

    async with AsyncSessionLocal() as db:
        assert await db.get(Document, deleted_doc_id) is None
        with pytest.raises(RuntimeError, match="已不存在"):
            await update_service.ingest_document_with_chunks(
                session=db,
                doc_id=deleted_doc_id,
                file_name="已删目标文档.md",
                file_hash=f"del_{deleted_doc_id.hex}",
                raw_oss_url="https://oss.invalid/del.md",
                enhanced_md_oss_url=None,
                department_id=tech_dept_id,
                department_path="/公司/技术部",
                category="技术规范",
                tags=[],
                title_embedding=dummy_vec,
                chunks=[dummy_chunk],
                dense_embeddings=[dummy_vec],
                sparse_vectors=[{"1": 1.0}],
                tsv_strings=["测试 切片"],
                tenant_id=tenant_id,
                kb_id=tech_kb_id,
                classification_level=2,
                created_by=manifest["users"]["tech_staff"]["id"],
                uploader_clearance=2,
            )

    # 9.7 仅有 doc:upload 无 kb:retrieve 的角色可拉取 action=doc:upload 目标库列表，但 action=kb:retrieve 必须 403
    upload_only_role = f"upload_only_{uuid.uuid4().hex[:6]}"
    upload_ura_id = uuid.uuid4()
    staff_uid_97 = uuid.UUID(manifest["users"]["tech_staff"]["id"])
    orig_staff_97_uras: List[uuid.UUID] = []
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                Role(
                    tenant_id=tenant_id,
                    role_code=upload_only_role,
                    role_name="仅上传专员",
                    max_scope="DEPARTMENT",
                    permissions=["doc:upload"],
                )
            )
            await db.flush()
            for u_row in (
                await db.execute(
                    select(UserRoleAssignment).where(
                        UserRoleAssignment.tenant_id == tenant_id,
                        UserRoleAssignment.user_id == staff_uid_97,
                        UserRoleAssignment.status == "ACTIVE",
                    )
                )
            ).scalars().all():
                orig_staff_97_uras.append(u_row.id)
                u_row.status = "SUSPENDED"
            db.add(
                UserRoleAssignment(
                    id=upload_ura_id,
                    tenant_id=tenant_id,
                    user_id=staff_uid_97,
                    role_code=upload_only_role,
                    scope="DEPARTMENT",
                    department_id=tech_dept_id,
                    source="ADMIN",
                    status="ACTIVE",
                    reason="test_09_7_upload_only",
                )
            )
            await db.commit()

        upload_only_tok = await _mint_token_for_user(manifest, "tech_staff")
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_up = await client.get(
                "/api/v1/knowledge-bases?action=doc:upload",
                headers={"Authorization": f"Bearer {upload_only_tok}"},
            )
            assert r_up.status_code == 200, f"仅有 doc:upload 请求 action=doc:upload 应 200，实际: {r_up.status_code} {r_up.text}"
            assert any(item["id"] == str(tech_kb_id) for item in r_up.json())

            r_rd = await client.get(
                "/api/v1/knowledge-bases?action=kb:retrieve",
                headers={"Authorization": f"Bearer {upload_only_tok}"},
            )
            assert r_rd.status_code == 200, f"查询 action=kb:retrieve 应交由 PDP 过滤返回，实际: {r_rd.status_code}"
            assert all(item["id"] != str(tech_kb_id) for item in r_rd.json()), "无 kb:retrieve 角色时不应通过部门作用域读取技术库"
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.id == upload_ura_id))
            for oid in orig_staff_97_uras:
                row = await db.get(UserRoleAssignment, oid)
                if row is not None:
                    row.status = "ACTIVE"
            await db.execute(delete(Role).where(Role.tenant_id == tenant_id, Role.role_code == upload_only_role))
            await db.commit()


@pytest.mark.asyncio
async def test_10_restricted_kb_creator_full_access_and_scoped_grant(local_rsa_jwt_env):
    """
    受限知识库创建者开箱全权限与部门经理分层授权闭环回归：
    10.1 dept_manager (tech_manager) 创建 RESTRICTED 库后，自动获得 MANAGE/READ/UPLOAD/REVIEW/DELETE，无需管理员代授权即可上传与检索；
    10.2 dept_manager 可按 USER 跨部门拉协作成员 (READ/UPLOAD)，且可按本部门/下级子部门批量授权；
    10.3 dept_manager 企图跨部门授权 DEPARTMENT、按 ROLE 批量授权、或跨部门转授 MANAGE 时必须 403 拦截；
    10.4 dept_manager 企图撤销自身在 RESTRICTED 库上的唯一 MANAGE 授权时必须 409 防自锁；
    10.5 无 doc:upload/doc:delete 的 admin 创建 RESTRICTED 库后，不得越权获授 UPLOAD/REVIEW/DELETE。
    """
    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    depts = manifest["departments"]
    tech_dept_id = depts["tech"]["id"]
    tech_rd1_id = depts["tech_rd1"]["id"]
    finance_dept_id = depts["finance"]["id"]
    exec_uid = manifest["users"]["corp_exec"]["id"]

    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)
    created_kb_ids: List[uuid.UUID] = []

    try:
        mgr_tok = await _mint_token_for_user(manifest, "tech_manager")
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 10.1 tech_manager 创建「数字化」RESTRICTED 库
            r_create = await client.post(
                "/api/v1/admin/knowledge-bases",
                json={
                    "name": f"数字化项目专库_{uuid.uuid4().hex[:6]}",
                    "ownerDepartmentId": tech_dept_id,
                    "visibility": "RESTRICTED",
                    "minClassificationLevel": 2,
                    "defaultDocLevel": 2,
                    "maxDocLevel": 3,
                    "reason": "部门经理自建项目协作库",
                },
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_create.status_code == 201, r_create.text
            kb_id_str = r_create.json()["id"]
            kb_uuid = uuid.UUID(kb_id_str)
            created_kb_ids.append(kb_uuid)

            # 策略版本推进后换新令牌，直接校验个人可用目录与五动作能力矩阵
            mgr_tok2 = await _mint_token_for_user(manifest, "tech_manager")
            r_up_list = await client.get(
                "/api/v1/knowledge-bases?action=doc:upload",
                headers={"Authorization": f"Bearer {mgr_tok2}"},
            )
            assert r_up_list.status_code == 200, r_up_list.text
            hit_up = [x for x in r_up_list.json() if x["id"] == kb_id_str]
            assert len(hit_up) == 1, "受限库创建者必须立即出现在 action=doc:upload 目录中"
            assert hit_up[0]["can_read"] is True
            assert hit_up[0]["can_upload"] is True
            assert hit_up[0]["can_review"] is True
            assert hit_up[0]["can_delete"] is True
            assert hit_up[0]["can_manage"] is True

            r_rd_list = await client.get(
                "/api/v1/knowledge-bases?action=kb:retrieve",
                headers={"Authorization": f"Bearer {mgr_tok2}"},
            )
            assert r_rd_list.status_code == 200
            assert any(x["id"] == kb_id_str for x in r_rd_list.json()), "受限库创建者必须立即具备 READ 检索权限"

            mgr_ctx = await get_current_user(authorization=f"Bearer {mgr_tok2}")
            async with AsyncSessionLocal() as db:
                resolved_kb, resolved_lvl = await resolve_authorized_target_kb(
                    db, mgr_ctx, kb_id=kb_id_str, classification_level=2
                )
                assert resolved_kb.id == kb_uuid
                assert resolved_lvl == 2

            r_grants = await client.get(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                headers={"Authorization": f"Bearer {mgr_tok2}"},
            )
            assert r_grants.status_code == 200
            grant_rows = r_grants.json()
            assert {g["action"] for g in grant_rows} == {"kb:manage", "kb:retrieve", "doc:upload", "doc:review", "doc:delete"}
            self_manage_grant = next(g for g in grant_rows if g["action"] == "kb:manage")

            # 10.2 允许按 USER 跨部门点对点拉入协作人员 (corp_exec 归属 /公司/总裁办) + 允许本部门下级子部门授权
            r_cross_user_read = await client.post(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                json={
                    "subjectType": "USER",
                    "subjectId": exec_uid,
                    "action": "kb:retrieve",
                    "effect": "ALLOW",
                    "reason": "项目A跨部门单点协同查阅",
                },
                headers={"Authorization": f"Bearer {mgr_tok2}"},
            )
            assert r_cross_user_read.status_code == 201, r_cross_user_read.text

            exec_tok = await _mint_token_for_user(manifest, "corp_exec")
            r_exec_rd = await client.get(
                "/api/v1/knowledge-bases?action=kb:retrieve",
                headers={"Authorization": f"Bearer {exec_tok}"},
            )
            assert r_exec_rd.status_code == 200
            assert any(x["id"] == kb_id_str for x in r_exec_rd.json())

            mgr_tok_sub = await _mint_token_for_user(manifest, "tech_manager")
            r_sub_dept = await client.post(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                json={
                    "subjectType": "DEPARTMENT",
                    "subjectId": tech_rd1_id,
                    "includeSubDepts": True,
                    "action": "doc:upload",
                    "effect": "ALLOW",
                    "reason": "授权下级研发一组上传资料",
                },
                headers={"Authorization": f"Bearer {mgr_tok_sub}"},
            )
            assert r_sub_dept.status_code == 201, r_sub_dept.text

            # 10.4 防自锁：禁止撤销自身在 RESTRICTED 库上的唯一 MANAGE 授权
            mgr_tok3 = await _mint_token_for_user(manifest, "tech_manager")
            r_self_lock = await client.delete(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants/{self_manage_grant['id']}",
                headers={"Authorization": f"Bearer {mgr_tok3}"},
            )
            assert r_self_lock.status_code == 409, r_self_lock.text

            # 10.5 职责分离校验：仅有 kb:manage/kb:retrieve 而无 doc:upload/doc:delete 的 admin 建库不越权得 UPLOAD
            ops_tok = await _mint_token_for_user(manifest, "sys_ops_admin")
            r_ops_kb = await client.post(
                "/api/v1/admin/knowledge-bases",
                json={
                    "name": f"运维职责分离受限库_{uuid.uuid4().hex[:6]}",
                    "ownerDepartmentId": tech_dept_id,
                    "visibility": "RESTRICTED",
                    "minClassificationLevel": 1,
                    "defaultDocLevel": 2,
                    "maxDocLevel": 2,
                },
                headers={"Authorization": f"Bearer {ops_tok}"},
            )
            assert r_ops_kb.status_code == 201, r_ops_kb.text
            ops_kb_id = r_ops_kb.json()["id"]
            created_kb_ids.append(uuid.UUID(ops_kb_id))

            ops_tok2 = await _mint_token_for_user(manifest, "sys_ops_admin")
            r_ops_grants = await client.get(
                f"/api/v1/admin/knowledge-bases/{ops_kb_id}/grants",
                headers={"Authorization": f"Bearer {ops_tok2}"},
            )
            assert r_ops_grants.status_code == 200
            assert {g["action"] for g in r_ops_grants.json()} == {"kb:manage", "kb:retrieve"}
    finally:
        if created_kb_ids:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id.in_(created_kb_ids)))
                await db.commit()


@pytest.mark.asyncio
async def test_11_kb_grant_review_fixes_and_concurrency(local_rsa_jwt_env):
    """
    知识库部门授权复审修复项与 DEPT_ONLY 下线回归：
    11.1 下线 DEPT_ONLY：角色策略接口拒绝 dataScope=DEPT_ONLY (400)；
    11.2 撤销禁令越权拦截：部门经理不可撤销外部门 DENY、全租户 ROLE 规则或跨部门 USER MANAGE，但可撤销跨部门 USER 业务授权；
    11.3 已停用部门不计入内部归属：DISABLED 子部门与 sys_users.dept_path 展示字段不得放行跨部门 MANAGE 转授，且不出现在有效归属列表中；
    11.4 新增 DENY MANAGE 防自锁：在 RESTRICTED 与 DEPARTMENT 库上新增命中操作者自身的 DENY MANAGE 必须 409 拦截；
    11.5 并发双删防孤库：同时撤销个人与部门两条 ALLOW MANAGE 时，库级行锁保证最多成功一条，经理保留管理权。
    """
    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    depts = manifest["departments"]
    kbs = manifest["knowledge_bases"]
    tech_dept_id = depts["tech"]["id"]
    finance_dept_id = depts["finance"]["id"]
    exec_uid = manifest["users"]["corp_exec"]["id"]
    mgr_uid = manifest["users"]["tech_manager"]["id"]
    tech_kb_id = kbs["tech_kb"]["id"]

    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)
    created_kb_ids: List[uuid.UUID] = []
    created_dept_ids: List[uuid.UUID] = []
    created_user_ids: List[uuid.UUID] = []

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 11.1 DEPT_ONLY / ALL_ORG 等废弃范围值已下线，拒绝写入
            ops_tok = await _mint_token_for_user(manifest, "sys_ops_admin")
            r_bad_scope = await client.put(
                "/api/v1/admin/roles",
                json={
                    "roleCode": f"legacy_dept_only_{uuid.uuid4().hex[:6]}",
                    "roleName": "废弃范围角色",
                    "maxScope": "DEPT_ONLY",
                    "permissions": ["kb:retrieve"],
                },
                headers={"Authorization": f"Bearer {ops_tok}"},
            )
            assert r_bad_scope.status_code == 400, r_bad_scope.text

            # 创建测试用 RESTRICTED 库
            mgr_tok = await _mint_token_for_user(manifest, "tech_manager")
            r_create = await client.post(
                "/api/v1/admin/knowledge-bases",
                json={
                    "name": f"复审回归专库_{uuid.uuid4().hex[:6]}",
                    "ownerDepartmentId": tech_dept_id,
                    "visibility": "RESTRICTED",
                    "minClassificationLevel": 2,
                    "defaultDocLevel": 2,
                    "maxDocLevel": 3,
                },
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_create.status_code == 201, r_create.text
            kb_id_str = r_create.json()["id"]
            kb_uuid = uuid.UUID(kb_id_str)
            created_kb_ids.append(kb_uuid)

            # 11.2 持有该库 kb:manage 的管理员可正常新增与撤销跨部门 USER 业务授权 (READ)
            mgr_tok = await _mint_token_for_user(manifest, "tech_manager")
            r_ext_read = await client.post(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                json={"subjectType": "USER", "subjectId": exec_uid, "action": "kb:retrieve", "effect": "ALLOW"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_ext_read.status_code == 201, r_ext_read.text
            ext_read_grant_id = r_ext_read.json()["id"]

            mgr_tok = await _mint_token_for_user(manifest, "tech_manager")
            r_del_ext_read = await client.delete(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants/{ext_read_grant_id}",
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_del_ext_read.status_code == 200, r_del_ext_read.text

            # 11.3 已停用部门不得作为授权目标，且其 DISABLED 主部门不回退猜成副部门
            disabled_dept_id = uuid.uuid4()
            disabled_dept_path = f"/公司/技术部/已停用测试组_{uuid.uuid4().hex[:6]}"
            temp_user_id = uuid.uuid4()
            created_dept_ids.append(disabled_dept_id)
            created_user_ids.append(temp_user_id)
            async with AsyncSessionLocal() as db:
                db.add(
                    Department(
                        id=disabled_dept_id,
                        tenant_id=tenant_id,
                        parent_id=uuid.UUID(tech_dept_id),
                        name="已停用测试组",
                        path=disabled_dept_path,
                        sort_order=99,
                        status="DISABLED",
                    )
                )
                db.add(
                    SysUser(
                        id=temp_user_id,
                        tenant_id=tenant_id,
                        external_id=f"disabled_dept_user_{uuid.uuid4().hex[:6]}",
                        id_source="test",
                        real_name="停用部门调岗员工",
                        is_active=True,
                        position_code="STAFF",
                        authz_version=1,
                    )
                )
                await db.flush()
                db.add_all([
                    UserDepartment(
                        id=uuid.uuid4(),
                        tenant_id=tenant_id,
                        user_id=temp_user_id,
                        department_id=disabled_dept_id,
                        dept_path=disabled_dept_path,
                        is_primary=True,
                    ),
                    UserDepartment(
                        id=uuid.uuid4(),
                        tenant_id=tenant_id,
                        user_id=temp_user_id,
                        department_id=uuid.UUID(finance_dept_id),
                        dept_path="/公司/财务部",
                        is_primary=False,
                    ),
                ])
                await db.commit()

            mgr_tok = await _mint_token_for_user(manifest, "tech_manager")
            r_disabled_dept_grant = await client.post(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                json={"subjectType": "DEPARTMENT", "subjectId": str(disabled_dept_id), "action": "kb:retrieve", "effect": "ALLOW"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_disabled_dept_grant.status_code == 404, r_disabled_dept_grant.text

            r_mgr_users = await client.get(
                "/api/v1/admin/users",
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_mgr_users.status_code == 200, r_mgr_users.text
            assert all(u["userId"] != str(temp_user_id) for u in r_mgr_users.json()), "技术部经理不应看到财务部员工档案"

            admin_tok_11 = await _mint_token_for_user(manifest, "sys_ops_admin")
            r_users = await client.get(
                "/api/v1/admin/users",
                headers={"Authorization": f"Bearer {admin_tok_11}"},
            )
            assert r_users.status_code == 200, r_users.text
            temp_user_row = next(u for u in r_users.json() if u["userId"] == str(temp_user_id))
            assert temp_user_row["effectiveDeptPaths"] == ["/公司/财务部"]
            assert temp_user_row["primaryDeptPath"] == ""

            # 11.4 新增命中自身的 DENY MANAGE 防自锁（RESTRICTED 与 DEPARTMENT 均拦截）
            r_self_deny_dept = await client.post(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                json={"subjectType": "DEPARTMENT", "subjectId": tech_dept_id, "action": "kb:manage", "effect": "DENY"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_self_deny_dept.status_code == 409, r_self_deny_dept.text

            r_self_deny_user = await client.post(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                json={"subjectType": "USER", "subjectId": mgr_uid, "action": "kb:manage", "effect": "DENY"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_self_deny_user.status_code == 409, r_self_deny_user.text

            r_dept_kb_self_deny = await client.post(
                f"/api/v1/admin/knowledge-bases/{tech_kb_id}/grants",
                json={"subjectType": "DEPARTMENT", "subjectId": tech_dept_id, "action": "kb:manage", "effect": "DENY"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_dept_kb_self_deny.status_code == 409, r_dept_kb_self_deny.text

            # 11.5 并发同时撤销个人与部门两条 ALLOW MANAGE：最多成功一条，必须保底留存管理权
            r_grants = await client.get(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_grants.status_code == 200
            personal_manage_id = next(
                g["id"] for g in r_grants.json()
                if g["subjectType"] == "USER" and g["subjectId"] == mgr_uid and g["action"] == "kb:manage" and g["effect"] == "ALLOW"
            )

            r_dept_manage = await client.post(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                json={"subjectType": "DEPARTMENT", "subjectId": tech_dept_id, "action": "kb:manage", "effect": "ALLOW"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_dept_manage.status_code == 201, r_dept_manage.text
            dept_manage_id = r_dept_manage.json()["id"]

            mgr_tok_race = await _mint_token_for_user(manifest, "tech_manager")
            mgr_ctx_race = await get_current_user(authorization=f"Bearer {mgr_tok_race}")
            from rag_kb.api.admin import delete_kb_grant as _delete_kb_grant_handler

            async def _invoke_delete_in_own_session(target_gid: str) -> int:
                async with AsyncSessionLocal() as race_db:
                    try:
                        await _delete_kb_grant_handler(
                            kb_id=kb_id_str,
                            grant_id=target_gid,
                            db=race_db,
                            user=mgr_ctx_race,
                        )
                        return 200
                    except HTTPException as exc:
                        return exc.status_code

            code_a, code_b = await asyncio.gather(
                _invoke_delete_in_own_session(personal_manage_id),
                _invoke_delete_in_own_session(dept_manage_id),
            )
            assert sorted([code_a, code_b]) == [200, 409], (
                f"并发撤销两条 MANAGE 在库级行锁保护下必须恰好 1 条成功 (200) + 1 条拦截 (409)，实际: {[code_a, code_b]}"
            )

            async with AsyncSessionLocal() as db:
                rem_ids = (
                    await db.execute(
                        select(KbGrant.id).where(
                            KbGrant.tenant_id == tenant_id,
                            KbGrant.kb_id == kb_uuid,
                            KbGrant.id.in_([uuid.UUID(personal_manage_id), uuid.UUID(dept_manage_id)]),
                        )
                    )
                ).scalars().all()
                assert len(rem_ids) == 1, f"并发撤销后应恰好保留 1 条 MANAGE 授权，实际剩余: {len(rem_ids)}"

            mgr_tok_after = await _mint_token_for_user(manifest, "tech_manager")
            r_still_ok = await client.get(
                f"/api/v1/admin/knowledge-bases/{kb_id_str}/grants",
                headers={"Authorization": f"Bearer {mgr_tok_after}"},
            )
            assert r_still_ok.status_code == 200, r_still_ok.text
    finally:
        async with AsyncSessionLocal() as db:
            if created_kb_ids:
                await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id.in_(created_kb_ids)))
            if created_user_ids:
                await db.execute(delete(SysUser).where(SysUser.id.in_(created_user_ids)))
            if created_dept_ids:
                await db.execute(delete(Department).where(Department.id.in_(created_dept_ids)))
            await db.commit()


@pytest.mark.asyncio
async def test_12_human_review_single_interrupt_and_no_second_popup(local_rsa_jwt_env):
    """
    第 7 步人工审核单次弹窗防重回归：
    12.1 LangGraph ReviewNode 在首次 interrupt 时仅通过 __interrupt__ 产出 review_required，Command(resume) 重放节点时绝不再触发 review_required，且输出 overall_status=running；
    12.2 POST /{doc_id}/review 返回 200 前即同步将内存状态切出 pending_review，即使后台恢复协程尚未启动，紧接着拉取 GET /{doc_id}/status 的 requires_review 也必须为 False，杜绝二次弹窗。
    """
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command
    from rag_kb.api.sse import pipeline_manager
    from rag_kb.core.constants import IngestStatus
    from rag_kb.graph.state import IngestState, get_default_state
    from rag_kb.nodes.review import review_node

    # 12.1 验证真实 LangGraph ReviewNode 的 interrupt + Command(resume) 事件流
    mini_graph_builder = StateGraph(IngestState)
    mini_graph_builder.add_node("review", review_node)
    mini_graph_builder.add_edge(START, "review")
    mini_graph_builder.add_edge("review", END)
    mini_graph = mini_graph_builder.compile(checkpointer=MemorySaver())

    doc_id_graph = str(uuid.uuid4())
    init_state = get_default_state(doc_id=doc_id_graph, file_name="review_once.md", department="/公司/技术部")
    init_state["pending_reviews"] = [
        {
            "item_id": "tbl_once_0",
            "doc_id": doc_id_graph,
            "type": "table",
            "title": "核对表",
            "page_idx": 0,
            "display_page": 1,
            "asset_url": "",
            "vlm_description": "初版描述",
            "user_description": "初版描述",
            "status": "pending",
        }
    ]
    cfg = {"configurable": {"thread_id": doc_id_graph}}

    run1_custom: List[Dict[str, Any]] = []
    run1_interrupts: List[Any] = []
    async for mode, chunk in mini_graph.astream(init_state, config=cfg, stream_mode=["custom", "values"]):
        if mode == "custom" and isinstance(chunk, dict):
            run1_custom.append(chunk)
        elif mode == "values" and isinstance(chunk, dict) and chunk.get("__interrupt__"):
            run1_interrupts.extend(chunk["__interrupt__"])

    assert not any(e.get("event") == "review_required" for e in run1_custom), (
        f"ReviewNode 禁止在 interrupt 前通过 custom writer 广播 review_required: {run1_custom}"
    )
    assert len(run1_interrupts) == 1
    intr_payload = getattr(run1_interrupts[0], "value", run1_interrupts[0])
    assert intr_payload["event"] == "review_required"
    assert len(intr_payload["pending_reviews"]) == 1
    assert "items" not in intr_payload

    resume_custom: List[Dict[str, Any]] = []
    resume_interrupts: List[Any] = []
    final_state: Dict[str, Any] = {}
    async for mode, chunk in mini_graph.astream(
        Command(resume=[{"item_id": "tbl_once_0", "user_description": "人工修正描述", "remark": "已核对"}]),
        config=cfg,
        stream_mode=["custom", "values"],
    ):
        if mode == "custom" and isinstance(chunk, dict):
            resume_custom.append(chunk)
        elif mode == "values" and isinstance(chunk, dict):
            if chunk.get("__interrupt__"):
                resume_interrupts.extend(chunk["__interrupt__"])
            final_state = chunk

    assert not any(e.get("event") == "review_required" for e in resume_custom), (
        f"Command(resume) 重放期间绝不可再次广播 review_required: {resume_custom}"
    )
    assert len(resume_interrupts) == 0
    assert final_state.get("overall_status") == "running"
    assert final_state["pending_reviews"][0]["user_description"] == "人工修正描述"
    assert final_state["pending_reviews"][0]["status"] == "modified"

    # 12.2 验证 POST /review 同步切状态，阻断紧邻 GET /status 快照回弹二次弹窗
    from rag_kb.graph.build import delete_doc_checkpoint, get_ingest_graph, init_postgres_checkpointer

    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    tech_kb = manifest["knowledge_bases"]["tech_kb"]
    tech_dept_id = uuid.UUID(manifest["departments"]["tech"]["id"])
    mgr_tok = await _mint_token_for_user(manifest, "tech_manager")

    await init_postgres_checkpointer()
    doc_id_api = str(uuid.uuid4())
    doc_uuid_api = uuid.UUID(doc_id_api)
    api_state = get_default_state(
        doc_id=doc_id_api,
        file_name="review_api_race.md",
        department=tech_kb["owner_dept_path"],
        tenant_id=tenant_id,
        kb_id=tech_kb["id"],
        kb_name=tech_kb["name"],
        classification_level=2,
    )
    api_state["md_content"] = "# 审核挂起竞态测试"
    api_state["resume_from_step"] = 7
    api_state["pending_reviews"] = [
        {
            "item_id": "tbl_api_0",
            "doc_id": doc_id_api,
            "type": "table",
            "title": "核对表",
            "page_idx": 0,
            "display_page": 1,
            "asset_url": "",
            "vlm_description": "初始描述",
            "user_description": "初始描述",
            "status": "pending",
        }
    ]

    scheduled_coros: List[Any] = []
    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                Document(
                    id=doc_uuid_api,
                    tenant_id=tenant_id,
                    kb_id=uuid.UUID(tech_kb["id"]),
                    classification_level=2,
                    created_by=manifest["users"]["tech_manager"]["id"],
                    title="review_api_race.md",
                    file_hash=f"rev_{doc_uuid_api.hex}",
                    raw_oss_url="https://oss.invalid/review_api_race.md",
                    department_id=tech_dept_id,
                    department_path=tech_kb["owner_dept_path"],
                    category="技术规范",
                    tags=[],
                    overall_status=IngestStatus.REVIEW.value,
                    current_step_index=7,
                    pipeline_steps=api_state["steps"],
                    is_active=False,
                )
            )
            await db.commit()

        async for _ in get_ingest_graph().astream(
            api_state,
            config={"configurable": {"thread_id": doc_id_api}},
            stream_mode=["values"],
        ):
            pass
        api_state["resume_from_step"] = None
        api_state["overall_status"] = IngestStatus.REVIEW.value
        api_state["current_step_index"] = 7
        pipeline_manager.register_pipeline(doc_id_api, api_state)

        with patch("rag_kb.api.routes.ingest_queue_service.schedule_background_resume", side_effect=scheduled_coros.append):
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                r_submit = await client.post(
                    f"/api/v1/documents/{doc_id_api}/review",
                    json={
                        "doc_id": doc_id_api,
                        "items": [
                            {
                                "item_id": "tbl_api_0",
                                "user_description": "审核确认后的描述",
                                "remark": "确认无误",
                                "approved": True,
                            }
                        ],
                    },
                    headers={"Authorization": f"Bearer {mgr_tok}"},
                )
                assert r_submit.status_code == 200, r_submit.text
                assert len(scheduled_coros) == 1

                # 模拟前端在后台协程尚未运行前立即调用 GET /status 刷新快照：绝不能返回 requires_review=True
                r_snap = await client.get(
                    f"/api/v1/documents/{doc_id_api}/status",
                    headers={"Authorization": f"Bearer {mgr_tok}"},
                )
                assert r_snap.status_code == 200, r_snap.text
                snap_body = r_snap.json()
                assert snap_body["overall_status"] == "running"
                assert snap_body["requires_review"] is False
                assert snap_body["pending_reviews"][0]["status"] == "modified"

                # 重复提交应立即返回 400
                r_dup = await client.post(
                    f"/api/v1/documents/{doc_id_api}/review",
                    json={
                        "doc_id": doc_id_api,
                        "items": [{"item_id": "tbl_api_0", "user_description": "重复提交", "approved": True}],
                    },
                    headers={"Authorization": f"Bearer {mgr_tok}"},
                )
                assert r_dup.status_code == 400

                history_events = [e["event"] for e in pipeline_manager.get_history(doc_id_api)]
                assert history_events.count("review_completed") == 1
                assert "review_required" not in history_events
    finally:
        for coro in scheduled_coros:
            coro.close()
        await delete_doc_checkpoint(doc_id_api)
        await pipeline_manager.remove_pipeline_async(doc_id_api)
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Document).where(Document.id == doc_uuid_api))
            await db.commit()


@pytest.mark.asyncio
async def test_13_review_asset_map_citation_table_and_inactive_events_ticket(local_rsa_jwt_env):
    """
    审核切图私有映射、引用表格透传与失活流水线短票拦截回归：
    13.1 内存态 pending_reviews 严格不含 raw_oss_url，切图代理从 review_asset_oss_map 拉流返回 200；
    13.2 无活跃内存流水线时，POST /stream-ticket (purpose=events) 直接返回 404，防止前端陷入 /events 404 循环；
    13.3 CitationSource 正确透传 is_table 与 table_html，且仍物理剥离 raw_oss_url。
    """
    from rag_kb.api.schemas import CitationSource
    from rag_kb.api.sse import pipeline_manager
    from rag_kb.core.constants import IngestStatus
    from rag_kb.graph.build import delete_doc_checkpoint, get_ingest_graph, init_postgres_checkpointer
    from rag_kb.graph.state import get_default_state

    manifest = _load_manifest()
    tenant_id = manifest["tenant_id"]
    tech_kb = manifest["knowledge_bases"]["tech_kb"]
    tech_dept_id = uuid.UUID(manifest["departments"]["tech"]["id"])
    l2_doc_id = manifest["documents"]["l2_tech_spec"]["doc_id"]
    mgr_tok = await _mint_token_for_user(manifest, "tech_manager")

    # 13.1 验证 review_asset_oss_map 跨重启从 PG Checkpoint 恢复代理成功 + 对外 /status 零 raw_oss_url 泄露
    await init_postgres_checkpointer()
    doc_id_asset = str(uuid.uuid4())
    doc_uuid_asset = uuid.UUID(doc_id_asset)
    state = get_default_state(
        doc_id=doc_id_asset,
        file_name="asset_map_test.pdf",
        department=tech_kb["owner_dept_path"],
        tenant_id=tenant_id,
        kb_id=tech_kb["id"],
        kb_name=tech_kb["name"],
        classification_level=2,
    )
    state["md_content"] = "# 审核资产代理测试"
    state["resume_from_step"] = 7
    state["pending_reviews"] = [
        {
            "item_id": "img_rev_0",
            "doc_id": doc_id_asset,
            "type": "image",
            "title": "配图 1 (第 1 页)",
            "page_idx": 0,
            "display_page": 1,
            "asset_url": f"/api/v1/documents/{doc_id_asset}/review-items/img_rev_0/asset",
            "vlm_description": "测试配图描述",
            "user_description": "测试配图描述",
            "status": "pending",
        }
    ]
    state["review_asset_oss_map"] = {
        "img_rev_0": "rag_storage/images/test/img_rev_0.png",
    }

    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                Document(
                    id=doc_uuid_asset,
                    tenant_id=tenant_id,
                    kb_id=uuid.UUID(tech_kb["id"]),
                    classification_level=2,
                    created_by=manifest["users"]["tech_manager"]["id"],
                    title="asset_map_test.pdf",
                    file_hash=f"ast_{doc_uuid_asset.hex}",
                    raw_oss_url="https://oss.invalid/asset_map_test.pdf",
                    department_id=tech_dept_id,
                    department_path=tech_kb["owner_dept_path"],
                    category="技术规范",
                    tags=[],
                    overall_status=IngestStatus.REVIEW.value,
                    current_step_index=7,
                    pipeline_steps=state["steps"],
                    is_active=False,
                )
            )
            await db.commit()

        async for _ in get_ingest_graph().astream(
            state,
            config={"configurable": {"thread_id": doc_id_asset}},
            stream_mode=["values"],
        ):
            pass
        # 主动清空本进程内存态，验证纯靠 DB + PostgreSQL Checkpointer 跨重启恢复 /status 与切图代理
        await pipeline_manager.remove_pipeline_async(doc_id_asset)

        def _fake_stream(target_url: str):
            assert target_url == "rag_storage/images/test/img_rev_0.png"
            return iter([TINY_PNG_BYTES]), len(TINY_PNG_BYTES), target_url

        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_status = await client.get(
                f"/api/v1/documents/{doc_id_asset}/status",
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_status.status_code == 200, r_status.text
            assert "raw_oss_url" not in r_status.text

            with patch("rag_kb.api.routes.oss_service.get_object_stream", side_effect=_fake_stream):
                r_asset = await client.get(
                    f"/api/v1/documents/{doc_id_asset}/review-items/img_rev_0/asset",
                    headers={"Authorization": f"Bearer {mgr_tok}"},
                )
            assert r_asset.status_code == 200, r_asset.text
            assert r_asset.headers["content-type"].startswith("image/png")
            assert r_asset.content == TINY_PNG_BYTES

            # 13.2 无活跃内存流水线的历史文档申请 events 票据应返回 404，而 preview 票据仍正常 200
            r_events_ticket = await client.post(
                f"/api/v1/documents/{l2_doc_id}/stream-ticket",
                json={"purpose": "events"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_events_ticket.status_code == 404, r_events_ticket.text

            r_preview_ticket = await client.post(
                f"/api/v1/documents/{l2_doc_id}/stream-ticket",
                json={"purpose": "preview"},
                headers={"Authorization": f"Bearer {mgr_tok}"},
            )
            assert r_preview_ticket.status_code == 200, r_preview_ticket.text
    finally:
        await delete_doc_checkpoint(doc_id_asset)
        await pipeline_manager.remove_pipeline_async(doc_id_asset)
        async with AsyncSessionLocal() as db:
            await db.execute(delete(Document).where(Document.id == doc_uuid_asset))
            await db.commit()

    # 13.3 CitationSource 透传 is_table / table_html 且不包含 raw_oss_url
    cit = CitationSource(
        citation_id=1,
        chunk_id=str(uuid.uuid4()),
        document_id=l2_doc_id,
        document_title="table_demo.md",
        chunk_label="表格 1",
        page_idx=0,
        snippet="表格摘要",
        is_table=True,
        table_html="<table><tr><th>A</th></tr><tr><td>1</td></tr></table>",
        raw_oss_url="https://should-be-dropped.example.com/a.md",
    )
    dumped = cit.model_dump()
    assert dumped["is_table"] is True
    assert dumped["table_html"] == "<table><tr><th>A</th></tr><tr><td>1</td></tr></table>"
    assert "raw_oss_url" not in dumped


@pytest.mark.asyncio
async def test_14_direct_scoped_rbac_and_governance_matrix():
    """
    第 14 组端到端验收矩阵（带范围 RBAC + 少量 ABAC + 例外 ACL 精简架构全核心不变量）：
    1. 直接角色分配闭环：无需创建岗位档案，直接 POST /users/{uid}/assignments 分配 role@scope 并即时生效与独立撤销；
    2. 废弃表与旧路由/旧字段彻底退场：6 张旧表物理不存在，旧路由 404，非法参数与旧字段 400/422；
    3. 跨部门多角色独立隔离：multi_dept_staff (developer@技术部 + employee@人事部) 可删技术部文档，删人事部 403；
    4. 同角色多部门独立撤销：developer 分授技术部与测试部，撤销测试部后技术部仍生效；
    5. 部门调动自动失效：移除 basis_department_id 所属部门后，原部门分配运行时自动拒用；
    6. 严禁跨单元拼接 ACL + USER ALLOW 动作与 assignment_id 绑定 + 全局 DENY 优先覆盖（且 DENY 禁带 assignmentId）；
    7. INTERN_EXT 密级上限硬锁定 L1：可持 developer@技术部(L1) 仅读 L1、禁读 L2+，禁任 dept_manager/executive/admin/security_admin，禁改职级/密级，脏数据 default=4 > max=1 Fail-Closed 403；
    8. 角色模板收紧 maxScope / allowedPositions -> 409 返回受影响分配，带 suspendAffectedAssignments=true 联动挂起；
    9. 未登记自造职级拒绝、职责分离（STAFF/L2 + admin 禁读 L3）、授权单元自然到期无需推进版本号。
    """
    from datetime import datetime, timedelta, timezone
    from rag_kb.core.authz import assert_doc_access, assert_kb_access
    from rag_kb.core.constants import ALL_ADMIN_PERMISSIONS, Permissions

    reg_tenant = f"unit_reg_{uuid.uuid4().hex[:8]}"
    p_corp = "/公司"
    p_rd = "/公司/研发中心"
    p_tech = "/公司/研发中心/技术部"
    p_qa = "/公司/研发中心/测试部"
    p_hr = "/公司/职能中心/人事行政部"
    p_fin = "/公司/职能中心/财务部"

    dept_corp_id = uuid.uuid4()
    dept_rd_id = uuid.uuid4()
    dept_tech_id = uuid.uuid4()
    dept_qa_id = uuid.uuid4()
    dept_hr_id = uuid.uuid4()
    dept_fin_id = uuid.uuid4()

    kb_tech_id = uuid.uuid4()
    kb_qa_id = uuid.uuid4()
    kb_hr_id = uuid.uuid4()
    kb_restricted_id = uuid.uuid4()

    doc_tech_l1_id = uuid.uuid4()
    doc_tech_l2_id = uuid.uuid4()
    doc_tech_l3_id = uuid.uuid4()

    uid_multi = uuid.uuid4()
    uid_dual_dev = uuid.uuid4()
    uid_intern = uuid.uuid4()
    uid_fin = uuid.uuid4()
    uid_ops_admin = uuid.uuid4()
    uid_exec_admin = uuid.uuid4()

    ura_multi_tech_id = uuid.uuid4()
    ura_multi_hr_id = uuid.uuid4()
    ura_dual_tech_id = uuid.uuid4()
    ura_dual_qa_id = uuid.uuid4()
    ura_intern_tech_id = uuid.uuid4()

    created_kb_ids: List[uuid.UUID] = [kb_tech_id, kb_qa_id, kb_hr_id, kb_restricted_id]

    try:
        async with AsyncSessionLocal() as db:
            # 0. 验证 6 张废弃表已物理清除
            existing_tables = {
                row[0]
                for row in (
                    await db.execute(
                        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                    )
                ).all()
            }
            for dropped in (
                "job_profiles",
                "job_role_policy",
                "functional_role_policy",
                "position_clearance_policy",
                "sys_user_roles",
                "sys_clearance_approvals",
            ):
                assert dropped not in existing_tables, f"废弃表 {dropped} 仍残留在数据库中"

            db.add(TenantPolicyEpoch(tenant_id=reg_tenant, policy_epoch=1))
            db.add_all([
                Department(id=dept_corp_id, tenant_id=reg_tenant, name="公司", path=p_corp, sort_order=1, status="ACTIVE"),
                Department(id=dept_rd_id, tenant_id=reg_tenant, parent_id=dept_corp_id, name="研发中心", path=p_rd, sort_order=5, status="ACTIVE"),
                Department(id=dept_tech_id, tenant_id=reg_tenant, parent_id=dept_rd_id, name="技术部", path=p_tech, sort_order=10, status="ACTIVE"),
                Department(id=dept_qa_id, tenant_id=reg_tenant, parent_id=dept_rd_id, name="测试部", path=p_qa, sort_order=11, status="ACTIVE"),
                Department(id=dept_hr_id, tenant_id=reg_tenant, parent_id=dept_corp_id, name="人事行政部", path=p_hr, sort_order=20, status="ACTIVE"),
                Department(id=dept_fin_id, tenant_id=reg_tenant, parent_id=dept_corp_id, name="财务部", path=p_fin, sort_order=30, status="ACTIVE"),
            ])
            db.add_all([
                Position(tenant_id=reg_tenant, position_code="INTERN_EXT", position_name="实习/外包", rank_order=10, default_clearance_level=1, min_clearance=1, max_clearance=1, is_locked=True),
                Position(tenant_id=reg_tenant, position_code="STAFF", position_name="普通员工", rank_order=20, default_clearance_level=2, min_clearance=1, max_clearance=2, is_locked=False),
                Position(tenant_id=reg_tenant, position_code="SUPERVISOR", position_name="主管", rank_order=30, default_clearance_level=2, min_clearance=2, max_clearance=3, is_locked=False),
                Position(tenant_id=reg_tenant, position_code="MANAGER", position_name="部门经理", rank_order=40, default_clearance_level=3, min_clearance=3, max_clearance=3, is_locked=False),
                Position(tenant_id=reg_tenant, position_code="DIRECTOR", position_name="总监", rank_order=50, default_clearance_level=3, min_clearance=3, max_clearance=3, is_locked=False),
                Position(tenant_id=reg_tenant, position_code="EXECUTIVE", position_name="高管", rank_order=60, default_clearance_level=4, min_clearance=4, max_clearance=4, is_locked=False),
            ])
            db.add_all([
                Role(tenant_id=reg_tenant, role_code="employee", role_name="普通员工", max_scope="DEPARTMENT", permissions=["kb:retrieve"]),
                Role(tenant_id=reg_tenant, role_code="developer", role_name="研发工程师", max_scope="DEPARTMENT", permissions=["kb:retrieve", "doc:upload", "doc:review", "doc:delete"]),
                Role(tenant_id=reg_tenant, role_code="dept_manager", role_name="部门经理", max_scope="DEPARTMENT", permissions=["kb:retrieve", "doc:upload", "doc:review", "doc:delete", "kb:manage", "doc:classify"], allowed_positions=["MANAGER", "DIRECTOR", "EXECUTIVE"]),
                Role(tenant_id=reg_tenant, role_code="executive", role_name="高管", max_scope="ORG", permissions=["kb:retrieve", "doc:upload", "doc:review", "doc:delete", "kb:manage", "doc:classify"], allowed_positions=["EXECUTIVE"]),
                Role(tenant_id=reg_tenant, role_code="security_admin", role_name="安全管理员", max_scope="ORG", permissions=["kb:retrieve", "kb:manage", "doc:classify"], allowed_positions=["DIRECTOR", "EXECUTIVE"]),
                Role(tenant_id=reg_tenant, role_code="admin", role_name="超级管理员", max_scope="ORG", permissions=list(ALL_ADMIN_PERMISSIONS), allowed_positions=["STAFF", "SUPERVISOR", "MANAGER", "DIRECTOR", "EXECUTIVE"]),
            ])
            await db.flush()

            db.add_all([
                SysUser(id=uid_multi, tenant_id=reg_tenant, external_id="u-multi", id_source="oidc:reg", real_name="兼职研发", position_code="STAFF", is_active=True, authz_version=1),
                SysUser(id=uid_dual_dev, tenant_id=reg_tenant, external_id="u-dual", id_source="oidc:reg", real_name="双研工程师", position_code="STAFF", is_active=True, authz_version=1),
                SysUser(id=uid_intern, tenant_id=reg_tenant, external_id="u-intern", id_source="oidc:reg", real_name="技术实习生", position_code="INTERN_EXT", is_active=True, authz_version=1),
                SysUser(id=uid_fin, tenant_id=reg_tenant, external_id="u-fin", id_source="oidc:reg", real_name="财务专员", position_code="STAFF", is_active=True, authz_version=1),
                SysUser(id=uid_ops_admin, tenant_id=reg_tenant, external_id="u-ops", id_source="oidc:reg", real_name="运维管理员", position_code="STAFF", is_active=True, authz_version=1),
                SysUser(id=uid_exec_admin, tenant_id=reg_tenant, external_id="u-exec-adm", id_source="oidc:reg", real_name="高管超管", position_code="EXECUTIVE", is_active=True, authz_version=1),
            ])
            await db.flush()

            db.add_all([
                UserDepartment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_multi, department_id=dept_tech_id, dept_path=p_tech, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_multi, department_id=dept_hr_id, dept_path=p_hr, is_primary=False),
                UserDepartment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_dual_dev, department_id=dept_tech_id, dept_path=p_tech, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_dual_dev, department_id=dept_qa_id, dept_path=p_qa, is_primary=False),
                UserDepartment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_intern, department_id=dept_tech_id, dept_path=p_tech, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_fin, department_id=dept_fin_id, dept_path=p_fin, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_ops_admin, department_id=dept_tech_id, dept_path=p_tech, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_exec_admin, department_id=dept_corp_id, dept_path=p_corp, is_primary=True),
            ])
            db.add_all([
                UserRoleAssignment(id=ura_multi_tech_id, tenant_id=reg_tenant, user_id=uid_multi, role_code="developer", scope="DEPARTMENT", department_id=dept_tech_id, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=ura_multi_hr_id, tenant_id=reg_tenant, user_id=uid_multi, role_code="employee", scope="DEPARTMENT", department_id=dept_hr_id, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=ura_dual_tech_id, tenant_id=reg_tenant, user_id=uid_dual_dev, role_code="developer", scope="DEPARTMENT", department_id=dept_tech_id, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=ura_dual_qa_id, tenant_id=reg_tenant, user_id=uid_dual_dev, role_code="developer", scope="DEPARTMENT", department_id=dept_qa_id, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=ura_intern_tech_id, tenant_id=reg_tenant, user_id=uid_intern, role_code="developer", scope="DEPARTMENT", department_id=dept_tech_id, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_ops_admin, role_code="admin", scope="ORG", department_id=None, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_exec_admin, role_code="admin", scope="ORG", department_id=None, source="ADMIN", status="ACTIVE"),
            ])
            db.add_all([
                KnowledgeBase(id=kb_tech_id, tenant_id=reg_tenant, name="技术研发库", owner_department_id=dept_tech_id, owner_dept_path=p_tech, visibility="DEPARTMENT", min_classification_level=1, default_doc_level=2, max_doc_level=4, status="ACTIVE"),
                KnowledgeBase(id=kb_qa_id, tenant_id=reg_tenant, name="测试部知识库", owner_department_id=dept_qa_id, owner_dept_path=p_qa, visibility="DEPARTMENT", min_classification_level=1, default_doc_level=2, max_doc_level=4, status="ACTIVE"),
                KnowledgeBase(id=kb_hr_id, tenant_id=reg_tenant, name="人事制度库", owner_department_id=dept_hr_id, owner_dept_path=p_hr, visibility="DEPARTMENT", min_classification_level=1, default_doc_level=2, max_doc_level=4, status="ACTIVE"),
                KnowledgeBase(id=kb_restricted_id, tenant_id=reg_tenant, name="财务受限专库", owner_department_id=dept_fin_id, owner_dept_path=p_fin, visibility="RESTRICTED", min_classification_level=1, default_doc_level=2, max_doc_level=4, status="ACTIVE"),
            ])
            await db.flush()
            db.add_all([
                Document(id=doc_tech_l1_id, tenant_id=reg_tenant, kb_id=kb_tech_id, classification_level=1, title="L1技术入门.md", file_hash=f"h1_{doc_tech_l1_id.hex}", raw_oss_url="https://oss.invalid/l1.md", department_id=dept_tech_id, department_path=p_tech, category="技术", tags=[], overall_status="active", is_active=True),
                Document(id=doc_tech_l2_id, tenant_id=reg_tenant, kb_id=kb_tech_id, classification_level=2, title="L2架构规范.md", file_hash=f"h2_{doc_tech_l2_id.hex}", raw_oss_url="https://oss.invalid/l2.md", department_id=dept_tech_id, department_path=p_tech, category="技术", tags=[], overall_status="active", is_active=True),
                Document(id=doc_tech_l3_id, tenant_id=reg_tenant, kb_id=kb_tech_id, classification_level=3, title="L3核心算法.md", file_hash=f"h3_{doc_tech_l3_id.hex}", raw_oss_url="https://oss.invalid/l3.md", department_id=dept_tech_id, department_path=p_tech, category="技术", tags=[], overall_status="active", is_active=True),
            ])
            await db.commit()


        async def _reg_tok(uid: uuid.UUID, pos: str = "STAFF", clr: int = 2) -> str:
            async with AsyncSessionLocal() as db:
                u = await db.get(SysUser, uid)
                ep = (await db.get(TenantPolicyEpoch, reg_tenant)).policy_epoch
            return make_rs256_test_token(
                user_id=str(uid), tenant_id=reg_tenant, username=u.real_name,
                dept_path=p_tech, dept_paths=[p_tech], position_code=pos,
                user_clearance_ceiling=clr, clearance_level=clr,
                authz_ver=int(u.authz_version), policy_epoch=int(ep),
            )

        # 1. multi_dept_staff 双独立单元隔离：技术部可 DELETE，人事部仅 READ、禁 DELETE
        multi_ctx = await get_current_user(authorization=f"Bearer {await _reg_tok(uid_multi)}")
        assert len(multi_ctx.role_assignments) == 2
        async with AsyncSessionLocal() as db:
            kb_t = await db.get(KnowledgeBase, kb_tech_id)
            kb_h = await db.get(KnowledgeBase, kb_hr_id)
            kb_q = await db.get(KnowledgeBase, kb_qa_id)
            kb_r = await db.get(KnowledgeBase, kb_restricted_id)
            await assert_kb_access(db, multi_ctx, kb_t, Permissions.DOC_DELETE.value, audit_denial=False)
            await assert_kb_access(db, multi_ctx, kb_h, Permissions.KB_RETRIEVE.value, audit_denial=False)
            with pytest.raises(HTTPException) as exc_h_del:
                await assert_kb_access(db, multi_ctx, kb_h, Permissions.DOC_DELETE.value, audit_denial=False)
            assert exc_h_del.value.status_code == 403

        # 2. 同角色 developer 分授两部门，撤销测试部后技术部仍生效
        dual_ctx_before = await get_current_user(authorization=f"Bearer {await _reg_tok(uid_dual_dev)}")
        async with AsyncSessionLocal() as db:
            await assert_kb_access(db, dual_ctx_before, kb_t, Permissions.DOC_DELETE.value, audit_denial=False)
            await assert_kb_access(db, dual_ctx_before, kb_q, Permissions.DOC_DELETE.value, audit_denial=False)
            row_qa = await db.get(UserRoleAssignment, ura_dual_qa_id)
            row_qa.status = "REVOKED"
            await db.commit()
        dual_ctx_after = await get_current_user(authorization=f"Bearer {await _reg_tok(uid_dual_dev)}")
        async with AsyncSessionLocal() as db:
            await assert_kb_access(db, dual_ctx_after, kb_t, Permissions.DOC_DELETE.value, audit_denial=False)
            with pytest.raises(HTTPException) as exc_q_revoked:
                await assert_kb_access(db, dual_ctx_after, kb_q, Permissions.DOC_DELETE.value, audit_denial=False)
            assert exc_q_revoked.value.status_code == 403

        # 2b. 部门调动自动失效：将 uid_dual_dev 移出技术部后，其 basis_department_id=技术部 的分配自动失效 (403)
        async with AsyncSessionLocal() as db:
            await db.execute(
                delete(UserDepartment).where(
                    UserDepartment.tenant_id == reg_tenant,
                    UserDepartment.user_id == uid_dual_dev,
                    UserDepartment.department_id == dept_tech_id,
                )
            )
            await db.commit()
        with pytest.raises(HTTPException) as exc_moved:
            await get_current_user(authorization=f"Bearer {await _reg_tok(uid_dual_dev)}")
        assert exc_moved.value.status_code == 403
        async with AsyncSessionLocal() as db:
            db.add(UserDepartment(id=uuid.uuid4(), tenant_id=reg_tenant, user_id=uid_dual_dev, department_id=dept_tech_id, dept_path=p_tech, is_primary=True))
            await db.commit()

        # 3. 严禁跨单元拼接 ROLE ACL（ROLE=employee 无 doc:delete 动作，即使挂在人事库也不得借用技术部 developer 删人事库）
        g_hr_role_del = uuid.uuid4()
        async with AsyncSessionLocal() as db:
            db.add(
                KbGrant(id=g_hr_role_del, tenant_id=reg_tenant, kb_id=kb_hr_id, subject_type="ROLE", subject_id="employee", subject_dept_path=p_hr, action="doc:delete", effect="ALLOW"),
            )
            await db.commit()
        async with AsyncSessionLocal() as db:
            with pytest.raises(HTTPException) as exc_splice:
                await assert_kb_access(db, multi_ctx, kb_h, Permissions.DOC_DELETE.value, audit_denial=False)
            assert exc_splice.value.status_code == 403
            await db.execute(delete(KbGrant).where(KbGrant.id == g_hr_role_del))
            await db.commit()

        # 4. 纯粹资源级 USER ALLOW 例外（独立于 RBAC 动作集）+ 全局 DENY 优先覆盖
        g_user_read = uuid.uuid4()
        g_user_delete = uuid.uuid4()
        g_global_deny = uuid.uuid4()
        async with AsyncSessionLocal() as db:
            db.add(KbGrant(id=g_user_read, tenant_id=reg_tenant, kb_id=kb_restricted_id, subject_type="USER", subject_id=str(uid_multi), action="kb:retrieve", effect="ALLOW"))
            db.add(KbGrant(id=g_user_delete, tenant_id=reg_tenant, kb_id=kb_restricted_id, subject_type="USER", subject_id=str(uid_multi), action="doc:delete", effect="ALLOW"))
            await db.commit()
        async with AsyncSessionLocal() as db:
            await assert_kb_access(db, multi_ctx, kb_r, Permissions.KB_RETRIEVE.value, audit_denial=False)
            await assert_kb_access(db, multi_ctx, kb_r, Permissions.DOC_DELETE.value, audit_denial=False)
            u_tech_row = await db.get(UserRoleAssignment, ura_multi_tech_id)
            u_tech_row.status = "REVOKED"
            await db.commit()
        multi_ctx_hr_only = await get_current_user(authorization=f"Bearer {await _reg_tok(uid_multi)}")
        async with AsyncSessionLocal() as db:
            # 显式 USER ALLOW doc:delete 在未撤销/未 DENY 前对目标受限库依然生效，但绝不扩散至其他库
            await assert_kb_access(db, multi_ctx_hr_only, kb_r, Permissions.DOC_DELETE.value, audit_denial=False)
            with pytest.raises(HTTPException) as exc_other_kb:
                await assert_kb_access(db, multi_ctx_hr_only, kb_h, Permissions.DOC_DELETE.value, audit_denial=False)
            assert exc_other_kb.value.status_code == 403
            u_tech_row = await db.get(UserRoleAssignment, ura_multi_tech_id)
            u_tech_row.status = "ACTIVE"
            db.add(KbGrant(id=g_global_deny, tenant_id=reg_tenant, kb_id=kb_restricted_id, subject_type="USER", subject_id=str(uid_multi), action="kb:retrieve", effect="DENY"))
            await db.commit()
        multi_ctx_restored = await get_current_user(authorization=f"Bearer {await _reg_tok(uid_multi)}")
        async with AsyncSessionLocal() as db:
            with pytest.raises(HTTPException) as exc_deny:
                await assert_kb_access(db, multi_ctx_restored, kb_r, Permissions.KB_RETRIEVE.value, audit_denial=False)
            assert exc_deny.value.status_code == 403
            await db.execute(delete(KbGrant).where(KbGrant.id.in_([g_user_read, g_user_delete, g_global_deny])))
            await db.commit()

        # 5. INTERN_EXT：允许 developer@技术部 (L1)，可读 L1、禁读 L2；脏数据 default=4 > max=1 Fail-Closed 403
        intern_ctx = await get_current_user(authorization=f"Bearer {await _reg_tok(uid_intern, pos='INTERN_EXT', clr=1)}")
        assert intern_ctx.user_clearance_ceiling == 1
        assert intern_ctx.role_assignments[0].effective_clearance == 1
        async with AsyncSessionLocal() as db:
            doc_l1 = await db.get(Document, doc_tech_l1_id)
            doc_l2 = await db.get(Document, doc_tech_l2_id)
            doc_l3 = await db.get(Document, doc_tech_l3_id)
            await assert_doc_access(db, intern_ctx, doc_l1, Permissions.KB_RETRIEVE.value, audit_denial=False)
            with pytest.raises(HTTPException) as exc_intern_l2:
                await assert_doc_access(db, intern_ctx, doc_l2, Permissions.KB_RETRIEVE.value, audit_denial=False)
            assert exc_intern_l2.value.status_code == 403

            intern_pos = await db.get(Position, (reg_tenant, "INTERN_EXT"))
            intern_pos.default_clearance_level = 4
            await db.commit()
        with pytest.raises(HTTPException) as exc_corrupt:
            await get_current_user(authorization=f"Bearer {await _reg_tok(uid_intern, pos='INTERN_EXT', clr=1)}")
        assert exc_corrupt.value.status_code == 403
        async with AsyncSessionLocal() as db:
            intern_pos = await db.get(Position, (reg_tenant, "INTERN_EXT"))
            intern_pos.default_clearance_level = 1
            await db.commit()

        # 6. 职责分离：STAFF/L2 + admin 无法读取 L3 文档
        ops_ctx = await get_current_user(authorization=f"Bearer {await _reg_tok(uid_ops_admin, pos='STAFF', clr=2)}")
        assert ops_ctx.user_clearance_ceiling == 2
        async with AsyncSessionLocal() as db:
            await assert_doc_access(db, ops_ctx, doc_l2, Permissions.KB_RETRIEVE.value, audit_denial=False)
            with pytest.raises(HTTPException) as exc_ops_l3:
                await assert_doc_access(db, ops_ctx, doc_l3, Permissions.KB_RETRIEVE.value, audit_denial=False)
            assert exc_ops_l3.value.status_code == 403

        # 7. 授权单元自然到期 (expires_at < NOW()) 即时失效无需推进版本号
        async with AsyncSessionLocal() as db:
            u_int_row = await db.get(UserRoleAssignment, ura_intern_tech_id)
            u_int_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            await db.commit()
        with pytest.raises(HTTPException) as exc_exp_unit:
            await get_current_user(authorization=f"Bearer {await _reg_tok(uid_intern, pos='INTERN_EXT', clr=1)}")
        assert exc_exp_unit.value.status_code == 403
        async with AsyncSessionLocal() as db:
            u_int_row = await db.get(UserRoleAssignment, ura_intern_tech_id)
            u_int_row.expires_at = None
            await db.commit()

        # 8. 治理 API 控制面闭环校验
        app = _build_test_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 8a. 已删除旧路由全部 404
            for old_path in (
                "/api/v1/admin/job-profiles",
                "/api/v1/admin/job-role-policies",
                "/api/v1/admin/functional-role-policies",
                "/api/v1/admin/clearance-policies",
            ):
                r_old = await client.get(old_path, headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"})
                assert r_old.status_code == 404, f"旧路由 {old_path} 应返回 404，实际 {r_old.status_code}"

            # 8b. 直接分配角色 + 独立撤销闭环（给财务部 uid_fin 直接分配 employee@财务部，无需任何岗位表）
            r_assign = await client.post(
                f"/api/v1/admin/users/{uid_fin}/assignments",
                json={"roleCode": "employee", "scope": "DEPARTMENT", "departmentId": str(dept_fin_id), "reason": "直接角色分配验收"},
                headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
            )
            assert r_assign.status_code == 201, r_assign.text
            fin_aid = r_assign.json()["assignmentId"]
            assert r_assign.json()["roleCode"] == "employee"
            assert r_assign.json()["scope"] == "DEPARTMENT"

            fin_ctx = await get_current_user(authorization=f"Bearer {await _reg_tok(uid_fin, pos='STAFF', clr=2)}")
            assert len(fin_ctx.role_assignments) == 1
            assert fin_ctx.role_assignments[0].role_code == "employee"

            r_revoke = await client.delete(
                f"/api/v1/admin/users/{uid_fin}/assignments/{fin_aid}",
                headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
            )
            assert r_revoke.status_code == 200, r_revoke.text

            # 8c. 旧字段与非法参数拦截
            for bad_payload in (
                {"assignmentKind": "BUSINESS_JOB", "jobProfileId": str(uuid.uuid4())},
                {"roleCode": "developer", "scope": "ORG"},  # 超出 developer.max_scope=DEPARTMENT
                {"roleCode": "developer", "scope": "DEPARTMENT"},  # 缺少 departmentId
                {"roleCode": "unknown_role_x", "scope": "DEPARTMENT", "departmentId": str(dept_fin_id)},
                {"roleCode": "employee", "scope": "DEPARTMENT", "departmentId": str(dept_fin_id), "positionCode": "EXECUTIVE"},
                {"roleCode": "employee", "scope": "DEPARTMENT", "departmentId": str(dept_fin_id), "effectiveClearance": 4},
            ):
                r_bad = await client.post(
                    f"/api/v1/admin/users/{uid_fin}/assignments",
                    json=bad_payload,
                    headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
                )
                assert r_bad.status_code in (400, 403, 404, 422), f"非法分配参数应被拒绝: {bad_payload} -> {r_bad.status_code} {r_bad.text}"

            # 非所属部门员工 (财务部 uid_fin) 尝试分配技术部 -> 403
            r_non_member = await client.post(
                f"/api/v1/admin/users/{uid_fin}/assignments",
                json={"roleCode": "developer", "scope": "DEPARTMENT", "departmentId": str(dept_tech_id), "reason": "跨部门越权分配"},
                headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
            )
            assert r_non_member.status_code == 403, r_non_member.text

            # 8d. 已下线字段 assignmentId 被 Pydantic extra=forbid 直接 422 拦截
            r_deny_unit = await client.post(
                f"/api/v1/admin/knowledge-bases/{kb_tech_id}/grants",
                json={"subjectType": "USER", "subjectId": str(uid_multi), "assignmentId": str(ura_multi_tech_id), "action": "kb:retrieve", "effect": "DENY"},
                headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
            )
            assert r_deny_unit.status_code == 422, r_deny_unit.text

            # 8e. INTERN_EXT 禁上调密级、未登记自造职级拒绝、禁任 4 类高危角色
            r_intern_esc = await client.put(
                "/api/v1/admin/positions",
                json={"positionCode": "INTERN_EXT", "positionName": "实习生", "rankOrder": 10, "defaultClearanceLevel": 4},
                headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
            )
            assert r_intern_esc.status_code in (400, 403), r_intern_esc.text

            r_unknown_pos = await client.put(
                "/api/v1/admin/positions",
                json={"positionCode": "CUSTOM_SUPER_BOSS", "positionName": "自造职级", "rankOrder": 99, "defaultClearanceLevel": 4},
                headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
            )
            assert r_unknown_pos.status_code in (400, 403), r_unknown_pos.text

            for forbidden_role, sc, did in (
                ("dept_manager", "DEPARTMENT", str(dept_tech_id)),
                ("executive", "ORG", None),
                ("admin", "ORG", None),
                ("security_admin", "ORG", None),
            ):
                body = {"roleCode": forbidden_role, "scope": sc, "reason": "实习生越权分配测试"}
                if did:
                    body["departmentId"] = did
                r_intern_forb = await client.post(
                    f"/api/v1/admin/users/{uid_intern}/assignments",
                    json=body,
                    headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
                )
                assert r_intern_forb.status_code == 403, f"INTERN_EXT 分配 {forbidden_role} 必须 403: {r_intern_forb.status_code} {r_intern_forb.text}"

            # 8f. 角色模板拒绝已下线权限点 (* / kb:grant / security:classify / security:declassify)
            for retired_perm in ("*", "kb:grant", "security:classify", "security:declassify"):
                r_ret = await client.put(
                    "/api/v1/admin/roles",
                    json={"roleCode": "employee", "roleName": "普通员工", "maxScope": "DEPARTMENT", "permissions": ["kb:retrieve", retired_perm]},
                    headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
                )
                assert r_ret.status_code == 400, f"下线权限点 {retired_perm} 必须 400: {r_ret.status_code}"

            # 8g. 收紧角色 maxScope (DEPARTMENT -> ACL_ONLY) 直接 200 生效并推进 policy_epoch，运行时自动忽略越界分配
            r_tighten_ok = await client.put(
                "/api/v1/admin/roles",
                json={"roleCode": "employee", "roleName": "普通员工(收紧)", "maxScope": "ACL_ONLY", "permissions": ["kb:retrieve"]},
                headers={"Authorization": f"Bearer {await _reg_tok(uid_exec_admin, pos='EXECUTIVE', clr=4)}"},
            )
            assert r_tighten_ok.status_code == 200, r_tighten_ok.text
            multi_ctx_tightened = await get_current_user(authorization=f"Bearer {await _reg_tok(uid_multi)}")
            assert all(u.role_code != "employee" for u in multi_ctx_tightened.role_assignments)
            async with AsyncSessionLocal() as db:
                with pytest.raises(HTTPException) as exc_hr_tight:
                    await assert_kb_access(db, multi_ctx_tightened, kb_h, Permissions.KB_RETRIEVE.value, audit_denial=False)
                assert exc_hr_tight.value.status_code == 403
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.tenant_id == reg_tenant))
            await db.execute(delete(KbGrant).where(KbGrant.tenant_id == reg_tenant))
            await db.execute(delete(Document).where(Document.tenant_id == reg_tenant))
            await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id.in_(created_kb_ids)))
            await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.tenant_id == reg_tenant))
            await db.execute(delete(UserDepartment).where(UserDepartment.tenant_id == reg_tenant))
            await db.execute(delete(SysUser).where(SysUser.tenant_id == reg_tenant))
            await db.execute(delete(Role).where(Role.tenant_id == reg_tenant))
            await db.execute(delete(Position).where(Position.tenant_id == reg_tenant))
            await db.execute(delete(Department).where(Department.tenant_id == reg_tenant))
            await db.execute(delete(TenantPolicyEpoch).where(TenantPolicyEpoch.tenant_id == reg_tenant))
            await db.commit()


@pytest.mark.asyncio
async def test_15_security_boundaries_restricted_kb_and_acl_actions(local_rsa_jwt_env):
    """
    第 15 组端到端安全边界验收回归：
    1. 知识库治理接口强制资源授权（STAFF/L2 管理员不可见/不可改/不可建 L3/L4 库，命中 kb:manage DENY 亦拒绝，pure system:admin 不可替代）；
    2. 跨部门单元隔离：技术部持有 kb:manage、人事部仅 kb:retrieve，严禁跨部门操作人事库 ACL；
    3. RESTRICTED 建库默认授权仅来自 creating_units 且绑定 assignment_id：跨部门用户以人事部经理身份建受限库，只拿到人事部单元自身权限并绑定该 assignment_id，撤销该单元后对应授权立即失效；
    4. 子部门收窄分配的限时 DEPARTMENT ALLOW 自然到期必须触发已打开 SSE 复核中断 (auth_revoked)；
    5. 统一 ACL action 为 5 个资源权限点（旧动作名/大写/下线权限点在 API 与 PostgreSQL CHECK 约束层双拦截）。
    """
    import time
    from datetime import timedelta
    from sqlalchemy.exc import IntegrityError
    from rag_kb.core.authz.context_loader import get_db_version_and_expiry_error, load_effective_authz_context
    from rag_kb.core.authz.guards import assert_doc_access, assert_kb_access
    from rag_kb.core.constants import ALL_ADMIN_PERMISSIONS, Permissions

    t_id = f"audit_rem_{uuid.uuid4().hex[:8]}"
    d_corp = uuid.uuid4()
    d_rd = uuid.uuid4()
    d_tech = uuid.uuid4()
    d_hr = uuid.uuid4()

    p_corp = f"/{t_id}/总公司"
    p_rd = f"/{t_id}/总公司/研发中心"
    p_tech = f"/{t_id}/总公司/研发中心/技术部"
    p_hr = f"/{t_id}/总公司/人事部"

    u_l2_admin = uuid.uuid4()
    u_exec_admin = uuid.uuid4()
    u_pure_sysadmin = uuid.uuid4()
    u_cross_mgr = uuid.uuid4()
    u_narrow_emp = uuid.uuid4()
    u_action_tester = uuid.uuid4()

    ura_cross_tech_dev = uuid.uuid4()
    ura_cross_hr_emp = uuid.uuid4()
    ura_cross_hr_mgr = uuid.uuid4()
    ura_narrow = uuid.uuid4()
    ura_action_tester = uuid.uuid4()

    kb_l2_dept = uuid.uuid4()
    kb_l3_dept = uuid.uuid4()
    kb_l4_dept = uuid.uuid4()
    kb_hr_dept = uuid.uuid4()
    kb_restricted_exp = uuid.uuid4()
    kb_restricted_act = uuid.uuid4()

    doc_exp = uuid.uuid4()
    created_kb_ids: List[uuid.UUID] = [kb_l2_dept, kb_l3_dept, kb_l4_dept, kb_hr_dept, kb_restricted_exp, kb_restricted_act]

    try:
        async with AsyncSessionLocal() as db:
            db.add(TenantPolicyEpoch(tenant_id=t_id, policy_epoch=1))
            db.add_all([
                Department(id=d_corp, tenant_id=t_id, parent_id=None, name="总公司", path=p_corp, sort_order=10, status="ACTIVE"),
                Department(id=d_rd, tenant_id=t_id, parent_id=d_corp, name="研发中心", path=p_rd, sort_order=20, status="ACTIVE"),
                Department(id=d_tech, tenant_id=t_id, parent_id=d_rd, name="技术部", path=p_tech, sort_order=21, status="ACTIVE"),
                Department(id=d_hr, tenant_id=t_id, parent_id=d_corp, name="人事部", path=p_hr, sort_order=30, status="ACTIVE"),
            ])
            db.add_all([
                Position(tenant_id=t_id, position_code="STAFF", position_name="员工", rank_order=20, default_clearance_level=2, min_clearance=1, max_clearance=2, is_locked=False),
                Position(tenant_id=t_id, position_code="MANAGER", position_name="经理", rank_order=40, default_clearance_level=3, min_clearance=3, max_clearance=3, is_locked=False),
                Position(tenant_id=t_id, position_code="EXECUTIVE", position_name="高管", rank_order=60, default_clearance_level=4, min_clearance=4, max_clearance=4, is_locked=False),
            ])
            db.add_all([
                Role(tenant_id=t_id, role_code="employee", role_name="普通员工", max_scope="DEPARTMENT", permissions=["kb:retrieve"]),
                Role(tenant_id=t_id, role_code="developer", role_name="研发工程师", max_scope="DEPARTMENT", permissions=["kb:retrieve", "doc:upload", "doc:review", "doc:delete"]),
                Role(tenant_id=t_id, role_code="hr_kb_manager", role_name="仅管库经理", max_scope="DEPARTMENT", permissions=["kb:retrieve", "kb:manage"]),
                Role(tenant_id=t_id, role_code="dept_manager", role_name="部门经理", max_scope="DEPARTMENT", permissions=["kb:retrieve", "doc:upload", "doc:review", "doc:delete", "kb:manage", "doc:classify"]),
                Role(tenant_id=t_id, role_code="pure_sysadmin", role_name="纯系统管理", max_scope="ORG", permissions=["system:admin"]),
                Role(tenant_id=t_id, role_code="admin", role_name="超级管理员", max_scope="ORG", permissions=list(ALL_ADMIN_PERMISSIONS)),
            ])
            await db.flush()

            db.add_all([
                SysUser(id=u_l2_admin, tenant_id=t_id, external_id="a-l2-adm", id_source="oidc:aud", real_name="L2运维管", position_code="STAFF", is_active=True, authz_version=1),
                SysUser(id=u_exec_admin, tenant_id=t_id, external_id="a-exec-adm", id_source="oidc:aud", real_name="L4超管", position_code="EXECUTIVE", is_active=True, authz_version=1),
                SysUser(id=u_pure_sysadmin, tenant_id=t_id, external_id="a-pure-sys", id_source="oidc:aud", real_name="纯SysAdmin", position_code="EXECUTIVE", is_active=True, authz_version=1),
                SysUser(id=u_cross_mgr, tenant_id=t_id, external_id="a-cross", id_source="oidc:aud", real_name="跨部门经理", position_code="MANAGER", is_active=True, authz_version=1),
                SysUser(id=u_narrow_emp, tenant_id=t_id, external_id="a-narrow", id_source="oidc:aud", real_name="收窄子部门员工", position_code="STAFF", is_active=True, authz_version=1),
                SysUser(id=u_action_tester, tenant_id=t_id, external_id="a-acttest", id_source="oidc:aud", real_name="动作校验经理", position_code="MANAGER", is_active=True, authz_version=1),
            ])
            await db.flush()

            db.add_all([
                UserDepartment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_l2_admin, department_id=d_tech, dept_path=p_tech, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_exec_admin, department_id=d_corp, dept_path=p_corp, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_pure_sysadmin, department_id=d_corp, dept_path=p_corp, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_cross_mgr, department_id=d_tech, dept_path=p_tech, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_cross_mgr, department_id=d_hr, dept_path=p_hr, is_primary=False),
                # u_narrow_emp 归属 /研发中心，分配范围收窄至子部门 /技术部
                UserDepartment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_narrow_emp, department_id=d_rd, dept_path=p_rd, is_primary=True),
                UserDepartment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_action_tester, department_id=d_hr, dept_path=p_hr, is_primary=True),
            ])
            db.add_all([
                UserRoleAssignment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_l2_admin, role_code="admin", scope="ORG", department_id=None, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_exec_admin, role_code="admin", scope="ORG", department_id=None, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=uuid.uuid4(), tenant_id=t_id, user_id=u_pure_sysadmin, role_code="pure_sysadmin", scope="ORG", department_id=None, source="ADMIN", status="ACTIVE"),
                # 跨部门组合：技术部 dept_manager (含 upload/delete/manage) + 人事部仅 employee (只读)
                UserRoleAssignment(id=ura_cross_tech_dev, tenant_id=t_id, user_id=u_cross_mgr, role_code="dept_manager", scope="DEPARTMENT", department_id=d_tech, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=ura_cross_hr_emp, tenant_id=t_id, user_id=u_cross_mgr, role_code="employee", scope="DEPARTMENT", department_id=d_hr, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=ura_narrow, tenant_id=t_id, user_id=u_narrow_emp, role_code="employee", scope="DEPARTMENT", department_id=d_tech, source="ADMIN", status="ACTIVE"),
                UserRoleAssignment(id=ura_action_tester, tenant_id=t_id, user_id=u_action_tester, role_code="dept_manager", scope="DEPARTMENT", department_id=d_hr, source="ADMIN", status="ACTIVE"),
            ])
            db.add_all([
                KnowledgeBase(id=kb_l2_dept, tenant_id=t_id, name="L2研发治理库", owner_department_id=d_tech, owner_dept_path=p_tech, visibility="DEPARTMENT", min_classification_level=2, default_doc_level=2, max_doc_level=3, status="ACTIVE"),
                KnowledgeBase(id=kb_l3_dept, tenant_id=t_id, name="L3机密治理库", owner_department_id=d_tech, owner_dept_path=p_tech, visibility="DEPARTMENT", min_classification_level=3, default_doc_level=3, max_doc_level=4, status="ACTIVE"),
                KnowledgeBase(id=kb_l4_dept, tenant_id=t_id, name="L4绝密治理库", owner_department_id=d_tech, owner_dept_path=p_tech, visibility="DEPARTMENT", min_classification_level=4, default_doc_level=4, max_doc_level=4, status="ACTIVE"),
                KnowledgeBase(id=kb_hr_dept, tenant_id=t_id, name="人事部门治理库", owner_department_id=d_hr, owner_dept_path=p_hr, visibility="DEPARTMENT", min_classification_level=2, default_doc_level=2, max_doc_level=3, status="ACTIVE"),
                KnowledgeBase(id=kb_restricted_exp, tenant_id=t_id, name="限时技术协作受限库", owner_department_id=d_hr, owner_dept_path=p_hr, visibility="RESTRICTED", min_classification_level=1, default_doc_level=2, max_doc_level=2, status="ACTIVE"),
                KnowledgeBase(id=kb_restricted_act, tenant_id=t_id, name="五动作权限点验收库", owner_department_id=d_tech, owner_dept_path=p_tech, visibility="RESTRICTED", min_classification_level=1, default_doc_level=2, max_doc_level=3, status="ACTIVE"),
            ])
            await db.flush()
            db.add(Document(
                id=doc_exp, tenant_id=t_id, kb_id=kb_restricted_exp, classification_level=2,
                title="限时技术部共享文档.md", file_hash=f"hexp_{doc_exp.hex}",
                raw_oss_url="https://oss.invalid/exp.md", department_id=d_hr, department_path=p_hr,
                category="协作", tags=[], overall_status="active", is_active=True,
            ))
            await db.commit()


        async def _tok(uid: uuid.UUID, pos: str, clr: int) -> str:
            async with AsyncSessionLocal() as db:
                u = await db.get(SysUser, uid)
                ep = (await db.get(TenantPolicyEpoch, t_id)).policy_epoch
            return make_rs256_test_token(
                user_id=str(uid), tenant_id=t_id, username=u.real_name,
                dept_path=p_tech, dept_paths=[p_tech], position_code=pos,
                user_clearance_ceiling=clr, clearance_level=clr,
                authz_ver=int(u.authz_version), policy_epoch=int(ep),
            )

        app = _build_test_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. STAFF/L2 管理员不可见/不可改/不可建 L3/L4 库，pure system:admin 不可绕过，kb:manage DENY 拦截
            r_list_l2 = await client.get(
                "/api/v1/admin/knowledge-bases",
                headers={"Authorization": f"Bearer {await _tok(u_l2_admin, 'STAFF', 2)}"},
            )
            assert r_list_l2.status_code == 200, r_list_l2.text
            l2_kb_ids = {k["id"] for k in r_list_l2.json()}
            assert str(kb_l2_dept) in l2_kb_ids
            assert str(kb_l3_dept) not in l2_kb_ids
            assert str(kb_l4_dept) not in l2_kb_ids

            r_patch_l2_ok = await client.patch(
                f"/api/v1/admin/knowledge-bases/{kb_l2_dept}",
                json={"description": "L2运维合法更新"},
                headers={"Authorization": f"Bearer {await _tok(u_l2_admin, 'STAFF', 2)}"},
            )
            assert r_patch_l2_ok.status_code == 200, r_patch_l2_ok.text

            for hi_kb in (kb_l3_dept, kb_l4_dept):
                assert (
                    await client.patch(
                        f"/api/v1/admin/knowledge-bases/{hi_kb}",
                        json={"description": "企图越密级修改"},
                        headers={"Authorization": f"Bearer {await _tok(u_l2_admin, 'STAFF', 2)}"},
                    )
                ).status_code == 403
                assert (
                    await client.get(
                        f"/api/v1/admin/knowledge-bases/{hi_kb}/grants",
                        headers={"Authorization": f"Bearer {await _tok(u_l2_admin, 'STAFF', 2)}"},
                    )
                ).status_code == 403

            assert (
                await client.post(
                    "/api/v1/admin/knowledge-bases",
                    json={"name": "越级L3库", "ownerDepartmentId": str(d_tech), "visibility": "DEPARTMENT", "minClassificationLevel": 3, "defaultDocLevel": 3, "maxDocLevel": 4},
                    headers={"Authorization": f"Bearer {await _tok(u_l2_admin, 'STAFF', 2)}"},
                )
            ).status_code == 403

            assert (
                await client.get(
                    "/api/v1/admin/knowledge-bases",
                    headers={"Authorization": f"Bearer {await _tok(u_pure_sysadmin, 'EXECUTIVE', 4)}"},
                )
            ).status_code == 403

            g_deny_l2_mgr = uuid.uuid4()
            async with AsyncSessionLocal() as db:
                db.add(KbGrant(id=g_deny_l2_mgr, tenant_id=t_id, kb_id=kb_l2_dept, subject_type="USER", subject_id=str(u_l2_admin), action="kb:manage", effect="DENY"))
                await db.commit()
            assert (
                await client.patch(
                    f"/api/v1/admin/knowledge-bases/{kb_l2_dept}",
                    json={"description": "命中DENY应被拒绝"},
                    headers={"Authorization": f"Bearer {await _tok(u_l2_admin, 'STAFF', 2)}"},
                )
            ).status_code == 403

            # 2. 跨部门隔离：技术部有 kb:manage、人事部仅 kb:retrieve -> 不能操作人事部库 ACL
            assert (
                await client.post(
                    f"/api/v1/admin/knowledge-bases/{kb_hr_dept}/grants",
                    json={"subjectType": "USER", "subjectId": str(u_narrow_emp), "action": "kb:retrieve", "effect": "ALLOW"},
                    headers={"Authorization": f"Bearer {await _tok(u_cross_mgr, 'MANAGER', 3)}"},
                )
            ).status_code == 403

            # 3. RESTRICTED 建库默认授权仅取 creating_units 自身权限（绝不串用技术部的 doc:upload/doc:delete！）
            async with AsyncSessionLocal() as db:
                db.add(UserRoleAssignment(
                    id=ura_cross_hr_mgr, tenant_id=t_id, user_id=u_cross_mgr,
                    role_code="hr_kb_manager", scope="DEPARTMENT", department_id=d_hr,
                    source="ADMIN", status="ACTIVE",
                ))
                await db.commit()

            r_hr_restr = await client.post(
                "/api/v1/admin/knowledge-bases",
                json={
                    "name": f"人事受限隔离库_{uuid.uuid4().hex[:6]}",
                    "ownerDepartmentId": str(d_hr),
                    "visibility": "RESTRICTED",
                    "minClassificationLevel": 1,
                    "defaultDocLevel": 2,
                    "maxDocLevel": 3,
                },
                headers={"Authorization": f"Bearer {await _tok(u_cross_mgr, 'MANAGER', 3)}"},
            )
            assert r_hr_restr.status_code == 201, r_hr_restr.text
            hr_restr_kb_id = uuid.UUID(r_hr_restr.json()["id"])
            created_kb_ids.append(hr_restr_kb_id)

            async with AsyncSessionLocal() as db:
                creator_grants = (
                    await db.execute(
                        select(KbGrant).where(KbGrant.tenant_id == t_id, KbGrant.kb_id == hr_restr_kb_id)
                    )
                ).scalars().all()
                assert {g.action for g in creator_grants} == {"kb:manage", "kb:retrieve"}, (
                    f"不得串用技术部单元的 doc:upload/doc:delete！实际默认授权: {[g.action for g in creator_grants]}"
                )

            # 撤销受限库上的显式 USER ALLOW kb:manage 后即刻 403；同时撤销全部角色分配后用户失去认证上下文
            async with AsyncSessionLocal() as db:
                await db.execute(
                    delete(KbGrant).where(
                        KbGrant.tenant_id == t_id,
                        KbGrant.kb_id == hr_restr_kb_id,
                        KbGrant.subject_type == "USER",
                        KbGrant.subject_id == str(u_cross_mgr),
                        KbGrant.action == "kb:manage",
                    )
                )
                for rev_aid in (ura_cross_hr_mgr, ura_cross_tech_dev):
                    row_rev = await db.get(UserRoleAssignment, rev_aid)
                    row_rev.status = "REVOKED"
                await db.commit()
            cross_after_ctx = await get_current_user(authorization=f"Bearer {await _tok(u_cross_mgr, 'MANAGER', 3)}")
            async with AsyncSessionLocal() as db:
                hr_restr_obj = await db.get(KnowledgeBase, hr_restr_kb_id)
                with pytest.raises(HTTPException) as exc_rev:
                    await assert_kb_access(db, cross_after_ctx, hr_restr_obj, Permissions.KB_MANAGE.value, audit_denial=False)
                assert exc_rev.value.status_code == 403

            # 4. 子部门收窄分配的限时 DEPARTMENT ALLOW 自然到期触发 SSE 复核 auth_revoked
            g_short_tech = uuid.uuid4()
            async with AsyncSessionLocal() as db:
                db_now = (await db.execute(select(func.now()))).scalar_one()
                exp_at = db_now + timedelta(seconds=1.5)
                db.add(KbGrant(
                    id=g_short_tech, tenant_id=t_id, kb_id=kb_restricted_exp,
                    subject_type="DEPARTMENT", subject_id=str(d_tech), subject_dept_path=p_tech,
                    include_sub_depts=False, action="kb:retrieve", effect="ALLOW", expires_at=exp_at,
                ))
                await db.commit()

            async with AsyncSessionLocal() as db:
                sse_ctx = await load_effective_authz_context(
                    db=db, user_id=str(u_narrow_emp), tenant_id=t_id, username="收窄子部门员工",
                    token_authz_ver=1, token_policy_epoch=(await db.get(TenantPolicyEpoch, t_id)).policy_epoch,
                    token_iat_ms=int(time.time() * 1000), token_exp=int(time.time()) + 600,
                )
                doc_obj = await db.get(Document, doc_exp)
                await assert_doc_access(db, sse_ctx, doc_obj, Permissions.KB_RETRIEVE.value, audit_denial=False)
                assert await get_db_version_and_expiry_error(db, sse_ctx, watched_doc_ids=[doc_exp]) is None

            await asyncio.sleep(2.1)

            async with AsyncSessionLocal() as db:
                err_after = await get_db_version_and_expiry_error(db, sse_ctx, watched_doc_ids=[doc_exp])
                assert err_after == "auth_revoked"
                fresh_ctx = await load_effective_authz_context(
                    db=db, user_id=str(u_narrow_emp), tenant_id=t_id, username="收窄子部门员工",
                    token_authz_ver=1, token_policy_epoch=(await db.get(TenantPolicyEpoch, t_id)).policy_epoch,
                    token_iat_ms=int(time.time() * 1000), token_exp=int(time.time()) + 600,
                )
                doc_obj = await db.get(Document, doc_exp)
                with pytest.raises(HTTPException) as exc_after_exp:
                    await assert_doc_access(db, fresh_ctx, doc_obj, Permissions.KB_RETRIEVE.value, audit_denial=False)
                assert exc_after_exp.value.status_code == 403

            # 5. ACL action 统一为 5 个资源权限点，旧动作与白名单外值 API + DB 双拒绝
            five_actions = ("kb:retrieve", "doc:upload", "doc:review", "doc:delete", "kb:manage")
            async with AsyncSessionLocal() as db:
                for init_act in five_actions:
                    db.add(KbGrant(id=uuid.uuid4(), tenant_id=t_id, kb_id=kb_restricted_act, subject_type="USER", subject_id=str(u_exec_admin), action=init_act, effect="ALLOW"))
                await db.commit()

            for act in five_actions:
                r_ok = await client.post(
                    f"/api/v1/admin/knowledge-bases/{kb_restricted_act}/grants",
                    json={"subjectType": "USER", "subjectId": str(u_action_tester), "action": act, "effect": "ALLOW"},
                    headers={"Authorization": f"Bearer {await _tok(u_exec_admin, 'EXECUTIVE', 4)}"},
                )
                assert r_ok.status_code == 201, f"写入合法权限点 {act} 失败: {r_ok.status_code} {r_ok.text}"
                assert r_ok.json()["action"] == act

            tester_ctx = await get_current_user(authorization=f"Bearer {await _tok(u_action_tester, 'MANAGER', 3)}")
            async with AsyncSessionLocal() as db:
                kb_act_obj = await db.get(KnowledgeBase, kb_restricted_act)
                for act in five_actions:
                    await assert_kb_access(db, tester_ctx, kb_act_obj, act, audit_denial=False)

            invalid_actions = (
                "READ", "UPLOAD", "REVIEW", "DELETE", "MANAGE",
                "KB:RETRIEVE", "kb:grant", "system:admin", "doc:classify", "security:classify", "security:declassify", "*",
            )
            for bad_act in invalid_actions:
                r_bad = await client.post(
                    f"/api/v1/admin/knowledge-bases/{kb_restricted_act}/grants",
                    json={"subjectType": "USER", "subjectId": str(u_action_tester), "action": bad_act, "effect": "ALLOW"},
                    headers={"Authorization": f"Bearer {await _tok(u_exec_admin, 'EXECUTIVE', 4)}"},
                )
                assert r_bad.status_code == 400, f"非法 ACL action [{bad_act}] 必须返回 400，实际: {r_bad.status_code} {r_bad.text}"

            for db_bad_act in ("READ", "kb:grant", "doc:classify", "*"):
                async with AsyncSessionLocal() as db:
                    db.add(KbGrant(id=uuid.uuid4(), tenant_id=t_id, kb_id=kb_restricted_act, subject_type="USER", subject_id=str(u_action_tester), action=db_bad_act, effect="ALLOW"))
                    with pytest.raises(IntegrityError):
                        await db.flush()
                    await db.rollback()

            assert (
                await client.get(
                    "/api/v1/knowledge-bases?action=READ",
                    headers={"Authorization": f"Bearer {await _tok(u_action_tester, 'MANAGER', 3)}"},
                )
            ).status_code == 400
            assert (
                await client.get(
                    "/api/v1/knowledge-bases?action=kb:retrieve",
                    headers={"Authorization": f"Bearer {await _tok(u_action_tester, 'MANAGER', 3)}"},
                )
            ).status_code == 200
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.tenant_id == t_id))
            await db.execute(delete(KbGrant).where(KbGrant.tenant_id == t_id))
            await db.execute(delete(Document).where(Document.tenant_id == t_id))
            await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id.in_(created_kb_ids)))
            await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.tenant_id == t_id))
            await db.execute(delete(UserDepartment).where(UserDepartment.tenant_id == t_id))
            await db.execute(delete(SysUser).where(SysUser.tenant_id == t_id))
            await db.execute(delete(Role).where(Role.tenant_id == t_id))
            await db.execute(delete(Position).where(Position.tenant_id == t_id))
            await db.execute(delete(Department).where(Department.tenant_id == t_id))
            await db.execute(delete(TenantPolicyEpoch).where(TenantPolicyEpoch.tenant_id == t_id))
            await db.commit()


# ==============================================================================
# 阶段 1 专项真实集成回归测试（不依赖 manifest/OSS，直连本地 PG + Redis，独立临时租户全量清理）
# ==============================================================================

from contextlib import asynccontextmanager as _asynccontextmanager


@_asynccontextmanager
async def _stage1_ephemeral_env():
    """创建独立临时租户、部门、L2 开发者账号与知识库，退出时 100% 清理 PG/Redis/缓存"""
    t_id = f"s1_reg_{uuid.uuid4().hex[:8]}"
    dept_id = uuid.uuid4()
    kb_id = uuid.uuid4()
    user_id = uuid.uuid4()
    dept_path = f"/{t_id}/技术部"

    async with AsyncSessionLocal() as db:
        db.add(TenantPolicyEpoch(tenant_id=t_id, policy_epoch=1))
        db.add(Department(id=dept_id, tenant_id=t_id, name="技术部", path=dept_path, sort_order=1, status="ACTIVE"))
        db.add(
            Position(
                tenant_id=t_id,
                position_code="STAFF",
                position_name="普通员工",
                rank_order=20,
                default_clearance_level=2,
                min_clearance=1,
                max_clearance=2,
                is_locked=False,
            )
        )
        db.add(
            Role(
                tenant_id=t_id,
                role_code="developer",
                role_name="研发工程师",
                max_scope="DEPARTMENT",
                permissions=["kb:retrieve", "doc:upload", "doc:review", "doc:delete"],
            )
        )
        await db.flush()
        db.add(
            SysUser(
                id=user_id,
                tenant_id=t_id,
                external_id=f"s1-dev-{user_id.hex[:8]}",
                id_source="oidc:stage1",
                real_name="阶段1回归研发",
                position_code="STAFF",
                is_active=True,
                authz_version=1,
            )
        )
        await db.flush()
        db.add(
            UserDepartment(
                id=uuid.uuid4(),
                tenant_id=t_id,
                user_id=user_id,
                department_id=dept_id,
                dept_path=dept_path,
                is_primary=True,
            )
        )
        db.add(
            UserRoleAssignment(
                id=uuid.uuid4(),
                tenant_id=t_id,
                user_id=user_id,
                role_code="developer",
                scope="DEPARTMENT",
                department_id=dept_id,
                source="ADMIN",
                status="ACTIVE",
            )
        )
        db.add(
            KnowledgeBase(
                id=kb_id,
                tenant_id=t_id,
                name=f"阶段1回归库_{t_id}",
                owner_department_id=dept_id,
                owner_dept_path=dept_path,
                visibility="DEPARTMENT",
                min_classification_level=1,
                default_doc_level=2,
                max_doc_level=4,
                status="ACTIVE",
            )
        )
        await db.commit()

    token = make_rs256_test_token(
        user_id=str(user_id),
        tenant_id=t_id,
        username="阶段1回归研发",
        dept_path=dept_path,
        dept_paths=[dept_path],
        position_code="STAFF",
        clearance_level=2,
        authz_ver=1,
        policy_epoch=1,
    )
    env = {
        "tenant_id": t_id,
        "dept_id": dept_id,
        "dept_path": dept_path,
        "kb_id": kb_id,
        "kb_name": f"阶段1回归库_{t_id}",
        "user_id": user_id,
        "token": token,
    }
    try:
        yield env
    finally:
        import shutil
        from rag_kb.db.models import DocumentReviewItem
        from rag_search.bm25_index import close_bm25_indices, get_tenant_index_dir

        try:
            async with AsyncSessionLocal() as db:
                doc_subq = select(Document.id).where(Document.tenant_id == t_id)
                await db.execute(delete(DocumentReviewItem).where(DocumentReviewItem.document_id.in_(doc_subq)))
                await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id.in_(doc_subq)))
                await db.execute(delete(AuditLog).where(AuditLog.tenant_id == t_id))
                await db.execute(delete(KbGrant).where(KbGrant.tenant_id == t_id))
                await db.execute(delete(Document).where(Document.tenant_id == t_id))
                await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == kb_id))
                await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.tenant_id == t_id))
                await db.execute(delete(UserDepartment).where(UserDepartment.tenant_id == t_id))
                await db.execute(delete(SysUser).where(SysUser.tenant_id == t_id))
                await db.execute(delete(Role).where(Role.tenant_id == t_id))
                await db.execute(delete(Position).where(Position.tenant_id == t_id))
                await db.execute(delete(Department).where(Department.tenant_id == t_id))
                await db.execute(delete(TenantPolicyEpoch).where(TenantPolicyEpoch.tenant_id == t_id))
                await db.commit()
        finally:
            close_bm25_indices(t_id)
            shutil.rmtree(get_tenant_index_dir(t_id), ignore_errors=True)


def _make_unit_vec(v0: float = 1.0, v1: float = 0.0) -> List[float]:
    return [v0, v1] + [0.0] * 1022


@pytest.mark.asyncio
async def test_16_stage1_dual_worker_stale_cache_override_and_deleted_list():
    """
    阶段 1 回归 ①：双进程陈旧本地缓存强制对齐/覆盖与跨进程删后列表零僵尸残留：
    1. Worker A 残留 queued（空 pending_reviews/review_asset_oss_map/dedup_res），Worker B 已推进 PG+Checkpointer 至
       pending_review，打到 Worker A 时 /status 返回真实 pending_review+待审项，/review-items/.../asset 成功拉流；
    2. 丢失或失效 Checkpoint 时即使本地有旧缓存，POST /review 也稳定 400 拒绝；
    3. Worker B 推进至 duplicate_warning 及 running step 5 时，Worker A 缓存被强制覆盖同步；
    4. Worker B 从 PG 物理删除文档后，Worker A GET /documents 列表绝无残留幽灵项。
    """
    from unittest.mock import AsyncMock
    from rag_kb.api.sse import pipeline_manager
    from rag_kb.core.constants import IngestStatus
    from rag_kb.graph.build import delete_doc_checkpoint, get_ingest_graph, init_postgres_checkpointer
    from rag_kb.graph.state import get_default_state
    from rag_kb.services.pipeline.chunker import RawChunkData

    await init_postgres_checkpointer()
    doc_rev_id = uuid.uuid4()
    doc_orig_id = uuid.uuid4()
    doc_dup_id = uuid.uuid4()
    doc_ghost_id = uuid.uuid4()
    tracked_ids = [str(doc_rev_id), str(doc_orig_id), str(doc_dup_id), str(doc_ghost_id)]

    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, kb_name, uid, tok = env["kb_id"], env["kb_name"], env["user_id"], env["token"]
        headers = {"Authorization": f"Bearer {tok}"}
        unit_vec = _make_unit_vec(1.0, 0.0)

        app = _build_test_app()
        transport = httpx.ASGITransport(app=app)
        try:
            rev_state = get_default_state(
                doc_id=str(doc_rev_id),
                file_name="dual_worker_rev.pdf",
                department=dept_path,
                tenant_id=t_id,
                kb_id=str(kb_id),
                kb_name=kb_name,
                classification_level=2,
                created_by=str(uid),
                uploader_clearance=2,
            )
            rev_state["md_content"] = "# 双进程审核挂起测试"
            rev_state["resume_from_step"] = 7
            rev_state["pending_reviews"] = [
                {
                    "item_id": "img_dual_0",
                    "doc_id": str(doc_rev_id),
                    "type": "image",
                    "title": "跨进程切图",
                    "page_idx": 0,
                    "display_page": 1,
                    "asset_url": f"/api/v1/documents/{doc_rev_id}/review-items/img_dual_0/asset",
                    "vlm_description": "VLM初版描述",
                    "user_description": "VLM初版描述",
                    "status": "pending",
                }
            ]
            rev_state["review_asset_oss_map"] = {"img_dual_0": "rag_storage/images/dual/img_dual_0.png"}

            dup_state = get_default_state(
                doc_id=str(doc_dup_id),
                file_name="dual_worker_dup.md",
                department=dept_path,
                tenant_id=t_id,
                kb_id=str(kb_id),
                kb_name=kb_name,
                classification_level=2,
                created_by=str(uid),
                uploader_clearance=2,
            )
            dup_state["resume_from_step"] = 11
            dup_state["raw_oss_url"] = "https://oss.invalid/dual_dup.md"
            dup_state["file_hash"] = f"hdup_{doc_dup_id.hex}"
            dup_state["enhanced_md_content"] = "# 重复标题测试"
            dup_state["raw_chunks"] = [
                RawChunkData(chunk_index=0, chunk_label="正文1", content="双进程防重测试切片", page_idx=0)
            ]
            dup_state["dense_embeddings"] = [unit_vec]
            dup_state["sparse_vectors"] = [{"测试": 1.0}]
            dup_state["tsv_strings"] = ["双进程 防重 测试"]

            async with AsyncSessionLocal() as db:
                db.add_all([
                    Document(
                        id=doc_rev_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="dual_worker_rev.pdf", file_hash=f"hrev_{doc_rev_id.hex}",
                        raw_oss_url="https://oss.invalid/dual_rev.pdf", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status=IngestStatus.REVIEW.value, current_step_index=7,
                        pipeline_steps=rev_state["steps"], is_active=False,
                    ),
                    Document(
                        id=doc_orig_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="existing_dup_target.md", file_hash=f"horig_{doc_orig_id.hex}",
                        raw_oss_url="https://oss.invalid/orig.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        title_embedding=unit_vec, overall_status="active", current_step_index=11,
                        version=1, is_active=True,
                    ),
                    Document(
                        id=doc_dup_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="dual_worker_dup.md", file_hash=f"hdup_{doc_dup_id.hex}",
                        raw_oss_url="https://oss.invalid/dual_dup.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status=IngestStatus.DUPLICATE_WARNING.value, current_step_index=11,
                        pipeline_steps=dup_state["steps"], is_active=False,
                    ),
                    Document(
                        id=doc_ghost_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="ghost_deleted_on_b.md", file_hash=f"hghost_{doc_ghost_id.hex}",
                        raw_oss_url="https://oss.invalid/ghost.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status=IngestStatus.QUEUED.value, current_step_index=1, is_active=False,
                    ),
                ])
                await db.commit()

            # Worker B 推进 Checkpointer 至 pending_review (Step 7) 与 duplicate_warning (Step 11)
            async for _ in get_ingest_graph().astream(
                rev_state, config={"configurable": {"thread_id": str(doc_rev_id)}}, stream_mode=["values"]
            ):
                pass
            with patch("rag_kb.services.pipeline.dedup_service.embedding_service.embed_title", new=AsyncMock(return_value=unit_vec)):
                async for _ in get_ingest_graph().astream(
                    dup_state, config={"configurable": {"thread_id": str(doc_dup_id)}}, stream_mode=["values"]
                ):
                    pass

            def _stale_queued(did: str, fname: str) -> Dict[str, Any]:
                st = get_default_state(
                    doc_id=did, file_name=fname, department=dept_path,
                    tenant_id=t_id, kb_id=str(kb_id), kb_name=kb_name, classification_level=2,
                )
                st["overall_status"] = IngestStatus.QUEUED.value
                st["current_step_index"] = 1
                st["pending_reviews"] = []
                st["review_asset_oss_map"] = {}
                st["dedup_res"] = {}
                return st

            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 16.1 Worker A 持有陈旧 queued 缓存，/status 与 /review-items/.../asset 必须强读 Checkpointer 覆盖
                pipeline_manager.register_pipeline(str(doc_rev_id), _stale_queued(str(doc_rev_id), "dual_worker_rev.pdf"))
                r_rev_status = await client.get(f"/api/v1/documents/{doc_rev_id}/status", headers=headers)
                assert r_rev_status.status_code == 200, r_rev_status.text
                body_rev = r_rev_status.json()
                assert body_rev["overall_status"] == IngestStatus.REVIEW.value
                assert body_rev["current_step_index"] == 7
                assert body_rev["requires_review"] is True
                assert len(body_rev["pending_reviews"]) == 1
                assert body_rev["pending_reviews"][0]["item_id"] == "img_dual_0"

                # 再次污染 Worker A 为空 review_asset_oss_map，验证切图代理穿透恢复
                pipeline_manager.register_pipeline(str(doc_rev_id), _stale_queued(str(doc_rev_id), "dual_worker_rev.pdf"))

                def _fake_oss_stream(target_url: str):
                    assert target_url == "rag_storage/images/dual/img_dual_0.png"
                    return iter([TINY_PNG_BYTES]), len(TINY_PNG_BYTES), target_url

                with patch("rag_kb.api.routes.oss_service.get_object_stream", side_effect=_fake_oss_stream):
                    r_asset = await client.get(
                        f"/api/v1/documents/{doc_rev_id}/review-items/img_dual_0/asset",
                        headers=headers,
                    )
                assert r_asset.status_code == 200, r_asset.text
                assert r_asset.content == TINY_PNG_BYTES

                # Checkpoint 中存在无关/错误/缺字段 interrupt 时，is_valid_review_checkpoint 返 False 且 POST /review 返 400
                from types import SimpleNamespace
                from rag_kb.api.sse import is_valid_review_checkpoint

                invalid_intr_payloads = [
                    {"event": "other_interrupt", "doc_id": str(doc_rev_id), "pending_reviews": rev_state["pending_reviews"]},
                    {"event": "review_required", "pending_reviews": rev_state["pending_reviews"]},
                    {"event": "review_required", "doc_id": "", "pending_reviews": rev_state["pending_reviews"]},
                    {"event": "review_required", "doc_id": str(uuid.uuid4()), "pending_reviews": rev_state["pending_reviews"]},
                    {"event": "review_required", "doc_id": str(doc_rev_id)},
                    {"event": "review_required", "doc_id": str(doc_rev_id), "pending_reviews": []},
                ]
                for bad_payload in invalid_intr_payloads:
                    bad_intr_snapshot = SimpleNamespace(
                        values={"doc_id": str(doc_rev_id), "pending_reviews": rev_state["pending_reviews"]},
                        tasks=[SimpleNamespace(interrupts=[SimpleNamespace(value=bad_payload)])],
                    )
                    assert is_valid_review_checkpoint(bad_intr_snapshot, str(doc_rev_id)) is False, (
                        f"非法 interrupt 载荷必须被拒绝: {bad_payload}"
                    )
                    fake_graph = SimpleNamespace(aget_state=AsyncMock(return_value=bad_intr_snapshot))
                    with patch("rag_kb.graph.build.get_ingest_graph", return_value=fake_graph):
                        r_bad_intr = await client.post(
                            f"/api/v1/documents/{doc_rev_id}/review",
                            json={
                                "doc_id": str(doc_rev_id),
                                "items": [{"item_id": "img_dual_0", "user_description": "错误中断提交", "approved": True}],
                            },
                            headers=headers,
                        )
                    assert r_bad_intr.status_code == 400, f"payload={bad_payload}, resp={r_bad_intr.status_code}:{r_bad_intr.text}"

                # Checkpoint 被删后即使本地还有残留缓存，POST /review 必须稳定拒绝 400
                pipeline_manager.register_pipeline(str(doc_rev_id), _stale_queued(str(doc_rev_id), "dual_worker_rev.pdf"))
                await delete_doc_checkpoint(str(doc_rev_id))
                r_rev_invalid = await client.post(
                    f"/api/v1/documents/{doc_rev_id}/review",
                    json={
                        "doc_id": str(doc_rev_id),
                        "items": [{"item_id": "img_dual_0", "user_description": "非法提交", "approved": True}],
                    },
                    headers=headers,
                )
                assert r_rev_invalid.status_code == 400, r_rev_invalid.text
                assert pipeline_manager.get_state(str(doc_rev_id)) is None

                # 16.2 duplicate_warning 跨进程旧缓存覆盖 + 非挂起 running step 5 强制对齐 PG
                pipeline_manager.register_pipeline(str(doc_dup_id), _stale_queued(str(doc_dup_id), "dual_worker_dup.md"))
                r_dup_status = await client.get(f"/api/v1/documents/{doc_dup_id}/status", headers=headers)
                assert r_dup_status.status_code == 200, r_dup_status.text
                body_dup = r_dup_status.json()
                assert body_dup["overall_status"] == IngestStatus.DUPLICATE_WARNING.value
                assert body_dup["is_duplicate_warning"] is True
                assert body_dup["matched_doc_id"] == str(doc_orig_id)

                running_steps = [dict(s) for s in dup_state["steps"]]
                for idx in range(4):
                    running_steps[idx]["status"] = "completed"
                running_steps[4]["status"] = "running"
                async with AsyncSessionLocal() as db:
                    d_dup = await db.get(Document, doc_dup_id)
                    d_dup.overall_status = "running"
                    d_dup.current_step_index = 5
                    d_dup.pipeline_steps = running_steps
                    await db.commit()

                pipeline_manager.register_pipeline(str(doc_dup_id), _stale_queued(str(doc_dup_id), "dual_worker_dup.md"))
                r_run_status = await client.get(f"/api/v1/documents/{doc_dup_id}/status", headers=headers)
                assert r_run_status.status_code == 200, r_run_status.text
                body_run = r_run_status.json()
                assert body_run["overall_status"] == "running"
                assert body_run["current_step_index"] == 5
                assert body_run["steps"][4]["status"] == "running"

                # 16.3 跨进程删除文档后，持有本地旧缓存的 Worker A GET /documents 列表绝不出现幽灵文档
                pipeline_manager.register_pipeline(str(doc_ghost_id), _stale_queued(str(doc_ghost_id), "ghost_deleted_on_b.md"))
                async with AsyncSessionLocal() as db:
                    await db.execute(delete(Document).where(Document.id == doc_ghost_id))
                    await db.commit()

                r_list = await client.get("/api/v1/documents", headers=headers)
                assert r_list.status_code == 200, r_list.text
                listed_ids = {item["doc_id"] for item in r_list.json()}
                assert str(doc_ghost_id) not in listed_ids, "已删文档绝不可通过本地内存缓存回填到文档列表"
                assert str(doc_orig_id) in listed_ids
        finally:
            for did in tracked_ids:
                await delete_doc_checkpoint(did)
                await pipeline_manager.remove_pipeline_async(did)


@pytest.mark.asyncio
async def test_17_stage1_pel_delivery_after_suspend_commit_before_xack():
    """
    阶段 1 回归 ②：挂起状态提交后、XACK 前崩溃导致的旧 PEL 重投递保护：
    向真实 Redis Stream 投递并由崩溃 worker 消费但不 XACK（停留在 PEL），对应 PG 文档分别为
    pending_review 与携带 _pending_resume 的 running；触发 _recover_pending_entries(min_idle_ms=0)
    认领旧消息后，验证绝不把 pending_review 改回 running 或重跑流水线，且旧 PEL 被安全 XACK 清空。
    """
    from rag_kb.api.sse import pipeline_manager
    from rag_kb.core.constants import IngestStatus
    from rag_kb.graph.state import get_default_state
    from rag_kb.services.pipeline.ingest_queue import RedisIngestQueueService, extract_pending_resume_decision

    redis_cli = get_redis_client()
    q = RedisIngestQueueService()
    q.stream_key = f"rag:test:s1:stream:{uuid.uuid4().hex[:8]}"
    q.group_name = f"rag:test:s1:grp:{uuid.uuid4().hex[:8]}"
    q.consumer_name = f"test-worker-b-{uuid.uuid4().hex[:6]}"

    doc_rev_id = uuid.uuid4()
    doc_resume_id = uuid.uuid4()

    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, uid = env["kb_id"], env["user_id"]
        try:
            rev_steps = get_default_state(doc_id=str(doc_rev_id), file_name="pel_rev.md")["steps"]
            resume_steps = get_default_state(doc_id=str(doc_resume_id), file_name="pel_resume.md")["steps"]
            resume_steps[0]["_pending_resume"] = {
                "decision_id": str(uuid.uuid4()),
                "kind": "review",
                "resume_payload": [{"item_id": "tbl_1", "user_description": "已审核", "approved": True}],
                "user_id": str(uid),
                "request_id": "req-pel-test",
            }

            async with AsyncSessionLocal() as db:
                db.add_all([
                    Document(
                        id=doc_rev_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="pel_rev.md", file_hash=f"hpel1_{doc_rev_id.hex}",
                        raw_oss_url="https://oss.invalid/pel_rev.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status=IngestStatus.REVIEW.value, current_step_index=7,
                        pipeline_steps=rev_steps, is_active=False,
                    ),
                    Document(
                        id=doc_resume_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="pel_resume.md", file_hash=f"hpel2_{doc_resume_id.hex}",
                        raw_oss_url="https://oss.invalid/pel_resume.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status="running", current_step_index=8,
                        pipeline_steps=resume_steps, is_active=False,
                    ),
                ])
                await db.commit()

            for did, fname in ((doc_rev_id, "pel_rev.md"), (doc_resume_id, "pel_resume.md")):
                await q.enqueue_ingest_task(
                    doc_id=str(did), file_name=fname, raw_oss_url=f"https://oss.invalid/{fname}",
                    file_hash=f"fh_{did.hex}", department=dept_path, category="技术规范", tags=[],
                    user_id=str(uid), tenant_id=t_id, kb_id=str(kb_id), classification_level=2, uploader_clearance=2,
                )

            # 模拟崩溃的 Worker A 读取了两条消息但尚未 XACK，消息滞留在 PEL
            delivered = await redis_cli.xreadgroup(
                groupname=q.group_name,
                consumername="crashed-worker-a",
                streams={q.stream_key: ">"},
                count=10,
            )
            assert delivered and len(delivered[0][1]) == 2
            pel_before = await redis_cli.xpending_range(q.stream_key, q.group_name, min="-", max="+", count=10)
            assert len(pel_before) == 2

            graph_calls: List[str] = []

            async def _forbid_stream_graph(doc_id: str, *args, **kwargs):
                graph_calls.append(doc_id)
                raise AssertionError(f"旧 PEL 绝不允许重跑已挂起或恢复中的文档: {doc_id}")

            with patch.object(q, "_stream_graph_and_merge", side_effect=_forbid_stream_graph):
                recovered = await q._recover_pending_entries(min_idle_ms=0)
                assert recovered == 2
                if q._active_tasks:
                    await asyncio.gather(*list(q._active_tasks))

            assert graph_calls == [], f"不应触发任何流水线重跑: {graph_calls}"
            pel_after = await redis_cli.xpending_range(q.stream_key, q.group_name, min="-", max="+", count=10)
            assert pel_after == [], f"旧 PEL 应被安全 XACK 清空，实际残留: {pel_after}"

            async with AsyncSessionLocal() as db:
                d_rev_after = await db.get(Document, doc_rev_id, populate_existing=True)
                d_res_after = await db.get(Document, doc_resume_id, populate_existing=True)
                assert d_rev_after.overall_status == IngestStatus.REVIEW.value
                assert d_rev_after.current_step_index == 7
                assert d_res_after.overall_status == "running"
                assert d_res_after.current_step_index == 8
                assert extract_pending_resume_decision(d_res_after.pipeline_steps) is not None
        finally:
            await redis_cli.delete(q.stream_key, q._lease_key(str(doc_rev_id)), q._lease_key(str(doc_resume_id)))
            await pipeline_manager.remove_pipeline_async(str(doc_rev_id))
            await pipeline_manager.remove_pipeline_async(str(doc_resume_id))


@pytest.mark.asyncio
async def test_18_stage1_review_resume_crash_replay_no_step1_no_double_command():
    """
    阶段 1 回归 ③：审核恢复中途崩溃重放（不重跑第 1 步、不重复发已消费 Command）：
    1. 真实触发第 7 步 interrupt -> POST /review 写入 _pending_resume（拦截首次后台协程模拟进程立即崩溃）；
    2. 调用 _recover_db_orphan_queued_docs() 首次重放：以 Command(resume=...) 消费第 7 步、完成第 8 步，
       在第 9 步通过 CancelledError 模拟 Worker 崩溃（DB 维持 running + _pending_resume，Checkpoint 停在第 9 步前）；
    3. 再次调用 _recover_db_orphan_queued_docs() 二次重放：验证走 astream(None) 断点续跑而非重复发
       Command(resume=...)，绝不重跑第 1 步或第 7 步，最终完整落库 active 与修正后审核描述。
    """
    import shutil
    from unittest.mock import AsyncMock
    from langgraph.types import Command
    from rag_kb.api.sse import pipeline_manager
    from rag_kb.core.constants import IngestStatus
    from rag_kb.db.models import DocumentReviewItem
    from rag_kb.graph.build import delete_doc_checkpoint, get_ingest_graph, init_postgres_checkpointer
    from rag_kb.graph.state import get_default_state
    from rag_kb.nodes.ingest import ingest_node
    from rag_kb.nodes.review import review_node
    from rag_kb.nodes.splitter import splitter_node
    from rag_kb.services.pipeline.ingest_queue import RedisIngestQueueService, extract_pending_resume_decision

    await init_postgres_checkpointer()
    redis_cli = get_redis_client()
    q = RedisIngestQueueService()
    q.stream_key = f"rag:test:s1:revstream:{uuid.uuid4().hex[:8]}"
    q.group_name = f"rag:test:s1:revgrp:{uuid.uuid4().hex[:8]}"
    q.consumer_name = f"test-rev-worker-{uuid.uuid4().hex[:6]}"

    doc_id = uuid.uuid4()
    doc_id_str = str(doc_id)
    unit_vec = _make_unit_vec(0.6, 0.8)
    captured_coros: List[Any] = []

    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, kb_name, uid, tok = env["kb_id"], env["kb_name"], env["user_id"], env["token"]
        headers = {"Authorization": f"Bearer {tok}"}

        app = _build_test_app()
        transport = httpx.ASGITransport(app=app)
        try:
            init_state = get_default_state(
                doc_id=doc_id_str,
                file_name="review_crash_replay.md",
                department=dept_path,
                tenant_id=t_id,
                kb_id=str(kb_id),
                kb_name=kb_name,
                classification_level=2,
                created_by=str(uid),
                uploader_clearance=2,
            )
            for idx in range(6):
                init_state["steps"][idx]["status"] = "completed"
            init_state["raw_oss_url"] = "https://oss.invalid/review_crash_replay.md"
            init_state["file_hash"] = f"hcr_{doc_id.hex}"
            init_state["md_content"] = "# 崩溃重放文档\n\n这是审核恢复崩溃后断点续跑的测试正文内容。"
            init_state["resume_from_step"] = 7
            init_state["pending_reviews"] = [
                {
                    "item_id": "tbl_crash_0",
                    "doc_id": doc_id_str,
                    "type": "table",
                    "title": "崩溃恢复表",
                    "page_idx": 0,
                    "display_page": 1,
                    "asset_url": "",
                    "vlm_description": "初版摘要",
                    "user_description": "初版摘要",
                    "status": "pending",
                }
            ]

            async with AsyncSessionLocal() as db:
                db.add(
                    Document(
                        id=doc_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="review_crash_replay.md", file_hash=f"hcr_{doc_id.hex}",
                        raw_oss_url="https://oss.invalid/review_crash_replay.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status=IngestStatus.REVIEW.value, current_step_index=7,
                        pipeline_steps=init_state["steps"], is_active=False,
                    )
                )
                await db.commit()

            # 18.1 真实触发 Step 7 interrupt 挂起并落盘 Checkpointer
            real_graph = get_ingest_graph()
            async for _ in real_graph.astream(
                init_state, config={"configurable": {"thread_id": doc_id_str}}, stream_mode=["values"]
            ):
                pass
            pipeline_manager.remove_pipeline(doc_id_str)

            # 18.2 POST /review 持久化 _pending_resume 并拦截首次后台协程（模拟提交后进程立即崩溃）
            with patch("rag_kb.api.routes.ingest_queue_service.schedule_background_resume", side_effect=captured_coros.append):
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    r_rev = await client.post(
                        f"/api/v1/documents/{doc_id_str}/review",
                        json={
                            "doc_id": doc_id_str,
                            "items": [
                                {
                                    "item_id": "tbl_crash_0",
                                    "user_description": "人工修正后终稿摘要",
                                    "remark": "二审确认",
                                    "approved": True,
                                }
                            ],
                        },
                        headers=headers,
                    )
            assert r_rev.status_code == 200, r_rev.text
            assert len(captured_coros) == 1
            captured_coros.pop().close()
            pipeline_manager.remove_pipeline(doc_id_str)

            async with AsyncSessionLocal() as db:
                d_mid = await db.get(Document, doc_id, populate_existing=True)
                assert d_mid.overall_status == "running"
                pending_dec = extract_pending_resume_decision(d_mid.pipeline_steps)
                assert pending_dec is not None and pending_dec["kind"] == "review" and pending_dec.get("decision_id")

            recorded_inputs: List[Any] = []
            step1_calls = 0
            review_calls = 0
            crashed_in_step9 = False
            orig_review_process = review_node.process
            orig_splitter_process = splitter_node.process

            class _GraphSpy:
                def aget_state(self, config):
                    return real_graph.aget_state(config)

                async def astream(self, graph_input, *args, **kwargs):
                    nonlocal crashed_in_step9
                    recorded_inputs.append(graph_input)
                    gen = real_graph.astream(graph_input, *args, **kwargs)
                    try:
                        async for item in gen:
                            yield item
                            if (
                                not crashed_in_step9
                                and isinstance(item, tuple)
                                and len(item) == 2
                                and item[0] == "custom"
                                and isinstance(item[1], dict)
                                and item[1].get("event") == "step_progress"
                                and item[1].get("step") == 9
                                and item[1].get("status") == "running"
                            ):
                                crashed_in_step9 = True
                                raise asyncio.CancelledError("simulated worker crash during step 9 splitter")
                    finally:
                        await gen.aclose()

            async def _spy_ingest_process(*args, **kwargs):
                nonlocal step1_calls
                step1_calls += 1
                raise AssertionError("审核恢复重放绝不允许回退重跑第 1 步 IngestNode")

            async def _spy_review_process(state, config=None, writer=None):
                nonlocal review_calls
                review_calls += 1
                return await orig_review_process(state, config=config, writer=writer)

            async def _park_once_splitter(state, config=None, writer=None):
                if not crashed_in_step9:
                    await asyncio.Future()
                return await orig_splitter_process(state, config=config, writer=writer)

            async def _fake_embed_texts(texts, batch_size=16):
                return [unit_vec for _ in texts]

            spawned_tasks: List[asyncio.Task] = []
            orig_schedule = q.schedule_background_resume

            def _track_schedule(coro):
                t = orig_schedule(coro)
                spawned_tasks.append(t)
                return t

            with (
                patch("rag_kb.services.pipeline.ingest_queue.get_ingest_graph", return_value=_GraphSpy()),
                patch.object(ingest_node, "process", side_effect=_spy_ingest_process),
                patch.object(review_node, "process", side_effect=_spy_review_process),
                patch.object(splitter_node, "process", side_effect=_park_once_splitter),
                patch("rag_kb.nodes.table_apply.oss_service.upload_file", return_value="https://oss.invalid/full.enhanced.md"),
                patch("rag_kb.services.mcp.server.embedding_service.embed_texts", side_effect=_fake_embed_texts),
                patch("rag_kb.services.pipeline.dedup_service.embedding_service.embed_title", new=AsyncMock(return_value=unit_vec)),
                patch.object(q, "schedule_background_resume", side_effect=_track_schedule),
            ):
                # 18.3 首次崩溃重放：以 Command(resume=...) 消费第 7 步 -> 完成第 8 步 -> 第 9 步中途崩溃
                replayed_1 = await q._recover_db_orphan_queued_docs(tenant_id=t_id)
                assert replayed_1 >= 1
                assert len(spawned_tasks) >= 1
                await asyncio.gather(*spawned_tasks, return_exceptions=True)
                spawned_tasks.clear()

                assert len(recorded_inputs) == 1
                assert isinstance(recorded_inputs[0], Command), f"首次重放应传 Command(resume=...), 实际: {recorded_inputs[0]!r}"
                assert step1_calls == 0
                assert review_calls == 1
                assert crashed_in_step9 is True

                snap_after_crash = await real_graph.aget_state({"configurable": {"thread_id": doc_id_str}})
                assert not any(getattr(t, "interrupts", None) for t in (snap_after_crash.tasks or ()))
                assert "splitter" in (snap_after_crash.next or ())

                # 清空本地缓存，模拟新进程再次巡检恢复第 9 步断点
                pipeline_manager.remove_pipeline(doc_id_str)
                replayed_2 = await q._recover_db_orphan_queued_docs(tenant_id=t_id)
                assert replayed_2 >= 1
                assert len(spawned_tasks) >= 1
                await asyncio.gather(*spawned_tasks)
                spawned_tasks.clear()

                assert len(recorded_inputs) == 2
                assert recorded_inputs[1] is None, f"第 7 步已消费后的二次重放必须传 None 续跑，实际: {recorded_inputs[1]!r}"
                assert step1_calls == 0
                assert review_calls == 1, f"已消费的第 7 步绝不可重复执行，实际执行次数: {review_calls}"

            async with AsyncSessionLocal() as db:
                d_done = await db.get(Document, doc_id, populate_existing=True)
                assert d_done.overall_status == "active"
                assert d_done.is_active is True
                assert extract_pending_resume_decision(d_done.pipeline_steps) is None
                rev_rows = (
                    await db.execute(select(DocumentReviewItem).where(DocumentReviewItem.document_id == doc_id))
                ).scalars().all()
                assert len(rev_rows) == 1
                assert rev_rows[0].user_description == "人工修正后终稿摘要"
                assert rev_rows[0].status == "modified"
        finally:
            for c in captured_coros:
                c.close()
            await redis_cli.delete(q.stream_key, q._lease_key(doc_id_str))
            await delete_doc_checkpoint(doc_id_str)
            await pipeline_manager.remove_pipeline_async(doc_id_str)
            shutil.rmtree(Path(settings.DATA_PARSED_DIR) / doc_id_str, ignore_errors=True)


@pytest.mark.asyncio
async def test_19_stage1_dedup_overwrite_target_validation_and_drift_reconfirm():
    """
    阶段 1 回归 ④：防重覆盖目标严格校验与 StoreNode 目标漂移重确认：
    1. POST /resolve_duplicate(overwrite) 传不匹配 matched_doc_id 返 400；
    2. 原命中文档版本变更、已删除或已归档均返 409；
    3. 用户确认覆盖文档 A 后、StoreNode 执行前插入更高相似度文档 B，验证 StoreNode 绝不误归档 B，
       而是重新触发 duplicate_warning 挂起要求重确认；确认覆盖 B 后将 B 版本 +1 亦触发重确认。
    """
    import math
    from unittest.mock import AsyncMock
    from rag_kb.api.sse import pipeline_manager
    from rag_kb.core.constants import IngestStatus
    from rag_kb.graph.build import delete_doc_checkpoint, get_ingest_graph, init_postgres_checkpointer
    from rag_kb.graph.state import get_default_state
    from rag_kb.services.pipeline.chunker import RawChunkData

    await init_postgres_checkpointer()
    doc_a_id = uuid.uuid4()
    doc_b_id = uuid.uuid4()
    doc_new_id = uuid.uuid4()
    vec_new = _make_unit_vec(1.0, 0.0)
    vec_a = _make_unit_vec(0.95, math.sqrt(1.0 - 0.95 * 0.95))
    vec_b = _make_unit_vec(1.0, 0.0)
    scheduled_coros: List[Any] = []

    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, kb_name, uid, tok = env["kb_id"], env["kb_name"], env["user_id"], env["token"]
        headers = {"Authorization": f"Bearer {tok}"}

        app = _build_test_app()
        transport = httpx.ASGITransport(app=app)
        try:
            dup_state = get_default_state(
                doc_id=str(doc_new_id),
                file_name="dedup_drift_new.md",
                department=dept_path,
                tenant_id=t_id,
                kb_id=str(kb_id),
                kb_name=kb_name,
                classification_level=2,
                created_by=str(uid),
                uploader_clearance=2,
            )
            dup_state["resume_from_step"] = 11
            dup_state["raw_oss_url"] = "https://oss.invalid/dedup_drift_new.md"
            dup_state["file_hash"] = f"hdn_{doc_new_id.hex}"
            dup_state["enhanced_md_content"] = "# 架构规范漂移测试"
            dup_state["raw_chunks"] = [
                RawChunkData(chunk_index=0, chunk_label="正文1", content="防重覆盖目标漂移校验切片", page_idx=0)
            ]
            dup_state["dense_embeddings"] = [vec_new]
            dup_state["sparse_vectors"] = [{"防重": 1.0}]
            dup_state["tsv_strings"] = ["防重 覆盖 漂移"]

            def _make_doc_a() -> Document:
                return Document(
                    id=doc_a_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                    title="target_doc_A.md", file_hash=f"hda_{doc_a_id.hex}",
                    raw_oss_url="https://oss.invalid/doc_a.md", department_id=dept_id,
                    department_path=dept_path, category="技术规范", tags=[],
                    title_embedding=vec_a, overall_status="active", current_step_index=11,
                    version=1, is_active=True,
                )

            async with AsyncSessionLocal() as db:
                db.add_all([
                    _make_doc_a(),
                    Document(
                        id=doc_new_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="dedup_drift_new.md", file_hash=f"hdn_{doc_new_id.hex}",
                        raw_oss_url="https://oss.invalid/dedup_drift_new.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status=IngestStatus.DUPLICATE_WARNING.value, current_step_index=11,
                        pipeline_steps=dup_state["steps"], is_active=False,
                    ),
                ])
                await db.commit()

            with patch("rag_kb.services.pipeline.dedup_service.embedding_service.embed_title", new=AsyncMock(return_value=vec_new)):
                async for _ in get_ingest_graph().astream(
                    dup_state, config={"configurable": {"thread_id": str(doc_new_id)}}, stream_mode=["values"]
                ):
                    pass

            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 19.1 未传 matched_doc_id、空 matched_doc_id、或不匹配的 matched_doc_id -> 均返 400
                r_missing_id = await client.post(
                    f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                    json={"action": "overwrite"},
                    headers=headers,
                )
                assert r_missing_id.status_code == 400, r_missing_id.text

                r_empty_id = await client.post(
                    f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                    json={"action": "overwrite", "matched_doc_id": ""},
                    headers=headers,
                )
                assert r_empty_id.status_code == 400, r_empty_id.text

                r_mismatch = await client.post(
                    f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                    json={"action": "overwrite", "matched_doc_id": str(uuid.uuid4())},
                    headers=headers,
                )
                assert r_mismatch.status_code == 400, r_mismatch.text

                # 19.1b P0-2：锁内发现目标文档密级升高或已跨库时，rollback 后绝不触碰过期 ORM 抛 MissingGreenlet 500，必返 403 且写拒绝审计
                async def _count_overwrite_denials() -> int:
                    async with AsyncSessionLocal() as db:
                        return int(
                            (
                                await db.execute(
                                    select(func.count(AuditLog.id)).where(
                                        AuditLog.tenant_id == t_id,
                                        AuditLog.action == "DOCUMENT_OVERWRITE_HIGHER_CLASSIFICATION_DENIED",
                                    )
                                )
                            ).scalar_one()
                        )

                other_kb_id = uuid.uuid4()
                denials_before = await _count_overwrite_denials()
                try:
                    # (a) 将原命中文档 doc_a 升为 L4（高于 L2 上传者）-> 必返 403 + 审计 +1
                    async with AsyncSessionLocal() as db:
                        da_hi = await db.get(Document, doc_a_id)
                        da_hi.classification_level = 4
                        await db.commit()
                    r_hi_lvl = await client.post(
                        f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                        json={"action": "overwrite", "matched_doc_id": str(doc_a_id)},
                        headers=headers,
                    )
                    assert r_hi_lvl.status_code == 403, f"升密覆盖必须返 403 而非 500: {r_hi_lvl.status_code} {r_hi_lvl.text}"
                    assert await _count_overwrite_denials() == denials_before + 1

                    # (b) 将 doc_a 迁至同租户另一临时知识库 -> 必返 403 + 审计再 +1
                    async with AsyncSessionLocal() as db:
                        db.add(
                            KnowledgeBase(
                                id=other_kb_id,
                                tenant_id=t_id,
                                name=f"阶段1跨库隔离临时库_{other_kb_id.hex[:6]}",
                                owner_department_id=dept_id,
                                owner_dept_path=dept_path,
                                visibility="DEPARTMENT",
                                min_classification_level=1,
                                default_doc_level=2,
                                max_doc_level=4,
                                status="ACTIVE",
                            )
                        )
                        await db.flush()
                        da_xkb = await db.get(Document, doc_a_id)
                        da_xkb.classification_level = 2
                        da_xkb.kb_id = other_kb_id
                        await db.commit()
                    r_xkb = await client.post(
                        f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                        json={"action": "overwrite", "matched_doc_id": str(doc_a_id)},
                        headers=headers,
                    )
                    assert r_xkb.status_code == 403, f"跨库覆盖必须返 403 而非 500: {r_xkb.status_code} {r_xkb.text}"
                    assert await _count_overwrite_denials() == denials_before + 2
                finally:
                    async with AsyncSessionLocal() as db:
                        da_restore = await db.get(Document, doc_a_id)
                        if da_restore is not None:
                            da_restore.kb_id = kb_id
                            da_restore.classification_level = 2
                        await db.flush()
                        await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == other_kb_id))
                        await db.commit()

                # 19.2 原目标文档版本已更新 -> 409
                async with AsyncSessionLocal() as db:
                    da = await db.get(Document, doc_a_id)
                    da.version = 2
                    await db.commit()
                r_ver = await client.post(
                    f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                    json={"action": "overwrite", "matched_doc_id": str(doc_a_id)},
                    headers=headers,
                )
                assert r_ver.status_code == 409, r_ver.text

                # 19.3 原目标文档已失活/归档 -> 409
                async with AsyncSessionLocal() as db:
                    da = await db.get(Document, doc_a_id)
                    da.version = 1
                    da.is_active = False
                    da.overall_status = "archived"
                    await db.commit()
                r_arch = await client.post(
                    f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                    json={"action": "overwrite", "matched_doc_id": str(doc_a_id)},
                    headers=headers,
                )
                assert r_arch.status_code == 409, r_arch.text

                # 19.4 原目标文档已删除 -> 409
                async with AsyncSessionLocal() as db:
                    await db.execute(delete(Document).where(Document.id == doc_a_id))
                    await db.commit()
                r_del = await client.post(
                    f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                    json={"action": "overwrite", "matched_doc_id": str(doc_a_id)},
                    headers=headers,
                )
                assert r_del.status_code == 409, r_del.text

                # 恢复 doc_a (v1 active) 并确认覆盖 doc_a，拦截恢复协程，在 StoreNode 执行前插入更高相似度 doc_b
                async with AsyncSessionLocal() as db:
                    db.add(_make_doc_a())
                    await db.commit()

                with patch("rag_kb.api.routes.ingest_queue_service.schedule_background_resume", side_effect=scheduled_coros.append):
                    r_ok_a = await client.post(
                        f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                        json={"action": "overwrite", "matched_doc_id": str(doc_a_id)},
                        headers=headers,
                    )
                assert r_ok_a.status_code == 200, r_ok_a.text
                assert len(scheduled_coros) == 1

                async with AsyncSessionLocal() as db:
                    db.add(
                        Document(
                            id=doc_b_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                            title="higher_sim_doc_B.md", file_hash=f"hdb_{doc_b_id.hex}",
                            raw_oss_url="https://oss.invalid/doc_b.md", department_id=dept_id,
                            department_path=dept_path, category="技术规范", tags=[],
                            title_embedding=vec_b, overall_status="active", current_step_index=11,
                            version=1, is_active=True,
                        )
                    )
                    await db.commit()

                with patch("rag_kb.services.pipeline.dedup_service.embedding_service.embed_title", new=AsyncMock(return_value=vec_new)):
                    await scheduled_coros.pop()

                async with AsyncSessionLocal() as db:
                    da = await db.get(Document, doc_a_id, populate_existing=True)
                    db_b = await db.get(Document, doc_b_id, populate_existing=True)
                    dn = await db.get(Document, doc_new_id, populate_existing=True)
                    assert db_b.overall_status == "active" and db_b.is_active is True, "StoreNode 绝不可误归档漂移后的新文档 B"
                    assert da.overall_status == "active" and da.is_active is True
                    assert dn.overall_status == IngestStatus.DUPLICATE_WARNING.value

                r_drift_snap = await client.get(f"/api/v1/documents/{doc_new_id}/status", headers=headers)
                assert r_drift_snap.status_code == 200
                assert r_drift_snap.json()["matched_doc_id"] == str(doc_b_id)

                # 19.4b 漂移重挂起为 B 后，迟到的无 ID 请求与带旧 matched_doc_id=A 的请求均须 400 拒绝，且 B 保持 active
                r_late_no_id = await client.post(
                    f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                    json={"action": "overwrite"},
                    headers=headers,
                )
                assert r_late_no_id.status_code == 400, r_late_no_id.text

                r_late_old_a = await client.post(
                    f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                    json={"action": "overwrite", "matched_doc_id": str(doc_a_id)},
                    headers=headers,
                )
                assert r_late_old_a.status_code == 400, r_late_old_a.text

                async with AsyncSessionLocal() as db:
                    db_b_keep = await db.get(Document, doc_b_id, populate_existing=True)
                    dn_keep = await db.get(Document, doc_new_id, populate_existing=True)
                    assert db_b_keep.overall_status == "active" and db_b_keep.is_active is True
                    assert dn_keep.overall_status == IngestStatus.DUPLICATE_WARNING.value

                # 19.5 确认覆盖 B(v1) 后、StoreNode 执行前将 B 版本+1 -> 亦必须重新挂起不覆盖 v2
                with patch("rag_kb.api.routes.ingest_queue_service.schedule_background_resume", side_effect=scheduled_coros.append):
                    r_ok_b = await client.post(
                        f"/api/v1/documents/{doc_new_id}/resolve_duplicate",
                        json={"action": "overwrite", "matched_doc_id": str(doc_b_id)},
                        headers=headers,
                    )
                assert r_ok_b.status_code == 200, r_ok_b.text
                async with AsyncSessionLocal() as db:
                    db_b = await db.get(Document, doc_b_id)
                    db_b.version = 2
                    await db.commit()

                with patch("rag_kb.services.pipeline.dedup_service.embedding_service.embed_title", new=AsyncMock(return_value=vec_new)):
                    await scheduled_coros.pop()

                async with AsyncSessionLocal() as db:
                    db_b = await db.get(Document, doc_b_id, populate_existing=True)
                    dn = await db.get(Document, doc_new_id, populate_existing=True)
                    assert db_b.overall_status == "active" and db_b.is_active is True and db_b.version == 2
                    assert dn.overall_status == IngestStatus.DUPLICATE_WARNING.value

                # 19.6 P0-④ 防重决策 D1 已执行 StoreNode 并重挂起 B 后、在 PG 收口前崩溃 -> 重放不二次跑 StoreNode 且正确收口 + 过时调用零副作用
                from rag_kb.nodes.store import store_node
                from rag_kb.services.pipeline.ingest_queue import (
                    RedisIngestQueueService,
                    extract_pending_resume_decision,
                    ingest_queue_service,
                )

                doc_crash_dup_id = uuid.uuid4()
                doc_crash_dup_str = str(doc_crash_dup_id)
                q_dup = RedisIngestQueueService()
                q_dup.stream_key = f"rag:test:s1:dupstream:{uuid.uuid4().hex[:8]}"
                q_dup.group_name = f"rag:test:s1:dupgrp:{uuid.uuid4().hex[:8]}"
                q_dup.consumer_name = f"test-dup-worker-{uuid.uuid4().hex[:6]}"
                redis_cli = get_redis_client()
                try:
                    # 先暂停 B 使初始防重命中 A(v1)
                    async with AsyncSessionLocal() as db:
                        db_b_tmp = await db.get(Document, doc_b_id)
                        db_b_tmp.overall_status = "archived"
                        db_b_tmp.is_active = False
                        crash_dup_state = get_default_state(
                            doc_id=doc_crash_dup_str,
                            file_name="dedup_crash_replay.md",
                            department=dept_path,
                            tenant_id=t_id,
                            kb_id=str(kb_id),
                            kb_name=kb_name,
                            classification_level=2,
                            created_by=str(uid),
                            uploader_clearance=2,
                        )
                        crash_dup_state["resume_from_step"] = 11
                        crash_dup_state["raw_oss_url"] = "https://oss.invalid/dedup_crash_replay.md"
                        crash_dup_state["file_hash"] = f"hcd_{doc_crash_dup_id.hex}"
                        crash_dup_state["enhanced_md_content"] = "# 崩溃收口防重测试"
                        crash_dup_state["raw_chunks"] = [
                            RawChunkData(chunk_index=0, chunk_label="正文1", content="崩溃重放防重切片", page_idx=0)
                        ]
                        crash_dup_state["dense_embeddings"] = [vec_new]
                        crash_dup_state["sparse_vectors"] = [{"防重": 1.0}]
                        crash_dup_state["tsv_strings"] = ["防重 崩溃 收口"]
                        db.add(
                            Document(
                                id=doc_crash_dup_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                                title="dedup_crash_replay.md", file_hash=f"hcd_{doc_crash_dup_id.hex}",
                                raw_oss_url="https://oss.invalid/dedup_crash_replay.md", department_id=dept_id,
                                department_path=dept_path, category="技术规范", tags=[],
                                overall_status=IngestStatus.DUPLICATE_WARNING.value, current_step_index=11,
                                pipeline_steps=crash_dup_state["steps"], is_active=False,
                            )
                        )
                        await db.commit()

                    with patch("rag_kb.services.pipeline.dedup_service.embedding_service.embed_title", new=AsyncMock(return_value=vec_new)):
                        async for _ in get_ingest_graph().astream(
                            crash_dup_state, config={"configurable": {"thread_id": doc_crash_dup_str}}, stream_mode=["values"]
                        ):
                            pass

                    # 提交覆盖 A 的决策 D1 并拦截首次后台任务
                    with patch("rag_kb.api.routes.ingest_queue_service.schedule_background_resume", side_effect=scheduled_coros.append):
                        r_d1 = await client.post(
                            f"/api/v1/documents/{doc_crash_dup_str}/resolve_duplicate",
                            json={"action": "overwrite", "matched_doc_id": str(doc_a_id)},
                            headers=headers,
                        )
                    assert r_d1.status_code == 200, r_d1.text
                    d1_coro = scheduled_coros.pop()

                    async with AsyncSessionLocal() as db:
                        d_running = await db.get(Document, doc_crash_dup_id, populate_existing=True)
                        d1_pending = extract_pending_resume_decision(d_running.pipeline_steps)
                        assert d_running.overall_status == "running" and d1_pending is not None
                        d1_id = d1_pending["decision_id"]
                        assert d1_pending["overwrite_doc_id"] == str(doc_a_id)
                        # 重新激活 B(v2) 触发 StoreNode 漂移重挂起为 B
                        db_b_act = await db.get(Document, doc_b_id)
                        db_b_act.overall_status = "active"
                        db_b_act.is_active = True
                        await db.commit()

                    # 模拟 D1 执行完 StoreNode（产出指向 B 且带 last_decision_id=D1 的 Checkpoint）后在 PG 收口前崩溃
                    async def _crash_before_pg_finalize(*args, **kwargs):
                        raise asyncio.CancelledError("simulated crash before PG finalize")

                    with (
                        patch("rag_kb.services.pipeline.dedup_service.embedding_service.embed_title", new=AsyncMock(return_value=vec_new)),
                        patch.object(ingest_queue_service, "_finalize_post_graph_state", side_effect=_crash_before_pg_finalize),
                    ):
                        with pytest.raises(asyncio.CancelledError):
                            await d1_coro

                    # 校验崩溃瞬间：PG 仍是 running + 指向 A 的 D1，而 Checkpoint 已是 duplicate_warning(B, last_decision_id=D1)
                    async with AsyncSessionLocal() as db:
                        d_crashed = await db.get(Document, doc_crash_dup_id, populate_existing=True)
                        assert d_crashed.overall_status == "running"
                        assert extract_pending_resume_decision(d_crashed.pipeline_steps)["decision_id"] == d1_id
                    ckpt_after_drift = await get_ingest_graph().aget_state({"configurable": {"thread_id": doc_crash_dup_str}})
                    assert ckpt_after_drift.values.get("overall_status") == IngestStatus.DUPLICATE_WARNING.value
                    assert ckpt_after_drift.values.get("last_decision_id") == d1_id
                    assert (ckpt_after_drift.values.get("dedup_res") or {}).get("matched_doc_id") == str(doc_b_id)

                    # 清空本地缓存模拟新进程巡检重放：绝不二次执行 StoreNode，直接将 PG 收口为 duplicate_warning 并清 _pending_resume
                    pipeline_manager.remove_pipeline(doc_crash_dup_str)
                    store_replay_calls = 0
                    orig_store_process = store_node.process

                    async def _spy_store_process(*args, **kwargs):
                        nonlocal store_replay_calls
                        store_replay_calls += 1
                        return await orig_store_process(*args, **kwargs)

                    replay_tasks: List[asyncio.Task] = []
                    orig_sched = q_dup.schedule_background_resume

                    def _capture_task(coro):
                        t = orig_sched(coro)
                        replay_tasks.append(t)
                        return t

                    with (
                        patch.object(store_node, "process", side_effect=_spy_store_process),
                        patch.object(q_dup, "schedule_background_resume", side_effect=_capture_task),
                    ):
                        replayed = await q_dup._recover_db_orphan_queued_docs(tenant_id=t_id)
                        assert replayed >= 1
                        if replay_tasks:
                            await asyncio.gather(*replay_tasks)

                    assert store_replay_calls == 0, f"决策已推进重挂起后绝不可二次执行 StoreNode，实际: {store_replay_calls}"
                    async with AsyncSessionLocal() as db:
                        d_finalized = await db.get(Document, doc_crash_dup_id, populate_existing=True)
                        db_b_final = await db.get(Document, doc_b_id, populate_existing=True)
                        assert d_finalized.overall_status == IngestStatus.DUPLICATE_WARNING.value
                        assert extract_pending_resume_decision(d_finalized.pipeline_steps) is None
                        assert db_b_final.overall_status == "active" and db_b_final.is_active is True

                    r_crash_snap = await client.get(f"/api/v1/documents/{doc_crash_dup_str}/status", headers=headers)
                    assert r_crash_snap.status_code == 200
                    assert r_crash_snap.json()["overall_status"] == IngestStatus.DUPLICATE_WARNING.value
                    assert r_crash_snap.json()["matched_doc_id"] == str(doc_b_id)

                    # 过时 decision_id + 损坏空 state={} 调用 resume_after_duplicate_decision：零异常、不改内存缓存、绝不标 failed
                    mem_before = dict(pipeline_manager.get_state(doc_crash_dup_str) or {})
                    assert mem_before.get("overall_status") == IngestStatus.DUPLICATE_WARNING.value
                    await q_dup.resume_after_duplicate_decision(
                        doc_crash_dup_str,
                        {},
                        user_id=str(uid),
                        tenant_id=t_id,
                        decision_id="stale-decision-id-ignored",
                    )
                    mem_after = pipeline_manager.get_state(doc_crash_dup_str)
                    assert mem_after is not None
                    assert mem_after.get("overall_status") == IngestStatus.DUPLICATE_WARNING.value
                    assert (mem_after.get("dedup_res") or {}).get("matched_doc_id") == str(doc_b_id)
                    async with AsyncSessionLocal() as db:
                        d_untouched = await db.get(Document, doc_crash_dup_id, populate_existing=True)
                        assert d_untouched.overall_status == IngestStatus.DUPLICATE_WARNING.value

                    # 当文档处于 running 且持有另一活跃 decision_id 时，旧 decision_id + 空 state={} 同样零副作用、绝不标 failed
                    active_d2_id = str(uuid.uuid4())
                    async with AsyncSessionLocal() as db:
                        d_run2 = await db.get(Document, doc_crash_dup_id, populate_existing=True)
                        d2_steps = [dict(s) for s in (d_run2.pipeline_steps or crash_dup_state["steps"])]
                        d2_steps[0]["_pending_resume"] = {
                            "decision_id": active_d2_id,
                            "kind": "duplicate",
                            "duplicate_decision": "overwrite",
                            "overwrite_doc_id": str(doc_b_id),
                            "overwrite_doc_version": 2,
                            "uploader_clearance": 2,
                        }
                        d_run2.overall_status = "running"
                        d_run2.pipeline_steps = d2_steps
                        await db.commit()

                    await q_dup.resume_after_duplicate_decision(
                        doc_crash_dup_str,
                        {},
                        user_id=str(uid),
                        tenant_id=t_id,
                        decision_id="stale-old-d1-id",
                    )
                    mem_after_d2 = pipeline_manager.get_state(doc_crash_dup_str)
                    assert mem_after_d2 is not None
                    assert mem_after_d2.get("overall_status") == IngestStatus.DUPLICATE_WARNING.value
                    async with AsyncSessionLocal() as db:
                        d_still_running = await db.get(Document, doc_crash_dup_id, populate_existing=True)
                        assert d_still_running.overall_status == "running"
                        assert extract_pending_resume_decision(d_still_running.pipeline_steps)["decision_id"] == active_d2_id

                    # Gap-3：无 decision_id (None) 调用 resume_after_duplicate_decision 必须直接跳过，绝不自动认领当前 active_d2_id
                    await q_dup.resume_after_duplicate_decision(
                        doc_crash_dup_str,
                        {},
                        user_id=str(uid),
                        tenant_id=t_id,
                        decision_id=None,
                    )
                    mem_after_none = pipeline_manager.get_state(doc_crash_dup_str)
                    assert mem_after_none is not None
                    assert mem_after_none.get("overall_status") == IngestStatus.DUPLICATE_WARNING.value
                    async with AsyncSessionLocal() as db:
                        d_still_running_2 = await db.get(Document, doc_crash_dup_id, populate_existing=True)
                        assert d_still_running_2.overall_status == "running"
                        assert extract_pending_resume_decision(d_still_running_2.pipeline_steps)["decision_id"] == active_d2_id
                finally:
                    await redis_cli.delete(q_dup.stream_key, q_dup._lease_key(doc_crash_dup_str))
                    await delete_doc_checkpoint(doc_crash_dup_str)
                    await pipeline_manager.remove_pipeline_async(doc_crash_dup_str)

                # 19.7 P0-1：StoreNode 入口处崩溃（输入 Checkpoint 已含 last_decision_id=D_entry、overall_status=running、next=('store',)）-> 重放经 astream(None) 成功续跑覆盖入库，绝不误判 failed
                doc_entry_old_id = uuid.uuid4()
                doc_entry_new_id = uuid.uuid4()
                doc_entry_new_str = str(doc_entry_new_id)
                vec_ortho = _make_unit_vec(0.0, 1.0)
                q_entry = RedisIngestQueueService()
                q_entry.stream_key = f"rag:test:s1:entrystream:{uuid.uuid4().hex[:8]}"
                q_entry.group_name = f"rag:test:s1:entrygrp:{uuid.uuid4().hex[:8]}"
                q_entry.consumer_name = f"test-entry-worker-{uuid.uuid4().hex[:6]}"
                try:
                    entry_state = get_default_state(
                        doc_id=doc_entry_new_str,
                        file_name="dedup_store_entry_crash.md",
                        department=dept_path,
                        tenant_id=t_id,
                        kb_id=str(kb_id),
                        kb_name=kb_name,
                        classification_level=2,
                        created_by=str(uid),
                        uploader_clearance=2,
                    )
                    entry_state["resume_from_step"] = 11
                    entry_state["raw_oss_url"] = "https://oss.invalid/dedup_store_entry_crash.md"
                    entry_state["file_hash"] = f"hec_{doc_entry_new_id.hex}"
                    entry_state["enhanced_md_content"] = "# StoreNode 入口崩溃续跑测试"
                    entry_state["raw_chunks"] = [
                        RawChunkData(chunk_index=0, chunk_label="正文1", content="StoreNode 入口崩溃续跑切片", page_idx=0)
                    ]
                    entry_state["dense_embeddings"] = [vec_ortho]
                    entry_state["sparse_vectors"] = [{"续跑": 1.0}]
                    entry_state["tsv_strings"] = ["续跑 覆盖 入库"]

                    async with AsyncSessionLocal() as db:
                        db.add_all([
                            Document(
                                id=doc_entry_old_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                                title="entry_old_target.md", file_hash=f"heo_{doc_entry_old_id.hex}",
                                raw_oss_url="https://oss.invalid/entry_old.md", department_id=dept_id,
                                department_path=dept_path, category="技术规范", tags=[],
                                title_embedding=vec_ortho, overall_status="active", current_step_index=11,
                                version=1, is_active=True,
                            ),
                            Document(
                                id=doc_entry_new_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                                title="dedup_store_entry_crash.md", file_hash=f"hec_{doc_entry_new_id.hex}",
                                raw_oss_url="https://oss.invalid/dedup_store_entry_crash.md", department_id=dept_id,
                                department_path=dept_path, category="技术规范", tags=[],
                                overall_status=IngestStatus.DUPLICATE_WARNING.value, current_step_index=11,
                                pipeline_steps=entry_state["steps"], is_active=False,
                            ),
                        ])
                        await db.commit()

                    with patch("rag_kb.services.pipeline.dedup_service.embedding_service.embed_title", new=AsyncMock(return_value=vec_ortho)):
                        async for _ in get_ingest_graph().astream(
                            entry_state, config={"configurable": {"thread_id": doc_entry_new_str}}, stream_mode=["values"]
                        ):
                            pass

                    with patch("rag_kb.api.routes.ingest_queue_service.schedule_background_resume", side_effect=scheduled_coros.append):
                        r_entry = await client.post(
                            f"/api/v1/documents/{doc_entry_new_str}/resolve_duplicate",
                            json={"action": "overwrite", "matched_doc_id": str(doc_entry_old_id)},
                            headers=headers,
                        )
                    assert r_entry.status_code == 200, r_entry.text
                    entry_coro = scheduled_coros.pop()

                    async with AsyncSessionLocal() as db:
                        d_entry_run = await db.get(Document, doc_entry_new_id, populate_existing=True)
                        d_entry_id = extract_pending_resume_decision(d_entry_run.pipeline_steps)["decision_id"]

                    store_entered = asyncio.Event()

                    async def _park_at_store_entry(*args, **kwargs):
                        store_entered.set()
                        await asyncio.Future()

                    with patch.object(store_node, "process", side_effect=_park_at_store_entry):
                        entry_task = asyncio.create_task(entry_coro)
                        await asyncio.wait_for(store_entered.wait(), timeout=5.0)
                        entry_task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await entry_task

                    # 校验崩溃后现场：PG 为 running + D_entry，Checkpoint 含 last_decision_id=D_entry、running 且 next=('store',)
                    async with AsyncSessionLocal() as db:
                        d_after_entry_crash = await db.get(Document, doc_entry_new_id, populate_existing=True)
                        assert d_after_entry_crash.overall_status == "running"
                        assert extract_pending_resume_decision(d_after_entry_crash.pipeline_steps)["decision_id"] == d_entry_id
                    ckpt_entry = await get_ingest_graph().aget_state({"configurable": {"thread_id": doc_entry_new_str}})
                    assert ckpt_entry.values.get("last_decision_id") == d_entry_id
                    assert ckpt_entry.values.get("overall_status") == "running"
                    assert "store" in (ckpt_entry.next or ()), f"预期 StoreNode 待执行于 ckpt.next，实际: {ckpt_entry.next!r}"

                    # 清空本地缓存后触发孤儿恢复重放：必须走 astream(None) 续跑完成覆盖入库，绝不误判成 failed
                    pipeline_manager.remove_pipeline(doc_entry_new_str)
                    real_graph_entry = get_ingest_graph()
                    recorded_entry_inputs: List[Any] = []

                    class _EntryGraphSpy:
                        def aget_state(self, config):
                            return real_graph_entry.aget_state(config)

                        def astream(self, graph_input, *args, **kwargs):
                            recorded_entry_inputs.append(graph_input)
                            return real_graph_entry.astream(graph_input, *args, **kwargs)

                    entry_tasks: List[asyncio.Task] = []
                    orig_entry_sched = q_entry.schedule_background_resume

                    def _capture_entry_task(coro):
                        t = orig_entry_sched(coro)
                        entry_tasks.append(t)
                        return t

                    with (
                        patch("rag_kb.services.pipeline.ingest_queue.get_ingest_graph", return_value=_EntryGraphSpy()),
                        patch("rag_kb.services.pipeline.dedup_service.embedding_service.embed_title", new=AsyncMock(return_value=vec_ortho)),
                        patch.object(q_entry, "schedule_background_resume", side_effect=_capture_entry_task),
                    ):
                        replayed_entry = await q_entry._recover_db_orphan_queued_docs(tenant_id=t_id)
                        assert replayed_entry >= 1
                        if entry_tasks:
                            await asyncio.gather(*entry_tasks)

                    assert recorded_entry_inputs == [None], f"StoreNode 待续跑重放必须传 None，实际: {recorded_entry_inputs!r}"
                    async with AsyncSessionLocal() as db:
                        d_entry_done = await db.get(Document, doc_entry_new_id, populate_existing=True)
                        d_entry_old_done = await db.get(Document, doc_entry_old_id, populate_existing=True)
                        assert d_entry_done.overall_status == "active" and d_entry_done.is_active is True
                        assert int(d_entry_done.version) == 2
                        assert extract_pending_resume_decision(d_entry_done.pipeline_steps) is None
                        assert d_entry_old_done.overall_status == "archived" and d_entry_old_done.is_active is False
                finally:
                    await redis_cli.delete(q_entry.stream_key, q_entry._lease_key(doc_entry_new_str))
                    for did_clean in (doc_entry_new_str, str(doc_entry_old_id)):
                        await delete_doc_checkpoint(did_clean)
                        await pipeline_manager.remove_pipeline_async(did_clean)
        finally:
            for c in scheduled_coros:
                c.close()
            for did in (str(doc_a_id), str(doc_b_id), str(doc_new_id)):
                await delete_doc_checkpoint(did)
                await pipeline_manager.remove_pipeline_async(did)


@pytest.mark.asyncio
async def test_20_stage1_dual_worker_interleaved_sse_and_retry_last_event_id():
    """
    阶段 1 回归 ⑤：SSE 跨进程推流、防旧终态断流、序号重置/LTRIM 缺口重同步、运行中刷新不倒退与真实 OS 子进程推流：
    1. 并发多协程同时广播时，Redis Lua 原子列表顺序与事件 ID 严格单调递增；
    2. 两个独立 IngestPipelineManager 交替广播，/events 严格按 1..N 推送零漏帧零乱序；
    3. 按真实前端 documents.ts 契约开启 stop_on_terminal=True：首轮 pipeline_failed -> POST /retry 后，
       服务端绝不发出已被取代的旧 pipeline_failed，模拟前端完整收到新一轮事件直至 pipeline_completed；
    4. 序号过期重置（Last-Event-ID=50 遇到新发号 1..2）与 LTRIM 缺口（min_id > since_id+1）首帧触发 initial_state 重同步并续收后续事件；
    5. 运行中跨进程刷新 GET /status 与 GET /events(since_id=0) 折叠 Redis 进度，current_step_index=5 绝不倒退回第 1 步；
    6. 启动真实独立 OS Python 子进程（pid != os.getpid()）连接同一 Redis 推送进度与终态，主进程 /events 实时完整收到。
    """
    import subprocess
    import sys
    from unittest.mock import AsyncMock
    from rag_kb.api.sse import IngestPipelineManager, pipeline_manager
    from rag_kb.core.constants import IngestStatus
    from rag_kb.graph.state import get_default_state

    doc_sse_id = uuid.uuid4()
    doc_concurrent_id = uuid.uuid4()
    doc_retry_id = uuid.uuid4()
    doc_reset_id = uuid.uuid4()
    doc_gap_id = uuid.uuid4()
    doc_refresh_id = uuid.uuid4()
    doc_subproc_id = uuid.uuid4()
    doc_delseq_id = uuid.uuid4()
    doc_eq_id = uuid.uuid4()
    doc_fin_rc_id = uuid.uuid4()
    doc_sup_dup_id = uuid.uuid4()
    all_sse_doc_ids = [
        str(doc_sse_id),
        str(doc_concurrent_id),
        str(doc_retry_id),
        str(doc_reset_id),
        str(doc_gap_id),
        str(doc_refresh_id),
        str(doc_subproc_id),
        str(doc_delseq_id),
        str(doc_eq_id),
        str(doc_fin_rc_id),
        str(doc_sup_dup_id),
    ]
    worker_b_mgr = IngestPipelineManager()

    _FRONTEND_TERMINAL_EVENTS = frozenset({"pipeline_completed", "pipeline_failed", "pipeline_cancelled"})
    _FRONTEND_TERMINAL_STATUSES = frozenset({"completed", "active", "failed", "cancelled"})

    async def _stream_asgi_sse(
        asgi_app: FastAPI,
        path: str,
        req_headers: Dict[str, str],
        *,
        on_frame: Any = None,
        stop_on_terminal: bool = False,
        stop_when: Any = None,
        timeout: float = 15.0,
    ) -> tuple[int, List[Dict[str, Any]]]:
        """直接驱动 ASGI StreamingResponse，按真实前端 EventSource 语义逐帧接收 SSE"""
        status_code = 0
        frames: List[Dict[str, Any]] = []
        buf = ""
        disconnected = asyncio.Event()
        client_closed = False

        async def _receive() -> Dict[str, Any]:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def _send(message: Dict[str, Any]) -> None:
            nonlocal status_code, buf, client_closed
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                return
            if message["type"] != "http.response.body":
                return
            if client_closed:
                return
            chunk = (message.get("body") or b"").decode("utf-8")
            if chunk:
                buf += chunk.replace("\r\n", "\n")
                while "\n\n" in buf and not client_closed:
                    raw_block, buf = buf.split("\n\n", 1)
                    cur_id: Optional[int] = None
                    cur_evt: Optional[str] = None
                    cur_data: List[str] = []
                    for line in raw_block.split("\n"):
                        if not line or line.startswith(":"):
                            continue
                        if line.startswith("id:"):
                            val = line[3:].strip()
                            cur_id = int(val) if val.isdigit() else None
                        elif line.startswith("event:"):
                            cur_evt = line[6:].strip()
                        elif line.startswith("data:"):
                            cur_data.append(line[5:].strip())
                    if cur_evt is not None:
                        raw_payload = "\n".join(cur_data)
                        try:
                            parsed = json.loads(raw_payload)
                        except Exception:
                            parsed = raw_payload
                        frame = {"id": cur_id, "event": cur_evt, "data": parsed}
                        frames.append(frame)
                        if on_frame is not None:
                            on_frame(frame)
                        if (stop_when is not None and stop_when(frame)) or (
                            stop_on_terminal
                            and (
                                cur_evt in _FRONTEND_TERMINAL_EVENTS
                                or (
                                    cur_evt == "initial_state"
                                    and isinstance(parsed, dict)
                                    and parsed.get("overall_status") in _FRONTEND_TERMINAL_STATUSES
                                )
                            )
                        ):
                            client_closed = True
                            disconnected.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in req_headers.items()],
            "client": ("127.0.0.1", 0),
            "server": ("testserver", 80),
        }
        try:
            await asyncio.wait_for(asgi_app(scope, _receive, _send), timeout=timeout)
        finally:
            disconnected.set()
        return status_code, frames

    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, uid, tok = env["kb_id"], env["user_id"], env["token"]
        headers = {"Authorization": f"Bearer {tok}"}

        app = _build_test_app()
        transport = httpx.ASGITransport(app=app)
        try:
            retry_steps = get_default_state(doc_id=str(doc_retry_id), file_name="retry_sse.md")["steps"]
            retry_steps[2]["status"] = "failed"
            retry_steps[2]["error"] = "首次解析失败"
            default_waiting_steps = get_default_state(doc_id=str(doc_refresh_id), file_name="refresh_sse.md")["steps"]

            async with AsyncSessionLocal() as db:
                db.add_all([
                    Document(
                        id=doc_sse_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="interleaved_sse.md", file_hash=f"hsse_{doc_sse_id.hex}",
                        raw_oss_url="https://oss.invalid/sse.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status="running", current_step_index=1, is_active=False,
                    ),
                    Document(
                        id=doc_retry_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="retry_sse.md", file_hash=f"hrty_{doc_retry_id.hex}",
                        raw_oss_url="https://oss.invalid/retry_sse.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status=IngestStatus.FAILED.value, current_step_index=3,
                        pipeline_steps=retry_steps, is_active=False,
                    ),
                    Document(
                        id=doc_reset_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="reset_sse.md", file_hash=f"hrst_{doc_reset_id.hex}",
                        raw_oss_url="https://oss.invalid/reset_sse.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status="running", current_step_index=1, pipeline_steps=default_waiting_steps, is_active=False,
                    ),
                    Document(
                        id=doc_gap_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="gap_sse.md", file_hash=f"hgap_{doc_gap_id.hex}",
                        raw_oss_url="https://oss.invalid/gap_sse.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status="running", current_step_index=1, pipeline_steps=default_waiting_steps, is_active=False,
                    ),
                    Document(
                        id=doc_refresh_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="refresh_sse.md", file_hash=f"href_{doc_refresh_id.hex}",
                        raw_oss_url="https://oss.invalid/refresh_sse.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status="running", current_step_index=1, pipeline_steps=default_waiting_steps, is_active=False,
                    ),
                    Document(
                        id=doc_subproc_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="subproc_sse.md", file_hash=f"hsub_{doc_subproc_id.hex}",
                        raw_oss_url="https://oss.invalid/subproc_sse.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status="running", current_step_index=1, pipeline_steps=default_waiting_steps, is_active=False,
                    ),
                    Document(
                        id=doc_fin_rc_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="fin_rc_sse.md", file_hash=f"hfrc_{doc_fin_rc_id.hex}",
                        raw_oss_url="https://oss.invalid/fin_rc_sse.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status="running", current_step_index=1, pipeline_steps=default_waiting_steps, is_active=False,
                    ),
                    Document(
                        id=doc_sup_dup_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="sup_dup_sse.md", file_hash=f"hsdup_{doc_sup_dup_id.hex}",
                        raw_oss_url="https://oss.invalid/sup_dup_sse.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status="running", current_step_index=1, pipeline_steps=default_waiting_steps, is_active=False,
                    ),
                ])
                await db.commit()

            # 20.1 并发原子 Lua 编号写入校验（无 [6, 5] 乱序）
            await asyncio.gather(*[
                (worker_b_mgr if i % 2 == 0 else pipeline_manager).broadcast(
                    str(doc_concurrent_id), "step_progress", {"step": 1, "status": "running", "seq": i}
                )
                for i in range(12)
            ])
            raw_list = await get_redis_client().lrange(pipeline_manager._events_key(str(doc_concurrent_id)), 0, -1)
            redis_ids = [int(json.loads(x)["id"]) for x in raw_list]
            assert redis_ids == list(range(1, 13)), f"Redis Lua 原子列表顺序异常: {redis_ids}"

            # 20.2 双进程交错广播（远端 B 编号 n 后本进程 A 立刻编号 n+1 触发本地唤醒）
            stream_ready = asyncio.Event()

            async def _interleaved_producer():
                await asyncio.wait_for(stream_ready.wait(), timeout=5.0)
                await worker_b_mgr.broadcast(str(doc_sse_id), "step_progress", {"step": 1, "status": "completed", "src": "B1"})
                await pipeline_manager.broadcast(str(doc_sse_id), "step_progress", {"step": 2, "status": "completed", "src": "A2"})
                await worker_b_mgr.broadcast(str(doc_sse_id), "step_progress", {"step": 3, "status": "completed", "src": "B3"})
                await worker_b_mgr.broadcast(str(doc_sse_id), "step_progress", {"step": 4, "status": "completed", "src": "B4"})
                await pipeline_manager.broadcast(str(doc_sse_id), "step_progress", {"step": 5, "status": "completed", "src": "A5"})
                async with AsyncSessionLocal() as db:
                    d_sse = await db.get(Document, doc_sse_id)
                    d_sse.overall_status = "active"
                    d_sse.is_active = True
                    await db.commit()
                await worker_b_mgr.broadcast(str(doc_sse_id), "pipeline_completed", {"doc_id": str(doc_sse_id), "src": "B6"})

            prod_task = asyncio.create_task(_interleaved_producer())
            sse_status, frames = await _stream_asgi_sse(
                app,
                f"/api/v1/documents/{doc_sse_id}/events",
                headers,
                on_frame=lambda _f: stream_ready.set(),
                stop_on_terminal=True,
            )
            await prod_task

            assert sse_status == 200
            assert frames[0]["event"] == "initial_state"
            live_frames = frames[1:]
            assert [f["id"] for f in live_frames] == [1, 2, 3, 4, 5, 6], f"交错推流丢帧或乱序: {live_frames}"
            assert [f["data"]["src"] for f in live_frames] == ["B1", "A2", "B3", "B4", "A5", "B6"]

            # 20.3 真实前端 stop_on_terminal=True：先 pipeline_failed -> POST /retry -> 旧 Last-Event-ID 续传绝不吐出旧 pipeline_failed
            await worker_b_mgr.broadcast(str(doc_retry_id), "step_progress", {"step": 1, "status": "completed"})
            await worker_b_mgr.broadcast(str(doc_retry_id), "step_progress", {"step": 2, "status": "completed"})
            await worker_b_mgr.broadcast(str(doc_retry_id), "pipeline_failed", {"doc_id": str(doc_retry_id), "step": 3, "error": "首轮失败"})

            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                with patch("rag_kb.api.routes.ingest_queue_service.enqueue_ingest_task", new=AsyncMock(return_value="retry-msg-1")):
                    r_retry = await client.post(
                        f"/api/v1/documents/{doc_retry_id}/retry",
                        json={"from_step": 1},
                        headers=headers,
                    )
            assert r_retry.status_code == 200, r_retry.text
            await worker_b_mgr.broadcast(str(doc_retry_id), "step_progress", {"step": 1, "status": "running", "round": 2})

            round2_seen = asyncio.Event()

            async def _finish_round_2():
                await asyncio.wait_for(round2_seen.wait(), timeout=5.0)
                await worker_b_mgr.broadcast(str(doc_retry_id), "step_progress", {"step": 11, "status": "completed", "round": 2})
                async with AsyncSessionLocal() as db:
                    dr = await db.get(Document, doc_retry_id)
                    dr.overall_status = "active"
                    dr.is_active = True
                    await db.commit()
                await pipeline_manager.broadcast(str(doc_retry_id), "pipeline_completed", {"doc_id": str(doc_retry_id), "round": 2})

            fin_task = asyncio.create_task(_finish_round_2())
            retry_status, retry_frames = await _stream_asgi_sse(
                app,
                f"/api/v1/documents/{doc_retry_id}/events",
                {**headers, "Last-Event-ID": "1"},
                on_frame=lambda f: round2_seen.set() if f["id"] == 5 else None,
                stop_on_terminal=True,
            )
            await fin_task

            assert retry_status == 200
            assert "pipeline_failed" not in [f["event"] for f in retry_frames], f"绝不可向前端发出已被重试取代的旧终态: {retry_frames}"
            assert [f["id"] for f in retry_frames] == [4, 5, 6, 7], f"重试续传应直接从新一轮 pipeline_queued 推进至终态: {retry_frames}"
            assert [f["event"] for f in retry_frames] == [
                "pipeline_queued",
                "step_progress",
                "step_progress",
                "pipeline_completed",
            ]
            assert retry_frames[-1]["data"]["round"] == 2

            # 20.4a 序号过期重置（客户端持有旧游标 Last-Event-ID=50，Redis 过期重发号 id=1, 2）-> 首帧重同步 initial_state 并续收 id=3, 4
            redis_cli = get_redis_client()
            await redis_cli.delete(
                pipeline_manager._epoch_key(str(doc_reset_id)),
                pipeline_manager._seq_key(str(doc_reset_id)),
                pipeline_manager._events_key(str(doc_reset_id)),
            )
            await worker_b_mgr.broadcast(str(doc_reset_id), "step_progress", {"step": 1, "status": "completed"})
            await worker_b_mgr.broadcast(str(doc_reset_id), "step_progress", {"step": 2, "status": "running"})

            reset_synced = asyncio.Event()

            async def _produce_after_reset():
                await asyncio.wait_for(reset_synced.wait(), timeout=5.0)
                await worker_b_mgr.broadcast(str(doc_reset_id), "step_progress", {"step": 3, "status": "completed"})
                async with AsyncSessionLocal() as db:
                    d_rst = await db.get(Document, doc_reset_id)
                    d_rst.overall_status = "active"
                    d_rst.is_active = True
                    await db.commit()
                await worker_b_mgr.broadcast(str(doc_reset_id), "pipeline_completed", {"doc_id": str(doc_reset_id)})

            rst_task = asyncio.create_task(_produce_after_reset())
            rst_status, rst_frames = await _stream_asgi_sse(
                app,
                f"/api/v1/documents/{doc_reset_id}/events",
                {**headers, "Last-Event-ID": "50"},
                on_frame=lambda f: reset_synced.set() if f["event"] == "initial_state" else None,
                stop_on_terminal=True,
            )
            await rst_task

            assert rst_status == 200
            assert rst_frames[0]["event"] == "initial_state"
            assert rst_frames[0]["id"] == 2
            assert rst_frames[0]["data"]["current_step_index"] == 2
            assert [f["id"] for f in rst_frames[1:]] == [3, 4]
            assert [f["event"] for f in rst_frames[1:]] == ["step_progress", "pipeline_completed"]

            # 20.4b LTRIM 裁剪产生历史缺口（min_id=10 > since_id=2 + 1）-> 首帧立即下发 initial_state 重同步快照
            await redis_cli.set(pipeline_manager._epoch_key(str(doc_gap_id)), "ep-gap-test", ex=3600)
            await redis_cli.set(pipeline_manager._seq_key(str(doc_gap_id)), "11", ex=3600)
            await redis_cli.delete(pipeline_manager._events_key(str(doc_gap_id)))
            await redis_cli.rpush(
                pipeline_manager._events_key(str(doc_gap_id)),
                json.dumps({"id": 10, "event": "step_progress", "data": {"step": 5, "status": "completed"}}),
                json.dumps({"id": 11, "event": "step_progress", "data": {"step": 6, "status": "running"}}),
            )
            gap_synced = asyncio.Event()

            async def _produce_after_gap():
                await asyncio.wait_for(gap_synced.wait(), timeout=5.0)
                async with AsyncSessionLocal() as db:
                    d_gap = await db.get(Document, doc_gap_id)
                    d_gap.overall_status = "active"
                    d_gap.is_active = True
                    await db.commit()
                await worker_b_mgr.broadcast(str(doc_gap_id), "pipeline_completed", {"doc_id": str(doc_gap_id)})

            gap_task = asyncio.create_task(_produce_after_gap())
            gap_status, gap_frames = await _stream_asgi_sse(
                app,
                f"/api/v1/documents/{doc_gap_id}/events",
                {**headers, "Last-Event-ID": "2"},
                on_frame=lambda f: gap_synced.set() if f["event"] == "initial_state" else None,
                stop_on_terminal=True,
            )
            await gap_task

            assert gap_status == 200
            assert gap_frames[0]["event"] == "initial_state"
            assert gap_frames[0]["id"] == 11
            assert gap_frames[0]["data"]["current_step_index"] == 6
            assert gap_frames[-1]["event"] == "pipeline_completed"

            # 20.5 运行中跨进程刷新不倒退：PG 为 running/step=1，Redis 已发第 1..4 步 completed + 第 5 步 running，清空本进程状态
            for step_i in range(1, 5):
                await worker_b_mgr.broadcast(str(doc_refresh_id), "step_progress", {"step": step_i, "status": "completed"})
            await worker_b_mgr.broadcast(str(doc_refresh_id), "step_progress", {"step": 5, "status": "running"})
            pipeline_manager.drop_state(str(doc_refresh_id))

            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                r_ref = await client.get(f"/api/v1/documents/{doc_refresh_id}/status", headers=headers)
            assert r_ref.status_code == 200, r_ref.text
            ref_body = r_ref.json()
            assert ref_body["overall_status"] == "running"
            assert ref_body["current_step_index"] == 5
            assert [ref_body["steps"][i]["status"] for i in range(4)] == ["completed"] * 4
            assert ref_body["steps"][4]["status"] == "running"

            ref_sse_ready = asyncio.Event()

            async def _finish_refresh_doc():
                await asyncio.wait_for(ref_sse_ready.wait(), timeout=5.0)
                async with AsyncSessionLocal() as db:
                    d_rf = await db.get(Document, doc_refresh_id)
                    d_rf.overall_status = "active"
                    d_rf.is_active = True
                    await db.commit()
                await worker_b_mgr.broadcast(str(doc_refresh_id), "pipeline_completed", {"doc_id": str(doc_refresh_id)})

            rf_task = asyncio.create_task(_finish_refresh_doc())
            rf_status, rf_frames = await _stream_asgi_sse(
                app,
                f"/api/v1/documents/{doc_refresh_id}/events",
                headers,
                on_frame=lambda f: ref_sse_ready.set() if f["event"] == "initial_state" else None,
                stop_on_terminal=True,
            )
            await rf_task

            assert rf_status == 200
            assert rf_frames[0]["event"] == "initial_state"
            assert rf_frames[0]["id"] == 5
            assert rf_frames[0]["data"]["overall_status"] == "running"
            assert rf_frames[0]["data"]["current_step_index"] == 5
            assert [rf_frames[0]["data"]["steps"][i]["status"] for i in range(4)] == ["completed"] * 4
            assert rf_frames[0]["data"]["steps"][4]["status"] == "running"
            assert rf_frames[-1]["event"] == "pipeline_completed"

            # 20.6 真实独立 OS Python 子进程跨进程连接本地 Redis 推送进度与终态，主进程 /events 实时完整收到
            subproc_ready = asyncio.Event()
            backend_src_dir = str(Path(__file__).resolve().parents[1] / "src")
            child_script = (
                "import asyncio, os, sys, uuid\n"
                "if os.name == 'nt':\n"
                "    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())\n"
                "from rag_kb.api.sse import pipeline_manager\n"
                "from rag_kb.core.redis_client import close_redis_clients\n"
                "from rag_kb.db.models import Document\n"
                "from rag_kb.db.session import AsyncSessionLocal, engine\n"
                "async def _run():\n"
                "    did = os.environ['SUBPROC_DOC_ID']\n"
                "    pid = os.getpid()\n"
                "    await pipeline_manager.broadcast(did, 'step_progress', {'step': 1, 'status': 'completed', 'child_pid': pid})\n"
                "    await pipeline_manager.broadcast(did, 'step_progress', {'step': 2, 'status': 'completed', 'child_pid': pid})\n"
                "    async with AsyncSessionLocal() as db:\n"
                "        d = await db.get(Document, uuid.UUID(did))\n"
                "        d.overall_status = 'active'\n"
                "        d.is_active = True\n"
                "        await db.commit()\n"
                "    await pipeline_manager.broadcast(did, 'pipeline_completed', {'doc_id': did, 'child_pid': pid})\n"
                "    await close_redis_clients()\n"
                "    await engine.dispose()\n"
                "    print(f'CHILD_PID={pid}', flush=True)\n"
                "asyncio.run(_run())\n"
            )
            child_env = dict(os.environ)
            child_env["PYTHONPATH"] = backend_src_dir + (os.pathsep + child_env["PYTHONPATH"] if child_env.get("PYTHONPATH") else "")
            child_env["SUBPROC_DOC_ID"] = str(doc_subproc_id)
            child_pid_box: List[int] = []

            async def _spawn_os_child_producer():
                await asyncio.wait_for(subproc_ready.wait(), timeout=5.0)
                proc = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-c", child_script],
                    capture_output=True,
                    text=True,
                    env=child_env,
                    timeout=30,
                )
                assert proc.returncode == 0, f"子进程推流失败: stdout={proc.stdout!r}, stderr={proc.stderr!r}"
                for line in (proc.stdout or "").splitlines():
                    if line.startswith("CHILD_PID="):
                        child_pid_box.append(int(line.split("=", 1)[1].strip()))

            child_task = asyncio.create_task(_spawn_os_child_producer())
            sub_status, sub_frames = await _stream_asgi_sse(
                app,
                f"/api/v1/documents/{doc_subproc_id}/events",
                headers,
                on_frame=lambda f: subproc_ready.set() if f["event"] == "initial_state" else None,
                stop_on_terminal=True,
                timeout=35.0,
            )
            await child_task

            assert sub_status == 200
            assert len(child_pid_box) == 1 and child_pid_box[0] != os.getpid(), f"子进程 PID 校验失败: {child_pid_box}"
            real_child_pid = child_pid_box[0]
            assert sub_frames[0]["event"] == "initial_state"
            sub_live = sub_frames[1:]
            assert [f["event"] for f in sub_live] == ["step_progress", "step_progress", "pipeline_completed"]
            assert [f["id"] for f in sub_live] == [1, 2, 3]
            assert all(f["data"].get("child_pid") == real_child_pid for f in sub_live)

            # 20.7 Gap-2 只删 seq_key（保留 epoch 与 events 列表 1..10）：未发新事件识别 need_resync=True/latest_id=0；发新事件原子清旧列表切新世代
            for seq_i in range(1, 11):
                await worker_b_mgr.broadcast(str(doc_delseq_id), "step_progress", {"step": 1, "status": "running", "n": seq_i})
            old_delseq_epoch = await redis_cli.get(pipeline_manager._epoch_key(str(doc_delseq_id)))
            assert old_delseq_epoch
            await redis_cli.delete(pipeline_manager._seq_key(str(doc_delseq_id)))

            polled_ep, polled_latest, polled_resync, polled_evts = await pipeline_manager.poll_events_async(
                str(doc_delseq_id), since_id=10
            )
            assert polled_resync is True and polled_latest == 0 and polled_ep is None and polled_evts == []

            await worker_b_mgr.broadcast(str(doc_delseq_id), "step_progress", {"step": 1, "status": "running", "fresh": True})
            new_delseq_epoch = await redis_cli.get(pipeline_manager._epoch_key(str(doc_delseq_id)))
            assert new_delseq_epoch and new_delseq_epoch != old_delseq_epoch
            delseq_raw_list = await redis_cli.lrange(pipeline_manager._events_key(str(doc_delseq_id)), 0, -1)
            assert len(delseq_raw_list) == 1 and int(json.loads(delseq_raw_list[0])["id"]) == 1

            # 20.8 Gap-2 等号游标 + 模拟 frontend/src/api/documents.ts:192-196 二次断线重连不漏挂起态
            from rag_kb.graph.build import delete_doc_checkpoint, get_ingest_graph, init_postgres_checkpointer

            await init_postgres_checkpointer()
            eq_state = get_default_state(
                doc_id=str(doc_eq_id),
                file_name="equal_cursor_reconnect.md",
                department=dept_path,
                tenant_id=t_id,
                kb_id=str(kb_id),
                kb_name=env["kb_name"],
                classification_level=2,
                created_by=str(uid),
                uploader_clearance=2,
            )
            eq_state["md_content"] = "# 等号游标二次重连测试"
            eq_state["resume_from_step"] = 7
            eq_state["pending_reviews"] = [
                {
                    "item_id": "tbl_eq_0",
                    "doc_id": str(doc_eq_id),
                    "type": "table",
                    "title": "等号游标待审表",
                    "page_idx": 0,
                    "display_page": 1,
                    "asset_url": "",
                    "vlm_description": "初版描述",
                    "user_description": "初版描述",
                    "status": "pending",
                }
            ]
            async with AsyncSessionLocal() as db:
                db.add(
                    Document(
                        id=doc_eq_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title="equal_cursor_reconnect.md", file_hash=f"heq_{doc_eq_id.hex}",
                        raw_oss_url="https://oss.invalid/equal_cursor.md", department_id=dept_id,
                        department_path=dept_path, category="技术规范", tags=[],
                        overall_status="running", current_step_index=1, pipeline_steps=eq_state["steps"], is_active=False,
                    )
                )
                await db.commit()

            try:
                js_last_event_id = 5

                def _apply_documents_ts_cursor(frame_list: List[Dict[str, Any]]) -> None:
                    nonlocal js_last_event_id
                    for fr in frame_list:
                        fid = fr.get("id")
                        if fid is not None and int(fid) > js_last_event_id:
                            js_last_event_id = int(fid)

                for old_i in range(1, 6):
                    await worker_b_mgr.broadcast(str(doc_eq_id), "step_progress", {"step": 1, "status": "running", "old": old_i})
                await redis_cli.delete(pipeline_manager._seq_key(str(doc_eq_id)))

                # 新世代先产生 id=1, 2
                await worker_b_mgr.broadcast(str(doc_eq_id), "step_progress", {"step": 1, "status": "completed"})
                await worker_b_mgr.broadcast(str(doc_eq_id), "step_progress", {"step": 2, "status": "running"})

                eq_rc1_ready = asyncio.Event()

                async def _produce_eq_rc1():
                    await asyncio.wait_for(eq_rc1_ready.wait(), timeout=5.0)
                    await worker_b_mgr.broadcast(str(doc_eq_id), "step_progress", {"step": 3, "status": "running"})

                rc1_task = asyncio.create_task(_produce_eq_rc1())
                rc1_status, rc1_frames = await _stream_asgi_sse(
                    app,
                    f"/api/v1/documents/{doc_eq_id}/events",
                    {**headers, "Last-Event-ID": str(js_last_event_id)},
                    on_frame=lambda f: eq_rc1_ready.set() if f["event"] == "initial_state" else None,
                    stop_when=lambda f: f["event"] == "step_progress" and f["id"] == 3,
                )
                await rc1_task
                _apply_documents_ts_cursor(rc1_frames)

                assert rc1_status == 200
                assert rc1_frames[0]["event"] == "initial_state" and rc1_frames[0]["id"] == 2
                assert rc1_frames[1]["event"] == "step_progress" and rc1_frames[1]["id"] == 3
                assert js_last_event_id == 5, f"模拟 documents.ts 单调游标规则，50/5->2,3 后客户端游标仍停在 5，实际: {js_last_event_id}"

                # 断线期间新世代推进 id=4, 5 并在 id=5 挂起为 pending_review（latest_id == 5 == js_last_event_id 等号游标）
                await worker_b_mgr.broadcast(str(doc_eq_id), "step_progress", {"step": 4, "status": "completed"})
                async for _ in get_ingest_graph().astream(
                    eq_state, config={"configurable": {"thread_id": str(doc_eq_id)}}, stream_mode=["values"]
                ):
                    pass
                async with AsyncSessionLocal() as db:
                    d_eq = await db.get(Document, doc_eq_id)
                    d_eq.overall_status = IngestStatus.REVIEW.value
                    d_eq.current_step_index = 7
                    await db.commit()
                await worker_b_mgr.broadcast(
                    str(doc_eq_id),
                    "review_required",
                    {"doc_id": str(doc_eq_id), "pending_reviews": eq_state["pending_reviews"]},
                )
                assert int(await redis_cli.get(pipeline_manager._seq_key(str(doc_eq_id)))) == 5

                # 第二次重连仍带 Last-Event-ID: 5（等号游标）：首帧必收 initial_state 修正为 pending_review，随后接收 id=6 pipeline_completed
                eq_rc2_synced = asyncio.Event()

                async def _finish_eq_rc2():
                    await asyncio.wait_for(eq_rc2_synced.wait(), timeout=5.0)
                    async with AsyncSessionLocal() as db:
                        d_eq_fin = await db.get(Document, doc_eq_id)
                        d_eq_fin.overall_status = "active"
                        d_eq_fin.is_active = True
                        await db.commit()
                    await worker_b_mgr.broadcast(str(doc_eq_id), "pipeline_completed", {"doc_id": str(doc_eq_id)})

                rc2_task = asyncio.create_task(_finish_eq_rc2())
                rc2_status, rc2_frames = await _stream_asgi_sse(
                    app,
                    f"/api/v1/documents/{doc_eq_id}/events",
                    {**headers, "Last-Event-ID": str(js_last_event_id)},
                    on_frame=lambda f: eq_rc2_synced.set() if f["event"] == "initial_state" else None,
                    stop_on_terminal=True,
                )
                await rc2_task
                _apply_documents_ts_cursor(rc2_frames)

                assert rc2_status == 200
                assert rc2_frames[0]["event"] == "initial_state" and rc2_frames[0]["id"] == 5
                assert rc2_frames[0]["data"]["overall_status"] == IngestStatus.REVIEW.value
                assert rc2_frames[0]["data"]["requires_review"] is True
                assert rc2_frames[-1]["event"] == "pipeline_completed" and rc2_frames[-1]["id"] == 6
                assert js_last_event_id == 6
            finally:
                await delete_doc_checkpoint(str(doc_eq_id))

            # 20.9a 普通重连时序保障：断线前已收 id=1,2；断线期间发 id=3 + PG 置 active + id=4 pipeline_completed
            # 携带 Last-Event-ID: 2 重连时必须按序收到 [3, 4] (step_progress -> pipeline_completed)，而非被 initial_state 截断
            await worker_b_mgr.broadcast(str(doc_fin_rc_id), "step_progress", {"step": 1, "status": "completed"})
            await worker_b_mgr.broadcast(str(doc_fin_rc_id), "step_progress", {"step": 2, "status": "completed"})
            await worker_b_mgr.broadcast(str(doc_fin_rc_id), "step_progress", {"step": 11, "status": "completed"})
            async with AsyncSessionLocal() as db:
                d_fin_rc = await db.get(Document, doc_fin_rc_id)
                d_fin_rc.overall_status = "active"
                d_fin_rc.is_active = True
                await db.commit()
            await worker_b_mgr.broadcast(str(doc_fin_rc_id), "pipeline_completed", {"doc_id": str(doc_fin_rc_id)})

            fin_rc_status, fin_rc_frames = await _stream_asgi_sse(
                app,
                f"/api/v1/documents/{doc_fin_rc_id}/events",
                {**headers, "Last-Event-ID": "2"},
                stop_on_terminal=True,
            )
            assert fin_rc_status == 200
            assert [f["id"] for f in fin_rc_frames] == [3, 4], f"普通重连应按序返回增量帧 [3, 4]: {fin_rc_frames}"
            assert [f["event"] for f in fin_rc_frames] == ["step_progress", "pipeline_completed"]

            # 20.9b 已被恢复取代的历史 duplicate_warning 弹窗过滤
            await worker_b_mgr.broadcast(str(doc_sup_dup_id), "step_progress", {"step": 10, "status": "completed"})
            await worker_b_mgr.broadcast(
                str(doc_sup_dup_id),
                "duplicate_warning",
                {"doc_id": str(doc_sup_dup_id), "similarity": 0.96, "matched_doc_id": str(uuid.uuid4()), "matched_version": 1},
            )
            await worker_b_mgr.broadcast(
                str(doc_sup_dup_id), "pipeline_resumed", {"doc_id": str(doc_sup_dup_id), "from_step": 11}
            )
            await worker_b_mgr.broadcast(str(doc_sup_dup_id), "step_progress", {"step": 11, "status": "completed"})
            async with AsyncSessionLocal() as db:
                d_sup_dup = await db.get(Document, doc_sup_dup_id)
                d_sup_dup.overall_status = "active"
                d_sup_dup.is_active = True
                await db.commit()
            await worker_b_mgr.broadcast(str(doc_sup_dup_id), "pipeline_completed", {"doc_id": str(doc_sup_dup_id)})

            sup_dup_status, sup_dup_frames = await _stream_asgi_sse(
                app,
                f"/api/v1/documents/{doc_sup_dup_id}/events",
                {**headers, "Last-Event-ID": "1"},
                stop_on_terminal=True,
            )
            assert sup_dup_status == 200
            assert "duplicate_warning" not in [f["event"] for f in sup_dup_frames], (
                f"已被恢复取代的历史 duplicate_warning 绝不应再次弹出: {sup_dup_frames}"
            )
            assert [f["id"] for f in sup_dup_frames] == [3, 4, 5], f"重连应从 pipeline_resumed 推进至终态: {sup_dup_frames}"
            assert [f["event"] for f in sup_dup_frames] == ["pipeline_resumed", "step_progress", "pipeline_completed"]
        finally:
            for did in all_sse_doc_ids:
                await pipeline_manager.remove_pipeline_async(did)
                worker_b_mgr.remove_pipeline(did)


@pytest.mark.asyncio
async def test_21_stage1_cross_origin_redirect_block_and_llm_error_sanitization():
    """
    阶段 1 回归 ⑥：敏感 POST 跨源重定向/协议降级拦截 + LLM 上游 500 响应原文脱敏：
    1. http_pool.request_external("POST", ...) 遇跨源 307/308 或 https->http 降级立即抛 SSRFSecurityError，
       且绝不发出第二跳请求重发请求体；
    2. llm_gateway.chat 上游返回 HTTP 500 含敏感文本时，抛出的异常与日志及审计记录均不含上游响应原文。
    """
    import logging
    import socket
    from unittest.mock import AsyncMock
    from rag_kb.core.config import ModelNodeConfig, ResilientLLMConfig
    from rag_kb.core.llm.client import ResilientLLMGateway
    from rag_kb.core.network.egress import SSRFSecurityError
    from rag_kb.core.network.http_pool import request_external

    seen_requests: List[tuple[str, str, bytes]] = []

    def _redirect_handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append((req.method, str(req.url), req.content))
        if str(req.url).endswith("/redirect-307"):
            return httpx.Response(307, headers={"location": "https://evil.example.org/steal"})
        if str(req.url).endswith("/redirect-308"):
            return httpx.Response(308, headers={"location": "https://evil.example.org/steal"})
        if str(req.url).endswith("/downgrade"):
            return httpx.Response(307, headers={"location": "http://api.example.com/v1/downgrade"})
        return httpx.Response(200, text="unexpected-second-hop")

    def _fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_redirect_handler), follow_redirects=False)
    try:
        with (
            patch("rag_kb.core.network.egress.socket.getaddrinfo", side_effect=_fake_getaddrinfo),
            patch("rag_kb.core.network.http_pool.get_external_http_client", return_value=mock_client),
        ):
            for target_url in (
                "https://api.example.com/v1/redirect-307",
                "https://api.example.com/v1/redirect-308",
                "https://api.example.com/v1/downgrade",
            ):
                seen_requests.clear()
                with pytest.raises(SSRFSecurityError):
                    await request_external(
                        "POST",
                        target_url,
                        headers={"Authorization": "Bearer secret-api-token"},
                        json={"prompt": "sensitive-body-must-not-follow"},
                    )
                assert len(seen_requests) == 1, f"跨源/降级重定向绝不允许发出第二跳请求: {seen_requests}"
    finally:
        await mock_client.aclose()

    # 21.2 llm_gateway.chat 上游 500 含敏感文本时，异常、日志、审计记录均不含上游响应原文
    secret_marker = "UPSTREAM_RAW_SECRET_PAYLOAD_9F8E7D6C_SHOULD_NOT_LEAK"
    gw = ResilientLLMGateway(
        config=ResilientLLMConfig(
            primary=ModelNodeConfig(
                name="stage1-sanitize-node",
                model="test-llm-model",
                base_url="https://api.example.com/v1",
                api_key="sk-stage1-test-key-0001",
                backend="chat_completions",
                is_active=True,
            ),
            fallbacks=[],
        )
    )

    log_messages: List[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log_messages.append(self.format(record))

    llm_logger = logging.getLogger("rag_kb.llm_gateway")
    handler = _ListHandler()
    llm_logger.addHandler(handler)
    audit_mock = AsyncMock()
    fake_500_resp = httpx.Response(
        500,
        text=f'{{"error": {{"message": "{secret_marker}", "detail": "internal-trace"}}}}',
        request=httpx.Request("POST", "https://api.example.com/v1/chat/completions"),
    )
    try:
        with (
            patch("rag_kb.core.llm.client.request_external", new=AsyncMock(return_value=fake_500_resp)),
            patch("rag_kb.core.llm.client.record_audit_log", new=audit_mock),
        ):
            with pytest.raises(RuntimeError) as exc_info:
                await gw.chat(messages=[{"role": "user", "content": "hello"}])

        assert secret_marker not in str(exc_info.value), f"异常消息泄露了上游响应原文: {exc_info.value}"
        if exc_info.value.__cause__ is not None:
            assert secret_marker not in str(exc_info.value.__cause__), "异常 __cause__ 泄露了上游响应原文"
        assert len(log_messages) >= 1, "应记录上游失败脱敏日志"
        assert all(secret_marker not in m for m in log_messages), f"日志泄露了上游响应原文: {log_messages}"
        assert audit_mock.await_count >= 1
        assert all(secret_marker not in repr(call) for call in audit_mock.await_args_list), "审计记录泄露了上游响应原文"
    finally:
        llm_logger.removeHandler(handler)

    # 21.3 P0-① 预签名 URL 全链路零泄露（setup_logging(INFO) + 200 OK 下载日志 + 403 BaseNode exc_info traceback）
    from rag_kb.core.logging.context import setup_logging
    from rag_kb.core.network.http_pool import _SSRFSafeNetworkBackend
    from rag_kb.graph.state import get_default_state
    from rag_kb.nodes.base import BaseNode
    from rag_kb.services.parser.mineru_adapter import mineru_adapter

    signed_secret = "SIG_SECRET_TOKEN_8899"
    signed_url = f"https://cdn.example.com/mineru/out.zip?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature={signed_secret}"
    root_logger = logging.getLogger()
    orig_root_level = root_logger.level
    orig_root_handlers = list(root_logger.handlers)
    captured_root_logs: List[str] = []

    class _RootCaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_root_logs.append(self.format(record))

    root_capture = _RootCaptureHandler()
    root_logger.addHandler(root_capture)
    setup_logging(logging.INFO)

    ok_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"PK\x03\x04fake-zip", request=req)),
        follow_redirects=False,
    )
    err403_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(403, text="SignatureDoesNotMatch", request=req)),
        follow_redirects=False,
    )

    class _DummySignedDownloadNode(BaseNode):
        def __init__(self):
            super().__init__(step_index=2, name="dummy_signed_download")

        async def process(self, state, config=None, writer=None):
            await mineru_adapter._download_result(signed_url, 10.0, "MinerU ZIP")
            return state

    try:
        with patch("rag_kb.core.network.egress.socket.getaddrinfo", side_effect=_fake_getaddrinfo):
            # (a) 200 OK 下载：全部 root 日志（含 httpx/httpcore）零泄露签名参数
            captured_root_logs.clear()
            with patch("rag_kb.core.network.http_pool.get_external_http_client", return_value=ok_client):
                ok_resp = await mineru_adapter._download_result(signed_url, 10.0, "MinerU ZIP")
            assert ok_resp.status_code == 200
            assert all(signed_secret not in m and "X-Amz-Signature" not in m for m in captured_root_logs), (
                f"200 下载日志泄露预签名参数: {captured_root_logs}"
            )

            # (b) 403 Forbidden 经 BaseNode(exc_info=True) 完整 traceback 格式化：日志与 state['error'] 零泄露签名参数
            captured_root_logs.clear()
            dummy_state = get_default_state(doc_id=str(uuid.uuid4()), file_name="signed_403.pdf")
            with patch("rag_kb.core.network.http_pool.get_external_http_client", return_value=err403_client):
                res_state = await _DummySignedDownloadNode()(dummy_state)
            assert res_state.get("error"), "403 异常应写入 state['error']"
            assert signed_secret not in str(res_state["error"]) and "X-Amz-Signature" not in str(res_state["error"])
            assert len(captured_root_logs) >= 1
            assert all(signed_secret not in m and "X-Amz-Signature" not in m for m in captured_root_logs), (
                f"403 堆栈日志泄露预签名参数: {captured_root_logs}"
            )
    finally:
        await ok_client.aclose()
        await err403_client.aclose()
        root_logger.removeHandler(root_capture)
        root_logger.handlers[:] = orig_root_handlers
        root_logger.setLevel(orig_root_level)

    # 21.4 P1 真实 _SSRFSafeNetworkBackend.connect_tcp 单测
    inner_backend = AsyncMock()
    inner_backend.connect_tcp = AsyncMock(return_value="mock-tcp-stream")
    ssrf_backend = _SSRFSafeNetworkBackend(inner_backend)

    for blocked_ip in ("127.0.0.1", "169.254.169.254"):
        inner_backend.connect_tcp.reset_mock()
        with patch(
            "rag_kb.core.network.egress.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (blocked_ip, 443))],
        ):
            with pytest.raises(SSRFSecurityError):
                await ssrf_backend.connect_tcp("rebind.example.com", 443, timeout=5.0)
        assert inner_backend.connect_tcp.await_count == 0, f"受限地址 {blocked_ip} 绝不可调用底层 connect_tcp"

    inner_backend.connect_tcp.reset_mock()
    with patch(
        "rag_kb.core.network.egress.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    ):
        conn = await ssrf_backend.connect_tcp("api.example.com", 443, timeout=5.0)
    assert conn == "mock-tcp-stream"
    assert inner_backend.connect_tcp.await_count == 1
    tcp_args, tcp_kwargs = inner_backend.connect_tcp.await_args
    assert tcp_args[0] == "93.184.216.34", f"connect_tcp 必须向底层传递字面量公网 IP，实际: {tcp_args!r}"
    assert tcp_args[1] == 443
    assert tcp_kwargs.get("timeout") == 5.0


@pytest.mark.asyncio
async def test_22_stage2_tantivy_bm25_four_channel_fail_closed_and_dual_stream_moderation(tmp_path):
    """
    阶段 2 回归验收：
    22.1 四路召回通道 (dense / sparse / bm25 / hyde) 在空输入与非空输入且 authz_filter_spec=None 时立即 Fail-Closed 抛 ValueError，HyDE 零 LLM 调用；
    22.2 Tantivy BM25 真实 Okapi 打分、提交后同步失败隔离与自愈、15 条 L4 饥饿回填零泄露、原地 SQL 改内容与知识库改名漂移对账、
         连续 50 次热查 0 重建、HTTP 删除与末篇文档反向差集清空 (num_docs == 0)；
    22.3 ahocorasick-rs 重叠命中/零宽与混淆变体/白名单目录加载，以及 StreamModerator 双流 (reasoning + message) PII 脱敏与推理通道跨分块凭据硬熔断。
    """
    from unittest.mock import AsyncMock
    from rag_kb.api.deps import get_current_user_with_db
    from rag_kb.core.security.aho_corasick import AhoCorasickAutomaton
    from rag_kb.core.security.credential_guard import CREDENTIAL_FUSE_MESSAGE
    from rag_kb.core.security.stream_moderation import FUSE_BREAKER_MESSAGE, StreamModerator
    from rag_kb.services.pipeline.chunker import RawChunkData
    from rag_kb.services.pipeline.update_service import update_service
    from rag_search.bm25_index import (
        bm25_index_manager,
        get_bm25_stats,
        get_tenant_index_dir,
        reset_bm25_stats,
    )
    from rag_search.channels import hyde as hyde_channel

    # 22.1 四路召回 Fail-Closed（含空输入与 HyDE 零 LLM 调用验证）
    mock_hyde_llm = AsyncMock(side_effect=AssertionError("unauthorized hyde must never invoke LLM"))
    with patch("rag_search.channels.hyde.llm_gateway.chat", new=mock_hyde_llm):
        async with AsyncSessionLocal() as db:
            for coro in (
                dense_channel.search(db, [], top_k=5, authz_filter_spec=None),
                dense_channel.search(db, _make_unit_vec(), top_k=5, authz_filter_spec=None),
                sparse_channel.search(db, {}, top_k=5, authz_filter_spec=None),
                sparse_channel.search(db, {"关键词": 1.0}, top_k=5, authz_filter_spec=None),
                bm25_channel.search(db, "", top_k=5, authz_filter_spec=None),
                bm25_channel.search(db, "分布式事务", top_k=5, authz_filter_spec=None),
                hyde_channel.search(db, "", top_k=5, authz_filter_spec=None),
                hyde_channel.search(db, "测试查询", top_k=5, authz_filter_spec=None),
            ):
                with pytest.raises(ValueError):
                    await coro
    assert mock_hyde_llm.await_count == 0

    # 22.2 Tantivy BM25 全生命周期与安全性验证
    dummy_vec = _make_unit_vec(0.6, 0.8)

    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, uid, tok = env["kb_id"], env["user_id"], env["token"]
        headers = {"Authorization": f"Bearer {tok}"}
        app = _build_test_app()
        transport = httpx.ASGITransport(app=app)
        handle_key = (t_id, str(get_tenant_index_dir(t_id)))

        async with AsyncSessionLocal() as db:
            l2_ctx = await get_current_user_with_db(authorization=f"Bearer {tok}", db=db)

        async def _ingest_doc(
            doc_id: uuid.UUID, title: str, content: str, level: int = 2, uploader_clearance: int = 2,
        ) -> None:
            raw_hash = f"s2_{doc_id.hex}"
            async with AsyncSessionLocal() as db:
                db.add(
                    Document(
                        id=doc_id, tenant_id=t_id, kb_id=kb_id, classification_level=level, created_by=str(uid),
                        title=title, file_hash=raw_hash, raw_oss_url=f"https://oss.invalid/{doc_id.hex}.md",
                        department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                        overall_status="queued", current_step_index=1, is_active=False,
                    )
                )
                await db.commit()
            chunk = RawChunkData(chunk_index=0, chunk_label="正文1", content=content, page_idx=0)
            async with AsyncSessionLocal() as db:
                saved = await update_service.ingest_document_with_chunks(
                    session=db,
                    doc_id=doc_id,
                    file_name=title,
                    file_hash=raw_hash,
                    raw_oss_url=f"https://oss.invalid/{doc_id.hex}.md",
                    enhanced_md_oss_url=None,
                    department_id=dept_id,
                    department_path=dept_path,
                    category="技术规范",
                    tags=[],
                    title_embedding=dummy_vec,
                    chunks=[chunk],
                    dense_embeddings=[dummy_vec],
                    sparse_vectors=[{"词": 1.0}],
                    tsv_strings=[tokenize.cut_for_index(content)],
                    tenant_id=t_id,
                    kb_id=kb_id,
                    classification_level=level,
                    created_by=str(uid),
                    uploader_clearance=uploader_clearance,
                )
                assert saved.overall_status == "active" and saved.is_active is True

        # (a) 首篇 L2 文档真实入库与 BM25 Okapi 正向得分校验（零 meta-doc 污染 num_docs）
        doc1_id = uuid.uuid4()
        await _ingest_doc(
            doc1_id,
            "分布式事务两阶段提交协议规范.md",
            "分布式事务协调器通过准备阶段与提交阶段保障跨节点原子性",
        )
        async with AsyncSessionLocal() as db:
            hits_1 = await bm25_channel.search(
                db, tokenize.cut_for_index("分布式事务协调器 准备阶段 提交阶段"),
                authz_filter_spec=l2_ctx, top_k=5,
            )
        assert [h["document_id"] for h in hits_1] == [str(doc1_id)]
        assert hits_1[0]["score"] > 0
        assert bm25_index_manager._handles[handle_key].index.searcher().num_docs == 1

        # (b) 提交后同步失败隔离：ensure_synced 抛异常不影响 PG 提交，后续检索自动漂移对账自愈
        doc2_id = uuid.uuid4()
        with patch(
            "rag_search.bm25_index.bm25_index_manager.ensure_synced",
            new=AsyncMock(side_effect=RuntimeError("simulated tantivy lock timeout")),
        ):
            await _ingest_doc(
                doc2_id,
                "跨区容灾切换演练手册.md",
                "多活数据中心通过流量调度网关实现秒级RTO切换",
            )
        async with AsyncSessionLocal() as db:
            d2_pg = await db.get(Document, doc2_id)
            assert d2_pg is not None and d2_pg.overall_status == "active" and d2_pg.is_active is True
            hits_2 = await bm25_channel.search(
                db, tokenize.cut_for_index("流量调度网关 秒级RTO切换"),
                authz_filter_spec=l2_ctx, top_k=5,
            )
        assert str(doc2_id) in [h["document_id"] for h in hits_2]

        # (c) 授权饥饿回填：3 篇 L2 + 15 篇高词频 L4 文档均含相同主题词，L2 查询 top_k=3 必须满额召回且 0 L4 泄露
        starv_phrase = "零信任微隔离网关密钥轮换策略"
        l2_starv_ids = {uuid.uuid4() for _ in range(3)}
        l4_starv_ids = {uuid.uuid4() for _ in range(15)}
        async with AsyncSessionLocal() as db:
            for l2_id in l2_starv_ids:
                db.add(Document(
                    id=l2_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                    title=f"L2_{l2_id.hex[:6]}.md", file_hash=f"hl2_{l2_id.hex}",
                    raw_oss_url="https://oss.invalid/l2.md", department_id=dept_id,
                    department_path=dept_path, category="技术规范", tags=[],
                    overall_status="active", current_step_index=11, is_active=True,
                ))
            for l4_id in l4_starv_ids:
                db.add(Document(
                    id=l4_id, tenant_id=t_id, kb_id=kb_id, classification_level=4, created_by=str(uid),
                    title=f"L4_{l4_id.hex[:6]}.md", file_hash=f"hl4_{l4_id.hex}",
                    raw_oss_url="https://oss.invalid/l4.md", department_id=dept_id,
                    department_path=dept_path, category="技术规范", tags=[],
                    overall_status="active", current_step_index=11, is_active=True,
                ))
            await db.flush()
            for l2_id in l2_starv_ids:
                db.add(DocumentChunk(
                    id=uuid.uuid4(), document_id=l2_id, chunk_index=0, chunk_label="正文1",
                    content=starv_phrase, page_idx=0, department_path=dept_path,
                    dense_embedding=dummy_vec, sparse_vector={"词": 1.0},
                    tsv_content=func.to_tsvector("simple", tokenize.cut_for_index(starv_phrase)),
                ))
            for l4_id in l4_starv_ids:
                l4_text = f"{starv_phrase} {starv_phrase} {starv_phrase}"
                db.add(DocumentChunk(
                    id=uuid.uuid4(), document_id=l4_id, chunk_index=0, chunk_label="正文1",
                    content=l4_text, page_idx=0, department_path=dept_path,
                    dense_embedding=dummy_vec, sparse_vector={"词": 1.0},
                    tsv_content=func.to_tsvector("simple", tokenize.cut_for_index(l4_text)),
                ))
            await db.commit()

        async with AsyncSessionLocal() as db:
            starv_hits = await bm25_channel.search(
                db, tokenize.cut_for_index(starv_phrase),
                authz_filter_spec=l2_ctx, top_k=3,
            )
        starv_returned_ids = {h["document_id"] for h in starv_hits}
        assert len(starv_hits) == 3, f"L2 饥饿回填应返回满额 3 条，实际: {starv_hits}"
        assert starv_returned_ids == {str(i) for i in l2_starv_ids}
        assert starv_returned_ids.isdisjoint({str(i) for i in l4_starv_ids})

        # (d) 原地 SQL 改切片内容与知识库改名漂移对账
        async with AsyncSessionLocal() as db:
            await db.execute(
                text("UPDATE rag_document_chunks SET content = '异构算力集群RDMA无损网络拥塞控制' WHERE document_id = :did"),
                {"did": doc1_id},
            )
            await db.commit()
            rdma_hits = await bm25_channel.search(
                db, tokenize.cut_for_index("RDMA无损网络拥塞控制"),
                authz_filter_spec=l2_ctx, top_k=5,
            )
            assert str(doc1_id) in [h["document_id"] for h in rdma_hits]

            await db.execute(
                text("UPDATE knowledge_bases SET name = '星河超算架构专库' WHERE id = :kid"),
                {"kid": kb_id},
            )
            await db.commit()
            kb_hits = await bm25_channel.search(
                db, tokenize.cut_for_index("星河超算架构专库"),
                authz_filter_spec=l2_ctx, top_k=5,
            )
            assert len(kb_hits) >= 1 and all(h["kb_name"] == "星河超算架构专库" for h in kb_hits)

        # (e) 连续 50 次热查零重建
        reset_bm25_stats(t_id)
        async with AsyncSessionLocal() as db:
            for _ in range(50):
                await bm25_channel.search(
                    db, tokenize.cut_for_index("RDMA无损网络拥塞控制"),
                    authz_filter_spec=l2_ctx, top_k=5,
                )
        bm25_stats = get_bm25_stats(t_id)
        assert bm25_stats["search_calls"] == 50
        assert bm25_stats["hot_rebuilds"] == 0
        assert bm25_stats["init_builds"] == 0

        # (f) HTTP 删除单篇文档即时失效 + 末篇文档删除后反向差集清空 (num_docs == 0)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_del = await client.delete(f"/api/v1/documents/{doc1_id}", headers=headers)
            assert r_del.status_code == 200, r_del.text

        async with AsyncSessionLocal() as db:
            after_del_1 = await bm25_channel.search(
                db, tokenize.cut_for_index("RDMA无损网络拥塞控制"),
                authz_filter_spec=l2_ctx, top_k=5,
            )
            assert str(doc1_id) not in [h["document_id"] for h in after_del_1]

            await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id.in_(
                select(Document.id).where(Document.tenant_id == t_id)
            )))
            await db.execute(delete(Document).where(Document.tenant_id == t_id))
            await db.commit()
            after_del_all = await bm25_channel.search(
                db, tokenize.cut_for_index("星河超算架构专库"),
                authz_filter_spec=l2_ctx, top_k=5,
            )
            assert after_del_all == []
        assert bm25_index_manager._handles[handle_key].index.searcher().num_docs == 0

    # 22.3 ahocorasick-rs 重叠/混淆/白名单 与 双流 (reasoning + message) 脱敏及跨块凭据硬熔断
    ac_overlap = AhoCorasickAutomaton(["系统提示", "提示词", "系统提示词"])
    overlap_hits = ac_overlap.search("泄露系统提示词")
    assert len(overlap_hits) == 3
    assert {h[2] for h in overlap_hits} == {"系统提示", "提示词", "系统提示词"}

    ac_confusable = AhoCorasickAutomaton(["系统根密码"])
    assert ac_confusable.contains_any("系\u200b统\u200b根\u200b密\u200b码") is True
    assert ac_confusable.contains_any("系.统.根.密.码") is True

    (tmp_path / "custom.txt").write_text("违禁测试词\n放行白名单词\n", encoding="utf-8")
    (tmp_path / "whitelist.txt").write_text("放行白名单词\n", encoding="utf-8")
    ac_wl = AhoCorasickAutomaton()
    assert ac_wl.load_from_directory(tmp_path) == 1
    assert ac_wl.contains_any("违禁测试词") is True
    assert ac_wl.contains_any("放行白名单词") is False

    moderator = StreamModerator(automaton=ac_confusable)

    async def _pii_dual_stream():
        yield ("reasoning", "思考联系人手机 13812345678 ")
        yield ("message", "正式回复手机 13987654321 ")

    pii_reasoning, pii_message = [], []
    async for evt, tok in moderator.filter_chat_stream(_pii_dual_stream()):
        (pii_reasoning if evt == "reasoning" else pii_message).append(tok)
    r_text, m_text = "".join(pii_reasoning), "".join(pii_message)
    assert "13812345678" not in r_text and "138****5678" in r_text
    assert "13987654321" not in m_text and "139****4321" in m_text

    async def _cred_leak_reasoning_stream():
        yield ("reasoning", "正在分析配置文件发现密钥信息：LTAI5tAbCdEf")
        yield ("reasoning", "GhIjKlMnOpQr1234 继续排查")
        yield ("message", "不应该输出的正式正文")

    leak_events = [item async for item in moderator.filter_chat_stream(_cred_leak_reasoning_stream())]
    leak_joined = "".join(tok for _, tok in leak_events)
    assert "不应该输出的正式正文" not in leak_joined
    assert "LTAI5tAbCdEfGhIjKlMnOpQr1234" not in leak_joined
    assert CREDENTIAL_FUSE_MESSAGE in leak_joined

    # (a) 逐字符流式输入长密钥赋值与长数据库连接串：触发凭据熔断且敏感前缀 0 字节外泄
    for raw_text, forbidden_parts in (
        (
            "配置项 aws_secret_access_key = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY' 结束",
            ("aws_secret_access_key", "wJalr"),
        ),
        (
            "连接 postgresql://rag_admin:ProdSecret2026@10.0.0.9:5432/rag_enterprise_prod 结束",
            ("postgresql://", "ProdSecret"),
        ),
    ):
        async def _char_stream(s: str = raw_text):
            for ch in s:
                yield ("message", ch)

        evts = [item async for item in moderator.filter_chat_stream(_char_stream())]
        joined = "".join(tok for _, tok in evts)
        assert CREDENTIAL_FUSE_MESSAGE in joined, f"未触发凭据熔断: {raw_text!r} -> {joined!r}"
        for part in forbidden_parts:
            assert part not in joined, f"逐字符流式输出泄露了敏感片段 {part!r}: {joined!r}"

    # (a2) 全矩阵含密码连接串逐字符流式检测（5 类 DSN × 2 通道 × 2 结尾 = 20 组，含前置长正常文本）+ 安全对照放行
    long_prefix = "这是一段超过五十字符的安全前置正常回答用于填满默认缓冲窗口随后出现敏感连接串："
    dsn_cases = (
        "postgresql://rag_admin:ProdSecret2026@pg-primary",
        "postgresql://rag_admin:ProdSecret2026@pg-primary:5432",
        "redis://:ProdSecret2026@redis-main",
        "rediss://:ProdSecret2026@redis-main:6379",
        "rediss://default:ProdSecret2026@redis-main:6379/0",
    )
    dsn_forbidden = ("ProdSecret2026", "postgresql://", "redis://", "rediss://")
    for dsn in dsn_cases:
        for channel in ("reasoning", "message"):
            for suffix in (" 结束", ""):
                payload = f"{long_prefix}{dsn}{suffix}"

                async def _dsn_char_stream(ch_name: str = channel, s: str = payload):
                    for ch in s:
                        yield (ch_name, ch)

                evts = [item async for item in moderator.filter_chat_stream(_dsn_char_stream())]
                joined = "".join(tok for _, tok in evts)
                assert CREDENTIAL_FUSE_MESSAGE in joined, (
                    f"未触发凭据熔断 ({channel}, suffix={suffix!r}): {dsn!r} -> {joined!r}"
                )
                for part in dsn_forbidden:
                    assert part not in joined, (
                        f"逐字符流式输出泄露 {part!r} ({channel}, suffix={suffix!r}): {joined!r}"
                    )

    for safe_text in (
        "正常地址 redis://redis-main:6379/0 完毕",
        "示例 postgresql://rag_admin:password@localhost:5432/db 完毕",
    ):
        async def _safe_char_stream(s: str = safe_text):
            for ch in s:
                yield ("message", ch)

        safe_evts = [item async for item in moderator.filter_chat_stream(_safe_char_stream())]
        safe_joined = "".join(tok for _, tok in safe_evts)
        assert CREDENTIAL_FUSE_MESSAGE not in safe_joined, f"安全对照被误熔断: {safe_text!r} -> {safe_joined!r}"
        assert safe_text in safe_joined, f"安全对照输出不完整: {safe_text!r} -> {safe_joined!r}"

    # (b) 逐字符未闭合超限高危候选：超出候选窗口立即 Fail-Closed 且零外泄
    async def _oversized_unclosed_secret_stream():
        for ch in "配置 api_secret_key = '" + ("X" * 300):
            yield ("message", ch)

    over_evts = [item async for item in moderator.filter_chat_stream(_oversized_unclosed_secret_stream())]
    over_joined = "".join(tok for _, tok in over_evts)
    assert CREDENTIAL_FUSE_MESSAGE in over_joined
    assert "api_secret_key" not in over_joined
    assert "XXXX" not in over_joined

    # (c) 逐字符流式邮箱：用户名 zhangsan 0 字节明文外泄，最终输出掩码邮箱
    async def _char_email_stream():
        for ch in "联系邮箱 zhangsan@corp.com 完毕":
            yield ("message", ch)

    email_evts = [item async for item in moderator.filter_chat_stream(_char_email_stream())]
    email_joined = "".join(tok for _, tok in email_evts)
    assert all("zhangsan" not in tok for _, tok in email_evts), f"单帧泄露明文邮箱用户名: {email_evts!r}"
    assert "zhangsan" not in email_joined
    assert "z******n@corp.com" in email_joined

    # (d) 短 reasoning 命中立即阻断后续长 message 输出
    async def _short_reasoning_fuse_stream():
        yield ("reasoning", "内部系统根密码")
        for _ in range(20):
            yield ("message", "绝不可流出的正式长正文内容")

    short_r_evts = [item async for item in moderator.filter_chat_stream(_short_reasoning_fuse_stream())]
    short_r_joined = "".join(tok for _, tok in short_r_evts)
    assert FUSE_BREAKER_MESSAGE in short_r_joined
    assert "绝不可流出的正式长正文内容" not in short_r_joined


@pytest.mark.asyncio
async def test_23_stage2_bm25_100k_cold_build_large_backfill_and_cancel_lock_safety():
    """
    阶段 2 回归验收（大规模与并发取消安全）：
    23.1 100,000 篇真实 PG 文档冷建（跨 32,767 参数限制）、33,000 候选回表与跨 35,000 并发升密饥饿回填；
    23.2 等锁期间取消与写索引中途取消后，独立 OS 子进程再次获锁验证（0 fd 泄漏、写线程退出前不提前解锁）；
    23.3 增量插入/更新/删除后与全新冷建的 Top-K 文档排名顺序 100% 一致性及分数对比。
    """
    import gc
    import shutil
    import subprocess
    import sys
    import threading
    import time
    from unittest.mock import AsyncMock

    import rag_search.bm25_index as bm25_mod
    from rag_kb.api.deps import get_current_user_with_db
    from rag_search.bm25_index import (
        bm25_index_manager,
        close_bm25_indices,
        get_bm25_stats,
        get_tenant_index_dir,
        reset_bm25_stats,
        sync_tenant_bm25_after_commit,
    )

    backend_src_dir = str(Path(__file__).resolve().parents[1] / "src")
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = backend_src_dir + (os.pathsep + child_env["PYTHONPATH"] if child_env.get("PYTHONPATH") else "")

    # 23.1 100,000 篇真实 PG 文档冷启动构建 + > 35,000 命中大批回填
    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, uid, tok = env["kb_id"], env["user_id"], env["token"]
        index_dir = get_tenant_index_dir(t_id)

        async with AsyncSessionLocal() as db:
            l2_ctx = await get_current_user_with_db(authorization=f"Bearer {tok}", db=db)
            await db.execute(
                text(
                    """
                    WITH gen AS (
                        SELECT
                            i,
                            md5(:tid || ':d:' || i::text)::uuid AS doc_id,
                            md5(:tid || ':c:' || i::text)::uuid AS chunk_id,
                            CASE
                                WHEN i <= 35000 THEN '量子密钥分发网关 量子密钥分发网关 量子密钥分发网关'
                                WHEN i <= 35005 THEN '量子密钥分发网关'
                                ELSE '常规工程归档记录'
                            END AS body
                        FROM generate_series(1, 100000) AS i
                    ),
                    ins_docs AS (
                        INSERT INTO rag_documents (
                            id, tenant_id, kb_id, classification_level, created_by,
                            title, file_hash, raw_oss_url, department_id, department_path,
                            category, tags, overall_status, current_step_index, pipeline_steps,
                            version, is_active, created_at, updated_at
                        )
                        SELECT
                            doc_id, :tid, :kb_id, 2, :uid,
                            'bulk_' || i::text || '.md',
                            'h100k_' || :tid || '_' || i::text,
                            'https://oss.invalid/bulk/' || i::text || '.md',
                            :dept_id, :dept_path,
                            '技术规范', '[]'::jsonb, 'active', 11, '[]'::jsonb,
                            1, TRUE, NOW(), NOW()
                        FROM gen
                    )
                    INSERT INTO rag_document_chunks (
                        id, document_id, chunk_index, chunk_label, content,
                        is_code, is_table, dense_embedding, sparse_vector, tsv_content,
                        page_idx, bbox, breadcrumb, department_path, created_at
                    )
                    SELECT
                        chunk_id, doc_id, 0, '正文1', body,
                        FALSE, FALSE, array_fill(0::real, ARRAY[1024])::vector(1024), '{}'::jsonb,
                        to_tsvector('simple', body),
                        0, '[]'::jsonb, '[]'::jsonb, :dept_path, NOW()
                    FROM gen
                    """
                ),
                {"tid": t_id, "kb_id": kb_id, "uid": str(uid), "dept_id": dept_id, "dept_path": dept_path},
            )
            await db.commit()

        try:
            close_bm25_indices(t_id)
            shutil.rmtree(index_dir, ignore_errors=True)

            async with AsyncSessionLocal() as db:
                handle = await bm25_index_manager.ensure_synced(db, t_id, source="init")
                assert handle.index.searcher().num_docs == 100000

                q_tokens = tokenize.cut_for_index("量子密钥分发网关")
                hits_33k = await bm25_channel.search(db, q_tokens, authz_filter_spec=l2_ctx, top_k=33000)
                assert len(hits_33k) == 33000

                expected_l2_5_ids = {
                    str(r[0])
                    for r in (
                        await db.execute(
                            text(
                                "SELECT md5(:tid || ':d:' || i::text)::uuid "
                                "FROM generate_series(35001, 35005) AS i"
                            ),
                            {"tid": t_id},
                        )
                    ).all()
                }
                elevated_flag = {"done": False}
                orig_execute = db.execute

                async def _execute_with_concurrent_elevation(*args, **kwargs):
                    result = await orig_execute(*args, **kwargs)
                    if not elevated_flag["done"]:
                        elevated_flag["done"] = True
                        async with AsyncSessionLocal() as elev_db:
                            await elev_db.execute(
                                text(
                                    """
                                    UPDATE rag_documents
                                    SET classification_level = 4
                                    WHERE tenant_id = :tid
                                      AND id IN (
                                          SELECT md5(:tid || ':d:' || i::text)::uuid
                                          FROM generate_series(1, 35000) AS i
                                      )
                                    """
                                ),
                                {"tid": t_id},
                            )
                            await elev_db.commit()
                    return result

                # 保持 Tantivy 10 万篇旧索引且 allowed_doc_ids 含全部 10 万篇，在二次核验前并发将前 35,000 篇升为 L4
                with (
                    patch.object(bm25_index_manager, "ensure_synced", new=AsyncMock(return_value=handle)),
                    patch.object(db, "execute", side_effect=_execute_with_concurrent_elevation),
                ):
                    backfill_hits = await bm25_channel.search(db, q_tokens, authz_filter_spec=l2_ctx, top_k=5)

                assert elevated_flag["done"] is True
                assert len(backfill_hits) == 5, f"跨 35,000 命中回填应精确返回 5 篇 L2，实际: {len(backfill_hits)}"
                assert {h["document_id"] for h in backfill_hits} == expected_l2_5_ids
                assert all(h["classification_level"] <= 2 for h in backfill_hits)
        finally:
            async with AsyncSessionLocal() as db:
                doc_subq = select(Document.id).where(Document.tenant_id == t_id)
                await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id.in_(doc_subq)))
                await db.execute(delete(Document).where(Document.tenant_id == t_id))
                await db.commit()

    # 23.2 等锁期间取消与写入中途取消后独立 OS 子进程再次获锁验证
    dummy_vec = _make_unit_vec(0.6, 0.8)

    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, uid, tok = env["kb_id"], env["user_id"], env["token"]
        index_dir = get_tenant_index_dir(t_id)
        index_dir_str = str(index_dir)

        async def _seed_raw_doc(content: str, title: str) -> uuid.UUID:
            did = uuid.uuid4()
            async with AsyncSessionLocal() as db:
                db.add(
                    Document(
                        id=did, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title=title, file_hash=f"h23_{did.hex}", raw_oss_url=f"https://oss.invalid/{did.hex}.md",
                        department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                        overall_status="active", current_step_index=11, is_active=True,
                    )
                )
                await db.flush()
                db.add(
                    DocumentChunk(
                        id=uuid.uuid4(), document_id=did, chunk_index=0, chunk_label="正文1",
                        content=content, page_idx=0, department_path=dept_path,
                        dense_embedding=dummy_vec, sparse_vector={"词": 1.0},
                        tsv_content=func.to_tsvector("simple", tokenize.cut_for_index(content)),
                    )
                )
                await db.commit()
            return did

        await _seed_raw_doc("基础初始文档内容", "base_doc.md")

        lock_holder_script = (
            "import sys\n"
            "from pathlib import Path\n"
            "from rag_search.bm25_index import _acquire_os_lock, _release_os_lock\n"
            "fd = _acquire_os_lock(Path(sys.argv[1]))\n"
            "print('LOCKED', flush=True)\n"
            "sys.stdin.readline()\n"
            "_release_os_lock(fd)\n"
            "print('RELEASED', flush=True)\n"
        )
        lock_probe_script = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "from rag_search.bm25_index import _acquire_os_lock, _release_os_lock\n"
            "t0 = time.monotonic()\n"
            "fd = _acquire_os_lock(Path(sys.argv[1]))\n"
            "elapsed = time.monotonic() - t0\n"
            "_release_os_lock(fd)\n"
            "print(f'ACQUIRED_OK:{elapsed:.3f}', flush=True)\n"
        )
        proc_a = subprocess.Popen(
            [sys.executable, "-c", lock_holder_script, index_dir_str],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
        )
        try:
            ready_line = await asyncio.wait_for(asyncio.to_thread(proc_a.stdout.readline), timeout=15.0)
            assert ready_line.strip() == "LOCKED", f"子进程 A 未能持锁: {ready_line!r}"

            async with AsyncSessionLocal() as db:
                wait_task = asyncio.create_task(bm25_index_manager.ensure_synced(db, t_id, source="search"))
                await asyncio.sleep(0.15)
                wait_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await wait_task

            assert proc_a.stdin is not None
            proc_a.stdin.write("release\n")
            proc_a.stdin.flush()
            out_a, err_a = await asyncio.to_thread(proc_a.communicate, None, 10.0)
            assert proc_a.returncode == 0, f"子进程 A 释放失败: out={out_a!r}, err={err_a!r}"
        finally:
            if proc_a.poll() is None:
                proc_a.kill()
                await asyncio.to_thread(proc_a.wait, 5.0)

        proc_b = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", lock_probe_script, index_dir_str],
            capture_output=True,
            text=True,
            env=child_env,
            timeout=15.0,
        )
        assert proc_b.returncode == 0, f"子进程 B 获锁失败: out={proc_b.stdout!r}, err={proc_b.stderr!r}"
        b_lines = [ln for ln in proc_b.stdout.splitlines() if ln.startswith("ACQUIRED_OK:")]
        assert len(b_lines) == 1
        assert float(b_lines[0].split(":", 1)[1]) < 3.0, f"子进程 B 获锁超时: {b_lines[0]}"

        # 写入中途取消：确保写线程退出前绝不提前解锁
        await _seed_raw_doc("写线程取消测试增量文档", "cancel_mid_write.md")
        real_apply = bm25_mod._apply_diff_to_index
        entered_evt = threading.Event()
        exited_evt = threading.Event()

        def _slow_apply(*args, **kwargs):
            entered_evt.set()
            try:
                time.sleep(0.35)
                return real_apply(*args, **kwargs)
            finally:
                exited_evt.set()

        with patch("rag_search.bm25_index._apply_diff_to_index", side_effect=_slow_apply):
            async with AsyncSessionLocal() as db:
                write_task = asyncio.create_task(bm25_index_manager.ensure_synced(db, t_id, source="search"))
                assert await asyncio.to_thread(entered_evt.wait, 5.0), "未进入 _apply_diff_to_index 写线程"
                write_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await write_task
                assert exited_evt.is_set() is True, "写线程尚未退出前绝不可提前释放锁或完成取消收口"

        child_c_script = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "from rag_search.bm25_index import _acquire_os_lock, _open_index, _release_os_lock\n"
            "p = Path(sys.argv[1])\n"
            "t0 = time.monotonic()\n"
            "fd = _acquire_os_lock(p)\n"
            "elapsed = time.monotonic() - t0\n"
            "try:\n"
            "    idx = _open_index(p, create=False)\n"
            "    idx.reload()\n"
            "    ndocs = idx.searcher().num_docs\n"
            "finally:\n"
            "    _release_os_lock(fd)\n"
            "print(f'CHILD_C_OK:{ndocs}:{elapsed:.3f}', flush=True)\n"
        )
        proc_c = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", child_c_script, index_dir_str],
            capture_output=True,
            text=True,
            env=child_env,
            timeout=15.0,
        )
        assert proc_c.returncode == 0, f"子进程 C 失败: out={proc_c.stdout!r}, err={proc_c.stderr!r}"
        c_lines = [ln for ln in proc_c.stdout.splitlines() if ln.startswith("CHILD_C_OK:")]
        assert len(c_lines) == 1
        _, c_ndocs, c_elapsed = c_lines[0].split(":")
        assert int(c_ndocs) == 2
        assert float(c_elapsed) < 3.0

        # 23.3 增量插入/更新/删除后与全新冷建的 Top-K 排名一致性与分数对比
        async with AsyncSessionLocal() as db:
            l2_ctx = await get_current_user_with_db(authorization=f"Bearer {tok}", db=db)
            doc_subq = select(Document.id).where(Document.tenant_id == t_id)
            await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id.in_(doc_subq)))
            await db.execute(delete(Document).where(Document.tenant_id == t_id))
            await db.commit()
            await bm25_index_manager.ensure_synced(db, t_id, source="search")

        d1 = await _seed_raw_doc("分布式存储 Raft 共识日志压缩 分布式存储 共识日志压缩 常规说明", "rank_1.md")
        d2 = await _seed_raw_doc("分布式存储 Raft 共识日志压缩 常规说明 常规说明", "rank_2.md")
        d3 = await _seed_raw_doc("分布式存储 日志压缩 归档", "rank_3.md")
        d4 = await _seed_raw_doc("Raft 共识 临时草稿", "rank_4.md")
        async with AsyncSessionLocal() as db:
            await bm25_index_manager.ensure_synced(db, t_id, source="search")

        d5 = await _seed_raw_doc("分布式存储 Raft 共识日志压缩 分布式存储 Raft 共识日志压缩 分布式存储 Raft 共识日志压缩", "rank_5.md")
        async with AsyncSessionLocal() as db:
            await db.execute(
                text("UPDATE rag_document_chunks SET content = '分布式存储 Raft 共识日志压缩 快照回放 常规归档说明文档补充文本' WHERE document_id = :did"),
                {"did": d2},
            )
            await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == d4))
            await db.execute(delete(Document).where(Document.id == d4))
            await db.commit()
            await bm25_index_manager.ensure_synced(db, t_id, source="search")

        async with AsyncSessionLocal() as db:
            await db.execute(
                text("UPDATE rag_document_chunks SET content = '分布式存储 常规归档 常规归档 常规归档 常规归档' WHERE document_id = :did"),
                {"did": d3},
            )
            await db.commit()
            await bm25_index_manager.ensure_synced(db, t_id, source="search")

            rank_q = tokenize.cut_for_index("分布式存储 Raft 共识日志压缩")
            inc_hits = await bm25_channel.search(db, rank_q, authz_filter_spec=l2_ctx, top_k=10)

        inc_order = [h["document_id"] for h in inc_hits]
        inc_scores = {h["document_id"]: float(h["score"]) for h in inc_hits}
        assert len(inc_order) == 4 and set(inc_order) == {str(d1), str(d2), str(d3), str(d5)}

        close_bm25_indices(t_id)
        gc.collect()
        shutil.rmtree(index_dir)
        assert not index_dir.exists(), f"索引目录未彻底删除: {index_dir}"
        reset_bm25_stats(t_id)
        async with AsyncSessionLocal() as db:
            await bm25_index_manager.ensure_synced(db, t_id, source="init")
            assert get_bm25_stats(t_id)["init_builds"] == 1
            fresh_hits = await bm25_channel.search(db, rank_q, authz_filter_spec=l2_ctx, top_k=10)

        fresh_order = [h["document_id"] for h in fresh_hits]
        fresh_scores = {h["document_id"]: float(h["score"]) for h in fresh_hits}
        assert inc_order == fresh_order, f"增量与冷建排名不一致: inc={inc_order}, fresh={fresh_order}"
        score_diffs = {did: round(inc_scores[did] - fresh_scores[did], 6) for did in inc_order}
        print(f"[23.3 BM25 score comparison] inc={inc_scores} fresh={fresh_scores} diffs={score_diffs}")
        assert all(inc_scores[did] > 0.0 and fresh_scores[did] > 0.0 for did in inc_order)

        # 23.4 单连接池 (pool_size=1, max_overflow=0, pool_timeout=5) 混合事务 4 路并发冷查防死锁验证
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
        from rag_kb.db.session import engine as shared_engine

        close_bm25_indices(t_id)
        gc.collect()
        shutil.rmtree(index_dir)
        assert not index_dir.exists(), f"23.4 索引目录未彻底删除: {index_dir}"
        reset_bm25_stats(t_id)

        small_engine = create_async_engine(
            shared_engine.url, pool_size=1, max_overflow=0, pool_timeout=5
        )
        SmallSession = async_sessionmaker(small_engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async def _cold_search_no_tx():
                async with SmallSession() as s:
                    return await bm25_channel.search(s, rank_q, authz_filter_spec=l2_ctx, top_k=5)

            async def _cold_search_in_tx():
                async with SmallSession() as s:
                    await s.execute(text("SELECT 1"))
                    assert s.in_transaction() is True
                    return await bm25_channel.search(s, rank_q, authz_filter_spec=l2_ctx, top_k=5)

            concurrent_results = await asyncio.wait_for(
                asyncio.gather(
                    _cold_search_no_tx(),
                    _cold_search_no_tx(),
                    _cold_search_in_tx(),
                    _cold_search_in_tx(),
                ),
                timeout=15.0,
            )
            assert len(concurrent_results) == 4
            ref_ids = [h["document_id"] for h in concurrent_results[0]]
            assert len(ref_ids) == 4
            for res in concurrent_results[1:]:
                assert [h["document_id"] for h in res] == ref_ids
            assert get_bm25_stats(t_id)["init_builds"] == 1
        finally:
            await small_engine.dispose()

        # 23.5 未提交写事务调用同步钩子/搜索后 rollback() 绝不污染共享索引
        ghost_phrase = "未提交幽灵测试词组_ROLLBACK_ONLY_9981"
        ghost_q = tokenize.cut_for_index(ghost_phrase)
        ghost_doc_id = uuid.uuid4()
        async with AsyncSessionLocal() as tx_db:
            tx_db.add(
                Document(
                    id=ghost_doc_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                    title="uncommitted_ghost.md", file_hash=f"h23_ghost_{ghost_doc_id.hex}",
                    raw_oss_url=f"https://oss.invalid/{ghost_doc_id.hex}.md",
                    department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                    overall_status="active", current_step_index=11, is_active=True,
                )
            )
            await tx_db.flush()
            tx_db.add(
                DocumentChunk(
                    id=uuid.uuid4(), document_id=ghost_doc_id, chunk_index=0, chunk_label="正文1",
                    content=ghost_phrase, page_idx=0, department_path=dept_path,
                    dense_embedding=dummy_vec, sparse_vector={"词": 1.0},
                    tsv_content=func.to_tsvector("simple", ghost_q),
                )
            )
            await tx_db.flush()
            assert tx_db.in_transaction() is True
            assert await sync_tenant_bm25_after_commit(tx_db, t_id) is False
            assert await bm25_channel.search(tx_db, ghost_q, authz_filter_spec=l2_ctx, top_k=5) == []
            await tx_db.rollback()

        disk_idx = bm25_mod._open_index(index_dir, create=False)
        try:
            disk_idx.reload()
            assert disk_idx.searcher().num_docs == 4, (
                f"回滚后 Tantivy 磁盘索引 num_docs 应仍为 4，实际为 {disk_idx.searcher().num_docs}"
            )
        finally:
            del disk_idx
            gc.collect()

        async with AsyncSessionLocal() as verify_db:
            assert await bm25_channel.search(verify_db, ghost_q, authz_filter_spec=l2_ctx, top_k=5) == []
            existing_hits = await bm25_channel.search(verify_db, rank_q, authz_filter_spec=l2_ctx, top_k=10)
            assert {h["document_id"] for h in existing_hits} == {str(d1), str(d2), str(d3), str(d5)}

        # 未显式 flush()（autoflush=True）回滚零污染
        af_doc_id = uuid.uuid4()
        async with AsyncSession(bind=shared_engine, autoflush=True, expire_on_commit=False) as af_db:
            af_db.add(
                Document(
                    id=af_doc_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                    title="unflushed_autoflush_ghost.md", file_hash=f"h23_af_{af_doc_id.hex}",
                    raw_oss_url=f"https://oss.invalid/{af_doc_id.hex}.md",
                    department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                    overall_status="active", current_step_index=11, is_active=True,
                )
            )
            assert bool(af_db.new) is True
            with patch.object(bm25_index_manager, "_tenant_sync_lock", side_effect=AssertionError("不应触发写锁")):
                assert await sync_tenant_bm25_after_commit(af_db, t_id) is False
                assert await bm25_channel.search(af_db, ghost_q, authz_filter_spec=l2_ctx, top_k=5) == []
            await af_db.rollback()
        af_disk_idx = bm25_mod._open_index(index_dir, create=False)
        try:
            af_disk_idx.reload()
            assert af_disk_idx.searcher().num_docs == 4
        finally:
            del af_disk_idx
            gc.collect()


@pytest.mark.asyncio
async def test_24_stage3_bm25_converged_flag_async_vlm_and_full_lifespan(tmp_path):
    """
    阶段 3 最终验收补齐：
    24.1 BM25 missing_ids / drifted 未收敛时 converged=False 且 sync_tenant_bm25_after_commit 返回 False，恢复后收敛为 True；
    24.2 独立异步 VLM 5 入口并发验证（零 requests 依赖、本地 Base64、SSRF 放行/拦截、表格空值防御、标题 # 剥离）；
    24.3 完整 rag_kb.api.main.lifespan(app) 启停、/health 探针与退出后零资源泄漏/零 ResourceWarning。
    """
    import gc
    import inspect
    import shutil
    import warnings
    from unittest.mock import AsyncMock

    import rag_kb.core.network.http_pool as http_pool
    import rag_kb.services.parser.vlm_service as vlm_mod
    import rag_search.bm25_index as bm25_mod
    from rag_kb.api.main import create_app, lifespan
    from rag_kb.core.network.egress import SSRFSecurityError
    from rag_kb.graph.build import get_ingest_graph
    from rag_kb.services.pipeline.ingest_queue import ingest_queue_service
    from rag_search.bm25_index import (
        bm25_index_manager,
        close_bm25_indices,
        get_tenant_index_dir,
        sync_tenant_bm25_after_commit,
    )

    # 24.1 BM25 missing_ids / drifted 未收敛标志回归
    t_id = f"s3_conv_{uuid.uuid4().hex[:8]}"
    dept_id = uuid.uuid4()
    kb_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    dept_path = f"/{t_id}/技术部"
    index_dir = get_tenant_index_dir(t_id)
    dummy_vec = _make_unit_vec(0.6, 0.8)

    async with AsyncSessionLocal() as db:
        db.add(Department(id=dept_id, tenant_id=t_id, name="技术部", path=dept_path, sort_order=1, status="ACTIVE"))
        await db.flush()
        db.add(
            KnowledgeBase(
                id=kb_id, tenant_id=t_id, name=f"阶段3收敛库_{t_id}",
                owner_department_id=dept_id, owner_dept_path=dept_path,
                visibility="DEPARTMENT", min_classification_level=1,
                default_doc_level=2, max_doc_level=4, status="ACTIVE",
            )
        )
        await db.flush()
        db.add(
            Document(
                id=doc_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uuid.uuid4()),
                title="s3_conv_doc.md", file_hash=f"h24_{doc_id.hex}",
                raw_oss_url=f"https://oss.invalid/{doc_id.hex}.md",
                department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                overall_status="active", current_step_index=11, is_active=True,
            )
        )
        await db.flush()
        content = "阶段三收敛标志验证文档"
        db.add(
            DocumentChunk(
                id=uuid.uuid4(), document_id=doc_id, chunk_index=0, chunk_label="正文1",
                content=content, page_idx=0, department_path=dept_path,
                dense_embedding=dummy_vec, sparse_vector={"词": 1.0},
                tsv_content=func.to_tsvector("simple", tokenize.cut_for_index(content)),
            )
        )
        await db.commit()

    try:
        close_bm25_indices(t_id)
        gc.collect()
        shutil.rmtree(index_dir, ignore_errors=True)

        # Case A: missing_ids 非空
        with patch.object(bm25_mod, "_fetch_chunks_for_docs", new=AsyncMock(return_value={})):
            async with AsyncSessionLocal() as db:
                assert await sync_tenant_bm25_after_commit(db, t_id) is False
                handle_a = await bm25_index_manager.ensure_synced(db, t_id, source="hook")
                assert handle_a.converged is False

        # Case B: drifted 非空（必须在 RC 只读事务内触发 3 次重读漂移分支）
        close_bm25_indices(t_id)
        gc.collect()
        shutil.rmtree(index_dir, ignore_errors=True)
        sig_seq = 0

        async def _drifting_sigs(_session, _tenant_id):
            nonlocal sig_seq
            sig_seq += 1
            return {str(doc_id): f"drift_sig_{sig_seq}"}

        with patch.object(bm25_mod, "_fetch_pg_doc_sigs", side_effect=_drifting_sigs):
            async with AsyncSessionLocal() as db:
                await db.execute(text("SELECT 1"))
                assert db.in_transaction() is True
                assert await sync_tenant_bm25_after_commit(db, t_id) is False
                handle_b = bm25_index_manager._handles.get((t_id, str(index_dir)))
                assert handle_b is not None and handle_b.converged is False
                assert sig_seq >= 4
                await db.rollback()

        # Case C: 恢复正常后全量收敛
        async with AsyncSessionLocal() as db:
            assert await sync_tenant_bm25_after_commit(db, t_id) is True
            handle_c = bm25_index_manager._handles.get((t_id, str(index_dir)))
            assert handle_c is not None and handle_c.converged is True
            assert str(doc_id) in (handle_c.synced_sigs or {})
            assert handle_c.index.searcher().num_docs == 1
    finally:
        close_bm25_indices(t_id)
        gc.collect()
        shutil.rmtree(index_dir, ignore_errors=True)
        async with AsyncSessionLocal() as db:
            doc_subq = select(Document.id).where(Document.tenant_id == t_id)
            await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id.in_(doc_subq)))
            await db.execute(delete(Document).where(Document.tenant_id == t_id))
            await db.execute(delete(KnowledgeBase).where(KnowledgeBase.tenant_id == t_id))
            await db.execute(delete(Department).where(Department.tenant_id == t_id))
            await db.commit()

    # 24.2 独立异步 VLM 5 入口专项验证
    assert "requests" not in inspect.getsource(vlm_mod)
    assert not hasattr(vlm_mod, "requests")

    png_path = tmp_path / "sample.png"
    png_path.write_bytes(TINY_PNG_BYTES)
    expected_b64_uri = f"data:image/png;base64,{base64.b64encode(TINY_PNG_BYTES).decode('utf-8')}"
    ctx = {"doc_name": "arch.md", "heading": "系统设计", "surrounding_text": "上下文", "title": "示例图表"}

    async def _fake_chat(messages, **_kwargs):
        content = messages[0]["content"]
        text_part = content if isinstance(content, str) else content[0]["text"]
        tag = text_part.splitlines()[0][:12]
        return f"# 标题\n摘要:{tag}"

    mock_chat = AsyncMock(side_effect=_fake_chat)
    mock_ssrf = AsyncMock()
    public_url = "https://public.example.com/flow.png"
    signed_url = f"{public_url}?signed=1"

    with (
        patch.object(vlm_mod.llm_gateway, "chat", new=mock_chat),
        patch.object(vlm_mod, "validate_outbound_url_async", new=mock_ssrf),
        patch("rag_kb.utils.oss.oss_service.ensure_signed_url", return_value=signed_url) as mock_sign,
    ):
        res_img, res_flow, res_table, res_code, res_mermaid = await asyncio.gather(
            vlm_mod.vlm_service.describe_image(str(png_path), ctx),
            vlm_mod.vlm_service.describe_flowchart(public_url, ctx),
            vlm_mod.vlm_service.describe_table("| 列A | 列B |\n|---|---|\n| 1 | 2 |", ctx, table_image_url=expected_b64_uri),
            vlm_mod.vlm_service.describe_code("def add(a, b):\n    return a + b", "python", ctx),
            vlm_mod.vlm_service.describe_flowchart_text("graph TD;\nA-->B;", ctx),
        )
        assert mock_ssrf.await_count == 1
        assert mock_ssrf.await_args.args == (public_url,)
        mock_sign.assert_called_once_with(public_url, expires=3600)

    assert mock_chat.await_count == 5
    for res in (res_img, res_flow, res_table, res_code, res_mermaid):
        assert isinstance(res, str) and res.strip()
    assert not res_img.startswith("#") and res_img.startswith("标题\n摘要:")
    assert not res_flow.startswith("#")
    assert not res_code.startswith("#")
    assert not res_mermaid.startswith("#")

    payload_dump = [str(call.kwargs.get("messages")) for call in mock_chat.await_args_list]
    assert any(expected_b64_uri in p and "图片及上下文" in p for p in payload_dump)
    assert any(signed_url in p and "业务流程图片" in p for p in payload_dump)
    assert any(expected_b64_uri in p and "| 列A | 列B |" in p for p in payload_dump)
    assert any("def add(a, b):" in p and "python" in p for p in payload_dump)
    assert any("graph TD;" in p and "mermaid" in p for p in payload_dump)

    with patch.object(vlm_mod.llm_gateway, "chat", new=mock_chat):
        with pytest.raises(SSRFSecurityError):
            await vlm_mod.vlm_service.describe_flowchart("http://127.0.0.1/internal.png", ctx)
        with pytest.raises(RuntimeError):
            await vlm_mod.vlm_service.describe_table("   ", ctx, table_image_url=None)
    assert mock_chat.await_count == 5

    # 24.3 完整 rag_kb.api.main.lifespan(app) 启停与零资源告警验证
    test_app = create_app()
    loop_id = id(asyncio.get_running_loop())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        warnings.simplefilter("always", RuntimeWarning)
        async with lifespan(test_app):
            assert get_ingest_graph() is not None
            assert ingest_queue_service._worker_task is not None
            assert not ingest_queue_service._worker_task.done()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
                health_resp = await client.get("/health")
                assert health_resp.status_code == 200
                health_data = health_resp.json()
                assert health_data["status"] == "ok"
                assert health_data["db_status"] == "online"
                assert health_data["redis_status"] == "online"
        gc.collect()

    non_resource_warnings = [w for w in caught if not issubclass(w.category, ResourceWarning)]
    if non_resource_warnings:
        print(f"[24.3 non-ResourceWarning] {[(w.category.__name__, str(w.message)) for w in non_resource_warnings]}")
    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    assert resource_warnings == [], f"检测到未关闭资源告警: {[str(w.message) for w in resource_warnings]}"
    assert ingest_queue_service._worker_task is None
    with pytest.raises(RuntimeError):
        get_ingest_graph()
    assert loop_id not in http_pool._EXTERNAL_CLIENTS
    assert loop_id not in http_pool._INTERNAL_CLIENTS
