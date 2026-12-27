"""src/rag_kb/core/resilience/classifier.py —— 五级结构化精确错误归因分类器。

严格遵循企业 Fail-Fast 原则：
- ERR_SECURITY: 输入注入 / 违规违禁拦截 (业务合规阻断，严禁热切换！立即向上抛出)
- ERR_UPSTREAM_AUTH: 401/403 凭据未授权 / API Key 禁用 (致命凭据故障，0等待立即跳闸 OPEN 并热切换)
- ERR_UPSTREAM_QUOTA: 429 配额耗尽 / 欠费 / Insufficient Quota (外部配额故障，立即热切换)
- ERR_MODALITY_UNSUPPORTED: 400/422 模型不支持多模态视觉输入 (特性不匹配，允许自动热切换下一备选模型)
- ERR_BAD_REQUEST: 400/404/413/422 请求参数非法 / 上下文超长 (客户端请求错误，不重试全部节点，不触发节点跳闸，直接抛出)
- ERR_UPSTREAM_OUTAGE: 500/502/503/504/529 宕机与网关崩溃 (首字未出前允许单节点微重试 1 次后热切换)
- ERR_NETWORK_TIMEOUT: 建连超时 / 首字响应超时 (热切换候选节点)
- ERR_UNKNOWN: 其他未识别异常
"""

import asyncio
import re
from typing import Any
import httpx
from rag_kb.core.security.prompt_guard import PromptSecurityError

_AUTH_CODE_RE = re.compile(r"\b(?:http|status(?:_code)?|code)\s*[:=]?\s*(?:401|403)\b")
_QUOTA_CODE_RE = re.compile(r"\b(?:http|status(?:_code)?|code)\s*[:=]?\s*429\b")
_BAD_REQ_CODE_RE = re.compile(r"\b(?:http|status(?:_code)?|code)\s*[:=]?\s*(?:400|404|413|422)\b")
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


def classify_upstream_error_payload(err_code: Any, err_type: Any, raw_msg: str) -> str:
    """在脱敏前对上游错误载荷做精确结构化分类，避免裸数字子串误判与安全拦截丢失。"""
    code_str = "" if (err_code is None or isinstance(err_code, bool)) else str(err_code).strip().lower()
    type_str = "" if err_type is None else str(err_type).strip().lower()
    haystack = f"{code_str} {type_str} {raw_msg or ''}".lower()
    norm_haystack = re.sub(r"[_-]+", " ", haystack)

    if (
        type_str in ("content_policy_violation", "content_filter", "safety_error", "safety_filter", "safety_violation")
        or code_str in ("content_filter", "content_policy_violation", "data_inspection_failed", "prompt_injection", "safety_error", "safety_filter", "safety_violation")
        or any(k in norm_haystack for k in _SECURITY_KEYWORDS)
    ):
        return "ERR_SECURITY"

    if (
        code_str in ("401", "403", "invalid_api_key", "api_key_disabled", "authentication_error", "permission_denied", "unauthorized", "forbidden")
        or type_str in ("authentication_error", "permission_error")
        or any(k in haystack for k in (
            "api_key_disabled",
            "api key is disabled",
            "invalid_api_key",
            "invalid api key",
            "unauthorized",
            "forbidden",
            "authentication failed",
            "permission_denied",
            "permission denied",
        ))
        or _AUTH_CODE_RE.search(haystack)
    ):
        return "ERR_UPSTREAM_AUTH"

    if (
        code_str in ("429", "insufficient_quota", "quota_exceeded", "rate_limit_exceeded", "billing_hard_limit_reached")
        or type_str in ("insufficient_quota", "rate_limit_error", "billing_error")
        or any(k in haystack for k in (
            "insufficient_quota",
            "quota_exceeded",
            "out of credit",
            "balance is zero",
            "insufficient balance",
            "rate_limit_exceeded",
            "rate limit exceeded",
            "rate limit",
            "too many requests",
            "account_deactivated",
            "arrears",
            "欠费",
            "余额不足",
        ))
        or _QUOTA_CODE_RE.search(haystack)
    ):
        return "ERR_UPSTREAM_QUOTA"

    if (
        code_str in ("400", "404", "413", "422", "invalid_request_error", "context_length_exceeded", "model_not_found")
        or type_str in ("invalid_request_error", "bad_request_error")
        or any(k in haystack for k in (
            "context_length_exceeded",
            "maximum context length",
            "invalid_request_error",
            "bad request",
        ))
        or _BAD_REQ_CODE_RE.search(haystack)
    ):
        return "ERR_BAD_REQUEST"

    return "ERR_UPSTREAM_OUTAGE"

