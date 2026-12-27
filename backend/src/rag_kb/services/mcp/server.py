"""src/rag_kb/services/mcp/server.py —— 企业级多模态 RAG 公共能力 FastMCP 服务中台与核心业务单一事实源 (SSOT)。

暴露 5 大工具：rag_resilient_llm、rag_hybrid_search、rag_get_embeddings、rag_document_ingest、rag_document_status。
"""

import asyncio
import base64
import hashlib
import logging
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from fastmcp import FastMCP
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.api.deps import EffectiveAuthzContext
from rag_kb.api.schemas import DocumentUploadResponse, PipelineSnapshotResponse
from rag_kb.api.sse import (
    build_pipeline_snapshot,
    pipeline_manager,
    recover_pipeline_from_db_and_checkpoint,
)
from rag_kb.core.authz import (
    audit_high_classification_read,
    resolve_authorized_target_kb,
    validate_requested_kb_ids,
)
from rag_kb.core.config import settings
from rag_kb.core.constants import IngestStatus, Permissions
from rag_kb.core.llm import llm_gateway
from rag_kb.core.logging.audit import record_audit_log
from rag_kb.core.logging.context import get_request_id
from rag_kb.core.rate_limit import upload_dedup_lock
from rag_kb.core.security import (
    PromptSecurityError,
    default_ac_automaton,
    detect_credential_leak,
    mask_all_pii,
    validate_prompt_security,
)
from rag_kb.db.models import Department, Document, DocumentReviewItem, KnowledgeBase
from rag_kb.db.session import AsyncSessionLocal
from rag_kb.graph.state import get_default_state as get_default_ingest_state
from rag_kb.services.mcp.auth_guard import get_current_mcp_caller, mcp_secure_tool
from rag_kb.services.mcp.schemas import (
    ALLOWED_INGEST_EXTENSIONS,
    MCP_ALLOWED_SCENES,
    MCP_MAX_EMBED_BATCH,
    MCP_MAX_SEARCH_TOP_K,
    sanitize_mcp_chunk,
    sanitize_mcp_citation,
)
from rag_kb.utils import tokenize
from rag_kb.utils.embedding import embedding_service
from rag_kb.utils.oss import oss_service
from rag_search.build import get_retrieval_graph
from rag_search.state import get_default_state as get_default_retrieval_state

logger = logging.getLogger("rag_kb.mcp.server")

mcp_server = FastMCP(
    name="EnterpriseRAGService",
    instructions=(
        "企业级多模态 RAG 知识库公共能力中台：提供统一容灾大模型推理 (rag_resilient_llm)、"
        "多维权限混合检索 (rag_hybrid_search)、稠密+稀疏特征向量提取 (rag_get_embeddings)、"
        "分级知识库异步入库 (rag_document_ingest) 与流水线状态查询 (rag_document_status)。"
    ),
)


# ==============================================================================
# 内部单一事实源 (SSOT) 共享核心实现
# ==============================================================================

async def resolve_or_create_department(
    db: AsyncSession, tenant_id: str, department_path: str,
) -> Department:
    """在指定租户内查找或建档 Department 记录"""
    clean_path = "/" + department_path.strip("/") if department_path != "/" else "/public"
    res = await db.execute(select(Department).where(Department.tenant_id == tenant_id, Department.path == clean_path))
    dept_obj = res.scalar_one_or_none()
    if dept_obj:
        return dept_obj

    pure_name = "公共知识库" if clean_path == "/public" else clean_path.strip("/").split("/")[-1]
    dept_obj = Department(id=uuid.uuid4(), tenant_id=tenant_id, name=pure_name, path=clean_path, status="ACTIVE")
    db.add(dept_obj)
    await db.flush()
    return dept_obj


async def execute_core_embeddings_extraction(
    texts: List[str], include_sparse: bool = True, batch_size: int = 16,
) -> Tuple[List[List[float]], List[Dict[str, float]]]:
    if not texts or not isinstance(texts, list):
        raise ValueError("texts 必须为非空字符串列表")

    cleaned_texts: List[str] = []
    for idx, t in enumerate(texts):
        if not isinstance(t, str) or not t.strip():
            raise ValueError(f"第 {idx} 条文本为空，严禁对空文本计算特征向量")
        cleaned_texts.append(t.strip())

    dense_embeddings = await embedding_service.embed_texts(cleaned_texts, batch_size=batch_size)
    sparse_vectors = [tokenize.extract_sparse_vector(t) for t in cleaned_texts] if include_sparse else []
    return dense_embeddings, sparse_vectors


