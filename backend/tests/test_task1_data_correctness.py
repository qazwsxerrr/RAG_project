"""任务一（数据正确性修复）回归测试：Embedding / Rerank / LLM 流式 / SSE 入库完成事件。"""

import asyncio
import json
import math
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, func, select

from rag_kb.api.retrieval import router as retrieval_router
from rag_kb.api.routes import router as documents_router
from rag_kb.api.sse import IngestPipelineManager, pipeline_manager
from rag_kb.core.config import ModelNodeConfig, ResilientLLMConfig
from rag_kb.core.constants import IngestStatus
from rag_kb.core.llm.client import ResilientLLMGateway
from rag_kb.core.llm.stream_parser import LLMStreamError, LLMStreamTruncatedError, parse_sse_stream
from rag_kb.core.resilience.circuit_breaker import CallMetric, ModelHealthTracker
from rag_kb.core.resilience.classifier import classify_error, classify_exception
from rag_kb.core.security.stream_moderation import FUSE_BREAKER_MESSAGE, StreamModerator
from rag_kb.db.chat_store import chat_store
from rag_kb.db.models import AuditLog, ChatMessage, ChatSession, Department, Document, DocumentChunk, KnowledgeBase
from rag_kb.db.session import AsyncSessionLocal
from rag_kb.graph.state import get_default_state
from rag_kb.services.pipeline.chunker import RawChunkData
from rag_kb.services.pipeline.ingest_queue import ingest_queue_service
from rag_kb.services.pipeline.update_service import update_service
from rag_kb.utils.embedding import EmbeddingService
from rag_search.rerank import Reranker
from test_step13_multidim_kb_authz import _stage1_ephemeral_env

pytestmark = pytest.mark.usefixtures("local_rsa_jwt_env")


class _FakeSSEResponse:
    def __init__(self, lines: List[str], *, raise_after: Optional[Exception] = None):
        self._lines = lines
        self._raise_after = raise_after

    async def aiter_lines(self):
        for line in self._lines:
            yield line
        if self._raise_after is not None:
            raise self._raise_after


def _build_sse_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(documents_router, prefix="/api/v1")
    app.include_router(retrieval_router, prefix="/api/v1")
    return app


def _parse_sse_blocks(raw_text: str) -> List[Dict[str, Any]]:
    frames: List[Dict[str, Any]] = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        evt_id: Optional[int] = None
        evt_name = "message"
        data_lines: List[str] = []
        for line in block.split("\n"):
            if line.startswith(":"):
                continue
            if line.startswith("id:"):
                v = line[3:].strip()
                evt_id = int(v) if v.isdigit() else None
            elif line.startswith("event:"):
                evt_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            continue
        raw = "\n".join(data_lines)
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw
        frames.append({"id": evt_id, "event": evt_name, "data": parsed})
    return frames


async def _stream_asgi_sse(
    asgi_app: FastAPI,
    method: str,
    path: str,
    headers: Dict[str, str],
    *,
    json_body: Optional[Dict[str, Any]] = None,
    on_frame: Any = None,
    stop_events: Tuple[str, ...] = ("pipeline_completed", "pipeline_failed", "pipeline_cancelled", "done", "error"),
    stop_terminal_snapshot: bool = True,
    timeout: float = 10.0,
) -> Tuple[int, List[Dict[str, Any]]]:
    status_code = 0
    frames: List[Dict[str, Any]] = []
    buf = ""
    body_bytes = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
    req_sent = False
    disconnected = asyncio.Event()
    client_closed = False

    async def _receive() -> Dict[str, Any]:
        nonlocal req_sent
        if not req_sent:
            req_sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def _send(message: Dict[str, Any]) -> None:
        nonlocal status_code, buf, client_closed
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            return
        if message["type"] != "http.response.body" or client_closed:
            return
        chunk = (message.get("body") or b"").decode("utf-8")
        if chunk:
            buf += chunk.replace("\r\n", "\n")
            while "\n\n" in buf and not client_closed:
                block, buf = buf.split("\n\n", 1)
                parsed_list = _parse_sse_blocks(block + "\n\n")
                for frame in parsed_list:
                    frames.append(frame)
                    if on_frame is not None:
                        on_frame(frame)
                    is_term_evt = frame["event"] in stop_events
                    is_term_snap = (
                        stop_terminal_snapshot
                        and frame["event"] == "initial_state"
                        and isinstance(frame["data"], dict)
                        and frame["data"].get("overall_status") in ("completed", "active", "failed", "cancelled", "archived")
                    )
                    if is_term_evt or is_term_snap:
                        client_closed = True
                        disconnected.set()

    req_headers = dict(headers)
    if json_body is not None:
        req_headers.setdefault("Content-Type", "application/json")
    path_only, _, qs = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path_only,
        "raw_path": path_only.encode("ascii"),
        "query_string": qs.encode("ascii"),
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in req_headers.items()],
        "client": ("127.0.0.1", 0),
        "server": ("testserver", 80),
    }
    try:
        await asyncio.wait_for(asgi_app(scope, _receive, _send), timeout=timeout)
    finally:
        disconnected.set()
    return status_code, frames


# ==================== 1. Embedding 校验与按 index 重排 ====================


@pytest.mark.asyncio
async def test_01_embedding_index_validation_and_reordering():
    svc = EmbeddingService()
    svc.dim = 4

    with (
        patch.object(svc, "_resolve_credentials", new=AsyncMock(return_value=("sk-test", "https://emb.example/v1"))),
        patch("rag_kb.utils.embedding.record_audit_log", new=AsyncMock()) as mock_audit,
    ):
        # 1a. 乱序多批返回必须严格按批次内 index 重建顺序
        batches_resp = [
            httpx.Response(
                200,
                request=httpx.Request("POST", "https://emb.example/v1/embeddings"),
                json={"data": [{"index": 1, "embedding": [1, 1, 1, 1]}, {"index": 0, "embedding": [0, 0, 0, 0]}]},
            ),
            httpx.Response(
                200,
                request=httpx.Request("POST", "https://emb.example/v1/embeddings"),
                json={"data": [{"index": 1, "embedding": [3, 3, 3, 3]}, {"index": 0, "embedding": [2, 2, 2, 2]}]},
            ),
        ]
        with patch("rag_kb.utils.embedding._post_batch_with_retry", new=AsyncMock(side_effect=batches_resp)):
            vecs = await svc.embed_texts(["a", "b", "c", "d"], batch_size=2)
        assert vecs == [[0.0] * 4, [1.0] * 4, [2.0] * 4, [3.0] * 4]
        assert mock_audit.await_args.kwargs["status"] == "SUCCESS"

        # 1b. batch_size 非法
        for bad_bs in (0, -1, True, False, 1.5):
            with pytest.raises(ValueError, match="batch_size"):
                await svc.embed_texts(["a"], batch_size=bad_bs)  # type: ignore[arg-type]

        # 1c. 缺失 index、bool index、负 index、越界、重复、数量不符、维度异常、非有限/bool 元素（含哨兵原值脱敏校验）
        emb_secret = "EMB_RAW_SENTINEL_991"
        bad_payloads = [
            ([{"embedding": [0, 0, 0, 0]}, {"index": 1, "embedding": [1, 1, 1, 1]}], "缺少合法整数 index"),
            ([{"index": True, "embedding": [0, 0, 0, 0]}, {"index": False, "embedding": [1, 1, 1, 1]}], "缺少合法整数 index"),
            ([{"index": emb_secret, "embedding": [0, 0, 0, 0]}, {"index": 1, "embedding": [1, 1, 1, 1]}], "缺少合法整数 index"),
            ([{"index": -1, "embedding": [0, 0, 0, 0]}, {"index": 1, "embedding": [1, 1, 1, 1]}], "越界"),
            ([{"index": 2, "embedding": [0, 0, 0, 0]}, {"index": 0, "embedding": [1, 1, 1, 1]}], "越界"),
            ([{"index": 0, "embedding": [0, 0, 0, 0]}, {"index": 0, "embedding": [1, 1, 1, 1]}], "重复"),
            ([{"index": 0, "embedding": [0, 0, 0, 0]}], "数量异常"),
            ([{"index": 0, "embedding": [0, 0]}, {"index": 1, "embedding": [1, 1, 1, 1]}], "维度异常"),
            ([{"index": 0, "embedding": [0, True, 0, 0]}, {"index": 1, "embedding": [1, 1, 1, 1]}], "非法数值"),
            ([{"index": 0, "embedding": [0, emb_secret, 0, 0]}, {"index": 1, "embedding": [1, 1, 1, 1]}], "非法数值"),
        ]
        for items, expected_msg in bad_payloads:
            mock_audit.reset_mock()
            resp = httpx.Response(200, request=httpx.Request("POST", "https://emb.example/v1/embeddings"), json={"data": items})
            with patch("rag_kb.utils.embedding._post_batch_with_retry", new=AsyncMock(return_value=resp)):
                with pytest.raises(RuntimeError, match=expected_msg) as exc_emb:
                    await svc.embed_texts(["a", "b"], batch_size=2)
            assert emb_secret not in str(exc_emb.value)
            assert mock_audit.await_args.kwargs["status"] == "FAILED"
            assert emb_secret not in (mock_audit.await_args.kwargs.get("error_msg") or "")

        # 1d. NaN / Inf 数值异常
        for bad_num in (math.nan, math.inf, -math.inf):
            mock_audit.reset_mock()
            resp = httpx.Response(
                200,
                request=httpx.Request("POST", "https://emb.example/v1/embeddings"),
                content=json.dumps({"data": [{"index": 0, "embedding": [bad_num, 0.0, 0.0, 0.0]}]}, allow_nan=True).encode("utf-8"),
                headers={"content-type": "application/json"},
            )
            with patch("rag_kb.utils.embedding._post_batch_with_retry", new=AsyncMock(return_value=resp)):
                with pytest.raises(RuntimeError, match="非法数值"):
                    await svc.embed_texts(["a"], batch_size=1)
            assert mock_audit.await_args.kwargs["status"] == "FAILED"


# ==================== 2. Rerank 索引校验与原始分值降序稳定排序 ====================


