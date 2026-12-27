"""src/rag_kb/api/routes.py —— 文档入库、多维权限管控、单文档改密与流式预览 HTTP 端点层。"""

import asyncio, hashlib, io, json, logging, re, uuid
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from urllib.parse import quote

from cachetools import LRUCache
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.api.deps import (
    EffectiveAuthzContext, SESSION_AUTH_ERROR_DETAILS, authenticate_bearer_header, get_current_user_with_db,
    get_session_auth_error, issue_stream_ticket, verify_stream_ticket,
)
from rag_kb.api.schemas import (
    ChunkItemSchema, DocumentClassificationUpdateRequest, DocumentClassificationUpdateResponse,
    DocumentItemSchema, DocumentUploadResponse, DuplicateResolveRequest, DuplicateResolveResponse,
    PipelineSnapshotResponse, RetryPipelineRequest, ReviewSubmitRequest,
    StreamTicketRequest, StreamTicketResponse,
)
from rag_kb.api.sse import format_sse, pipeline_manager, recover_pipeline_from_db_and_checkpoint
from rag_kb.core.authz import (
    apply_document_authz_join_and_filter, assert_doc_access, audit_high_classification_read,
    get_kb_max_clearance, list_accessible_kbs, resolve_authorized_target_kb, validate_requested_kb_ids,
)
from rag_kb.core.config import settings
from rag_kb.core.constants import IngestStatus, Permissions, STEP_NAMES
from rag_kb.core.logging.audit import AuditWriteError, record_audit_log, record_denial_audit, record_security_audit_in_tx
from rag_kb.core.logging.context import get_request_id
from rag_kb.core.rate_limit import enforce_user_rate_limit
from rag_kb.db.models import Document, DocumentChunk, DocumentReviewItem, KnowledgeBase
from rag_kb.db.session import AsyncSessionLocal, get_db
from rag_kb.graph.build import delete_doc_checkpoint
from rag_kb.graph.edges import can_safely_jump_to_step
from rag_kb.graph.state import get_default_state
from rag_kb.services.pipeline.dedup_service import render_duplicate_warning_for_viewer
from rag_kb.services.pipeline.ingest_queue import cleanup_doc_temp_files, clear_pending_resume_decision, ingest_queue_service
from rag_kb.utils.oss import oss_service
from rag_kb.utils.pdf import render_pdf_page_png

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["文档管理与入库流水线"])
router_chunks = APIRouter(prefix="/chunks", tags=["切片资产"])

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".pptx", ".md", ".txt"}
PRIVATE_NO_STORE_CACHE = "private, no-store"
_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_ACTIVE_EVENT_STATUSES = frozenset({
    IngestStatus.QUEUED.value, "queued", "running", IngestStatus.REVIEW.value, IngestStatus.DUPLICATE_WARNING.value,
})
_TERMINAL_SSE_EVENTS = frozenset({"pipeline_completed", "pipeline_failed", "pipeline_cancelled"})
_RESTART_SSE_EVENTS = frozenset({"pipeline_queued", "pipeline_resumed"})
_TERMINAL_DB_STATUSES = frozenset({"active", "completed", "failed", "cancelled", "archived"})
_TERMINAL_EVENT_TO_DB_STATUSES = {
    "pipeline_completed": frozenset({"active", "completed"}),
    "pipeline_failed": frozenset({IngestStatus.FAILED.value, "failed"}),
    "pipeline_cancelled": frozenset({"cancelled", "archived"}),
}
_SUPERSEDE_REVIEW_EVENTS = frozenset({
    "review_required", "review_completed", "pipeline_resumed", "duplicate_warning",
    "pipeline_queued", "pipeline_completed", "pipeline_failed", "pipeline_cancelled",
})
_SUPERSEDE_DUP_EVENTS = frozenset({
    "duplicate_warning", "pipeline_resumed", "review_required",
    "pipeline_queued", "pipeline_completed", "pipeline_failed", "pipeline_cancelled",
})


def _parse_uuid(raw: str, label: str = "文档", detail: Optional[str] = None) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail=detail or f"无效的{label} UUID 格式")


def _parse_http_byte_range(range_header: Optional[str], total_size: int) -> Optional[Tuple[int, int]]:
    if not range_header or total_size <= 0:
        return None
    m = _RANGE_HEADER_RE.match(range_header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    start_str, end_str = m.group(1), m.group(2)
    if not start_str:
        suffix_len = int(end_str)
        return (max(0, total_size - suffix_len), total_size - 1) if suffix_len > 0 else None
    start = int(start_str)
    end = int(end_str) if end_str else (total_size - 1)
    if start >= total_size or start > end:
        raise HTTPException(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            detail="Requested Range Not Satisfiable",
            headers={"Content-Range": f"bytes */{total_size}"},
        )
    return start, min(end, total_size - 1)


async def _authenticate_bearer_or_ticket(
    doc_id: str, purpose: str, authorization: Optional[str], ticket: Optional[str], db: Optional[AsyncSession] = None
) -> EffectiveAuthzContext:
    """支持标准 Authorization Bearer 头或单文档单用途 cv=1 短票 (?ticket=)，每次调用重验双版本与自然到期"""
    if authorization and authorization.strip():
        user = await authenticate_bearer_header(authorization=authorization, db=db)
    elif ticket and ticket.strip():
        user = await verify_stream_ticket(ticket.strip(), expected_doc_id=doc_id, expected_purpose=purpose, db=db)
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="【鉴权失败】缺少 Authorization 请求头或有效的单资源访问短票",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def _stream_read_upload_with_limit(upload_file: UploadFile, dest_path: Path, max_size_bytes: int) -> tuple[int, str]:
    sha, total_bytes, chunk_size = hashlib.sha256(), 0, 1024 * 1024
    try:
        with open(dest_path, "wb") as out_f:
            while chunk := await upload_file.read(chunk_size):
                total_bytes += len(chunk)
                if total_bytes > max_size_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        detail=f"文件体积超出允许上限（最大 {settings.MAX_UPLOAD_SIZE_MB}MB），请拆分后重新上传",
                    )
                sha.update(chunk)
                out_f.write(chunk)
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    if total_bytes == 0:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="不允许上传 0 字节的空文件")
    return total_bytes, sha.hexdigest()


async def _stream_oss_image(target_url: str) -> StreamingResponse:
    try:
        stream_gen, content_length, clean_key = await asyncio.to_thread(oss_service.get_object_stream, target_url)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"拉取 OSS 资产流失败: {e}")
    media_type = "image/png" if Path(clean_key).suffix.lower() == ".png" else "image/jpeg"
    headers = {"Cache-Control": PRIVATE_NO_STORE_CACHE, "Content-Disposition": "inline"}
    if content_length:
        headers["Content-Length"] = str(content_length)
    return StreamingResponse(stream_gen, media_type=media_type, headers=headers)


def _filter_superseded_reconnect_events(
    events: List[Dict[str, Any]], latest_db_status: Optional[str]
) -> List[Dict[str, Any]]:
    """重连回放前过滤已被后续事件或当前 DB 状态取代的历史弹窗事件（review_required / duplicate_warning）"""
    filtered: List[Dict[str, Any]] = []
    for idx, evt in enumerate(events):
        name, later = evt.get("event"), {e.get("event") for e in events[idx + 1:]}
        if name == "review_required" and ((later & _SUPERSEDE_REVIEW_EVENTS) or (latest_db_status is not None and latest_db_status != IngestStatus.REVIEW.value)):
            continue
        if name == "duplicate_warning" and ((later & _SUPERSEDE_DUP_EVENTS) or (latest_db_status is not None and latest_db_status != IngestStatus.DUPLICATE_WARNING.value)):
            continue
        filtered.append(evt)
    return filtered


# ==================== 1. 文档上传与受理 ====================