async def execute_core_hybrid_retrieval(
    query: str,
    authz_ctx: EffectiveAuthzContext,
    kb_ids: Optional[Sequence[uuid.UUID]] = None,
    conversation_id: Optional[str] = None,
    history: Optional[List[Dict[str, str]]] = None,
    category_scope: Optional[str] = None,
    tags_scope: Optional[List[str]] = None,
    scene_type: str = "general",
    enable_hyde: bool = True,
    top_k: Optional[int] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], int]:
    """8 阶段多模态混合检索单一事实源（强制注入 EffectiveAuthzContext 前置多维权限过滤）"""
    t0 = time.perf_counter()
    initial_state = get_default_retrieval_state(
        query=query.strip(), conversation_id=conversation_id, history=history,
        authz_filter_spec=authz_ctx, kb_ids=list(kb_ids) if kb_ids else None,
        category_scope=category_scope, tags_scope=tags_scope, scene_type=scene_type,
        enable_hyde=enable_hyde, top_k=top_k,
    )
    graph = get_retrieval_graph()
    latest_state: Dict[str, Any] = dict(initial_state)
    thinking_steps: List[Dict[str, Any]] = []
    citations_raw: List[Dict[str, Any]] = []

    async for mode, chunk in graph.astream(initial_state, stream_mode=["custom", "values"]):
        if mode == "custom" and isinstance(chunk, dict):
            if chunk.get("type") == "thinking_step" and "step" in chunk:
                thinking_steps.append(chunk["step"])
            elif chunk.get("type") == "citations" and "citations" in chunk:
                citations_raw = chunk["citations"]
        elif mode == "values" and isinstance(chunk, dict):
            latest_state = chunk

    retrieve_ms = int((time.perf_counter() - t0) * 1000)
    if not citations_raw:
        citations_raw = latest_state.get("citations", [])
    return latest_state, thinking_steps, citations_raw, retrieve_ms


