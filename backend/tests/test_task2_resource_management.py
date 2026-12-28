"""任务二（资源管理优化）回归测试：SSE/流式短会话连接池释放与已完成入库任务状态摘要压缩。"""

import asyncio
import gc
import uuid
import weakref
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, update

from rag_kb.api.deps import restore_user_access, revoke_user_access
from rag_kb.api.retrieval import router as retrieval_router
from rag_kb.api.routes import router as documents_router, router_chunks
from rag_kb.api.sse import IngestPipelineManager, pipeline_manager
from rag_kb.core.config import settings
from rag_kb.core.constants import IngestStatus
from rag_kb.db.chat_store import chat_store
from rag_kb.db.models import ChatSession, Document, DocumentChunk, DocumentReviewItem
from rag_kb.db.session import AsyncSessionLocal, engine
from rag_kb.graph.edges import can_safely_jump_to_step
from rag_kb.graph.state import get_default_state
from rag_kb.services.mcp.server import build_core_document_status_snapshot
from rag_kb.services.pipeline.ingest_queue import ingest_queue_service
from test_step13_multidim_kb_authz import _stage1_ephemeral_env
from test_task1_data_correctness import _stream_asgi_sse

pytestmark = pytest.mark.usefixtures("local_rsa_jwt_env")


class _TrackableList(list):
    pass


class _TrackableDict(dict):
    pass


def _build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(documents_router, prefix="/api/v1")
    app.include_router(router_chunks, prefix="/api/v1")
    app.include_router(retrieval_router, prefix="/api/v1")
    return app


