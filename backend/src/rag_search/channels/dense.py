"""src/rag_search/channels/dense.py —— 四路召回中的稠密向量召回通道。"""

import uuid
from typing import Any, Dict, List, Optional, Sequence
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.db.models import DocumentChunk
from rag_search.channels.base import assert_authz_context, build_chunk_projection_stmt, rows_to_candidates

NAME = "dense"


async def search(
    session: AsyncSession,
    query_dense: List[float],
    authz_filter_spec: Any = None,
    kb_ids: Optional[Sequence[uuid.UUID]] = None,
    category_scope: Optional[str] = None,
    tags_scope: Optional[List[str]] = None,
    top_k: int = 20,
) -> List[Dict[str, Any]]:
    """稠密向量召回 Top-K"""
    assert_authz_context(authz_filter_spec)
    if not query_dense or len(query_dense) != 1024:
        return []

    distance_expr = DocumentChunk.dense_embedding.cosine_distance(query_dense)
    stmt = build_chunk_projection_stmt(
        (1.0 - distance_expr).label("score"),
        authz_filter_spec=authz_filter_spec,
        kb_ids=kb_ids,
        category_scope=category_scope,
        tags_scope=tags_scope,
    ).order_by(distance_expr.asc()).limit(top_k)

    rows = (await session.execute(stmt)).all()
    return rows_to_candidates(rows, NAME)
