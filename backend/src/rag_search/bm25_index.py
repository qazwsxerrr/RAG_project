"""src/rag_search/bm25_index.py —— 基于 Tantivy 0.27 的多租户持久化 Okapi BM25 倒排索引管理器。

注：文档签名元数据附着在每篇文档首切片的 `is_doc_head`/`doc_sig` 字段上，不插入额外合成元数据文档，避免合成文档污染段统计。
"""

from __future__ import annotations

import asyncio, hashlib, logging, os, threading, time, uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

import tantivy
from sqlalchemy import String, and_, any_, cast, func, literal, select, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID as PG_UUID, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from rag_kb.core.authz.models import format_kb_full_path
from rag_kb.core.config import settings
from rag_kb.db.models import Document, DocumentChunk, KnowledgeBase
from rag_kb.utils.tokenize import cut_for_index

if os.name == "nt":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)
_SIG_VER, _ACTIVE_STATUSES = "v1", ("active", "completed")
_STAT_KEYS = ("init_builds", "hot_rebuilds", "hook_syncs", "search_calls")

def _build_schema() -> tantivy.Schema:
    sb = tantivy.SchemaBuilder()
    for name, stored, tok, opt in (
        ("chunk_id", True, "raw", "basic"), ("document_id", True, "raw", "basic"),
        ("tokens", False, "ws_lower", "freq"), ("is_doc_head", False, "raw", "basic"), ("doc_sig", True, "raw", "basic"),
    ):
        sb.add_text_field(name, stored=stored, tokenizer_name=tok, index_option=opt)
    return sb.build()

def _register_ws_lower(idx: tantivy.Index) -> tantivy.Index:
    idx.register_tokenizer("ws_lower", tantivy.TextAnalyzerBuilder(tantivy.Tokenizer.whitespace()).filter(tantivy.Filter.lowercase()).build())
    return idx

def _open_index(index_dir: Path, create: bool = False) -> tantivy.Index:
    if create:
        index_dir.mkdir(parents=True, exist_ok=True)
    idx = tantivy.Index.open(str(index_dir)) if ((not create) or tantivy.Index.exists(str(index_dir))) else tantivy.Index(_build_schema(), path=str(index_dir))
    return _register_ws_lower(idx)

def get_tenant_index_dir(tenant_id: str) -> Path:
    p = urlparse(settings.pg_conninfo)
    dsn_h = hashlib.sha256(f"{p.scheme}://{p.username or ''}@{p.hostname or ''}:{p.port or 5432}{p.path}".encode()).hexdigest()[:12]
    return Path(settings.DATA_PARSED_DIR).resolve().parent / "bm25_index" / dsn_h / hashlib.sha256(str(tenant_id).encode()).hexdigest()[:16]

def _read_meta_token(index_dir: Path) -> Optional[bytes]:
    try:
        return hashlib.md5((index_dir / "meta.json").read_bytes()).digest()
    except OSError:
        return None

def _open_writer(index: tantivy.Index):
    for attempt in range(6):
        try:
            return index.writer(heap_size=50_000_000, num_threads=1)
        except ValueError as exc:
            if ("lock" not in str(exc).lower() and "failed to acquire" not in str(exc).lower()) or attempt == 5:
                raise
            time.sleep(min(0.05 * (2 ** attempt), 0.5))
    raise RuntimeError("unreachable")

def _lock_fd(fd: int, unlock: bool = False) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN if unlock else (fcntl.LOCK_EX | fcntl.LOCK_NB))

