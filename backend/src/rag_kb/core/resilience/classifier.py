"""src/rag_kb/core/resilience/classifier.py —— 五级结构化精确错误归因分类器（单一事实源）。

严格遵循企业 Fail-Fast 原则：
- ERR_SECURITY: 输入注入 / 违规违禁拦截 (业务合规阻断，严禁热切换！立即向上抛出)
- ERR_UPSTREAM_AUTH: 401/403 凭据未授权 / API Key 禁用 (致命凭据故障，0等待立即跳闸 OPEN 并热切换)
- ERR_UPSTREAM_QUOTA: 429 配额耗尽 / 欠费 (immediate_trip=True 立即跳闸) 或瞬时限流 (immediate_trip=False)
- ERR_MODALITY_UNSUPPORTED: 400/422 模型不支持多模态视觉输入 (特性不匹配，允许自动热切换下一备选模型)
- ERR_BAD_REQUEST: 400/404/413/422 请求参数非法 / 上下文超长 (客户端请求错误，不重试、不切节点、不跳闸)
- ERR_OUTPUT_TRUNCATED: 输出达到 Token 上限被截断 (不重试、不切节点、不跳闸)
- ERR_UPSTREAM_OUTAGE: 500/502/503/504/529 宕机与网关崩溃 (首字未出前允许单节点微重试 1 次后热切换)
- ERR_NETWORK_TIMEOUT: 建连超时 / 首字响应超时 (热切换候选节点)
- ERR_UNKNOWN: 其他未识别异常
"""

import asyncio
from dataclasses import dataclass
import json
import re
from typing import Any, Optional, Tuple
import httpx
from rag_kb.core.security.prompt_guard import PromptSecurityError


@dataclass(frozen=True)
class ErrorClassification:
    category: str
    retryable_same_node: bool = False
    failover: bool = False
    immediate_trip: bool = False


_AUTH_CODE_RE = re.compile(r"\b(?:http|status(?:_code)?|code)\s*[:=]?\s*(?:401|403)\b")
_QUOTA_CODE_RE = re.compile(r"\b(?:http|status(?:_code)?|code)\s*[:=]?\s*429\b")
_BAD_REQ_CODE_RE = re.compile(r"\b(?:http|status(?:_code)?|code)\s*[:=]?\s*(?:400|404|413|422)\b")
_STATUS_CODE_RE = re.compile(r"\b(?:http|status(?:_code)?|code)\s*[:=]?\s*([45]\d{2})\b")
_MODALITY_BAD_REQ_MARKERS = frozenset({"invalid_request_error", "bad_request_error"})

