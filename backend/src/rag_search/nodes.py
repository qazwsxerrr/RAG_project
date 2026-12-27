"""src/rag_search/nodes.py —— 检索 LangGraph 的全部节点函数实现（多维权限 PDP + 无 raw_oss_url 剥离）。"""

import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional
from langchain_core.runnables import RunnableConfig
from langgraph.types import StreamWriter

from rag_kb.core.config import settings
from rag_kb.core.llm import llm_gateway
from rag_kb.db.session import AsyncSessionLocal
from rag_kb.utils import tokenize
from rag_search import edges, fusion, mmr, rerank as reranker_module
from rag_search.channels import bm25, dense, hyde, sparse
from rag_search.state import RetrievalState

logger = logging.getLogger(__name__)
_REWRITE_PROMPT = (
    "你是一个专业的智能检索查询预处理器。请根据多轮对话历史，对用户的最新提问进行指代消除与主语补全，"
    "生成自包含的独立检索句。仅输出改写后的一句话，严禁多余废话。"
)


def _emit(writer: Optional[StreamWriter], payload: Dict[str, Any]) -> None:
    if writer is None:
        return
    try:
        writer(payload)
    except Exception:
        pass


def _emit_thinking(
    writer: Optional[StreamWriter],
    name: str,
    status: str,
    duration_ms: int = 0,
    count_change: Optional[str] = None,
    summary: Optional[str] = None,
) -> None:
    _emit(writer, {
        "type": "thinking_step",
        "step": {"name": name, "status": status, "duration_ms": duration_ms, "count_change": count_change, "summary": summary},
    })


async def _resolve_db_session(config: Optional[RunnableConfig]):
    existing = config.get("configurable", {}).get("db_session") if config else None
    return (existing, False) if existing is not None else (AsyncSessionLocal(), True)


def _filter_kwargs(state: RetrievalState, top_k: int) -> Dict[str, Any]:
    return {
        "authz_filter_spec": state.get("authz_filter_spec"),
        "kb_ids": state.get("kb_ids"),
        "category_scope": state.get("category_scope"),
        "tags_scope": state.get("tags_scope"),
        "top_k": top_k,
    }


async def _execute_recall_node(
    state: RetrievalState,
    writer: StreamWriter,
    config: RunnableConfig,
    node_name: str,
    step_name: str,
    start_summary: str,
    done_summary_fn: Callable[[int], str],
    search_fn: Callable[[Any], Awaitable[List[Dict[str, Any]]]],
    fallback_summary: Optional[str] = None,
) -> Dict[str, Any]:
    _emit_thinking(writer, step_name, "执行中...", summary=start_summary)
    t0 = time.perf_counter()
    db_session, should_close = await _resolve_db_session(config)
    try:
        chunks = await search_fn(db_session)
    finally:
        if should_close:
            await db_session.close()

    cost_ms = int((time.perf_counter() - t0) * 1000)
    is_fallback = fallback_summary is not None and not chunks
    _emit_thinking(
        writer,
        step_name,
        "已熔断/跳过" if is_fallback else "已执行",
        duration_ms=cost_ms,
        count_change=f"{len(chunks)} 条",
        summary=fallback_summary if is_fallback else done_summary_fn(len(chunks)),
    )
    return {
        "candidates": chunks,
        "trace": [{
            "node": node_name,
            "duration_ms": cost_ms,
            "count": len(chunks),
            "candidate_chunk_ids": [c["chunk_id"] for c in chunks],
            "candidate_doc_ids": sorted({c["document_id"] for c in chunks}),
            "status": "fallback" if is_fallback else "success",
        }],
    }