def _acquire_os_lock(index_dir: Path, cancel_evt: Optional[threading.Event] = None) -> Optional[int]:
    if cancel_evt is not None and cancel_evt.is_set():
        return None
    index_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(index_dir / ".bm25_sync.lock"), os.O_CREAT | os.O_RDWR)
    deadline, delay = time.monotonic() + 30.0, 0.02
    try:
        while True:
            if cancel_evt is not None and cancel_evt.is_set():
                return None
            try:
                _lock_fd(fd, unlock=False)
            except OSError:
                if cancel_evt is not None and cancel_evt.is_set():
                    return None
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"等待 BM25 跨进程索引锁超时: {index_dir}")
                if cancel_evt.wait(delay) if cancel_evt is not None else (time.sleep(delay) or False):
                    return None
                delay = min(delay * 1.5, 0.2)
                continue
            if cancel_evt is not None and cancel_evt.is_set():
                _lock_fd(fd, unlock=True)
                return None
            locked_fd, fd = fd, -1
            return locked_fd
    finally:
        if fd >= 0:
            os.close(fd)

def _release_os_lock(fd: int) -> None:
    try:
        _lock_fd(fd, unlock=True)
    finally:
        os.close(fd)

async def _run_thread_owned(
    fn: Callable[..., Any],
    *args: Any,
    on_cancel: Optional[Callable[[], None]] = None,
    cleanup_on_cancel: Optional[Callable[[Any], None]] = None,
) -> Any:
    fut = asyncio.get_running_loop().run_in_executor(None, fn, *args)
    cancelled = False
    while True:
        try:
            res = await asyncio.shield(fut)
            break
        except asyncio.CancelledError:
            if not cancelled and on_cancel is not None:
                on_cancel()
            cancelled = True
    if cancelled:
        if res is not None and cleanup_on_cancel is not None:
            await _run_thread_uninterruptible(cleanup_on_cancel, res)
        raise asyncio.CancelledError()
    return res

async def _run_thread_uninterruptible(fn: Callable[..., Any], *args: Any) -> Any:
    return await _run_thread_owned(fn, *args)

def _resolve_snapshot_engine(session: AsyncSession) -> AsyncEngine:
    bind = getattr(session, "bind", None)
    if isinstance(bind, AsyncEngine):
        return bind
    if isinstance(bind, AsyncConnection):
        return bind.engine
    from rag_kb.db.session import engine
    return engine

def _is_caller_in_tx(session: AsyncSession) -> bool:
    return bool(session.in_transaction() or isinstance(getattr(session, "bind", None), AsyncConnection))

def _has_pending_orm_writes(session: AsyncSession) -> bool:
    return bool(session.new or session.dirty or session.deleted)

async def _probe_tx_state(session: AsyncSession) -> Tuple[bool, str]:
    row = (await session.execute(text("SELECT pg_current_xact_id_if_assigned() IS NOT NULL, current_setting('transaction_isolation')"))).one()
    return bool(row[0]), str(row[1]).lower()

def _read_disk_sigs(index: tantivy.Index) -> Dict[str, str]:
    searcher = index.searcher()
    if searcher.num_docs <= 0:
        return {}
    q_head = tantivy.Query.term_query(index.schema, "is_doc_head", "1", index_option="basic")
    docs = (searcher.doc(addr) for _, addr in searcher.search(q_head, limit=searcher.num_docs).hits)
    return {str(d.get_first("document_id")): str(d.get_first("doc_sig")) for d in docs if d.get_first("document_id") is not None and d.get_first("doc_sig") is not None}