_HTTP_ERROR_CODES = frozenset({
    "400", "401", "403", "404", "408", "409", "413", "422", "429",
    "500", "502", "503", "504", "529",
})
_SECURITY_TYPES = frozenset({
    "content_policy_violation", "content_filter", "safety_error", "safety_filter", "safety_violation",
})
_SECURITY_CODES = frozenset({
    "content_filter", "content_policy_violation", "data_inspection_failed", "prompt_injection",
    "safety_error", "safety_filter", "safety_violation",
})
_SECURITY_KEYWORDS = (
    "prompt injection",
    "prompt guard",
    "content filter",
    "content policy",
    "content policy violation",
    "data inspection failed",
    "sensitive words",
    "jailbreak",
    "moderation",
    "safety error",
    "safety filter",
    "safety violation",
    "safety policy",
    "unsafe content",
    "output blocked",
    "risk control",
    "违规",
    "违禁",
    "敏感词",
    "越狱指令",
)
_AUTH_TYPES = frozenset({"authentication_error", "permission_error"})
_AUTH_CODES = frozenset({
    "invalid_api_key", "api_key_disabled", "authentication_error", "permission_denied", "unauthorized", "forbidden",
})
_AUTH_KEYWORDS = (
    "api key disabled",
    "api key is disabled",
    "invalid api key",
    "incorrect api key",
    "unauthorized",
    "forbidden",
    "authentication failed",
    "permission denied",
)
_FATAL_QUOTA_TYPES = frozenset({"insufficient_quota", "billing_error"})
_FATAL_QUOTA_CODES = frozenset({"insufficient_quota", "quota_exceeded", "billing_hard_limit_reached", "billing_error"})
_FATAL_QUOTA_KEYWORDS = (
    "insufficient quota",
    "quota exceeded",
    "billing hard limit reached",
    "out of credit",
    "balance is zero",
    "insufficient balance",
    "account deactivated",
    "arrears",
    "欠费",
    "余额不足",
)
_RATE_LIMIT_TYPES = frozenset({"rate_limit_error"})
_RATE_LIMIT_CODES = frozenset({"rate_limit_exceeded"})
_RATE_LIMIT_KEYWORDS = (
    "rate limit exceeded",
    "rate limit",
    "too many requests",
)
_BAD_REQUEST_TYPES = frozenset({"invalid_request_error", "bad_request_error", "not_found_error"})
_BAD_REQUEST_CODES = frozenset({"invalid_request_error", "context_length_exceeded", "model_not_found"})
_BAD_REQUEST_KEYWORDS = (
    "context length exceeded",
    "maximum context length",
    "invalid request error",
    "bad request",
)
_OUTAGE_TYPES = frozenset({"api_error", "server_error", "overloaded_error", "timeout_error", "upstream_error"})
_OUTAGE_CODES = frozenset({"server_error", "internal_error", "overloaded", "timeout"})
_OUTAGE_KEYWORDS = (
    "500 internal server error",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "529 site overloaded",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "server error",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "status code: 500",
    "status code: 502",
    "status code: 503",
    "status code: 504",
)
_TIMEOUT_KEYWORDS = ("timeout", "timed out", "readtimeout", "connecttimeout", "pooltimeout")

KNOWN_UPSTREAM_ERROR_TYPES = (
    _SECURITY_TYPES | _AUTH_TYPES | _FATAL_QUOTA_TYPES | _RATE_LIMIT_TYPES | _BAD_REQUEST_TYPES | _OUTAGE_TYPES
)
KNOWN_UPSTREAM_ERROR_CODES = (
    _HTTP_ERROR_CODES | _SECURITY_CODES | _AUTH_CODES | _FATAL_QUOTA_CODES | _RATE_LIMIT_CODES | _BAD_REQUEST_CODES | _OUTAGE_CODES
)


def build_error_classification(category: str, *, immediate_trip: Optional[bool] = None) -> ErrorClassification:
    """按统一策略表构造不可变 ErrorClassification。"""
    if category in ("ERR_SECURITY", "ERR_BAD_REQUEST", "ERR_OUTPUT_TRUNCATED"):
        return ErrorClassification(category=category, retryable_same_node=False, failover=False, immediate_trip=False)
    if category == "ERR_UPSTREAM_AUTH":
        return ErrorClassification(category=category, retryable_same_node=False, failover=True, immediate_trip=True)
    if category == "ERR_UPSTREAM_QUOTA":
        return ErrorClassification(
            category=category, retryable_same_node=False, failover=True, immediate_trip=bool(immediate_trip),
        )
    if category == "ERR_UPSTREAM_OUTAGE":
        return ErrorClassification(category=category, retryable_same_node=True, failover=True, immediate_trip=False)
    return ErrorClassification(category=category, retryable_same_node=False, failover=True, immediate_trip=False)


def _normalize_text(text: str) -> str:
    return re.sub(r"[_-]+", " ", (text or "").lower())


