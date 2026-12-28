"""任务三（BM25 迁移至 PostgreSQL + ParadeDB pg_search）真库回归、并发一致性与性能测试。"""

import asyncio
import importlib.util
import math
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError

from rag_kb.api.deps import get_current_user_with_db
from rag_kb.db.models import (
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
from rag_kb.db import session as session_mod
from rag_kb.db.session import AsyncSessionLocal, init_db
from rag_kb.graph.edges import can_safely_jump_to_step
from rag_kb.utils import tokenize
from rag_search.channels import bm25 as bm25_channel
from rag_search.channels.base import build_chunk_projection_stmt
from test_step13_multidim_kb_authz import _stage1_ephemeral_env

pytestmark = pytest.mark.usefixtures("local_rsa_jwt_env")

_UNIT_VEC = [0.6, 0.8] + [0.0] * 1022


async def _cleanup_tenant(tenant_id: str) -> None:
    async with AsyncSessionLocal() as db:
        doc_subq = select(Document.id).where(Document.tenant_id == tenant_id)
        await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id.in_(doc_subq)))
        await db.execute(delete(KbGrant).where(KbGrant.tenant_id == tenant_id))
        await db.execute(delete(Document).where(Document.tenant_id == tenant_id))
        await db.execute(delete(KnowledgeBase).where(KnowledgeBase.tenant_id == tenant_id))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.tenant_id == tenant_id))
        await db.execute(delete(UserDepartment).where(UserDepartment.tenant_id == tenant_id))
        await db.execute(delete(SysUser).where(SysUser.tenant_id == tenant_id))
        await db.execute(delete(Role).where(Role.tenant_id == tenant_id))
        await db.execute(delete(Position).where(Position.tenant_id == tenant_id))
        await db.execute(delete(Department).where(Department.tenant_id == tenant_id))
        await db.execute(delete(TenantPolicyEpoch).where(TenantPolicyEpoch.tenant_id == tenant_id))
        await db.commit()


def _make_doc(
    *,
    doc_id: uuid.UUID,
    tenant_id: str,
    kb_id: uuid.UUID,
    dept_id: uuid.UUID,
    dept_path: str,
    title: str,
    level: int = 2,
    category: str = "技术规范",
    tags: List[str] | None = None,
    overall_status: str = "active",
    is_active: bool = True,
    created_by: str = "test",
) -> Document:
    return Document(
        id=doc_id,
        tenant_id=tenant_id,
        kb_id=kb_id,
        classification_level=level,
        created_by=created_by,
        title=title,
        file_hash=f"t3_{doc_id.hex}",
        raw_oss_url=f"https://oss.invalid/{doc_id.hex}.md",
        department_id=dept_id,
        department_path=dept_path,
        category=category,
        tags=tags or [],
        overall_status=overall_status,
        current_step_index=11 if is_active else 1,
        is_active=is_active,
    )


def _make_chunk(
    *,
    chunk_id: uuid.UUID | None = None,
    doc_id: uuid.UUID,
    dept_path: str,
    content: str,
    chunk_index: int = 0,
) -> DocumentChunk:
    return DocumentChunk(
        id=chunk_id or uuid.uuid4(),
        document_id=doc_id,
        chunk_index=chunk_index,
        chunk_label=f"sec_{chunk_index}",
        content=content,
        page_idx=0,
        department_path=dept_path,
        dense_embedding=_UNIT_VEC,
        sparse_vector={"词": 1.0},
    )