@pytest.mark.asyncio
async def test_02_rerank_validation_and_raw_score_ordering():
    rr = Reranker()
    rr.enabled = True
    chunks = [
        {"chunk_id": "c0", "content": "d0", "channel_ranks": {"bm25": 1}},
        {"chunk_id": "c1", "content": "d1", "channel_ranks": {"dense": 2}},
        {"chunk_id": "c2", "content": "d2", "channel_ranks": {"sparse": 1}},
    ]

    with (
        patch.object(rr, "_resolve_credentials", new=AsyncMock(return_value=("sk-test", "https://rr.example/v1"))),
        patch("rag_search.rerank.record_audit_log", new=AsyncMock()) as mock_audit,
    ):
        # 2a. top_n <= 0 不调用上游，返回空选中 + 全量 dropped
        mock_post = AsyncMock()
        with patch("rag_search.rerank._post_rerank_with_retry", new=mock_post):
            sel, dropped = await rr.rerank("q", chunks, top_n=0)
        assert sel == [] and [d["chunk_id"] for d in dropped] == ["c0", "c1", "c2"]
        assert mock_post.await_count == 0

        # 2b. 乱序且在 6 位小数舍入后相等的分数仍须按原始浮点值降序排，且超过 top_n 时正确截断并生成 dropped
        resp_ok = httpx.Response(
            200,
            request=httpx.Request("POST", "https://rr.example/v1/rerank"),
            json={"results": [
                {"index": 2, "relevance_score": 0.5000001},
                {"index": 0, "relevance_score": 0.5000004},
                {"index": 1, "relevance_score": 0.91234567},
            ]},
        )
        with patch("rag_search.rerank._post_rerank_with_retry", new=AsyncMock(return_value=resp_ok)):
            sel, dropped = await rr.rerank("q", chunks, top_n=2)
        assert [c["chunk_id"] for c in sel] == ["c1", "c0"]
        assert [d["chunk_id"] for d in dropped] == ["c2"]
        assert dropped[0]["remark"] == "sparse_recall_drop_in_rerank"
        assert mock_audit.await_args.kwargs["status"] == "SUCCESS"

        # 2c. 非法结果集合：空、重复、越界、负值、bool/非法 index、非有限/bool/缺失/非法 score（含哨兵脱敏校验）
        rr_secret = "RR_RAW_SENTINEL_882"
        bad_results = [
            ([], "为空列表"),
            ([{"index": 0, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.7}], "重复"),
            ([{"index": -1, "relevance_score": 0.8}], "越界"),
            ([{"index": 3, "relevance_score": 0.8}], "越界"),
            ([{"index": True, "relevance_score": 0.8}], "缺少合法整数 index"),
            ([{"index": rr_secret, "relevance_score": 0.8}], "缺少合法整数 index"),
            ([{"index": 0, "relevance_score": True}], "缺少合法数值 relevance_score"),
            ([{"index": 0, "relevance_score": rr_secret}], "缺少合法数值 relevance_score"),
            ([{"index": 0}], "缺少合法数值 relevance_score"),
            ([{"index": 0, "relevance_score": math.nan}], "非有限数值"),
            ([{"index": 0, "relevance_score": math.inf}], "非有限数值"),
        ]
        for res_list, expected_msg in bad_results:
            mock_audit.reset_mock()
            resp = httpx.Response(
                200,
                request=httpx.Request("POST", "https://rr.example/v1/rerank"),
                content=json.dumps({"results": res_list}, allow_nan=True).encode("utf-8"),
                headers={"content-type": "application/json"},
            )
            with patch("rag_search.rerank._post_rerank_with_retry", new=AsyncMock(return_value=resp)):
                with pytest.raises(RuntimeError, match=expected_msg) as exc_rr:
                    await rr.rerank("q", chunks, top_n=2)
            assert rr_secret not in str(exc_rr.value)
            assert mock_audit.await_args.kwargs["status"] == "FAILED"
            assert rr_secret not in (mock_audit.await_args.kwargs.get("error_msg") or "")


# ==================== 3. LLM 流式错误、断流、截断、熔断隔离与问答审计/历史 ====================


@pytest.mark.asyncio
async def test_03_parse_sse_stream_errors_eof_and_truncation():
    # 3a. Responses: response.incomplete(max_output_tokens) 抛截断且保留 usage
    usage_out: Dict[str, Any] = {}
    resp = _FakeSSEResponse([
        'data: {"type":"response.output_text.delta","delta":"半截"}',
        'data: {"type":"response.incomplete","response":{"status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"usage":{"output_tokens":128}}}',
    ])
    with pytest.raises(LLMStreamTruncatedError):
        async for _ in parse_sse_stream(resp, usage_out=usage_out, protocol="responses"):  # type: ignore[arg-type]
            pass
    assert usage_out == {"output_tokens": 128}

    # 3b. Responses: content_filter 分类为 ERR_SECURITY
    resp_sec = _FakeSSEResponse([
        'data: {"type":"response.incomplete","response":{"status":"incomplete","incomplete_details":{"reason":"content_filter"}}}',
    ])
    with pytest.raises(LLMStreamError) as exc_sec:
        async for _ in parse_sse_stream(resp_sec, protocol="responses"):  # type: ignore[arg-type]
            pass
    assert classify_error(exc_sec.value) == "ERR_SECURITY"

    # 3c. Responses: failed / cancelled / 缺少 response.completed / response 缺失或非 completed 终态（含前序正文，杜绝空流误绿）
    for bad_lines in (
        ['data: {"type":"response.failed","response":{"error":{"message":"boom"}}}'],
        ['data: {"type":"response.cancelled"}'],
        ['data: {"type":"response.output_text.delta","delta":"未结束"}'],
        ['data: {"type":"response.output_text.delta","delta":"正文"}', 'data: {"type":"response.completed"}'],
        ['data: {"type":"response.output_text.delta","delta":"正文"}', 'data: {"type":"response.completed","response":{}}'],
        ['data: {"type":"response.output_text.delta","delta":"正文"}', 'data: {"type":"response.completed","response":{"status":"in_progress"}}'],
        ['data: {"type":"response.output_text.delta","delta":"正文"}', 'event: error', 'data: [DONE]'],
        ['event: error', 'data: {"message":"upstream sse error"}'],
        ['data: {"type":"error","error":{"message":"boom"}}'],
    ):
        with pytest.raises(LLMStreamError):
            async for _ in parse_sse_stream(_FakeSSEResponse(bad_lines), protocol="responses"):  # type: ignore[arg-type]
                pass

    # 3c-2. 上游错误载荷脱敏与精确分类：未知 reason/类密钥 code 不泄漏，prompt injection 判 ERR_SECURITY，24013 不误判 AUTH
    secret_sentinel = "SECRET_SK_999_https://internal.example/secret"
    secret_code = "sk-live-secret123"
    err_cases = [
        (
            ['data: {"type":"error","error":{"type":"authentication_error","code":"invalid_api_key","message":"' + secret_sentinel + '"}}'],
            "ERR_UPSTREAM_AUTH",
            "type=authentication_error",
        ),
        (
            ['data: {"type":"response.failed","response":{"error":{"type":"rate_limit_error","code":"429","message":"' + secret_sentinel + '"}}}'],
            "ERR_UPSTREAM_QUOTA",
            "code=429",
        ),
        (
            ['data: {"type":"response.completed","response":{"status":"failed","error":{"message":"' + secret_sentinel + '"}}}'],
            "ERR_UPSTREAM_OUTAGE",
            "upstream_error",
        ),
        (
            ['data: {"type":"error","error":{"code":"' + secret_code + '","message":"prompt injection detected"}}'],
            "ERR_SECURITY",
            "upstream_error",
        ),
        (
            ['data: {"type":"error","error":{"message":"request 24013 failed"}}'],
            "ERR_UPSTREAM_OUTAGE",
            "upstream_error",
        ),
        (
            ['data: {"type":"error","error":{"code":"safety_error","message":"blocked"}}'],
            "ERR_SECURITY",
            "code=safety_error",
        ),
        (
            ['data: {"type":"error","error":{"message":"safety filter triggered"}}'],
            "ERR_SECURITY",
            "upstream_error",
        ),
        (
            ['data: {"type":"error","error":{"message":"content filter triggered"}}'],
            "ERR_SECURITY",
            "upstream_error",
        ),
    ]
    for lines, expected_cat, expected_token in err_cases:
        with pytest.raises(LLMStreamError) as exc_info:
            async for _ in parse_sse_stream(_FakeSSEResponse(lines), protocol="responses"):  # type: ignore[arg-type]
                pass
        assert secret_sentinel not in str(exc_info.value)
        assert secret_code not in str(exc_info.value)
        assert "prompt injection" not in str(exc_info.value).lower()
        assert expected_token in str(exc_info.value)
        assert classify_error(exc_info.value) == expected_cat

    # 3c-3. 未知 incomplete_details.reason 带 URL 必须归入安全枚举 "incomplete"
    resp_bad_reason = _FakeSSEResponse([
        'data: {"type":"response.output_text.delta","delta":"正文"}',
        'data: {"type":"response.incomplete","response":{"status":"incomplete","incomplete_details":{"reason":"https://secret.example/leak"}}}',
    ])
    with pytest.raises(LLMStreamError) as exc_bad_reason:
        async for _ in parse_sse_stream(resp_bad_reason, protocol="responses"):  # type: ignore[arg-type]
            pass
    assert "secret.example" not in str(exc_bad_reason.value)
    assert exc_bad_reason.value.finish_reason == "incomplete"

    # 3c-4. 错误帧 usage 仅允许白名单非负整数计数字段（含白名单键下的布尔与负数过滤），杜绝调试/敏感字段带入审计
    err_usage_out: Dict[str, Any] = {}
    resp_err_usage = _FakeSSEResponse([
        'data: {"type":"error","error":{"message":"content filter triggered"},"usage":{"debug_secret":"USAGE_SECRET_777","output_tokens":5,"prompt_tokens":true,"total_tokens":-1}}',
    ])
    with pytest.raises(LLMStreamError) as exc_err_usage:
        async for _ in parse_sse_stream(resp_err_usage, usage_out=err_usage_out, protocol="responses"):  # type: ignore[arg-type]
            pass
    assert classify_error(exc_err_usage.value) == "ERR_SECURITY"
    assert err_usage_out == {"output_tokens": 5}

    # 3d. Chat Completions: finish_reason=length 保留 usage 且抛截断；content_filter 为 ERR_SECURITY；同帧绝不先吐文本
    cc_usage: Dict[str, Any] = {}
    cc_trunc = _FakeSSEResponse([
        'data: {"choices":[{"delta":{"content":"你好"}}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"length"}],"usage":{"completion_tokens":64}}',
    ])
    with pytest.raises(LLMStreamTruncatedError):
        async for _ in parse_sse_stream(cc_trunc, usage_out=cc_usage, protocol="chat_completions"):  # type: ignore[arg-type]
            pass
    assert cc_usage == {"completion_tokens": 64}

    cc_sec_same_frame = _FakeSSEResponse([
        'data: {"choices":[{"delta":{"content":"敏感文本禁止输出"},"finish_reason":"content_filter"}]}',
    ])
    emitted_before_sec: List[Tuple[str, str]] = []
    with pytest.raises(LLMStreamError) as exc_cc_sec:
        async for evt in parse_sse_stream(cc_sec_same_frame, protocol="chat_completions"):  # type: ignore[arg-type]
            emitted_before_sec.append(evt)
    assert emitted_before_sec == []
    assert classify_error(exc_cc_sec.value) == "ERR_SECURITY"

    # 3e. Chat Completions: 畸形 JSON / error 帧 / choices:[null] / 非法 delta / 终态后正文 / 空 think 标签 / 提前 EOF / 空流（畸形帧均含正常前文与终态，排除仅因 EOF 误绿）
    for bad_lines in (
        ['data: {"error":{"message":"rate limit"}}'],
        ['data: {"choices":[{"delta":{"content":"正文"}}]}', 'event: error', 'data: [DONE]'],
        ['data: {"choices":[{"delta":{"content":"前文"}}]}', 'data: {"choices":[null]}', 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}', 'data: [DONE]'],
        ['data: {"choices":[{"delta":{"content":"前文"}}]}', 'data: {"choices":[{"delta":"bad"}]}', 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}', 'data: [DONE]'],
        ['data: {"choices":[{"delta":{"content":"前文"}}]}', 'data: {"choices":[{"delta":{"content":123}}]}', 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}', 'data: [DONE]'],
        ['data: {"choices":[{"delta":{"content":"正文"},"finish_reason":"stop"}]}', 'data: {"choices":[{"delta":{"content":"越界尾文"}}]}', 'data: [DONE]'],
        ['data: {"choices":[{"delta":{"content":"<think></think>"}}]}', 'data: [DONE]'],
        ['data: {broken_json'],
        ['data: {"choices":[{"delta":{"content":"断流"}}]}'],
        ['data: [DONE]'],
    ):
        with pytest.raises(LLMStreamError):
            async for _ in parse_sse_stream(_FakeSSEResponse(bad_lines), protocol="chat_completions"):  # type: ignore[arg-type]
                pass

    # 3e-2. Responses 非法 delta（含前序正文与完整结束帧）与终态后继续输出正文均抛错
    for bad_resp_lines in (
        [
            'data: {"type":"response.output_text.delta","delta":"前文"}',
            'data: {"type":"response.output_text.delta","delta":123}',
            'data: {"type":"response.completed","response":{"status":"completed"}}',
        ],
        [
            'data: {"type":"response.output_text.delta","delta":"正文"}',
            'data: {"type":"response.completed","response":{"status":"completed"}}',
            'data: {"type":"response.output_text.delta","delta":"终态后内容"}',
        ],
    ):
        with pytest.raises(LLMStreamError):
            async for _ in parse_sse_stream(_FakeSSEResponse(bad_resp_lines), protocol="responses"):  # type: ignore[arg-type]
                pass

    # 3f. finish_reason=stop 后允许 usage-only 空 choices 帧 + [DONE]
    cc_usage_after_stop: Dict[str, Any] = {}
    cc_valid_tail = _FakeSSEResponse([
        'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}',
        'data: {"choices":[],"usage":{"total_tokens":12}}',
        'data: [DONE]',
    ])
    tail_evts = [e async for e in parse_sse_stream(cc_valid_tail, usage_out=cc_usage_after_stop, protocol="chat_completions")]  # type: ignore[arg-type]
    assert tail_evts == [("message", "OK")] and cc_usage_after_stop == {"total_tokens": 12}

    # 3g. <think> 内跨帧单个 '<' 正确切分 reasoning 与 message
    cc_split_think = _FakeSSEResponse([
        'data: {"choices":[{"delta":{"content":"<think>思考<"}}]}',
        'data: {"choices":[{"delta":{"content":"/think>正式回答"},"finish_reason":"stop"}]}',
        'data: [DONE]',
    ])
    split_evts = [e async for e in parse_sse_stream(cc_split_think, protocol="chat_completions")]  # type: ignore[arg-type]
    assert split_evts == [("reasoning", "思考"), ("message", "正式回答")]