def extract_error_fields(data: Any) -> Tuple[Any, Any, str]:
    """统一从 HTTP JSON 或 SSE 错误对象提取 (code, type, raw_msg)，避免字符串 error 遮蔽同级 message/detail/msg。"""
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
        data = data[0]
    if isinstance(data, dict):
        err_obj = data.get("error")
        err_code = err_obj.get("code") if isinstance(err_obj, dict) and err_obj.get("code") is not None else data.get("code")
        outer_type = None if data.get("type") == "error" else data.get("type")
        err_type = err_obj.get("type") if isinstance(err_obj, dict) and err_obj.get("type") is not None else outer_type
        msg_parts: list[str] = []

        def _push_text(val: Any) -> None:
            if isinstance(val, str):
                stripped = val.strip()
                if stripped and stripped not in msg_parts:
                    msg_parts.append(stripped)

        def _push_detail(val: Any) -> None:
            nonlocal err_code, err_type
            if isinstance(val, dict):
                if err_code is None and val.get("code") is not None:
                    err_code = val.get("code")
                if err_type is None and val.get("type") is not None:
                    err_type = val.get("type")
                for d_key in ("code", "type", "message", "detail", "msg"):
                    _push_text(val.get(d_key))
            else:
                _push_text(val)

        if isinstance(err_obj, str):
            _push_text(err_obj)
        elif isinstance(err_obj, dict):
            _push_text(err_obj.get("message"))
            _push_detail(err_obj.get("detail"))
            _push_text(err_obj.get("msg"))
        _push_text(data.get("message"))
        _push_detail(data.get("detail"))
        _push_text(data.get("msg"))

        raw_msg = " ".join(msg_parts)
        if not raw_msg:
            if isinstance(err_obj, dict):
                raw_msg = json.dumps(err_obj, ensure_ascii=False)
            elif err_code is None and err_type is None:
                raw_msg = json.dumps(data, ensure_ascii=False)
        return (err_code, err_type, raw_msg)
    if data is None:
        return (None, None, "")
    if isinstance(data, str):
        return (None, None, data)
    return (None, None, json.dumps(data, ensure_ascii=False))


def _extract_http_error_payload(exc: httpx.HTTPStatusError) -> Tuple[Any, Any, str]:
    if exc.response is None:
        return (None, None, str(exc))
    try:
        data = exc.response.json()
    except Exception:
        try:
            resp_text = exc.response.text
        except Exception:
            resp_text = ""
        return (None, None, resp_text)
    return extract_error_fields(data)


def _is_modality_unsupported(text: str) -> bool:
    payload_param_errors = (
        "image_url format",
        "unsupported format",
        "invalid image format",
        "invalid_image_format",
        "must be larger than",
        "must be smaller than",
        "dimension",
        "height(",
        "width(",
        "failed to download",
        "unable to download",
        "image size",
        "context_length_exceeded",
        "maximum context length",
    )
    if any(p in text for p in payload_param_errors):
        return False
    has_modality_term = any(m in text for m in ("image", "vision", "modality", "multimodal", "visual"))
    has_unsupported_term = any(
        u in text for u in (
            "does not support", "not support", "not supported", "unsupported modality",
            "invalid modality", "not available", "text-only", "only supports text",
        )
    )
    return has_modality_term and has_unsupported_term


