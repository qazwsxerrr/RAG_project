"""src/rag_kb/services/pipeline/update_service.py —— 蓝绿安全入库与防越权版本切换服务。"""

import logging, uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.db.models import Document, DocumentChunk, DocumentReviewItem, KnowledgeBase
from rag_kb.services.pipeline.chunker import RawChunkData

logger = logging.getLogger(__name__)


def _validate_doc_level(kb_obj: KnowledgeBase, level: int, uploader_clearance: Optional[int], prefix: str = "文档") -> None:
    if level < int(kb_obj.min_classification_level) or level > int(kb_obj.max_doc_level):
        raise RuntimeError(
            f"【密级红线阻断】{prefix}密级 L{level} 超出知识库允许区间 [L{kb_obj.min_classification_level}, L{kb_obj.max_doc_level}]"
        )
    if uploader_clearance is None or level > int(uploader_clearance):
        clr = "未知" if uploader_clearance is None else f" L{uploader_clearance}"
        raise PermissionError(f"【密级红线阻断】上传者密级{clr} 不能写入{prefix}密级 L{level}")


async def _lock_document(
    session: AsyncSession, doc_id: uuid.UUID, tenant_id: Optional[str] = None, kb_id: Optional[uuid.UUID] = None
) -> Optional[Document]:
    stmt = select(Document).where(Document.id == doc_id)
    if tenant_id is not None and kb_id is not None:
        stmt = stmt.where(Document.tenant_id == tenant_id, Document.kb_id == kb_id)
    return (await session.execute(stmt.execution_options(populate_existing=True).with_for_update())).scalar_one_or_none()