def _apply_diff_to_index(index: tantivy.Index, to_delete: Iterable[str], upsert_docs: Dict[str, List[Tuple[str, str, Optional[str], Optional[str], Optional[str]]]], pg_sigs: Dict[str, str]) -> None:
    tok_cache: Dict[Tuple[str, str, str], str] = {}
    with _open_writer(index) as writer:
        if not pg_sigs and not upsert_docs:
            writer.delete_all_documents()
        else:
            for did in to_delete:
                writer.delete_documents_by_term("document_id", did)
        for did, chunks in upsert_docs.items():
            sig = pg_sigs[did]
            for idx, (cid, content, title, dept_path, kb_name) in enumerate(chunks):
                kb_path = format_kb_full_path(dept_path, kb_name)
                norm_title = str(title or "").strip() if kb_path else ""
                cache_key = (kb_path, norm_title, content)
                tokens = tok_cache.get(cache_key)
                if tokens is None:
                    tokens = cut_for_index(f"{kb_path} {norm_title} {content}".strip() if kb_path else content).strip() or "空切片"
                    if len(tok_cache) < 8192:
                        tok_cache[cache_key] = tokens
                doc = tantivy.Document()
                for k, v in (("chunk_id", cid), ("document_id", did), ("tokens", tokens)) + ((("is_doc_head", "1"), ("doc_sig", sig)) if idx == 0 else ()):
                    doc.add_text(k, v)
                writer.add_document(doc)
        writer.commit()
    index.reload()

def _active_doc_stmt(stmt, tenant_id: Optional[str] = None):
    stmt = stmt.join(KnowledgeBase, and_(KnowledgeBase.id == Document.kb_id, KnowledgeBase.tenant_id == Document.tenant_id)).where(
        Document.is_active.is_(True), Document.overall_status.in_(_ACTIVE_STATUSES), KnowledgeBase.status == "ACTIVE"
    )
    return stmt.where(Document.tenant_id == tenant_id) if tenant_id is not None else stmt

async def _fetch_pg_doc_sigs(session: AsyncSession, tenant_id: str) -> Dict[str, str]:
    parts = (
        literal(f"{_SIG_VER}|"), func.coalesce(KnowledgeBase.owner_dept_path, literal("")), literal("|"),
        func.coalesce(KnowledgeBase.name, literal("")), literal("|"), func.coalesce(Document.title, literal("")), literal("|"),
        func.coalesce(Document.file_hash, literal("")), literal("|"), func.coalesce(cast(Document.version, String), literal("1")), literal("|"),
        func.string_agg(cast(DocumentChunk.id, String) + literal(":") + func.md5(DocumentChunk.content), aggregate_order_by(literal(","), DocumentChunk.chunk_index.asc(), DocumentChunk.id.asc())),
    )
    stmt = _active_doc_stmt(select(Document.id, func.md5(sum(parts[1:], parts[0])).label("doc_sig")), tenant_id).join(
        DocumentChunk, DocumentChunk.document_id == Document.id
    ).group_by(Document.id, KnowledgeBase.id)
    return {str(r[0]): str(r[1]) for r in (await session.execute(stmt)).all() if r[0] is not None and r[1] is not None}

async def _fetch_chunks_for_docs(session: AsyncSession, tenant_id: str, doc_ids: Sequence[str], batch_size: int = 5000):
    if not doc_ids:
        return {}
    unique_ids = list(dict.fromkeys(doc_ids))
    step = max(1, int(batch_size))
    grouped: Dict[str, List[Tuple[str, str, Optional[str], Optional[str], Optional[str]]]] = {}
    base_stmt = _active_doc_stmt(
        select(Document.id, DocumentChunk.id, DocumentChunk.content, Document.title, KnowledgeBase.owner_dept_path, KnowledgeBase.name),
        tenant_id,
    ).join(DocumentChunk, DocumentChunk.document_id == Document.id)
    for start in range(0, len(unique_ids), step):
        batch_uuids = [d if isinstance(d, uuid.UUID) else uuid.UUID(str(d)) for d in unique_ids[start : start + step]]
        stmt = base_stmt.where(
            Document.id == any_(cast(literal(batch_uuids, type_=ARRAY(PG_UUID(as_uuid=True))), ARRAY(PG_UUID(as_uuid=True))))
        ).order_by(Document.id.asc(), DocumentChunk.chunk_index.asc(), DocumentChunk.id.asc())
        for r in (await session.execute(stmt)).all():
            grouped.setdefault(str(r[0]), []).append((str(r[1]), r[2], r[3], r[4], r[5]))
    return grouped