@pytest.mark.asyncio
async def test_01_pg_search_migration_idempotent_no_tantivy_and_explain_plan():
    assert importlib.util.find_spec("rag_search.bm25_index") is None
    bm25_src = (Path(__file__).resolve().parents[1] / "src" / "rag_search" / "channels" / "bm25.py").read_text(encoding="utf-8")
    assert "tantivy" not in bm25_src.lower()

    # 校验手写 SQL 拆分器已移除，改为驱动原生多语句执行
    assert not hasattr(session_mod, "_split_sql_statements")
    # 校验 bm25_text 已标记 deferred=True，普通 select(DocumentChunk) 不回传拼接全文
    assert "rag_document_chunks.bm25_text" not in str(select(DocumentChunk).compile())
    # 校验旧 FTS 分词入口已移除，稀疏向量提取仍正常工作
    assert not hasattr(tokenize, "cut_for_index")
    sp_vec = tokenize.extract_sparse_vector("分布式事务")
    assert sp_vec and math.isclose(sum(v * v for v in sp_vec.values()), 1.0, rel_tol=1e-4)
    # 校验无 tsv_strings 时断点恢复可仅凭 raw_chunks/dense_embeddings/sparse_vectors 安全跳转第 11 步
    assert can_safely_jump_to_step(
        {"raw_chunks": ["c"], "dense_embeddings": [_UNIT_VEC], "sparse_vectors": [{"词": 1.0}]},
        11,
    ) is True

    # 幂等执行两次 init_db()，并验证常规重启对四张业务表零写入冲突锁（不阻塞 ROW EXCLUSIVE 事务）
    await init_db()
    async with AsyncSessionLocal() as lock_db:
        await lock_db.execute(text("LOCK TABLE rag_document_chunks, rag_documents, knowledge_bases, kb_grants IN ROW EXCLUSIVE MODE;"))
        await asyncio.wait_for(init_db(), timeout=3.0)
        await lock_db.rollback()

    async with AsyncSessionLocal() as db:
        ext_ver = (await db.execute(text("SELECT extversion FROM pg_extension WHERE extname = 'pg_search'"))).scalar_one_or_none()
        assert ext_ver is not None, "pg_search 扩展必须已安装"

        tsv_col = (await db.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'rag_document_chunks' AND column_name = 'tsv_content'"
        ))).scalar_one_or_none()
        assert tsv_col is None, "tsv_content 旧列必须已移除"

        gin_idx = (await db.execute(text(
            "SELECT indexname FROM pg_indexes "
            "WHERE tablename = 'rag_document_chunks' AND indexname = 'idx_chunks_gin_tsv'"
        ))).scalar_one_or_none()
        assert gin_idx is None, "idx_chunks_gin_tsv 旧索引必须已移除"

        idx_def = (await db.execute(text(
            "SELECT indexdef FROM pg_indexes WHERE tablename = 'rag_document_chunks' AND indexname = 'idx_chunks_bm25'"
        ))).scalar_one_or_none()
        assert idx_def is not None and "paradedb" in idx_def.lower() and "jieba" in idx_def.lower(), idx_def

        triggers = set((await db.execute(text(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE 'trg_%_sync_bm25_text'"
        ))).scalars().all())
        assert triggers == {"trg_chunks_sync_bm25_text", "trg_docs_sync_bm25_text", "trg_kb_sync_bm25_text"}

    async with _stage1_ephemeral_env() as env:
        async with AsyncSessionLocal() as db:
            ctx = await get_current_user_with_db(authorization=f"Bearer {env['token']}", db=db)
            score_col = func.pdb.score(DocumentChunk.id)
            stmt = (
                build_chunk_projection_stmt(score_col.label("bm25_score"), authz_filter_spec=ctx)
                .where(DocumentChunk.bm25_text.op("|||")("分布式事务"))
                .order_by(score_col.desc(), DocumentChunk.id.asc())
                .limit(10)
            )
            compiled = stmt.compile(
                dialect=db.bind.dialect,
                compile_kwargs={"literal_binds": True},
            )
            plan_rows = (await db.execute(text(f"EXPLAIN {compiled}"))).scalars().all()
            plan_text = "\n".join(plan_rows)
            print(f"\n[Task3 EXPLAIN]\npg_search={ext_ver}\n{idx_def}\n{plan_text}")
            assert "ParadeDB" in plan_text and "idx_chunks_bm25" in plan_text, plan_text


