"""src/rag_kb/core/llm/client.py —— 企业级单一异步弹性多模型 LLM 网关门面。

支持 core.network.http_pool 共享连接池与逐跳 SSRF 校验、Fail-Fast、动态热切换与熔断告警、
chat() 与 stream_chat()（真实 usage 提取 + 离线 Token 预算守卫）及 Responses / Chat Completions 双协议。
"""

import asyncio
import logging
import re
import time
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
import httpx

from rag_kb.core.config import (
    ModelNodeConfig,
    ResilientLLMConfig,
    derive_provider_from_url,
    load_resilient_llm_config,
    settings,
)
from rag_kb.core.llm.stream_parser import LLMStreamTruncatedError, estimate_tokens, parse_sse_stream
from rag_kb.core.logging.audit import record_audit_log
from rag_kb.core.logging.context import get_request_id
from rag_kb.core.network.http_pool import format_safe_upstream_meta, request_external, stream_external
from rag_kb.core.resilience.alert import trigger_webhook_alert
from rag_kb.core.resilience.circuit_breaker import ModelHealthTracker
from rag_kb.core.resilience.classifier import ErrorClassification, classify_exception

logger = logging.getLogger("rag_kb.llm_gateway")


class ResilientLLMGateway:
    """具备动态多模型热切换、全链路指标观测与容灾熔断的企业级纯异步 LLM 网关门面"""

    def __init__(self, config: Optional[ResilientLLMConfig] = None):
        self.config = config or load_resilient_llm_config(settings)
        self.health_tracker = ModelHealthTracker(
            window_size=self.config.sliding_window_size,
            window_seconds=self.config.sliding_window_seconds,
            cooldown_seconds=self.config.circuit_breaker_cooldown_seconds,
            error_threshold_percent=self.config.error_threshold_percentage,
            min_calls=self.config.circuit_breaker_min_calls,
            consecutive_failures_threshold=self.config.circuit_breaker_consecutive_failures,
        )

    def _build_protocol_request(
        self, messages: List[Dict[str, Any]], final_model: str, final_base_url: str,
        final_api_key: str, temperature: float = 0.2, max_tokens: Optional[int] = None,
        stream: bool = False, backend: Optional[str] = None, **kwargs,
    ) -> Tuple[str, Dict[str, str], Dict[str, Any], str]:
        """纯协议载荷组装（无同步网络 I/O 副作用，出网 SSRF 校验统一由 http_pool 异步逐跳执行）"""
        reasoning_effort = kwargs.pop("reasoning_effort", None)
        raw_backend = (backend or settings.active_llm_api_backend).strip().lower()
        effective_backend = "responses" if raw_backend in ("responses", "response") else "chat_completions"
        headers = {"Authorization": f"Bearer {final_api_key}", "Content-Type": "application/json"}

        if effective_backend != "responses":
            endpoint = f"{final_base_url}/chat/completions"
            payload: Dict[str, Any] = {
                "model": final_model, "messages": messages,
                "temperature": temperature, "stream": stream, **kwargs,
            }
            if max_tokens is not None:
                payload["max_tokens"] = max_tokens
            return endpoint, headers, payload, effective_backend

        endpoint = f"{final_base_url}/responses"
        sys_msg = next((m.get("content") for m in messages if m.get("role") == "system"), None)
        non_sys_msgs = [m for m in messages if m.get("role") != "system"]

        def _extract_text_parts(val: Any) -> str:
            if isinstance(val, str):
                return val
            if isinstance(val, list):
                tp = [p.get("text", "") for p in val if isinstance(p, dict) and p.get("type") in ("text", "input_text")]
                return "\n".join(tp) if tp else ""
            return str(val)

        sys_instruction = _extract_text_parts(sys_msg) if sys_msg is not None else None
        has_multimodal = any(
            isinstance(m.get("content"), list)
            and any(isinstance(p, dict) and p.get("type") in ("image_url", "input_image") for p in m["content"])
            for m in non_sys_msgs
        )

        if not has_multimodal and len(non_sys_msgs) == 1:
            input_data: Any = _extract_text_parts(non_sys_msgs[0].get("content"))
        elif non_sys_msgs:
            sanitized_msgs = []
            for m in non_sys_msgs:
                c, role = m.get("content"), m.get("role", "user")
                if not isinstance(c, list):
                    sanitized_msgs.append({"role": role, "content": c if isinstance(c, str) else str(c)})
                    continue
                converted_parts = []
                for p in c:
                    if not isinstance(p, dict):
                        converted_parts.append({"type": "input_text", "text": str(p)})
                        continue
                    p_type = p.get("type", "")
                    if p_type in ("text", "input_text"):
                        converted_parts.append({"type": "input_text", "text": p.get("text", "")})
                    elif p_type in ("image_url", "input_image"):
                        raw_img = p.get("image_url")
                        url_str = raw_img.get("url", "") if isinstance(raw_img, dict) else str(raw_img or "")
                        img_part: Dict[str, Any] = {"type": "input_image", "image_url": url_str}
                        if "detail" in p:
                            img_part["detail"] = p["detail"]
                        converted_parts.append(img_part)
                    else:
                        converted_parts.append(p)
                sanitized_msgs.append({"role": role, "content": converted_parts})
            input_data = sanitized_msgs
        else:
            input_data = messages

        payload = {"model": final_model, "input": input_data, "stream": stream, **kwargs}
        if sys_instruction:
            payload["instructions"] = sys_instruction
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_output_tokens"] = max_tokens
        if reasoning_effort and str(reasoning_effort).strip() and "reasoning" not in payload:
            payload["reasoning"] = {"effort": str(reasoning_effort).strip().lower()}
        return endpoint, headers, payload, effective_backend

    async def _prepare_request_async(
        self, messages: List[Dict[str, Any]], model: Optional[str] = None,
        base_url: Optional[str] = None, api_key: Optional[str] = None,
        temperature: float = 0.2, max_tokens: Optional[int] = None,
        stream: bool = False, backend: Optional[str] = None,
        provider: Optional[str] = None, scope: str = "model:llm", **kwargs,
    ) -> Tuple[str, Dict[str, str], Dict[str, Any], str]:
        """异步请求组装（全程异步向鉴权中心换取短期租约，绝不阻塞事件循环）"""
        final_api_key = (api_key or "").strip()
        final_base_url = (base_url if base_url is not None else settings.active_base_url).rstrip("/")
        final_model = model if model is not None else settings.active_model_name

        if not final_api_key:
            try:
                from rag_kb.core.model_credentials import get_credential

                eff_provider = derive_provider_from_url(final_base_url, explicit_provider=provider)
                cred = await get_credential(eff_provider, scope=scope)
                final_api_key = cred.api_key
                if (not base_url or not base_url.strip()) and cred.base_url:
                    final_base_url = cred.base_url.rstrip("/")
            except Exception as e:
                raise RuntimeError(
                    f"【LLM 网关致命错误】从 Java 鉴权中心换取模型租约失败: {self._safe_exc_detail(e)}！(Fail-Fast)"
                ) from None

        return self._build_protocol_request(
            messages=messages, final_model=final_model, final_base_url=final_base_url,
            final_api_key=final_api_key, temperature=temperature, max_tokens=max_tokens,
            stream=stream, backend=backend, **kwargs,
        )

    @staticmethod
    def _safe_exc_detail(exc: Exception, limit: int = 500) -> str:
        """避免 httpx 异常原始字符串泄露请求 URL/查询参数。"""
        if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
            return f"HTTP {exc.response.status_code}{format_safe_upstream_meta(exc.response)}"[:limit]
        if isinstance(exc, httpx.HTTPError):
            return type(exc).__name__
        return str(exc)[:limit]

    @staticmethod
    def _strip_thinking_tags(text: str) -> str:
        """剥离非流式回答中可能内嵌的 <think>...</think> 推理草稿块，仅保留正式结论"""
        if not text:
            return ""
        cleaned = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE)
        if "</think>" in cleaned.lower():
            cleaned = re.split(r"</think>", cleaned, flags=re.IGNORECASE)[-1]
        return cleaned.strip()

    @classmethod
    def _extract_message_parts_text(cls, content_parts: Any) -> str:
        """从 message.content 中仅提取正式输出文本分片，过滤 reasoning_text / thought 等思考分片"""
        if isinstance(content_parts, str):
            return cls._strip_thinking_tags(content_parts)
        if not isinstance(content_parts, list):
            return ""
        text_list: List[str] = []
        for part in content_parts:
            if isinstance(part, str):
                text_list.append(part)
            elif isinstance(part, dict):
                if (part.get("type") or "").lower() in ("reasoning", "reasoning_text", "thought", "thinking", "summary_text"):
                    continue
                if isinstance(part.get("text"), str):
                    text_list.append(part["text"])
        return cls._strip_thinking_tags("".join(text_list))

    @classmethod
    def _extract_content(cls, data: Dict[str, Any], backend: str) -> str:
        """从非流式响应中自适应提取纯净正式回答文本（优先 final_answer，彻底过滤推理思考内容）"""
        if backend == "responses":
            msg_items = [item for item in data.get("output", []) if isinstance(item, dict) and item.get("type") == "message"]
            for item in reversed(msg_items):
                if item.get("phase") == "final_answer":
                    extracted = cls._extract_message_parts_text(item.get("content", []))
                    if extracted:
                        return extracted
            for item in reversed(msg_items):
                if item.get("phase") != "commentary":
                    extracted = cls._extract_message_parts_text(item.get("content", []))
                    if extracted:
                        return extracted
            if isinstance(data.get("output_text"), str):
                cleaned_out = cls._strip_thinking_tags(data["output_text"])
                if cleaned_out:
                    return cleaned_out
            raise RuntimeError(f"【LLM 异常响应】Responses 协议返回未包含有效的 message/output 节点{format_safe_upstream_meta(data)}")

        choices = data.get("choices")
        if not choices:
            raise RuntimeError(f"【LLM 异常响应】Chat Completions 协议返回未包含 choices 节点{format_safe_upstream_meta(data)}")
        raw_content = (choices[0].get("message", {}) or {}).get("content", "")
        return cls._extract_message_parts_text(raw_content) if isinstance(raw_content, list) else cls._strip_thinking_tags(raw_content or "")

    @staticmethod
    def _detect_requires_vision(messages: Optional[List[Dict[str, Any]]]) -> bool:
        """检查上下文输入中是否包含多模态图片"""
        return any(
            isinstance(m.get("content"), list)
            and any(isinstance(p, dict) and p.get("type") in ("image_url", "input_image") for p in m["content"])
            for m in (messages or [])
        )

    def _get_candidate_nodes(
        self, messages: Optional[List[Dict[str, Any]]] = None, model: Optional[str] = None,
        base_url: Optional[str] = None, api_key: Optional[str] = None,
        backend: Optional[str] = None, require_vision: Optional[bool] = None,
    ) -> List[ModelNodeConfig]:
        """按模态能力、is_active 状态与 weight 权重降序编排候选执行链"""
        if require_vision is None:
            require_vision = self._detect_requires_vision(messages)
        fallbacks = sorted(
            [f for f in self.config.fallbacks if f.is_active and (not require_vision or f.supports_vision)],
            key=lambda x: x.weight, reverse=True,
        )
        if model or base_url or api_key:
            eff_url = base_url or self.config.primary.base_url
            try:
                eff_provider = derive_provider_from_url(eff_url)
            except Exception:
                eff_provider = self.config.primary.provider or "managed"
            caller_node = ModelNodeConfig(
                name="caller-override", model=model or self.config.primary.model,
                base_url=eff_url, api_key=api_key or "", provider=eff_provider,
                backend=backend or self.config.primary.backend,
                weight=999, is_active=True, supports_vision=True,
            )
            return [caller_node] + [f for f in fallbacks if f.name != caller_node.name]

        candidates: List[ModelNodeConfig] = []
        if self.config.primary.is_active and (not require_vision or self.config.primary.supports_vision):
            candidates.append(self.config.primary)
        candidates.extend(f for f in fallbacks if f.name != self.config.primary.name)
        return candidates

    async def _record_failure_and_alert(
        self,
        req_id: str,
        node: ModelNodeConfig,
        total_ms: int,
        exc: Exception,
        classification: ErrorClassification,
        *,
        safe_err: str,
        extra_details: Optional[Dict[str, Any]] = None,
    ) -> None:
        """统一释放许可、驱动熔断状态机、写入失败审计并按冷却策略发送告警。"""
        err_category = classification.category
        self.health_tracker.release_execution_permit(node.name)
        self.health_tracker.record_failure(
            node.name, total_ms, err_category, immediate_trip=classification.immediate_trip,
        )
        logger.error(f"[{req_id}][LLM_FAILOVER] 节点 [{node.name}] 发生故障 ({err_category}): {safe_err} | 耗时: {total_ms}ms")
        details: Dict[str, Any] = {
            "error_category": err_category,
            "model": node.model,
            "truncated": isinstance(exc, LLMStreamTruncatedError),
            "finish_reason": getattr(exc, "finish_reason", None),
        }
        if extra_details:
            details.update(extra_details)
        await record_audit_log(
            action="LLM_INFERENCE", resource_id=node.name, duration_ms=total_ms,
            status="FAILED", error_msg=safe_err, details=details,
        )
        if self.health_tracker.should_alert(node.name):
            err_rate, avg_lat, p95_lat = self.health_tracker.get_sla_stats(node.name)
            sent = await trigger_webhook_alert(
                node_name=node.name, err_category=err_category, detail=safe_err,
                error_rate=err_rate, avg_latency=avg_lat, p95_latency=p95_lat,
                webhook_url=self.config.alert_webhook_url,
            )
            if sent:
                self.health_tracker.mark_alert_sent(node.name)

    async def _handle_node_failure_async(
        self, req_id: str, node: ModelNodeConfig, idx: int, candidate_nodes: List[ModelNodeConfig],
        total_ms: int, exc: Exception, classification: ErrorClassification,
    ) -> None:
        """统一处理异步链路节点失败：记录熔断与告警，判断是否 Fail-Fast 或记录热切换。"""
        err_category = classification.category
        safe_err = self._safe_exc_detail(exc, 500)
        await self._record_failure_and_alert(
            req_id, node, total_ms, exc, classification, safe_err=safe_err,
        )

        if err_category == "ERR_MODALITY_UNSUPPORTED":
            node.supports_vision = False
            logger.warning(f"[{req_id}][LLM_FAILOVER] 节点 [{node.name}] 不支持多模态视觉输入，标记 supports_vision=False 并切换下一候选节点。")
        elif not classification.failover:
            raise exc

        if idx < len(candidate_nodes) - 1:
            next_node = candidate_nodes[idx + 1]
            logger.warning(f"[{req_id}][LLM_FAILOVER] 毫秒级热切换: [{node.name}] -> [{next_node.name}] (原因: {err_category})")
            await record_audit_log(
                action="LLM_FAILOVER", resource_id=f"{node.name}->{next_node.name}",
                status="SWITCHED",
                details={"from_node": node.name, "to_node": next_node.name, "reason": err_category},
            )

    def _raise_all_failed(self, node_errors: List[str], last_error: Optional[Exception]) -> None:
        detail = "\n".join(f"  - {err}" for err in node_errors) if node_errors else f"  - {self._safe_exc_detail(last_error) if last_error else 'unknown'}"
        raise RuntimeError(f"【LLM 网关灾难性故障】所有候选模型均无法处理此请求（全链路失败）！各节点报错详情汇总:\n{detail}")

    async def stream_chat(
        self, messages: List[Dict[str, Any]], model: Optional[str] = None,
        base_url: Optional[str] = None, api_key: Optional[str] = None,
        temperature: float = 0.2, max_tokens_budget: int = 4096,
        backend: Optional[str] = None, **kwargs,
    ) -> AsyncGenerator[Tuple[str, str], None]:
        require_vision = self._detect_requires_vision(messages)
        candidate_nodes = self._get_candidate_nodes(messages, model, base_url, api_key, backend, require_vision=require_vision)
        if not candidate_nodes:
            raise RuntimeError("【LLM 网关灾难性故障】未匹配到任何满足模态与活跃条件的模型候选节点！")

        req_id = get_request_id()
        scope = "model:vlm" if require_vision else "model:llm"
        last_error: Optional[Exception] = None
        node_errors: List[str] = []

        for idx, node in enumerate(candidate_nodes):
            if not self.health_tracker.acquire_execution_permit(node.name):
                logger.warning(f"[{req_id}][LLMGateway] 节点 [{node.name}] 处于熔断冷却或半开探测受阻，自动跳过。")
                continue

            permit_active = True
            try:
                node_retried = False
                while True:
                    t0 = time.perf_counter()
                    first_token_time: Optional[float] = None
                    token_yielded = False
                    try:
                        logger.info(f"[{req_id}][LLMGateway] 尝试由节点 [{node.name} ({node.model})] 执行流式推理...")
                        endpoint, headers, payload, eff_backend = await self._prepare_request_async(
                            messages=messages, model=node.model, base_url=node.base_url, api_key=node.api_key,
                            temperature=temperature, max_tokens=max_tokens_budget, stream=True,
                            backend=node.backend, provider=node.provider, scope=scope, **kwargs,
                        )
                        ttft_timeout = getattr(self.config, "ttft_timeout_seconds", 12.0)
                        estimated_output_tokens = 0
                        usage_out: Dict[str, Any] = {}
                        stream_meta: Dict[str, Any] = {}

                        async with stream_external("POST", endpoint, headers=headers, json=payload) as resp:
                            if resp.status_code != 200:
                                await resp.aread()
                                safe_meta = format_safe_upstream_meta(resp)
                                logger.error(f"[{req_id}][LLMGateway] 流式调用 HTTP {resp.status_code} ({eff_backend}, node={node.name}){safe_meta}")
                                raise httpx.HTTPStatusError(f"HTTP {resp.status_code} ({eff_backend}){safe_meta}", request=resp.request, response=resp)

                            stream_iter = parse_sse_stream(
                                resp, usage_out=usage_out, protocol=eff_backend, stream_meta_out=stream_meta,
                            ).__aiter__()
                            while True:
                                if first_token_time is None:
                                    try:
                                        event = await asyncio.wait_for(stream_iter.__anext__(), timeout=ttft_timeout)
                                    except asyncio.TimeoutError:
                                        raise httpx.ReadTimeout(f"首字响应超时 (TTFT > {ttft_timeout}s)，判定上游节点假死")
                                    except StopAsyncIteration:
                                        break
                                    first_token_time = time.perf_counter()
                                else:
                                    try:
                                        event = await stream_iter.__anext__()
                                    except StopAsyncIteration:
                                        break

                                event_type, token = event
                                estimated_output_tokens += estimate_tokens(token)
                                if estimated_output_tokens > max_tokens_budget:
                                    logger.warning(
                                        f"[{req_id}][LLMGateway] 达到单次请求估算 Token 预算上限 "
                                        f"({estimated_output_tokens}/{max_tokens_budget})，主动阻断流式响应并标记截断异常！"
                                    )
                                    raise LLMStreamTruncatedError(
                                        f"达到单次请求输出 Token 预算上限 ({estimated_output_tokens}/{max_tokens_budget})，响应已被截断",
                                        finish_reason="max_tokens_budget",
                                    )
                                token_yielded = True
                                yield (event_type, token)

                        total_ms = int((time.perf_counter() - t0) * 1000)
                        ttft_ms = int((first_token_time - t0) * 1000) if first_token_time else total_ms
                        self.health_tracker.record_success(node.name, total_ms, ttft_ms)
                        permit_active = False
                        logger.info(f"[{req_id}][LLM_INFERENCE] 节点 [{node.name}] 流式完成 | TTFT: {ttft_ms}ms | 总耗时: {total_ms}ms")
                        await record_audit_log(
                            action="LLM_INFERENCE", resource_id=node.name, duration_ms=total_ms, status="SUCCESS",
                            details={
                                "model": node.model, "ttft_ms": ttft_ms, "backend": eff_backend,
                                "failover": idx > 0, "estimated_output_tokens": estimated_output_tokens,
                                "usage": dict(usage_out) if usage_out else None,
                                "usage_source": "upstream" if usage_out else "estimated",
                                "finish_reason": stream_meta.get("finish_reason"),
                            },
                        )
                        return
                    except Exception as exc:
                        last_error = exc
                        total_ms = int((time.perf_counter() - t0) * 1000)
                        is_truncated = isinstance(exc, LLMStreamTruncatedError)
                        classification = classify_exception(exc)
                        err_category = classification.category
                        safe_err = self._safe_exc_detail(exc, 500)
                        node_errors.append(f"[{node.name} (model={node.model})]: ({err_category}) {safe_err}")
                        if token_yielded:
                            ttft_ms = int((first_token_time - t0) * 1000) if first_token_time else None
                            permit_active = False
                            await self._record_failure_and_alert(
                                req_id, node, total_ms, exc, classification, safe_err=safe_err,
                                extra_details={
                                    "ttft_ms": ttft_ms, "backend": eff_backend, "failover": idx > 0,
                                    "estimated_output_tokens": estimated_output_tokens,
                                    "usage": dict(usage_out) if usage_out else None,
                                    "usage_source": "upstream" if usage_out else "estimated",
                                    "mid_stream": True,
                                },
                            )
                            if is_truncated:
                                raise LLMStreamTruncatedError(
                                    f"流式输出因 Token 上限被截断: {safe_err}",
                                    finish_reason=getattr(exc, "finish_reason", "length"),
                                ) from None
                            raise RuntimeError(f"流式输出中途传输中断: {safe_err}") from None
                        if not node_retried and classification.retryable_same_node:
                            node_retried = True
                            logger.warning(f"[{req_id}][LLMGateway] 节点 [{node.name}] 遇到瞬态故障 ({self._safe_exc_detail(exc, 300)})，执行 250ms 极速重试...")
                            await asyncio.sleep(0.25)
                            continue
                        permit_active = False
                        await self._handle_node_failure_async(req_id, node, idx, candidate_nodes, total_ms, exc, classification)
                        break
            finally:
                if permit_active:
                    self.health_tracker.release_execution_permit(node.name)

        self._raise_all_failed(node_errors, last_error)

    async def chat(
        self, messages: List[Dict[str, Any]], model: Optional[str] = None,
        base_url: Optional[str] = None, api_key: Optional[str] = None,
        temperature: float = 0.2, max_tokens: Optional[int] = None,
        backend: Optional[str] = None, **kwargs,
    ) -> str:
        require_vision = self._detect_requires_vision(messages)
        candidate_nodes = self._get_candidate_nodes(messages, model, base_url, api_key, backend, require_vision=require_vision)
        if not candidate_nodes:
            raise RuntimeError("【LLM 网关灾难性故障】未匹配到任何满足模态与活跃条件的模型候选节点！")

        req_id = get_request_id()
        scope = "model:vlm" if require_vision else "model:llm"
        last_error: Optional[Exception] = None
        node_errors: List[str] = []

        for idx, node in enumerate(candidate_nodes):
            if not self.health_tracker.acquire_execution_permit(node.name):
                logger.warning(f"[{req_id}][LLMGateway] 节点 [{node.name}] 处于熔断隔离中，自动跳过。")
                continue

            permit_active = True
            try:
                node_retried = False
                while True:
                    t0 = time.perf_counter()
                    try:
                        endpoint, headers, payload, eff_backend = await self._prepare_request_async(
                            messages=messages, model=node.model, base_url=node.base_url, api_key=node.api_key,
                            temperature=temperature, max_tokens=max_tokens, stream=False,
                            backend=node.backend, provider=node.provider, scope=scope, **kwargs,
                        )
                        non_stream_timeout = getattr(self.config, "non_stream_timeout_seconds", 25.0)
                        resp = await request_external("POST", endpoint, headers=headers, json=payload, timeout=non_stream_timeout)
                        if resp.status_code != 200:
                            safe_meta = format_safe_upstream_meta(resp)
                            logger.error(f"[{req_id}][LLMGateway] HTTP {resp.status_code} 调用失败 ({eff_backend}, node={node.name}){safe_meta}")
                            raise httpx.HTTPStatusError(f"HTTP {resp.status_code} ({eff_backend}){safe_meta}", request=resp.request, response=resp)
                        try:
                            resp_data = resp.json()
                        except ValueError as e:
                            raise RuntimeError(f"【LLM 异常响应】HTTP {resp.status_code} ({eff_backend}) 返回非有效 JSON 载荷") from e
                        if not isinstance(resp_data, dict):
                            raise RuntimeError(f"【LLM 异常响应】HTTP {resp.status_code} ({eff_backend}) 返回非对象 JSON 载荷")
                        content = self._extract_content(resp_data, eff_backend)
                        total_ms = int((time.perf_counter() - t0) * 1000)
                        self.health_tracker.record_success(node.name, total_ms)
                        permit_active = False
                        logger.info(f"[{req_id}][LLM_INFERENCE] 节点 [{node.name}] 调用成功 | 耗时: {total_ms}ms")
                        await record_audit_log(
                            action="LLM_INFERENCE", resource_id=node.name, duration_ms=total_ms, status="SUCCESS",
                            details={"model": node.model, "backend": eff_backend, "failover": idx > 0},
                        )
                        return content
                    except Exception as exc:
                        last_error = exc
                        total_ms = int((time.perf_counter() - t0) * 1000)
                        classification = classify_exception(exc)
                        err_category = classification.category
                        safe_err = self._safe_exc_detail(exc, 500)
                        node_errors.append(f"[{node.name} (model={node.model})]: ({err_category}) {safe_err}")
                        if not node_retried and classification.retryable_same_node:
                            node_retried = True
                            logger.warning(f"[{req_id}][LLMGateway] 节点 [{node.name}] 瞬态异常 ({self._safe_exc_detail(exc, 300)})，执行 250ms 重试...")
                            await asyncio.sleep(0.25)
                            continue
                        permit_active = False
                        await self._handle_node_failure_async(req_id, node, idx, candidate_nodes, total_ms, exc, classification)
                        break
            finally:
                if permit_active:
                    self.health_tracker.release_execution_permit(node.name)

        self._raise_all_failed(node_errors, last_error)


# 保持导入别名兼容
LLMGateway = ResilientLLMGateway

# 全局单例导出
llm_gateway = ResilientLLMGateway()