async def prepare_node(state: RetrievalState, writer: StreamWriter, config: RunnableConfig) -> Dict[str, Any]:
    _ = config
    _emit_thinking(writer, "查询预处理", "执行中...", summary="正在多轮会话指代消除并提取高维稠密与稀疏特征向量...")
    t0 = time.perf_counter()
    query = state["query"].strip()
    rewritten_query = query
    valid_history = [m for m in state.get("history", []) if m.get("content") and m.get("content") != query]
    if any(m.get("role") == "assistant" for m in valid_history):
        conv_text = "\n".join(f"{m.get('role')}: {m.get('content')}" for m in valid_history[-6:])
        try:
            rw = await llm_gateway.chat(
                messages=[
                    {"role": "system", "content": _REWRITE_PROMPT},
                    {"role": "user", "content": f"【对话历史】：\n{conv_text}\n\n【最新提问】：\n{query}\n\n请输出独立检索查询："},
                ],
                temperature=0.1,
                max_tokens=150,
            )
            rw = rw.strip().strip("\"'")
            if rw:
                rewritten_query = rw
        except Exception as exc:
            logger.warning("【指代消除跳过】LLM 改写异常: %s", exc)

    from rag_kb.services.mcp.server import execute_core_embeddings_extraction

    dense_list, sparse_list = await execute_core_embeddings_extraction(texts=[rewritten_query], include_sparse=True, batch_size=1)
    dense_vec, sparse_vec = dense_list[0], (sparse_list[0] if sparse_list else {})
    tsquery_tokens = tokenize.cut_for_index(rewritten_query)
    cost_ms = int((time.perf_counter() - t0) * 1000)
    summary_desc = (
        f"完成多轮指代消除 (改写为: '{rewritten_query[:25]}...')，提取特征"
        if rewritten_query != query
        else "查询语义完整自包含，提取 1024 维特征向量与倒排分词"
    )
    _emit_thinking(writer, "查询预处理", "已执行", duration_ms=cost_ms, count_change="1 句", summary=summary_desc)
    return {
        "rewritten_query": rewritten_query,
        "dense_vec": dense_vec,
        "sparse_vec": sparse_vec,
        "tsquery_tokens": tsquery_tokens,
        "trace": [{"node": edges.NODE_PREPARE, "duration_ms": cost_ms, "status": "success", "rewritten_query": rewritten_query}],
    }


async def dense_node(state: RetrievalState, writer: StreamWriter, config: RunnableConfig) -> Dict[str, Any]:
    return await _execute_recall_node(
        state, writer, config, edges.NODE_DENSE, "稠密召回", "并发检索 1024 维 HNSW 向量索引...",
        lambda n: f"HNSW 1024 维语义向量召回 Top-{n}",
        lambda db: dense.search(session=db, query_dense=state["dense_vec"], **_filter_kwargs(state, settings.RETRIEVAL_RECALL_TOP_N)),
    )


async def sparse_node(state: RetrievalState, writer: StreamWriter, config: RunnableConfig) -> Dict[str, Any]:
    return await _execute_recall_node(
        state, writer, config, edges.NODE_SPARSE, "稀疏召回", "计算 JSONB 稀疏特征与 L2 内积打分...",
        lambda n: f"L2 归一化稀疏内积召回 Top-{n}",
        lambda db: sparse.search(session=db, query_sparse=state["sparse_vec"], **_filter_kwargs(state, settings.RETRIEVAL_RECALL_TOP_N)),
    )


async def bm25_node(state: RetrievalState, writer: StreamWriter, config: RunnableConfig) -> Dict[str, Any]:
    return await _execute_recall_node(
        state, writer, config, edges.NODE_BM25, "关键词召回", "检索 Tantivy Okapi BM25 倒排索引...",
        lambda n: f"Tantivy Okapi BM25 倒排索引召回 Top-{n}",
        lambda db: bm25.search(session=db, tsquery_tokens=state["tsquery_tokens"], **_filter_kwargs(state, settings.RETRIEVAL_RECALL_TOP_N)),
    )


async def hyde_node(state: RetrievalState, writer: StreamWriter, config: RunnableConfig) -> Dict[str, Any]:
    if not state.get("enable_hyde", True):
        return {"candidates": [], "trace": [{"node": edges.NODE_HYDE, "status": "skipped", "candidate_chunk_ids": [], "candidate_doc_ids": []}]}
    return await _execute_recall_node(
        state, writer, config, edges.NODE_HYDE, "假设性搜索", "大模型正在构思撰写假想技术解答并二次召回...",
        lambda n: f"专家假想技术文档二次召回 Top-{n}",
        lambda db: hyde.search(session=db, query=state["rewritten_query"], **_filter_kwargs(state, settings.HYDE_TOP_N)),
        fallback_summary="假想问答超时熔断保护，跳过本路",
    )


async def fuse_node(state: RetrievalState, writer: StreamWriter) -> Dict[str, Any]:
    scene_type = state.get("scene_type", "general")
    _emit_thinking(writer, "RRF 融合", "执行中...", summary=f"场景 '{scene_type}' 动态加权倒数排名融合去重中...")
    t0 = time.perf_counter()
    raw_candidates = state.get("candidates", [])
    fused = fusion.fuse(candidates=raw_candidates, scene_type=scene_type, k=settings.RRF_K, top_n=settings.FUSE_TOP_N)
    cost_ms = int((time.perf_counter() - t0) * 1000)
    _emit_thinking(
        writer, "RRF 融合", "已执行", duration_ms=cost_ms,
        count_change=f"{len(raw_candidates)} -> {len(fused)} 条",
        summary=f"场景 '{scene_type}' 动态加权倒数排名去重融合",
    )
    return {
        "fused_chunks": fused,
        "trace": [{"node": edges.NODE_FUSE, "duration_ms": cost_ms, "input_count": len(raw_candidates), "output_count": len(fused), "status": "success"}],
    }