@pytest.mark.asyncio
async def test_02_pg_search_bm25_authz_isolation_and_starvation_fill():
    # Fail-Closed：空查询与非空查询缺少权限上下文均必须立即抛 ValueError
    async with AsyncSessionLocal() as db:
        for q in ("", "   ", "分布式事务"):
            with pytest.raises(ValueError):
                await bm25_channel.search(db, q, authz_filter_spec=None, top_k=5)

    other_tenant = f"t3_other_{uuid.uuid4().hex[:8]}"
    async with _stage1_ephemeral_env() as env:
        t_id, dept_a_id, dept_a_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_a_id, uid, tok = env["kb_id"], env["user_id"], env["token"]

        pub_dept_id, dept_b_id = uuid.uuid4(), uuid.uuid4()
        pub_kb_id, kb_b_id, rest_kb_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        pub_dept_path = f"/{t_id}/public"
        dept_b_path = f"/{t_id}/财务部"

        doc_pub_id = uuid.uuid4()
        doc_a_l2_id = uuid.uuid4()
        doc_a_l3_id = uuid.uuid4()
        doc_a_arch_id = uuid.uuid4()
        doc_a_inact_id = uuid.uuid4()
        doc_b_l2_id = uuid.uuid4()
        doc_rest_l2_id = uuid.uuid4()
        l2_starv_ids = [uuid.uuid4() for _ in range(3)]
        l4_starv_ids = [uuid.uuid4() for _ in range(15)]

        other_dept_id, other_kb_id, other_doc_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        other_dept_path = f"/{other_tenant}/技术部"

        token_phrase = "鲲鹏独享凭证"
        starv_phrase = "零信任微隔离网关密钥轮换策略"

        try:
            async with AsyncSessionLocal() as db:
                db.add_all([
                    Department(id=pub_dept_id, tenant_id=t_id, name="公共", path=pub_dept_path, sort_order=1, status="ACTIVE"),
                    Department(id=dept_b_id, tenant_id=t_id, name="财务部", path=dept_b_path, sort_order=2, status="ACTIVE"),
                ])
                await db.flush()
                db.add_all([
                    KnowledgeBase(
                        id=pub_kb_id, tenant_id=t_id, name="公共全员库", owner_department_id=pub_dept_id,
                        owner_dept_path=pub_dept_path, visibility="PUBLIC",
                        min_classification_level=1, default_doc_level=1, max_doc_level=1, status="ACTIVE",
                    ),
                    KnowledgeBase(
                        id=kb_b_id, tenant_id=t_id, name="财务部专库", owner_department_id=dept_b_id,
                        owner_dept_path=dept_b_path, visibility="DEPARTMENT",
                        min_classification_level=1, default_doc_level=2, max_doc_level=4, status="ACTIVE",
                    ),
                    KnowledgeBase(
                        id=rest_kb_id, tenant_id=t_id, name="受限特批库", owner_department_id=dept_b_id,
                        owner_dept_path=dept_b_path, visibility="RESTRICTED",
                        min_classification_level=1, default_doc_level=2, max_doc_level=4, status="ACTIVE",
                    ),
                ])
                await db.flush()
                db.add(KbGrant(
                    id=uuid.uuid4(), tenant_id=t_id, kb_id=rest_kb_id,
                    subject_type="USER", subject_id=str(uid), action="kb:retrieve", effect="ALLOW",
                ))
                db.add_all([
                    _make_doc(doc_id=doc_pub_id, tenant_id=t_id, kb_id=pub_kb_id, dept_id=pub_dept_id, dept_path=pub_dept_path, title="pub.md", level=1, category="制度公告", tags=["全员"]),
                    _make_doc(doc_id=doc_a_l2_id, tenant_id=t_id, kb_id=kb_a_id, dept_id=dept_a_id, dept_path=dept_a_path, title="a_l2.md", level=2, category="技术规范", tags=["核心", "研发"]),
                    _make_doc(doc_id=doc_a_l3_id, tenant_id=t_id, kb_id=kb_a_id, dept_id=dept_a_id, dept_path=dept_a_path, title="a_l3.md", level=3, category="技术规范", tags=["核心"]),
                    _make_doc(doc_id=doc_a_arch_id, tenant_id=t_id, kb_id=kb_a_id, dept_id=dept_a_id, dept_path=dept_a_path, title="a_arch.md", level=2, overall_status="archived", is_active=False),
                    _make_doc(doc_id=doc_a_inact_id, tenant_id=t_id, kb_id=kb_a_id, dept_id=dept_a_id, dept_path=dept_a_path, title="a_inact.md", level=2, overall_status="active", is_active=False),
                    _make_doc(doc_id=doc_b_l2_id, tenant_id=t_id, kb_id=kb_b_id, dept_id=dept_b_id, dept_path=dept_b_path, title="b_l2.md", level=2),
                    _make_doc(doc_id=doc_rest_l2_id, tenant_id=t_id, kb_id=rest_kb_id, dept_id=dept_b_id, dept_path=dept_b_path, title="rest_l2.md", level=2, category="专项", tags=["特批"]),
                ])
                for did in l2_starv_ids:
                    db.add(_make_doc(doc_id=did, tenant_id=t_id, kb_id=kb_a_id, dept_id=dept_a_id, dept_path=dept_a_path, title=f"l2_{did.hex[:6]}.md", level=2))
                for did in l4_starv_ids:
                    db.add(_make_doc(doc_id=did, tenant_id=t_id, kb_id=kb_a_id, dept_id=dept_a_id, dept_path=dept_a_path, title=f"l4_{did.hex[:6]}.md", level=4))
                await db.flush()
                for did, dpath in (
                    (doc_pub_id, pub_dept_path),
                    (doc_a_l2_id, dept_a_path),
                    (doc_a_l3_id, dept_a_path),
                    (doc_a_arch_id, dept_a_path),
                    (doc_a_inact_id, dept_a_path),
                    (doc_b_l2_id, dept_b_path),
                    (doc_rest_l2_id, dept_b_path),
                ):
                    db.add(_make_chunk(doc_id=did, dept_path=dpath, content=f"{token_phrase} 文档内容"))
                for did in l2_starv_ids:
                    db.add(_make_chunk(doc_id=did, dept_path=dept_a_path, content=starv_phrase))
                for did in l4_starv_ids:
                    db.add(_make_chunk(doc_id=did, dept_path=dept_a_path, content=f"{starv_phrase} {starv_phrase} {starv_phrase}"))

                # 跨租户文档
                db.add(TenantPolicyEpoch(tenant_id=other_tenant, policy_epoch=1))
                db.add(Department(id=other_dept_id, tenant_id=other_tenant, name="技术部", path=other_dept_path, sort_order=1, status="ACTIVE"))
                await db.flush()
                db.add(KnowledgeBase(
                    id=other_kb_id, tenant_id=other_tenant, name="他租户库", owner_department_id=other_dept_id,
                    owner_dept_path=other_dept_path, visibility="PUBLIC",
                    min_classification_level=1, default_doc_level=1, max_doc_level=1, status="ACTIVE",
                ))
                await db.flush()
                db.add(_make_doc(doc_id=other_doc_id, tenant_id=other_tenant, kb_id=other_kb_id, dept_id=other_dept_id, dept_path=other_dept_path, title="other.md", level=1))
                await db.flush()
                db.add(_make_chunk(doc_id=other_doc_id, dept_path=other_dept_path, content=token_phrase))
                await db.commit()

                ctx = await get_current_user_with_db(authorization=f"Bearer {tok}", db=db)

                # 基础权限隔离：PUBLIC L1 + 部门 A L2 + ALLOW 受限库 L2
                hits = await bm25_channel.search(db, token_phrase, authz_filter_spec=ctx, top_k=20)
                hit_ids = {h["document_id"] for h in hits}
                assert hit_ids == {str(doc_pub_id), str(doc_a_l2_id), str(doc_rest_l2_id)}, hit_ids

                # kb_ids / category_scope / tags_scope 过滤
                kb_scoped = await bm25_channel.search(db, token_phrase, authz_filter_spec=ctx, kb_ids=[kb_a_id], top_k=10)
                assert {h["document_id"] for h in kb_scoped} == {str(doc_a_l2_id)}
                cat_scoped = await bm25_channel.search(db, token_phrase, authz_filter_spec=ctx, category_scope="制度公告", top_k=10)
                assert {h["document_id"] for h in cat_scoped} == {str(doc_pub_id)}
                tag_scoped = await bm25_channel.search(db, token_phrase, authz_filter_spec=ctx, tags_scope=["研发"], top_k=10)
                assert {h["document_id"] for h in tag_scoped} == {str(doc_a_l2_id)}

                # 高密饥饿回填：15 条高词频 L4 + 3 条 L2，L2 用户 top_k=3 必须满额命中 3 条 L2 且 0 条 L4
                starv_hits = await bm25_channel.search(db, starv_phrase, authz_filter_spec=ctx, top_k=3)
                assert {h["document_id"] for h in starv_hits} == {str(i) for i in l2_starv_ids}

                # DENY 覆盖 ALLOW：受限库添加 DENY 后立即不可见
                db.add(KbGrant(
                    id=uuid.uuid4(), tenant_id=t_id, kb_id=rest_kb_id,
                    subject_type="USER", subject_id=str(uid), action="kb:retrieve", effect="DENY",
                ))
                await db.commit()
                deny_hits = await bm25_channel.search(db, token_phrase, authz_filter_spec=ctx, top_k=20)
                assert {h["document_id"] for h in deny_hits} == {str(doc_pub_id), str(doc_a_l2_id)}
        finally:
            async with AsyncSessionLocal() as db:
                extra_kbs = (pub_kb_id, kb_b_id, rest_kb_id)
                extra_docs = select(Document.id).where(Document.kb_id.in_(extra_kbs))
                await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id.in_(extra_docs)))
                await db.execute(delete(KbGrant).where(KbGrant.kb_id.in_(extra_kbs)))
                await db.execute(delete(Document).where(Document.kb_id.in_(extra_kbs)))
                await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id.in_(extra_kbs)))
                await db.commit()
            await _cleanup_tenant(other_tenant)