@pytest.mark.asyncio
async def test_01_sse_and_streaming_endpoints_do_not_hold_db_pool_connections():
    app = _build_app()
    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, uid, tok = env["kb_id"], env["user_id"], env["token"]
        headers = {"Authorization": f"Bearer {tok}"}

        doc_id = uuid.uuid4()
        chunk_id = uuid.uuid4()
        sess = await chat_store.create_session(tenant_id=t_id, user_id=str(uid), title="资源测试会话")
        sess_id = sess["id"]

        async with AsyncSessionLocal() as db:
            db.add(Document(
                id=doc_id, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                title="pool_test.pdf", file_hash=f"hp_{doc_id.hex}", raw_oss_url="https://oss.invalid/pool.pdf",
                department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                overall_status="running", current_step_index=2,
                pipeline_steps=get_default_state(doc_id=str(doc_id), file_name="pool_test.pdf")["steps"],
                is_active=False,
            ))
            await db.flush()
            db.add(DocumentChunk(
                id=chunk_id, document_id=doc_id, chunk_index=0, chunk_label="sec_0", content="连接池测试切片",
                is_code=False, is_table=False, table_html=None, dense_embedding=[0.01] * 1024,
                sparse_vector={"t": 1.0},
                page_idx=0, bbox=[], breadcrumb=["p"], asset_url="https://oss.invalid/img.png",
                department_path=dept_path,
            ))
            db.add(DocumentReviewItem(
                id=uuid.uuid4(), document_id=doc_id, item_key="img_1", type="image", title="图1",
                page_idx=0, display_page=1, line_number=1, asset_url="https://oss.invalid/rev.png",
                raw_content=None, vlm_description="desc", user_description=None, remark=None, status="pending",
            ))
            await db.commit()

        try:
            baseline = engine.pool.checkedout()

            # 1a. 文档 SSE 长连接挂起期间连接池零占用 + 实时吊销触发 auth_revoked
            checkedout_during_doc_sse: List[int] = []

            async def _revoke_after_doc_init(frame: Dict[str, Any]):
                if frame["event"] == "initial_state":
                    checkedout_during_doc_sse.append(engine.pool.checkedout())
                    await revoke_user_access(str(uid))

            pending_tasks: List[asyncio.Task[Any]] = []
            st_doc, frames_doc = await _stream_asgi_sse(
                app, "GET", f"/api/v1/documents/{doc_id}/events", headers,
                on_frame=lambda f: pending_tasks.append(asyncio.create_task(_revoke_after_doc_init(f))),
                stop_events=("auth_revoked", "auth_expired"),
                stop_terminal_snapshot=False,
                timeout=8.0,
            )
            await asyncio.gather(*pending_tasks)
            from rag_kb.api.deps import PERM_CHANGED_USER_KEY_PREFIX
            from rag_kb.core.redis_client import get_redis_client
            await restore_user_access(str(uid))
            await get_redis_client().delete(f"{PERM_CHANGED_USER_KEY_PREFIX}{uid}")
            assert st_doc == 200
            assert checkedout_during_doc_sse == [baseline]
            assert frames_doc[-1]["event"] == "auth_revoked"

            # 1b. 问答 SSE 长连接挂起期间连接池零占用 + 实时吊销触发 auth_revoked
            class _FakeRetrievalGraph:
                async def astream(self, _state, stream_mode=None):
                    yield ("values", {"results": [], "citations": []})

            checkedout_during_chat_sse: List[int] = []
            revoked_chat = asyncio.Event()

            async def _streaming_answer(*_args, **_kwargs):
                yield ("message", "第一段")
                checkedout_during_chat_sse.append(engine.pool.checkedout())
                await revoke_user_access(str(uid))
                revoked_chat.set()
                await asyncio.sleep(1.0)
                yield ("message", "第二段不应到达")

            with (
                patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                patch("rag_kb.api.retrieval.stream_answer", side_effect=_streaming_answer),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-pool")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()),
            ):
                st_chat, frames_chat = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "连接池测试问题", "conversation_id": sess_id},
                    stop_events=("auth_revoked", "auth_expired", "done", "error"),
                    timeout=8.0,
                )
            await restore_user_access(str(uid))
            await get_redis_client().delete(f"{PERM_CHANGED_USER_KEY_PREFIX}{uid}")
            assert st_chat == 200
            assert checkedout_during_chat_sse == [baseline]
            assert frames_chat[-1]["event"] == "auth_revoked"
            assert not any("第二段不应到达" in str(f["data"]) for f in frames_chat)

            # 1c. preview / chunk asset / review asset / page render 进入 OSS/渲染时连接池零占用
            checkedout_in_oss: List[tuple[str, int]] = []

            def _fake_oss_stream(url: str, *_args, **_kwargs):
                checkedout_in_oss.append((url, engine.pool.checkedout()))
                return (iter([b"ok"]), 2, "test.png")

            async def _fake_render_png(_pdf_bytes: bytes, _page: int, _scale: float):
                checkedout_in_oss.append(("render", engine.pool.checkedout()))
                return b"png", 1

            with (
                patch("rag_kb.api.routes.oss_service.get_object_stream", side_effect=_fake_oss_stream),
                patch("rag_kb.api.routes.render_pdf_page_png", side_effect=_fake_render_png),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    r_prev = await client.get(f"/api/v1/documents/{doc_id}/preview", headers=headers)
                    r_chk = await client.get(f"/api/v1/chunks/{chunk_id}/asset", headers=headers)
                    r_rev = await client.get(f"/api/v1/documents/{doc_id}/review-items/img_1/asset", headers=headers)
                    r_pg = await client.get(f"/api/v1/documents/{doc_id}/pages/1", headers=headers)
            assert (r_prev.status_code, r_chk.status_code, r_rev.status_code, r_pg.status_code) == (200, 200, 200, 200)
            assert all(cnt == baseline for _, cnt in checkedout_in_oss), checkedout_in_oss

            # 1d. search_endpoint 复用请求级 db 会话调用 chat_store.get_session(..., db=db)
            seen_db_args: List[Any] = []
            orig_get_session = chat_store.get_session

            async def _spy_get_session(*args, **kwargs):
                seen_db_args.append(kwargs.get("db"))
                return await orig_get_session(*args, **kwargs)

            with (
                patch("rag_kb.api.retrieval.chat_store.get_session", side_effect=_spy_get_session),
                patch("rag_kb.services.mcp.server.execute_core_hybrid_retrieval", new=AsyncMock(return_value=({"rewritten_query": "q", "results": []}, [], [], 5))),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    r_srch = await client.post("/api/v1/retrieval/search", json={"query": "q", "conversation_id": sess_id}, headers=headers)
            assert r_srch.status_code == 200
            assert len(seen_db_args) == 1 and seen_db_args[0] is not None
        finally:
            await restore_user_access(str(uid))
            await pipeline_manager.remove_pipeline_async(str(doc_id))
            async with AsyncSessionLocal() as db:
                await db.execute(delete(ChatSession).where(ChatSession.id == uuid.UUID(sess_id)))
                await db.commit()


@pytest.mark.asyncio
async def test_02_completed_and_cancelled_ingest_compacts_large_objects_without_breaking_recovery_or_review():
    app = _build_app()
    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, uid, tok = env["kb_id"], env["user_id"], env["token"]
        headers = {"Authorization": f"Bearer {tok}"}

        doc_done_id = uuid.uuid4()
        doc_cancel_id = uuid.uuid4()
        doc_failed_id = uuid.uuid4()
        doc_review_id = uuid.uuid4()
        tmp_dir = Path(settings.DATA_PARSED_DIR) / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_done = tmp_dir / f"{doc_done_id}_done.pdf"
        tmp_cancel = tmp_dir / f"{doc_cancel_id}_cancel.pdf"
        tmp_done.write_bytes(b"done-temp")
        tmp_cancel.write_bytes(b"cancel-temp")

        def _make_heavy_state(did: uuid.UUID, status_val: str, tmp_path: Path | None):
            st = get_default_state(
                doc_id=str(did), file_name="heavy.pdf", department=dept_path,
                tenant_id=t_id, kb_id=str(kb_id), classification_level=2, uploader_clearance=2,
                temp_file_path=str(tmp_path) if tmp_path else None,
            )
            dense = _TrackableList([[0.1] * 1024 for _ in range(4)])
            chunks = _TrackableList([{"chunk_index": i, "content": "x" * 2048} for i in range(4)])
            parse_res = _TrackableDict({"pages": ["p" * 2048]})
            pending = _TrackableList([{"item_id": "img_1", "raw_content": "r" * 2048}])
            st.update({
                "overall_status": status_val,
                "current_step_index": 11 if status_val in ("completed", "failed", "duplicate_warning") else 7,
                "raw_oss_url": "https://oss.invalid/heavy.pdf",
                "file_hash": f"hh_{did.hex}",
                "md_content": "M" * 4096,
                "enhanced_md_content": "E" * 4096,
                "content_list": [{"text": "c" * 2048}],
                "dense_embeddings": dense,
                "sparse_vectors": [{"k": 1.0} for _ in range(4)],
                "raw_chunks": chunks,
                "parse_res": parse_res,
                "pending_reviews": pending,
                "version": 2,
            })
            return st, (weakref.ref(dense), weakref.ref(chunks), weakref.ref(parse_res), weakref.ref(pending))

        async with AsyncSessionLocal() as db:
            for did, title, status_val, is_act in (
                (doc_done_id, "done.pdf", "active", True),
                (doc_cancel_id, "cancel.pdf", "duplicate_warning", False),
                (doc_failed_id, "failed.pdf", "failed", False),
                (doc_review_id, "review.pdf", "review", False),
            ):
                db.add(Document(
                    id=did, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                    title=title, file_hash=f"ht2_{did.hex}", raw_oss_url="https://oss.invalid/heavy.pdf",
                    department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                    overall_status=status_val, current_step_index=11 if status_val == "active" else 7,
                    pipeline_steps=get_default_state(doc_id=str(did), file_name=title)["steps"],
                    version=2 if did == doc_done_id else 1, is_active=is_act,
                ))
            await db.flush()
            db.add(DocumentReviewItem(
                id=uuid.uuid4(), document_id=doc_done_id, item_key="img_done", type="image", title="完成图",
                page_idx=0, display_page=1, line_number=1, asset_url="https://oss.invalid/done.png",
                raw_content=None, vlm_description="已完成描述", user_description="人工修正", remark=None, status="modified",
            ))
            await db.commit()

        try:
            # 2a. completed 经 _finalize_post_graph_state：先删磁盘临时文件，再压缩释放全部大对象，仍可返回快照与 DB 审核项
            st_done, done_refs = _make_heavy_state(doc_done_id, IngestStatus.COMPLETED.value, tmp_done)
            pipeline_manager._active_states[str(doc_done_id)] = st_done  # 模拟图执行期内存持有完整态
            await ingest_queue_service._finalize_post_graph_state(str(doc_done_id), st_done)
            del st_done
            gc.collect()
            assert not tmp_done.exists()
            assert all(ref() is None for ref in done_refs)
            comp_done = pipeline_manager.get_state(str(doc_done_id))
            assert comp_done is not None
            assert comp_done["chunk_count"] == 4 and comp_done["version"] == 2
            assert "dense_embeddings" not in comp_done and "raw_chunks" not in comp_done and "md_content" not in comp_done
            _, comp_evt = ingest_queue_service._build_completed_event(str(doc_done_id), comp_done)
            assert comp_evt["chunk_count"] == 4 and comp_evt["version"] == 2

            from rag_kb.api.deps import authenticate_bearer_header
            async with AsyncSessionLocal() as db:
                auth_ctx = await authenticate_bearer_header(authorization=f"Bearer {tok}", db=db)
                snap = await build_core_document_status_snapshot(db=db, user=auth_ctx, doc_id=str(doc_done_id))
            assert snap.overall_status == "completed"
            assert len(snap.pending_reviews) == 1 and snap.pending_reviews[0].item_id == "img_done"

            # 2b. duplicate_warning -> resolve_duplicate(cancel)：先删磁盘临时文件，再压缩释放大对象
            st_cancel, cancel_refs = _make_heavy_state(doc_cancel_id, IngestStatus.DUPLICATE_WARNING.value, tmp_cancel)
            st_cancel["dedup_res"] = {"is_duplicate": True, "matched_doc_id": str(doc_done_id), "matched_version": 2}
            fake_snap = MagicMock()
            fake_snap.values = dict(st_cancel)
            fake_snap.tasks = []
            fake_graph = MagicMock()
            fake_graph.aget_state = AsyncMock(return_value=fake_snap)
            with (
                patch("rag_kb.graph.build.get_ingest_graph", return_value=fake_graph),
                patch("rag_kb.api.routes.delete_doc_checkpoint", new=AsyncMock()),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    r_cancel = await client.post(f"/api/v1/documents/{doc_cancel_id}/resolve_duplicate", json={"action": "cancel"}, headers=headers)
            assert r_cancel.status_code == 200
            del st_cancel, fake_snap, fake_graph
            gc.collect()
            assert not tmp_cancel.exists()
            assert all(ref() is None for ref in cancel_refs)
            comp_cancel = pipeline_manager.get_state(str(doc_cancel_id))
            assert comp_cancel is not None and comp_cancel["overall_status"] == "cancelled"
            assert "dense_embeddings" not in comp_cancel and "raw_chunks" not in comp_cancel

            # 2c. failed 与 review 绝不可压缩，断点重试与人工审核字段必须完整保留
            st_failed, _ = _make_heavy_state(doc_failed_id, IngestStatus.FAILED.value, None)
            pipeline_manager.update_state(str(doc_failed_id), st_failed)
            assert pipeline_manager.compact_state(str(doc_failed_id)) is st_failed
            assert pipeline_manager.converge_terminal_state(str(doc_failed_id), IngestStatus.FAILED.value, evict=False) is st_failed
            kept_failed = pipeline_manager.get_state(str(doc_failed_id))
            assert kept_failed is not None and len(kept_failed["dense_embeddings"]) == 4 and len(kept_failed["raw_chunks"]) == 4
            assert can_safely_jump_to_step(kept_failed, 11) is True

            st_review, _ = _make_heavy_state(doc_review_id, IngestStatus.REVIEW.value, None)
            pipeline_manager.update_state(str(doc_review_id), st_review)
            assert pipeline_manager.compact_state(str(doc_review_id)) is st_review
            kept_review = pipeline_manager.get_state(str(doc_review_id))
            assert kept_review is not None and len(kept_review["pending_reviews"]) == 1 and kept_review["md_content"]

            # 2d. 取消入库提交后 delete_doc_checkpoint 抛出 CancelledError -> 本地仍置 cancelled、释放大对象并可被 LRU 淘汰
            doc_cancel_err_id = uuid.uuid4()
            doc_active_lag_id = uuid.uuid4()
            doc_hist_done_id = uuid.uuid4()
            doc_hist_cancel_id = uuid.uuid4()
            doc_lag_ce_id = uuid.uuid4()
            doc_xproc_done_id = uuid.uuid4()
            doc_xproc_cancel_id = uuid.uuid4()
            doc_sync_ce_id = uuid.uuid4()
            doc_dir_err_ok_id = uuid.uuid4()
            doc_dir_err_ce_id = uuid.uuid4()
            tmp_sync_ce = tmp_dir / f"{doc_sync_ce_id}_sync_ce.pdf"
            tmp_sync_ce.write_bytes(b"sync-ce-temp")
            async with AsyncSessionLocal() as db:
                for did, title, st_val, is_act in (
                    (doc_cancel_err_id, "cancel_err.pdf", "duplicate_warning", False),
                    (doc_active_lag_id, "active_lag.pdf", "active", True),
                    (doc_lag_ce_id, "lag_ce.pdf", "active", True),
                    (doc_xproc_done_id, "xproc_done.pdf", "duplicate_warning", False),
                    (doc_xproc_cancel_id, "xproc_cancel.pdf", "duplicate_warning", False),
                    (doc_sync_ce_id, "sync_ce.pdf", "active", True),
                    (doc_dir_err_ok_id, "dir_err_ok.pdf", "active", True),
                    (doc_dir_err_ce_id, "dir_err_ce.pdf", "active", True),
                ):
                    db.add(Document(
                        id=did, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                        title=title, file_hash=f"ht2e_{did.hex}", raw_oss_url="https://oss.invalid/heavy.pdf",
                        department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                        overall_status=st_val, current_step_index=11 if is_act else 7,
                        pipeline_steps=get_default_state(doc_id=str(did), file_name=title)["steps"],
                        version=1, is_active=is_act,
                    ))
                await db.commit()

            try:
                from rag_kb.api.routes import resolve_duplicate
                from rag_kb.api.schemas import DuplicateResolveRequest

                st_ce, ce_refs = _make_heavy_state(doc_cancel_err_id, IngestStatus.DUPLICATE_WARNING.value, None)
                st_ce["dedup_res"] = {"is_duplicate": True, "matched_doc_id": str(doc_done_id), "matched_version": 2}
                snap_ce = MagicMock()
                snap_ce.values = dict(st_ce)
                snap_ce.tasks = []
                graph_ce = MagicMock()
                graph_ce.aget_state = AsyncMock(return_value=snap_ce)
                with (
                    patch("rag_kb.graph.build.get_ingest_graph", return_value=graph_ce),
                    patch("rag_kb.api.routes.delete_doc_checkpoint", new=AsyncMock(side_effect=asyncio.CancelledError())),
                ):
                    async with AsyncSessionLocal() as db:
                        auth_ctx = await authenticate_bearer_header(authorization=f"Bearer {tok}", db=db)
                        with pytest.raises(asyncio.CancelledError):
                            await resolve_duplicate(str(doc_cancel_err_id), DuplicateResolveRequest(action="cancel"), db=db, user=auth_ctx)
                del st_ce, snap_ce, graph_ce
                gc.collect()
                assert all(r() is None for r in ce_refs)
                ce_state = pipeline_manager.get_state(str(doc_cancel_err_id))
                assert ce_state is not None and ce_state["overall_status"] == "cancelled"
                old_limit = pipeline_manager._max_completed_history
                pipeline_manager._max_completed_history = 0
                try:
                    pipeline_manager.evict_finished()
                finally:
                    pipeline_manager._max_completed_history = old_limit
                assert pipeline_manager.get_state(str(doc_cancel_err_id)) is None

                # 2e. DB 已 active 但内存仍 running 且无完成帧 -> _finalize_post_graph_state 对齐终态后压缩释放大对象
                st_lag, lag_refs = _make_heavy_state(doc_active_lag_id, "running", None)
                pipeline_manager._active_states[str(doc_active_lag_id)] = st_lag
                await ingest_queue_service._finalize_post_graph_state(str(doc_active_lag_id), st_lag)
                del st_lag
                gc.collect()
                assert all(r() is None for r in lag_refs)
                lag_state = pipeline_manager.get_state(str(doc_active_lag_id))
                assert lag_state is not None and lag_state["overall_status"] == "completed" and lag_state["current_step_index"] == 11
                assert "dense_embeddings" not in lag_state and "raw_chunks" not in lag_state

                # 2f. 本地事件历史中的 pending_reviews 在 completed / cancelled 后释放强引用，同时保留 id 与重连游标语义
                for h_did, term_evt in ((doc_hist_done_id, "pipeline_completed"), (doc_hist_cancel_id, "pipeline_cancelled")):
                    did_s = str(h_did)
                    pr_step6 = _TrackableList([{"item_id": "s6", "raw_content": "r" * 1024}])
                    pr_req = _TrackableList([{"item_id": "req", "raw_content": "r" * 1024}])
                    pr_done = _TrackableList([{"item_id": "done", "raw_content": "r" * 1024}])
                    h_refs = (weakref.ref(pr_step6), weakref.ref(pr_req), weakref.ref(pr_done))
                    pipeline_manager.register_pipeline(did_s, get_default_state(doc_id=did_s, file_name="hist.pdf"))
                    await pipeline_manager.broadcast(did_s, "step_progress", {"step": 6, "status": "completed", "pending_reviews": pr_step6})
                    await pipeline_manager.broadcast(did_s, "review_required", {"doc_id": did_s, "pending_reviews": pr_req})
                    await pipeline_manager.broadcast(did_s, "review_completed", {"doc_id": did_s, "pending_reviews": pr_done})
                    ids_before = [e["id"] for e in pipeline_manager.get_history(did_s)]
                    del pr_step6, pr_req, pr_done
                    await pipeline_manager.broadcast(did_s, term_evt, {"doc_id": did_s})
                    gc.collect()
                    hist_after = pipeline_manager.get_history(did_s)
                    assert [e["id"] for e in hist_after[:3]] == ids_before
                    assert hist_after[-1]["event"] == term_evt
                    assert all("pending_reviews" not in (e.get("data") or {}) for e in hist_after)
                    assert all(r() is None for r in h_refs)

                # 2g. DB 已 active 但内存 running，且 delete_doc_checkpoint 被取消 -> 透传 CancelledError 同时仍对齐 completed、释放大对象与历史 pending_reviews 并可被 LRU 淘汰
                lag_ce_s = str(doc_lag_ce_id)
                st_lag_ce, lag_ce_refs = _make_heavy_state(doc_lag_ce_id, "running", None)
                pr_lag_ce = _TrackableList([{"item_id": "lag_ce", "raw_content": "r" * 1024}])
                pr_lag_ce_ref = weakref.ref(pr_lag_ce)
                pipeline_manager._active_states[lag_ce_s] = st_lag_ce
                pipeline_manager._event_history[lag_ce_s] = [{"id": 1, "event": "review_required", "data": {"doc_id": lag_ce_s, "pending_reviews": pr_lag_ce}}]
                del pr_lag_ce
                with patch("rag_kb.services.pipeline.ingest_queue.delete_doc_checkpoint", new=AsyncMock(side_effect=asyncio.CancelledError())):
                    with pytest.raises(asyncio.CancelledError):
                        await ingest_queue_service._finalize_post_graph_state(lag_ce_s, st_lag_ce)
                del st_lag_ce
                gc.collect()
                assert all(r() is None for r in lag_ce_refs)
                assert pr_lag_ce_ref() is None
                lag_ce_state = pipeline_manager.get_state(lag_ce_s)
                assert lag_ce_state is not None and lag_ce_state["overall_status"] == "completed" and lag_ce_state["current_step_index"] == 11
                assert "dense_embeddings" not in lag_ce_state and "raw_chunks" not in lag_ce_state
                old_limit = pipeline_manager._max_completed_history
                pipeline_manager._max_completed_history = 0
                try:
                    pipeline_manager.evict_finished()
                finally:
                    pipeline_manager._max_completed_history = old_limit
                assert pipeline_manager.get_state(lag_ce_s) is None
                assert pipeline_manager.get_history(lag_ce_s) == []

                # 2h. 双管理器跨进程收到 pipeline_completed / pipeline_cancelled 经 DB 核验后，同步收敛本进程旧 duplicate_warning 状态与本地历史 pending_reviews
                for xp_did, term_evt, db_target, exp_status, is_act in (
                    (doc_xproc_done_id, "pipeline_completed", "active", "completed", True),
                    (doc_xproc_cancel_id, "pipeline_cancelled", "cancelled", "cancelled", False),
                ):
                    xp_s = str(xp_did)
                    worker_b = IngestPipelineManager()
                    st_xp, xp_refs = _make_heavy_state(xp_did, IngestStatus.DUPLICATE_WARNING.value, None)
                    pr_xp = _TrackableList([{"item_id": "xp_rev", "raw_content": "r" * 1024}])
                    pr_xp_ref = weakref.ref(pr_xp)
                    pipeline_manager.register_pipeline(xp_s, st_xp)
                    await pipeline_manager.broadcast(xp_s, "step_progress", {"step": 6, "status": "completed"})
                    await pipeline_manager.broadcast(xp_s, "review_required", {"doc_id": xp_s, "pending_reviews": pr_xp})
                    await pipeline_manager.broadcast(xp_s, "duplicate_warning", {"doc_id": xp_s})
                    last_id = pipeline_manager.get_history(xp_s)[-1]["id"]
                    del pr_xp
                    async with AsyncSessionLocal() as db:
                        await db.execute(
                            update(Document).where(Document.id == xp_did).values(overall_status=db_target, is_active=is_act)
                        )
                        await db.commit()
                    await worker_b.broadcast(xp_s, term_evt, {"doc_id": xp_s})
                    assert pipeline_manager.get_state(xp_s)["overall_status"] == IngestStatus.DUPLICATE_WARNING.value
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=8.0) as client:
                        resp = await client.get(f"/api/v1/documents/{xp_s}/events", params={"last_event_id": last_id}, headers=headers)
                    assert resp.status_code == 200 and f"event: {term_evt}" in resp.text
                    del st_xp, worker_b
                    gc.collect()
                    assert all(r() is None for r in xp_refs)
                    assert pr_xp_ref() is None
                    xp_state = pipeline_manager.get_state(xp_s)
                    assert xp_state is not None and xp_state["overall_status"] == exp_status
                    assert "dense_embeddings" not in xp_state and "raw_chunks" not in xp_state
                    assert all("pending_reviews" not in (e.get("data") or {}) for e in pipeline_manager.get_history(xp_s))
                    old_limit = pipeline_manager._max_completed_history
                    pipeline_manager._max_completed_history = 0
                    try:
                        pipeline_manager.evict_finished()
                    finally:
                        pipeline_manager._max_completed_history = old_limit
                    assert pipeline_manager.get_state(xp_s) is None
                    assert pipeline_manager.get_history(xp_s) == []

                # 2i. DB 已 active 时 _sync_db_pipeline_state 被取消 -> 仍清理临时文件与 Checkpoint，压缩并对齐 completed 且透传 CancelledError
                sync_ce_s = str(doc_sync_ce_id)
                st_sync_ce, sync_ce_refs = _make_heavy_state(doc_sync_ce_id, "running", tmp_sync_ce)
                pipeline_manager._active_states[sync_ce_s] = st_sync_ce
                mock_del_ckpt = AsyncMock()
                with (
                    patch.object(ingest_queue_service, "_sync_db_pipeline_state", new=AsyncMock(side_effect=asyncio.CancelledError())),
                    patch("rag_kb.services.pipeline.ingest_queue.delete_doc_checkpoint", new=mock_del_ckpt),
                ):
                    with pytest.raises(asyncio.CancelledError):
                        await ingest_queue_service._finalize_post_graph_state(sync_ce_s, st_sync_ce)
                del st_sync_ce
                gc.collect()
                assert not tmp_sync_ce.exists()
                assert mock_del_ckpt.await_count == 1
                assert all(r() is None for r in sync_ce_refs)
                sync_ce_state = pipeline_manager.get_state(sync_ce_s)
                assert sync_ce_state is not None and sync_ce_state["overall_status"] == "completed" and sync_ce_state["current_step_index"] == 11
                assert sync_ce_state.get("temp_file_path") is None
                assert "dense_embeddings" not in sync_ce_state and "raw_chunks" not in sync_ce_state

                # 2j. max_completed_history=0 保留语义，上限 1 + 1 份挂起审核 + 10 份先淘汰后延迟广播 -> 无状态历史与游标元数据严格受限
                assert IngestPipelineManager(max_completed_history=0)._max_completed_history == 0
                bounded_mgr = IngestPipelineManager(max_completed_history=1)
                rev_keep_id = str(uuid.uuid4())
                done_ids = [str(uuid.uuid4()) for _ in range(10)]
                try:
                    rev_st = get_default_state(doc_id=rev_keep_id, file_name="keep_review.pdf")
                    rev_st["overall_status"] = IngestStatus.REVIEW.value
                    bounded_mgr.register_pipeline(rev_keep_id, rev_st)
                    await bounded_mgr.broadcast(rev_keep_id, "review_required", {"doc_id": rev_keep_id})
                    for did in done_ids:
                        d_st, _ = _make_heavy_state(uuid.UUID(did), "running", None)
                        bounded_mgr.register_pipeline(did, d_st)
                        d_st["overall_status"] = IngestStatus.COMPLETED.value
                        bounded_mgr.compact_state(did)
                        bounded_mgr.evict_finished()
                        await bounded_mgr.broadcast(did, "pipeline_completed", {"doc_id": did})
                    assert len(bounded_mgr._active_states) == 1 and rev_keep_id in bounded_mgr._active_states
                    assert len(bounded_mgr._event_history) == 1 and rev_keep_id in bounded_mgr._event_history
                    assert len(bounded_mgr._event_counters) <= 1
                    assert len(bounded_mgr._event_epochs) <= 1
                    assert len(bounded_mgr._local_fallback_mode) <= 1
                finally:
                    for did in (rev_keep_id, *done_ids):
                        await bounded_mgr.remove_pipeline_async(did)

                # 2j-2. StoreNode 不直接发早产 pipeline_completed；converge_terminal_state 按对象身份 is 匹配 match_states
                store_src = (Path(__file__).resolve().parents[1] / "src" / "rag_kb" / "nodes" / "store.py").read_text(encoding="utf-8")
                assert "pipeline_completed" not in store_src
                id_guard_mgr = IngestPipelineManager()
                orig_review = {"doc_id": "id-guard", "overall_status": IngestStatus.REVIEW.value, "temp_file_path": "/tmp/keep", "raw_chunks": [1, 2]}
                distinct_review = dict(orig_review)
                id_guard_mgr._active_states["id-guard"] = distinct_review  # type: ignore[assignment]
                id_guard_mgr.converge_terminal_state(
                    "id-guard", IngestStatus.COMPLETED.value,
                    match_states=(orig_review,),
                    match_statuses=frozenset({"running", "completed", "active"}),
                    evict=False,
                )
                assert distinct_review["overall_status"] == IngestStatus.REVIEW.value
                assert distinct_review["temp_file_path"] == "/tmp/keep"
                assert id_guard_mgr.get_state("id-guard") is distinct_review

                # 2k. 临时目录 Path.is_dir() 抛 OSError 时文件清理仅执行 1 次、不跳过 Checkpoint 删除且不覆盖外层 CancelledError
                from rag_kb.services.pipeline import ingest_queue as iq_mod
                orig_cleanup_tmp = iq_mod.cleanup_doc_temp_files
                for case_did, inject_cancel in ((doc_dir_err_ok_id, False), (doc_dir_err_ce_id, True)):
                    case_s = str(case_did)
                    st_de, de_refs = _make_heavy_state(case_did, "running", tmp_dir / f"{case_did}_missing.pdf")
                    pipeline_manager._active_states[case_s] = st_de
                    tmp_calls = 0

                    def _spy_cleanup(did_arg, path_arg=None):
                        nonlocal tmp_calls
                        tmp_calls += 1
                        return orig_cleanup_tmp(did_arg, path_arg)

                    mock_ckpt_de = AsyncMock()
                    sync_mock = AsyncMock(side_effect=asyncio.CancelledError()) if inject_cancel else AsyncMock()
                    with (
                        patch.object(ingest_queue_service, "_sync_db_pipeline_state", new=sync_mock),
                        patch("rag_kb.services.pipeline.ingest_queue.cleanup_doc_temp_files", side_effect=_spy_cleanup),
                        patch("rag_kb.services.pipeline.ingest_queue.delete_doc_checkpoint", new=mock_ckpt_de),
                        patch.object(Path, "is_dir", side_effect=OSError("tmp dir unreachable")),
                    ):
                        if inject_cancel:
                            with pytest.raises(asyncio.CancelledError) as exc_info:
                                await ingest_queue_service._finalize_post_graph_state(case_s, st_de)
                            exc_info.value.__traceback__ = None
                            del exc_info
                        else:
                            await ingest_queue_service._finalize_post_graph_state(case_s, st_de)
                    del st_de
                    gc.collect()
                    assert tmp_calls == 1
                    assert mock_ckpt_de.await_count == 1
                    assert all(r() is None for r in de_refs)
                    de_state = pipeline_manager.get_state(case_s)
                    assert de_state is not None and de_state["overall_status"] == "completed" and de_state["current_step_index"] == 11
                    assert de_state.get("temp_file_path") is None
                    assert "dense_embeddings" not in de_state and "raw_chunks" not in de_state
            finally:
                tmp_sync_ce.unlink(missing_ok=True)
                for did in (doc_cancel_err_id, doc_active_lag_id, doc_hist_done_id, doc_hist_cancel_id, doc_lag_ce_id, doc_xproc_done_id, doc_xproc_cancel_id, doc_sync_ce_id, doc_dir_err_ok_id, doc_dir_err_ce_id):
                    await pipeline_manager.remove_pipeline_async(str(did))
        finally:
            tmp_done.unlink(missing_ok=True)
            tmp_cancel.unlink(missing_ok=True)
            for did in (doc_done_id, doc_cancel_id, doc_failed_id, doc_review_id):
                await pipeline_manager.remove_pipeline_async(str(did))