@dataclass
class TenantBm25Handle:
    tenant_id: str
    index_dir: Path
    index: tantivy.Index
    initialized: bool = False
    synced_sigs: Optional[Dict[str, str]] = None
    meta_token: Optional[bytes] = None
    converged: bool = True

def _empty_transient_handle(tenant_id: str, index_dir: Path) -> TenantBm25Handle:
    return TenantBm25Handle(tenant_id, index_dir, _register_ws_lower(tantivy.Index(_build_schema())), initialized=False, synced_sigs={}, converged=False)

class Bm25IndexManager:
    """多租户 Tantivy BM25 索引生命周期与签名对账管理器"""

    def __init__(self) -> None:
        self._handles: Dict[Tuple[str, str], TenantBm25Handle] = {}
        self._async_locks: Dict[Tuple[int, str], asyncio.Lock] = {}
        self._stats: Dict[str, Dict[str, int]] = {}

    def record_search_call(self, tenant_id: str) -> None:
        self._stats.setdefault(tenant_id, dict.fromkeys(_STAT_KEYS, 0))["search_calls"] += 1

    def get_stats(self, tenant_id: Optional[str] = None) -> Dict[str, int]:
        return dict(self._stats.get(tenant_id, dict.fromkeys(_STAT_KEYS, 0))) if tenant_id is not None else {k: sum(b[k] for b in self._stats.values()) for k in _STAT_KEYS}

    def reset_stats(self, tenant_id: Optional[str] = None) -> None:
        self._stats.pop(tenant_id, None) if tenant_id is not None else self._stats.clear()

    def close(self, tenant_id: Optional[str] = None) -> None:
        self._handles = {} if tenant_id is None else {k: v for k, v in self._handles.items() if k[0] != tenant_id}
        self._async_locks = {} if tenant_id is None else {k: v for k, v in self._async_locks.items() if k[1] != tenant_id}

    @asynccontextmanager
    async def _tenant_sync_lock(self, tenant_id: str, index_dir: Path) -> AsyncIterator[None]:
        async_lock = self._async_locks.setdefault((id(asyncio.get_running_loop()), tenant_id), asyncio.Lock())
        await async_lock.acquire()
        try:
            cancel_evt = threading.Event()
            fd = await _run_thread_owned(
                _acquire_os_lock,
                index_dir,
                cancel_evt,
                on_cancel=cancel_evt.set,
                cleanup_on_cancel=_release_os_lock,
            )
            if fd is None:
                raise asyncio.CancelledError()
            try:
                yield
            finally:
                await _run_thread_uninterruptible(_release_os_lock, fd)
        finally:
            async_lock.release()

    def _try_open_cached_or_disk(self, tenant_id: str, index_dir: Path) -> Optional[TenantBm25Handle]:
        key, cur_token = (tenant_id, str(index_dir)), _read_meta_token(index_dir)
        if cur_token is None:
            self._handles.pop(key, None)
            return None
        handle = self._handles.get(key)
        if handle is not None:
            if cur_token != handle.meta_token or handle.synced_sigs is None:
                handle.index.reload()
                handle.synced_sigs, handle.meta_token = _read_disk_sigs(handle.index), cur_token
            return handle
        try:
            idx = _open_index(index_dir, create=False)
            idx.reload()
            new_handle = TenantBm25Handle(tenant_id, index_dir, idx, synced_sigs=_read_disk_sigs(idx), meta_token=cur_token)
            return self._handles.setdefault(key, new_handle)
        except Exception:
            return None

    async def ensure_synced(self, session: AsyncSession, tenant_id: str, *, source: str = "search") -> TenantBm25Handle:
        index_dir = get_tenant_index_dir(tenant_id)
        if _has_pending_orm_writes(session):
            handle = await asyncio.to_thread(self._try_open_cached_or_disk, tenant_id, index_dir)
            return handle if handle is not None else await asyncio.to_thread(_empty_transient_handle, tenant_id, index_dir)
        key = (tenant_id, str(index_dir))
        target_engine = _resolve_snapshot_engine(session)
        caller_in_tx = _is_caller_in_tx(session)
        if caller_in_tx:
            has_uncommitted_writes, tx_iso = await _probe_tx_state(session)
            if has_uncommitted_writes or tx_iso != "read committed":
                handle = await asyncio.to_thread(self._try_open_cached_or_disk, tenant_id, index_dir)
                return handle if handle is not None else await asyncio.to_thread(_empty_transient_handle, tenant_id, index_dir)

        last_handle: Optional[TenantBm25Handle] = None
        for _attempt in range(4):
            handle = await asyncio.to_thread(self._try_open_cached_or_disk, tenant_id, index_dir)
            disk_sigs_before = dict(handle.synced_sigs) if (handle is not None and handle.synced_sigs is not None) else {}
            meta_token_before = handle.meta_token if handle is not None else None
            drifted: Set[str] = set()
            if not caller_in_tx:
                async with target_engine.connect() as raw_conn:
                    rr_conn = await raw_conn.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
                    async with AsyncSession(bind=rr_conn, expire_on_commit=False) as snap_db:
                        pg_sigs = await _fetch_pg_doc_sigs(snap_db, tenant_id)
                        if handle is not None and handle.synced_sigs == pg_sigs:
                            handle.initialized = handle.converged = True
                            return handle
                        to_upsert = [did for did, sig in pg_sigs.items() if disk_sigs_before.get(did) != sig]
                        upsert_docs = await _fetch_chunks_for_docs(snap_db, tenant_id, to_upsert) if to_upsert else {}
            else:
                pg_sigs = await _fetch_pg_doc_sigs(session, tenant_id)
                if handle is not None and handle.synced_sigs == pg_sigs:
                    handle.initialized = handle.converged = True
                    return handle
                verify_sigs, to_upsert, upsert_docs = pg_sigs, [], {}
                for rc_attempt in range(3):
                    to_upsert = [did for did, sig in pg_sigs.items() if disk_sigs_before.get(did) != sig]
                    if not to_upsert:
                        upsert_docs, verify_sigs = {}, pg_sigs
                        break
                    upsert_docs = await _fetch_chunks_for_docs(session, tenant_id, to_upsert)
                    verify_sigs = await _fetch_pg_doc_sigs(session, tenant_id)
                    if verify_sigs == pg_sigs:
                        break
                    if rc_attempt < 2:
                        pg_sigs = verify_sigs
                if verify_sigs != pg_sigs:
                    drifted = {did for did in (set(pg_sigs) | set(verify_sigs)) if pg_sigs.get(did) != verify_sigs.get(did)}
                    to_upsert = [did for did in to_upsert if did not in drifted]
                    for did in drifted:
                        upsert_docs.pop(did, None)

            async with self._tenant_sync_lock(tenant_id, index_dir):
                try:
                    meta_before_open = _read_meta_token(index_dir)
                    handle = self._handles.get(key)
                    if handle is None or meta_before_open is None:
                        handle = TenantBm25Handle(tenant_id, index_dir, await _run_thread_owned(_open_index, index_dir, True))
                    await _run_thread_owned(handle.index.reload)
                    disk_sigs_now = await _run_thread_owned(_read_disk_sigs, handle.index)
                    meta_now = _read_meta_token(index_dir)
                    if not drifted and disk_sigs_now == pg_sigs:
                        handle.synced_sigs, handle.meta_token, handle.initialized, handle.converged = dict(disk_sigs_now), meta_now, True, True
                        self._handles[key] = handle
                        return handle
                    if disk_sigs_now != disk_sigs_before or meta_before_open != meta_token_before:
                        handle.synced_sigs, handle.meta_token = dict(disk_sigs_now), meta_now
                        self._handles[key] = handle
                        last_handle = handle
                        continue
                    to_upsert_set = set(to_upsert)
                    to_delete = ((set(disk_sigs_now) - set(pg_sigs)) | to_upsert_set) - drifted
                    missing_ids = (to_upsert_set - set(upsert_docs)) if (to_delete or to_upsert) else set()
                    committed_sigs = {did: sig for did, sig in pg_sigs.items() if did not in drifted and did not in missing_ids}
                    committed_sigs.update({did: disk_sigs_now[did] for did in drifted if did in disk_sigs_now})
                    if to_delete or to_upsert:
                        await _run_thread_owned(_apply_diff_to_index, handle.index, to_delete, upsert_docs, pg_sigs)
                        stat_key = "hook_syncs" if source == "hook" else ("init_builds" if not handle.initialized else "hot_rebuilds")
                        self._stats.setdefault(tenant_id, dict.fromkeys(_STAT_KEYS, 0))[stat_key] += 1
                    handle.synced_sigs, handle.meta_token, handle.initialized, handle.converged = committed_sigs, _read_meta_token(index_dir), True, (not drifted and not missing_ids)
                    self._handles[key] = handle
                    return handle
                except BaseException:
                    self._handles.pop(key, None)
                    raise

        if last_handle is not None:
            last_handle.converged = False
            return last_handle
        return await asyncio.to_thread(_empty_transient_handle, tenant_id, index_dir)