@pytest.mark.asyncio
async def test_03_pg_search_bm25_recall_quality_and_edge_queries():
    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, tok = env["kb_id"], env["token"]
        doc_high_id, doc_low_id, doc_ascii_id, doc_noise_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with AsyncSessionLocal() as db:
            kb = await db.get(KnowledgeBase, kb_id)
            kb.name = "星河架构专库"
            kb.owner_dept_path = dept_path
            db.add_all([
                _make_doc(doc_id=doc_high_id, tenant_id=t_id, kb_id=kb_id, dept_id=dept_id, dept_path=dept_path, title="玄武两阶段提交协议规范.md"),
                _make_doc(doc_id=doc_low_id, tenant_id=t_id, kb_id=kb_id, dept_id=dept_id, dept_path=dept_path, title="常规巡检说明.md"),
                _make_doc(doc_id=doc_ascii_id, tenant_id=t_id, kb_id=kb_id, dept_id=dept_id, dept_path=dept_path, title="容灾演练手册.md"),
                _make_doc(doc_id=doc_noise_id, tenant_id=t_id, kb_id=kb_id, dept_id=dept_id, dept_path=dept_path, title="符号噪声样本.md"),
            ])
            await db.flush()
            db.add_all([
                _make_chunk(doc_id=doc_high_id, dept_path=dept_path, content="分布式事务协调器 分布式事务协调器 分布式事务协调器 保障原子提交"),
                _make_chunk(doc_id=doc_low_id, dept_path=dept_path, content="本文顺带提及分布式事务协调器一次"),
                _make_chunk(doc_id=doc_ascii_id, dept_path=dept_path, content="多活数据中心实现秒级RTO切换以及 C++ API 网关升级"),
                _make_chunk(doc_id=doc_noise_id, dept_path=dept_path, content="无关噪声占位 「」『』 • – ～ ￥ ※ ★ \u200b\ufeff\u200d\u3000 ＋－＝／｜"),
            ])
            await db.commit()

            ctx = await get_current_user_with_db(authorization=f"Bearer {tok}", db=db)

            # 中文分词 + TF 排序：高频文档应排在低频文档之前
            tf_hits = await bm25_channel.search(db, "分布式事务协调器", authz_filter_spec=ctx, top_k=5)
            assert [h["document_id"] for h in tf_hits[:2]] == [str(doc_high_id), str(doc_low_id)]
            assert tf_hits[0]["score"] > tf_hits[1]["score"] > 0

            # 知识库路径、知识库名称、文档标题参与召回
            path_seg = [s for s in dept_path.split("/") if s][-1]
            for field_q, expected_doc in (
                (path_seg, None),
                ("星河架构专库", None),
                ("玄武两阶段提交协议规范", str(doc_high_id)),
            ):
                f_hits = await bm25_channel.search(db, field_q, authz_filter_spec=ctx, top_k=5)
                assert len(f_hits) >= 1, f"字段召回为空: {field_q}"
                if expected_doc is not None:
                    assert f_hits[0]["document_id"] == expected_doc

            # 中英混合与大小写不敏感
            for mix_q in ("秒级RTO切换", "rto", "C++ API"):
                m_hits = await bm25_channel.search(db, mix_q, authz_filter_spec=ctx, top_k=5)
                assert m_hits and m_hits[0]["document_id"] == str(doc_ascii_id), f"{mix_q}: {m_hits}"

            # 空输入、纯标点/Unicode 符号/零宽字符、特殊字符与 top_k <= 0 安全性（防止 OR 误召回符号噪声文档）
            for edge_q in ("", "   ", "!!! ??? ，。！？", "「」『』", "•–～￥※★", "\u200b\ufeff\u200d\u3000", "＋－＝／｜"):
                assert await bm25_channel.search(db, edge_q, authz_filter_spec=ctx, top_k=5) == [], f"边界查询不应命中: {edge_q!r}"
            mixed_hits = await bm25_channel.search(db, "分布式事务协调器「」•\u200b", authz_filter_spec=ctx, top_k=10)
            mixed_ids = {h["document_id"] for h in mixed_hits}
            assert str(doc_high_id) in mixed_ids and str(doc_noise_id) not in mixed_ids, mixed_ids
            assert await bm25_channel.search(db, 'a:b (test) [1] "quote" * + - ! ^ ~ ? \\ /', authz_filter_spec=ctx, top_k=5) == []
            assert await bm25_channel.search(db, "分布式事务协调器", authz_filter_spec=ctx, top_k=0) == []
            assert await bm25_channel.search(db, "分布式事务协调器", authz_filter_spec=ctx, top_k=-3) == []


