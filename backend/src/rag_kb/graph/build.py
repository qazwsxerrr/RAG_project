"""src/rag_kb/graph/build.py —— 入库 LangGraph 拓扑装配与按事件循环隔离的 PostgreSQL Checkpointer 管理。"""

import asyncio
import logging
import sys
import uuid
from typing import Any, Dict, Optional

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from rag_kb.core.config import settings
from rag_kb.graph.edges import (
    NODE_EMBEDDER, NODE_ENRICH, NODE_INGEST, NODE_LOADER, NODE_MINERU,
    NODE_REVIEW, NODE_SPLITTER, NODE_STORE, NODE_TABLE, NODE_TABLE_APPLY, NODE_UPLOAD,
    route_after_embedder, route_after_enrich, route_after_ingest, route_after_loader,
    route_after_mineru, route_after_review, route_after_splitter, route_after_table,
    route_after_table_apply, route_after_upload, route_from_start,
)
from rag_kb.graph.state import IngestState
from rag_kb.nodes.embedder import embedder_node
from rag_kb.nodes.enrich import enrich_node
from rag_kb.nodes.ingest import ingest_node
from rag_kb.nodes.loader import loader_node
from rag_kb.nodes.mineru import mineru_node
from rag_kb.nodes.review import review_node
from rag_kb.nodes.splitter import splitter_node
from rag_kb.nodes.store import store_node
from rag_kb.nodes.table import table_node
from rag_kb.nodes.table_apply import table_apply_node
from rag_kb.nodes.upload import upload_node
from rag_kb.services.parser.code_flowchart_service import ParsedCodeBlock, ParsedFlowchartBlock
from rag_kb.services.parser.table_service import ParsedTableBlock
from rag_kb.services.pipeline.chunker import RawChunkData

logger = logging.getLogger(__name__)

_CHECKPOINT_SETUP_ADVISORY_LOCK_ID = 728194615
_ALLOWED_CHECKPOINT_MODELS = (ParsedTableBlock, ParsedCodeBlock, ParsedFlowchartBlock, RawChunkData)

_LOOP_POOLS: Dict[int, AsyncConnectionPool] = {}
_LOOP_SAVERS: Dict[int, AsyncPostgresSaver] = {}
_LOOP_GRAPHS: Dict[int, Any] = {}
_LOOP_INIT_LOCKS: Dict[int, asyncio.Lock] = {}


def create_ingest_graph_builder() -> StateGraph:
    """构建入库流水线 StateGraph 拓扑图（直接注册 11 个 BaseNode 单例）"""
    builder = StateGraph(IngestState)
    for name, node in (
        (NODE_INGEST, ingest_node), (NODE_MINERU, mineru_node), (NODE_LOADER, loader_node),
        (NODE_UPLOAD, upload_node), (NODE_ENRICH, enrich_node), (NODE_TABLE, table_node),
        (NODE_REVIEW, review_node), (NODE_TABLE_APPLY, table_apply_node), (NODE_SPLITTER, splitter_node),
        (NODE_EMBEDDER, embedder_node), (NODE_STORE, store_node),
    ):
        builder.add_node(name, node)

    for src, router in (
        (START, route_from_start), (NODE_INGEST, route_after_ingest), (NODE_MINERU, route_after_mineru),
        (NODE_LOADER, route_after_loader), (NODE_UPLOAD, route_after_upload), (NODE_ENRICH, route_after_enrich),
        (NODE_TABLE, route_after_table), (NODE_REVIEW, route_after_review), (NODE_TABLE_APPLY, route_after_table_apply),
        (NODE_SPLITTER, route_after_splitter), (NODE_EMBEDDER, route_after_embedder),
    ):
        builder.add_conditional_edges(src, router)
    builder.add_edge(NODE_STORE, END)
    return builder


def compile_ingest_graph(checkpointer: BaseCheckpointSaver):
    """使用显式传入的 Checkpointer 编译入库图（严禁隐式回退 MemorySaver）"""
    if checkpointer is None:
        raise RuntimeError("compile_ingest_graph 必须显式提供 checkpointer，严禁静默回退 MemorySaver")
    return create_ingest_graph_builder().compile(checkpointer=checkpointer)


