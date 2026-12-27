"""src/rag_kb/api/retrieval.py —— 知识检索与智能问答 HTTP 端点层（多维权限 PDP 与高密交付前审计）。"""

import asyncio
import logging
import time
import uuid
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
import anyio
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.api.deps import (
    SESSION_AUTH_ERROR_DETAILS, authenticate_bearer_header, get_current_user_with_db, get_session_auth_error,
)
from rag_kb.api.schemas import (
    ChatQueryRequest, ChatQueryResponse, CitationSource, RetrievedChunk, ThinkingProcess, ThinkingStep,
)
from rag_kb.api.sse import format_sse
from rag_kb.core.authz import EffectiveAuthzContext, audit_high_classification_read, validate_requested_kb_ids
from rag_kb.core.config import settings
from rag_kb.core.constants import Permissions
from rag_kb.core.llm.stream_parser import LLMStreamError, LLMStreamTruncatedError
from rag_kb.core.logging.audit import record_audit_log
from rag_kb.core.rate_limit import acquire_chat_stream_slot, enforce_user_rate_limit, release_chat_stream_slot
from rag_kb.core.security import PromptSecurityError, validate_prompt_security
from rag_kb.db.chat_store import chat_store
from rag_kb.db.session import AsyncSessionLocal, get_db
from rag_search.answer import stream_answer
from rag_search.build import get_retrieval_graph
from rag_search.state import get_default_state

logger = logging.getLogger(__name__)
router = APIRouter(tags=["检索与智能问答"])
_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}


def _strip_raw_oss(items: List[dict]) -> List[dict]:
    return [{k: v for k, v in c.items() if k != "raw_oss_url"} for c in items]


def _sanitize_chat_error(err: Exception) -> Tuple[str, str]:
    """对外与审计统一脱敏：仅透传严格受控文案，严禁按前缀放行内部异常或 SQL 参数。"""
    if isinstance(err, HTTPException):
        if err.status_code < 500:
            msg = str(err.detail)
            return msg, msg
        return "对话服务处理失败，请稍后重试", f"对话服务处理失败 (HTTP {err.status_code})"
    if isinstance(err, (LLMStreamError, PromptSecurityError)):
        msg = str(err)
        return msg, msg
    if isinstance(err, PermissionError):
        msg = "【越权访问拦截】您无权访问或修改该会话"
        return msg, msg
    if isinstance(err, RuntimeError):
        raw = str(err)
        if raw == "模型未输出有效回答内容":
            return raw, raw
        if raw.startswith("流式输出中途传输中断"):
            msg = "流式输出中途传输中断，请稍后重试"
            return msg, msg
    return "对话服务处理失败，请稍后重试", f"对话服务处理失败 ({type(err).__name__})"


def _consume_shielded_task_exc(done_task: "asyncio.Task[Any]") -> None:
    """统一回收屏蔽子任务的非取消异常，防止 Task exception was never retrieved 及原文泄漏。"""
    if done_task.cancelled():
        return
    exc = done_task.exception()
    if exc is not None:
        logger.warning("SSE 收尾清理执行失败 (%s)", type(exc).__name__)


async def _run_shielded(coro: Any, timeout: float = 2.0) -> bool:
    """在单一 asyncio.wait 超时与无超时 AnyIO CancelScope 屏蔽下执行终态审计或槽位释放，仅真实外部取消返回 True。"""
    task = asyncio.ensure_future(coro)
    task.add_done_callback(_consume_shielded_task_exc)
    cancelled = False
    deadline = time.monotonic() + timeout
    with anyio.CancelScope(shield=True):
        while not task.done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                done, _ = await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError:
                cancelled = True
                continue
            if not done:
                break
    if not task.done():
        task.cancel()
        cleanup_deadline = time.monotonic() + 0.2
        with anyio.CancelScope(shield=True):
            while not task.done():
                rem = cleanup_deadline - time.monotonic()
                if rem <= 0:
                    break
                try:
                    done, _ = await asyncio.wait({task}, timeout=rem)
                except asyncio.CancelledError:
                    cancelled = True
                    continue
                if not done:
                    break
        logger.warning("SSE 收尾清理超时中止")
    return cancelled