async def execute_core_document_ingest_from_temp_file(
    db: AsyncSession,
    user: EffectiveAuthzContext,
    doc_id: str,
    actual_file_name: str,
    temp_file_path: Path,
    file_size: int,
    file_hash: str,
    target_kb: KnowledgeBase,
    classification_level: int,
    category: str,
    parsed_tags: List[str],
    skip_review: bool,
    queue_service: Any = None,
) -> DocumentUploadResponse:
    """文档异步削峰入库单一事实源（先持久化提交再投递 Redis Stream，彻底消除跨进程竞态丢单）"""
    department_path = target_kb.owner_dept_path
    committed = False
    stream_msg_id = f"deferred-{doc_id}"
    try:
        if queue_service is not None:
            active_queue = queue_service
        else:
            from rag_kb.services.pipeline.ingest_queue import ingest_queue_service
            active_queue = ingest_queue_service

        dedup_scope_key = f"{user.tenant_id}:{target_kb.id}"
        async with upload_dedup_lock(department_path=dedup_scope_key, file_sha256=file_hash):
            clean_dept_key = department_path.strip("/").replace("/", "_") or "public"
            target_oss_key = f"rag_storage/raw/{user.tenant_id}/{clean_dept_key}/{file_hash[:8]}_{actual_file_name}"

            def _upload_local_to_oss() -> str:
                uploaded_key = oss_service.upload_file(str(temp_file_path), target_oss_key)
                if str(uploaded_key).startswith("http"):
                    return str(uploaded_key)
                return oss_service.get_object_url(uploaded_key)

            real_oss_url = await asyncio.to_thread(_upload_local_to_oss)
            initial_state = get_default_ingest_state(
                doc_id=doc_id, file_name=actual_file_name, file_bytes=None,
                temp_file_path=str(temp_file_path), department=department_path,
                category=category, tags=parsed_tags, skip_review=skip_review,
                tenant_id=user.tenant_id, kb_id=str(target_kb.id), kb_name=target_kb.name,
                classification_level=classification_level, created_by=user.user_id,
                uploader_clearance=user.effective_clearance,
            )
            initial_state["raw_oss_url"] = real_oss_url
            initial_state["file_hash"] = file_hash
            initial_state["overall_status"] = IngestStatus.QUEUED.value

            dept_obj = await db.get(Department, target_kb.owner_department_id) if target_kb.owner_department_id else None
            if dept_obj is None:
                dept_obj = await resolve_or_create_department(db, user.tenant_id, department_path)

            db.add(Document(
                id=uuid.UUID(doc_id), tenant_id=user.tenant_id, kb_id=target_kb.id,
                classification_level=classification_level, created_by=user.user_id,
                title=actual_file_name, file_hash=file_hash, raw_oss_url=real_oss_url,
                department_id=dept_obj.id, department_path=department_path,
                category=category, tags=parsed_tags, overall_status=IngestStatus.QUEUED.value,
                current_step_index=1, pipeline_steps=initial_state["steps"],
                version=1, is_active=False,
            ))
            await db.commit()
            committed = True
            pipeline_manager.register_pipeline(doc_id, initial_state)

            try:
                stream_msg_id = await active_queue.enqueue_ingest_task(
                    doc_id=doc_id, file_name=actual_file_name, raw_oss_url=real_oss_url,
                    file_hash=file_hash, department=department_path, category=category,
                    tags=parsed_tags, skip_review=skip_review, temp_file_path=str(temp_file_path),
                    user_id=user.user_id, tenant_id=user.tenant_id, request_id=get_request_id(),
                    kb_id=str(target_kb.id), classification_level=classification_level,
                    uploader_clearance=user.effective_clearance,
                )
            except Exception as eq_err:
                logger.warning("[Ingest] DB 已提交但 Redis Stream 投递异常，留待后台孤儿巡检幂等补投 (doc_id=%s): %s", doc_id, eq_err)
                stream_msg_id = f"deferred-{doc_id}"
    except Exception:
        if not committed:
            if temp_file_path.exists():
                try:
                    temp_file_path.unlink()
                except OSError:
                    pass
            pipeline_manager.remove_pipeline(doc_id)
            try:
                await db.rollback()
            except Exception:
                pass
        raise

    await record_audit_log(
        action="DOCUMENT_UPLOAD", resource_id=doc_id, status="SUCCESS",
        details={
            "file_name": actual_file_name, "file_size": file_size, "file_hash": file_hash,
            "kb_id": str(target_kb.id), "kb_name": target_kb.name,
            "classification_level": classification_level, "department": department_path,
            "category": category, "stream_msg_id": stream_msg_id,
        },
        tenant_id=user.tenant_id, user_id=user.user_id,
    )
    return DocumentUploadResponse(
        doc_id=doc_id, task_id=stream_msg_id, file_name=actual_file_name,
        file_size=file_size, file_hash=file_hash, kb_id=str(target_kb.id), kb_name=target_kb.name,
        classification_level=classification_level, department=department_path,
        category=category, tags=parsed_tags, status=IngestStatus.QUEUED.value,
        message="文档已成功存入云端并加入后台异步解析队列，可实时查看进度；若解析异常可一键重试。",
        preview_url=f"/api/v1/documents/{doc_id}/preview",
    )