@router.post("/upload", response_model=DocumentUploadResponse, status_code=status.HTTP_202_ACCEPTED)
async def upload_document(
    request: Request, file: UploadFile = File(...), kb_id: Optional[str] = Form(None),
    classification_level: Optional[int] = Form(None), category: str = Form("技术规范"),
    tags: str = Form("[]"), custom_file_name: Optional[str] = Form(None), skip_review: bool = Form(False),
    db: AsyncSession = Depends(get_db), user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """企业级多维权限异步文档上传受理接口"""
    await enforce_user_rate_limit(
        request=request, tenant_id=user.tenant_id, user_id=user.user_id,
        scope="doc_upload", limit=settings.RATE_LIMIT_UPLOAD_PER_MINUTE,
    )
    actual_file_name = custom_file_name.strip() if custom_file_name else file.filename
    ext = Path(actual_file_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"不支持的文件格式: {ext}。仅允许上传: {', '.join(ALLOWED_EXTENSIONS)}")

    try:
        parsed_tags = json.loads(tags)
        if not isinstance(parsed_tags, list):
            parsed_tags = [str(tags)]
    except Exception:
        parsed_tags = [t.strip() for t in tags.split(",") if t.strip()]

    target_kb, validated_level = await resolve_authorized_target_kb(
        db=db, ctx=user, kb_id=kb_id, classification_level=classification_level,
    )
    doc_id = str(uuid.uuid4())
    temp_dir = Path(settings.DATA_PARSED_DIR) / "tmp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_file_path = temp_dir / f"{doc_id}_{actual_file_name}"
    file_size, file_hash = await _stream_read_upload_with_limit(
        file, temp_file_path, max(1, int(settings.MAX_UPLOAD_SIZE_MB)) * 1024 * 1024
    )

    from rag_kb.services.mcp.server import execute_core_document_ingest_from_temp_file
    return await execute_core_document_ingest_from_temp_file(
        db=db, user=user, doc_id=doc_id, actual_file_name=actual_file_name, temp_file_path=temp_file_path,
        file_size=file_size, file_hash=file_hash, target_kb=target_kb, classification_level=validated_level,
        category=category, parsed_tags=parsed_tags, skip_review=skip_review, queue_service=ingest_queue_service,
    )


# ==================== 2. 文档列表、单文档在线改密与删除 ====================

@router.get("", response_model=List[DocumentItemSchema])
async def list_documents(
    kb_id: Optional[str] = Query(None, description="按知识库 ID 收窄过滤"),
    classification_level: Optional[int] = Query(None, ge=1, le=4, description="按文档密级过滤"),
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """获取当前员工有权 READ 的文档列表"""
    authorized_kb_ids = await validate_requested_kb_ids(db, user, [kb_id] if kb_id else None, action=Permissions.KB_RETRIEVE.value)
    kb_caps = {str(item.kb.id): item for item in await list_accessible_kbs(db, user, action=Permissions.KB_RETRIEVE.value)}

    stmt = apply_document_authz_join_and_filter(
        stmt=select(Document, KnowledgeBase).order_by(Document.created_at.desc()),
        ctx=user, action=Permissions.KB_RETRIEVE.value, kb_ids=authorized_kb_ids,
    )
    if classification_level is not None:
        stmt = stmt.where(func.greatest(KnowledgeBase.min_classification_level, Document.classification_level) == classification_level)

    rows = (await db.execute(stmt)).all()
    chunk_counts: Dict[uuid.UUID, int] = {}
    if rows:
        cnt_stmt = (
            select(DocumentChunk.document_id, func.count(DocumentChunk.id))
            .where(DocumentChunk.document_id.in_([d.id for d, _ in rows]))
            .group_by(DocumentChunk.document_id)
        )
        chunk_counts = {row[0]: int(row[1]) for row in (await db.execute(cnt_stmt)).all()}

    results: List[DocumentItemSchema] = []
    for d, kb in rows:
        kb_id_str = str(kb.id)
        cap = kb_caps.get(kb_id_str)
        if d.department_path in ("/public", "/"):
            dept_name = "公共知识库"
        elif d.department_path:
            dept_name = d.department_path.strip("/").split("/")[-1] or "公共知识库"
        else:
            dept_name = kb.name
        results.append(DocumentItemSchema(
            doc_id=str(d.id), file_name=d.title, kb_id=kb_id_str, kb_name=kb.name,
            classification_level=int(d.classification_level),
            effective_classification_level=max(int(kb.min_classification_level), int(d.classification_level)),
            can_delete=bool(cap.can_delete) if cap else False,
            can_manage=bool(cap.can_classify) if cap else False,
            department=dept_name, category=d.category, tags=d.tags or [], status=d.overall_status,
            step_index=d.current_step_index or 11, chunk_count=chunk_counts.get(d.id, 0),
            created_at=d.created_at, updated_at=d.updated_at,
        ))
    return results


@router.patch("/{doc_id}/classification", response_model=DocumentClassificationUpdateResponse)
async def update_document_classification(
    doc_id: str,
    req: DocumentClassificationUpdateRequest,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """单文档独立改密接口（单次守卫 + ABAC 密级边界 + 同事务 policy_epoch 递增与安全审计）"""
    doc_uuid = _parse_uuid(doc_id)
    doc = (await db.execute(select(Document).where(Document.id == doc_uuid).with_for_update())).scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="未找到该文档")

    target_level, prev_level = int(req.classification_level), int(doc.classification_level)
    kb, prev_effective_level = await assert_doc_access(
        db, user, doc, Permissions.KB_MANAGE.value, required_extra_perms=[Permissions.DOC_CLASSIFY.value],
    )

    if target_level < int(kb.min_classification_level) or target_level > int(kb.max_doc_level):
        await record_denial_audit(
            action="DOCUMENT_CLASSIFICATION_DENIED", resource_id=doc_id,
            error_msg=f"目标密级 L{target_level} 超出知识库区间 [L{kb.min_classification_level}, L{kb.max_doc_level}]",
            details={"kb_id": str(kb.id), "target_level": target_level}, tenant_id=user.tenant_id, user_id=user.user_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【密级边界拦截】目标密级 L{target_level} 超出所属知识库允许区间 [L{kb.min_classification_level}, L{kb.max_doc_level}]",
        )
    kb_classify_ceiling = await get_kb_max_clearance(
        db,
        user,
        kb,
        Permissions.KB_MANAGE.value,
        required_extra_perms=[Permissions.DOC_CLASSIFY.value],
    )
    if target_level > kb_classify_ceiling:
        await record_denial_audit(
            action="DOCUMENT_CLASSIFICATION_DENIED", resource_id=doc_id,
            error_msg=f"目标密级 L{target_level} 高于操作者对目标库有效密级上限 L{kb_classify_ceiling}",
            details={"kb_id": str(kb.id), "target_level": target_level, "kb_classify_ceiling": kb_classify_ceiling},
            tenant_id=user.tenant_id, user_id=user.user_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"【密级边界拦截】不能将文档设置为高于您对目标库有效密级上限 (L{kb_classify_ceiling}) 的密级 L{target_level}",
        )

    try:
        doc.classification_level = target_level
        epoch_res = await db.execute(
            text(
                "INSERT INTO sys_tenant_policy_epochs (tenant_id, policy_epoch, updated_at) VALUES (:tid, 2, NOW()) "
                "ON CONFLICT (tenant_id) DO UPDATE "
                "SET policy_epoch = sys_tenant_policy_epochs.policy_epoch + 1, updated_at = NOW() "
                "RETURNING policy_epoch"
            ),
            {"tid": user.tenant_id},
        )
        new_epoch = int(epoch_res.scalar_one())
        new_effective_level = max(int(kb.min_classification_level), target_level)
        await record_security_audit_in_tx(
            db=db, action="DOCUMENT_CLASSIFICATION_UPDATE", resource_id=doc_id, status="SUCCESS",
            details={
                "operator": user.username, "kb_id": str(kb.id), "kb_name": kb.name,
                "previous_level": prev_level, "previous_effective_level": prev_effective_level,
                "target_level": target_level, "new_effective_level": new_effective_level,
                "reason": req.reason, "policy_epoch": new_epoch,
            },
            tenant_id=user.tenant_id, user_id=user.user_id,
        )
        await db.commit()
    except AuditWriteError as ae:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(ae))
    except Exception:
        await db.rollback()
        raise

    mem_state = pipeline_manager.get_state(doc_id)
    if mem_state is not None:
        mem_state["classification_level"] = target_level
    return DocumentClassificationUpdateResponse(
        doc_id=doc_id, kb_id=str(kb.id), previous_level=prev_level, classification_level=target_level,
        effective_classification_level=new_effective_level, policy_epoch=new_epoch,
        message=f"文档密级已从 L{prev_level} 更新为 L{target_level}，策略版本已推进至 v{new_epoch}",
    )


@router.delete("/{doc_id}")
async def delete_document(
    doc_id: str,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """物理删除文档及其全部切片（严格校验 DELETE 动作范围 + KB ACL + 密级 + 提交后 BM25 同步）"""
    doc_uuid = _parse_uuid(doc_id)
    doc = await db.get(Document, doc_uuid)
    if not doc:
        raise HTTPException(status_code=404, detail="未找到该文档或已被删除")
    kb, eff_level = await assert_doc_access(db, user, doc, Permissions.DOC_DELETE.value)
    doc_tenant_id = doc.tenant_id

    await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == doc_uuid))
    await db.execute(delete(Document).where(Document.id == doc_uuid))
    await record_security_audit_in_tx(
        db=db, action="DOCUMENT_DELETE", resource_id=doc_id, status="SUCCESS",
        details={"operator": user.username, "kb_id": str(kb.id), "kb_name": kb.name, "effective_doc_level": eff_level},
        tenant_id=user.tenant_id, user_id=user.user_id,
    )
    norm_doc_id = str(doc_uuid)
    await db.commit()

    mem_state = pipeline_manager.get_state(norm_doc_id)
    mem_temp_path = mem_state.get("temp_file_path") if mem_state else None
    await delete_doc_checkpoint(norm_doc_id)
    await pipeline_manager.remove_pipeline_async(norm_doc_id)
    cleanup_doc_temp_files(norm_doc_id, mem_temp_path)
    try:
        from rag_search.bm25_index import sync_tenant_bm25_after_commit
        await sync_tenant_bm25_after_commit(db, doc_tenant_id)
    except Exception as bm25_err:
        logger.warning("【BM25 删文后同步告警】租户 %s 同步失败: %s", doc_tenant_id, bm25_err)

    return {"status": "success", "message": f"文档 {doc_id} 及其切片已彻底删除"}