async def init_postgres_checkpointer() -> AsyncPostgresSaver:
    """在当前事件循环初始化 AsyncConnectionPool 与 AsyncPostgresSaver，跨进程加锁执行迁移"""
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    if loop_id in _LOOP_SAVERS:
        return _LOOP_SAVERS[loop_id]

    if sys.platform == "win32" and "Proactor" in type(loop).__name__:
        raise RuntimeError(
            f"【Checkpointer 初始化失败】Windows 下 psycopg3 不支持 {type(loop).__name__}，请使用 SelectorEventLoop！"
        )

    init_lock = _LOOP_INIT_LOCKS.setdefault(loop_id, asyncio.Lock())
    async with init_lock:
        if loop_id in _LOOP_SAVERS:
            return _LOOP_SAVERS[loop_id]

        serde = JsonPlusSerializer(
            allowed_msgpack_modules=list(_ALLOWED_CHECKPOINT_MODELS),
            allowed_json_modules=[(cls.__module__, cls.__name__) for cls in _ALLOWED_CHECKPOINT_MODELS],
        )
        pool = AsyncConnectionPool(
            conninfo=settings.pg_conninfo,
            min_size=1,
            max_size=10,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
            open=False,
        )
        try:
            await pool.open()
            async with pool.connection() as lock_conn:
                await lock_conn.execute(f"SELECT pg_advisory_lock({_CHECKPOINT_SETUP_ADVISORY_LOCK_ID})")
                try:
                    await AsyncPostgresSaver(lock_conn, serde=serde).setup()
                finally:
                    await lock_conn.execute(f"SELECT pg_advisory_unlock({_CHECKPOINT_SETUP_ADVISORY_LOCK_ID})")
            saver = AsyncPostgresSaver(pool, serde=serde)
            _LOOP_POOLS[loop_id] = pool
            _LOOP_SAVERS[loop_id] = saver
            _LOOP_GRAPHS[loop_id] = compile_ingest_graph(saver)
            logger.info("[Checkpointer] AsyncPostgresSaver 初始化成功 (loop_id=%s)", loop_id)
            return saver
        except BaseException:
            _LOOP_GRAPHS.pop(loop_id, None)
            _LOOP_SAVERS.pop(loop_id, None)
            _LOOP_POOLS.pop(loop_id, None)
            try:
                await pool.close()
            except Exception:
                pass
            raise


async def close_postgres_checkpointer() -> None:
    """关闭并移除当前事件循环绑定的 Checkpointer 连接池与编译图缓存"""
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return
    _LOOP_GRAPHS.pop(loop_id, None)
    _LOOP_SAVERS.pop(loop_id, None)
    _LOOP_INIT_LOCKS.pop(loop_id, None)
    pool = _LOOP_POOLS.pop(loop_id, None)
    if pool is not None:
        try:
            await pool.close()
        except Exception as e:
            logger.warning("[Checkpointer] 关闭 PostgreSQL 连接池异常: %s", e)


async def get_postgres_checkpointer() -> AsyncPostgresSaver:
    """异步获取当前事件循环的 AsyncPostgresSaver（未初始化时自动初始化）"""
    saver = _LOOP_SAVERS.get(id(asyncio.get_running_loop()))
    return saver if saver is not None else await init_postgres_checkpointer()


async def delete_doc_checkpoint(doc_id: str) -> None:
    """清理已完成或已取消文档的 PostgreSQL Checkpoint（失败仅告警不抛错）"""
    try:
        saver = _LOOP_SAVERS.get(id(asyncio.get_running_loop()))
    except RuntimeError:
        return
    if saver is None:
        return
    try:
        await saver.adelete_thread(str(uuid.UUID(str(doc_id))))
    except Exception as e:
        logger.warning("[Checkpointer] 清理文档 checkpoint 失败 (doc_id=%s): %s", doc_id, e)


def get_ingest_graph(checkpointer: Optional[BaseCheckpointSaver] = None):
    """获取入库编译图：显式传入 checkpointer 时即时编译；否则取当前循环绑定的持久化编译图"""
    if checkpointer is not None:
        return compile_ingest_graph(checkpointer)
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError as e:
        raise RuntimeError("【入库图未就绪】get_ingest_graph() 需在运行中的 asyncio 事件循环中调用") from e
    graph = _LOOP_GRAPHS.get(loop_id)
    if graph is None:
        raise RuntimeError("【入库图未初始化】当前事件循环尚未初始化 AsyncPostgresSaver，严禁静默回退 MemorySaver！")
    return graph
