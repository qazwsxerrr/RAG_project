"""src/rag_kb/services/pipeline/ingest_queue.py —— 基于 Redis Streams + 租约锁 + PostgreSQL Checkpointer 的异步入库队列。"""

import asyncio, json, logging, os, socket, uuid
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

import anyio
from langgraph.types import Command
from sqlalchemy import select

from rag_kb.api.sse import pipeline_manager
from rag_kb.core.config import settings
from rag_kb.core.constants import IngestStatus, STEP_NAMES
from rag_kb.core.logging.context import get_request_id, reset_trace_context, set_trace_context
from rag_kb.core.redis_client import get_redis_client
from rag_kb.db.models import Document, KnowledgeBase, Position, SysUser
from rag_kb.db.session import AsyncSessionLocal
from rag_kb.graph.build import delete_doc_checkpoint, get_ingest_graph
from rag_kb.graph.edges import can_safely_jump_to_step
from rag_kb.graph.state import get_default_state

logger = logging.getLogger(__name__)
_LEASE_TTL_SECONDS = 90
_LEASE_RENEW_INTERVAL_SECONDS = 25.0
_PAGE_SIZE = 200
_TERMINAL_SKIP_STATUSES = frozenset({"active", "cancelled", "archived"})
_STALE_STREAM_SKIP_STATUSES = frozenset({
    "active", "cancelled", "archived", IngestStatus.REVIEW.value, IngestStatus.DUPLICATE_WARNING.value, IngestStatus.FAILED.value,
})
_CLEAR_RESUME_STATUSES = frozenset({
    IngestStatus.REVIEW.value, IngestStatus.DUPLICATE_WARNING.value, IngestStatus.FAILED.value,
    IngestStatus.COMPLETED.value, "completed", "active", "cancelled", "archived",
})
_REVIEW_PRESERVE_KEYS = (
    "doc_id", "tenant_id", "kb_id", "kb_name", "classification_level", "created_by", "uploader_clearance",
    "file_name", "department", "category", "tags", "raw_oss_url", "file_hash", "review_asset_oss_map",
)
_LEASE_RENEW_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return 0
"""
_LEASE_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

class _LeaseLostError(Exception):
    """续租检测到失租并已取消在途执行任务"""

def _parse_pos_int(raw: Any, default: Optional[int] = None) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(raw)
        return val if val >= 1 else default
    except (ValueError, TypeError):
        return default

def _copy_valid_steps(raw: Any) -> Optional[List[Any]]:
    return [dict(s) if isinstance(s, dict) else s for s in raw] if isinstance(raw, list) and len(raw) == len(STEP_NAMES) else None

async def _lock_doc(session, doc_uuid: uuid.UUID) -> Optional[Document]:
    return (
        await session.execute(
            select(Document).where(Document.id == doc_uuid).execution_options(populate_existing=True).with_for_update()
        )
    ).scalar_one_or_none()

def cleanup_doc_temp_files(doc_id: str, explicit_temp_path: Optional[str] = None) -> int:
    """安全回收 data/parsed/tmp 下的临时上传文件（不影响解析目录与 OSS 原件）"""
    removed, tmp_root, candidates = 0, (Path(settings.DATA_PARSED_DIR) / "tmp").resolve(), []
    if explicit_temp_path:
        try:
            p = Path(explicit_temp_path).resolve()
            if p.parent == tmp_root and p.is_file():
                candidates.append(p)
        except OSError:
            pass
    if doc_id and tmp_root.is_dir():
        candidates.extend(m for m in tmp_root.glob(f"{doc_id}_*") if m.is_file())
    for target in dict.fromkeys(candidates):
        try:
            if target.exists():
                target.unlink()
                removed += 1
        except OSError as e:
            logger.warning("[IngestQueue] 清理临时上传文件失败 (%s): %s", target, e)
    return removed

def extract_pending_resume_decision(pipeline_steps: Any) -> Optional[Dict[str, Any]]:
    """从 pipeline_steps[0]['_pending_resume'] 提取崩溃可重放审核/防重决策"""
    if isinstance(pipeline_steps, list) and pipeline_steps and isinstance(pipeline_steps[0], dict):
        decision = pipeline_steps[0].get("_pending_resume")
        if isinstance(decision, dict) and decision.get("kind") in ("review", "duplicate"):
            return dict(decision)
    return None

def clear_pending_resume_decision(pipeline_steps: Any) -> Any:
    """移除 pipeline_steps[0]['_pending_resume'] 并返回新列表副本"""
    if not isinstance(pipeline_steps, list) or not pipeline_steps:
        return pipeline_steps
    if not isinstance(pipeline_steps[0], dict) or "_pending_resume" not in pipeline_steps[0]:
        return list(pipeline_steps)
    cleaned = list(pipeline_steps)
    cleaned[0] = {k: v for k, v in cleaned[0].items() if k != "_pending_resume"}
    return cleaned

def _preserve_pending_resume(steps: List[Dict[str, Any]], existing_db_steps: Any) -> List[Dict[str, Any]]:
    copied = list(steps)
    pending = extract_pending_resume_decision(existing_db_steps)
    if pending and copied and isinstance(copied[0], dict) and "_pending_resume" not in copied[0]:
        copied[0] = {**copied[0], "_pending_resume": pending}
    return copied

class RedisIngestQueueService:
    """企业级 Redis Streams 文档异步入库消费中心"""

    def __init__(self):
        self.stream_key = settings.INGEST_STREAM_KEY
        self.group_name = settings.INGEST_CONSUMER_GROUP
        self.consumer_name = f"worker-{socket.gethostname()}-{os.getpid()}"
        self._running = False
        self._worker_task: Optional[asyncio.Task] = None
        self._active_tasks: Set[asyncio.Task] = set()
        self._active_doc_ids: Set[str] = set()
        self._active_doc_counts: Counter = Counter()
        self._semaphore: Optional[asyncio.Semaphore] = None

    @staticmethod
    def _lease_key(doc_id: str) -> str:
        return f"rag:ingest:lease:{doc_id}"

    async def _safe_xack(self, redis_cli: Any, msg_id: str) -> None:
        try:
            await redis_cli.xack(self.stream_key, self.group_name, msg_id)
        except Exception as e:
            logger.warning("[IngestQueue] XACK 失败 (msg_id=%s)，等待下次巡检安全收敛: %s", msg_id, e)

    def _track_active_doc(self, doc_id: str, delta: int) -> None:
        if not doc_id:
            return
        new_cnt = self._active_doc_counts[doc_id] + delta
        if new_cnt <= 0:
            self._active_doc_counts.pop(doc_id, None)
            self._active_doc_ids.discard(doc_id)
        else:
            self._active_doc_counts[doc_id] = new_cnt
            self._active_doc_ids.add(doc_id)

    def _get_semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(max(1, int(settings.INGEST_WORKER_CONCURRENCY)))
        return self._semaphore

    def _dispatch_task(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)
        return task

    def schedule_background_resume(self, coro) -> asyncio.Task:
        return self._dispatch_task(coro)

    async def ensure_consumer_group(self) -> None:
        try:
            await get_redis_client().xgroup_create(name=self.stream_key, groupname=self.group_name, id="0", mkstream=True)
            logger.info("[IngestQueue] 初始化消费者组成功: stream=%s, group=%s", self.stream_key, self.group_name)
        except Exception as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def enqueue_ingest_task(
        self, doc_id: str, file_name: str, raw_oss_url: str, file_hash: str, department: str, category: str, tags: List[str],
        skip_review: bool = False, temp_file_path: Optional[str] = None, attempt: int = 0, from_step: int = 1,
        user_id: Optional[str] = None, tenant_id: Optional[str] = None, request_id: Optional[str] = None,
        kb_id: Optional[str] = None, classification_level: Optional[int] = None, uploader_clearance: Optional[int] = None,
    ) -> str:
        await self.ensure_consumer_group()
        eff_step = max(1, min(11, int(from_step or 1)))
        payload = {
            "doc_id": str(doc_id), "file_name": str(file_name), "raw_oss_url": str(raw_oss_url), "file_hash": str(file_hash),
            "department": str(department), "category": str(category), "tags_json": json.dumps(tags or [], ensure_ascii=False),
            "skip_review": "1" if skip_review else "0", "temp_file_path": str(temp_file_path or ""),
            "attempt": str(int(attempt)), "from_step": str(eff_step), "user_id": str(user_id or ""),
            "tenant_id": str(tenant_id or settings.DEFAULT_TENANT_ID), "request_id": str(request_id or get_request_id()),
            "kb_id": str(kb_id or ""),
            "classification_level": str(classification_level) if classification_level is not None else "",
            "uploader_clearance": str(uploader_clearance) if uploader_clearance is not None else "",
        }
        msg_id = await get_redis_client().xadd(self.stream_key, payload, maxlen=50000, approximate=True)
        logger.info("[IngestQueue] 文档已入队: doc_id=%s, msg_id=%s, attempt=%s, from_step=%s", doc_id, msg_id, attempt, eff_step)
        return str(msg_id)

    async def start_worker(self) -> None:
        if self._running and self._worker_task and not self._worker_task.done():
            return
        await self.ensure_consumer_group()
        self._semaphore = asyncio.Semaphore(max(1, int(settings.INGEST_WORKER_CONCURRENCY)))
        self._running = True
        self._worker_task = asyncio.create_task(self._consume_loop(), name="redis-ingest-stream-worker")
        logger.info("[IngestQueue] 后台异步消费器已启动 (concurrency=%s, consumer=%s)", settings.INGEST_WORKER_CONCURRENCY, self.consumer_name)

    async def stop_worker(self) -> None:
        self._running = False
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
        self._worker_task = None
        if self._active_tasks:
            _, not_done = await asyncio.wait(list(self._active_tasks), timeout=10.0)
            if not_done:
                logger.warning("[IngestQueue] 停机超时，强制取消 %s 个在途任务，留待 PEL 恢复", len(not_done))
                for t in not_done:
                    t.cancel()
                await asyncio.gather(*not_done, return_exceptions=True)
            self._active_tasks.clear()

    async def _run_with_lease(self, doc_id: str, runner: Callable[[], Awaitable[Any]]) -> Tuple[bool, Any]:
        """唯一持有者令牌 Redis 租约 (90s TTL / 25s Lua 续期 / 失租立即 cancel / finally 原子释放)"""
        redis_cli, lease_key, token = get_redis_client(), self._lease_key(doc_id), f"{self.consumer_name}:{uuid.uuid4().hex}"
        if not await redis_cli.set(lease_key, token, nx=True, ex=_LEASE_TTL_SECONDS):
            return False, None
        self._track_active_doc(doc_id, 1)
        exec_task, lease_lost = asyncio.create_task(runner()), False

        async def _renew_loop() -> None:
            nonlocal lease_lost
            while not exec_task.done():
                await asyncio.sleep(_LEASE_RENEW_INTERVAL_SECONDS)
                if exec_task.done():
                    break
                try:
                    renewed = await redis_cli.eval(_LEASE_RENEW_LUA, 1, lease_key, token, str(_LEASE_TTL_SECONDS))
                except Exception as err:
                    logger.warning("[IngestQueue] 续租异常，判定失租中止执行 (doc_id=%s): %s", doc_id, err)
                    renewed = 0
                if int(renewed or 0) == 0:
                    lease_lost = True
                    logger.error("[IngestQueue] 租约已丢失，立即取消在途流水线阻断旧写回 (doc_id=%s)", doc_id)
                    exec_task.cancel()
                    return

        renew_task = asyncio.create_task(_renew_loop())
        try:
            try:
                return True, await exec_task
            except asyncio.CancelledError:
                if lease_lost:
                    raise _LeaseLostError(f"租约丢失中止执行: doc_id={doc_id}")
                if not exec_task.done():
                    exec_task.cancel()
                    await asyncio.gather(exec_task, return_exceptions=True)
                raise
        finally:
            if not renew_task.done():
                renew_task.cancel()
            await asyncio.gather(renew_task, return_exceptions=True)
            self._track_active_doc(doc_id, -1)
            try:
                await redis_cli.eval(_LEASE_RELEASE_LUA, 1, lease_key, token)
            except Exception as err:
                logger.warning("[IngestQueue] 释放文档租约失败 (doc_id=%s): %s", doc_id, err)

    async def _iter_pel_entries(self, redis_cli: Any):
        cursor = "-"
        while True:
            entries = await redis_cli.xpending_range(self.stream_key, self.group_name, min=cursor, max="+", count=_PAGE_SIZE)
            if not entries:
                break
            last_id: Optional[str] = None
            for entry in entries:
                msg_id = entry.get("message_id") if isinstance(entry, dict) else None
                if not msg_id:
                    continue
                last_id = str(msg_id)
                yield last_id, int(entry.get("time_since_delivered", 0) or 0)
            if len(entries) < _PAGE_SIZE or not last_id:
                break
            cursor = f"({last_id}"

    async def _consume_loop(self) -> None:
        redis_cli = get_redis_client()
        try:
            await self._recover_pending_entries(min_idle_ms=0)
            await self._recover_db_orphan_queued_docs()
        except Exception as rec_err:
            logger.warning("[IngestQueue] 启动恢复巡检提示: %s", rec_err)

        last_periodic_check = asyncio.get_running_loop().time()
        while self._running:
            now = asyncio.get_running_loop().time()
            if now - last_periodic_check >= 30.0:
                last_periodic_check = now
                try:
                    await self._recover_pending_entries()
                    await self._recover_db_orphan_queued_docs()
                except Exception as pel_err:
                    logger.warning("[IngestQueue] 周期巡检 PEL/孤儿任务异常: %s", pel_err)
            try:
                sem = self._get_semaphore()
                await sem.acquire()
                try:
                    entries = await redis_cli.xreadgroup(
                        groupname=self.group_name, consumername=self.consumer_name, streams={self.stream_key: ">"}, count=1, block=2000
                    )
                except Exception:
                    sem.release()
                    raise
                if not entries:
                    sem.release()
                    continue
                dispatched = False
                for _, messages in entries:
                    for msg_id, fields in messages:
                        dispatched = True
                        self._dispatch_task(self._run_with_released_slot(sem, msg_id, fields))
                if not dispatched:
                    sem.release()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("[IngestQueue] 消费循环异常: %s", e, exc_info=True)
                await asyncio.sleep(2.0)

    async def _recover_pending_entries(self, min_idle_ms: Optional[int] = None) -> int:
        redis_cli = get_redis_client()
        idle_threshold = max(0, int(settings.INGEST_PEL_IDLE_MS if min_idle_ms is None else min_idle_ms))
        recovered_count = 0
        async for msg_id, idle_ms in self._iter_pel_entries(redis_cli):
            if idle_ms < idle_threshold:
                continue
            msg_rows = await redis_cli.xrange(self.stream_key, min=msg_id, max=msg_id, count=1)
            if not msg_rows or not msg_rows[0][1]:
                await self._safe_xack(redis_cli, msg_id)
                continue
            doc_id = str(msg_rows[0][1].get("doc_id") or "")
            if doc_id and (doc_id in self._active_doc_ids or await redis_cli.exists(self._lease_key(doc_id))):
                continue
            claimed = await redis_cli.xclaim(
                name=self.stream_key, groupname=self.group_name, consumername=self.consumer_name,
                min_idle_time=idle_threshold, message_ids=[msg_id],
            )
            for claimed_id, claimed_fields in claimed or []:
                if not claimed_fields:
                    await self._safe_xack(redis_cli, claimed_id)
                    continue
                recovered_count += 1
                sem = self._get_semaphore()
                await sem.acquire()
                self._dispatch_task(self._run_with_released_slot(sem, claimed_id, claimed_fields))
        if recovered_count > 0:
            logger.info("[IngestQueue] PEL 崩溃恢复已认领 %s 条未确认消息 (idle>=%sms)", recovered_count, idle_threshold)
        return recovered_count

    async def _collect_active_stream_doc_ids(self, redis_cli: Any) -> Set[str]:
        active_doc_ids, pel_batch = set(self._active_doc_ids), []

        async def _flush_pel_batch() -> None:
            if not pel_batch:
                return
            async with redis_cli.pipeline(transaction=False) as pipe:
                for pid in pel_batch:
                    pipe.xrange(self.stream_key, min=pid, max=pid, count=1)
                batch_rows = await pipe.execute()
            for rows in batch_rows or []:
                for _, p_fields in rows or []:
                    if p_fields and p_fields.get("doc_id"):
                        active_doc_ids.add(str(p_fields["doc_id"]))
            pel_batch.clear()

        async for pel_msg_id, _ in self._iter_pel_entries(redis_cli):
            pel_batch.append(pel_msg_id)
            if len(pel_batch) >= _PAGE_SIZE:
                await _flush_pel_batch()
        await _flush_pel_batch()

        groups = await redis_cli.xinfo_groups(self.stream_key)
        last_delivered_id = next(
            (str(g.get("last-delivered-id") or "0-0") for g in (groups or []) if isinstance(g, dict) and str(g.get("name")) == self.group_name), None
        )
        if last_delivered_id is None:
            raise RuntimeError(f"消费者组 {self.group_name} 未在 xinfo_groups({self.stream_key}) 中找到")
        cursor = f"({last_delivered_id}"
        while True:
            rows = await redis_cli.xrange(self.stream_key, min=cursor, max="+", count=_PAGE_SIZE)
            if not rows:
                break
            last_row_id: Optional[str] = None
            for row_id, fields in rows:
                last_row_id = str(row_id)
                if fields and fields.get("doc_id"):
                    active_doc_ids.add(str(fields["doc_id"]))
            if len(rows) < _PAGE_SIZE or not last_row_id:
                break
            cursor = f"({last_row_id}"
        return active_doc_ids

    async def _recover_db_orphan_queued_docs(self, tenant_id: Optional[str] = None) -> int:
        """扫描 DB 遗留 queued/running 孤儿文档：优先重放待恢复决策，再按快照补投孤儿任务（可选 tenant_id 隔离）"""
        await self.ensure_consumer_group()
        redis_cli = get_redis_client()
        async with AsyncSessionLocal() as session:
            stmt = select(Document).where(Document.overall_status.in_([IngestStatus.QUEUED.value, "running"]))
            if tenant_id is not None:
                stmt = stmt.where(Document.tenant_id == tenant_id)
            queued_docs = (await session.execute(stmt)).scalars().all()
        if not queued_docs:
            return 0
        try:
            existing_doc_ids = await self._collect_active_stream_doc_ids(redis_cli)
        except Exception as e:
            logger.error("[IngestQueue] 读取 Redis PEL/未投递快照异常，中止本次孤儿补投以防重复入队: %s", e)
            return 0

        requeued = 0
        async with AsyncSessionLocal() as clearance_session:
            for doc in queued_docs:
                doc_id_str = str(doc.id)
                pending_resume = extract_pending_resume_decision(doc.pipeline_steps) if doc.overall_status == "running" else None
                if (doc_id_str in self._active_doc_ids) if pending_resume is not None else (doc_id_str in existing_doc_ids):
                    continue
                try:
                    if await redis_cli.exists(self._lease_key(doc_id_str)):
                        continue
                except Exception as lease_err:
                    logger.error("[IngestQueue] 检查租约异常，中止本次孤儿补投 (doc_id=%s): %s", doc_id_str, lease_err)
                    return requeued
                if pending_resume is not None:
                    if await self._replay_pending_resume(doc, pending_resume):
                        requeued += 1
                    continue
                persisted_skip_review = bool(isinstance(doc.pipeline_steps, list) and doc.pipeline_steps and isinstance(doc.pipeline_steps[0], dict) and doc.pipeline_steps[0].get("skip_review", False))
                recovered_clearance = await self._resolve_uploader_clearance(clearance_session, doc.tenant_id, doc.created_by)
                await self.enqueue_ingest_task(
                    doc_id=doc_id_str, file_name=doc.title, raw_oss_url=doc.raw_oss_url, file_hash=doc.file_hash,
                    department=doc.department_path or "/public", category=doc.category or "技术规范", tags=doc.tags or [],
                    skip_review=persisted_skip_review, from_step=max(1, int(doc.current_step_index or 1)),
                    user_id=doc.created_by, tenant_id=doc.tenant_id, kb_id=str(doc.kb_id) if doc.kb_id else None,
                    classification_level=doc.classification_level, uploader_clearance=recovered_clearance,
                )
                requeued += 1
        if requeued > 0:
            logger.info("[IngestQueue] 已从 PostgreSQL 恢复/重放 %s 条孤儿文档任务", requeued)
        return requeued

    async def _replay_pending_resume(self, doc: Document, pending_resume: Dict[str, Any]) -> bool:
        doc_id_str, kind = str(doc.id), pending_resume.get("kind")
        req_user, req_id, decision_id = pending_resume.get("user_id") or doc.created_by, pending_resume.get("request_id"), pending_resume.get("decision_id")
        if kind == "review":
            logger.info("[IngestQueue] 从 Checkpointer 重放审核决策: doc_id=%s", doc_id_str)
            self.schedule_background_resume(self.resume_after_review(
                doc_id_str, pending_resume.get("resume_payload") or [], user_id=req_user, tenant_id=doc.tenant_id, request_id=req_id, decision_id=decision_id
            ))
            return True
        if kind == "duplicate":
            logger.info("[IngestQueue] 从第 11 步重放防重决策 (%s): doc_id=%s", str(pending_resume.get("duplicate_decision") or "").strip().lower(), doc_id_str)
            self.schedule_background_resume(self.resume_after_duplicate_decision(
                doc_id_str, None, user_id=req_user, tenant_id=doc.tenant_id, request_id=req_id, decision_id=decision_id, pending_decision=pending_resume
            ))
            return True
        return False

    async def _update_mem_state_with_db_truth(self, doc_id: str, graph_state: Dict[str, Any]) -> bool:
        try:
            doc_uuid = uuid.UUID(str(doc_id))
        except ValueError:
            pipeline_manager.update_state(doc_id, graph_state)
            return True
        async with AsyncSessionLocal() as session:
            db_doc = await session.get(Document, doc_uuid)
            if db_doc is None:
                pipeline_manager.remove_pipeline(doc_id)
                return False
            graph_state.update({
                "tenant_id": db_doc.tenant_id,
                "kb_id": str(db_doc.kb_id),
                "classification_level": int(db_doc.classification_level),
                "version": int(db_doc.version or 1),
            })
        pipeline_manager.update_state(doc_id, graph_state)
        return True

    async def _get_db_doc_status(self, doc_id: str) -> Optional[str]:
        try:
            doc_uuid = uuid.UUID(str(doc_id))
        except ValueError:
            return None
        async with AsyncSessionLocal() as session:
            doc = await session.get(Document, doc_uuid, populate_existing=True)
            return doc.overall_status if doc is not None else None

    async def _resolve_uploader_clearance(self, session, tenant_id: Optional[str], user_id: Optional[str]) -> Optional[int]:
        if not tenant_id or not user_id:
            return None
        try:
            uid = uuid.UUID(str(user_id))
        except ValueError:
            return None
        row = (await session.execute(
            select(Position.default_clearance_level)
            .join(SysUser, (SysUser.tenant_id == Position.tenant_id) & (SysUser.position_code == Position.position_code))
            .where(SysUser.tenant_id == tenant_id, SysUser.id == uid, SysUser.is_active.is_(True))
        )).first()
        return int(row[0]) if row and row[0] is not None else None

    async def _run_with_released_slot(self, sem: asyncio.Semaphore, msg_id: str, fields: Dict[str, str]) -> None:
        did = str(fields.get("doc_id") or "")
        self._track_active_doc(did, 1)
        try:
            await self._execute_stream_entry(msg_id, fields)
        finally:
            self._track_active_doc(did, -1)
            sem.release()

    async def _sync_db_pipeline_state(
        self, doc_id: str, overall_status: str, step_index: int, steps: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        """持久化同步状态至 rag_documents：绝不复活 cancelled/archived，绝不降级 active"""
        try:
            doc_uuid = uuid.UUID(str(doc_id))
        except ValueError:
            return
        async with AsyncSessionLocal() as session:
            doc = await _lock_doc(session, doc_uuid)
            if not doc or doc.overall_status in ("cancelled", "archived"):
                return
            if doc.overall_status == "active":
                if overall_status in (IngestStatus.COMPLETED.value, "completed", "active"):
                    if steps is not None:
                        merged_steps = clear_pending_resume_decision(steps)
                        existing_steps = doc.pipeline_steps if isinstance(doc.pipeline_steps, list) and len(doc.pipeline_steps) == 11 else None
                        if existing_steps is not None and isinstance(merged_steps, list) and len(merged_steps) == 11:
                            merged_steps = [dict(s) if isinstance(s, dict) else s for s in merged_steps]
                            if isinstance(existing_steps[6], dict) and existing_steps[6].get("status") in ("skipped", "completed"):
                                if isinstance(merged_steps[6], dict) and merged_steps[6].get("status") not in ("skipped", "completed"):
                                    merged_steps[6]["status"] = existing_steps[6]["status"]
                                    merged_steps[6]["error"] = None
                            if isinstance(merged_steps[10], dict) and merged_steps[10].get("status") != "completed":
                                merged_steps[10]["status"] = "completed"
                                merged_steps[10]["error"] = None
                        doc.pipeline_steps, doc.current_step_index = merged_steps, 11
                        await session.commit()
                    elif extract_pending_resume_decision(doc.pipeline_steps) is not None:
                        doc.pipeline_steps = clear_pending_resume_decision(doc.pipeline_steps)
                        await session.commit()
                return
            doc.overall_status, doc.current_step_index = overall_status, step_index
            if overall_status in _CLEAR_RESUME_STATUSES:
                target_steps = steps if steps is not None else doc.pipeline_steps
                if target_steps is not None:
                    doc.pipeline_steps = clear_pending_resume_decision(target_steps)
            elif steps is not None:
                doc.pipeline_steps = _preserve_pending_resume(steps, doc.pipeline_steps)
            await session.commit()

    async def _mark_failed_and_broadcast(
        self, doc_id: str, step_idx: int, error_msg: str, steps: Optional[List[Dict[str, Any]]]
    ) -> None:
        await self._sync_db_pipeline_state(doc_id, IngestStatus.FAILED.value, step_idx, steps)
        if (await self._get_db_doc_status(doc_id)) not in _TERMINAL_SKIP_STATUSES:
            await pipeline_manager.broadcast(doc_id, "pipeline_failed", {"doc_id": doc_id, "step": step_idx, "error": error_msg})

    async def _stream_graph_and_merge(
        self, doc_id: str, graph_input: Any, fallback_state: Dict[str, Any], *, preserve_keys: Tuple[str, ...] = ()
    ) -> Tuple[Dict[str, Any], Optional[Tuple[str, Dict[str, Any]]]]:
        """统一执行 graph.astream：挂起事件暂存不提前广播，待 Checkpoint 与 PG 落盘且租约释放后再广播"""
        config = {"configurable": {"thread_id": doc_id}}
        latest_state, interrupted_state, deferred_event = None, None, None
        async for mode, chunk in get_ingest_graph().astream(graph_input, config=config, stream_mode=["custom", "values"]):
            if mode == "custom" and isinstance(chunk, dict):
                evt_name = chunk.get("event", "message")
                if evt_name == "duplicate_warning":
                    interrupted_state, deferred_event = (IngestStatus.DUPLICATE_WARNING.value, 11, STEP_NAMES[10]), ("duplicate_warning", dict(chunk))
                    continue
                if evt_name == "pipeline_completed":
                    interrupted_state, deferred_event = None, ("pipeline_completed", dict(chunk))
                    continue
                await pipeline_manager.broadcast(doc_id, evt_name, chunk)
            elif mode == "values" and isinstance(chunk, dict):
                interrupts = chunk.get("__interrupt__")
                if interrupts:
                    latest_state = {k: v for k, v in chunk.items() if k != "__interrupt__"}
                    if deferred_event is None:
                        intr_val = getattr(interrupts[0], "value", interrupts[0])
                        if isinstance(intr_val, dict) and intr_val.get("event") == "review_required":
                            interrupted_state, deferred_event = (IngestStatus.REVIEW.value, 7, STEP_NAMES[6]), ("review_required", dict(intr_val))
                else:
                    latest_state = chunk
                    if isinstance(chunk.get("review_asset_oss_map"), dict) and chunk["review_asset_oss_map"]:
                        mem_st = pipeline_manager.get_state(doc_id)
                        if mem_st is not None:
                            mem_st["review_asset_oss_map"] = dict(chunk["review_asset_oss_map"])

        fallback_state["resume_from_step"], doc_exists = None, True
        if latest_state:
            latest_state["resume_from_step"] = None
            for key in preserve_keys:
                if not latest_state.get(key) and fallback_state.get(key):
                    latest_state[key] = fallback_state[key]
            if interrupted_state:
                latest_state.update({"overall_status": interrupted_state[0], "current_step_index": interrupted_state[1], "current_step_name": interrupted_state[2]})
            if deferred_event and deferred_event[0] == "review_required" and deferred_event[1].get("pending_reviews") and not latest_state.get("pending_reviews"):
                latest_state["pending_reviews"] = deferred_event[1]["pending_reviews"]
            doc_exists = await self._update_mem_state_with_db_truth(doc_id, latest_state)
            if doc_exists:
                if (
                    deferred_event is None
                    and not interrupted_state
                    and str(latest_state.get("overall_status") or "") in (IngestStatus.COMPLETED.value, "completed", "active")
                    and not latest_state.get("error")
                ):
                    deferred_event = self._build_completed_event(doc_id, latest_state)
                elif deferred_event is not None and deferred_event[0] == "pipeline_completed":
                    refreshed_payload = dict(deferred_event[1])
                    for meta_key in ("kb_id", "classification_level", "version"):
                        if latest_state.get(meta_key) is not None:
                            refreshed_payload[meta_key] = latest_state[meta_key]
                    deferred_event = ("pipeline_completed", refreshed_payload)
        return (latest_state or pipeline_manager.get_state(doc_id) or fallback_state), (deferred_event if doc_exists else None)

    async def _finalize_post_graph_state(self, doc_id: str, fallback_state: Dict[str, Any]) -> None:
        final_state = pipeline_manager.get_state(doc_id) or fallback_state or {}
        final_status, err_msg = str(final_state.get("overall_status") or ""), final_state.get("error")
        if final_status == IngestStatus.FAILED.value or err_msg:
            step = final_state.get("failed_step") or final_state.get("current_step_index", 1)
            await self._mark_failed_and_broadcast(doc_id, step, err_msg or "流水线节点执行失败，请检查文档或点击重试", final_state.get("steps"))
            return
        if final_status == IngestStatus.REVIEW.value:
            await self._sync_db_pipeline_state(doc_id, IngestStatus.REVIEW.value, 7, final_state.get("steps"))
            return
        if final_status == IngestStatus.DUPLICATE_WARNING.value:
            await self._sync_db_pipeline_state(doc_id, IngestStatus.DUPLICATE_WARNING.value, 11, final_state.get("steps"))
            return

        is_completed = final_status in (IngestStatus.COMPLETED.value, "completed", "active")
        if not is_completed:
            db_status = await self._get_db_doc_status(doc_id)
            if db_status in ("cancelled", "archived"):
                mem_st = pipeline_manager.get_state(doc_id)
                if mem_st is not None:
                    mem_st["overall_status"] = db_status
                    pipeline_manager.compact_state(doc_id)
                else:
                    pipeline_manager._compact_local_history(doc_id)
                pipeline_manager._evict_finished_if_needed()
                return
            is_completed = db_status == "active"
        if is_completed:
            temp_path = final_state.get("temp_file_path") or fallback_state.get("temp_file_path")
            sync_failed = False
            try:
                await self._sync_db_pipeline_state(doc_id, "active", 11, final_state.get("steps"))
            except BaseException:
                sync_failed = True
                raise
            finally:
                try:
                    try:
                        cleanup_doc_temp_files(doc_id, temp_path)
                    except Exception as tmp_err:
                        logger.warning("[IngestQueue] 完成收尾清理临时文件失败 (doc_id=%s): %s", doc_id, type(tmp_err).__name__)
                    final_state["temp_file_path"] = None
                    try:
                        if sync_failed:
                            with anyio.CancelScope(shield=True):
                                await asyncio.wait_for(delete_doc_checkpoint(doc_id), timeout=2.0)
                        else:
                            await delete_doc_checkpoint(doc_id)
                    except Exception as ckpt_err:
                        logger.warning("[IngestQueue] 完成收尾清理 Checkpoint 失败 (doc_id=%s): %s", doc_id, type(ckpt_err).__name__)
                finally:
                    mem_st = pipeline_manager.get_state(doc_id)
                    if mem_st is not None and (
                        mem_st is final_state
                        or mem_st is fallback_state
                        or mem_st.get("overall_status") in ("running", "completed", "active")
                    ):
                        mem_st.update({
                            "overall_status": IngestStatus.COMPLETED.value,
                            "current_step_index": 11,
                            "current_step_name": STEP_NAMES[10],
                            "error": None,
                            "temp_file_path": None,
                        })
                        pipeline_manager.compact_state(doc_id)
                    elif mem_st is None:
                        pipeline_manager._compact_local_history(doc_id)
                    pipeline_manager._evict_finished_if_needed()
            return

        step = final_state.get("failed_step") or final_state.get("current_step_index", 1)
        unknown_err = f"流水线异常结束，未到达完成终态 (status={final_status or 'empty'})"
        logger.error("[IngestQueue] %s: doc_id=%s", unknown_err, doc_id)
        await self._mark_failed_and_broadcast(doc_id, step, unknown_err, final_state.get("steps"))

    @staticmethod
    def _build_completed_event(doc_id: str, merged_state: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        raw_chunks = merged_state.get("raw_chunks")
        return (
            "pipeline_completed",
            {
                "event": "pipeline_completed",
                "doc_id": doc_id,
                "kb_id": merged_state.get("kb_id"),
                "classification_level": merged_state.get("classification_level"),
                "file_name": merged_state.get("file_name", ""),
                "status": "completed",
                "chunk_count": len(raw_chunks) if isinstance(raw_chunks, list) else int(merged_state.get("chunk_count") or 0),
                "version": merged_state.get("version", 1),
                "message": "文档处理完成，已正式入库",
            },
        )

    @staticmethod
    def _build_duplicate_warning_event(doc_id: str, merged_state: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        dedup_data = merged_state.get("dedup_res") if isinstance(merged_state.get("dedup_res"), dict) else {}
        sim_val = float(dedup_data.get("similarity") or 0.0)
        return (
            "duplicate_warning",
            {
                "event": "duplicate_warning", "doc_id": doc_id, "similarity": dedup_data.get("similarity"),
                "matched_doc_id": dedup_data.get("matched_doc_id"), "matched_version": _parse_pos_int(dedup_data.get("matched_version"), default=1),
                "matched_title": "<受限高密文档>", "can_overwrite": False, "is_higher_classification": True,
                "message": f"检测到知识库内存在高度相似文档 (相似度 {sim_val:.2%})，请确认处理方式。",
            },
        )

    async def _run_resume_flow(
        self, *, doc_id: str, expected_kind: str, start_step: int, resume_message: str, log_label: str,
        preserve_keys: Tuple[str, ...], user_id: Optional[str], tenant_id: Optional[str], request_id: Optional[str],
        decision_id: Optional[str] = None, pending_decision: Optional[Dict[str, Any]] = None, hint_state: Optional[Dict[str, Any]] = None,
    ) -> None:
        try:
            doc_uuid = uuid.UUID(str(doc_id))
        except ValueError:
            return
        norm_doc_id, sem = str(doc_uuid), self._get_semaphore()
        await sem.acquire()
        trace_token = set_trace_context(request_id=request_id, tenant_id=tenant_id or settings.DEFAULT_TENANT_ID, user_id=user_id)
        deferred_event: Optional[Tuple[str, Dict[str, Any]]] = None
        try:
            async def _execute() -> Optional[Tuple[str, Dict[str, Any]]]:
                verified_in_lease, work_state, db_doc_steps = False, None, None

                async def _finalize_finished_ckpt(ckpt_dict: Dict[str, Any], fallback_src: Optional[Dict[str, Any]] = None) -> Optional[Tuple[str, Dict[str, Any]]]:
                    merged = dict(ckpt_dict)
                    if fallback_src:
                        for key in preserve_keys:
                            if not merged.get(key) and fallback_src.get(key):
                                merged[key] = fallback_src[key]
                    doc_exists = await self._update_mem_state_with_db_truth(norm_doc_id, merged)
                    await self._finalize_post_graph_state(norm_doc_id, merged)
                    if not doc_exists:
                        return None
                    merged_after = pipeline_manager.get_state(norm_doc_id) or merged
                    merged_status = str(merged_after.get("overall_status") or merged.get("overall_status") or "")
                    if merged_status == IngestStatus.DUPLICATE_WARNING.value:
                        return self._build_duplicate_warning_event(norm_doc_id, merged_after)
                    if merged_status in (IngestStatus.COMPLETED.value, "completed", "active") and not merged_after.get("error"):
                        return self._build_completed_event(norm_doc_id, merged_after)
                    return None

                try:
                    async with AsyncSessionLocal() as session:
                        db_doc = await _lock_doc(session, doc_uuid)
                        if db_doc is None or db_doc.overall_status != "running":
                            logger.info("[IngestQueue] %s跳过：文档不存在或已脱离 running (doc_id=%s, db_status=%s)", log_label, norm_doc_id, db_doc.overall_status if db_doc else None)
                            return None
                        db_pending = extract_pending_resume_decision(db_doc.pipeline_steps)
                        if db_pending is None or str(db_pending.get("kind") or "") != expected_kind:
                            logger.info("[IngestQueue] %s跳过：决策已消费或类型不匹配 (doc_id=%s, expected=%s)", log_label, norm_doc_id, expected_kind)
                            return None
                        req_dec_id, db_dec_id = str(decision_id or "").strip(), str(db_pending.get("decision_id") or "").strip()
                        if not req_dec_id or not db_dec_id or db_dec_id != req_dec_id:
                            logger.info("[IngestQueue] %s跳过：decision_id 缺失或不匹配 (doc_id=%s, expected=%s, actual=%s)", log_label, norm_doc_id, req_dec_id or None, db_dec_id or None)
                            return None
                        eff_decision_id, db_doc_steps, resolved_clearance = req_dec_id, clear_pending_resume_decision(db_doc.pipeline_steps), None
                        if expected_kind == "duplicate":
                            raw_clr = db_pending.get("uploader_clearance")
                            if raw_clr is None and isinstance(pending_decision, dict):
                                raw_clr = pending_decision.get("uploader_clearance")
                            resolved_clearance = int(raw_clr) if (raw_clr is not None and not isinstance(raw_clr, bool)) else await self._resolve_uploader_clearance(
                                session, db_doc.tenant_id, db_pending.get("user_id") or user_id or db_doc.created_by
                            )
                    verified_in_lease = True

                    from rag_kb.api.sse import is_valid_duplicate_checkpoint, is_valid_review_checkpoint
                    ckpt = await get_ingest_graph().aget_state({"configurable": {"thread_id": norm_doc_id}})
                    ckpt_vals, ckpt_next = getattr(ckpt, "values", None), getattr(ckpt, "next", None)
                    ckpt_owner_ok = isinstance(ckpt_vals, dict) and str(ckpt_vals.get("doc_id") or "") == norm_doc_id
                    eff_pending = {**({k: v for k, v in pending_decision.items() if v is not None} if isinstance(pending_decision, dict) else {}), **{k: v for k, v in db_pending.items() if v is not None}}
                    actual_input: Any = None
                    eff_start_step = start_step
                    copied_db_steps = _copy_valid_steps(db_doc_steps)

                    if expected_kind == "review":
                        mem_or_hint = pipeline_manager.get_state(norm_doc_id) or (hint_state if isinstance(hint_state, dict) else {})
                        if is_valid_review_checkpoint(ckpt, norm_doc_id):
                            work_state = dict(ckpt_vals)
                            if mem_or_hint.get("pending_reviews"):
                                work_state["pending_reviews"] = list(mem_or_hint["pending_reviews"])
                            if copied_db_steps is not None:
                                work_state["steps"] = copied_db_steps
                            work_state["last_decision_id"] = eff_decision_id
                            actual_input = Command(resume=eff_pending.get("resume_payload") or [])
                        elif ckpt_owner_ok and bool(ckpt_next):
                            logger.info("[IngestQueue] %s检测到 interrupt 已消费且存在待续节点 %s，改为断点续跑 (doc_id=%s)", log_label, ckpt_next, norm_doc_id)
                            work_state = dict(ckpt_vals)
                            eff_start_step = max(start_step, min(len(STEP_NAMES), int(ckpt_vals.get("current_step_index") or start_step)))
                        elif ckpt_owner_ok and not bool(ckpt_next) and str(ckpt_vals.get("overall_status") or "") in (
                            IngestStatus.COMPLETED.value, "completed", "active", IngestStatus.DUPLICATE_WARNING.value, IngestStatus.FAILED.value,
                        ):
                            logger.info("[IngestQueue] %s检测到图已执行完毕 (status=%s)，直接收口不再重跑 (doc_id=%s)", log_label, ckpt_vals.get("overall_status"), norm_doc_id)
                            return await _finalize_finished_ckpt(ckpt_vals, mem_or_hint)
                        else:
                            await self._mark_failed_and_broadcast(norm_doc_id, 8, "审核恢复缺少有效 Checkpoint 现场", db_doc_steps)
                            return None

                    elif expected_kind == "duplicate":
                        dup_decision = str(eff_pending.get("duplicate_decision") or "").strip().lower()
                        ov_id_str, ov_ver_int = str(eff_pending.get("overwrite_doc_id") or "").strip(), _parse_pos_int(eff_pending.get("overwrite_doc_version"))
                        has_valid_ov_target = bool(ov_id_str and ov_ver_int is not None)
                        ckpt_dedup = ckpt_vals.get("dedup_res") if (ckpt_owner_ok and isinstance(ckpt_vals.get("dedup_res"), dict)) else {}
                        ckpt_m_id, ckpt_m_ver = str(ckpt_dedup.get("matched_doc_id") or "").strip(), _parse_pos_int(ckpt_dedup.get("matched_version"), default=0)

                        # 分支 A：同决策输入 Checkpoint 已落盘但 StoreNode 尚未完成（ckpt.next 非空），改为 astream(None) 续跑
                        if ckpt_owner_ok and bool(ckpt_next) and bool(eff_decision_id) and str(ckpt_vals.get("last_decision_id") or "") == eff_decision_id:
                            logger.info("[IngestQueue] %s检测到决策 %s 输入 Checkpoint 已落盘且存在待续节点 %s，改为断点续跑 (doc_id=%s)", log_label, eff_decision_id, ckpt_next, norm_doc_id)
                            work_state = dict(ckpt_vals)
                            if work_state.get("uploader_clearance") is None and resolved_clearance is not None:
                                work_state["uploader_clearance"] = resolved_clearance
                            if copied_db_steps is not None:
                                work_state["steps"] = copied_db_steps
                        # 分支 B：StoreNode 确已执行完毕（ckpt.next 为空且处于合法收口态）
                        elif ckpt_owner_ok and not bool(ckpt_next) and (
                            str(ckpt_vals.get("overall_status") or "") in (IngestStatus.COMPLETED.value, "completed", "active", IngestStatus.FAILED.value)
                            or (
                                is_valid_duplicate_checkpoint(ckpt, norm_doc_id)
                                and (
                                    (bool(eff_decision_id) and str(ckpt_vals.get("last_decision_id") or "") == eff_decision_id)
                                    or (dup_decision == "overwrite" and has_valid_ov_target and (ckpt_m_id != ov_id_str or ckpt_m_ver != ov_ver_int))
                                )
                            )
                        ):
                            logger.info("[IngestQueue] %s检测到决策 %s 已在 StoreNode 执行完毕 (ckpt_status=%s, matched=%s)，直接收口 PG (doc_id=%s)", log_label, eff_decision_id, ckpt_vals.get("overall_status"), ckpt_m_id, norm_doc_id)
                            return await _finalize_finished_ckpt(ckpt_vals)
                        # 分支 C：尚未向图注入该决策，严格校验防重挂起现场后执行第 11 步
                        else:
                            if not is_valid_duplicate_checkpoint(ckpt, norm_doc_id) or (
                                dup_decision == "overwrite" and (not has_valid_ov_target or ov_id_str != ckpt_m_id or ov_ver_int != ckpt_m_ver)
                            ):
                                await self._mark_failed_and_broadcast(norm_doc_id, 11, "防重恢复缺少合法第 11 步挂起快照，禁止回退第 1 步", db_doc_steps)
                                return None
                            if dup_decision not in ("overwrite", "create_new", "keep_both"):
                                await self._mark_failed_and_broadcast(norm_doc_id, 11, f"防重恢复决策动作无效: {dup_decision or 'empty'}", db_doc_steps)
                                return None

                            work_state = dict(ckpt_vals)
                            if dup_decision == "overwrite":
                                dedup_copy = {**(work_state.get("dedup_res") or {}), "confirmed_overwrite_doc_id": ov_id_str, "confirmed_overwrite_version": ov_ver_int, "matched_doc_id": ov_id_str, "matched_version": ov_ver_int}
                                work_state.update({"force_overwrite": True, "allow_duplicate": False, "confirmed_overwrite_doc_id": ov_id_str, "confirmed_overwrite_version": ov_ver_int, "dedup_res": dedup_copy})
                            else:
                                work_state.update({"force_overwrite": False, "allow_duplicate": True, "confirmed_overwrite_doc_id": None, "confirmed_overwrite_version": None})
                            if resolved_clearance is not None:
                                work_state["uploader_clearance"] = resolved_clearance
                            work_state.update({"last_decision_id": eff_decision_id, "resume_from_step": 11, "current_step_index": 11, "current_step_name": STEP_NAMES[10]})
                            if copied_db_steps is not None:
                                work_state["steps"] = copied_db_steps
                            actual_input = work_state
                    else:
                        return None

                    work_state.update({"overall_status": "running", "error": None, "failed_step": None})
                    await self._sync_db_pipeline_state(norm_doc_id, "running", eff_start_step, work_state.get("steps"))
                    pipeline_manager.update_state(norm_doc_id, work_state)
                    await pipeline_manager.broadcast(norm_doc_id, "pipeline_resumed", {"doc_id": norm_doc_id, "from_step": eff_start_step, "message": resume_message})
                    final_state, pending_evt = await self._stream_graph_and_merge(norm_doc_id, actual_input, work_state, preserve_keys=preserve_keys)
                    await self._finalize_post_graph_state(norm_doc_id, final_state)
                    final_after = pipeline_manager.get_state(norm_doc_id) or final_state or {}
                    if pending_evt is not None and pending_evt[0] == "pipeline_completed" and (
                        str(final_after.get("overall_status") or "") == IngestStatus.FAILED.value or final_after.get("error")
                    ):
                        return None
                    return pending_evt
                except Exception as err:
                    if work_state is not None:
                        work_state["resume_from_step"] = None
                    logger.error("[IngestQueue] %s执行失败 [doc_id=%s]: %s", log_label, norm_doc_id, err, exc_info=True)
                    if not verified_in_lease:
                        return None
                    curr = pipeline_manager.get_state(norm_doc_id) or work_state or {}
                    step_idx = curr.get("failed_step") or curr.get("current_step_index", start_step)
                    await self._mark_failed_and_broadcast(norm_doc_id, step_idx, str(err), curr.get("steps") or db_doc_steps)
                    return None

            acquired, deferred_event = await self._run_with_lease(norm_doc_id, _execute)
            if not acquired:
                logger.warning("[IngestQueue] %s未获取到租约，跳过: doc_id=%s", log_label, norm_doc_id)
                return
        except _LeaseLostError as lease_err:
            logger.error("[IngestQueue] %s中途失租中止: %s", log_label, lease_err)
            return
        finally:
            reset_trace_context(trace_token)
            sem.release()
        if deferred_event is not None:
            await pipeline_manager.broadcast(norm_doc_id, deferred_event[0], deferred_event[1])

    async def resume_after_review(
        self, doc_id: str, resume_payload: List[Dict[str, Any]], user_id: Optional[str] = None,
        tenant_id: Optional[str] = None, request_id: Optional[str] = None, decision_id: Optional[str] = None,
    ) -> None:
        await self._run_resume_flow(
            doc_id=doc_id, expected_kind="review", start_step=8, resume_message="人工审核已确认，流水线继续执行下一步",
            log_label="人工审核唤醒", preserve_keys=_REVIEW_PRESERVE_KEYS, user_id=user_id, tenant_id=tenant_id,
            request_id=request_id, decision_id=decision_id,
            pending_decision={"kind": "review", "resume_payload": resume_payload, "decision_id": decision_id, "user_id": user_id, "request_id": request_id},
        )

    async def resume_after_duplicate_decision(
        self, doc_id: str, state: Optional[Dict[str, Any]] = None, user_id: Optional[str] = None,
        tenant_id: Optional[str] = None, request_id: Optional[str] = None, decision_id: Optional[str] = None,
        pending_decision: Optional[Dict[str, Any]] = None,
    ) -> None:
        eff_decision_id = decision_id or (state.get("_decision_id") if isinstance(state, dict) else None)
        await self._run_resume_flow(
            doc_id=doc_id, expected_kind="duplicate", start_step=11, resume_message="已确认防重策略，正在完成最终入库...",
            log_label="防重决策恢复", preserve_keys=(), user_id=user_id, tenant_id=tenant_id, request_id=request_id,
            decision_id=eff_decision_id, pending_decision=pending_decision, hint_state=state,
        )

    async def _prepare_db_for_retry(self, state: Dict[str, Any], failed_step: int, enqueue_kwargs: Dict[str, Any]) -> Dict[str, Any]:
        steps = state.get("steps", [])
        for idx in range(max(0, failed_step - 1), len(steps)):
            steps[idx].update({"status": "waiting", "error": None, "duration_ms": 0})
        state.update({"error": None, "failed_step": None, "overall_status": "queued"})
        await self._sync_db_pipeline_state(enqueue_kwargs["doc_id"], "queued", failed_step, steps)
        return enqueue_kwargs

    async def _execute_stream_entry(self, msg_id: str, fields: Dict[str, str]) -> None:
        """执行单条 Redis Stream 文档解析消息（租约内行锁复核 + 租约外重入队 + 安全 XACK + 后置挂起广播）"""
        redis_cli = get_redis_client()
        doc_id, file_name = fields.get("doc_id", ""), fields.get("file_name", "document.pdf")
        raw_oss_url, file_hash = fields.get("raw_oss_url", ""), fields.get("file_hash", "")
        department, category = fields.get("department", "/public"), fields.get("category", "技术规范")
        temp_file_path, skip_review = fields.get("temp_file_path") or None, fields.get("skip_review") == "1"
        attempt, requested_from_step = int(fields.get("attempt", "0") or 0), max(1, min(11, int(fields.get("from_step", "1") or 1)))
        user_id, tenant_id, kb_id = fields.get("user_id") or None, fields.get("tenant_id") or settings.DEFAULT_TENANT_ID, fields.get("kb_id") or None
        raw_cls, raw_up_clr = fields.get("classification_level") or "", fields.get("uploader_clearance") or ""
        classification_level = int(raw_cls) if raw_cls.isdigit() else None
        uploader_clearance = int(raw_up_clr) if raw_up_clr.isdigit() else None

        trace_token = set_trace_context(request_id=fields.get("request_id") or None, tenant_id=tenant_id, user_id=user_id)
        deferred_event: Optional[Tuple[str, Dict[str, Any]]] = None
        try:
            request_id = get_request_id()
            try:
                tags = json.loads(fields.get("tags_json", "[]"))
                tags = tags if isinstance(tags, list) else []
            except Exception:
                tags = []
            try:
                doc_uuid = uuid.UUID(str(doc_id))
            except ValueError:
                await self._safe_xack(redis_cli, msg_id)
                return

            async def _execute_leased() -> Tuple[str, Optional[Tuple[str, Dict[str, Any]]], Optional[Dict[str, Any]]]:
                eff_kb_id, eff_kb_name, eff_department, eff_tenant_id = kb_id, None, department, tenant_id
                eff_cls_level, eff_uploader_clearance, eff_user_id = classification_level, uploader_clearance, user_id

                async with AsyncSessionLocal() as session:
                    db_doc = await _lock_doc(session, doc_uuid)
                    if db_doc is None:
                        cleanup_doc_temp_files(doc_id, temp_file_path)
                        return ("ack_only", None, None)
                    if db_doc.overall_status in _STALE_STREAM_SKIP_STATUSES or extract_pending_resume_decision(db_doc.pipeline_steps) is not None:
                        logger.info("[IngestQueue] 忽略过期 PEL/Stream 消息 (doc_id=%s, msg_id=%s, db_status=%s)", doc_id, msg_id, db_doc.overall_status)
                        return ("ack_only", None, None)
                    if db_doc.kb_id:
                        eff_kb_id = str(db_doc.kb_id)
                        kb_obj = await session.get(KnowledgeBase, db_doc.kb_id)
                        if kb_obj is not None:
                            eff_kb_name = kb_obj.name
                            if kb_obj.owner_dept_path:
                                eff_department = kb_obj.owner_dept_path
                    if db_doc.classification_level is not None:
                        eff_cls_level = int(db_doc.classification_level)
                    if db_doc.tenant_id:
                        eff_tenant_id = db_doc.tenant_id
                    if not eff_user_id and db_doc.created_by:
                        eff_user_id = db_doc.created_by
                    if eff_uploader_clearance is None and db_doc.created_by:
                        eff_uploader_clearance = await self._resolve_uploader_clearance(session, eff_tenant_id, db_doc.created_by)

                    state = pipeline_manager.get_state(doc_id)
                    if not state:
                        state = get_default_state(
                            doc_id=doc_id, file_name=file_name, temp_file_path=temp_file_path, department=eff_department,
                            category=category, tags=tags, skip_review=skip_review, tenant_id=eff_tenant_id, kb_id=eff_kb_id,
                            kb_name=eff_kb_name, classification_level=eff_cls_level, created_by=eff_user_id, uploader_clearance=eff_uploader_clearance,
                        )
                        state.update({"raw_oss_url": raw_oss_url, "file_hash": file_hash})
                        pipeline_manager.register_pipeline(doc_id, state)
                    else:
                        state.update({
                            "raw_oss_url": raw_oss_url or state.get("raw_oss_url"), "file_hash": file_hash or state.get("file_hash"),
                            "tenant_id": eff_tenant_id or state.get("tenant_id") or settings.DEFAULT_TENANT_ID,
                            "kb_id": eff_kb_id or state.get("kb_id"), "kb_name": eff_kb_name or state.get("kb_name"), "error": None, "failed_step": None,
                        })
                        for k, v in (("department", eff_department), ("classification_level", eff_cls_level), ("uploader_clearance", eff_uploader_clearance)):
                            if v is not None and (k != "department" or v):
                                state[k] = v
                        if eff_user_id and not state.get("created_by"):
                            state["created_by"] = eff_user_id

                    eff_step = requested_from_step if (requested_from_step > 1 and can_safely_jump_to_step(state, requested_from_step)) else 1
                    state.update({"resume_from_step": eff_step if eff_step > 1 else None, "current_step_index": eff_step, "overall_status": "running"})
                    db_doc.overall_status, db_doc.current_step_index = "running", eff_step
                    if state.get("steps") is not None:
                        db_doc.pipeline_steps = _preserve_pending_resume(state["steps"], db_doc.pipeline_steps)
                    await session.commit()

                retry_base = dict(
                    doc_id=doc_id, file_name=file_name, raw_oss_url=raw_oss_url, file_hash=file_hash, department=eff_department,
                    category=category, tags=tags, skip_review=skip_review, temp_file_path=temp_file_path, attempt=attempt + 1,
                    user_id=eff_user_id, tenant_id=eff_tenant_id, request_id=request_id, kb_id=eff_kb_id,
                    classification_level=eff_cls_level, uploader_clearance=eff_uploader_clearance,
                )

                async def _handle_transient_retry(target_state: Dict[str, Any], err_text: str, log_retry: bool) -> Optional[Tuple[str, Any, Any]]:
                    db_status = await self._get_db_doc_status(doc_id)
                    if db_status is None or db_status in _TERMINAL_SKIP_STATUSES:
                        return ("ack_only", None, None)
                    step_idx = target_state.get("failed_step") or target_state.get("current_step_index", 1)
                    if "[FORMAT_INVALID]" not in err_text and attempt < settings.INGEST_MAX_AUTO_RETRIES:
                        if log_retry:
                            logger.warning("[IngestQueue] 瞬态失败自动重试 (%s/%s): doc_id=%s, err=%s", attempt + 1, settings.INGEST_MAX_AUTO_RETRIES, doc_id, err_text)
                        return ("retry", None, await self._prepare_db_for_retry(target_state, step_idx, {**retry_base, "from_step": step_idx}))
                    return None

                try:
                    final_state, pending_evt = await self._stream_graph_and_merge(doc_id, state, state)
                    err_msg = final_state.get("error")
                    if str(final_state.get("overall_status") or "") == IngestStatus.FAILED.value or err_msg:
                        retry_res = await _handle_transient_retry(final_state, str(err_msg or ""), log_retry=True)
                        if retry_res is not None:
                            return retry_res
                    await self._finalize_post_graph_state(doc_id, final_state)
                    final_after = pipeline_manager.get_state(doc_id) or final_state or {}
                    if pending_evt is not None and pending_evt[0] == "pipeline_completed" and (
                        str(final_after.get("overall_status") or "") == IngestStatus.FAILED.value or final_after.get("error")
                    ):
                        pending_evt = None
                    return ("done", pending_evt, None)
                except Exception as err:
                    state["resume_from_step"] = None
                    logger.error("[IngestQueue] 流水线消费异常 [doc_id=%s]: %s", doc_id, err, exc_info=True)
                    curr = pipeline_manager.get_state(doc_id) or state
                    retry_res = await _handle_transient_retry(curr, str(err), log_retry=False)
                    if retry_res is not None:
                        return retry_res
                    step_idx = curr.get("failed_step") or curr.get("current_step_index", 1)
                    await self._mark_failed_and_broadcast(doc_id, step_idx, str(err), curr.get("steps"))
                    return ("done", None, None)

            acquired, lease_result = await self._run_with_lease(doc_id, _execute_leased)
            if not acquired:
                logger.info("[IngestQueue] 文档租约占用中，跳过并保留 PEL (不 XACK): doc_id=%s, msg_id=%s", doc_id, msg_id)
                return
            action, deferred_event, retry_enqueue_kwargs = lease_result
            if action == "ack_only":
                await self._safe_xack(redis_cli, msg_id)
                return
            if action == "retry" and retry_enqueue_kwargs is not None:
                try:
                    await self.enqueue_ingest_task(**retry_enqueue_kwargs)
                except Exception as enq_err:
                    logger.error("[IngestQueue] 重试重入队失败，保留 PEL 与 queued 状态等待恢复 (doc_id=%s, msg_id=%s): %s", doc_id, msg_id, enq_err)
                    return
                await self._safe_xack(redis_cli, msg_id)
                return
            if action == "done":
                await self._safe_xack(redis_cli, msg_id)
        except _LeaseLostError as lease_err:
            logger.error("[IngestQueue] 消费中途失租中止 (保留 PEL 不 XACK): %s", lease_err)
            return
        finally:
            reset_trace_context(trace_token)
        if deferred_event is not None:
            await pipeline_manager.broadcast(doc_id, deferred_event[0], deferred_event[1])

ingest_queue_service = RedisIngestQueueService()