async def build_core_document_status_snapshot(
    db: AsyncSession, user: EffectiveAuthzContext, doc_id: str,
) -> PipelineSnapshotResponse:
    """文档 11 步流水线状态快照单一事实源（前置校验当前 PG 文档存在与对象权限，支持 Checkpoint 跨重启恢复）"""
    doc, kb, eff_level, state = await recover_pipeline_from_db_and_checkpoint(
        db=db, user=user, doc_id=doc_id, action=Permissions.KB_RETRIEVE.value,
    )
    raw_reviews: Any = (state.get("pending_reviews") or []) if state is not None else []
    if state is None or doc.overall_status == "active":
        try:
            db_reviews = (await db.execute(select(DocumentReviewItem).where(DocumentReviewItem.document_id == doc.id))).scalars().all()
            if db_reviews or state is None:
                raw_reviews = db_reviews
        except Exception:
            if state is None:
                raw_reviews = []

    if state is not None:
        eff_status = state.get("overall_status", doc.overall_status)
        eff_step_idx = int(state.get("current_step_index", doc.current_step_index or 1) or 1)
        eff_step_name, raw_steps = state.get("current_step_name"), state.get("steps")
        dedup_res = state.get("dedup_res") if eff_status == IngestStatus.DUPLICATE_WARNING.value else None
        top_error = state.get("error")
    else:
        eff_status, eff_step_idx = doc.overall_status, int(doc.current_step_index or 1)
        eff_step_name, raw_steps, dedup_res, top_error = None, doc.pipeline_steps, None, None

    return build_pipeline_snapshot(
        doc_id=str(doc.id), file_name=doc.title or (state.get("file_name") if state else "") or "",
        overall_status=eff_status, current_step_index=eff_step_idx, current_step_name=eff_step_name,
        raw_steps=raw_steps, pending_reviews=raw_reviews, dedup_res=dedup_res, error=top_error,
        kb_id=str(kb.id), kb_name=kb.name, classification_level=eff_level,
    )


# ==============================================================================
# 对外暴露的 5 大核心 FastMCP 标准工具
# ==============================================================================

@mcp_server.tool(name="rag_resilient_llm")
@mcp_secure_tool(required_perm=Permissions.KB_RETRIEVE.value)
async def rag_resilient_llm(
    prompt: str, system_prompt: Optional[str] = None,
    temperature: float = 0.2, max_tokens: int = 2048,
) -> Dict[str, Any]:
    caller = get_current_mcp_caller()
    if not prompt or not prompt.strip():
        raise ValueError("prompt 不能为空")
    max_budget = max(1, int(settings.MCP_MAX_TOKENS_LIMIT))
    if max_tokens < 1 or max_tokens > max_budget:
        raise ValueError(f"max_tokens ({max_tokens}) 超出允许范围 [1, {max_budget}]")

    is_safe, err_msg = validate_prompt_security(prompt)
    if not is_safe:
        raise PromptSecurityError(f"【安全合规拦截】{err_msg}")
    if system_prompt and system_prompt.strip():
        sys_safe, sys_err = validate_prompt_security(system_prompt)
        if not sys_safe:
            raise PromptSecurityError(f"【安全合规拦截】system_prompt 违规: {sys_err}")

    messages: List[Dict[str, Any]] = []
    if system_prompt and system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})
    messages.append({"role": "user", "content": prompt.strip()})

    extra_llm_kwargs: Dict[str, Any] = {}
    if settings.VLM_REASONING_EFFORT and settings.VLM_REASONING_EFFORT.strip():
        extra_llm_kwargs["reasoning_effort"] = settings.VLM_REASONING_EFFORT.strip()

    raw_reply = await llm_gateway.chat(messages=messages, temperature=temperature, max_tokens=max_tokens, **extra_llm_kwargs)
    leaked_cred = detect_credential_leak(raw_reply)
    if leaked_cred:
        raise PromptSecurityError(f"【系统安全熔断】检测到输出包含高危系统凭据 ({leaked_cred})，已阻断返回")
    if default_ac_automaton.search(raw_reply):
        raise PromptSecurityError("【安全合规拦截】模型生成内容命中敏感词护栏，已阻断返回")
    return {"request_id": caller.request_id, "content": mask_all_pii(raw_reply)}