async def _audit_chat_auth_revoked(
    conversation_id: Optional[str], t0: float, auth_error: str, query: str, aborted_chars: Optional[int] = None,
) -> bool:
    details: Dict[str, object] = {"query": query}
    if aborted_chars is not None:
        details["aborted_chars"] = aborted_chars
    return await _run_shielded(record_audit_log(
        action="RETRIEVAL_CHAT", resource_id=conversation_id,
        duration_ms=int((time.perf_counter() - t0) * 1000),
        status="EXPIRED" if auth_error == "auth_expired" else "REVOKED",
        error_msg=SESSION_AUTH_ERROR_DETAILS[auth_error], details=details,
    ))


class ThinkingProcessBuilder:
    def __init__(self):
        self.active_order: List[str] = []
        self.steps: Dict[str, ThinkingStep] = {}
        self.start_time = time.perf_counter()
        self.retrieve_ms = 0

    def update_step(self, step_payload: dict):
        name = step_payload.get("name")
        if not name:
            return
        if name not in self.steps:
            self.active_order.append(name)
            self.steps[name] = ThinkingStep(
                name=name, status=step_payload.get("status", "执行中..."),
                duration_ms=step_payload.get("duration_ms", 0),
                count_change=step_payload.get("count_change"), summary=step_payload.get("summary"),
            )
            return
        step = self.steps[name]
        step.status = step_payload.get("status", step.status)
        step.duration_ms = step_payload.get("duration_ms", step.duration_ms)
        if step_payload.get("count_change"):
            step.count_change = step_payload.get("count_change")
        if step_payload.get("summary"):
            step.summary = step_payload.get("summary")

    def to_thinking_process(self, total_overall_ms: int = 0) -> ThinkingProcess:
        total_ret = self.retrieve_ms or int((time.perf_counter() - self.start_time) * 1000)
        return ThinkingProcess(
            total_retrieve_ms=total_ret, total_overall_ms=total_overall_ms or total_ret,
            steps=[self.steps[name] for name in self.active_order],
        )


async def _audit_retrieved_high_classification_docs(
    ctx: EffectiveAuthzContext, action: str, final_chunks: List[dict], query: str,
) -> None:
    """命中 L3/L4 高密文档时，在向客户端交付首字节前持久化强制安全审计"""
    seen_docs = set()
    for c in final_chunks:
        lvl = int(c.get("classification_level") or 0)
        doc_id = str(c.get("document_id") or "")
        if lvl >= 3 and doc_id and doc_id not in seen_docs:
            seen_docs.add(doc_id)
            await audit_high_classification_read(
                ctx=ctx, action=action, doc_id=doc_id, kb_id=str(c.get("kb_id") or ""),
                effective_level=lvl, extra_details={"query": query[:200], "document_title": c.get("document_title")},
            )