bm25_index_manager = Bm25IndexManager()

async def init_bm25_indices(session: AsyncSession) -> Dict[str, int]:
    enum_stmt = _active_doc_stmt(select(Document.tenant_id).distinct())
    if _is_caller_in_tx(session):
        rows = (await session.execute(enum_stmt)).all()
    else:
        async with AsyncSession(bind=_resolve_snapshot_engine(session), expire_on_commit=False) as enum_db:
            rows = (await enum_db.execute(enum_stmt)).all()
    tenant_ids = [str(r[0]) for r in rows if r[0]]
    synced = 0
    for tid in tenant_ids:
        try:
            if (await bm25_index_manager.ensure_synced(session, tid, source="init")).converged:
                synced += 1
        except Exception as exc:
            logger.warning("【BM25 预热告警】租户 %s 索引预热失败（将在首次查询自动对账）: %s", tid, exc)
    return {"tenants": len(tenant_ids), "synced": synced}

async def sync_tenant_bm25_after_commit(session: AsyncSession, tenant_id: str) -> bool:
    try:
        if _has_pending_orm_writes(session):
            logger.warning("【BM25 提交后同步告警】租户 %s 存在未刷新 ORM 变更，已跳过共享索引写入并延后至提交后对账", tenant_id)
            return False
        if _is_caller_in_tx(session):
            has_uncommitted_writes, tx_iso = await _probe_tx_state(session)
            if has_uncommitted_writes or tx_iso != "read committed":
                reason = "存在未提交写事务" if has_uncommitted_writes else f"隔离级别为 {tx_iso}"
                logger.warning("【BM25 提交后同步告警】租户 %s %s，已跳过共享索引写入并延后至提交后对账", tenant_id, reason)
                return False
        return bool((await bm25_index_manager.ensure_synced(session, tenant_id, source="hook")).converged)
    except Exception as exc:
        logger.warning("【BM25 提交后同步告警】租户 %s 增量同步失败（留待查询对账自愈）: %s", tenant_id, exc)
        return False

async def sync_document_bm25_after_commit(session: AsyncSession, tenant_id: str, doc_id: Optional[Any] = None, old_doc_id: Optional[Any] = None) -> bool:
    return await sync_tenant_bm25_after_commit(session, tenant_id)

close_bm25_indices = bm25_index_manager.close
get_bm25_stats = bm25_index_manager.get_stats
reset_bm25_stats = bm25_index_manager.reset_stats