@pytest.mark.asyncio
async def test_04_pg_search_bm25_transactional_consistency_and_dual_conn_concurrency():
    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, tok = env["kb_id"], env["token"]
        doc_id = uuid.uuid4()
        chunk_id = uuid.uuid4()
        ghost_id = uuid.uuid4()

        async with AsyncSessionLocal() as db:
            ctx = await get_current_user_with_db(authorization=f"Bearer {tok}", db=db)
            db.add(_make_doc(doc_id=doc_id, tenant_id=t_id, kb_id=kb_id, dept_id=dept_id, dept_path=dept_path, title="青松旧卷.md"))
            await db.flush()
            db.add(_make_chunk(chunk_id=chunk_id, doc_id=doc_id, dept_path=dept_path, content="玄武原稿"))
            await db.commit()

            assert str(doc_id) in [h["document_id"] for h in await bm25_channel.search(db, "玄武原稿", authz_filter_spec=ctx, top_k=5)]

            # 内容 UPDATE -> 旧词消失、新词立即可查
            await db.execute(update(DocumentChunk).where(DocumentChunk.id == chunk_id).values(content="朱雀修订Alpha"))
            await db.commit()
            assert await bm25_channel.search(db, "玄武原稿", authz_filter_spec=ctx, top_k=5) == []
            assert str(doc_id) in [h["document_id"] for h in await bm25_channel.search(db, "朱雀修订Alpha", authz_filter_spec=ctx, top_k=5)]

            # 文档标题 UPDATE
            await db.execute(update(Document).where(Document.id == doc_id).values(title="翠柏新篇Beta.md"))
            await db.commit()
            assert await bm25_channel.search(db, "青松旧卷", authz_filter_spec=ctx, top_k=5) == []
            assert str(doc_id) in [h["document_id"] for h in await bm25_channel.search(db, "翠柏新篇Beta", authz_filter_spec=ctx, top_k=5)]

            # KB 名称与部门路径 UPDATE（保留在授权部门子树下）
            new_kb_path = f"{dept_path}/新路径节点Gamma"
            await db.execute(update(KnowledgeBase).where(KnowledgeBase.id == kb_id).values(name="新库名Gamma", owner_dept_path=new_kb_path))
            await db.commit()
            assert str(doc_id) in [h["document_id"] for h in await bm25_channel.search(db, "新库名Gamma", authz_filter_spec=ctx, top_k=5)]
            assert str(doc_id) in [h["document_id"] for h in await bm25_channel.search(db, "新路径节点Gamma", authz_filter_spec=ctx, top_k=5)]

            # 禁止原地修改 rag_document_chunks.document_id（防止 B1 chunk -> doc -> kb 反序死锁）
            other_doc_id = uuid.uuid4()
            db.add(_make_doc(doc_id=other_doc_id, tenant_id=t_id, kb_id=kb_id, dept_id=dept_id, dept_path=dept_path, title="目标文档.md"))
            await db.commit()
            with pytest.raises(DBAPIError):
                await db.execute(update(DocumentChunk).where(DocumentChunk.id == chunk_id).values(document_id=other_doc_id))
            await db.rollback()
            owner_id = (await db.execute(select(DocumentChunk.document_id).where(DocumentChunk.id == chunk_id))).scalar_one()
            assert owner_id == doc_id

            # 事务回滚不可见（含跨连接不可见）
            db.add(_make_doc(doc_id=ghost_id, tenant_id=t_id, kb_id=kb_id, dept_id=dept_id, dept_path=dept_path, title="ghost.md"))
            await db.flush()
            db.add(_make_chunk(doc_id=ghost_id, dept_path=dept_path, content="未提交回滚幽灵词Delta"))
            async with AsyncSessionLocal() as db2:
                assert await bm25_channel.search(db2, "未提交回滚幽灵词Delta", authz_filter_spec=ctx, top_k=5) == []
            await db.rollback()
            assert await bm25_channel.search(db, "未提交回滚幽灵词Delta", authz_filter_spec=ctx, top_k=5) == []

        # Case A1: Conn1 先改 KB 名未提交 -> Conn2 并发 INSERT chunk 阻塞等待 -> Conn1 提交后写入最新 KB 名
        cid_a1 = uuid.uuid4()
        async with AsyncSessionLocal() as c1, AsyncSessionLocal() as c2:
            await c1.execute(update(KnowledgeBase).where(KnowledgeBase.id == kb_id).values(name="并发库名A1"))

            async def _insert_a1():
                c2.add(_make_chunk(chunk_id=cid_a1, doc_id=doc_id, dept_path=dept_path, content="并发插入切片A1"))
                await c2.flush()
                await c2.commit()

            t_ins = asyncio.create_task(_insert_a1())
            await asyncio.sleep(0.15)
            assert not t_ins.done(), "Conn2 插入切片必须等待 Conn1 释放 KB 行锁"
            await c1.commit()
            await asyncio.wait_for(t_ins, timeout=5.0)

        async with AsyncSessionLocal() as db:
            bm25_a1 = (await db.execute(select(DocumentChunk.bm25_text).where(DocumentChunk.id == cid_a1))).scalar_one()
            assert "并发库名A1" in bm25_a1 and "并发插入切片A1" in bm25_a1

        # Case A2: Conn2 先 INSERT chunk 未提交 -> Conn1 并发改 KB 名阻塞等待 -> Conn2 提交后 KB 触发器刷入最新 KB 名
        cid_a2 = uuid.uuid4()
        async with AsyncSessionLocal() as c1, AsyncSessionLocal() as c2:
            c2.add(_make_chunk(chunk_id=cid_a2, doc_id=doc_id, dept_path=dept_path, content="并发插入切片A2"))
            await c2.flush()

            async def _rename_a2():
                await c1.execute(update(KnowledgeBase).where(KnowledgeBase.id == kb_id).values(name="并发库名A2"))
                await c1.commit()

            t_ren = asyncio.create_task(_rename_a2())
            await asyncio.sleep(0.15)
            assert not t_ren.done(), "Conn1 改 KB 名必须等待 Conn2 释放 FOR SHARE 锁"
            await c2.commit()
            await asyncio.wait_for(t_ren, timeout=5.0)

        async with AsyncSessionLocal() as db:
            bm25_a2 = (await db.execute(select(DocumentChunk.bm25_text).where(DocumentChunk.id == cid_a2))).scalar_one()
            assert "并发库名A2" in bm25_a2 and "并发插入切片A2" in bm25_a2

        # Case B: Conn2 先改切片正文未提交 + Conn1 并发改 KB 名 -> 零死锁，最终同时包含二者
        async with AsyncSessionLocal() as c1, AsyncSessionLocal() as c2:
            await c2.execute(update(DocumentChunk).where(DocumentChunk.id == chunk_id).values(content="并发更新正文B"))

            async def _rename_b():
                await c1.execute(update(KnowledgeBase).where(KnowledgeBase.id == kb_id).values(name="并发库名B"))
                await c1.commit()

            t_b = asyncio.create_task(_rename_b())
            await asyncio.sleep(0.15)
            await c2.commit()
            await asyncio.wait_for(t_b, timeout=5.0)

        async with AsyncSessionLocal() as db:
            bm25_b = (await db.execute(select(DocumentChunk.bm25_text).where(DocumentChunk.id == chunk_id))).scalar_one()
            assert "并发库名B" in bm25_b and "并发更新正文B" in bm25_b

        # Case C: Conn1 先改 KB 名未提交 + Conn2 并发改文档标题 -> 零死锁，最终同时包含二者
        async with AsyncSessionLocal() as c1, AsyncSessionLocal() as c2:
            await c1.execute(update(KnowledgeBase).where(KnowledgeBase.id == kb_id).values(name="并发库名C"))

            async def _title_c():
                await c2.execute(update(Document).where(Document.id == doc_id).values(title="并发标题C.md"))
                await c2.commit()

            t_c = asyncio.create_task(_title_c())
            await asyncio.sleep(0.15)
            await c1.commit()
            await asyncio.wait_for(t_c, timeout=5.0)

        async with AsyncSessionLocal() as db:
            bm25_c = (await db.execute(select(DocumentChunk.bm25_text).where(DocumentChunk.id == chunk_id))).scalar_one()
            assert "并发库名C" in bm25_c and "并发标题C" in bm25_c

            # 删除文档级联删除切片 -> BM25 立即归零
            await db.execute(delete(Document).where(Document.id == doc_id))
            await db.commit()
            assert await bm25_channel.search(db, "并发库名C", authz_filter_spec=ctx, top_k=5) == []


