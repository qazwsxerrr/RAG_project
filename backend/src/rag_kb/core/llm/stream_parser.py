"""src/rag_kb/core/llm/stream_parser.py —— 双协议自适应 SSE 流式打字机解析、思考流解耦与离线 Token 估算引擎。

功能：
1. 提供轻量离线安全 Token 估算器 estimate_tokens()；
2. 原生支持 Responses 协议 (POST /v1/responses) 的事件驱动 SSE 流与流尾 usage 提取；
3. 兼容传统 Chat Completions 协议 (POST /v1/chat/completions) 的 chunk 流、<think> 状态机切分与流尾 usage 提取；
4. 向上层分发统一规范的 (event_type, token) 二元组：'reasoning' | 'message'。
"""

import json
import re
from typing import Any, AsyncGenerator, Dict, Optional, Tuple
import httpx

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def estimate_tokens(text: str) -> int:
    """轻量离线安全 Token 估算器（无需联网下载分词表）"""
    if not text:
        return 0
    chinese_count = len(_CJK_RE.findall(text))
    other_count = len(text) - chinese_count
    return max(1, int(chinese_count * 0.8 + other_count * 0.28))


_ALLOWED_USAGE_FIELDS = frozenset({
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cached_tokens",
})


def _capture_usage(usage_out: Optional[Dict[str, Any]], usage: Any) -> None:
    """仅保留白名单内的非负整数用量计数，严禁将错误帧中的任意调试/敏感字段带入审计日志。"""
    if usage_out is None or not isinstance(usage, dict):
        return
    filtered = {
        k: v for k, v in usage.items()
        if k in _ALLOWED_USAGE_FIELDS and isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }
    if filtered:
        usage_out.clear()
        usage_out.update(filtered)


class LLMStreamError(RuntimeError):
    """LLM 流式响应异常、协议错误或意外断流"""

    def __init__(self, message: str, *, error_category: str = "ERR_UPSTREAM_OUTAGE", finish_reason: Optional[str] = None):
        super().__init__(message)
        self.error_category = error_category
        self.finish_reason = finish_reason


class LLMStreamTruncatedError(LLMStreamError):
    """LLM 流式响应因达到 Token 上限被截断"""

    def __init__(self, message: str, *, finish_reason: str = "length"):
        super().__init__(message, error_category="ERR_OUTPUT_TRUNCATED", finish_reason=finish_reason)


_KNOWN_ERROR_TYPES = frozenset({
    "invalid_request_error",
    "authentication_error",
    "permission_error",
    "not_found_error",
    "rate_limit_error",
    "insufficient_quota",
    "billing_error",
    "api_error",
    "server_error",
    "overloaded_error",
    "timeout_error",
    "content_policy_violation",
    "content_filter",
    "safety_error",
    "safety_filter",
    "safety_violation",
    "upstream_error",
})
_KNOWN_ERROR_CODES = frozenset({
    "400", "401", "403", "404", "408", "409", "413", "422", "429",
    "500", "502", "503", "504", "529",
    "invalid_api_key",
    "api_key_disabled",
    "authentication_error",
    "permission_denied",
    "unauthorized",
    "forbidden",
    "insufficient_quota",
    "quota_exceeded",
    "rate_limit_exceeded",
    "billing_hard_limit_reached",
    "invalid_request_error",
    "context_length_exceeded",
    "model_not_found",
    "content_filter",
    "content_policy_violation",
    "data_inspection_failed",
    "prompt_injection",
    "safety_error",
    "safety_filter",
    "safety_violation",
    "server_error",
    "internal_error",
    "overloaded",
    "timeout",
})
_KNOWN_INCOMPLETE_REASONS = frozenset({
    "max_output_tokens",
    "length",
    "content_filter",
    "incomplete",
    "paused",
    "cancelled",
})
_KNOWN_RESPONSE_STATUSES = frozenset({
    "completed",
    "incomplete",
    "failed",
    "cancelled",
    "in_progress",
    "queued",
})
_KNOWN_FINISH_REASONS = frozenset({
    "stop",
    "eos",
    "length",
    "content_filter",
    "tool_calls",
    "function_call",
    "error",
    "cancelled",
    "incomplete",
})


def _allow_enum(value: Any, allowed: frozenset[str], fallback: str) -> str:
    if value is None or isinstance(value, bool):
        return fallback
    token = str(value).strip().lower()
    return token if token in allowed else fallback