@pytest.mark.asyncio
async def test_04_gateway_truncation_no_failover_no_trip_and_midstream_audit():
    primary = ModelNodeConfig(
        name="p-node", model="m1", base_url="https://api.deepseek.com/v1",
        api_key="sk-p", backend="chat_completions", weight=100, is_active=True,
    )
    fallback = ModelNodeConfig(
        name="fb-node", model="m2", base_url="https://api.siliconflow.cn/v1",
        api_key="sk-fb", backend="chat_completions", weight=80, is_active=True,
    )
    gw = ResilientLLMGateway(config=ResilientLLMConfig(
        primary=primary, fallbacks=[fallback], circuit_breaker_min_calls=5,
        circuit_breaker_consecutive_failures=2, circuit_breaker_cooldown_seconds=60,
    ))
    calls: List[str] = []

    @asynccontextmanager
    async def _fake_stream_budget(method, url, headers=None, json=None):
        calls.append(url)
        sse_body = (
            'data: {"choices":[{"delta":{"content":"一二三四五六七八九十甲乙丙丁戊己庚辛"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"一二三四五六七八九十甲乙丙丁戊己庚辛"}}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n'
        ).encode("utf-8")
        yield httpx.Response(200, request=httpx.Request(method, url), content=sse_body)

    with (
        patch("rag_kb.core.llm.client.stream_external", side_effect=_fake_stream_budget),
        patch("rag_kb.core.llm.client.record_audit_log", new=AsyncMock()) as mock_audit,
    ):
        for _ in range(3):
            with pytest.raises(LLMStreamTruncatedError):
                async for _ in gw.stream_chat([{"role": "user", "content": "hi"}], max_tokens_budget=5):
                    pass
    assert all("deepseek" in u for u in calls), f"截断不应切换备用节点: {calls}"
    assert gw.health_tracker.get_node_state("p-node") == "CLOSED"
    assert mock_audit.await_args.kwargs["status"] == "FAILED"
    assert mock_audit.await_args.kwargs["details"]["truncated"] is True

    # 流中途触发 max_tokens_budget（首块已 yield）也必须记 mid_stream=True + truncated=True 且不切换、不跳闸
    with (
        patch("rag_kb.core.llm.client.stream_external", side_effect=_fake_stream_budget),
        patch("rag_kb.core.llm.client.record_audit_log", new=AsyncMock()) as mock_audit_mid_trunc,
    ):
        yielded = []
        with pytest.raises(LLMStreamTruncatedError):
            async for evt in gw.stream_chat([{"role": "user", "content": "hi"}], max_tokens_budget=15):
                yielded.append(evt)
    assert len(yielded) == 1
    assert gw.health_tracker.get_node_state("p-node") == "CLOSED"
    assert mock_audit_mid_trunc.await_args.kwargs["status"] == "FAILED"
    assert mock_audit_mid_trunc.await_args.kwargs["details"]["truncated"] is True
    assert mock_audit_mid_trunc.await_args.kwargs["details"]["mid_stream"] is True

    # 冷启动回填也不应因历史非故障类错误跳闸
    tracker = ModelHealthTracker(min_calls=5, error_threshold_percent=5.0)
    now = time.time()
    tracker.load_history_metrics("p-node", [
        CallMetric(timestamp=now, success=False, duration_ms=10, ttft_ms=5, error_category="ERR_OUTPUT_TRUNCATED")
        for _ in range(10)
    ])
    assert tracker.get_node_state("p-node") == "CLOSED"

    # 流中途断流必须写 LLM_INFERENCE FAILED 审计
    @asynccontextmanager
    async def _fake_stream_eof(method, url, headers=None, json=None):
        async def _gen():
            yield b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n'
            raise httpx.RemoteProtocolError("peer reset")
        yield httpx.Response(200, request=httpx.Request(method, url), content=_gen())

    with (
        patch("rag_kb.core.llm.client.stream_external", side_effect=_fake_stream_eof),
        patch("rag_kb.core.llm.client.record_audit_log", new=AsyncMock()) as mock_audit_eof,
    ):
        with pytest.raises(RuntimeError, match="流式输出中途传输中断"):
            async for _ in gw.stream_chat([{"role": "user", "content": "hi"}]):
                pass
    assert mock_audit_eof.await_args.kwargs["action"] == "LLM_INFERENCE"
    assert mock_audit_eof.await_args.kwargs["status"] == "FAILED"
    assert mock_audit_eof.await_args.kwargs["details"]["mid_stream"] is True

    # 首字前纯消息空格短语 "content filter triggered" 必须判为 ERR_SECURITY（0 重试、0 切备节点）
    sec_calls: List[str] = []

    @asynccontextmanager
    async def _fake_stream_sec_pre_token(method, url, headers=None, json=None):
        sec_calls.append(url)
        sse_body = b'data: {"error":{"message":"content filter triggered"}}\n\n'
        yield httpx.Response(200, request=httpx.Request(method, url), content=sse_body)

    with (
        patch("rag_kb.core.llm.client.stream_external", side_effect=_fake_stream_sec_pre_token),
        patch("rag_kb.core.llm.client.record_audit_log", new=AsyncMock()) as mock_audit_sec_pre,
    ):
        with pytest.raises(LLMStreamError) as exc_sec_phrase:
            async for _ in gw.stream_chat([{"role": "user", "content": "hi"}]):
                pass
    assert len(sec_calls) == 1 and "deepseek" in sec_calls[0]
    assert classify_error(exc_sec_phrase.value) == "ERR_SECURITY"
    assert mock_audit_sec_pre.await_args.kwargs["details"]["error_category"] == "ERR_SECURITY"

    # 流中途错误帧携带非法 usage 字段时，失败审计必须过滤掉哨兵仅保留白名单用量计数
    @asynccontextmanager
    async def _fake_stream_sec_mid_usage(method, url, headers=None, json=None):
        sse_body = (
            'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            'data: {"error":{"message":"content filter triggered"},"usage":{"debug_secret":"USAGE_LEAK_999","output_tokens":3}}\n\n'
        ).encode("utf-8")
        yield httpx.Response(200, request=httpx.Request(method, url), content=sse_body)

    with (
        patch("rag_kb.core.llm.client.stream_external", side_effect=_fake_stream_sec_mid_usage),
        patch("rag_kb.core.llm.client.record_audit_log", new=AsyncMock()) as mock_audit_sec_mid,
    ):
        with pytest.raises(RuntimeError, match="流式输出中途传输中断"):
            async for _ in gw.stream_chat([{"role": "user", "content": "hi"}]):
                pass
    mid_details = mock_audit_sec_mid.await_args.kwargs["details"]
    assert mid_details["error_category"] == "ERR_SECURITY"
    assert mid_details["usage"] == {"output_tokens": 3}
    assert "USAGE_LEAK_999" not in str(mid_details)

    # 统一结构化错误分类与熔断策略回归：
    # 1) 首字前返回中文 "余额不足" / "insufficient_quota" 均首败立即熔断并切换备节点，且脱敏文案不含原文；
    # 2) 流中途返回 "insufficient_quota" / "余额不足" 均首败立即熔断，且禁止重试与切换备节点；
    # 3) 首字前与流中途返回瞬时限流 "rate_limit_exceeded" 均不立即熔断；
    # 4) 流中途返回 5xx (ERR_UPSTREAM_OUTAGE) 禁止重试与切换备节点。
    def _new_gw() -> ResilientLLMGateway:
        return ResilientLLMGateway(config=ResilientLLMConfig(
            primary=primary, fallbacks=[fallback], circuit_breaker_min_calls=5,
            circuit_breaker_consecutive_failures=3, circuit_breaker_cooldown_seconds=60,
        ))

    for pre_payload, expect_open, forbid_raw in (
        ('{"error":{"message":"余额不足"}}', True, "余额不足"),
        ('{"error":{"code":"insufficient_quota"}}', True, None),
        ('{"error":{"code":"rate_limit_exceeded"}}', False, None),
    ):
        gw_case = _new_gw()
        case_calls: List[str] = []

        @asynccontextmanager
        async def _fake_pre(method, url, headers=None, json=None, _p=pre_payload):
            case_calls.append(url)
            if "deepseek" in url:
                body = f"data: {_p}\n\n".encode("utf-8")
            else:
                body = (
                    b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                    b'data: [DONE]\n\n'
                )
            yield httpx.Response(200, request=httpx.Request(method, url), content=body)

        with (
            patch("rag_kb.core.llm.client.stream_external", side_effect=_fake_pre),
            patch("rag_kb.core.llm.client.record_audit_log", new=AsyncMock()) as mock_pre_aud,
            patch("rag_kb.core.llm.client.trigger_webhook_alert", new=AsyncMock(return_value=False)),
        ):
            out = [ev async for ev in gw_case.stream_chat([{"role": "user", "content": "hi"}])]
        assert out == [("message", "ok")]
        assert len(case_calls) == 2 and "deepseek" in case_calls[0] and "siliconflow" in case_calls[1]
        assert gw_case.health_tracker.get_node_state("p-node") == ("OPEN" if expect_open else "CLOSED")
        fail_aud = next(c.kwargs for c in mock_pre_aud.await_args_list if c.kwargs.get("status") == "FAILED")
        assert fail_aud["details"]["error_category"] == "ERR_UPSTREAM_QUOTA"
        if forbid_raw:
            assert forbid_raw not in (fail_aud.get("error_msg") or "")

    for mid_payload, expect_cat, expect_open, forbid_raw in (
        ('{"error":{"code":"insufficient_quota"}}', "ERR_UPSTREAM_QUOTA", True, None),
        ('{"error":{"message":"余额不足"}}', "ERR_UPSTREAM_QUOTA", True, "余额不足"),
        ('{"error":{"code":"rate_limit_exceeded"}}', "ERR_UPSTREAM_QUOTA", False, None),
        ('{"error":{"code":"server_error"}}', "ERR_UPSTREAM_OUTAGE", False, None),
    ):
        gw_mid = _new_gw()
        mid_calls: List[str] = []

        @asynccontextmanager
        async def _fake_mid(method, url, headers=None, json=None, _p=mid_payload):
            mid_calls.append(url)
            body = (
                'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
                f'data: {_p}\n\n'
            ).encode("utf-8")
            yield httpx.Response(200, request=httpx.Request(method, url), content=body)

        with (
            patch("rag_kb.core.llm.client.stream_external", side_effect=_fake_mid),
            patch("rag_kb.core.llm.client.record_audit_log", new=AsyncMock()) as mock_mid_aud,
            patch("rag_kb.core.llm.client.trigger_webhook_alert", new=AsyncMock(return_value=False)),
        ):
            with pytest.raises(RuntimeError, match="流式输出中途传输中断") as mid_exc:
                async for _ in gw_mid.stream_chat([{"role": "user", "content": "hi"}]):
                    pass
        assert len(mid_calls) == 1 and "deepseek" in mid_calls[0], f"流中途严禁重试或切节点: {mid_calls}"
        assert gw_mid.health_tracker.get_node_state("p-node") == ("OPEN" if expect_open else "CLOSED")
        mid_aud = mock_mid_aud.await_args.kwargs
        assert mid_aud["details"]["error_category"] == expect_cat
        assert mid_aud["details"]["mid_stream"] is True
        if forbid_raw:
            assert forbid_raw not in str(mid_exc.value) and forbid_raw not in (mid_aud.get("error_msg") or "")

    # 统一 HTTP 与 SSE（经 parse_sse_stream 实测）结构化错误分类一致性回归
    req_http = httpx.Request("POST", "https://api.deepseek.com/v1/chat/completions")
    matrix = [
        (400, {"error": {"code": "insufficient_quota"}}, "ERR_UPSTREAM_QUOTA", True, True),
        (403, {"error": {"code": "content_filter"}}, "ERR_SECURITY", False, False),
        (429, {"error": {"message": "余额不足"}}, "ERR_UPSTREAM_QUOTA", True, True),
        (429, {"error": {"type": "billing_error", "message": "limit"}}, "ERR_UPSTREAM_QUOTA", True, True),
        (429, {"error": {"code": "billing_error", "message": "limit"}}, "ERR_UPSTREAM_QUOTA", True, True),
        (403, {"error": "invalid_request_error", "message": "content_filter"}, "ERR_SECURITY", False, False),
        (403, {"error": {"type": "invalid_request_error", "message": "Blocked", "detail": "content_filter"}}, "ERR_SECURITY", False, False),
        (400, {"error": {"code": 400, "message": "Model does not support image input"}}, "ERR_MODALITY_UNSUPPORTED", False, True),
        (400, {"error": {"type": "invalid_request_error", "message": "Model does not support image input"}}, "ERR_MODALITY_UNSUPPORTED", False, True),
        (401, {"error": {"code": "invalid_api_key", "message": "Invalid API key; see docs for rate limits"}}, "ERR_UPSTREAM_AUTH", True, True),
        (401, {"error": {"type": "invalid_request_error", "message": "Incorrect API key"}}, "ERR_UPSTREAM_AUTH", True, True),
        (403, {"error": "Forbidden", "detail": {"code": "content_filter"}}, "ERR_SECURITY", False, False),
        (400, {"error": {"code": "invalid_request_error", "message": "Model does not support image input"}}, "ERR_MODALITY_UNSUPPORTED", False, True),
        (404, {"error": {"message": "Image not available (HTTP 404)"}}, "ERR_BAD_REQUEST", False, False),
        (404, {"error": {"type": "not_found_error", "message": "Image not available"}}, "ERR_BAD_REQUEST", False, False),
        (429, {"type": "error", "detail": {"type": "billing_error", "message": "limit"}}, "ERR_UPSTREAM_QUOTA", True, True),
        (401, {"type": "error", "error": "Upstream error", "detail": {"type": "authentication_error"}}, "ERR_UPSTREAM_AUTH", True, True),
    ]
    for status_code, body_dict, exp_cat, exp_trip, exp_failover in matrix:
        raw_json = json.dumps(body_dict, ensure_ascii=True)
        resp_http = httpx.Response(status_code, request=req_http, content=raw_json.encode("utf-8"), headers={"content-type": "application/json"})
        cls_http = classify_exception(httpx.HTTPStatusError(f"HTTP {status_code}", request=req_http, response=resp_http))
        sse_resp = httpx.Response(200, request=req_http, content=f"event: error\ndata: {raw_json}\n\n".encode("utf-8"))
        with pytest.raises(LLMStreamError) as sse_exc:
            async for _ in parse_sse_stream(sse_resp):
                pass
        cls_sse = classify_exception(sse_exc.value)
        assert cls_http == cls_sse, f"HTTP({status_code}, {body_dict}) vs SSE 分类不一致: {cls_http} != {cls_sse}"
        assert cls_http.category == exp_cat
        assert cls_http.immediate_trip is exp_trip
        assert cls_http.failover is exp_failover

    # 网关 stream_chat() 与 chat() 端到端行为验证：
    # - HTTP 403 + content_filter：不熔断、不切备节点、抛 HTTPStatusError、审计记 ERR_SECURITY
    # - HTTP 400 + insufficient_quota：立即熔断 OPEN 并自动切备节点成功返回
    for mode in ("stream_chat", "chat"):
        gw_sec = _new_gw()
        sec_http_calls: List[str] = []

        @asynccontextmanager
        async def _fake_stream_403_filter(method, url, headers=None, json=None):
            sec_http_calls.append(url)
            yield httpx.Response(
                403, request=httpx.Request(method, url),
                content=b'{"error":{"code":"content_filter","message":"blocked"}}',
                headers={"content-type": "application/json"},
            )

        async def _fake_req_403_filter(method, url, headers=None, json=None, timeout=None):
            sec_http_calls.append(url)
            return httpx.Response(
                403, request=httpx.Request(method, url),
                content=b'{"error":{"code":"content_filter","message":"blocked"}}',
                headers={"content-type": "application/json"},
            )

        with (
            patch("rag_kb.core.llm.client.stream_external", side_effect=_fake_stream_403_filter),
            patch("rag_kb.core.llm.client.request_external", side_effect=_fake_req_403_filter),
            patch("rag_kb.core.llm.client.record_audit_log", new=AsyncMock()) as mock_aud_403,
            patch("rag_kb.core.llm.client.trigger_webhook_alert", new=AsyncMock(return_value=False)),
        ):
            with pytest.raises(httpx.HTTPStatusError):
                if mode == "stream_chat":
                    async for _ in gw_sec.stream_chat([{"role": "user", "content": "hi"}]):
                        pass
                else:
                    await gw_sec.chat([{"role": "user", "content": "hi"}])
        assert len(sec_http_calls) == 1 and "deepseek" in sec_http_calls[0]
        assert gw_sec.health_tracker.get_node_state("p-node") == "CLOSED"
        assert mock_aud_403.await_args.kwargs["details"]["error_category"] == "ERR_SECURITY"

        gw_quota = _new_gw()
        quota_http_calls: List[str] = []

        @asynccontextmanager
        async def _fake_stream_400_quota(method, url, headers=None, json=None):
            quota_http_calls.append(url)
            if "deepseek" in url:
                yield httpx.Response(
                    400, request=httpx.Request(method, url),
                    content=b'{"error":{"code":"insufficient_quota","message":"quota exhausted"}}',
                    headers={"content-type": "application/json"},
                )
            else:
                yield httpx.Response(
                    200, request=httpx.Request(method, url),
                    content=(
                        b'data: {"choices":[{"delta":{"content":"ok-fb"}}]}\n\n'
                        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                        b'data: [DONE]\n\n'
                    ),
                )

        async def _fake_req_400_quota(method, url, headers=None, json=None, timeout=None):
            quota_http_calls.append(url)
            if "deepseek" in url:
                return httpx.Response(
                    400, request=httpx.Request(method, url),
                    content=b'{"error":{"code":"insufficient_quota","message":"quota exhausted"}}',
                    headers={"content-type": "application/json"},
                )
            return httpx.Response(
                200, request=httpx.Request(method, url),
                content=b'{"choices":[{"message":{"content":"ok-fb"}}]}',
                headers={"content-type": "application/json"},
            )

        with (
            patch("rag_kb.core.llm.client.stream_external", side_effect=_fake_stream_400_quota),
            patch("rag_kb.core.llm.client.request_external", side_effect=_fake_req_400_quota),
            patch("rag_kb.core.llm.client.record_audit_log", new=AsyncMock()) as mock_aud_400q,
            patch("rag_kb.core.llm.client.trigger_webhook_alert", new=AsyncMock(return_value=False)),
        ):
            if mode == "stream_chat":
                out_q = [ev async for ev in gw_quota.stream_chat([{"role": "user", "content": "hi"}])]
                assert out_q == [("message", "ok-fb")]
            else:
                out_q_txt = await gw_quota.chat([{"role": "user", "content": "hi"}])
                assert out_q_txt == "ok-fb"
        assert len(quota_http_calls) == 2 and "deepseek" in quota_http_calls[0] and "siliconflow" in quota_http_calls[1]
        assert gw_quota.health_tracker.get_node_state("p-node") == "OPEN"
        fail_aud_400q = next(c.kwargs for c in mock_aud_400q.await_args_list if c.kwargs.get("status") == "FAILED")
        assert fail_aud_400q["details"]["error_category"] == "ERR_UPSTREAM_QUOTA"