async def rerank_node(state: RetrievalState, writer: StreamWriter) -> Dict[str, Any]:
    _emit_thinking(writer, "重排", "执行中...", summary="正在使用 BGE-Reranker-v2 交叉注意力深度打分...")
    t0 = time.perf_counter()
    fused = state.get("fused_chunks", [])
    reranked, dropped = await reranker_module.rerank(query=state["rewritten_query"], chunks=fused, top_n=settings.RERANK_TOP_N)
    cost_ms = int((time.perf_counter() - t0) * 1000)
    _emit_thinking(
        writer, "重排", "已执行", duration_ms=cost_ms,
        count_change=f"{len(fused)} -> {len(reranked)} 条",
        summary=f"Cross-Encoder 交叉注意力打分，检出丢弃审计 {len(dropped)} 条",
    )
    return {
        "reranked_chunks": reranked,
        "dropped_chunks": dropped,
        "trace": [{"node": edges.NODE_RERANK, "duration_ms": cost_ms, "input_count": len(fused), "output_count": len(reranked), "dropped_count": len(dropped), "status": "success"}],
    }


async def mmr_node(state: RetrievalState, writer: StreamWriter) -> Dict[str, Any]:
    _emit_thinking(writer, "MMR 去重", "执行中...", summary="正在使用最大边际相关性贪心筛选互补黄金切片...")
    t0 = time.perf_counter()
    reranked = state.get("reranked_chunks", [])
    requested_top_k = state.get("top_k")
    effective_top_k = max(1, min(20, int(requested_top_k))) if requested_top_k else settings.FINAL_TOP_K
    final_chunks = mmr.mmr_select(
        query_dense=state["dense_vec"], chunks=reranked, top_k=effective_top_k, lambda_param=settings.MMR_LAMBDA, strip_vector=True,
    )
    cost_ms = int((time.perf_counter() - t0) * 1000)

    citations: List[Dict[str, Any]] = []
    for idx, c in enumerate(final_chunks):
        c.pop("raw_oss_url", None)
        target_page = (c.get("page_idx") or 0) + 1
        doc_id, chunk_id = str(c["document_id"]), str(c["chunk_id"])
        asset_proxy = f"/api/v1/chunks/{chunk_id}/asset" if c.get("asset_url") else None
        doc_title = c.get("document_title", "") or ""
        is_pdf = doc_title.lower().endswith(".pdf")
        citations.append({
            "citation_id": idx + 1, "chunk_id": chunk_id, "document_id": doc_id, "document_title": doc_title,
            "kb_id": c.get("kb_id"), "kb_name": c.get("kb_name"), "kb_full_path": c.get("kb_full_path"),
            "classification_level": c.get("classification_level"), "chunk_label": c.get("chunk_label", ""),
            "page_idx": c.get("page_idx", 0), "display_page": target_page, "bbox": c.get("bbox", []),
            "snippet": c.get("content", "")[:220].strip(), "asset_url": asset_proxy,
            "is_table": bool(c.get("is_table", False)), "table_html": c.get("table_html"),
            "preview_url": f"/api/v1/documents/{doc_id}/preview",
            "page_render_url": f"/api/v1/documents/{doc_id}/pages/{target_page}" if is_pdf else None,
            "asset_proxy_url": asset_proxy, "is_pdf": is_pdf, "score": c.get("score", 0.0),
        })

    _emit(writer, {"type": "citations", "citations": citations})
    _emit_thinking(
        writer, "MMR 去重", "已执行", duration_ms=cost_ms,
        count_change=f"{len(reranked)} -> {len(final_chunks)} 条",
        summary=f"最大边际相关性贪心选择 (λ={settings.MMR_LAMBDA})，提炼 {len(final_chunks)} 条互补黄金切片",
    )
    return {
        "results": final_chunks,
        "citations": citations,
        "trace": [{"node": edges.NODE_MMR, "duration_ms": cost_ms, "input_count": len(reranked), "output_count": len(final_chunks), "status": "success"}],
    }
