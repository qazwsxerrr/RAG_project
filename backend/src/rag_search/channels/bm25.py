"""src/rag_search/channels/bm25.py —— 基于 PostgreSQL + ParadeDB pg_search 的事务一致 BM25 召回通道。"""

import re
import uuid
from typing import Any, Dict, List, Optional, Sequence
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.db.models import DocumentChunk
from rag_search.channels.base import (
    assert_authz_context,
    build_chunk_projection_stmt,
    rows_to_candidates,
)

NAME = "bm25"

# 与 001_pg_search_bm25.sql 中的 rag_normalize_bm25_text 保持一致，剔除空白、中英文/全角标点与零宽不可见字符
_BM25_NOISE_RE = re.compile(
    r"[\s!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~"
    r"\u00A0\u00AD\u00B7\u2000-\u206F\u2190-\u27BF\u3000-\u303F\uFEFF"
    r"\uFF00-\uFF0F\uFF1A-\uFF20\uFF3B-\uFF40\uFF5B-\uFF65\uFFE0-\uFFEE]+"
)


def normalize_bm25_query(raw_query: Optional[str]) -> str:
    """清理查询中的空白与标点噪声；纯标点或空输入返回空串。"""
    if not raw_query:
        return ""
    return _BM25_NOISE_RE.sub(" ", raw_query).strip()


async def search(
    session: AsyncSession,
    query: str,
    authz_filter_spec: Any = None,
    kb_ids: Optional[Sequence[uuid.UUID]] = None,
    category_scope: Optional[str] = None,
    tags_scope: Optional[List[str]] = None,
    top_k: int = 20,
) -> List[Dict[str, Any]]:
    """SQL 多维权限前置过滤（在 LIMIT 之前生效）+ ParadeDB pg_search 原生 BM25 召回。"""
    assert_authz_context(authz_filter_spec)

    cleaned_query = normalize_bm25_query(query)
    if not cleaned_query or top_k <= 0:
        return []

    score_col = func.pdb.score(DocumentChunk.id)
    stmt = (
        build_chunk_projection_stmt(
            score_col.label("bm25_score"),
            authz_filter_spec=authz_filter_spec,
            kb_ids=kb_ids,
            category_scope=category_scope,
            tags_scope=tags_scope,
        )
        .where(DocumentChunk.bm25_text.op("|||")(cleaned_query))
        .order_by(score_col.desc(), DocumentChunk.id.asc())
        .limit(int(top_k))
    )
    rows = (await session.execute(stmt)).all()
    return rows_to_candidates(
        [r for r in rows if r[5] is not None and float(r[5]) > 0.0],
        channel_name=NAME,
    )