@pytest.mark.asyncio
async def test_05_retrieval_chat_audit_history_atomicity_and_ownership():
    class _FakeRetrievalGraph:
        async def astream(self, _state, stream_mode=None):
            yield ("values", {"results": [], "citations": []})

    async with _stage1_ephemeral_env() as env:
        t_id, uid, tok = env["tenant_id"], str(env["user_id"]), env["token"]
        headers = {"Authorization": f"Bearer {tok}"}
        app = _build_sse_test_app()

        sess_trunc = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="截断测试"))["id"]
        sess_ok = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="成功测试"))["id"]
        sess_fused = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="熔断测试"))["id"]
        sess_del = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="删会话测试"))["id"]
        sess_persist_fail = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="落库失败测试"))["id"]
        sess_blocked_fail = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="拦截落库失败测试"))["id"]
        sess_http_err = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="HTTP异常测试"))["id"]
        sess_cancel = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="取消测试"))["id"]
        sess_aclose = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="关闭测试"))["id"]
        sess_revoked = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="撤销字符数测试"))["id"]
        sess_mw_body = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="中间件断连测试"))["id"]
        sess_concurrent = str(uuid.uuid4())
        sess_foreign = (await chat_store.create_session(tenant_id=t_id, user_id=str(uuid.uuid4()), title="他人会话"))["id"]

        try:
            # 5a. 他人会话前置 HTTP 403 且并发槽位仅释放一次；读取接口联查租户/属主防串读
            await chat_store.append_turn(
                sess_foreign, user_content="他人问题", assistant_content="他人答案", source_doc_ids=[],
                tenant_id=t_id, user_id=(await chat_store.get_session(sess_foreign, tenant_id=t_id))["user_id"],
            )
            from rag_kb.core.authz import EffectiveAuthzContext
            viewer_ctx = EffectiveAuthzContext(
                tenant_id=t_id, user_id=uid, username="viewer", email=None,
                department_id=env["dept_id"], department_path=env["dept_path"],
                clearance_level=4, role_codes=[], permission_codes=[],
            )
            assert await chat_store.get_authorized_messages(sess_foreign, viewer_ctx) == []
            assert await chat_store.build_authorized_history(sess_foreign, viewer_ctx) == []

            with (
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-1")) as mock_acq,
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()) as mock_rel,
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    r_403 = await client.post("/api/v1/retrieval/chat", json={"query": "hello", "conversation_id": sess_foreign}, headers=headers)
                assert r_403.status_code == 403
                assert mock_acq.await_count == 0 and mock_rel.await_count == 0

            # 5b. 截断流：发 error 不发 done、审计 FAILED(truncated=True)、零孤儿消息
            async def _trunc_stream(*_args, **_kwargs):
                yield ("message", "截断前内容")
                raise LLMStreamTruncatedError("max tokens hit", finish_reason="length")

            with (
                patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                patch("rag_kb.api.retrieval.stream_answer", side_effect=_trunc_stream),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-2")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()),
            ):
                st, frames = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "截断测试问题", "conversation_id": sess_trunc},
                )
            assert st == 200
            evts = [f["event"] for f in frames]
            assert "error" in evts and "done" not in evts
            assert await chat_store.get_messages(sess_trunc) == []
            async with AsyncSessionLocal() as db:
                row = (await db.execute(
                    select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sess_trunc).order_by(AuditLog.created_at.desc()).limit(1)
                )).scalar_one()
                assert row.status == "FAILED" and row.details.get("truncated") is True and row.duration_ms >= 0

            # 5c. 正常流：user + assistant 原子落库且 user.created_at < assistant.created_at
            async def _ok_stream(*_args, **_kwargs):
                yield ("message", "完整回答内容")

            with (
                patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                patch("rag_kb.api.retrieval.stream_answer", side_effect=_ok_stream),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-3")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()),
            ):
                st_ok, frames_ok = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "正常测试问题", "conversation_id": sess_ok},
                )
            assert st_ok == 200 and frames_ok[-1]["event"] == "done"
            msgs_ok = await chat_store.get_messages(sess_ok)
            assert [m["role"] for m in msgs_ok] == ["user", "assistant"]
            assert msgs_ok[0]["created_at"] < msgs_ok[1]["created_at"]

            # 5d. StreamModerator 熔断：审计 BLOCKED，不落库熔断消息
            async def _fused_stream(_q, _h, _c=None, moderation_meta=None):
                if moderation_meta is not None:
                    moderation_meta.update({"fused": True, "fuse_message": FUSE_BREAKER_MESSAGE})
                yield ("message", FUSE_BREAKER_MESSAGE)

            with (
                patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                patch("rag_kb.api.retrieval.stream_answer", side_effect=_fused_stream),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-4")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()),
            ):
                st_f, frames_f = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "熔断测试问题", "conversation_id": sess_fused},
                )
            assert st_f == 200 and frames_f[-1]["event"] == "done"
            assert await chat_store.get_messages(sess_fused) == []
            async with AsyncSessionLocal() as db:
                f_row = (await db.execute(
                    select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sess_fused).order_by(AuditLog.created_at.desc()).limit(1)
                )).scalar_one()
                assert f_row.status == "BLOCKED" and f_row.details.get("moderated_fuse") is True

            # 5e. 流中途删除会话：完成时绝不复活已删会话
            async def _del_mid_stream(*_args, **_kwargs):
                await chat_store.delete_session(sess_del, tenant_id=t_id, user_id=uid)
                yield ("message", "回答完毕")

            with (
                patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                patch("rag_kb.api.retrieval.stream_answer", side_effect=_del_mid_stream),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-5")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()),
            ):
                st_d, frames_d = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "删除会话测试", "conversation_id": sess_del},
                )
            assert st_d == 200 and frames_d[-1]["event"] == "done"
            assert await chat_store.get_session(sess_del, tenant_id=t_id, user_id=uid) is None

            # 5f. 正常流与前置拦截流中 append_turn 失败均不得吞错返回 SUCCESS/done
            with (
                patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                patch("rag_kb.api.retrieval.stream_answer", side_effect=_ok_stream),
                patch("rag_kb.api.retrieval.chat_store.append_turn", new=AsyncMock(side_effect=PermissionError("越权落库"))),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-6")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()) as mock_rel_pf,
            ):
                st_pf, frames_pf = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "落库失败正常流", "conversation_id": sess_persist_fail},
                )
            assert st_pf == 200 and [f["event"] for f in frames_pf][-1] == "error"
            assert "done" not in [f["event"] for f in frames_pf] and mock_rel_pf.await_count == 1
            async with AsyncSessionLocal() as db:
                pf_row = (await db.execute(
                    select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sess_persist_fail).order_by(AuditLog.created_at.desc()).limit(1)
                )).scalar_one()
                assert pf_row.status == "FAILED"

            with (
                patch("rag_kb.api.retrieval.validate_prompt_security", return_value=(False, "合规拒绝测试")),
                patch("rag_kb.api.retrieval.chat_store.append_turn", new=AsyncMock(side_effect=RuntimeError("SELECT * FROM secret_tbl WHERE token='SQL_SECRET_123'"))),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-7")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()) as mock_rel_bf,
            ):
                st_bf, frames_bf = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "合规拦截落库失败", "conversation_id": sess_blocked_fail},
                )
            assert st_bf == 200 and [f["event"] for f in frames_bf] == ["error"] and mock_rel_bf.await_count == 1
            assert "SQL_SECRET_123" not in str(frames_bf[0]["data"])
            async with AsyncSessionLocal() as db:
                bf_row = (await db.execute(
                    select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sess_blocked_fail).order_by(AuditLog.created_at.desc()).limit(1)
                )).scalar_one()
                assert bf_row.status == "FAILED" and bf_row.details.get("blocked_stage") is True
                assert "SQL_SECRET_123" not in (bf_row.error_msg or "")

            # 5f-2. 正常流 append_turn 抛出带 SQL 参数或伪造【前缀内部异常 -> 客户端与审计均不得泄露原文
            for raw_exc_msg in (
                "INSERT INTO chat_messages VALUES ('SQL_PARAM_LEAK_777')",
                "【内部错误】secret_sql_999",
            ):
                with (
                    patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                    patch("rag_kb.api.retrieval.stream_answer", side_effect=_ok_stream),
                    patch("rag_kb.api.retrieval.chat_store.append_turn", new=AsyncMock(side_effect=RuntimeError(raw_exc_msg))),
                    patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-6b")),
                    patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()),
                ):
                    _, frames_sql = await _stream_asgi_sse(
                        app, "POST", "/api/v1/retrieval/chat", headers,
                        json_body={"query": "SQL脱敏测试", "conversation_id": sess_persist_fail},
                    )
                assert frames_sql[-1]["event"] == "error"
                assert "SQL_PARAM_LEAK_777" not in str(frames_sql[-1]["data"])
                assert "secret_sql_999" not in str(frames_sql[-1]["data"])
                async with AsyncSessionLocal() as db:
                    sql_row = (await db.execute(
                        select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sess_persist_fail).order_by(AuditLog.created_at.desc()).limit(1)
                    )).scalar_one()
                    assert sql_row.status == "FAILED"
                    assert "SQL_PARAM_LEAK_777" not in (sql_row.error_msg or "")
                    assert "secret_sql_999" not in (sql_row.error_msg or "")

            # 5g. 流内 HTTPException 必须记录 FAILED 审计并包含 http_status
            from fastapi import HTTPException

            async def _http_exc_stream(*_args, **_kwargs):
                raise HTTPException(status_code=403, detail="权限动态撤销")
                yield  # pragma: no cover

            with (
                patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                patch("rag_kb.api.retrieval.stream_answer", side_effect=_http_exc_stream),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-8")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()) as mock_rel_he,
            ):
                st_he, frames_he = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "HTTP异常测试", "conversation_id": sess_http_err},
                )
            assert st_he == 200 and frames_he[-1]["event"] == "error" and mock_rel_he.await_count == 1
            async with AsyncSessionLocal() as db:
                he_row = (await db.execute(
                    select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sess_http_err).order_by(AuditLog.created_at.desc()).limit(1)
                )).scalar_one()
                assert he_row.status == "FAILED" and he_row.details.get("http_status") == 403

            # 5g-2. 合规拦截成功路径：写 RETRIEVAL_CHAT_BLOCKED(BLOCKED)、发 message + done 且槽位仅释放 1 次
            with (
                patch("rag_kb.api.retrieval.validate_prompt_security", return_value=(False, "合规拒绝正常")),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-8b")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()) as mock_rel_blk_ok,
            ):
                st_bo, frames_bo = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "合规拦截正常", "conversation_id": sess_blocked_fail},
                )
            assert st_bo == 200 and [f["event"] for f in frames_bo] == ["message", "done"] and mock_rel_blk_ok.await_count == 1
            async with AsyncSessionLocal() as db:
                bo_row = (await db.execute(
                    select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT_BLOCKED", AuditLog.resource_id == sess_blocked_fail).order_by(AuditLog.created_at.desc()).limit(1)
                )).scalar_one()
                assert bo_row.status == "BLOCKED" and bo_row.error_msg == "合规拒绝正常"

            # 5h. AnyIO 取消与生成器 aclose 均须在屏蔽作用域内记录 ABORTED 并释放槽位
            import anyio
            from rag_kb.api.retrieval import chat_endpoint
            from rag_kb.api.schemas import ChatQueryRequest
            from rag_kb.db.session import get_db

            async def _slow_stream(*_args, **_kwargs):
                yield ("message", "首字")
                await asyncio.sleep(30)

            async def _run_endpoint_and_abort(conv_id: str, mode: str):
                fake_req = httpx.Request("POST", "http://test/api/v1/retrieval/chat")
                body = ChatQueryRequest(query="取消测试", conversation_id=conv_id)
                rel_mock = AsyncMock()
                with (
                    patch("rag_kb.api.retrieval.authenticate_bearer_header", new=AsyncMock(return_value=viewer_ctx)),
                    patch("rag_kb.api.retrieval.enforce_user_rate_limit", new=AsyncMock()),
                    patch("rag_kb.api.retrieval.validate_requested_kb_ids", new=AsyncMock(return_value=None)),
                    patch("rag_kb.api.retrieval.get_session_auth_error", new=AsyncMock(return_value=None)),
                    patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                    patch("rag_kb.api.retrieval.stream_answer", side_effect=_slow_stream),
                    patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value=f"slot-{mode}")),
                    patch("rag_kb.api.retrieval.release_chat_stream_slot", new=rel_mock),
                ):
                    resp = await chat_endpoint(fake_req, body, authorization="Bearer test")  # type: ignore[arg-type]
                    gen = resp.body_iterator
                    first_chunk = await gen.__anext__()
                    assert "首字" in first_chunk
                    if mode == "anyio":
                        with anyio.CancelScope() as cs:
                            cs.cancel()
                            await gen.__anext__()
                    else:
                        await gen.aclose()
                return rel_mock

            rel_anyio = await _run_endpoint_and_abort(sess_cancel, "anyio")
            rel_aclose = await _run_endpoint_and_abort(sess_aclose, "aclose")
            assert rel_anyio.await_count == 1 and rel_aclose.await_count == 1
            async with AsyncSessionLocal() as db:
                for sid_check in (sess_cancel, sess_aclose):
                    ab_row = (await db.execute(
                        select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sid_check).order_by(AuditLog.created_at.desc()).limit(1)
                    )).scalar_one()
                    assert ab_row.status == "ABORTED"

            # 5h-2. 获取并发槽后取消必须释放并发槽；blocked_stream 取消必须写 ABORTED 审计并释放槽
            rel_preflight = AsyncMock()
            with (
                patch("rag_kb.api.retrieval.authenticate_bearer_header", new=AsyncMock(return_value=viewer_ctx)),
                patch("rag_kb.api.retrieval.enforce_user_rate_limit", new=AsyncMock()),
                patch("rag_kb.api.retrieval.validate_requested_kb_ids", new=AsyncMock(return_value=None)),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-pf-cancel")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=rel_preflight),
                patch("rag_kb.api.retrieval.validate_prompt_security", side_effect=asyncio.CancelledError()),
            ):
                with pytest.raises(asyncio.CancelledError):
                    await chat_endpoint(
                        httpx.Request("POST", "http://test/api/v1/retrieval/chat"),
                        ChatQueryRequest(query="预检取消", conversation_id=sess_cancel),
                        authorization="Bearer test",  # type: ignore[arg-type]
                    )
            assert rel_preflight.await_count == 1

            rel_blk_cancel = AsyncMock()
            with (
                patch("rag_kb.api.retrieval.authenticate_bearer_header", new=AsyncMock(return_value=viewer_ctx)),
                patch("rag_kb.api.retrieval.enforce_user_rate_limit", new=AsyncMock()),
                patch("rag_kb.api.retrieval.validate_requested_kb_ids", new=AsyncMock(return_value=None)),
                patch("rag_kb.api.retrieval.validate_prompt_security", return_value=(False, "合规拒绝")),
                patch("rag_kb.api.retrieval.chat_store.append_turn", new=AsyncMock(side_effect=asyncio.CancelledError())),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-blk-cancel")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=rel_blk_cancel),
            ):
                blk_resp = await chat_endpoint(
                    httpx.Request("POST", "http://test/api/v1/retrieval/chat"),
                    ChatQueryRequest(query="拦截取消", conversation_id=sess_blocked_fail),
                    authorization="Bearer test",  # type: ignore[arg-type]
                )
                with pytest.raises(asyncio.CancelledError):
                    await blk_resp.body_iterator.__anext__()
            assert rel_blk_cancel.await_count == 1
            async with AsyncSessionLocal() as db:
                blk_ab = (await db.execute(
                    select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sess_blocked_fail).order_by(AuditLog.created_at.desc()).limit(1)
                )).scalar_one()
                assert blk_ab.status == "ABORTED"

            # 5h-3. SUCCESS / BLOCKED(熔断) / REVOKED 终态审计期间注入 AnyIO 取消，必须保真且不得被 finally 降级为 ABORTED
            for expected_status, auth_ret, stream_fn in (
                ("SUCCESS", None, _ok_stream),
                ("BLOCKED", None, _fused_stream),
                ("REVOKED", "auth_revoked", _ok_stream),
            ):
                recorded: List[str] = []
                with anyio.CancelScope() as outer_cs:
                    async def _audit_with_cancel(**kwargs):
                        outer_cs.cancel()
                        await anyio.sleep(0)
                        recorded.append(kwargs["status"])

                    with (
                        patch("rag_kb.api.retrieval.authenticate_bearer_header", new=AsyncMock(return_value=viewer_ctx)),
                        patch("rag_kb.api.retrieval.enforce_user_rate_limit", new=AsyncMock()),
                        patch("rag_kb.api.retrieval.validate_requested_kb_ids", new=AsyncMock(return_value=None)),
                        patch("rag_kb.api.retrieval.get_session_auth_error", new=AsyncMock(return_value=auth_ret)),
                        patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                        patch("rag_kb.api.retrieval.stream_answer", side_effect=stream_fn),
                        patch("rag_kb.api.retrieval.chat_store.append_turn", new=AsyncMock(return_value={"user_message_id": "u", "assistant_message_id": "a"})),
                        patch("rag_kb.api.retrieval.record_audit_log", side_effect=_audit_with_cancel),
                        patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-term")),
                        patch("rag_kb.api.retrieval.release_chat_stream_slot", new=AsyncMock()),
                    ):
                        resp_t = await chat_endpoint(
                            httpx.Request("POST", "http://test/api/v1/retrieval/chat"),
                            ChatQueryRequest(query="终态取消保护", conversation_id=sess_ok),
                            authorization="Bearer test",  # type: ignore[arg-type]
                        )
                        async for _ in resp_t.body_iterator:
                            pass
                assert recorded == [expected_status]

            # 5h-4. 直接 asyncio.Task.cancel() 命中 SUCCESS 终态审计期间：仍落盘 SUCCESS（不降级 ABORTED）并释放并发槽
            recorded_tc: List[str] = []
            tc_entered = asyncio.Event()
            tc_rel = AsyncMock()

            async def _audit_wait_cancel(**kwargs):
                tc_entered.set()
                await asyncio.sleep(0.05)
                recorded_tc.append(kwargs["status"])

            async def _consume_for_task_cancel():
                with (
                    patch("rag_kb.api.retrieval.authenticate_bearer_header", new=AsyncMock(return_value=viewer_ctx)),
                    patch("rag_kb.api.retrieval.enforce_user_rate_limit", new=AsyncMock()),
                    patch("rag_kb.api.retrieval.validate_requested_kb_ids", new=AsyncMock(return_value=None)),
                    patch("rag_kb.api.retrieval.get_session_auth_error", new=AsyncMock(return_value=None)),
                    patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                    patch("rag_kb.api.retrieval.stream_answer", side_effect=_ok_stream),
                    patch("rag_kb.api.retrieval.chat_store.append_turn", new=AsyncMock(return_value={"user_message_id": "u", "assistant_message_id": "a"})),
                    patch("rag_kb.api.retrieval.record_audit_log", side_effect=_audit_wait_cancel),
                    patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-tc")),
                    patch("rag_kb.api.retrieval.release_chat_stream_slot", new=tc_rel),
                ):
                    resp_tc = await chat_endpoint(
                        httpx.Request("POST", "http://test/api/v1/retrieval/chat"),
                        ChatQueryRequest(query="直接取消保护", conversation_id=sess_ok),
                        authorization="Bearer test",  # type: ignore[arg-type]
                    )
                    async for _ in resp_tc.body_iterator:
                        pass

            tc_task = asyncio.create_task(_consume_for_task_cancel())
            await asyncio.wait_for(tc_entered.wait(), timeout=3.0)
            tc_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await tc_task
            assert recorded_tc == ["SUCCESS"] and tc_rel.await_count == 1

            # 5h-5. 无外部取消的并发慢审计超时：绝不得误抛 CancelledError，全部正常返回 done 并释放槽位
            from rag_kb.api import retrieval as retrieval_mod
            orig_shielded = retrieval_mod._run_shielded
            slow_rel = AsyncMock()

            async def _slow_audit(**_kwargs):
                await asyncio.sleep(0.15)

            async def _short_shielded(coro, timeout=2.0):
                return await orig_shielded(coro, timeout=0.05)

            async def _consume_slow_audit(idx: int) -> List[str]:
                resp_s = await chat_endpoint(
                    httpx.Request("POST", "http://test/api/v1/retrieval/chat"),
                    ChatQueryRequest(query=f"慢审计并发-{idx}", conversation_id=sess_ok),
                    authorization="Bearer test",  # type: ignore[arg-type]
                )
                return [chunk async for chunk in resp_s.body_iterator]

            with (
                patch("rag_kb.api.retrieval.authenticate_bearer_header", new=AsyncMock(return_value=viewer_ctx)),
                patch("rag_kb.api.retrieval.enforce_user_rate_limit", new=AsyncMock()),
                patch("rag_kb.api.retrieval.validate_requested_kb_ids", new=AsyncMock(return_value=None)),
                patch("rag_kb.api.retrieval.get_session_auth_error", new=AsyncMock(return_value=None)),
                patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                patch("rag_kb.api.retrieval.stream_answer", side_effect=_ok_stream),
                patch("rag_kb.api.retrieval.chat_store.append_turn", new=AsyncMock(return_value={"user_message_id": "u", "assistant_message_id": "a"})),
                patch("rag_kb.api.retrieval.record_audit_log", side_effect=_slow_audit),
                patch("rag_kb.api.retrieval._run_shielded", side_effect=_short_shielded),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-slow")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=slow_rel),
            ):
                slow_results = await asyncio.gather(*(_consume_slow_audit(i) for i in range(7)))
            assert len(slow_results) == 7
            assert all(any("event: done" in c for c in chunks) for chunks in slow_results)
            assert slow_rel.await_count == 7

            # 5h-6. 超时清理 200ms 等待期取消不得被吞掉，且子任务清理异常由回调回收并脱敏
            cleanup_started = asyncio.Event()
            release_cleanup = asyncio.Event()
            loop_exc_records: List[Dict[str, Any]] = []
            cur_loop = asyncio.get_running_loop()
            orig_handler = cur_loop.get_exception_handler()
            cur_loop.set_exception_handler(lambda _lp, ctx: loop_exc_records.append(ctx))

            async def _hanging_cleanup_raises():
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    cleanup_started.set()
                    await release_cleanup.wait()
                    raise RuntimeError("CLEANUP_SENTINEL_777")

            import logging as _logging
            log_records: List[str] = []

            class _ListHandler(_logging.Handler):
                def emit(self, record):
                    log_records.append(record.getMessage())

            lh = _ListHandler()
            ret_logger = _logging.getLogger("rag_kb.api.retrieval")
            ret_logger.addHandler(lh)
            try:
                shield_task = asyncio.create_task(orig_shielded(_hanging_cleanup_raises(), timeout=0.05))
                await asyncio.wait_for(cleanup_started.wait(), timeout=2.0)
                shield_task.cancel()
                await asyncio.sleep(0.02)
                release_cleanup.set()
                was_cancelled = await asyncio.wait_for(shield_task, timeout=2.0)
                await asyncio.sleep(0.02)
            finally:
                ret_logger.removeHandler(lh)
                cur_loop.set_exception_handler(orig_handler)

            assert was_cancelled is True
            assert not any("never retrieved" in str(r) for r in loop_exc_records)
            assert all("CLEANUP_SENTINEL_777" not in msg for msg in log_records)
            assert any("RuntimeError" in msg for msg in log_records)

            # 5i. 旧 append_message/add_message 已移除；同新会话 UUID 并发 append_turn 重试避免 IntegrityError 且保持时间严格递增，已有空会话首轮更新标题并剥离 raw_oss_url
            assert not hasattr(chat_store, "append_message")
            assert not hasattr(chat_store, "add_message")
            res_pair = await asyncio.gather(
                chat_store.append_turn(sess_concurrent, user_content="并发Q1", assistant_content="并发A1", source_doc_ids=[], tenant_id=t_id, user_id=uid),
                chat_store.append_turn(sess_concurrent, user_content="并发Q2", assistant_content="并发A2", source_doc_ids=[], tenant_id=t_id, user_id=uid),
            )
            assert all(r is not None for r in res_pair)
            msgs_conc = await chat_store.get_messages(sess_concurrent)
            assert len(msgs_conc) == 4
            timestamps = [m["created_at"] for m in msgs_conc]
            assert timestamps == sorted(timestamps) and len(set(timestamps)) == 4
            empty_sess = (await chat_store.create_session(tenant_id=t_id, user_id=uid, title="新会话"))["id"]
            try:
                await chat_store.append_turn(
                    empty_sess, user_content="首轮提问自动标题", assistant_content="首轮回答",
                    citations=[{"document_id": "d1", "raw_oss_url": "https://secret.invalid/oss"}],
                    source_doc_ids=[], tenant_id=t_id, user_id=uid,
                )
                updated_sess = await chat_store.get_session(empty_sess, tenant_id=t_id, user_id=uid)
                assert updated_sess is not None and updated_sess["title"] == "首轮提问自动标题"
                em_msgs = await chat_store.get_messages(empty_sess)
                assert len(em_msgs) == 2 and "raw_oss_url" not in str(em_msgs[1]["citations"])
            finally:
                async with AsyncSessionLocal() as db:
                    await db.execute(delete(ChatSession).where(ChatSession.id == uuid.UUID(empty_sess)))
                    await db.commit()

            # 5j. 挂载真实 TraceLoggingMiddleware 与直调无中间件 ASGI 响应：
            # 正常完成、正文后断开（含 ABORTED 审计校验）、响应头极早断开均严格释放槽位 1 次，且仅放行 ConnectionResetError
            from rag_kb.core.logging.middleware import TraceLoggingMiddleware

            mw_app = FastAPI()
            mw_app.add_middleware(TraceLoggingMiddleware)
            mw_app.include_router(retrieval_router, prefix="/api/v1")

            def _is_only_connection_reset(exc: BaseException) -> bool:
                if isinstance(exc, ConnectionResetError):
                    return True
                if isinstance(exc, BaseExceptionGroup):
                    return bool(exc.exceptions) and all(_is_only_connection_reset(sub) for sub in exc.exceptions)
                return False

            async def _run_sse_case(target_app: FastAPI, disconnect_mode: str, conv_id: str) -> Tuple[int, str, bool]:
                body_bytes = json.dumps({"query": f"断连测试-{disconnect_mode}", "conversation_id": conv_id}).encode("utf-8")
                req_sent = False
                disconnected = asyncio.Event()
                status_val = 0
                buf = ""
                saw_disconnect_err = False

                async def _receive() -> Dict[str, Any]:
                    nonlocal req_sent
                    if not req_sent:
                        req_sent = True
                        return {"type": "http.request", "body": body_bytes, "more_body": False}
                    await disconnected.wait()
                    return {"type": "http.disconnect"}

                async def _send(message: Dict[str, Any]) -> None:
                    nonlocal status_val, buf
                    if message["type"] == "http.response.start":
                        status_val = int(message["status"])
                        if disconnect_mode == "header_disconnect":
                            disconnected.set()
                            raise ConnectionResetError("client closed during response headers")
                        return
                    if message["type"] == "http.response.body":
                        chunk = message.get("body", b"").decode("utf-8", errors="replace")
                        buf += chunk
                        if disconnect_mode == "body_disconnect" and "event: message" in buf:
                            disconnected.set()
                            raise ConnectionResetError("client closed after first body chunk")

                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.3"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": "/api/v1/retrieval/chat",
                    "raw_path": b"/api/v1/retrieval/chat",
                    "query_string": b"",
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"authorization", f"Bearer {tok}".encode("utf-8")),
                    ],
                    "server": ("test", 80),
                    "client": ("127.0.0.1", 12345),
                }
                try:
                    await target_app(scope, _receive, _send)
                except BaseException as exc:
                    if not _is_only_connection_reset(exc):
                        raise
                    saw_disconnect_err = True
                return status_val, buf, saw_disconnect_err

            for target_app, mode, conv_id in (
                (mw_app, "normal", sess_ok),
                (mw_app, "body_disconnect", sess_mw_body),
                (mw_app, "header_disconnect", sess_ok),
                (app, "header_disconnect", sess_ok),
            ):
                rel_mw = AsyncMock()
                with (
                    patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                    patch("rag_kb.api.retrieval.stream_answer", side_effect=_ok_stream),
                    patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value=f"slot-{mode}")),
                    patch("rag_kb.api.retrieval.release_chat_stream_slot", new=rel_mw),
                ):
                    st_mw, raw_mw, disc_err = await _run_sse_case(target_app, mode, conv_id)
                assert rel_mw.await_count == 1, f"{mode} 槽位释放次数异常: {rel_mw.await_count}"
                if mode == "normal":
                    assert st_mw == 200 and not disc_err and "event: done" in raw_mw
                else:
                    assert disc_err is True
            async with AsyncSessionLocal() as db:
                mw_ab_row = (await db.execute(
                    select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sess_mw_body).order_by(AuditLog.created_at.desc()).limit(1)
                )).scalar_one()
                assert mw_ab_row.status == "ABORTED" and mw_ab_row.details.get("partial_answer_length") == len("完整回答内容")

            # 5j-2. 释放并发槽位期间收到外部 Task.cancel()：必须完成释放且不得吞掉取消
            rel_started = asyncio.Event()
            rel_allow_finish = asyncio.Event()
            rel_completed = asyncio.Event()

            async def _slow_release(*_args, **_kwargs):
                rel_started.set()
                await rel_allow_finish.wait()
                rel_completed.set()

            rel_cancel_mock = AsyncMock(side_effect=_slow_release)

            async def _run_cancel_during_release():
                with (
                    patch("rag_kb.api.retrieval.authenticate_bearer_header", new=AsyncMock(return_value=viewer_ctx)),
                    patch("rag_kb.api.retrieval.enforce_user_rate_limit", new=AsyncMock()),
                    patch("rag_kb.api.retrieval.validate_requested_kb_ids", new=AsyncMock(return_value=None)),
                    patch("rag_kb.api.retrieval.get_session_auth_error", new=AsyncMock(return_value=None)),
                    patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                    patch("rag_kb.api.retrieval.stream_answer", side_effect=_ok_stream),
                    patch("rag_kb.api.retrieval.chat_store.append_turn", new=AsyncMock(return_value={"user_message_id": "u", "assistant_message_id": "a"})),
                    patch("rag_kb.api.retrieval.record_audit_log", new=AsyncMock()),
                    patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-rel-cancel")),
                    patch("rag_kb.api.retrieval.release_chat_stream_slot", new=rel_cancel_mock),
                ):
                    resp_rc = await chat_endpoint(
                        httpx.Request("POST", "http://test/api/v1/retrieval/chat"),
                        ChatQueryRequest(query="释放期取消", conversation_id=sess_ok),
                        authorization="Bearer test",  # type: ignore[arg-type]
                    )
                    async for _ in resp_rc.body_iterator:
                        pass

            rc_task = asyncio.create_task(_run_cancel_during_release())
            await asyncio.wait_for(rel_started.wait(), timeout=3.0)
            rc_task.cancel()
            await asyncio.sleep(0.02)
            rel_allow_finish.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(rc_task, timeout=3.0)
            assert rc_task.cancelled() is True
            assert rel_completed.is_set() and rel_cancel_mock.await_count == 1

            # 5k. 流中途权限撤销：aborted_chars 精确等于已下发正文字符数（不含 reasoning）
            auth_calls = 0

            async def _revoke_on_fourth(*_args, **_kwargs):
                nonlocal auth_calls
                auth_calls += 1
                return "auth_revoked" if auth_calls >= 3 else None

            async def _chunked_stream_for_revoke(*_args, **_kwargs):
                yield ("reasoning", "思考过程不计入")
                yield ("message", "第一段")
                yield ("message", "第二段")
                yield ("message", "第三段")
                await asyncio.sleep(0.85)
                yield ("message", "第四段")

            rel_rev = AsyncMock()
            with (
                patch("rag_kb.api.retrieval.get_retrieval_graph", return_value=_FakeRetrievalGraph()),
                patch("rag_kb.api.retrieval.get_session_auth_error", side_effect=_revoke_on_fourth),
                patch("rag_kb.api.retrieval.stream_answer", side_effect=_chunked_stream_for_revoke),
                patch("rag_kb.api.retrieval.acquire_chat_stream_slot", new=AsyncMock(return_value="slot-rev-chars")),
                patch("rag_kb.api.retrieval.release_chat_stream_slot", new=rel_rev),
            ):
                st_rev, frames_rev = await _stream_asgi_sse(
                    app, "POST", "/api/v1/retrieval/chat", headers,
                    json_body={"query": "流中途撤权字符数", "conversation_id": sess_revoked},
                    stop_events=("auth_revoked", "done", "error"),
                )
            assert st_rev == 200 and rel_rev.await_count == 1
            assert frames_rev[-1]["event"] == "auth_revoked"
            assert all("第四段" not in str(f["data"]) for f in frames_rev)
            async with AsyncSessionLocal() as db:
                rev_row = (await db.execute(
                    select(AuditLog).where(AuditLog.action == "RETRIEVAL_CHAT", AuditLog.resource_id == sess_revoked).order_by(AuditLog.created_at.desc()).limit(1)
                )).scalar_one()
                assert rev_row.status == "REVOKED" and rev_row.details.get("aborted_chars") == 9
        finally:
            async with AsyncSessionLocal() as db:
                for sid_str in (sess_trunc, sess_ok, sess_fused, sess_del, sess_persist_fail, sess_blocked_fail, sess_http_err, sess_cancel, sess_aclose, sess_revoked, sess_mw_body, sess_concurrent, sess_foreign):
                    await db.execute(delete(ChatSession).where(ChatSession.id == uuid.UUID(sid_str)))
                await db.execute(delete(AuditLog).where(AuditLog.resource_id.in_([sess_trunc, sess_ok, sess_fused, sess_del, sess_persist_fail, sess_blocked_fail, sess_http_err, sess_cancel, sess_aclose, sess_revoked, sess_mw_body])))
                await db.commit()


