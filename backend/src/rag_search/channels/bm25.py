"""src/rag_search/channels/bm25.py —— 基于 Tantivy 0.27 的真实 Okapi BM25 倒排召回通道。"""

import asyncio
import uuid
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from sqlalchemy import any_, cast, literal, select
from sqlalchemy.dialects.postgresql import ARRAY, UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
import tantivy

from rag_kb.db.models import DocumentChunk
from rag_search.bm25_index import bm25_index_manager
from rag_search.channels.base import (
    apply_filters,
    assert_authz_context,
    build_chunk_projection_stmt,
    make_candidate,
)

NAME = "bm25"


async def search(
    session: AsyncSession,
    tsquery_tokens: str,
    authz_filter_spec: Any = None,
    kb_ids: Optional[Sequence[uuid.UUID]] = None,
    category_scope: Optional[str] = None,
    tags_scope: Optional[List[str]] = None,
    top_k: int = 20,
) -> List[Dict[str, Any]]:
    """前置授权过滤 + Tantivy Okapi BM25 倒排打分 + PG 二次核验补齐"""
    assert_authz_context(authz_filter_spec)

    q_tokens = list(dict.fromkeys(t.strip().lower() for t in (tsquery_tokens or "").split() if t.strip()))
    if not q_tokens or top_k <= 0:
        return []

    handle = await bm25_index_manager.ensure_synced(session, authz_filter_spec.tenant_id, source="search")
    bm25_index_manager.record_search_call(authz_filter_spec.tenant_id)

    doc_stmt = apply_filters(
        select(DocumentChunk.document_id).distinct(),
        authz_filter_spec=authz_filter_spec,
        kb_ids=kb_ids,
        category_scope=category_scope,
        tags_scope=tags_scope,
    )
    allowed_doc_ids = [str(r[0]) for r in (await session.execute(doc_stmt)).all() if r[0] is not None]
    if not allowed_doc_ids:
        return []

    searcher = handle.index.searcher()
    num_docs = searcher.num_docs
    if num_docs <= 0:
        return []

    schema = handle.index.schema
    authz_q = tantivy.Query.const_score_query(
        tantivy.Query.term_set_query(schema, "document_id", allowed_doc_ids),
        0.0,
    )
    terms_q = tantivy.Query.boolean_query([
        (tantivy.Occur.Should, tantivy.Query.term_query(schema, "tokens", tok, index_option="freq"))
        for tok in q_tokens
    ])
    full_q = tantivy.Query.boolean_query([(tantivy.Occur.Must, authz_q), (tantivy.Occur.Must, terms_q)])

    def _run_search(limit: int) -> Tuple[List[Tuple[uuid.UUID, str, float, int]], int]:
        res = searcher.search(full_q, limit=limit)
        raw_hits: List[Tuple[uuid.UUID, str, float, int]] = []
        for order_idx, (raw_score, doc_addr) in enumerate(res.hits):
            score = float(raw_score)
            if score <= 0.0:
                continue
            t_doc = searcher.doc(doc_addr)
            cid_str = t_doc.get_first("chunk_id")
            did_str = t_doc.get_first("document_id")
            if not cid_str or not did_str:
                continue
            try:
                raw_hits.append((uuid.UUID(cid_str), str(did_str), score, order_idx))
            except ValueError:
                continue
        raw_hits.sort(key=lambda item: (-item[2], item[3]))
        dedup_hits: List[Tuple[uuid.UUID, str, float, int]] = []
        seen_cids: Set[uuid.UUID] = set()
        for item in raw_hits:
            if item[0] not in seen_cids:
                seen_cids.add(item[0])
                dedup_hits.append(item)
        return dedup_hits, len(res.hits)

    batch_size = min(max(top_k * 4, 128), 2000)
    checked_cids: Set[uuid.UUID] = set()
    verified: List[Tuple[float, int, Any]] = []

    async def _hydrate_new_hits(hits: List[Tuple[uuid.UUID, str, float, int]]) -> None:
        pending = [item for item in hits if item[0] not in checked_cids]
        for start in range(0, len(pending), batch_size):
            if len(verified) >= top_k:
                break
            batch = pending[start : start + batch_size]
            batch_cids: List[uuid.UUID] = []
            batch_meta: Dict[uuid.UUID, Tuple[str, float, int]] = {}
            for cid, did_str, score, order_idx in batch:
                checked_cids.add(cid)
                batch_cids.append(cid)
                batch_meta[cid] = (did_str, score, order_idx)
            stmt = build_chunk_projection_stmt(
                authz_filter_spec=authz_filter_spec,
                kb_ids=kb_ids,
                category_scope=category_scope,
                tags_scope=tags_scope,
            ).where(
                DocumentChunk.id == any_(
                    cast(literal(batch_cids, type_=ARRAY(PG_UUID(as_uuid=True))), ARRAY(PG_UUID(as_uuid=True)))
                )
            )
            rows = (await session.execute(stmt)).all()
            for row in rows:
                chunk_obj: DocumentChunk = row[0]
                meta = batch_meta.get(chunk_obj.id)
                if meta is None or str(chunk_obj.document_id) != meta[0]:
                    continue
                verified.append((meta[1], meta[2], row))

    fetch_limit = min(max(top_k * 3, top_k + 32), num_docs)
    while True:
        hits, raw_hit_count = await asyncio.to_thread(_run_search, fetch_limit)
        await _hydrate_new_hits(hits)
        if len(verified) >= top_k or raw_hit_count < fetch_limit or fetch_limit >= num_docs:
            break
        fetch_limit = min(max(fetch_limit * 8, 2048), num_docs)

    verified.sort(key=lambda item: (-item[0], item[1]))
    return [
        make_candidate(
            chunk_obj=row[0],
            doc_title=row[1],
            kb_id=str(row[2]),
            kb_name=row[3],
            effective_classification_level=int(row[4]),
            score=score,
            channel_name=NAME,
            rank=idx + 1,
        )
        for idx, (score, _order_idx, row) in enumerate(verified[:top_k])
    ]
