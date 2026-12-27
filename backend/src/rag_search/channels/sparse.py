"""src/rag_search/channels/sparse.py —— 四路召回中的归一化稀疏向量召回通道。"""

import uuid
from typing import Any, Dict, List, Optional, Sequence
from sqlalchemy import Float, String, cast, func, literal_column, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.db.models import DocumentChunk
from rag_search.channels.base import assert_authz_context, build_chunk_projection_stmt, make_candidate

NAME = "sparse"


async def search(
    session: AsyncSession,
    query_sparse: Dict[str, float],
    authz_filter_spec: Any = None,
    kb_ids: Optional[Sequence[uuid.UUID]] = None,
    category_scope: Optional[str] = None,
    tags_scope: Optional[List[str]] = None,
    top_k: int = 20,
) -> List[Dict[str, Any]]:
    """稀疏向量归一化词频内积召回 Top-K"""
    assert_authz_context(authz_filter_spec)
    if not query_sparse:
        return []

    tokens = list(query_sparse.keys())
    if not tokens:
        return []

    token_array = cast(tokens, ARRAY(String))
    match_count_subq = (
        select(func.count())
        .select_from(func.unnest(token_array).alias("tok"))
        .where(DocumentChunk.sparse_vector.op("?")(literal_column("tok")))
        .scalar_subquery()
    )
    weight_sum_subq = (
        select(func.coalesce(func.sum(cast(DocumentChunk.sparse_vector.op("->>")(literal_column("tok")), Float)), 0.0))
        .select_from(func.unnest(token_array).alias("tok"))
        .where(DocumentChunk.sparse_vector.op("?")(literal_column("tok")))
        .scalar_subquery()
    )

    stmt = (
        build_chunk_projection_stmt(
            authz_filter_spec=authz_filter_spec,
            kb_ids=kb_ids,
            category_scope=category_scope,
            tags_scope=tags_scope,
        )
        .where(DocumentChunk.sparse_vector.op("?|")(token_array))
        .order_by(
            match_count_subq.desc(),
            weight_sum_subq.desc(),
            DocumentChunk.chunk_index.asc(),
            DocumentChunk.id.asc(),
        )
        .limit(100)
    )

    scored = []
    for row in (await session.execute(stmt)).all():
        doc_sp = row[0].sparse_vector or {}
        dot = sum(query_sparse[k] * doc_sp.get(k, 0.0) for k in tokens if k in doc_sp)
        if dot > 0.0:
            scored.append((dot, row))

    scored.sort(key=lambda x: x[0], reverse=True)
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
        for idx, (score, row) in enumerate(scored[:top_k])
    ]