def is_fatal_quota_exhausted(exc: Exception) -> bool:
    """判定 429 异常是否属于账户欠费/额度耗尽（确定性不可用，应单次 0 等待立即跳闸 OPEN；区别于瞬时并发 RPM/TPM 限流）"""
    err_str = str(exc).lower()
    resp_text = ""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        try:
            resp_text = exc.response.text.lower()
        except Exception:
            resp_text = ""
    search_str = f"{err_str} {resp_text}".strip()
    return any(k in search_str for k in (
        "insufficient_quota",
        "quota_exceeded",
        "out of credit",
        "balance is zero",
        "insufficient balance",
        "account_deactivated",
        "arrears",
        "欠费",
        "余额不足",
    ))


def classify_error(exc: Exception) -> str:
    """
    将模型调用异常精确映射为结构化错误等级，严格杜绝裸子串误判：
    """
    # 1. 结构化/业务安全异常与截断异常优先识别 (严禁切换模型！)
    from rag_kb.core.llm.stream_parser import LLMStreamError, LLMStreamTruncatedError

    if isinstance(exc, PromptSecurityError):
        return "ERR_SECURITY"
    if isinstance(exc, LLMStreamTruncatedError):
        return "ERR_OUTPUT_TRUNCATED"
    if isinstance(exc, LLMStreamError) and exc.error_category:
        return exc.error_category

    err_str = str(exc).lower()
    resp_text = ""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        try:
            resp_text = exc.response.text.lower()
        except Exception:
            resp_text = ""
    search_str = f"{err_str} {resp_text}".strip()

    # 检查 HTTP 状态码对象
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        # 优先检查 400 系列中的安全拦截 (如 content_filter, prompt_injection, data_inspection_failed)
        if status in (400, 422):
            if any(k in search_str for k in ("prompt_injection", "content_filter", "data_inspection_failed", "sensitive_words", "jailbreak")):
                return "ERR_SECURITY"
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
            if not any(p in search_str for p in payload_param_errors):
                has_modality_term = any(
                    m in search_str for m in ("image", "vision", "modality", "multimodal", "visual")
                )
                has_unsupported_term = any(
                    u in search_str for u in (
                        "does not support",
                        "not support",
                        "not supported",
                        "unsupported modality",
                        "invalid modality",
                        "not available",
                        "text-only",
                        "only supports text",
                    )
                )
                if has_modality_term and has_unsupported_term:
                    return "ERR_MODALITY_UNSUPPORTED"
            return "ERR_BAD_REQUEST"

        if status in (401, 403):
            return "ERR_UPSTREAM_AUTH"

        if status == 429:
            return "ERR_UPSTREAM_QUOTA"

        if status in (500, 502, 503, 504, 529):
            return "ERR_UPSTREAM_OUTAGE"

        if status in (404, 413):
            return "ERR_BAD_REQUEST"

    # 非 HTTPStatusError 时的安全拦截匹配 (精准特征词，绝不匹配裸单词 'security')
    if any(k in search_str for k in (
        "prompt injection",
        "prompt guard",
        "prompt_injection",
        "content_filter",
        "data_inspection_failed",
        "违规",
        "违禁",
        "敏感词",
        "越狱指令"
    )):
        return "ERR_SECURITY"

    # 401/403 凭据未授权特征词
    if any(k in search_str for k in (
        "api_key_disabled",
        "api key is disabled",
        "invalid_api_key",
        "invalid api key",
        "unauthorized",
        "forbidden",
        "authentication failed",
        "http 401",
        "http 403",
        "status_code: 401",
        "status_code: 403",
        "code: 401",
        "code: 403",
    )):
        return "ERR_UPSTREAM_AUTH"

    # 429 欠费与配额耗尽特征词
    if any(k in search_str for k in (
        "insufficient_quota",
        "quota_exceeded",
        "out of credit",
        "rate_limit_exceeded",
        "rate limit exceeded",
        "http 429",
        "status_code: 429",
        "code: 429",
        "too many requests"
    )):
        return "ERR_UPSTREAM_QUOTA"

    # 400/422/413 客户端参数错误特征词
    if any(k in search_str for k in (
        "context_length_exceeded",
        "maximum context length",
        "invalid_request_error",
        "bad request",
        "http 400",
        "status_code: 400",
        "code: 400",
        "http 422",
        "status_code: 422",
    )):
        return "ERR_BAD_REQUEST"

    # 网络连接与超时
    if isinstance(exc, (httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)) or any(k in search_str for k in (
        "timeout",
        "timed out",
        "readtimeout",
        "connecttimeout",
        "pooltimeout"
    )):
        return "ERR_NETWORK_TIMEOUT"

    # 5xx 服务端宕机与网关崩溃特征词 (避免裸数字碰撞，使用复合短语)
    if any(k in search_str for k in (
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
        "status_code: 500",
        "status_code: 502",
        "status_code: 503",
        "status_code: 504"
    )):
        return "ERR_UPSTREAM_OUTAGE"

    return "ERR_UNKNOWN"