@router.post("/retrieval/search", response_model=ChatQueryResponse)
async def search_endpoint(
    http_request: Request,
    request: ChatQueryRequest,
    db: AsyncSession = Depends(get_db),
    user: EffectiveAuthzContext = Depends(get_current_user_with_db),
):
    """纯检索接口：接入多维权限 PDP、kb_ids 授权校验、高密交付前审计与 raw_oss_url 剥离"""
    await enforce_user_rate_limit(
        request=http_request, tenant_id=user.tenant_id, user_id=user.user_id,
        scope="retrieval_search", limit=settings.RATE_LIMIT_RETRIEVAL_PER_MINUTE,
    )
    authorized_kb_ids = await validate_requested_kb_ids(db, user, request.kb_ids, action=Permissions.KB_RETRIEVE.value)

    is_safe, error_msg = validate_prompt_security(request.query)
    if not is_safe:
        await record_audit_log(
            action="RETRIEVAL_SEARCH_BLOCKED", resource_id=request.conversation_id,
            status="BLOCKED", error_msg=error_msg, details={"query": request.query},
        )
        raise HTTPException(status_code=400, detail=f"【安全合规拦截】{error_msg}")

    if request.conversation_id:
        if not await chat_store.get_session(request.conversation_id, tenant_id=user.tenant_id, user_id=user.user_id, db=db):
            raise HTTPException(status_code=404, detail="未找到该会话或无权访问他人会话")
        history_dicts = await chat_store.build_authorized_history(request.conversation_id, user, max_messages=6, db=db)
    else:
        history_dicts = []

    builder = ThinkingProcessBuilder()
    try:
        from rag_kb.services.mcp.server import execute_core_hybrid_retrieval

        latest_state, thinking_steps, citations_raw, retrieve_ms = await execute_core_hybrid_retrieval(
            query=request.query, authz_ctx=user, kb_ids=authorized_kb_ids,
            conversation_id=request.conversation_id, history=history_dicts,
            category_scope=request.category_scope, tags_scope=request.tags_scope,
            scene_type=request.scene_type, enable_hyde=request.enable_hyde,
        )
        for st in thinking_steps:
            builder.update_step(st)
        builder.retrieve_ms = retrieve_ms
        thinking_process = builder.to_thinking_process()

        final_chunks_raw = latest_state.get("results") or latest_state.get("final_chunks", [])
        await _audit_retrieved_high_classification_docs(
            ctx=user, action="HIGH_CLASSIFICATION_RETRIEVAL_READ", final_chunks=final_chunks_raw, query=request.query,
        )

        citations = [CitationSource(**c) for c in _strip_raw_oss(citations_raw)]
        final_chunks = [
            RetrievedChunk(
                chunk_id=c["chunk_id"], document_id=c["document_id"], document_title=c.get("document_title", ""),
                kb_id=c.get("kb_id"), kb_name=c.get("kb_name"), kb_full_path=c.get("kb_full_path"),
                classification_level=c.get("classification_level"), chunk_index=c.get("chunk_index", 0),
                chunk_label=c.get("chunk_label", ""), content=c.get("content", ""), page_idx=c.get("page_idx", 0),
                bbox=c.get("bbox", []), breadcrumb=c.get("breadcrumb", []),
                asset_url=f"/api/v1/chunks/{c['chunk_id']}/asset" if c.get("asset_url") else None,
                department_path=c.get("department_path", ""), score=c.get("score", 0.0),
                channel_ranks=c.get("channel_ranks", {}), dense_embedding=c.get("dense_embedding"), remark=c.get("remark"),
            )
            for c in final_chunks_raw
        ]
        await record_audit_log(
            action="RETRIEVAL_SEARCH", resource_id=request.conversation_id,
            duration_ms=builder.retrieve_ms, status="SUCCESS",
            details={
                "query": request.query,
                "kb_ids": [str(k) for k in authorized_kb_ids] if authorized_kb_ids else None,
                "chunks_count": len(final_chunks), "citations_count": len(citations),
            },
        )
        return ChatQueryResponse(
            conversation_id=request.conversation_id, rewritten_query=latest_state.get("rewritten_query", request.query),
            answer="", thinking=thinking_process, citations=citations, final_chunks=final_chunks,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"检索执行失败: {e}", exc_info=True)
        await record_audit_log(
            action="RETRIEVAL_SEARCH", resource_id=request.conversation_id,
            status="FAILED", error_msg=str(e), details={"query": request.query},
        )
        raise HTTPException(status_code=500, detail=f"检索服务异常: {str(e)}")


