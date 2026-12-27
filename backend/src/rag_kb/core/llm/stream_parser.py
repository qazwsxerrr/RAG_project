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


def _capture_usage(usage_out: Optional[Dict[str, Any]], usage: Any) -> None:
    if usage_out is not None and isinstance(usage, dict) and usage:
        usage_out.clear()
        usage_out.update(usage)


async def parse_sse_stream(
    response: httpx.Response,
    usage_out: Optional[Dict[str, Any]] = None,
) -> AsyncGenerator[Tuple[str, str], None]:
    """
    全自动双协议自适应 SSE 流式解析器。

    :param response: httpx.Response 流式响应对象
    :param usage_out: 可选字典，用于就地回填流尾上游返回的真实 usage 统计
    :return: 异步生成器，依次产生 (event_type, token)
             event_type: 'reasoning'（深度思考/推理） | 'message'（最终回答正文）
    """
    in_think = False
    seen_think = False
    buffer = ""

    async for line in response.aiter_lines():
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue

        raw = line[5:].strip()
        if raw == "[DONE]":
            break

        try:
            chunk = json.loads(raw)
        except Exception:
            continue

        if not isinstance(chunk, dict):
            continue

        # ==============================================================================
        # 分支 1：新一代 Responses 协议 (原生事件驱动，零标签污染)
        # ==============================================================================
        chunk_type = chunk.get("type", "")
        if chunk_type and isinstance(chunk_type, str) and chunk_type.startswith("response."):
            if chunk_type in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                delta = chunk.get("delta", "")
                if delta:
                    yield ("reasoning", delta)
                continue

            if chunk_type == "response.output_text.delta":
                delta = chunk.get("delta", "")
                if delta:
                    yield ("message", delta)
                continue

            # 生命周期帧忽略前提取流尾 usage (如 response.completed)
            resp_obj = chunk.get("response")
            if isinstance(resp_obj, dict) and isinstance(resp_obj.get("usage"), dict):
                _capture_usage(usage_out, resp_obj["usage"])
            elif isinstance(chunk.get("usage"), dict):
                _capture_usage(usage_out, chunk["usage"])
            continue

        # ==============================================================================
        # 分支 2：传统 Chat Completions 协议 (OpenAI 经典 / DeepSeek / 通用兼容)
        # ==============================================================================
        if isinstance(chunk.get("usage"), dict):
            _capture_usage(usage_out, chunk["usage"])

        choices = chunk.get("choices")
        if not choices:
            continue

        delta = choices[0].get("delta", {})

        reasoning_token = delta.get("reasoning_content") or delta.get("reasoning") or ""
        if reasoning_token:
            yield ("reasoning", reasoning_token)

        raw_token = delta.get("content", "")
        if not raw_token:
            continue

        if seen_think and not in_think:
            yield ("message", raw_token)
            continue

        buffer += raw_token

        while buffer:
            if not in_think:
                if "<think>" in buffer:
                    before, after = buffer.split("<think>", 1)
                    if before:
                        yield ("message", before)
                    in_think = True
                    buffer = after
                elif "<" in buffer:
                    idx = buffer.find("<")
                    prefix_cand = buffer[idx:]
                    if "<think>".startswith(prefix_cand):
                        if idx > 0:
                            yield ("message", buffer[:idx])
                            buffer = prefix_cand
                        break
                    else:
                        yield ("message", buffer[:idx + 1])
                        buffer = buffer[idx + 1:]
                else:
                    yield ("message", buffer)
                    buffer = ""
            else:
                if "</think>" in buffer:
                    thought_part, after = buffer.split("</think>", 1)
                    if thought_part:
                        yield ("reasoning", thought_part)
                    in_think = False
                    seen_think = True
                    buffer = after.lstrip("\r\n")
                elif "</" in buffer:
                    idx = buffer.rfind("</")
                    prefix_cand = buffer[idx:]
                    if "</think>".startswith(prefix_cand):
                        if idx > 0:
                            yield ("reasoning", buffer[:idx])
                            buffer = prefix_cand
                        break
                    else:
                        yield ("reasoning", buffer[:idx + 2])
                        buffer = buffer[idx + 2:]
                else:
                    yield ("reasoning", buffer)
                    buffer = ""

    if buffer:
        evt = "reasoning" if in_think else "message"
        yield (evt, buffer)