@mcp_server.tool(name="rag_hybrid_search")
@mcp_secure_tool(required_perm=Permissions.KB_RETRIEVE.value)
async def rag_hybrid_search(
    query: str, top_k: Optional[int] = None, kb_ids: Optional[List[str]] = None,
    category_scope: Optional[str] = None, tags_scope: Optional[List[str]] = None,
    scene_type: str = "general", enable_hyde: bool = True,
) -> Dict[str, Any]:
    """企业级 8 阶段多模态混合检索（支持 kb_ids 授权收窄与 L3/L4 高密留痕）"""
    caller = get_current_mcp_caller()
    if not query or not query.strip():
        raise ValueError("检索 query 不能为空")

    effective_top_k = int(settings.FINAL_TOP_K) if top_k is None else int(top_k)
    if effective_top_k < 1 or effective_top_k > MCP_MAX_SEARCH_TOP_K:
        raise ValueError(f"top_k ({effective_top_k}) 必须在 1 ~ {MCP_MAX_SEARCH_TOP_K} 之间")
    if scene_type not in MCP_ALLOWED_SCENES:
        raise ValueError(f"不支持的 scene_type: {scene_type}，仅支持 {sorted(MCP_ALLOWED_SCENES)}")

    is_safe, err_msg = validate_prompt_security(query)
    if not is_safe:
        raise PromptSecurityError(f"【安全合规拦截】{err_msg}")

    async with AsyncSessionLocal() as db:
        authorized_kb_ids = await validate_requested_kb_ids(db, caller.user, kb_ids, action=Permissions.KB_RETRIEVE.value)

    final_state, _, citations_raw, retrieve_ms = await execute_core_hybrid_retrieval(
        query=query.strip(), authz_ctx=caller.user, kb_ids=authorized_kb_ids,
        category_scope=category_scope, tags_scope=tags_scope,
        scene_type=scene_type, enable_hyde=enable_hyde, top_k=effective_top_k,
    )
    raw_chunks = (final_state.get("results") or [])[:effective_top_k]
    raw_citations = (citations_raw or [])[:effective_top_k]

    seen_docs = set()
    for c in raw_chunks:
        lvl = int(c.get("classification_level") or 0)
        did = str(c.get("document_id") or "")
        if lvl >= 3 and did and did not in seen_docs:
            seen_docs.add(did)
            await audit_high_classification_read(
                ctx=caller.user, action="MCP_HIGH_CLASSIFICATION_READ",
                doc_id=did, kb_id=str(c.get("kb_id") or ""), effective_level=lvl,
                extra_details={"query": query[:200], "agent_id": caller.agent_id},
            )

    return {
        "request_id": caller.request_id,
        "rewritten_query": final_state.get("rewritten_query", query.strip()),
        "kb_ids": [str(k) for k in authorized_kb_ids] if authorized_kb_ids else None,
        "total_retrieve_ms": retrieve_ms,
        "citations": [sanitize_mcp_citation(cit) for cit in raw_citations],
        "chunks": [sanitize_mcp_chunk(c) for c in raw_chunks],
    }


@mcp_server.tool(name="rag_get_embeddings")
@mcp_secure_tool(required_perm=Permissions.KB_RETRIEVE.value)
async def rag_get_embeddings(texts: List[str], include_sparse: bool = True) -> Dict[str, Any]:
    caller = get_current_mcp_caller()
    if not texts or not isinstance(texts, list):
        raise ValueError("texts 必须为非空字符串列表")
    if len(texts) > MCP_MAX_EMBED_BATCH:
        raise ValueError(f"单次批量向量提取上限为 {MCP_MAX_EMBED_BATCH} 条，当前传入 {len(texts)} 条")

    dense_embeddings, sparse_vectors = await execute_core_embeddings_extraction(
        texts=texts, include_sparse=include_sparse, batch_size=16,
    )
    return {
        "request_id": caller.request_id, "model": settings.EMBEDDING_MODEL,
        "dimension": settings.EMBEDDING_DIM, "count": len(dense_embeddings),
        "dense_embeddings": dense_embeddings, "sparse_vectors": sparse_vectors,
    }


