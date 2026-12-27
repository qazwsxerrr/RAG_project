"""src/rag_kb/nodes/base.py —— 入库流水线所有节点的公共基类 BaseNode。"""

import logging
import time
from typing import Any, Optional
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphInterrupt
from langgraph.types import StreamWriter

from rag_kb.core.constants import IngestStatus
from rag_kb.core.logging import get_request_id
from rag_kb.graph.state import IngestState


class BaseNode:
    """入库流水线节点基类"""

    def __init__(self, step_index: int, name: str):
        self.step_index = step_index
        self.name = name
        self.logger = logging.getLogger(f"rag_kb.nodes.{name}")

    def _emit_step(
        self,
        state: IngestState,
        writer: Optional[StreamWriter],
        status: str,
        *,
        duration_ms: Optional[int] = None,
        error: Any = None,
        set_error: bool = False,
        detail: Optional[str] = None,
    ) -> None:
        idx = self.step_index - 1
        steps = state.get("steps", [])
        if 0 <= idx < len(steps):
            steps[idx]["status"] = status
            if duration_ms is not None:
                steps[idx]["duration_ms"] = duration_ms
            if set_error:
                steps[idx]["error"] = error
            if detail is not None:
                steps[idx]["detail"] = detail

        if writer and callable(writer):
            payload: dict[str, Any] = {"event": "step_progress", "step": self.step_index, "status": status}
            if duration_ms is not None:
                payload["duration_ms"] = duration_ms
            if set_error and error is not None:
                payload["error"] = error
            if detail is not None:
                payload["detail"] = detail
            writer(payload)

    async def __call__(
        self,
        state: IngestState,
        config: RunnableConfig = None,
        writer: StreamWriter = None,
    ) -> IngestState:
        """统一生命周期执行包装器（严格保持非 Optional 注解以保证 LangGraph 1.2 注入 config 与 writer）"""
        state["current_step_index"] = self.step_index
        state["current_step_name"] = self.name
        self._emit_step(state, writer, "running", error=None, set_error=True)

        req_id = get_request_id()
        self.logger.info(f"[{req_id}] ▶ [节点 {self.step_index}/11: {self.name}] 开始执行 (doc_id={state.get('doc_id')})...")
        t0 = time.perf_counter()

        try:
            result_state = await self.process(state, config=config, writer=writer)
            duration_ms = int((time.perf_counter() - t0) * 1000)

            if result_state.get("overall_status") == IngestStatus.DUPLICATE_WARNING.value:
                self._emit_step(
                    result_state, writer, IngestStatus.DUPLICATE_WARNING.value,
                    duration_ms=duration_ms, error=None, set_error=True, detail="命中同库相似文档，等待用户确认",
                )
                self.logger.info(f"[{req_id}] ⏸ [节点 {self.step_index}/11: {self.name}] 命中同库相似文档，耗时 {duration_ms}ms")
                return result_state

            self._emit_step(result_state, writer, "completed", duration_ms=duration_ms, error=None, set_error=True)
            self.logger.info(f"[{req_id}] ✔ [节点 {self.step_index}/11: {self.name}] 执行完成，耗时 {duration_ms}ms")
            return result_state

        except GraphInterrupt:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            self._emit_step(state, writer, "pending_review", duration_ms=duration_ms)
            self.logger.info(f"[{req_id}] ⏸ [节点 {self.step_index}/11: {self.name}] 触发人工审核挂起 (GraphInterrupt)")
            raise

        except Exception as e:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            err_msg = str(e)
            self.logger.error(f"[{req_id}] ✖ [节点 {self.step_index}/11: {self.name}] 执行异常: {err_msg}", exc_info=True)
            state.update({"error": err_msg, "overall_status": IngestStatus.FAILED.value, "failed_step": self.step_index})
            self._emit_step(state, writer, "failed", duration_ms=duration_ms, error=err_msg, set_error=True)
            return state

    async def process(
        self,
        state: IngestState,
        config: Optional[RunnableConfig] = None,
        writer: Optional[StreamWriter] = None,
    ) -> IngestState:
        """具体节点业务逻辑，由各子类继承实现"""
        raise NotImplementedError