@router.post("/retrieval/chat")
async def chat_endpoint(
    http_request: Request,
    request: ChatQueryRequest,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """阶段 1 ~ 8 智能问答流式接口（预检短会话立即归还连接池 + 历史复核 + 高密交付前审计 + SSE 实时复核）"""
    history_dicts: List[Dict[str, str]] = []
    session_existed = False
    async with AsyncSessionLocal() as pre_db:
        user = await authenticate_bearer_header(authorization=authorization, db=pre_db)
        await enforce_user_rate_limit(
            request=http_request, tenant_id=user.tenant_id, user_id=user.user_id,
            scope="retrieval_chat", limit=settings.RATE_LIMIT_RETRIEVAL_PER_MINUTE,
        )
        authorized_kb_ids = await validate_requested_kb_ids(pre_db, user, request.kb_ids, action=Permissions.KB_RETRIEVE.value)
        if request.conversation_id:
            try:
                session_existed = await chat_store.assert_session_owner_or_creatable(
                    request.conversation_id, tenant_id=user.tenant_id, user_id=user.user_id, db=pre_db,
                )
            except PermissionError as pe:
                raise HTTPException(status_code=403, detail=str(pe))
            if session_existed:
                history_dicts = await chat_store.build_authorized_history(request.conversation_id, user, max_messages=6, db=pre_db)

    active_stream_slot = await acquire_chat_stream_slot(tenant_id=user.tenant_id, user_id=user.user_id)
    try:
        initial_state = get_default_state(
            query=request.query, conversation_id=request.conversation_id, history=history_dicts,
            authz_filter_spec=user, kb_ids=authorized_kb_ids, category_scope=request.category_scope,
            tags_scope=request.tags_scope, scene_type=request.scene_type, enable_hyde=request.enable_hyde,
        )

        is_safe, error_msg = validate_prompt_security(request.query)
        if not is_safe:
            async def blocked_stream() -> AsyncGenerator[str, None]:
                t0 = time.perf_counter()
                stream_finished = False
                try:
                    block_reply = f"【安全合规拦截】{error_msg}"
                    if request.conversation_id:
                        await chat_store.append_turn(
                            request.conversation_id,
                            user_content=request.query,
                            assistant_content=block_reply,
                            source_doc_ids=[],
                            tenant_id=user.tenant_id,
                            user_id=user.user_id,
                            require_existing=session_existed,
                        )
                    cancelled = await _run_shielded(record_audit_log(
                        action="RETRIEVAL_CHAT_BLOCKED", resource_id=request.conversation_id,
                        status="BLOCKED", error_msg=error_msg, details={"query": request.query},
                    ))
                    stream_finished = True
                    if cancelled:
                        raise asyncio.CancelledError()
                    yield format_sse("message", {"content": block_reply})
                    yield format_sse("done", {"total_overall_ms": 1, "total_retrieve_ms": 0})
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    client_msg, audit_msg = _sanitize_chat_error(err)
                    logger.error("记录合规拒绝轮次失败: %s", audit_msg)
                    cancelled = await _run_shielded(record_audit_log(
                        action="RETRIEVAL_CHAT", resource_id=request.conversation_id,
                        duration_ms=int((time.perf_counter() - t0) * 1000),
                        status="FAILED", error_msg=audit_msg,
                        details={"query": request.query, "blocked_stage": True},
                    ))
                    stream_finished = True
                    if cancelled:
                        raise asyncio.CancelledError()
                    yield format_sse("error", {"error": client_msg})
                finally:
                    if not stream_finished:
                        await _run_shielded(record_audit_log(
                            action="RETRIEVAL_CHAT", resource_id=request.conversation_id,
                            duration_ms=int((time.perf_counter() - t0) * 1000),
                            status="ABORTED", error_msg="客户端断开连接，合规拦截响应已中止",
                            details={"query": request.query, "blocked_stage": True},
                        ))
                    await _run_shielded(release_chat_stream_slot(user.tenant_id, user.user_id, active_stream_slot))

            return StreamingResponse(blocked_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)
    except BaseException:
        await _run_shielded(release_chat_stream_slot(user.tenant_id, user.user_id, active_stream_slot))
        raise

    async def chat_event_stream() -> AsyncGenerator[str, None]:
        t0 = time.perf_counter()
        citations: List[dict] = []
        final_chunks: List[dict] = []
        used_doc_ids: List[str] = []
        watched_doc_uuids: List[uuid.UUID] = []
        full_answer_parts: List[str] = []
        full_reasoning_parts: List[str] = []
        moderation_meta: Dict[str, Any] = {}
        builder = ThinkingProcessBuilder()
        last_revocation_check = t0
        stream_finished = False

        async def _get_auth_error(force: bool = False) -> Optional[str]:
            nonlocal last_revocation_check
            now_mono = time.perf_counter()
            if not force and (now_mono - last_revocation_check) < 0.8:
                return None
            last_revocation_check = now_mono
            return await get_session_auth_error(
                user, token_iat_ms=user.token_iat_ms, token_exp=user.token_exp,
                watched_doc_ids=watched_doc_uuids or None,
            )

        try:
            auth_error = await _get_auth_error(force=True)
            if auth_error:
                cancelled = await _audit_chat_auth_revoked(request.conversation_id, t0, auth_error, request.query)
                stream_finished = True
                if cancelled:
                    raise asyncio.CancelledError()
                yield format_sse(auth_error, {"detail": SESSION_AUTH_ERROR_DETAILS[auth_error]})
                return

            graph = get_retrieval_graph()
            latest_state = initial_state
            pending_citations_to_emit: Optional[List[dict]] = None
            async for mode, chunk in graph.astream(initial_state, stream_mode=["custom", "values"]):
                auth_error = await _get_auth_error()
                if auth_error:
                    cancelled = await _audit_chat_auth_revoked(request.conversation_id, t0, auth_error, request.query)
                    stream_finished = True
                    if cancelled:
                        raise asyncio.CancelledError()
                    yield format_sse(auth_error, {"detail": SESSION_AUTH_ERROR_DETAILS[auth_error]})
                    return
                if mode == "custom" and isinstance(chunk, dict):
                    if chunk.get("type") == "thinking_step" and "step" in chunk:
                        builder.update_step(chunk["step"])
                        yield format_sse("thinking", builder.to_thinking_process().model_dump())
                    elif chunk.get("type") == "citations" and "citations" in chunk:
                        # 延后至高密审计持久化完成后再下发 citations，确保交付首字节前完成留痕
                        pending_citations_to_emit = _strip_raw_oss(chunk["citations"])
                elif mode == "values" and isinstance(chunk, dict):
                    latest_state = chunk

            builder.retrieve_ms = int((time.perf_counter() - t0) * 1000)
            final_chunks = latest_state.get("results") or latest_state.get("final_chunks", [])
            citations = pending_citations_to_emit or _strip_raw_oss(latest_state.get("citations") or [])
            used_doc_ids = sorted({str(c["document_id"]) for c in final_chunks if c.get("document_id")})
            for did in used_doc_ids:
                try:
                    watched_doc_uuids.append(uuid.UUID(did))
                except ValueError:
                    pass

            # 交付 citations 与首字前：先复核权限版本/自然到期 + 强制落盘 L3/L4 高密访问审计
            auth_error = await _get_auth_error(force=True)
            if auth_error:
                cancelled = await _audit_chat_auth_revoked(request.conversation_id, t0, auth_error, request.query)
                stream_finished = True
                if cancelled:
                    raise asyncio.CancelledError()
                yield format_sse(auth_error, {"detail": SESSION_AUTH_ERROR_DETAILS[auth_error]})
                return
            await _audit_retrieved_high_classification_docs(
                ctx=user, action="HIGH_CLASSIFICATION_CHAT_READ", final_chunks=final_chunks, query=request.query,
            )
            if citations:
                yield format_sse("citations", citations)

            async for evt_type, token in stream_answer(
                request.query, final_chunks, citations, moderation_meta=moderation_meta,
            ):
                auth_error = await _get_auth_error()
                if auth_error:
                    cancelled = await _audit_chat_auth_revoked(
                        request.conversation_id, t0, auth_error, request.query,
                        aborted_chars=len("".join(full_answer_parts)),
                    )
                    stream_finished = True
                    if cancelled:
                        raise asyncio.CancelledError()
                    yield format_sse(auth_error, {"detail": SESSION_AUTH_ERROR_DETAILS[auth_error]})
                    return
                if evt_type == "reasoning":
                    full_reasoning_parts.append(token)
                    yield format_sse("reasoning", {"content": token})
                else:
                    full_answer_parts.append(token)
                    yield format_sse("message", {"content": token})

            full_answer, full_reasoning = "".join(full_answer_parts), "".join(full_reasoning_parts)
            total_overall_ms = int((time.perf_counter() - t0) * 1000)

            if moderation_meta.get("fused"):
                cancelled = await _run_shielded(record_audit_log(
                    action="RETRIEVAL_CHAT", resource_id=request.conversation_id, duration_ms=total_overall_ms,
                    status="BLOCKED", error_msg=moderation_meta.get("fuse_message"),
                    details={
                        "query": request.query, "partial_answer_length": len(full_answer),
                        "citations_count": len(citations), "source_doc_ids": used_doc_ids,
                        "moderated_fuse": True,
                    },
                ))
                stream_finished = True
                if cancelled:
                    raise asyncio.CancelledError()
                yield format_sse("done", {"total_overall_ms": total_overall_ms, "total_retrieve_ms": builder.retrieve_ms})
                return

            if not full_answer.strip():
                raise RuntimeError("模型未输出有效回答内容")

            # 落库与交付 done 前最终强复核权限版本/自然到期
            auth_error = await _get_auth_error(force=True)
            if auth_error:
                cancelled = await _audit_chat_auth_revoked(
                    request.conversation_id, t0, auth_error, request.query,
                    aborted_chars=len(full_answer),
                )
                stream_finished = True
                if cancelled:
                    raise asyncio.CancelledError()
                yield format_sse(auth_error, {"detail": SESSION_AUTH_ERROR_DETAILS[auth_error]})
                return

            thinking_payload = builder.to_thinking_process(total_overall_ms=total_overall_ms).model_dump()
            if request.conversation_id:
                await chat_store.append_turn(
                    request.conversation_id,
                    user_content=request.query,
                    assistant_content=full_answer,
                    citations=citations,
                    source_doc_ids=used_doc_ids,
                    reasoning_content=full_reasoning or None,
                    thinking_process=thinking_payload or None,
                    tenant_id=user.tenant_id,
                    user_id=user.user_id,
                    require_existing=session_existed,
                )

            cancelled = await _run_shielded(record_audit_log(
                action="RETRIEVAL_CHAT", resource_id=request.conversation_id, duration_ms=total_overall_ms,
                status="SUCCESS",
                details={
                    "query": request.query, "answer_length": len(full_answer),
                    "citations_count": len(citations), "source_doc_ids": used_doc_ids,
                },
            ))
            stream_finished = True
            if cancelled:
                raise asyncio.CancelledError()
            yield format_sse("done", {"total_overall_ms": total_overall_ms, "total_retrieve_ms": builder.retrieve_ms})
        except asyncio.CancelledError:
            raise
        except HTTPException as http_err:
            client_msg, audit_msg = _sanitize_chat_error(http_err)
            cancelled = await _run_shielded(record_audit_log(
                action="RETRIEVAL_CHAT", resource_id=request.conversation_id,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                status="FAILED", error_msg=audit_msg,
                details={
                    "query": request.query, "partial_answer_length": len("".join(full_answer_parts)),
                    "citations_count": len(citations), "source_doc_ids": used_doc_ids,
                    "http_status": http_err.status_code,
                },
            ))
            stream_finished = True
            if cancelled:
                raise asyncio.CancelledError()
            yield format_sse("error", {"error": client_msg})
        except Exception as err:
            client_msg, audit_msg = _sanitize_chat_error(err)
            logger.error("问答推流异常: %s", audit_msg)
            cancelled = await _run_shielded(record_audit_log(
                action="RETRIEVAL_CHAT", resource_id=request.conversation_id,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                status="FAILED", error_msg=audit_msg,
                details={
                    "query": request.query, "partial_answer_length": len("".join(full_answer_parts)),
                    "citations_count": len(citations), "source_doc_ids": used_doc_ids,
                    "truncated": isinstance(err, LLMStreamTruncatedError),
                },
            ))
            stream_finished = True
            if cancelled:
                raise asyncio.CancelledError()
            yield format_sse("error", {"error": client_msg})
        finally:
            if not stream_finished:
                await _run_shielded(record_audit_log(
                    action="RETRIEVAL_CHAT", resource_id=request.conversation_id,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    status="ABORTED", error_msg="客户端断开连接，流式回答已中止",
                    details={
                        "query": request.query, "partial_answer_length": len("".join(full_answer_parts)),
                        "citations_count": len(citations), "source_doc_ids": used_doc_ids,
                    },
                ))
            await _run_shielded(release_chat_stream_slot(user.tenant_id, user.user_id, active_stream_slot))

    return StreamingResponse(chat_event_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)