@mcp_server.tool(name="rag_document_ingest")
@mcp_secure_tool(required_perm=Permissions.DOC_UPLOAD.value)
async def rag_document_ingest(
    file_name: str, content: str, is_base64: bool = False,
    kb_id: Optional[str] = None, classification_level: Optional[int] = None,
    category: str = "技术规范", tags: Optional[List[str]] = None, skip_review: bool = False,
) -> Dict[str, Any]:
    """企业级多维权限异步削峰文档入库（支持指定 kb_id 跨部门共享库与 L1-L4 独立密级）"""
    caller = get_current_mcp_caller()
    clean_name = (file_name or "").strip()
    if not clean_name:
        raise ValueError("file_name 不能为空")
    ext = Path(clean_name).suffix.lower()
    if ext not in ALLOWED_INGEST_EXTENSIONS:
        raise ValueError(f"不支持的文件格式: {ext}。仅允许: {', '.join(sorted(ALLOWED_INGEST_EXTENSIONS))}")
    if content is None or len(str(content)) == 0:
        raise ValueError("content 不能为空")

    raw_str = str(content)
    if is_base64:
        try:
            raw_bytes = base64.b64decode(raw_str, validate=True)
        except Exception as e:
            raise ValueError(f"Base64 解码失败: {e}") from e
    else:
        raw_bytes = raw_str.encode("utf-8")

    file_size = len(raw_bytes)
    if file_size == 0:
        raise ValueError("不允许入库 0 字节的空文档")
    if file_size > max(1, int(settings.MAX_UPLOAD_SIZE_MB)) * 1024 * 1024:
        raise ValueError(f"文档体积超出允许上限（最大 {settings.MAX_UPLOAD_SIZE_MB}MB）")

    file_hash = hashlib.sha256(raw_bytes).hexdigest()
    doc_id = str(uuid.uuid4())
    temp_dir = Path(settings.DATA_PARSED_DIR) / "tmp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_file_path = temp_dir / f"{doc_id}_{clean_name}"

    async with AsyncSessionLocal() as db:
        target_kb, validated_level = await resolve_authorized_target_kb(
            db=db, ctx=caller.user, kb_id=kb_id, classification_level=classification_level,
        )
        temp_file_path.write_bytes(raw_bytes)
        upload_resp = await execute_core_document_ingest_from_temp_file(
            db=db, user=caller.user, doc_id=doc_id, actual_file_name=clean_name,
            temp_file_path=temp_file_path, file_size=file_size, file_hash=file_hash,
            target_kb=target_kb, classification_level=validated_level,
            category=(category or "技术规范").strip(),
            parsed_tags=[str(t).strip() for t in (tags or []) if str(t).strip()],
            skip_review=bool(skip_review),
        )

    return {
        "request_id": caller.request_id, "status": upload_resp.status,
        "doc_id": upload_resp.doc_id, "kb_id": upload_resp.kb_id, "kb_name": upload_resp.kb_name,
        "classification_level": upload_resp.classification_level, "task_id": upload_resp.task_id,
        "file_name": upload_resp.file_name, "file_size": upload_resp.file_size,
        "file_hash": upload_resp.file_hash, "department": upload_resp.department,
        "category": upload_resp.category, "tags": upload_resp.tags, "message": upload_resp.message,
    }


@mcp_server.tool(name="rag_document_status")
@mcp_secure_tool(required_perm=Permissions.KB_RETRIEVE.value)
async def rag_document_status(doc_id: str) -> Dict[str, Any]:
    """查询文档 11 步入库流水线进度（强制校验对象密级与 KB 权限，无权时抛出 PermissionError）"""
    caller = get_current_mcp_caller()
    clean_id = (doc_id or "").strip()
    if not clean_id:
        raise ValueError("doc_id 不能为空")

    async with AsyncSessionLocal() as db:
        snapshot = await build_core_document_status_snapshot(db=db, user=caller.user, doc_id=clean_id)

    return {
        "request_id": caller.request_id, "doc_id": snapshot.doc_id,
        "kb_id": snapshot.kb_id, "kb_name": snapshot.kb_name,
        "classification_level": snapshot.classification_level, "file_name": snapshot.file_name,
        "overall_status": snapshot.overall_status, "current_step_index": snapshot.current_step_index,
        "current_step_name": snapshot.current_step_name, "requires_review": snapshot.requires_review,
        "error": snapshot.error,
        "steps": [
            {
                "step_index": s.step_index, "name": s.name, "status": s.status,
                "duration_ms": s.duration_ms, "error": s.error, "detail": s.detail,
            }
            for s in snapshot.steps
        ],
    }


_mcp_http_app = None


def get_mcp_http_app():
    global _mcp_http_app
    if _mcp_http_app is None:
        _mcp_http_app = mcp_server.http_app(path="/")
    return _mcp_http_app
