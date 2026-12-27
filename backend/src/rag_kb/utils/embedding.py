"""src/rag_kb/utils/embedding.py —— 向量获取工具：封装 OpenAI 兼容 /embeddings 的批量调用。

按批请求（服务端限制单批 16~20 条），保证稠密向量与入参严格对齐。
入库的 embedder 节点与查询侧取向量都走这里。
严格遵守 Fail-Fast 原则，API 异常或凭据缺失坚决报错，绝不使用随机向量伪造数据。
"""

import math
import time
import logging
from typing import Dict, List, Tuple
import httpx
from rag_kb.core.config import settings, derive_provider_from_url
from rag_kb.core.network.egress import SSRFSecurityError
from rag_kb.core.network.http_pool import format_safe_upstream_meta, request_external
from rag_kb.core.resilience import retry_on_transient
from rag_kb.core.logging.audit import record_audit_log

logger = logging.getLogger(__name__)


@retry_on_transient(service_name="EmbeddingService")
async def _post_batch_with_retry(endpoint: str, headers: dict, payload: dict) -> httpx.Response:
    resp = await request_external("POST", endpoint, headers=headers, json=payload, timeout=30.0)
    resp.raise_for_status()
    return resp

class EmbeddingService:
    """稠密语义特征向量生成服务 (默认对接 SiliconFlow BAAI/bge-m3 1024 维 API)"""

    def __init__(self):
        self.base_url = settings.EMBEDDING_BASE_URL.rstrip("/")
        self.model_name = settings.EMBEDDING_MODEL
        self.dim = settings.EMBEDDING_DIM

    async def _resolve_credentials(self) -> Tuple[str, str]:
        """解析向量模型调用凭据 (Phase-6 §7.2: 强制通过 Java 鉴权中心换取 10min 短期租约，严禁回退本地 .env)"""
        try:
            from rag_kb.core.model_credentials import get_credential
            provider = derive_provider_from_url(self.base_url)
            cred = await get_credential(provider, scope="model:embedding")
            return cred.api_key, (cred.base_url or self.base_url).rstrip("/")
        except Exception as e:
            err_detail = type(e).__name__ if isinstance(e, httpx.HTTPError) else e
            raise RuntimeError(
                f"【向量模型凭据错误】未能从鉴权中心获取 Embedding 短期租约凭据: {err_detail} (Fail-Fast)"
            ) from None

    async def embed_texts(self, texts: List[str], batch_size: int = 16) -> List[List[float]]:
        """批量生成文本的 1024 维稠密特征向量"""
        if not texts:
            return []
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise ValueError(f"【向量计算错误】batch_size 必须为正整数，实际为: {batch_size!r}")

        t0 = time.perf_counter()

        try:
            api_key, base_url = await self._resolve_credentials()

            for idx, t in enumerate(texts):
                if not t or not t.strip():
                    raise ValueError(f"【向量计算错误】第 {idx} 条输入文本为空，严禁对空文本生成语义向量！")

            all_embeddings: List[List[float]] = []
            endpoint = f"{base_url}/embeddings"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json"
            }

            for i in range(0, len(texts), batch_size):
                batch = texts[i:i + batch_size]
                payload = {
                    "model": self.model_name,
                    "input": batch,
                    "encoding_format": "float"
                }

                try:
                    response = await _post_batch_with_retry(endpoint, headers, payload)
                except SSRFSecurityError:
                    raise
                except httpx.HTTPStatusError as e:
                    safe_meta = format_safe_upstream_meta(e.response)
                    err_msg = f"【向量模型错误】HTTP {e.response.status_code}{safe_meta}"
                    logger.error(err_msg)
                    raise RuntimeError(err_msg) from None
                except Exception as e:
                    logger.error(f"【向量 API 请求异常】批次 {i // batch_size + 1} 重试耗尽失败: {type(e).__name__}")
                    raise RuntimeError(f"Embedding API 连接失败 (已重试 3 次): {type(e).__name__}") from None

                try:
                    data = response.json()
                except ValueError:
                    raise RuntimeError(f"【向量格式错误】HTTP {response.status_code} 返回非有效 JSON 载荷") from None
                if not isinstance(data, dict) or "data" not in data or not isinstance(data["data"], list):
                    safe_meta = format_safe_upstream_meta(data)
                    raise RuntimeError(f"【向量格式错误】API 响应缺少有效的 'data' 字段{safe_meta}")

                raw_items = data["data"]
                if len(raw_items) != len(batch):
                    raise RuntimeError(
                        f"【向量数量异常】期望返回 {len(batch)} 条向量，实际返回 {len(raw_items)} 条"
                    )

                indexed_embeddings: Dict[int, List[float]] = {}
                for pos, item in enumerate(raw_items):
                    if not isinstance(item, dict):
                        raise RuntimeError(f"【向量格式错误】批次内第 {pos} 条结果不是对象")
                    raw_idx = item.get("index")
                    if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
                        raise RuntimeError(
                            f"【向量索引异常】批次内第 {pos} 条结果缺少合法整数 index (type={type(raw_idx).__name__})"
                        )
                    if raw_idx < 0 or raw_idx >= len(batch):
                        raise RuntimeError(
                            f"【向量索引越界】批次内第 {pos} 条结果 index={raw_idx} 超出有效范围 [0, {len(batch) - 1}]"
                        )
                    if raw_idx in indexed_embeddings:
                        raise RuntimeError(f"【向量索引重复】响应包含重复的 index={raw_idx}")

                    vec = item.get("embedding")
                    if not isinstance(vec, list):
                        raise RuntimeError(f"【向量格式错误】index={raw_idx} 缺少合法的 'embedding' 列表")
                    if len(vec) != self.dim:
                        raise RuntimeError(
                            f"【向量维度异常】index={raw_idx} 期望 {self.dim} 维向量，实际返回 {len(vec)} 维！"
                        )

                    norm_vec: List[float] = []
                    for dim_i, val in enumerate(vec):
                        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                            raise RuntimeError(
                                f"【向量数值异常】index={raw_idx} 第 {dim_i} 维包含非法数值 (type={type(val).__name__})"
                            )
                        norm_vec.append(float(val))
                    indexed_embeddings[raw_idx] = norm_vec

                batch_embeddings = [indexed_embeddings[k] for k in range(len(batch))]
                all_embeddings.extend(batch_embeddings)

            total_ms = int((time.perf_counter() - t0) * 1000)
            await record_audit_log(
                action="EMBEDDING_INFERENCE",
                resource_id="embedding-dense-bge",
                duration_ms=total_ms,
                status="SUCCESS",
                details={"model": self.model_name, "batch_count": len(texts)}
            )
            return all_embeddings

        except Exception as e:
            total_ms = int((time.perf_counter() - t0) * 1000)
            await record_audit_log(
                action="EMBEDDING_INFERENCE",
                resource_id="embedding-dense-bge",
                duration_ms=total_ms,
                status="FAILED",
                error_msg=str(e),
                details={"model": self.model_name, "batch_count": len(texts)}
            )
            raise

    async def embed_query(self, text: str) -> List[float]:
        """为单条查询生成 1024 维语义向量"""
        results = await self.embed_texts([text], batch_size=1)
        return results[0]

    async def embed_title(self, file_name: str, h1: str = "", h2: str = "") -> List[float]:
        """组装文档标题特征并计算 1024 维防重标题向量"""
        parts = [file_name.strip()]
        if h1 and h1.strip():
            parts.append(h1.strip())
        if h2 and h2.strip():
            parts.append(h2.strip())
        title_feature = " ".join(parts)
        return await self.embed_query(title_feature)

    async def close(self) -> None:
        return None

embedding_service = EmbeddingService()