# ==================== 3. 切片详情查询 ====================

@router.get("/{doc_id}/chunks", response_model=List[ChunkItemSchema])
async def get_document_chunks(
    doc_id: str,
    kb_id: Optional[str] = Query(None, description="可选收窄核对的知识库 ID"),
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """获取指定文档已入库的全部切片详情（强制对象级 READ 鉴权 + L3/L4 交付前强制留痕）"""
    doc_uuid = _parse_uuid(doc_id)
    expected_kb_uuid = _parse_uuid(kb_id.strip(), " kb_id") if (kb_id and kb_id.strip()) else None

    doc = await db.get(Document, doc_uuid)
    if not doc:
        raise HTTPException(status_code=404, detail="未找到该文档")
    kb, eff_level = await assert_doc_access(db, user, doc, Permissions.KB_RETRIEVE.value, expected_kb_id=expected_kb_uuid)
    await audit_high_classification_read(
        ctx=user, action="HIGH_CLASSIFICATION_CHUNKS_READ", doc_id=doc_id,
        kb_id=str(kb.id), effective_level=eff_level, extra_details={"document_title": doc.title},
    )

    chunks = (
        await db.execute(select(DocumentChunk).where(DocumentChunk.document_id == doc_uuid).order_by(DocumentChunk.chunk_index.asc()))
    ).scalars().all()
    return [
        ChunkItemSchema(
            id=str(c.id), document_id=str(c.document_id), chunk_index=c.chunk_index, chunk_label=c.chunk_label,
            content=c.content, is_code=c.is_code, is_table=c.is_table, table_html=c.table_html,
            page_idx=c.page_idx, display_page=c.page_idx + 1, breadcrumb=c.breadcrumb or [],
            asset_url=f"/api/v1/chunks/{c.id}/asset" if getattr(c, "asset_url", None) else None,
            table_id=getattr(c, "table_id", None), sparse_token_count=len(c.sparse_vector) if c.sparse_vector else 0,
        )
        for c in chunks
    ]


# ==================== 4. 状态快照与 SSE 流式推流 ====================

@router.get("/{doc_id}/status", response_model=PipelineSnapshotResponse)
async def get_pipeline_status(
    doc_id: str,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    from rag_kb.services.mcp.server import build_core_document_status_snapshot
    return await build_core_document_status_snapshot(db=db, user=user, doc_id=doc_id)


async def _has_active_event_stream(doc: Document, norm_doc_id: str) -> bool:
    return (
        doc.overall_status in _ACTIVE_EVENT_STATUSES
        or pipeline_manager.get_state(norm_doc_id) is not None
        or await pipeline_manager.has_event_history_async(norm_doc_id)
    )


def _clone_steps_with_pending_resume(
    state: Dict[str, Any],
    doc: Document,
    pending_resume: Dict[str, Any],
    *,
    default_done_before: int,
    mark_completed_idx: Optional[int] = None,
) -> List[Dict[str, Any]]:
    base_steps = (
        state.get("steps") if isinstance(state.get("steps"), list) and state.get("steps")
        else (doc.pipeline_steps if isinstance(doc.pipeline_steps, list) and doc.pipeline_steps else [])
    )
    updated_steps = [dict(s) if isinstance(s, dict) else s for s in base_steps]
    if not updated_steps:
        updated_steps = [
            {"step_index": i + 1, "name": n, "status": "completed" if i < default_done_before else "waiting", "duration_ms": 0, "error": None}
            for i, n in enumerate(STEP_NAMES)
        ]
    if mark_completed_idx is not None and len(updated_steps) > mark_completed_idx and isinstance(updated_steps[mark_completed_idx], dict):
        updated_steps[mark_completed_idx]["status"] = "completed"
    if isinstance(updated_steps[0], dict):
        updated_steps[0]["_pending_resume"] = pending_resume
    return updated_steps


@router.post("/{doc_id}/stream-ticket", response_model=StreamTicketResponse)
async def create_document_stream_ticket(
    doc_id: str,
    req: StreamTicketRequest,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """签发绑定当前用户与单篇文档的 cv=1 短期受限只读流式票据"""
    doc_uuid = _parse_uuid(doc_id)
    norm_doc_id = str(doc_uuid)
    doc = await db.get(Document, doc_uuid, populate_existing=True)
    if not doc:
        await pipeline_manager.remove_pipeline_async(norm_doc_id)
        raise HTTPException(status_code=404, detail=f"未找到文档 {doc_id}")
    await assert_doc_access(db, user, doc, Permissions.KB_RETRIEVE.value)
    if req.purpose == "events" and not await _has_active_event_stream(doc, norm_doc_id):
        raise HTTPException(status_code=404, detail=f"未找到文档 ID 为 {doc_id} 的活跃流水线")

    ticket, ttl = await issue_stream_ticket(user=user, doc_id=doc_id, purpose=req.purpose)
    return StreamTicketResponse(ticket=ticket, doc_id=doc_id, purpose=req.purpose, expires_in=ttl)


@router.get("/{doc_id}/events")
async def stream_pipeline_events(
    doc_id: str, request: Request,
    last_event_id: Optional[str] = Header(None, alias="Last-Event-ID"),
    last_event_id_query: Optional[int] = Query(None, alias="last_event_id", ge=0),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    ticket: Optional[str] = Query(None, description="单文档短期受限 SSE 票据"),
):
    """SSE 长连接推流接口（短会话前置鉴权即刻归还连接池、跨进程 Redis 历史桥接与实时双版本检测）"""
    doc_uuid = _parse_uuid(doc_id)
    norm_doc_id = str(doc_uuid)
    async with AsyncSessionLocal() as pre_db:
        user = await _authenticate_bearer_or_ticket(doc_id=doc_id, purpose="events", authorization=authorization, ticket=ticket, db=pre_db)
        doc = await pre_db.get(Document, doc_uuid, populate_existing=True)
        if not doc:
            await pipeline_manager.remove_pipeline_async(norm_doc_id)
            raise HTTPException(status_code=404, detail=f"未找到文档 {doc_id}")
        await assert_doc_access(pre_db, user, doc, Permissions.KB_RETRIEVE.value)
        has_stream = await _has_active_event_stream(doc, norm_doc_id)
    if not has_stream:
        raise HTTPException(status_code=404, detail=f"未找到文档 ID 为 {doc_id} 的活跃流水线")

    wake_event = pipeline_manager.subscribe(norm_doc_id)
    since_id = int(last_event_id) if (last_event_id and last_event_id.isdigit()) else (int(last_event_id_query) if last_event_id_query is not None else 0)

    async def _prepare_sse_payload(event_name: str, raw_data: Any) -> Any:
        if event_name == "duplicate_warning" and isinstance(raw_data, dict):
            async with AsyncSessionLocal() as viewer_db:
                return await render_duplicate_warning_for_viewer(viewer_db, user, raw_data)
        return raw_data

    async def _get_latest_db_status() -> Optional[str]:
        async with AsyncSessionLocal() as status_db:
            return (await status_db.execute(select(Document.overall_status).where(Document.id == doc_uuid))).scalar_one_or_none()

    async def event_generator() -> AsyncGenerator[str, None]:
        from rag_kb.services.mcp.server import build_core_document_status_snapshot

        last_sent_id = since_id
        stream_epoch: Optional[str] = None

        async def _emit_resync_snapshot(sync_id: int) -> Tuple[Optional[str], bool]:
            try:
                async with AsyncSessionLocal() as snap_db:
                    snapshot = await build_core_document_status_snapshot(db=snap_db, user=user, doc_id=norm_doc_id)
            except HTTPException:
                return None, True
            is_terminal = snapshot.overall_status in ("active", "completed", "failed", "cancelled", "archived")
            return format_sse("initial_state", snapshot.model_dump(), sync_id), is_terminal

        async def _check_terminal_event_superseded(
            evt_name: str, later_in_batch: List[Dict[str, Any]], poll_since_id: int
        ) -> Tuple[bool, List[Dict[str, Any]]]:
            if any(e.get("event") in _RESTART_SSE_EVENTS or e.get("event") in _TERMINAL_SSE_EVENTS for e in later_in_batch):
                return True, []
            latest_status = await _get_latest_db_status()
            allowed_statuses = _TERMINAL_EVENT_TO_DB_STATUSES.get(evt_name, _TERMINAL_DB_STATUSES)
            if latest_status is None or latest_status not in allowed_statuses:
                return True, []
            _, _, next_resync, next_evts = await pipeline_manager.poll_events_async(
                norm_doc_id, since_id=poll_since_id, expected_epoch=stream_epoch,
            )
            if next_resync or any(e.get("event") in _RESTART_SSE_EVENTS or e.get("event") in _TERMINAL_SSE_EVENTS for e in next_evts):
                return True, []
            return False, next_evts

        async def _is_db_terminal_idle() -> bool:
            latest_status = await _get_latest_db_status()
            if latest_status is None or latest_status not in _TERMINAL_DB_STATUSES:
                return False
            _, _, next_resync, next_evts = await pipeline_manager.poll_events_async(
                norm_doc_id, since_id=last_sent_id, expected_epoch=stream_epoch,
            )
            return (not next_resync) and (not next_evts)

        async def _drain_events(events: List[Dict[str, Any]]) -> AsyncGenerator[Tuple[str, bool], None]:
            nonlocal last_sent_id
            for idx, evt in enumerate(events):
                evt_id = int(evt["id"])
                if evt_id <= last_sent_id:
                    continue
                evt_name = evt["event"]
                if evt_name in _TERMINAL_SSE_EVENTS:
                    later_in_batch = events[idx + 1:]
                    poll_since_id = max([last_sent_id, evt_id] + [int(e["id"]) for e in later_in_batch])
                    superseded, extra_trailing = await _check_terminal_event_superseded(
                        evt_name, later_in_batch, poll_since_id,
                    )
                    if superseded:
                        last_sent_id = max(last_sent_id, evt_id)
                        continue
                    pipeline_manager.apply_external_terminal(norm_doc_id, evt_name, evt.get("data"))
                    # 仅补发进度事件且省略 event_id，并将终态事件置于最后使用最大游标，避免游标回退与绕过弹窗过滤
                    trailing_all = later_in_batch + extra_trailing
                    terminal_id = max([evt_id] + [int(t["id"]) for t in trailing_all])
                    max_trail_id = last_sent_id
                    for trail in trailing_all:
                        trail_id = int(trail["id"])
                        if trail_id <= max_trail_id:
                            continue
                        max_trail_id = trail_id
                        if trail.get("event") != "step_progress":
                            continue
                        yield format_sse(trail["event"], await _prepare_sse_payload(trail["event"], trail["data"])), False
                    last_sent_id = max(last_sent_id, terminal_id)
                    yield format_sse(evt_name, await _prepare_sse_payload(evt_name, evt["data"]), terminal_id), True
                    return
                last_sent_id = max(last_sent_id, evt_id)
                yield format_sse(evt_name, await _prepare_sse_payload(evt_name, evt["data"]), evt_id), False

        try:
            auth_error = await get_session_auth_error(
                user, token_iat_ms=user.token_iat_ms, token_exp=user.token_exp, watched_doc_ids=[doc_uuid]
            )
            if auth_error:
                yield format_sse(auth_error, {"doc_id": norm_doc_id, "detail": SESSION_AUTH_ERROR_DETAILS[auth_error]})
                return

            if since_id == 0:
                cur_epoch, latest_id, _, _ = await pipeline_manager.poll_events_async(norm_doc_id, since_id=0)
                stream_epoch, last_sent_id = (cur_epoch or ""), latest_id
                init_frame, is_terminal = await _emit_resync_snapshot(latest_id)
                if init_frame is None:
                    return
                yield init_frame
                if is_terminal:
                    return
            else:
                wake_event.clear()
                cur_epoch, latest_id, need_resync, past_events = await pipeline_manager.poll_events_async(
                    norm_doc_id, since_id=last_sent_id, expected_epoch=None
                )
                stream_epoch = cur_epoch or ""
                if need_resync or not past_events:
                    last_sent_id = latest_id
                    resync_frame, is_terminal = await _emit_resync_snapshot(latest_id)
                    if resync_frame is None:
                        return
                    yield resync_frame
                    if is_terminal:
                        return
                else:
                    started_with_queued = past_events[0].get("event") == "pipeline_queued"
                    cur_db_status = await _get_latest_db_status()
                    replay_events = _filter_superseded_reconnect_events(past_events, cur_db_status)
                    async for frame, is_done in _drain_events(replay_events):
                        yield frame
                        if is_done:
                            return
                    last_sent_id = max(last_sent_id, int(past_events[-1]["id"]))
                    if not started_with_queued:
                        resync_frame, is_terminal = await _emit_resync_snapshot(last_sent_id)
                        if resync_frame is None:
                            return
                        yield resync_frame
                        if is_terminal:
                            return
                    if await _is_db_terminal_idle():
                        resync_frame, is_terminal = await _emit_resync_snapshot(last_sent_id)
                        if resync_frame is None:
                            return
                        yield resync_frame
                        if is_terminal:
                            return

            idle_ticks = 0

            async def _poll_once() -> Tuple[bool, bool, List[str]]:
                nonlocal idle_ticks, stream_epoch, last_sent_id
                cur_epoch, latest_id, need_resync, pending_events = await pipeline_manager.poll_events_async(
                    norm_doc_id, since_id=last_sent_id, expected_epoch=stream_epoch,
                )
                if need_resync:
                    idle_ticks, stream_epoch, last_sent_id = 0, (cur_epoch or ""), latest_id
                    resync_frame, is_terminal = await _emit_resync_snapshot(latest_id)
                    if resync_frame is None:
                        return True, True, []
                    return True, is_terminal, [resync_frame]
                if cur_epoch is not None:
                    stream_epoch = cur_epoch
                if pending_events:
                    idle_ticks = 0
                    out_frames: List[str] = []
                    async for frame, is_done in _drain_events(pending_events):
                        out_frames.append(frame)
                        if is_done:
                            return True, True, out_frames
                    return True, False, out_frames
                return False, False, []

            while True:
                if await request.is_disconnected():
                    break
                auth_error = await get_session_auth_error(
                    user, token_iat_ms=user.token_iat_ms, token_exp=user.token_exp, watched_doc_ids=[doc_uuid]
                )
                if auth_error:
                    yield format_sse(auth_error, {"doc_id": norm_doc_id, "detail": SESSION_AUTH_ERROR_DETAILS[auth_error]})
                    break

                wake_event.clear()
                handled, should_return, frames = await _poll_once()
                for frame in frames:
                    yield frame
                if should_return:
                    return
                if handled:
                    continue

                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=0.5)
                    idle_ticks = 0
                except asyncio.TimeoutError:
                    idle_ticks += 1
                    if idle_ticks % 3 == 0:
                        latest_status = await _get_latest_db_status()
                        if latest_status is not None and latest_status in _TERMINAL_DB_STATUSES:
                            handled, should_return, frames = await _poll_once()
                            for frame in frames:
                                yield frame
                            if should_return:
                                return
                            if handled:
                                continue
                            resync_frame, is_terminal = await _emit_resync_snapshot(last_sent_id)
                            if resync_frame is None:
                                return
                            yield resync_frame
                            if is_terminal:
                                return
                    if idle_ticks >= 20:
                        idle_ticks = 0
                        yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            pipeline_manager.unsubscribe(norm_doc_id, wake_event)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": PRIVATE_NO_STORE_CACHE, "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# ==================== 5. 人工审核提交与恢复 ====================

@router.post("/{doc_id}/review")
async def submit_pipeline_review(
    doc_id: str,
    request: ReviewSubmitRequest,
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
    db: AsyncSession = Depends(get_db),
):
    """提交人工审核结果并唤醒流水线（DB 前置鉴权 + Checkpointer 核验 + PostgreSQL 原子 CAS 防双提交）"""
    doc, _, _, state = await recover_pipeline_from_db_and_checkpoint(db=db, user=user, doc_id=doc_id, action=Permissions.DOC_REVIEW.value)
    norm_doc_id = str(doc.id)
    if doc.overall_status != IngestStatus.REVIEW.value or state is None:
        raise HTTPException(status_code=400, detail="当前流水线并未处于待人工审核挂起状态或待审核现场已失效")

    update_map = {item.item_id: item for item in request.items}
    updated_reviews: List[Dict[str, Any]] = []
    for rev in state.get("pending_reviews", []):
        rev_copy = dict(rev) if isinstance(rev, dict) else rev.model_dump()
        up = update_map.get(rev_copy.get("item_id"))
        if up is not None:
            rev_copy["user_description"] = up.user_description
            rev_copy["remark"] = up.remark
            rev_copy["status"] = "modified" if up.user_description != rev_copy.get("vlm_description") else "approved"
        updated_reviews.append(rev_copy)

    resume_payload = [item.model_dump() for item in request.items]
    decision_id, req_id = str(uuid.uuid4()), get_request_id()
    updated_steps = _clone_steps_with_pending_resume(
        state, doc,
        {"decision_id": decision_id, "kind": "review", "resume_payload": resume_payload, "user_id": user.user_id, "request_id": req_id},
        default_done_before=7, mark_completed_idx=6,
    )
    cas_res = await db.execute(
        update(Document)
        .where(Document.id == doc.id, Document.overall_status == IngestStatus.REVIEW.value)
        .values(overall_status="running", current_step_index=8, pipeline_steps=updated_steps)
    )
    await db.commit()
    if (cas_res.rowcount or 0) != 1:
        raise HTTPException(status_code=400, detail="当前流水线已提交审核或不再处于待人工审核挂起状态")

    state.update({
        "pending_reviews": updated_reviews, "overall_status": "running", "current_step_index": 8,
        "steps": clear_pending_resume_decision(updated_steps), "_decision_id": decision_id,
    })
    pipeline_manager.update_state(norm_doc_id, state)
    ingest_queue_service.schedule_background_resume(
        ingest_queue_service.resume_after_review(
            norm_doc_id, resume_payload, user_id=user.user_id, tenant_id=user.tenant_id, request_id=req_id, decision_id=decision_id,
        )
    )
    await pipeline_manager.broadcast(norm_doc_id, "review_completed", {
        "doc_id": norm_doc_id, "reviewed_items_count": len(request.items), "pending_reviews": updated_reviews,
    })
    await record_audit_log(
        action="DOCUMENT_REVIEW", resource_id=norm_doc_id, status="SUCCESS",
        details={"reviewed_items_count": len(request.items), "operator": user.username, "action": "resume"},
        tenant_id=user.tenant_id, user_id=user.user_id,
    )
    return {"status": "success", "message": "人工审核已确认，流水线已继续执行", "doc_id": norm_doc_id}


# ==================== 6. 资产安全流式反向代理 ====================

@router.get("/{doc_id}/review-items/{item_id}/asset")
async def get_review_item_asset(
    doc_id: str,
    item_id: str,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """人工审核多模态资产私有 OSS 安全流式反向代理（短会话鉴权审计后立即释放连接）"""
    async with AsyncSessionLocal() as pre_db:
        user = await authenticate_bearer_header(authorization=authorization, db=pre_db)
        doc, kb, eff_level, state = await recover_pipeline_from_db_and_checkpoint(db=pre_db, user=user, doc_id=doc_id, action=Permissions.KB_RETRIEVE.value)
        await audit_high_classification_read(
            ctx=user, action="HIGH_CLASSIFICATION_REVIEW_ASSET_READ", doc_id=str(doc.id),
            kb_id=str(kb.id), effective_level=eff_level, extra_details={"item_id": item_id},
        )
        target_url = (state.get("review_asset_oss_map") or {}).get(item_id) if state else None
        if not target_url:
            rev_item = (await pre_db.execute(
                select(DocumentReviewItem).where(DocumentReviewItem.document_id == doc.id, DocumentReviewItem.item_key == item_id)
            )).scalar_one_or_none()
            target_url = rev_item.asset_url if rev_item else None
    if not target_url or not str(target_url).strip():
        raise HTTPException(status_code=404, detail="未找到该待审核图元或该项无关联切图")
    return await _stream_oss_image(target_url)


@router_chunks.get("/{chunk_id}/asset")
async def get_chunk_asset(
    chunk_id: str,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """切片关联的多模态切图安全流式反向代理（短会话鉴权审计后立即释放连接）"""
    c_uuid = _parse_uuid(chunk_id, "切片")
    async with AsyncSessionLocal() as pre_db:
        user = await authenticate_bearer_header(authorization=authorization, db=pre_db)
        chunk = (await pre_db.execute(select(DocumentChunk).where(DocumentChunk.id == c_uuid))).scalar_one_or_none()
        if not chunk or not chunk.asset_url:
            raise HTTPException(status_code=404, detail="切片无关联图元切图")
        doc = await pre_db.get(Document, chunk.document_id)
        if not doc:
            raise HTTPException(status_code=404, detail="切片所属主文档不存在")
        kb, eff_level = await assert_doc_access(pre_db, user, doc, Permissions.KB_RETRIEVE.value)
        await audit_high_classification_read(
            ctx=user, action="HIGH_CLASSIFICATION_CHUNK_ASSET_READ", doc_id=str(doc.id),
            kb_id=str(kb.id), effective_level=eff_level, extra_details={"chunk_id": chunk_id},
        )
        asset_url = chunk.asset_url
    return await _stream_oss_image(asset_url)


# ==================== 6.1 原文预览与单页高清渲染 ====================

_PDF_DOCUMENT_CACHE = LRUCache(maxsize=128 * 1024 * 1024, getsizeof=len)
_PDF_RENDER_SEM: Optional[asyncio.Semaphore] = None


def _get_pdf_render_sem() -> asyncio.Semaphore:
    global _PDF_RENDER_SEM
    if _PDF_RENDER_SEM is None:
        _PDF_RENDER_SEM = asyncio.Semaphore(max(1, int(settings.PDF_RENDER_CONCURRENCY)))
    return _PDF_RENDER_SEM


async def _fetch_pdf_bytes(raw_oss_url: str) -> bytes:
    if raw_oss_url in _PDF_DOCUMENT_CACHE:
        return _PDF_DOCUMENT_CACHE[raw_oss_url]
    pdf_bytes = await asyncio.to_thread(lambda: b"".join(oss_service.get_object_stream(raw_oss_url)[0]))
    if len(pdf_bytes) <= _PDF_DOCUMENT_CACHE.maxsize:
        _PDF_DOCUMENT_CACHE[raw_oss_url] = pdf_bytes
    return pdf_bytes


@router.get("/{doc_id}/preview")
async def preview_document(
    doc_id: str, range_header: Optional[str] = Header(None, alias="Range"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    ticket: Optional[str] = Query(None, description="单文档短期受限预览票据"),
):
    """文档安全流式预览接口（短会话鉴权审计后立即释放连接，每次 Range 请求均重验双版本与自然到期）"""
    doc_uuid = _parse_uuid(doc_id)
    async with AsyncSessionLocal() as pre_db:
        user = await _authenticate_bearer_or_ticket(doc_id=doc_id, purpose="preview", authorization=authorization, ticket=ticket, db=pre_db)
        doc = (await pre_db.execute(select(Document).where(Document.id == doc_uuid))).scalar_one_or_none()
        if not doc or not doc.raw_oss_url:
            raise HTTPException(status_code=404, detail="未找到文档或未关联 OSS 原文")
        kb, eff_level = await assert_doc_access(pre_db, user, doc, Permissions.KB_RETRIEVE.value)
        await audit_high_classification_read(
            ctx=user, action="HIGH_CLASSIFICATION_PREVIEW_READ", doc_id=doc_id,
            kb_id=str(kb.id), effective_level=eff_level, extra_details={"range": range_header, "document_title": doc.title},
        )
        raw_oss_url = doc.raw_oss_url
        doc_title = doc.title

    ext = Path(doc_title).suffix.lower()
    media_type = "application/pdf" if ext == ".pdf" else ("text/plain; charset=utf-8" if ext in (".md", ".markdown", ".txt") else "application/octet-stream")
    ascii_fallback = "".join(ch if (32 <= ord(ch) < 127 and ch not in {'"', "\\", ";"}) else "_" for ch in doc_title).strip() or f"document{ext or ''}"
    content_disposition = f'inline; filename="{ascii_fallback}"; filename*=utf-8\'\'{quote(doc_title)}'

    if range_header:
        try:
            head_meta = await asyncio.to_thread(oss_service.head_object, raw_oss_url)
            total_len = int(head_meta.get("Content-Length") or head_meta.get("content-length") or 0)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"拉取对象存储元数据失败: {e}")
        parsed_range = _parse_http_byte_range(range_header, total_len)
        if parsed_range is not None:
            start, end = parsed_range
            try:
                part_stream, _, _ = await asyncio.to_thread(oss_service.get_object_stream, raw_oss_url, 65536, (start, end))
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"拉取 OSS 分片失败: {e}")
            return StreamingResponse(
                part_stream, status_code=status.HTTP_206_PARTIAL_CONTENT, media_type=media_type,
                headers={
                    "Content-Disposition": content_disposition, "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{total_len}", "Content-Length": str(end - start + 1),
                    "Cache-Control": PRIVATE_NO_STORE_CACHE,
                },
            )

    try:
        stream_gen, content_length, _ = await asyncio.to_thread(oss_service.get_object_stream, raw_oss_url)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"拉取 OSS 失败: {e}")
    headers = {"Content-Disposition": content_disposition, "Accept-Ranges": "bytes", "Cache-Control": PRIVATE_NO_STORE_CACHE}
    if content_length:
        headers["Content-Length"] = str(content_length)
    return StreamingResponse(stream_gen, media_type=media_type, headers=headers)


@router.get("/{doc_id}/pages/{page_num}")
async def get_document_page_image(
    doc_id: str, page_num: int, scale: float = 2.0,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """文档单页超高精渲染接口（短会话鉴权审计后立即释放连接，命中缓存亦先复核授权与留痕）"""
    doc_uuid = _parse_uuid(doc_id)
    async with AsyncSessionLocal() as pre_db:
        user = await authenticate_bearer_header(authorization=authorization, db=pre_db)
        doc = (await pre_db.execute(select(Document).where(Document.id == doc_uuid))).scalar_one_or_none()
        if not doc or not doc.raw_oss_url:
            raise HTTPException(status_code=404, detail="文档未找到或未关联 OSS 原文")

        kb, eff_level = await assert_doc_access(pre_db, user, doc, Permissions.KB_RETRIEVE.value)
        await audit_high_classification_read(
            ctx=user, action="HIGH_CLASSIFICATION_PAGE_RENDER_READ", doc_id=doc_id,
            kb_id=str(kb.id), effective_level=eff_level, extra_details={"page_num": page_num, "document_title": doc.title},
        )
        doc_title = doc.title
        raw_oss_url = doc.raw_oss_url
    if not doc_title.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="单页图片预览仅支持 PDF 格式文档")

    pdf_bytes = await _fetch_pdf_bytes(raw_oss_url)
    async with _get_pdf_render_sem():
        try:
            png_bytes, total_pages = await render_pdf_page_png(pdf_bytes, page_num, scale)
        except (ValueError, IndexError) as idx_err:
            raise HTTPException(status_code=404, detail=str(idx_err))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"渲染 PDF 单页失败: {e}")
    return StreamingResponse(
        io.BytesIO(png_bytes), media_type="image/png",
        headers={
            "Cache-Control": PRIVATE_NO_STORE_CACHE, "X-Total-Pages": str(total_pages),
            "X-Current-Page": str(page_num), "Access-Control-Expose-Headers": "X-Total-Pages, X-Current-Page",
        },
    )


# ==================== 7. 防重冲突与重试 ====================

@router.post("/{doc_id}/resolve_duplicate", response_model=DuplicateResolveResponse)
async def resolve_duplicate(
    doc_id: str,
    request: DuplicateResolveRequest,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """防重冲突解决决策接口（Checkpointer 跨重启恢复 + 高密防覆盖 + PostgreSQL 原子 CAS）"""
    doc, kb, _, state = await recover_pipeline_from_db_and_checkpoint(db=db, user=user, doc_id=doc_id, action=Permissions.DOC_UPLOAD.value)
    doc_uuid, norm_doc_id = doc.id, str(doc.id)
    kb_uuid, kb_id_str, kb_min_lvl = kb.id, str(kb.id), int(kb.min_classification_level)

    if doc.overall_status != IngestStatus.DUPLICATE_WARNING.value or state is None:
        raise HTTPException(status_code=400, detail="当前流水线并未处于防重冲突挂起状态")
    if request.action not in ("overwrite", "create_new", "cancel"):
        raise HTTPException(status_code=400, detail=f"不支持的防重处理动作: {request.action}")

    if request.action == "cancel":
        cleaned_steps = clear_pending_resume_decision(doc.pipeline_steps)
        cas_res = await db.execute(
            update(Document)
            .where(Document.id == doc_uuid, Document.overall_status == IngestStatus.DUPLICATE_WARNING.value)
            .values(overall_status="cancelled", is_active=False, pipeline_steps=cleaned_steps)
        )
        await db.commit()
        if (cas_res.rowcount or 0) != 1:
            raise HTTPException(status_code=400, detail="当前防重冲突已被处理或状态已变更")
        temp_path = state.get("temp_file_path")
        try:
            try:
                cleanup_doc_temp_files(norm_doc_id, temp_path)
            except Exception as tmp_err:
                logger.warning("[ResolveDuplicate] 取消入库清理临时文件失败 (doc_id=%s): %s", norm_doc_id, type(tmp_err).__name__)
            await delete_doc_checkpoint(norm_doc_id)
        finally:
            state["temp_file_path"] = None
            state["overall_status"] = "cancelled"
            pipeline_manager.update_state(norm_doc_id, state)
        await pipeline_manager.broadcast(norm_doc_id, "pipeline_cancelled", {"doc_id": norm_doc_id, "message": "用户取消重复文档入库"})
        return DuplicateResolveResponse(doc_id=norm_doc_id, status="cancelled", message="已取消入库")

    dedup_res = state.get("dedup_res") or {}
    orig_matched_id: Optional[str] = None
    orig_matched_ver: Optional[int] = None
    decision_id, req_id = str(uuid.uuid4()), get_request_id()

    if request.action == "overwrite":
        if dedup_res.get("is_higher_classification") or dedup_res.get("can_overwrite") is False:
            await record_denial_audit(
                action="DOCUMENT_OVERWRITE_HIGHER_CLASSIFICATION_DENIED", resource_id=norm_doc_id,
                error_msg="禁止低密级上传者覆盖高密级存量文档",
                details={"kb_id": kb_id_str, "user_clearance": user.effective_clearance},
                tenant_id=user.tenant_id, user_id=user.user_id,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="【越权覆盖拦截】命中文档的密级高于您的访问等级，严禁覆盖更新，请选择独立新建或取消",
            )

        orig_matched_id = str(dedup_res.get("matched_doc_id") or "").strip()
        if not orig_matched_id:
            raise HTTPException(status_code=400, detail="当前防重挂起现场缺少原命中文档标识，无法执行覆盖")
        req_matched_id = str(request.matched_doc_id or "").strip()
        if not req_matched_id:
            raise HTTPException(status_code=400, detail="覆盖操作必须显式提供目标命中文档 ID (matched_doc_id)")
        if req_matched_id != orig_matched_id:
            raise HTTPException(status_code=400, detail="请求覆盖的目标文档与当前挂起防重命中文档不一致")

        raw_matched_ver = dedup_res.get("matched_version")
        try:
            expected_ver = int(raw_matched_ver) if (raw_matched_ver is not None and not isinstance(raw_matched_ver, bool)) else 0
        except (ValueError, TypeError):
            expected_ver = 0
        if expected_ver < 1:
            raise HTTPException(status_code=400, detail="当前防重挂起现场缺少有效的原命中文档版本号，无法执行覆盖")

        orig_uuid = _parse_uuid(orig_matched_id, detail="原命中文档 UUID 格式无效，无法执行覆盖")
        if orig_uuid == doc_uuid:
            raise HTTPException(status_code=400, detail="目标命中文档不能与当前待入库文档相同")

        locked_docs: Dict[uuid.UUID, Optional[Document]] = {}
        for lock_uid in sorted([doc_uuid, orig_uuid], key=str):
            locked_docs[lock_uid] = (
                await db.execute(select(Document).where(Document.id == lock_uid).execution_options(populate_existing=True).with_for_update())
            ).scalar_one_or_none()
        locked_doc, old_doc = locked_docs[doc_uuid], locked_docs[orig_uuid]

        if locked_doc is None or locked_doc.overall_status != IngestStatus.DUPLICATE_WARNING.value:
            await db.rollback()
            raise HTTPException(status_code=400, detail="当前防重冲突已被处理或状态已变更")
        if old_doc is None:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="原命中存量文档已被删除，请刷新后重新选择处理方式")
        if old_doc.tenant_id != user.tenant_id or old_doc.kb_id != kb_uuid:
            old_kb_str, old_id_str = str(old_doc.kb_id), str(old_doc.id)
            await db.rollback()
            await record_denial_audit(
                action="DOCUMENT_OVERWRITE_HIGHER_CLASSIFICATION_DENIED", resource_id=old_id_str,
                error_msg="禁止跨租户或跨库覆盖存量文档",
                details={"kb_id": kb_id_str, "old_kb_id": old_kb_str, "user_clearance": user.effective_clearance},
                tenant_id=user.tenant_id, user_id=user.user_id,
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【越权覆盖拦截】禁止跨租户或跨知识库覆盖存量文档")

        old_eff_lvl = max(kb_min_lvl, int(old_doc.classification_level))
        if int(user.effective_clearance) < old_eff_lvl:
            old_id_str = str(old_doc.id)
            await db.rollback()
            await record_denial_audit(
                action="DOCUMENT_OVERWRITE_HIGHER_CLASSIFICATION_DENIED", resource_id=old_id_str,
                error_msg="禁止低密级或跨库覆盖存量高密文档",
                details={"kb_id": kb_id_str, "old_eff_lvl": old_eff_lvl, "user_clearance": user.effective_clearance},
                tenant_id=user.tenant_id, user_id=user.user_id,
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【越权覆盖拦截】您当前密级不足以覆盖该存量高密文档")

        if not old_doc.is_active or old_doc.overall_status != "active":
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="原命中存量文档已归档或失活，请刷新后重新处理")
        if int(old_doc.version or 0) != expected_ver:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="原命中存量文档版本已更新，请重新确认覆盖")

        orig_matched_ver = expected_ver
        updated_steps = _clone_steps_with_pending_resume(
            state, locked_doc,
            {
                "decision_id": decision_id, "kind": "duplicate", "duplicate_decision": request.action,
                "overwrite_doc_id": orig_matched_id, "overwrite_doc_version": orig_matched_ver,
                "uploader_clearance": int(user.effective_clearance), "user_id": user.user_id, "request_id": req_id,
            },
            default_done_before=10,
        )
        locked_doc.overall_status, locked_doc.current_step_index, locked_doc.pipeline_steps = "running", 11, updated_steps
        await db.commit()
    else:
        updated_steps = _clone_steps_with_pending_resume(
            state, doc,
            {
                "decision_id": decision_id, "kind": "duplicate", "duplicate_decision": request.action,
                "overwrite_doc_id": None, "overwrite_doc_version": None,
                "uploader_clearance": int(user.effective_clearance), "user_id": user.user_id, "request_id": req_id,
            },
            default_done_before=10,
        )
        cas_res = await db.execute(
            update(Document)
            .where(Document.id == doc_uuid, Document.overall_status == IngestStatus.DUPLICATE_WARNING.value)
            .values(overall_status="running", current_step_index=11, pipeline_steps=updated_steps)
        )
        await db.commit()
        if (cas_res.rowcount or 0) != 1:
            raise HTTPException(status_code=400, detail="当前防重冲突已被处理或状态已变更")

    if request.action == "overwrite":
        dedup_copy = {**dedup_res, "matched_doc_id": orig_matched_id, "matched_version": orig_matched_ver}
        state.update({
            "force_overwrite": True, "allow_duplicate": False, "uploader_clearance": int(user.effective_clearance),
            "confirmed_overwrite_doc_id": orig_matched_id, "confirmed_overwrite_version": orig_matched_ver, "dedup_res": dedup_copy,
        })
    else:
        state.update({
            "force_overwrite": False, "allow_duplicate": True,
            "confirmed_overwrite_doc_id": None, "confirmed_overwrite_version": None,
        })
    state.update({
        "_decision_id": decision_id, "overall_status": "running", "current_step_index": 11,
        "steps": clear_pending_resume_decision(updated_steps),
    })
    pipeline_manager.update_state(norm_doc_id, state)
    ingest_queue_service.schedule_background_resume(
        ingest_queue_service.resume_after_duplicate_decision(
            norm_doc_id, state, user_id=user.user_id, tenant_id=user.tenant_id, request_id=req_id, decision_id=decision_id,
        )
    )
    return DuplicateResolveResponse(doc_id=norm_doc_id, status="resumed", message=f"已按动作 {request.action} 恢复入库流水线")


@router.post("/{doc_id}/retry")
async def retry_pipeline(
    doc_id: str,
    request: Optional[RetryPipelineRequest] = None,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """流水线失败引导重试（严格限定仅 failed 状态允许原子 CAS 重入队，并隔离提交后投递异常）"""
    doc_uuid = _parse_uuid(doc_id)
    norm_doc_id = str(doc_uuid)
    doc = await db.get(Document, doc_uuid, populate_existing=True)
    if doc is None:
        await pipeline_manager.remove_pipeline_async(norm_doc_id)
        raise HTTPException(status_code=404, detail=f"未找到文档 {doc_id} 的历史现场")
    kb, _ = await assert_doc_access(db, user, doc, Permissions.DOC_UPLOAD.value)
    if doc.overall_status != IngestStatus.FAILED.value:
        raise HTTPException(status_code=400, detail=f"当前文档状态为 {doc.overall_status}，仅失败状态 (failed) 的文档允许手动重试")

    mem_state = pipeline_manager.get_state(norm_doc_id)
    if mem_state is not None:
        candidate_state = {
            **mem_state, "tenant_id": doc.tenant_id, "kb_id": str(kb.id),
            "kb_name": kb.name, "classification_level": int(doc.classification_level),
        }
    else:
        persisted_skip_review = bool(
            isinstance(doc.pipeline_steps, list) and doc.pipeline_steps
            and isinstance(doc.pipeline_steps[0], dict) and doc.pipeline_steps[0].get("skip_review", False)
        )
        candidate_state = get_default_state(
            doc_id=norm_doc_id, file_name=doc.title, department=doc.department_path, category=doc.category,
            tags=doc.tags or [], skip_review=persisted_skip_review, tenant_id=doc.tenant_id, kb_id=str(doc.kb_id),
            kb_name=kb.name, classification_level=int(doc.classification_level),
            created_by=doc.created_by or user.user_id, uploader_clearance=user.effective_clearance,
        )
        candidate_state.update({
            "raw_oss_url": doc.raw_oss_url, "file_hash": doc.file_hash, "enhanced_md_oss_url": doc.enhanced_md_oss_url,
        })

    requested_step = max(1, min(11, int(request.from_step))) if (request and request.from_step) else 1
    effective_from_step = requested_step if (requested_step > 1 and can_safely_jump_to_step(candidate_state, requested_step)) else 1
    raw_steps = (
        candidate_state.get("steps") if isinstance(candidate_state.get("steps"), list) and candidate_state.get("steps")
        else (doc.pipeline_steps if isinstance(doc.pipeline_steps, list) and doc.pipeline_steps else [])
    )
    updated_steps = clear_pending_resume_decision([dict(s) if isinstance(s, dict) else s for s in raw_steps])
    for s in updated_steps:
        if isinstance(s, dict) and (s.get("step_index", 0) >= effective_from_step or s.get("status") == "failed"):
            s.update({"status": "waiting", "error": None, "duration_ms": 0})

    cas_res = await db.execute(
        update(Document)
        .where(Document.id == doc.id, Document.overall_status == IngestStatus.FAILED.value)
        .values(overall_status=IngestStatus.QUEUED.value, current_step_index=effective_from_step, pipeline_steps=updated_steps)
    )
    await db.commit()
    if (cas_res.rowcount or 0) != 1:
        raise HTTPException(status_code=400, detail="当前文档已重新入队或不再处于失败状态")

    candidate_state.update({
        "overall_status": IngestStatus.QUEUED.value, "current_step_index": effective_from_step,
        "error": None, "failed_step": None, "uploader_clearance": user.effective_clearance, "steps": updated_steps,
    })
    pipeline_manager.register_pipeline(norm_doc_id, candidate_state)  # type: ignore[arg-type]

    try:
        stream_msg_id = await ingest_queue_service.enqueue_ingest_task(
            doc_id=norm_doc_id, file_name=candidate_state.get("file_name") or doc.title,
            raw_oss_url=candidate_state.get("raw_oss_url") or doc.raw_oss_url,
            file_hash=candidate_state.get("file_hash") or doc.file_hash,
            department=candidate_state.get("department") or kb.owner_dept_path,
            category=candidate_state.get("category") or doc.category,
            tags=candidate_state.get("tags") or (doc.tags or []),
            skip_review=bool(candidate_state.get("skip_review", False)),
            temp_file_path=candidate_state.get("temp_file_path"), from_step=effective_from_step,
            user_id=user.user_id, tenant_id=user.tenant_id, request_id=get_request_id(),
            kb_id=str(kb.id), classification_level=int(doc.classification_level),
            uploader_clearance=user.effective_clearance,
        )
    except Exception as eq_err:
        logger.warning("[Retry] DB 已提交 queued 但 Redis Stream 投递异常，留待后台孤儿巡检幂等补投 (doc_id=%s): %s", norm_doc_id, eq_err)
        stream_msg_id = f"deferred-{norm_doc_id}"

    retry_hint = f"已重新提交处理，将从第 {effective_from_step} 步继续执行" if effective_from_step > 1 else "已重新提交处理，将从第 1 步重新解析"
    await pipeline_manager.broadcast(norm_doc_id, "pipeline_queued", {
        "doc_id": norm_doc_id, "stream_msg_id": stream_msg_id, "from_step": effective_from_step, "message": retry_hint,
    })
    await record_audit_log(
        action="DOCUMENT_RETRY", resource_id=norm_doc_id, status="SUCCESS",
        details={
            "kb_id": str(kb.id), "requested_from_step": requested_step, "effective_from_step": effective_from_step,
            "operator": user.username, "stream_msg_id": stream_msg_id,
        },
        tenant_id=user.tenant_id, user_id=user.user_id,
    )
    return {"doc_id": norm_doc_id, "task_id": stream_msg_id, "status": "queued", "from_step": effective_from_step, "message": retry_hint}