class BlueGreenUpdateService:
    """蓝绿安全入库与版本无损原子切换服务 (节点 11)"""

    async def ingest_document_with_chunks(
        self, session: AsyncSession, doc_id: uuid.UUID, file_name: str, file_hash: str, raw_oss_url: str,
        enhanced_md_oss_url: Optional[str], department_id: uuid.UUID, department_path: str, category: str,
        tags: List[str], title_embedding: List[float], chunks: List[RawChunkData],
        dense_embeddings: List[List[float]], sparse_vectors: List[Dict[str, float]], tsv_strings: List[str],
        tenant_id: str = "default_tenant", kb_id: Optional[uuid.UUID] = None,
        classification_level: Optional[int] = None, created_by: Optional[str] = None,
        uploader_clearance: Optional[int] = None, target_version: int = 1, old_doc_id: Optional[uuid.UUID] = None,
        expected_old_version: Optional[int] = None, pending_reviews: Optional[List[Dict[str, Any]]] = None,
        review_asset_oss_map: Optional[Dict[str, str]] = None,
        pipeline_steps: Optional[List[Dict[str, Any]]] = None,
    ) -> Document:
        """执行蓝绿事务入库与指针原子切换，并在事务提交后异步同步租户 BM25 索引"""
        total_chunks = len(chunks)
        if total_chunks == 0:
            raise RuntimeError("【入库红线阻断】待入库切片数量为 0，拒绝提交空数据！")
        if not (total_chunks == len(dense_embeddings) == len(sparse_vectors) == len(tsv_strings)):
            raise RuntimeError(
                f"【入库特征不一致】切片数 ({total_chunks})、稠密向量数 ({len(dense_embeddings)})、"
                f"稀疏向量数 ({len(sparse_vectors)}) 与分词数 ({len(tsv_strings)}) 不匹配！"
            )
        for idx in range(total_chunks):
            if len(dense_embeddings[idx]) != 1024:
                raise RuntimeError(f"【向量异常】第 {idx} 个切片的稠密向量非 1024 维！")
            if not sparse_vectors[idx]:
                raise RuntimeError(f"【向量异常】第 {idx} 个切片的稀疏向量字典为空！")
            if not tsv_strings[idx].strip():
                raise RuntimeError(f"【分词异常】第 {idx} 个切片的 TSVector 分词序列为空！")
        if kb_id is None:
            raise RuntimeError("【入库红线阻断】缺少归属知识库标识 kb_id！")

        kb_obj = (await session.execute(
            select(KnowledgeBase).where(KnowledgeBase.tenant_id == tenant_id, KnowledgeBase.id == kb_id).execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if kb_obj is None:
            raise RuntimeError(f"【入库红线阻断】知识库 {kb_id} 不存在或不属于租户 {tenant_id}！")
        if kb_obj.status != "ACTIVE":
            raise RuntimeError(f"【入库红线阻断】目标知识库 {kb_obj.name} ({kb_id}) 状态为 {kb_obj.status}，禁止写入")

        eff_doc_level = int(classification_level) if classification_level is not None else int(kb_obj.default_doc_level)
        _validate_doc_level(kb_obj, eff_doc_level, uploader_clearance)
        logger.info("【蓝绿入库启动】doc_id=%s, kb_id=%s, level=L%s, 切片总数=%s, 目标版本=v%s", doc_id, kb_id, eff_doc_level, total_chunks, target_version)

        try:
            old_doc: Optional[Document] = None
            if old_doc_id and old_doc_id != doc_id:
                locked = {
                    tid: await _lock_document(session, tid, tenant_id if tid == old_doc_id else None, kb_id if tid == old_doc_id else None)
                    for tid in sorted((old_doc_id, doc_id), key=str)
                }
                old_doc, doc = locked[old_doc_id], locked[doc_id]
                if (
                    old_doc is None or not old_doc.is_active or old_doc.overall_status != "active"
                    or (expected_old_version is not None and int(old_doc.version or 0) != int(expected_old_version))
                ):
                    raise RuntimeError("【覆盖目标失效】原确认覆盖的存量文档已不存在、已归档或版本已变更")
                old_effective_level = max(int(kb_obj.min_classification_level), int(old_doc.classification_level))
                if uploader_clearance is None or int(uploader_clearance) < old_effective_level:
                    clr = "未知" if uploader_clearance is None else f"为 L{uploader_clearance}"
                    raise PermissionError(f"【越权覆盖拦截】存量文档密级为 L{old_effective_level}，上传者有效密级{clr}，严禁 overwrite 覆盖！")
            else:
                doc = await _lock_document(session, doc_id)

            if doc is None:
                raise RuntimeError(f"【入库终止】排队文档 {doc_id} 在最终入库前已不存在（可能已被删除），拒绝重新创建文档")
            if doc.overall_status == "cancelled":
                raise RuntimeError(f"【入库终止】文档 {doc_id} 已被取消，拒绝继续入库")
            if doc.overall_status in ("active", "archived") or bool(doc.is_active):
                raise RuntimeError(f"【入库终止】文档 {doc_id} 已处于终态 ({doc.overall_status}, is_active={doc.is_active})，严禁重写已生效或已归档文档")
            if doc.tenant_id != tenant_id or doc.kb_id != kb_id:
                raise RuntimeError(f"【入库终止】文档 {doc_id} 当前归属 ({doc.tenant_id}/{doc.kb_id}) 与写入目标 ({tenant_id}/{kb_id}) 不一致")
            if doc.classification_level is not None:
                eff_doc_level = int(doc.classification_level)
                _validate_doc_level(kb_obj, eff_doc_level, uploader_clearance, prefix="文档当前数据库")

            doc.tenant_id, doc.kb_id, doc.classification_level = tenant_id, kb_id, eff_doc_level
            if created_by and not doc.created_by:
                doc.created_by = created_by
            doc.title, doc.file_hash = file_name, file_hash
            doc.raw_oss_url, doc.enhanced_md_oss_url = raw_oss_url, enhanced_md_oss_url
            doc.department_id, doc.department_path = department_id, department_path
            doc.category, doc.tags, doc.title_embedding = category, tags, title_embedding
            doc.version, doc.is_active = target_version, False
            doc.overall_status = f"indexing_v{target_version}" if target_version > 1 else "indexing"

            await session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == doc_id))
            await session.execute(delete(DocumentReviewItem).where(DocumentReviewItem.document_id == doc_id))
            await session.flush()

            for idx, c in enumerate(chunks):
                session.add(DocumentChunk(
                    id=uuid.uuid4(), document_id=doc_id, chunk_index=c.chunk_index, chunk_label=c.chunk_label,
                    content=c.content, is_code=c.is_code, is_table=c.is_table, table_html=c.table_html,
                    dense_embedding=dense_embeddings[idx], sparse_vector=sparse_vectors[idx],
                    tsv_content=func.to_tsvector("simple", tsv_strings[idx]), page_idx=c.page_idx,
                    bbox=c.bbox, breadcrumb=c.breadcrumb, asset_url=c.asset_url, department_path=department_path,
                ))
            oss_map = review_asset_oss_map or {}
            for rev in (pending_reviews or ()):
                if not isinstance(rev, dict):
                    continue
                item_key = rev["item_id"]
                session.add(DocumentReviewItem(
                    id=uuid.uuid4(), document_id=doc_id, item_key=item_key, type=rev.get("type", "image"),
                    title=rev.get("title", ""), page_idx=rev.get("page_idx", 0), display_page=rev.get("display_page", 1),
                    line_number=rev.get("line_number"), asset_url=oss_map.get(item_key) or "",
                    raw_content=rev.get("raw_content"), vlm_description=rev.get("vlm_description", ""),
                    user_description=rev.get("user_description"), remark=rev.get("remark"), status=rev.get("status", "pending"),
                ))
            await session.flush()

            written_count = (await session.execute(
                select(func.count()).select_from(DocumentChunk).where(DocumentChunk.document_id == doc_id)
            )).scalar()
            if written_count != total_chunks:
                raise RuntimeError(f"【入库自校验失败】期望写入 {total_chunks} 个切片，实际查询到 {written_count} 个切片！")

            was_human_reviewed = any(
                isinstance(r, dict) and r.get("status") in ("approved", "modified")
                for r in (pending_reviews or ())
            )
            doc.overall_status, doc.is_active, doc.current_step_index = "active", True, 11
            src_steps = (
                pipeline_steps
                if isinstance(pipeline_steps, list) and len(pipeline_steps) == 11
                else doc.pipeline_steps
            )
            if isinstance(src_steps, list) and len(src_steps) == 11:
                finalized_steps = [dict(s) if isinstance(s, dict) else s for s in src_steps]
                if isinstance(finalized_steps[0], dict) and "_pending_resume" in finalized_steps[0]:
                    finalized_steps[0].pop("_pending_resume", None)
                if isinstance(finalized_steps[6], dict) and not was_human_reviewed and finalized_steps[6].get("status") == "waiting":
                    finalized_steps[6]["status"] = "skipped"
                if isinstance(finalized_steps[10], dict):
                    finalized_steps[10]["status"] = "completed"
                    finalized_steps[10]["error"] = None
                doc.pipeline_steps = finalized_steps
            if old_doc is not None:
                old_doc.overall_status, old_doc.is_active = "archived", False
                logger.info("【蓝绿无损切换完成】旧版 (v%s, id=%s) -> archived，新版 (v%s, id=%s) -> active", old_doc.version, old_doc_id, target_version, doc_id)
            await session.commit()
            logger.info("【入库事务成功提交】文档 id=%s, kb_id=%s, level=L%s, 状态=active", doc_id, kb_id, eff_doc_level)
        except Exception as err:
            logger.error("【入库异常回滚】入库过程中断，立即执行全量事务回滚: %s", err, exc_info=True)
            await session.rollback()
            raise

        try:
            from rag_search.bm25_index import sync_document_bm25_after_commit
            await sync_document_bm25_after_commit(session, tenant_id, doc_id=doc_id, old_doc_id=old_doc_id)
        except Exception as bm25_err:
            logger.warning("【BM25 提交后同步告警】文档 id=%s 同步失败（留待查询对账自愈）: %s", doc_id, bm25_err)
        return doc


update_service = BlueGreenUpdateService()