def _classify_error_payload(
    err_code: Any,
    err_type: Any,
    raw_msg: str,
    *,
    http_status: Optional[int] = None,
) -> Optional[ErrorClassification]:
    """HTTP、SSE 与通用异常共用的业务语义优先分类器。"""
    code_str = "" if (err_code is None or isinstance(err_code, bool)) else str(err_code).strip().lower()
    type_str = "" if err_type is None else str(err_type).strip().lower()
    haystack = f"{code_str} {type_str} {raw_msg or ''}".lower()
    norm_haystack = _normalize_text(haystack)

    if type_str in _SECURITY_TYPES or code_str in _SECURITY_CODES or any(k in norm_haystack for k in _SECURITY_KEYWORDS):
        return build_error_classification("ERR_SECURITY")

    if (
        code_str in _FATAL_QUOTA_CODES
        or type_str in _FATAL_QUOTA_TYPES
        or any(k in norm_haystack for k in _FATAL_QUOTA_KEYWORDS)
    ):
        return build_error_classification("ERR_UPSTREAM_QUOTA", immediate_trip=True)

    if code_str in _AUTH_CODES or type_str in _AUTH_TYPES:
        return build_error_classification("ERR_UPSTREAM_AUTH")

    if (
        code_str in _RATE_LIMIT_CODES
        or type_str in _RATE_LIMIT_TYPES
        or any(k in norm_haystack for k in _RATE_LIMIT_KEYWORDS)
    ):
        return build_error_classification("ERR_UPSTREAM_QUOTA", immediate_trip=False)

    if any(k in norm_haystack for k in _AUTH_KEYWORDS):
        return build_error_classification("ERR_UPSTREAM_AUTH")

    if http_status is not None:
        has_modality_hint = http_status in (400, 422)
    elif code_str in _HTTP_ERROR_CODES:
        has_modality_hint = code_str in ("400", "422")
    else:
        embedded_statuses = _STATUS_CODE_RE.findall(haystack)
        if embedded_statuses:
            has_modality_hint = all(s in ("400", "422") for s in embedded_statuses)
        else:
            has_modality_hint = (
                type_str in _MODALITY_BAD_REQ_MARKERS or code_str in _MODALITY_BAD_REQ_MARKERS
            )
    if has_modality_hint and _is_modality_unsupported(haystack):
        return build_error_classification("ERR_MODALITY_UNSUPPORTED")

    if http_status is not None:
        if http_status in (401, 403):
            return build_error_classification("ERR_UPSTREAM_AUTH")
        if http_status == 429:
            return build_error_classification("ERR_UPSTREAM_QUOTA", immediate_trip=False)
        if http_status in (400, 404, 413, 422):
            return build_error_classification("ERR_BAD_REQUEST")
        if http_status in (500, 502, 503, 504, 529):
            return build_error_classification("ERR_UPSTREAM_OUTAGE")
        return None

    if code_str in ("401", "403") or _AUTH_CODE_RE.search(haystack):
        return build_error_classification("ERR_UPSTREAM_AUTH")
    if code_str == "429" or _QUOTA_CODE_RE.search(haystack):
        return build_error_classification("ERR_UPSTREAM_QUOTA", immediate_trip=False)
    if (
        code_str in ("400", "404", "413", "422")
        or code_str in _BAD_REQUEST_CODES
        or type_str in _BAD_REQUEST_TYPES
        or any(k in norm_haystack for k in _BAD_REQUEST_KEYWORDS)
        or _BAD_REQ_CODE_RE.search(haystack)
    ):
        return build_error_classification("ERR_BAD_REQUEST")

    return None


def classify_upstream_error_payload(err_code: Any, err_type: Any, raw_msg: str) -> ErrorClassification:
    """在脱敏前对上游错误载荷做一次性结构化分类，保留 immediate_trip 供熔断器直接消费。"""
    return _classify_error_payload(err_code, err_type, raw_msg) or build_error_classification("ERR_UPSTREAM_OUTAGE")


def classify_exception(exc: Exception) -> ErrorClassification:
    """将模型调用异常精确映射为结构化 ErrorClassification，杜绝重复词表与脱敏后反查丢失。"""
    from rag_kb.core.llm.stream_parser import LLMStreamError, LLMStreamTruncatedError

    if isinstance(exc, PromptSecurityError):
        return build_error_classification("ERR_SECURITY")
    if isinstance(exc, LLMStreamTruncatedError):
        return build_error_classification("ERR_OUTPUT_TRUNCATED")
    if isinstance(exc, LLMStreamError):
        return exc.classification

    if isinstance(exc, httpx.HTTPStatusError):
        err_code, err_type, raw_msg = _extract_http_error_payload(exc)
        status = exc.response.status_code if exc.response is not None else None
        classified = _classify_error_payload(err_code, err_type, raw_msg, http_status=status)
        if classified is not None:
            return classified
        search_str = f"{exc} {raw_msg}".lower().strip()
    else:
        raw_str = str(exc)
        classified = _classify_error_payload(None, None, raw_str)
        if classified is not None:
            return classified
        search_str = raw_str.lower()

    norm_str = _normalize_text(search_str)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)) or any(k in search_str for k in _TIMEOUT_KEYWORDS):
        return build_error_classification("ERR_NETWORK_TIMEOUT")
    if any(k in norm_str for k in _OUTAGE_KEYWORDS):
        return build_error_classification("ERR_UPSTREAM_OUTAGE")
    return build_error_classification("ERR_UNKNOWN")


def classify_error(exc: Exception) -> str:
    return classify_exception(exc).category


def is_fatal_quota_exhausted(exc: Exception) -> bool:
    c = classify_exception(exc)
    return c.category == "ERR_UPSTREAM_QUOTA" and c.immediate_trip
