"""src/rag_search/rerank.py —— 云端 Cross-Encoder 交叉精排器与丢弃审计诊断。"""

import logging
import math
import time
from typing import Any, Dict, List, Optional, Tuple
import httpx

from rag_kb.core.config import derive_provider_from_url, settings
from rag_kb.core.logging.audit import record_audit_log
from rag_kb.core.network.egress import SSRFSecurityError
from rag_kb.core.network.http_pool import format_safe_upstream_meta, request_external
from rag_kb.core.resilience import retry_on_transient

logger = logging.getLogger(__name__)


@retry_on_transient(service_name="Reranker.post")
async def _post_rerank_with_retry(endpoint: str, headers: dict, payload: dict) -> httpx.Response:
    res = await request_external("POST", endpoint, headers=headers, json=payload, timeout=30.0)
    res.raise_for_status()
    return res


class Reranker:
    """云端 Cross-Encoder 重排器"""

    def __init__(self) -> None:
        self.base_url = settings.RERANK_BASE_URL.rstrip("/")
        self.model_name = settings.RERANK_MODEL
        self.enabled = settings.RERANK_ENABLED

    async def _resolve_credentials(self) -> Tuple[str, str]:
        try:
            from rag_kb.core.model_credentials import get_credential
            cred = await get_credential(derive_provider_from_url(self.base_url), scope="model:rerank")
            return cred.api_key, (cred.base_url or self.base_url).rstrip("/")
        except Exception as exc:
            detail = type(exc).__name__ if isinstance(exc, httpx.HTTPError) else exc
            raise RuntimeError(f"【精排模型凭据错误】未能从鉴权中心获取 Rerank 短期租约凭据: {detail} (Fail-Fast)") from None

    async def rerank(self, query: str, chunks: List[Dict[str, Any]], top_n: int = 20) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """执行交叉精排与丢弃审计诊断"""
        if not chunks:
            return [], []
        if not self.enabled:
            return chunks[:max(0, top_n)], []
        if top_n <= 0:
            return [], [{**c} for c in chunks]

        t0 = time.perf_counter()
        details = {"model": self.model_name, "docs_count": len(chunks)}
        try:
            api_key, base_url = await self._resolve_credentials()
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            payload = {
                "model": self.model_name,
                "query": query.strip(),
                "documents": [c.get("content", "") for c in chunks],
                "top_n": min(top_n, len(chunks)),
                "return_documents": False,
            }
            try:
                res = await _post_rerank_with_retry(f"{base_url}/rerank", headers, payload)
            except SSRFSecurityError:
                raise
            except httpx.HTTPStatusError as exc:
                err_msg = f"【Rerank 接口错误】HTTP {exc.response.status_code}{format_safe_upstream_meta(exc.response)}"
                logger.error(err_msg)
                raise RuntimeError(err_msg) from None
            except Exception as exc:
                logger.error("【Rerank 网络异常】请求失败: %s", type(exc).__name__)
                raise RuntimeError(f"BGE Rerank API 连接失败: {type(exc).__name__}") from None

            try:
                data = res.json()
            except ValueError:
                raise RuntimeError(f"【Rerank 格式异常】HTTP {res.status_code} 返回非有效 JSON 载荷") from None
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise RuntimeError(f"【Rerank 格式异常】响应缺少有效的 'results' 字段{format_safe_upstream_meta(data)}") from None

            raw_results = data["results"]
            if not raw_results:
                raise RuntimeError("【Rerank 格式异常】响应 'results' 为空列表")

            effective_top_n = min(top_n, len(chunks))
            validated_entries: List[Tuple[int, float, int]] = []
            seen_indices = set()
            for pos, item in enumerate(raw_results):
                if not isinstance(item, dict):
                    raise RuntimeError(f"【Rerank 格式异常】第 {pos} 条结果不是对象")
                raw_idx = item.get("index")
                if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
                    raise RuntimeError(f"【Rerank 索引异常】第 {pos} 条结果缺少合法整数 index (type={type(raw_idx).__name__})")
                if raw_idx < 0 or raw_idx >= len(chunks):
                    raise RuntimeError(
                        f"【Rerank 索引越界】第 {pos} 条结果 index={raw_idx} 超出有效范围 [0, {len(chunks) - 1}]"
                    )
                if raw_idx in seen_indices:
                    raise RuntimeError(f"【Rerank 索引重复】响应包含重复的 index={raw_idx}")

                raw_score = item.get("relevance_score")
                if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                    raise RuntimeError(
                        f"【Rerank 分值异常】index={raw_idx} 缺少合法数值 relevance_score (type={type(raw_score).__name__})"
                    )
                score_val = float(raw_score)
                if not math.isfinite(score_val):
                    raise RuntimeError(
                        f"【Rerank 分值异常】index={raw_idx} 的 relevance_score 非有限数值"
                    )

                seen_indices.add(raw_idx)
                validated_entries.append((raw_idx, score_val, pos))

            # 按原始浮点分值降序稳定排列（同分保留上游返回顺序），再截取 effective_top_n 并舍入
            validated_entries.sort(key=lambda entry: (-entry[1], entry[2]))
            top_entries = validated_entries[:effective_top_n]
            selected = {idx for idx, _, _ in top_entries}
            reranked = [{**chunks[idx], "score": round(score_val, 6)} for idx, score_val, _ in top_entries]
            dropped: List[Dict[str, Any]] = []
            for orig_idx, c in enumerate(chunks):
                if orig_idx in selected:
                    continue
                dropped_copy = {**c}
                for ch, rank in dropped_copy.get("channel_ranks", {}).items():
                    if rank <= 3:
                        dropped_copy["remark"] = f"{ch}_recall_drop_in_rerank"
                        logger.warning(
                            "【Rerank 丢弃审计】切片 %s (%s) 在初始通道 '%s' 排名第 %s，但在 Rerank 交叉精排中跌出前 %s！",
                            dropped_copy["chunk_id"], dropped_copy.get("chunk_label", ""), ch, rank, top_n,
                        )
                dropped.append(dropped_copy)

            await record_audit_log(action="RERANK_INFERENCE", resource_id="reranker-cross-encoder", duration_ms=int((time.perf_counter() - t0) * 1000), status="SUCCESS", details=details)
            return reranked, dropped
        except Exception as exc:
            await record_audit_log(action="RERANK_INFERENCE", resource_id="reranker-cross-encoder", duration_ms=int((time.perf_counter() - t0) * 1000), status="FAILED", error_msg=str(exc), details=details)
            raise


_reranker: Optional[Reranker] = None


def get_reranker() -> Reranker:
    global _reranker
    if _reranker is None:
        _reranker = Reranker()
    return _reranker


async def rerank(query: str, chunks: List[Dict[str, Any]], top_n: int = 20) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    return await get_reranker().rerank(query, chunks, top_n)