def _classify_and_format_upstream_error(err_obj: Any) -> Tuple[str, str]:
    """脱敏前委托分类器做精确归因，对外仅返回白名单枚举 type/code，严禁放行上游原文或类密钥字符串。"""
    from rag_kb.core.resilience.classifier import classify_upstream_error_payload

    err_code = None
    err_type = None
    raw_msg = ""
    if isinstance(err_obj, dict):
        err_code = err_obj.get("code")
        err_type = err_obj.get("type")
        raw_msg = str(err_obj.get("message") or "")
    elif err_obj is not None:
        raw_msg = str(err_obj)

    category = classify_upstream_error_payload(err_code, err_type, raw_msg)
    parts = []
    safe_type = _allow_enum(err_type, _KNOWN_ERROR_TYPES, "")
    if safe_type:
        parts.append(f"type={safe_type}")
    safe_code = _allow_enum(err_code, _KNOWN_ERROR_CODES, "")
    if safe_code:
        parts.append(f"code={safe_code}")
    return category, (", ".join(parts) if parts else "upstream_error")


def _raise_for_incomplete_response(resp_obj: Dict[str, Any], event_label: str) -> None:
    details = resp_obj.get("incomplete_details") if isinstance(resp_obj.get("incomplete_details"), dict) else {}
    raw_reason = str(details.get("reason") or "incomplete").strip().lower()
    if raw_reason in ("max_output_tokens", "length"):
        raise LLMStreamTruncatedError(
            f"模型流式输出因达到最大 Token 限制被截断 ({raw_reason})",
            finish_reason=raw_reason,
        )
    if raw_reason == "content_filter":
        raise LLMStreamError(
            "模型流式输出触发内容安全过滤中止 (content_filter)",
            error_category="ERR_SECURITY",
            finish_reason="content_filter",
        )
    safe_reason = _allow_enum(raw_reason, _KNOWN_INCOMPLETE_REASONS, "incomplete")
    raise LLMStreamError(
        f"模型流式响应未完整结束 ({event_label}: {safe_reason})",
        finish_reason=safe_reason,
    )