@pytest.mark.asyncio
async def test_05_pg_search_bm25_retrieval_performance():
    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, tok = env["kb_id"], env["token"]
        kb2_id = uuid.uuid4()
        topics = [
            "分布式事务协调器与两阶段提交协议",
            "多活数据中心秒级容灾切换演练方案",
            "零信任微隔离网关与短期密钥轮换规范",
            "异构算力集群RDMA无损网络拥塞控制",
            "大模型混合检索RRF融合与重排调优",
        ]

        try:
            async with AsyncSessionLocal() as db:
                db.add(KnowledgeBase(
                    id=kb2_id, tenant_id=t_id, name="性能验证副库", owner_department_id=dept_id,
                    owner_dept_path=dept_path, visibility="DEPARTMENT",
                    min_classification_level=1, default_doc_level=2, max_doc_level=4, status="ACTIVE",
                ))
                await db.flush()
                docs = []
                for d_idx in range(50):
                    docs.append(_make_doc(
                        doc_id=uuid.uuid4(),
                        tenant_id=t_id,
                        kb_id=kb_id if d_idx % 2 == 0 else kb2_id,
                        dept_id=dept_id,
                        dept_path=dept_path,
                        title=f"技术架构文档_{d_idx}_{topics[d_idx % len(topics)]}.md",
                        level=2 if d_idx % 3 != 0 else 4,
                    ))
                db.add_all(docs)
                await db.flush()
                chunks = []
                for d_idx, doc in enumerate(docs):
                    topic = topics[d_idx % len(topics)]
                    for c_idx in range(20):
                        chunks.append(_make_chunk(
                            doc_id=doc.id,
                            dept_path=dept_path,
                            chunk_index=c_idx,
                            content=f"第{c_idx}节 {topic} 企业级高可用架构设计实践 监控告警 吞吐量延迟指标 编号{d_idx}_{c_idx}",
                        ))
                db.add_all(chunks)
                await db.commit()

                ctx = await get_current_user_with_db(authorization=f"Bearer {tok}", db=db)

                # 5 次预热 + 50 次计时检索
                for i in range(5):
                    warm = await bm25_channel.search(db, topics[i % len(topics)], authz_filter_spec=ctx, top_k=20)
                    assert warm and all(h["classification_level"] <= 2 for h in warm)

                latencies_ms: List[float] = []
                for i in range(50):
                    q = topics[i % len(topics)]
                    t0 = time.perf_counter()
                    res = await bm25_channel.search(db, q, authz_filter_spec=ctx, top_k=20)
                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert res and all(h["classification_level"] <= 2 for h in res)

                latencies_ms.sort()
                p50 = latencies_ms[len(latencies_ms) // 2]
                p95 = latencies_ms[min(len(latencies_ms) - 1, math.ceil(len(latencies_ms) * 0.95) - 1)]
                max_ms = latencies_ms[-1]
                print(f"\n[Task3 Perf 1000 chunks / 50 docs / 50 warm queries] P50={p50:.2f}ms P95={p95:.2f}ms max={max_ms:.2f}ms")
                assert p95 < 250.0, f"BM25 P95 延迟过高: {p95:.2f}ms"
        finally:
            async with AsyncSessionLocal() as db:
                kb2_docs = select(Document.id).where(Document.kb_id == kb2_id)
                await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id.in_(kb2_docs)))
                await db.execute(delete(Document).where(Document.kb_id == kb2_id))
                await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == kb2_id))
                await db.commit()
