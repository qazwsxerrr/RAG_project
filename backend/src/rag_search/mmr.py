"""src/rag_search/mmr.py —— 基于 langchain_core 的最大边际相关性多样性过滤器 (MMR)。"""

import logging
from typing import Any, Dict, List
from langchain_core.vectorstores.utils import maximal_marginal_relevance
import numpy as np

logger = logging.getLogger(__name__)


def _format_results(chunks: List[Dict[str, Any]], strip_vector: bool) -> List[Dict[str, Any]]:
    if strip_vector:
        return [{**c, "dense_embedding": None} if "dense_embedding" in c else {**c} for c in chunks]
    return [{**c} for c in chunks]


def mmr_select(
    query_dense: List[float],
    chunks: List[Dict[str, Any]],
    top_k: int = 5,
    lambda_param: float = 0.7,
    strip_vector: bool = True,
) -> List[Dict[str, Any]]:
    """执行 MMR 多样性贪心选择"""
    if not chunks or top_k <= 0:
        return []
    if len(chunks) <= top_k or not query_dense:
        return _format_results(chunks[:top_k], strip_vector)

    dim = len(query_dense)
    if not all(c.get("dense_embedding") is not None and len(c["dense_embedding"]) == dim for c in chunks):
        logger.warning("【MMR 提示】候选切片缺少稠密特征向量，自动降级为按重排得分截断。")
        return _format_results(chunks[:top_k], strip_vector)

    q_vec = np.asarray(query_dense, dtype=np.float32)
    embeddings = [c["dense_embedding"] for c in chunks]
    cand_mat = np.asarray(embeddings, dtype=np.float32)
    if q_vec.ndim != 1 or not np.all(np.isfinite(q_vec)) or float(np.linalg.norm(q_vec)) == 0.0 or not np.all(np.isfinite(cand_mat)) or np.all(np.linalg.norm(cand_mat, axis=1) == 0.0):
        return _format_results(chunks[:top_k], strip_vector)

    indices = maximal_marginal_relevance(q_vec, embeddings, lambda_mult=lambda_param, k=min(top_k, len(chunks)))
    return _format_results([chunks[i] for i in indices], strip_vector)