async def parse_sse_stream(
    response: httpx.Response,
    usage_out: Optional[Dict[str, Any]] = None,
    *,
    protocol: Optional[str] = None,
    stream_meta_out: Optional[Dict[str, Any]] = None,
) -> AsyncGenerator[Tuple[str, str], None]:
    """
    全自动双协议自适应 SSE 流式解析器。

    :param response: httpx.Response 流式响应对象
    :param usage_out: 可选字典，用于就地回填流尾上游返回的真实 usage 统计
    :param protocol: 可选协议提示 ('responses' | 'chat_completions')
    :param stream_meta_out: 可选字典，用于回填流结束元数据
    :return: 异步生成器，依次产生 (event_type, token)
             event_type: 'reasoning'（深度思考/推理） | 'message'（最终回答正文）
    """
    in_think = False
    seen_think = False
    buffer = ""
    current_event: Optional[str] = None
    detected_protocol: Optional[str] = protocol
    saw_done = False
    saw_response_completed = False
    stream_closed = False
    finish_reason: Optional[str] = None
    saw_any_output = False

    async for line in response.aiter_lines():
        stripped = line.strip()
        if not stripped:
            current_event = None
            continue
        if stripped.startswith(":"):
            continue
        if stripped.startswith("event:"):
            current_event = stripped[6:].strip().lower()
            continue
        if not stripped.startswith("data:"):
            continue

        raw = stripped[5:].strip()
        if not raw:
            continue
        if current_event == "error":
            if raw == "[DONE]":
                raise LLMStreamError("上游流式响应返回错误事件 (upstream_error)", error_category="ERR_UPSTREAM_OUTAGE")
            try:
                err_chunk = json.loads(raw)
            except json.JSONDecodeError:
                err_cat, err_label = _classify_and_format_upstream_error(raw)
                raise LLMStreamError(f"上游流式响应返回错误事件 ({err_label})", error_category=err_cat) from None
            if isinstance(err_chunk, dict):
                _capture_usage(usage_out, err_chunk.get("usage"))
                err_src = err_chunk.get("error") if err_chunk.get("error") not in (None, False, "", {}) else err_chunk
            else:
                err_src = err_chunk
            err_cat, err_label = _classify_and_format_upstream_error(err_src)
            raise LLMStreamError(f"上游流式响应返回错误事件 ({err_label})", error_category=err_cat)

        if raw == "[DONE]":
            saw_done = True
            break

        try:
            chunk = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMStreamError("上游流式 SSE 载荷 JSON 解析失败（可能发生报文损坏或半包断流）") from exc

        if not isinstance(chunk, dict):
            raise LLMStreamError("上游流式 SSE 载荷非 JSON 对象")

        if chunk.get("type") == "error" or (chunk.get("error") not in (None, False, "", {})):
            _capture_usage(usage_out, chunk.get("usage"))
            err_cat, err_label = _classify_and_format_upstream_error(chunk.get("error") if chunk.get("error") not in (None, False, "", {}) else chunk)
            raise LLMStreamError(f"上游流式响应返回错误事件 ({err_label})", error_category=err_cat)

        # ==============================================================================
        # 分支 1：新一代 Responses 协议 (原生事件驱动，零标签污染)
        # ==============================================================================
        chunk_type = chunk.get("type", "")
        if chunk_type and isinstance(chunk_type, str) and chunk_type.startswith("response."):
            detected_protocol = "responses"
            resp_obj = chunk.get("response")
            if isinstance(resp_obj, dict) and isinstance(resp_obj.get("usage"), dict):
                _capture_usage(usage_out, resp_obj["usage"])
            elif isinstance(chunk.get("usage"), dict):
                _capture_usage(usage_out, chunk["usage"])

            if chunk_type == "response.failed":
                err_src = resp_obj.get("error") if isinstance(resp_obj, dict) and resp_obj.get("error") else chunk
                err_cat, err_label = _classify_and_format_upstream_error(err_src)
                raise LLMStreamError(f"上游 Responses 流执行失败 ({err_label})", error_category=err_cat)
            if chunk_type == "response.cancelled":
                raise LLMStreamError("上游 Responses 流被取消 (response.cancelled)", finish_reason="cancelled")
            if chunk_type == "response.incomplete":
                _raise_for_incomplete_response(resp_obj if isinstance(resp_obj, dict) else chunk, "response.incomplete")
            if chunk_type == "response.completed":
                if not isinstance(resp_obj, dict):
                    raise LLMStreamError("上游 Responses 流缺少 response 终态对象")
                raw_status = resp_obj.get("status")
                resp_status = str(raw_status).strip().lower() if raw_status is not None else ""
                if not resp_status:
                    raise LLMStreamError("上游 Responses 流终态缺少 status 字段")
                if resp_status == "incomplete":
                    _raise_for_incomplete_response(resp_obj, "response.completed")
                if resp_status in ("failed", "cancelled"):
                    err_src = resp_obj.get("error") if resp_obj.get("error") else chunk
                    err_cat, err_label = _classify_and_format_upstream_error(err_src)
                    raise LLMStreamError(
                        f"上游 Responses 流结束状态异常 ({resp_status}, {err_label})",
                        error_category=err_cat,
                        finish_reason=resp_status,
                    )
                if resp_status != "completed":
                    safe_status = _allow_enum(resp_status, _KNOWN_RESPONSE_STATUSES, "unknown_status")
                    raise LLMStreamError(
                        f"上游 Responses 流结束状态异常 ({safe_status})",
                        finish_reason=safe_status,
                    )
                saw_response_completed = True
                stream_closed = True
                finish_reason = "completed"
                continue

            if chunk_type in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                delta = chunk.get("delta")
                if delta is not None and not isinstance(delta, str):
                    raise LLMStreamError("上游 Responses 流 delta 字段格式异常")
                if delta:
                    if stream_closed:
                        raise LLMStreamError("上游流式响应在终态标记后继续输出内容")
                    saw_any_output = True
                    yield ("reasoning", delta)
                continue

            if chunk_type == "response.output_text.delta":
                delta = chunk.get("delta")
                if delta is not None and not isinstance(delta, str):
                    raise LLMStreamError("上游 Responses 流 delta 字段格式异常")
                if delta:
                    if stream_closed:
                        raise LLMStreamError("上游流式响应在终态标记后继续输出内容")
                    saw_any_output = True
                    yield ("message", delta)
                continue
            continue

        # ==============================================================================
        # 分支 2：传统 Chat Completions 协议 (OpenAI 经典 / DeepSeek / 通用兼容)
        # ==============================================================================
        detected_protocol = detected_protocol or "chat_completions"
        if isinstance(chunk.get("usage"), dict):
            _capture_usage(usage_out, chunk["usage"])

        choices = chunk.get("choices")
        if choices is None or choices == []:
            continue
        if not isinstance(choices, list) or not isinstance(choices[0], dict):
            raise LLMStreamError("上游流式 SSE choices 字段格式异常")

        choice0 = choices[0]

        # 先校验 finish_reason 再输出 delta，避免同帧 content_filter/length/异常终态先把未过滤文本推给客户端
        frame_fr: Optional[str] = None
        raw_fr = choice0.get("finish_reason")
        if raw_fr is not None and str(raw_fr).strip():
            frame_fr = str(raw_fr).strip().lower()
            if frame_fr == "length":
                raise LLMStreamTruncatedError(
                    "模型流式输出因达到最大 Token 限制被截断 (finish_reason=length)",
                    finish_reason="length",
                )
            if frame_fr == "content_filter":
                raise LLMStreamError(
                    "模型流式输出触发内容安全过滤中断 (finish_reason=content_filter)",
                    error_category="ERR_SECURITY",
                    finish_reason="content_filter",
                )
            if frame_fr not in ("stop", "eos"):
                safe_fr = _allow_enum(frame_fr, _KNOWN_FINISH_REASONS, "unknown_finish_reason")
                raise LLMStreamError(
                    f"模型流式输出异常结束 (finish_reason={safe_fr})",
                    finish_reason=safe_fr,
                )
            finish_reason = frame_fr

        raw_delta = choice0.get("delta")
        if raw_delta is not None and not isinstance(raw_delta, dict):
            raise LLMStreamError("上游流式 SSE delta 字段格式异常")
        delta = raw_delta or {}
        for delta_field in ("reasoning_content", "reasoning", "content"):
            val = delta.get(delta_field)
            if val is not None and not isinstance(val, str):
                raise LLMStreamError("上游流式 SSE delta 内容字段格式异常")

        reasoning_token = delta.get("reasoning_content") or delta.get("reasoning") or ""
        raw_token = delta.get("content") or ""
        if stream_closed and (reasoning_token or raw_token):
            raise LLMStreamError("上游流式响应在终态标记后继续输出内容")

        if reasoning_token:
            saw_any_output = True
            yield ("reasoning", reasoning_token)

        if raw_token:
            if seen_think and not in_think:
                saw_any_output = True
                yield ("message", raw_token)
            else:
                buffer += raw_token

                while buffer:
                    if not in_think:
                        if "<think>" in buffer:
                            before, after = buffer.split("<think>", 1)
                            if before:
                                saw_any_output = True
                                yield ("message", before)
                            in_think = True
                            buffer = after
                        elif "<" in buffer:
                            idx = buffer.find("<")
                            prefix_cand = buffer[idx:]
                            if "<think>".startswith(prefix_cand):
                                if idx > 0:
                                    saw_any_output = True
                                    yield ("message", buffer[:idx])
                                    buffer = prefix_cand
                                break
                            else:
                                saw_any_output = True
                                yield ("message", buffer[:idx + 1])
                                buffer = buffer[idx + 1:]
                        else:
                            saw_any_output = True
                            yield ("message", buffer)
                            buffer = ""
                    else:
                        if "</think>" in buffer:
                            thought_part, after = buffer.split("</think>", 1)
                            if thought_part:
                                saw_any_output = True
                                yield ("reasoning", thought_part)
                            in_think = False
                            seen_think = True
                            buffer = after.lstrip("\r\n")
                        elif "<" in buffer:
                            idx = buffer.find("<")
                            prefix_cand = buffer[idx:]
                            if "</think>".startswith(prefix_cand):
                                if idx > 0:
                                    saw_any_output = True
                                    yield ("reasoning", buffer[:idx])
                                    buffer = prefix_cand
                                break
                            else:
                                saw_any_output = True
                                yield ("reasoning", buffer[:idx + 1])
                                buffer = buffer[idx + 1:]
                        else:
                            saw_any_output = True
                            yield ("reasoning", buffer)
                            buffer = ""

        if frame_fr in ("stop", "eos"):
            stream_closed = True

    has_pending_text = bool(buffer and buffer not in ("<think>", "</think>"))
    if detected_protocol == "responses":
        if not saw_response_completed:
            raise LLMStreamError("流式响应意外中断，未收到完整的结束事件 (response.completed)")
    else:
        valid_end = finish_reason in ("stop", "eos") or (
            saw_done and finish_reason is None and (saw_any_output or has_pending_text)
        )
        if not valid_end:
            raise LLMStreamError("流式响应意外中断，未收到完整结束标记 ([DONE] / finish_reason=stop)")

    if has_pending_text:
        saw_any_output = True
        evt = "reasoning" if in_think else "message"
        yield (evt, buffer)

    if not saw_any_output:
        raise LLMStreamError("上游流式响应为空，未输出任何有效内容")

    if stream_meta_out is not None:
        stream_meta_out.update({
            "protocol": detected_protocol,
            "finish_reason": finish_reason,
            "saw_done": saw_done,
            "completed": True,
        })