# ==================== 4. SSE 入库完成事件防丢失与收敛 ====================


@pytest.mark.asyncio
async def test_06_sse_pipeline_completed_not_dropped_and_idle_converges():
    async with _stage1_ephemeral_env() as env:
        t_id, dept_id, dept_path = env["tenant_id"], env["dept_id"], env["dept_path"]
        kb_id, uid, tok = env["kb_id"], env["user_id"], env["token"]
        headers = {"Authorization": f"Bearer {tok}"}
        app = _build_sse_test_app()
        worker_b = IngestPipelineManager()

        doc_trail_id = uuid.uuid4()
        doc_popup_filter_id = uuid.uuid4()
        doc_queued_done_id = uuid.uuid4()
        doc_nonqueued_race_id = uuid.uuid4()
        doc_deleted_race_id = uuid.uuid4()
        doc_idle_id = uuid.uuid4()
        doc_order_id = uuid.uuid4()
        doc_v1_old_id = uuid.uuid4()
        base_steps = get_default_state(doc_id=str(doc_trail_id), file_name="t.md")["steps"]

        async with AsyncSessionLocal() as db:
            for did, title, status_val in (
                (doc_trail_id, "trail.md", "active"),
                (doc_popup_filter_id, "popup.md", "active"),
                (doc_queued_done_id, "qdone.md", "active"),
                (doc_nonqueued_race_id, "nonq.md", "running"),
                (doc_deleted_race_id, "del.md", "running"),
                (doc_idle_id, "idle.md", "running"),
                (doc_order_id, "order.md", "running"),
                (doc_v1_old_id, "order_v1.md", "active"),
            ):
                db.add(Document(
                    id=did, tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                    title=title, file_hash=f"ht1_{did.hex}", raw_oss_url="https://oss.invalid/t1.md",
                    department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                    overall_status=status_val, current_step_index=11 if status_val == "active" else 1,
                    pipeline_steps=base_steps, is_active=(status_val == "active"),
                ))
            await db.commit()

        try:
            # 6a. 同批 [pipeline_completed(2), step_progress(3)]：不丢终态、游标严格单调不回退、终态取最大 id
            await worker_b.broadcast(str(doc_trail_id), "pipeline_queued", {"doc_id": str(doc_trail_id), "from_step": 1})
            await worker_b.broadcast(str(doc_trail_id), "pipeline_completed", {"doc_id": str(doc_trail_id), "status": "completed"})
            await worker_b.broadcast(str(doc_trail_id), "step_progress", {"step": 11, "status": "completed"})
            st, frames = await _stream_asgi_sse(
                app, "GET", f"/api/v1/documents/{doc_trail_id}/events", {**headers, "Last-Event-ID": "0"},
            )
            st2, frames2 = await _stream_asgi_sse(
                app, "GET", f"/api/v1/documents/{doc_trail_id}/events?last_event_id=1", headers,
            )
            assert st == 200 and frames[0]["event"] == "initial_state"
            assert st2 == 200
            evt_names2 = [f["event"] for f in frames2]
            assert evt_names2 == ["step_progress", "pipeline_completed"]
            assert frames2[0]["id"] is None and frames2[1]["id"] == 3
            ids2 = [f["id"] for f in frames2 if f["id"] is not None]
            assert ids2 == sorted(ids2)

            # 6a2. 尾随非 step_progress 事件（如 review_required/duplicate_warning）不得绕过过滤补发
            await worker_b.broadcast(str(doc_popup_filter_id), "pipeline_queued", {"doc_id": str(doc_popup_filter_id), "from_step": 1})
            await worker_b.broadcast(str(doc_popup_filter_id), "pipeline_completed", {"doc_id": str(doc_popup_filter_id), "status": "completed"})
            await worker_b.broadcast(str(doc_popup_filter_id), "review_required", {"doc_id": str(doc_popup_filter_id)})
            await worker_b.broadcast(str(doc_popup_filter_id), "duplicate_warning", {"doc_id": str(doc_popup_filter_id)})
            st_pf, frames_pf = await _stream_asgi_sse(
                app, "GET", f"/api/v1/documents/{doc_popup_filter_id}/events?last_event_id=1", headers,
            )
            assert st_pf == 200
            assert [f["event"] for f in frames_pf] == ["pipeline_completed"]
            assert frames_pf[0]["id"] == 4

            # 6b. 重连 started_with_queued=True 且 DB 已 active（无终态事件）-> 下发终态 initial_state 后关闭，不静默断流
            await worker_b.broadcast(str(doc_queued_done_id), "step_progress", {"step": 1, "status": "completed"})
            await worker_b.broadcast(str(doc_queued_done_id), "pipeline_queued", {"doc_id": str(doc_queued_done_id), "from_step": 1})
            await worker_b.broadcast(str(doc_queued_done_id), "step_progress", {"step": 2, "status": "completed"})
            st_q, frames_q = await _stream_asgi_sse(
                app, "GET", f"/api/v1/documents/{doc_queued_done_id}/events?last_event_id=1", headers,
            )
            assert st_q == 200
            assert frames_q[-1]["event"] == "initial_state"
            assert frames_q[-1]["data"]["overall_status"] == "completed"

            # 6b2. not started_with_queued 重连：首次快照看到 running 后 DB 翻为 active，关闭前必须补发终态 initial_state
            await worker_b.broadcast(str(doc_nonqueued_race_id), "step_progress", {"step": 1, "status": "completed"})
            await worker_b.broadcast(str(doc_nonqueued_race_id), "step_progress", {"step": 2, "status": "completed"})
            from rag_kb.services.mcp import server as mcp_server_mod
            real_snap_fn = mcp_server_mod.build_core_document_status_snapshot
            snap_calls = 0

            async def _snap_then_flip(*args, **kwargs):
                nonlocal snap_calls
                snap_calls += 1
                snap = await real_snap_fn(*args, **kwargs)
                if snap_calls == 1:
                    async with AsyncSessionLocal() as flip_db:
                        d_race = await flip_db.get(Document, doc_nonqueued_race_id)
                        d_race.overall_status = "active"
                        d_race.is_active = True
                        await flip_db.commit()
                return snap

            with patch("rag_kb.services.mcp.server.build_core_document_status_snapshot", side_effect=_snap_then_flip):
                st_nq, frames_nq = await _stream_asgi_sse(
                    app, "GET", f"/api/v1/documents/{doc_nonqueued_race_id}/events?last_event_id=1", headers,
                    timeout=6.0,
                )
            assert st_nq == 200 and snap_calls >= 2
            assert frames_nq[-1]["event"] == "initial_state"
            assert frames_nq[-1]["data"]["overall_status"] == "completed"

            # 6b3. 文档已删除后，不得再向订阅者放行过期 pipeline_completed 终态事件
            await worker_b.broadcast(str(doc_deleted_race_id), "pipeline_queued", {"doc_id": str(doc_deleted_race_id), "from_step": 1})
            async def _delete_doc_on_poll(*args, **kwargs):
                async with AsyncSessionLocal() as del_db:
                    await del_db.execute(delete(Document).where(Document.id == doc_deleted_race_id))
                    await del_db.commit()
                return (None, 2, False, [{"id": 2, "event": "pipeline_completed", "data": {"doc_id": str(doc_deleted_race_id), "status": "completed"}}])

            del_ready = asyncio.Event()
            orig_poll = pipeline_manager.poll_events_async
            poll_count = 0

            async def _poll_inject_deleted(did, since_id, expected_epoch=None):
                nonlocal poll_count
                if did == str(doc_deleted_race_id) and since_id >= 1:
                    poll_count += 1
                    if poll_count == 1:
                        return await _delete_doc_on_poll()
                return await orig_poll(did, since_id, expected_epoch=expected_epoch)

            with patch.object(pipeline_manager, "poll_events_async", side_effect=_poll_inject_deleted):
                st_del_evt, frames_del_evt = await _stream_asgi_sse(
                    app, "GET", f"/api/v1/documents/{doc_deleted_race_id}/events?last_event_id=0", headers,
                    on_frame=lambda f: del_ready.set(),
                    timeout=6.0,
                )
            assert st_del_evt == 200
            assert "pipeline_completed" not in [f["event"] for f in frames_del_evt]

            # 6c. 空闲流 DB 变为 active 但无 Redis 广播 -> 自动下发终态 initial_state 收敛关闭
            ready = asyncio.Event()

            async def _flip_db_active():
                await asyncio.wait_for(ready.wait(), timeout=5.0)
                await asyncio.sleep(0.2)
                async with AsyncSessionLocal() as db:
                    d = await db.get(Document, doc_idle_id)
                    d.overall_status = "active"
                    d.is_active = True
                    await db.commit()

            flip_task = asyncio.create_task(_flip_db_active())
            st_i, frames_i = await _stream_asgi_sse(
                app, "GET", f"/api/v1/documents/{doc_idle_id}/events", headers,
                on_frame=lambda f: ready.set() if f["event"] == "initial_state" else None,
                timeout=8.0,
            )
            await flip_task
            assert st_i == 200
            assert frames_i[-1]["event"] == "initial_state"
            assert frames_i[-1]["data"]["overall_status"] == "completed"

            # 6d. 真实调用 update_service.ingest_document_with_chunks(pipeline_steps=...) 同事务固化全部步骤 + v2 版本同步
            real_steps = get_default_state(doc_id=str(doc_order_id), file_name="order_v2.md")["steps"]
            for i in range(10):
                if i != 6:
                    real_steps[i]["status"] = "completed"
            vec1024 = [0.01] * 1024
            raw_chunk = RawChunkData(
                chunk_index=0, chunk_label="sec_0", content="任务一回归测试内容",
                is_code=False, is_table=False, table_html=None, page_idx=0, bbox=[], breadcrumb=["t"], asset_url=None,
            )
            async with AsyncSessionLocal() as db:
                await update_service.ingest_document_with_chunks(
                    session=db, doc_id=doc_order_id, file_name="order_v2.md", file_hash=f"ht2_{doc_order_id.hex}",
                    raw_oss_url="https://oss.invalid/t2.md", enhanced_md_oss_url=None,
                    department_id=dept_id, department_path=dept_path, category="技术规范", tags=[],
                    title_embedding=vec1024, chunks=[raw_chunk], dense_embeddings=[vec1024],
                    sparse_vectors=[{"t": 1.0}],
                    tenant_id=t_id, kb_id=kb_id, classification_level=2, created_by=str(uid),
                    uploader_clearance=2, target_version=2, old_doc_id=doc_v1_old_id, expected_old_version=1,
                    pipeline_steps=real_steps,
                )

            async with AsyncSessionLocal() as db:
                d_old = await db.get(Document, doc_v1_old_id)
                d_ord = await db.get(Document, doc_order_id)
                assert d_old.overall_status == "archived" and d_old.is_active is False
                assert d_ord.overall_status == "active" and d_ord.is_active is True
                assert d_ord.current_step_index == 11 and d_ord.version == 2
                assert d_ord.pipeline_steps[0]["status"] == "completed"
                assert d_ord.pipeline_steps[6]["status"] == "skipped"
                assert d_ord.pipeline_steps[9]["status"] == "completed"
                assert d_ord.pipeline_steps[10]["status"] == "completed"

            # 6d2. 真实 _stream_graph_and_merge + _finalize_post_graph_state（无自定义完成帧且 values 带旧 version=1 与 waiting 第 7 步）
            class _FakeStaleValuesGraph:
                async def astream(self, st_in, config=None, stream_mode=None):
                    stale_steps = get_default_state(doc_id=str(doc_order_id), file_name="order_v2.md")["steps"]
                    for i in range(10):
                        if i != 6:
                            stale_steps[i]["status"] = "completed"
                    stale_steps[10]["status"] = "completed"
                    yield ("values", {
                        **st_in,
                        "kb_id": "stale-kb-id",
                        "classification_level": 1,
                        "version": 1,
                        "overall_status": IngestStatus.COMPLETED.value,
                        "current_step_index": 11,
                        "raw_chunks": [raw_chunk],
                        "steps": stale_steps,
                    })

            st_in = get_default_state(
                doc_id=str(doc_order_id), file_name="order_v2.md", department=dept_path,
                tenant_id=t_id, kb_id=str(kb_id), classification_level=2, uploader_clearance=2,
            )
            pipeline_manager.register_pipeline(str(doc_order_id), st_in)
            with patch("rag_kb.services.pipeline.ingest_queue.get_ingest_graph", return_value=_FakeStaleValuesGraph()):
                merged_st, deferred = await ingest_queue_service._stream_graph_and_merge(str(doc_order_id), st_in, st_in)
                await ingest_queue_service._finalize_post_graph_state(str(doc_order_id), merged_st)
            assert deferred is not None and deferred[0] == "pipeline_completed"
            assert deferred[1]["version"] == 2
            assert deferred[1]["kb_id"] == str(kb_id)
            assert deferred[1]["classification_level"] == 2
            async with AsyncSessionLocal() as db:
                d_after = await db.get(Document, doc_order_id)
                assert d_after.pipeline_steps[6]["status"] == "skipped"
                assert d_after.pipeline_steps[10]["status"] == "completed"

            # 6d3. 已 active 文档即使收到第 11 步为 running、第 7 步为 failed 的旧快照，也不得覆盖回 running 或残留错误
            stale_running_steps = [dict(s) for s in d_after.pipeline_steps]
            stale_running_steps[6]["status"] = "failed"
            stale_running_steps[6]["error"] = "stale err"
            stale_running_steps[10]["status"] = "running"
            await ingest_queue_service._sync_db_pipeline_state(str(doc_order_id), "active", 11, stale_running_steps)
            async with AsyncSessionLocal() as db:
                d_guarded = await db.get(Document, doc_order_id)
                assert d_guarded.pipeline_steps[6]["status"] == "skipped"
                assert d_guarded.pipeline_steps[6]["error"] is None
                assert d_guarded.pipeline_steps[10]["status"] == "completed"
        finally:
            for did in (doc_trail_id, doc_popup_filter_id, doc_queued_done_id, doc_nonqueued_race_id, doc_deleted_race_id, doc_idle_id, doc_order_id, doc_v1_old_id):
                await pipeline_manager.remove_pipeline_async(str(did))
