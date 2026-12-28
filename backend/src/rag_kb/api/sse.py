"""src/rag_kb/api/sse.py —— SSE 跨进程推流管理器、快照构造单一事实源与 Checkpoint 恢复工具。"""

import asyncio, json, logging, uuid
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.api.schemas import PipelineSnapshotResponse, PipelineStepStatus, ReviewItem
from rag_kb.core.authz import EffectiveAuthzContext, assert_doc_access
from rag_kb.core.config import settings
from rag_kb.core.constants import IngestStatus, STEP_NAMES
from rag_kb.core.redis_client import get_redis_client
from rag_kb.db.models import Document, KnowledgeBase
from rag_kb.graph.state import IngestState

logger = logging.getLogger(__name__)
_SSE_REDIS_TTL_SECONDS = 86400
_SSE_HISTORY_MAX_LEN = 200
_SSE_APPEND_LUA = """
local epoch = redis.call('GET', KEYS[1])
local seq_exists = redis.call('EXISTS', KEYS[2])
if not epoch or seq_exists == 0 then
  epoch = ARGV[4]
  redis.call('DEL', KEYS[2], KEYS[3])
  redis.call('SET', KEYS[1], epoch, 'EX', tonumber(ARGV[2]))
else
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
local id = redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[2]))
local pkt = '{"id":' .. id .. ',' .. string.sub(ARGV[1], 2)
redis.call('RPUSH', KEYS[3], pkt)
redis.call('LTRIM', KEYS[3], -tonumber(ARGV[3]), -1)
redis.call('EXPIRE', KEYS[3], tonumber(ARGV[2]))
return {epoch, id}
"""
_RUNNING_REPLAY_EVENTS = frozenset({"pipeline_queued", "step_progress", "review_completed", "pipeline_resumed"})
COMPLETED_STATUSES = frozenset({IngestStatus.COMPLETED.value, "completed", "active"})
TERMINAL_DB_STATUSES = frozenset({
    IngestStatus.COMPLETED.value, IngestStatus.FAILED.value, "completed", "failed", "cancelled", "archived", "active",
})
# 仅压缩 completed/active/cancelled/archived，严禁复用含 failed 的 TERMINAL_DB_STATUSES，以保留失败重试与挂起审核/防重现场
COMPACTABLE_STATUSES = frozenset({IngestStatus.COMPLETED.value, "completed", "active", "cancelled", "archived"})
TERMINAL_SSE_EVENTS = frozenset({"pipeline_completed", "pipeline_failed", "pipeline_cancelled"})
EVENT_TO_TERMINAL_STATUS = {
    "pipeline_completed": IngestStatus.COMPLETED.value,
    "pipeline_cancelled": "cancelled",
    "pipeline_failed": IngestStatus.FAILED.value,
}
_TERMINAL_STATUSES = TERMINAL_DB_STATUSES
_COMPACTABLE_STATUSES = COMPACTABLE_STATUSES


def is_completed_status(status: Any) -> bool:
    return str(status or "") in COMPLETED_STATUSES


def is_terminal_status(status: Any) -> bool:
    return str(status or "") in TERMINAL_DB_STATUSES


def finalize_completed_steps(
    steps: Sequence[Any],
    *,
    existing_steps: Optional[Sequence[Any]] = None,
    was_human_reviewed: bool = False,
) -> List[Any]:
    """固化已完成流水线步骤：剥离 _pending_resume、保护第 7 步跳过/完成态并置第 11 步完成。"""
    out = _strip_pending_resume_steps(steps)
    n_steps = len(STEP_NAMES)
    if len(out) != n_steps:
        return out
    has_existing = existing_steps is not None and len(existing_steps) == n_steps
    if isinstance(out[6], dict):
        if has_existing and isinstance(existing_steps[6], dict) and existing_steps[6].get("status") in ("skipped", "completed"):  # type: ignore[index]
            if out[6].get("status") not in ("skipped", "completed"):
                out[6]["status"] = existing_steps[6]["status"]  # type: ignore[index]
                out[6]["error"] = None
        elif not has_existing and not was_human_reviewed and out[6].get("status") == "waiting":
            out[6]["status"] = "skipped"
    if isinstance(out[10], dict):
        out[10]["status"] = "completed"
        out[10]["error"] = None
    return out
_COMPACT_SUMMARY_KEYS = frozenset({
    "doc_id", "tenant_id", "kb_id", "kb_name", "classification_level",
    "created_by", "uploader_clearance", "file_name", "file_hash",
    "raw_oss_url", "enhanced_md_oss_url", "department", "category", "tags",
    "skip_review", "overall_status", "current_step_index", "current_step_name",
    "steps", "error", "failed_step", "version", "chunk_count",
})


def compact_terminal_state(state: Dict[str, Any]) -> Dict[str, Any]:
    """将 completed/active/cancelled 状态压缩为轻量摘要字典，释放向量/切片/Markdown 等大对象。"""
    raw_chunks = state.get("raw_chunks")
    chunk_count = len(raw_chunks) if isinstance(raw_chunks, list) else int(state.get("chunk_count") or 0)
    summary: Dict[str, Any] = {}
    for key in _COMPACT_SUMMARY_KEYS:
        if key not in state:
            continue
        val = state[key]
        if key == "steps" and isinstance(val, list):
            summary[key] = _copy_steps(val)
        elif key == "tags" and isinstance(val, list):
            summary[key] = list(val)
        else:
            summary[key] = val
    summary["chunk_count"] = chunk_count
    return summary

def _clamp_step(val: Any) -> int:
    return max(1, min(len(STEP_NAMES), int(val or 1)))

def _default_steps() -> List[Dict[str, Any]]:
    return [{"step_index": i + 1, "name": n, "status": "waiting", "duration_ms": 0, "error": None} for i, n in enumerate(STEP_NAMES)]

def _strip_pending_resume_steps(raw_steps: Sequence[Any]) -> List[Any]:
    return [{k: v for k, v in s.items() if k != "_pending_resume"} if isinstance(s, dict) else s for s in raw_steps]

def _has_full_steps(raw: Any) -> bool:
    return isinstance(raw, list) and len(raw) == len(STEP_NAMES)

def _copy_steps(steps: Sequence[Any]) -> List[Any]:
    return [dict(s) if isinstance(s, dict) else s for s in steps]

def _sync_doc_meta(target: Dict[str, Any], doc: Document, kb: KnowledgeBase) -> None:
    target.update({"tenant_id": doc.tenant_id, "kb_id": str(kb.id), "kb_name": kb.name, "classification_level": int(doc.classification_level)})

def format_sse(event: str, data: Any, event_id: Optional[int] = None) -> str:
    """格式化标准 SSE 协议帧"""
    lines = [f"id: {event_id}"] if event_id is not None else []
    payload = json.dumps(data, default=str, ensure_ascii=False) if isinstance(data, (dict, list)) else str(data)
    lines.extend((f"event: {event}", f"data: {payload}"))
    return "\n".join(lines) + "\n\n"

def _normalize_review_items(doc_id: str, raw_reviews: Optional[Sequence[Any]]) -> List[ReviewItem]:
    items: List[ReviewItem] = []
    for r in raw_reviews or ():
        if isinstance(r, ReviewItem):
            items.append(r)
        elif isinstance(r, dict):
            items.append(ReviewItem(**r))
        elif hasattr(r, "item_key"):
            items.append(ReviewItem(
                item_id=r.item_key, doc_id=str(getattr(r, "document_id", doc_id)), type=r.type, title=r.title,
                page_idx=r.page_idx, display_page=r.display_page, line_number=r.line_number,
                asset_url=f"/api/v1/documents/{doc_id}/review-items/{r.item_key}/asset" if r.asset_url else "",
                raw_content=r.raw_content, vlm_description=r.vlm_description,
                user_description=r.user_description, remark=r.remark, status=r.status,
            ))
    return items

def build_pipeline_snapshot(
    *, doc_id: str, file_name: str, overall_status: str, current_step_index: int = 1,
    current_step_name: Optional[str] = None, raw_steps: Optional[Sequence[Dict[str, Any]]] = None,
    pending_reviews: Optional[Sequence[Any]] = None, dedup_res: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None, kb_id: Optional[str] = None, kb_name: Optional[str] = None,
    kb_full_path: Optional[str] = None, classification_level: Optional[int] = None,
) -> PipelineSnapshotResponse:
    """统一流水线状态快照构造单一事实源（供内存态与 DB/Checkpointer 恢复态共用）"""
    reviews = _normalize_review_items(doc_id, pending_reviews)
    is_completed = is_completed_status(overall_status)
    norm_status = IngestStatus.COMPLETED.value if overall_status == "active" else overall_status
    eff_step_idx = len(STEP_NAMES) if overall_status == "active" else _clamp_step(current_step_index)
    eff_step_name = STEP_NAMES[eff_step_idx - 1] if (overall_status == "active" or not current_step_name) else current_step_name
    was_human_reviewed = any(r.status in ("approved", "modified") for r in reviews)
    skipped_detail_text = "已跳过人工审核" if reviews else "无图表项，无需审核"

    step_statuses: List[PipelineStepStatus] = []
    if raw_steps and isinstance(raw_steps, (list, tuple)) and len(raw_steps) == len(STEP_NAMES):
        step6_done = isinstance(raw_steps[5], dict) and raw_steps[5].get("status") == "completed"
        for i, s in enumerate(raw_steps):
            raw_st, detail_val = s.get("status", "waiting"), s.get("detail")
            if i == 6 and not was_human_reviewed:
                if raw_st == "waiting" and (is_completed or (step6_done and eff_step_idx >= 8)):
                    raw_st, detail_val = "skipped", skipped_detail_text
                elif raw_st == "skipped" and reviews:
                    detail_val = "已跳过人工审核"
            step_statuses.append(PipelineStepStatus(
                step_index=s.get("step_index", i + 1), name=s.get("name", STEP_NAMES[i]), status=raw_st,
                duration_ms=int(s.get("duration_ms") or 0), error=s.get("error"), detail=detail_val,
            ))
    else:
        for i, name in enumerate(STEP_NAMES):
            st_val = ("skipped" if (i == 6 and not was_human_reviewed) else "completed") if is_completed else "waiting"
            step_statuses.append(PipelineStepStatus(
                step_index=i + 1, name=name, status=st_val, duration_ms=0, detail=skipped_detail_text if st_val == "skipped" else None,
            ))

    is_dup = (bool(dedup_res.get("is_duplicate")) if dedup_res is not None else True) and norm_status == IngestStatus.DUPLICATE_WARNING.value
    matched_id = dedup_res.get("matched_doc_id") if dedup_res is not None else None
    top_error = error or next((s.error for s in step_statuses if s.error), None)
    return PipelineSnapshotResponse(
        doc_id=doc_id, file_name=file_name, kb_id=kb_id, kb_name=kb_name, kb_full_path=kb_full_path,
        classification_level=classification_level, overall_status=norm_status, current_step_index=eff_step_idx,
        current_step_name=eff_step_name, steps=step_statuses,
        requires_review=bool(reviews and norm_status == IngestStatus.REVIEW.value), pending_reviews=reviews,
        is_duplicate_warning=is_dup, matched_doc_id=matched_id, error=top_error,
    )

def _parse_positive_int(raw_val: Any) -> Optional[int]:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    try:
        val = int(raw_val)
    except (ValueError, TypeError):
        return None
    return val if val >= 1 else None

def apply_sse_event_to_state(state: Dict[str, Any], event_name: str, data: Dict[str, Any]) -> None:
    """将单条 SSE 事件折叠更新至流水线状态字典（供 broadcast 内存同步与运行中刷新重放共用）"""
    if not isinstance(state, dict) or not isinstance(data, dict):
        return
    if data.get("pending_reviews"):
        state["pending_reviews"] = data["pending_reviews"]
    if event_name == "step_progress":
        raw_step = data.get("step") if data.get("step") is not None else data.get("step_index")
        step_idx, step_st = _parse_positive_int(raw_step), data.get("status")
        if step_st in ("running", "completed") and state.get("overall_status") in (IngestStatus.QUEUED.value, IngestStatus.PENDING.value, "queued", "pending"):
            state["overall_status"] = "running"
        steps = state.get("steps")
        if step_idx is not None and isinstance(steps, list) and 1 <= step_idx <= len(steps):
            step_item = steps[step_idx - 1]
            if isinstance(step_item, dict):
                if step_st:
                    step_item["status"] = step_st
                if data.get("duration_ms") is not None:
                    step_item["duration_ms"] = data["duration_ms"]
                if "error" in data:
                    step_item["error"] = data["error"]
                if data.get("detail"):
                    step_item["detail"] = data["detail"]
            state["current_step_index"] = step_idx
            if 1 <= step_idx <= len(STEP_NAMES):
                state["current_step_name"] = STEP_NAMES[step_idx - 1]
    elif event_name == "pipeline_queued":
        state.update({"overall_status": IngestStatus.QUEUED.value, "error": None, "failed_step": None})
        from_step = _parse_positive_int(data.get("from_step"))
        if from_step is not None and from_step <= len(STEP_NAMES):
            state["current_step_index"], state["current_step_name"] = from_step, STEP_NAMES[from_step - 1]
            for idx, step_item in enumerate(state.get("steps") if isinstance(state.get("steps"), list) else ()):
                if isinstance(step_item, dict) and (int(step_item.get("step_index") or (idx + 1)) >= from_step or step_item.get("status") == "failed"):
                    step_item.update({"status": "waiting", "error": None, "duration_ms": 0})
    elif event_name == "review_required":
        state.update({"overall_status": IngestStatus.REVIEW.value, "current_step_index": 7, "current_step_name": STEP_NAMES[6]})
    elif event_name == "review_completed":
        state["overall_status"] = "running"
        steps = state.get("steps")
        if isinstance(steps, list) and len(steps) >= 7 and isinstance(steps[6], dict):
            steps[6]["status"] = "completed"
    elif event_name == "pipeline_resumed":
        state.update({"overall_status": "running", "error": None})
        from_step = _parse_positive_int(data.get("from_step"))
        if from_step is not None and from_step <= len(STEP_NAMES):
            state["current_step_index"], state["current_step_name"] = from_step, STEP_NAMES[from_step - 1]
    elif event_name == "duplicate_warning":
        state.update({"overall_status": IngestStatus.DUPLICATE_WARNING.value, "current_step_index": 11, "current_step_name": STEP_NAMES[10]})
    elif event_name == "pipeline_completed":
        state.update({"overall_status": IngestStatus.COMPLETED.value, "error": None})
    elif event_name == "pipeline_cancelled":
        state["overall_status"] = "cancelled"
    elif event_name == "pipeline_failed":
        state["overall_status"] = IngestStatus.FAILED.value
        if data.get("error"):
            state["error"] = data["error"]

def _dedupe_sorted_events(raw_events: Iterable[Any], parse_json: bool = False) -> List[Dict[str, Any]]:
    deduped: Dict[int, Dict[str, Any]] = {}
    for item in raw_events or ():
        try:
            evt = json.loads(item) if parse_json else item
            if isinstance(evt, dict) and "id" in evt:
                deduped[int(evt["id"])] = evt
        except Exception:
            continue
    return [deduped[k] for k in sorted(deduped)]

class IngestPipelineManager:
    """活跃流水线状态与跨进程 SSE 事件广播中心（内置已完成流水线 LRU 回收与 Redis 事件历史桥接）"""

    def __init__(self, max_completed_history: Optional[int] = None):
        self._subscribers: Dict[str, List[asyncio.Event]] = {}
        self._event_history: OrderedDict[str, List[Dict[str, Any]]] = OrderedDict()
        self._event_counters: Dict[str, int] = {}
        self._event_epochs: Dict[str, str] = {}
        self._local_fallback_mode: Dict[str, bool] = {}
        self._active_states: OrderedDict[str, IngestState] = OrderedDict()
        self._max_completed_history = (
            settings.PIPELINE_MEMORY_HISTORY_LIMIT
            if max_completed_history is None
            else max(0, int(max_completed_history))
        )

    @staticmethod
    def _epoch_key(doc_id: str) -> str:
        return f"rag:sse:epoch:{doc_id}"
    @staticmethod
    def _seq_key(doc_id: str) -> str:
        return f"rag:sse:seq:{doc_id}"
    @staticmethod
    def _events_key(doc_id: str) -> str:
        return f"rag:sse:events:{doc_id}"

    def _pop_local_doc(self, doc_id: str, wake: bool = False) -> None:
        for store in (self._active_states, self._event_history, self._event_counters, self._event_epochs, self._local_fallback_mode):
            store.pop(doc_id, None)
        subs = self._subscribers.pop(doc_id, [])
        if wake:
            for wake_evt in subs:
                wake_evt.set()

    def _evict_finished_if_needed(self):
        limit = max(0, int(self._max_completed_history))
        excess = len(self._active_states) - limit
        if excess > 0:
            to_remove = [
                did for did, st in self._active_states.items()
                if not self._subscribers.get(did) and st.get("overall_status") in _TERMINAL_STATUSES
            ][:excess]
            for did in to_remove:
                self._pop_local_doc(did, wake=False)

        # 同步限制无状态本地事件历史（如先淘汰状态后延迟广播，或跨进程仅广播未注册状态）
        hist_excess = len(self._event_history) - limit
        if hist_excess > 0:
            stateless_terminal: List[str] = []
            stateless_other: List[str] = []
            for did, hist in self._event_history.items():
                if self._subscribers.get(did) or did in self._active_states:
                    continue
                last_evt = hist[-1].get("event") if hist and isinstance(hist[-1], dict) else None
                if last_evt in TERMINAL_SSE_EVENTS or not hist:
                    stateless_terminal.append(did)
                else:
                    stateless_other.append(did)
            for did in (stateless_terminal + stateless_other)[:hist_excess]:
                self._pop_local_doc(did, wake=False)

        # 清理无状态且无历史的游标/世代残留键
        for meta_store in (self._event_counters, self._event_epochs, self._local_fallback_mode):
            meta_excess = len(meta_store) - limit
            if meta_excess <= 0:
                continue
            orphan_keys = [
                did for did in list(meta_store.keys())
                if did not in self._active_states and did not in self._event_history and not self._subscribers.get(did)
            ][:meta_excess]
            for did in orphan_keys:
                meta_store.pop(did, None)

    def register_pipeline(self, doc_id: str, initial_state: IngestState):
        initial_state["file_bytes"] = None
        self._active_states[doc_id] = initial_state
        self._active_states.move_to_end(doc_id)
        self._event_history.setdefault(doc_id, [])
        self._event_history.move_to_end(doc_id)
        self._event_counters.setdefault(doc_id, 0)
        self._subscribers.setdefault(doc_id, [])
        self._evict_finished_if_needed()

    def drop_state(self, doc_id: str) -> None:
        self._active_states.pop(doc_id, None)

    def remove_pipeline(self, doc_id: str) -> None:
        self._pop_local_doc(doc_id, wake=True)

    async def remove_pipeline_async(self, doc_id: str) -> None:
        self.remove_pipeline(doc_id)
        try:
            await get_redis_client().delete(self._epoch_key(doc_id), self._seq_key(doc_id), self._events_key(doc_id))
        except Exception as err:
            logger.debug("[SSE] Redis 清理事件历史失败 (doc_id=%s): %s", doc_id, err)

    def get_state(self, doc_id: str) -> Optional[IngestState]:
        return self._active_states.get(doc_id)

    def _compact_local_history(self, doc_id: str) -> None:
        """保留事件 id、顺序与游标语义，剥离终态文档本地历史中的 pending_reviews 强引用。"""
        history = self._event_history.get(doc_id)
        if not history:
            return
        compacted_hist: List[Dict[str, Any]] = []
        changed = False
        for evt in history:
            data = evt.get("data")
            if isinstance(data, dict) and "pending_reviews" in data:
                trimmed_data = {k: v for k, v in data.items() if k != "pending_reviews"}
                compacted_hist.append({**evt, "data": trimmed_data})
                changed = True
            else:
                compacted_hist.append(evt)
        if changed:
            self._event_history[doc_id] = compacted_hist

    def evict_finished(self) -> None:
        self._evict_finished_if_needed()

    def converge_terminal_state(
        self,
        doc_id: str,
        status: str,
        *,
        state: Optional[Dict[str, Any]] = None,
        match_states: Tuple[Any, ...] = (),
        match_statuses: Optional[frozenset[str]] = None,
        evict: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """统一收敛本地终态：对齐完成步序、清空临时路径、压缩摘要/历史强引用并按需 LRU 淘汰。"""
        norm_status = IngestStatus.COMPLETED.value if status == "active" else status
        if state is not None:
            cur: Optional[Dict[str, Any]] = state
            self._active_states[doc_id] = cur  # type: ignore[assignment]
        else:
            cur = self._active_states.get(doc_id)

        matched = True
        if cur is not None and (match_states or match_statuses is not None):
            matched = (cur in match_states) or (
                match_statuses is not None and cur.get("overall_status") in match_statuses
            )

        result = cur
        if cur is not None and matched:
            cur["overall_status"] = norm_status
            if norm_status == IngestStatus.COMPLETED.value:
                cur.update({
                    "current_step_index": len(STEP_NAMES),
                    "current_step_name": STEP_NAMES[-1],
                    "error": None,
                })
            if norm_status in COMPACTABLE_STATUSES:
                cur["temp_file_path"] = None
                result = compact_terminal_state(cur)
                self._active_states[doc_id] = result  # type: ignore[assignment]
            self._active_states.move_to_end(doc_id)

        if norm_status in COMPACTABLE_STATUSES and (cur is None or matched):
            self._compact_local_history(doc_id)
        if evict:
            self._evict_finished_if_needed()
        return result

    def compact_state(self, doc_id: str) -> Optional[Dict[str, Any]]:
        st = self._active_states.get(doc_id)
        if st is None or st.get("overall_status") not in COMPACTABLE_STATUSES:
            return st
        return self.converge_terminal_state(doc_id, str(st.get("overall_status")), evict=False)

    def update_state(self, doc_id: str, state: IngestState):
        if state.get("overall_status") in COMPACTABLE_STATUSES:
            self.converge_terminal_state(doc_id, str(state["overall_status"]), state=state, evict=False)
            return
        state["file_bytes"] = None
        self._active_states[doc_id] = state
        self._active_states.move_to_end(doc_id)

    def apply_external_terminal(self, doc_id: str, event_name: str, data: Optional[Dict[str, Any]] = None) -> None:
        """将跨进程经 DB 与世代核验通过的终态事件同步收敛到本进程内存缓存并压缩历史。"""
        term_status = EVENT_TO_TERMINAL_STATUS.get(event_name)
        if term_status is None:
            return
        payload = data if isinstance(data, dict) else {}
        state = self._active_states.get(doc_id)
        if state is not None:
            apply_sse_event_to_state(state, event_name, payload)
        self.converge_terminal_state(doc_id, term_status, evict=True)

    async def broadcast(self, doc_id: str, event_name: str, data: Dict[str, Any]):
        """通过单次 Redis Lua 原子世代+编号+追加桥接跨进程 SSE 回放，并向本进程订阅者发送纯唤醒信号"""
        body_json = json.dumps({"event": event_name, "data": data}, default=str, ensure_ascii=False)
        counter, redis_epoch = None, None
        try:
            raw_epoch, raw_id = await get_redis_client().eval(
                _SSE_APPEND_LUA, 3, self._epoch_key(doc_id), self._seq_key(doc_id), self._events_key(doc_id),
                body_json, str(_SSE_REDIS_TTL_SECONDS), str(_SSE_HISTORY_MAX_LEN), uuid.uuid4().hex[:16],
            )
            redis_epoch = raw_epoch.decode("utf-8") if isinstance(raw_epoch, (bytes, bytearray)) else str(raw_epoch)
            counter = int(raw_id)
        except Exception as err:
            logger.debug("[SSE] Redis 原子写入事件失败，回退进程内计数 (doc_id=%s): %s", doc_id, err)

        if counter is not None and redis_epoch is not None:
            if self._event_epochs.get(doc_id) != redis_epoch or self._local_fallback_mode.get(doc_id):
                self._event_history[doc_id], self._event_counters[doc_id] = [], 0
            self._event_epochs[doc_id], self._local_fallback_mode[doc_id] = redis_epoch, False
            self._event_counters[doc_id] = max(self._event_counters.get(doc_id, 0), counter)
        else:
            self._local_fallback_mode[doc_id] = True
            cur_ep = self._event_epochs.get(doc_id)
            if not cur_ep or not str(cur_ep).startswith("local-"):
                self._event_epochs[doc_id] = f"local-{uuid.uuid4().hex[:12]}"
            counter = self._event_counters.get(doc_id, 0) + 1
            self._event_counters[doc_id] = counter

        event_packet = {"id": counter, "event": event_name, "data": data}
        history = self._event_history.setdefault(doc_id, [])
        if not history or counter > int(history[-1]["id"]):
            history.append(event_packet)
        else:
            self._event_history[doc_id] = sorted([e for e in history if int(e["id"]) != counter] + [event_packet], key=lambda e: int(e["id"]))
        if len(self._event_history[doc_id]) > _SSE_HISTORY_MAX_LEN:
            self._event_history[doc_id] = self._event_history[doc_id][-_SSE_HISTORY_MAX_LEN:]
        self._event_history.move_to_end(doc_id)

        state = self._active_states.get(doc_id)
        if state:
            apply_sse_event_to_state(state, event_name, data)
        term_status = EVENT_TO_TERMINAL_STATUS.get(event_name)
        if term_status is not None:
            self.converge_terminal_state(doc_id, term_status, evict=False)
        for wake_evt in list(self._subscribers.get(doc_id, [])):
            wake_evt.set()
        if term_status is not None:
            self.evict_finished()

    def subscribe(self, doc_id: str) -> asyncio.Event:
        wake_evt = asyncio.Event()
        self._subscribers.setdefault(doc_id, []).append(wake_evt)
        return wake_evt

    def unsubscribe(self, doc_id: str, wake_evt: asyncio.Event):
        subscribers = self._subscribers.get(doc_id, [])
        if wake_evt in subscribers:
            subscribers.remove(wake_evt)
        if not subscribers:
            self._subscribers.pop(doc_id, None)
            self._evict_finished_if_needed()

    def get_history(self, doc_id: str) -> List[Dict[str, Any]]:
        return self._event_history.get(doc_id, [])

    async def _read_authoritative_events_async(self, doc_id: str) -> Tuple[Optional[str], int, List[Dict[str, Any]]]:
        """读取权威 (epoch, latest_id, all_events)：Redis 可达时以 Redis 为唯一源，绝不混入本地缓存"""
        try:
            async with get_redis_client().pipeline(transaction=False) as pipe:
                pipe.get(self._epoch_key(doc_id))
                pipe.get(self._seq_key(doc_id))
                pipe.lrange(self._events_key(doc_id), 0, -1)
                raw_epoch, raw_seq, raw_items = await pipe.execute()
            if raw_epoch is None or raw_seq is None:
                return None, 0, []
            current_epoch = raw_epoch.decode("utf-8") if isinstance(raw_epoch, (bytes, bytearray)) else str(raw_epoch)
            all_events = _dedupe_sorted_events(raw_items, parse_json=True)
            return current_epoch, max(int(raw_seq), int(all_events[-1]["id"]) if all_events else 0), all_events
        except Exception as err:
            logger.debug("[SSE] Redis 读取事件历史失败，回退本地缓存 (doc_id=%s): %s", doc_id, err)
        local_events = _dedupe_sorted_events(self._event_history.get(doc_id, []), parse_json=False)
        local_seq = int(self._event_counters.get(doc_id, 0) or 0)
        return self._event_epochs.get(doc_id), max(local_seq, int(local_events[-1]["id"]) if local_events else 0), local_events

    async def poll_events_async(
        self, doc_id: str, since_id: int, expected_epoch: Optional[str] = None
    ) -> Tuple[Optional[str], int, bool, List[Dict[str, Any]]]:
        """游标轮询 + 世代切换/序号重置/LTRIM 缺口检测 + 已被重试取代的旧轮终态事件过滤"""
        current_epoch, latest_id, all_events = await self._read_authoritative_events_async(doc_id)
        need_resync = (
            (bool(expected_epoch) and bool(current_epoch) and current_epoch != expected_epoch)
            or (since_id > 0 and latest_id < since_id)
            or (since_id > 0 and bool(all_events) and int(all_events[0]["id"]) > since_id + 1)
            or (since_id > 0 and not all_events and (latest_id > since_id or (expected_epoch is None and latest_id > 0)))
        )
        if need_resync:
            return current_epoch, latest_id, True, []
        latest_queued_id = max((int(e["id"]) for e in all_events if e.get("event") == "pipeline_queued"), default=0)
        min_id = max(since_id + 1, latest_queued_id) if (latest_queued_id > 0 and since_id < latest_queued_id) else (since_id + 1)
        return current_epoch, latest_id, False, [e for e in all_events if int(e["id"]) >= min_id]

    async def get_history_async(self, doc_id: str, since_id: int = 0) -> List[Dict[str, Any]]:
        _, _, all_events = await self._read_authoritative_events_async(doc_id)
        return [evt for evt in all_events if int(evt["id"]) > since_id]

    async def has_event_history_async(self, doc_id: str) -> bool:
        try:
            return int(await get_redis_client().llen(self._events_key(doc_id))) > 0
        except Exception as err:
            logger.debug("[SSE] Redis 检查事件历史失败，回退本地缓存 (doc_id=%s): %s", doc_id, err)
            return bool(self._event_history.get(doc_id))

pipeline_manager = IngestPipelineManager()

def is_valid_review_checkpoint(snapshot: Any, norm_doc_id: str) -> bool:
    """校验 Checkpoint 归属当前文档且存在合法未消费的 review_required LangGraph interrupt"""
    values = getattr(snapshot, "values", None)
    if not snapshot or not isinstance(values, dict) or str(values.get("doc_id") or "") != norm_doc_id:
        return False
    found_valid = False
    for task in getattr(snapshot, "tasks", None) or ():
        for intr in getattr(task, "interrupts", None) or ():
            val = getattr(intr, "value", intr)
            if (
                not isinstance(val, dict) or val.get("event") != "review_required"
                or str(val.get("doc_id") or "").strip() != norm_doc_id
                or not isinstance(val.get("pending_reviews"), list) or not val["pending_reviews"]
            ):
                return False
            found_valid = True
    return found_valid

def is_valid_duplicate_checkpoint(snapshot: Any, norm_doc_id: str) -> bool:
    """校验防重挂起 Checkpoint 归属当前文档、无未消费 interrupt、状态为 duplicate_warning 且可安全跳转第 11 步"""
    from rag_kb.graph.edges import can_safely_jump_to_step
    values = getattr(snapshot, "values", None)
    if (
        not snapshot or not isinstance(values, dict) or str(values.get("doc_id") or "") != norm_doc_id
        or any(getattr(t, "interrupts", None) for t in (getattr(snapshot, "tasks", None) or ()))
        or values.get("overall_status") != IngestStatus.DUPLICATE_WARNING.value
    ):
        return False
    dedup_res = values.get("dedup_res")
    raw_matched_id = dedup_res.get("matched_doc_id") if isinstance(dedup_res, dict) and dedup_res.get("is_duplicate") else None
    if not raw_matched_id or isinstance(raw_matched_id, bool):
        return False
    try:
        uuid.UUID(str(raw_matched_id).strip())
    except (ValueError, TypeError, AttributeError):
        return False
    return _parse_positive_int(dedup_res.get("matched_version")) is not None and can_safely_jump_to_step(values, 11)

async def recover_pipeline_from_db_and_checkpoint(
    db: AsyncSession, user: EffectiveAuthzContext, doc_id: str, action: str
) -> Tuple[Document, KnowledgeBase, int, Optional[IngestState]]:
    """统一 DB 前置鉴权 + 内存态对齐 + PostgreSQL Checkpointer 跨重启恢复"""
    try:
        doc_uuid = uuid.UUID(str(doc_id))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="无效的文档 UUID 格式")
    norm_doc_id = str(doc_uuid)
    doc = await db.get(Document, doc_uuid, populate_existing=True)
    if doc is None:
        await pipeline_manager.remove_pipeline_async(norm_doc_id)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"未找到文档 {norm_doc_id}")
    kb, eff_level = await assert_doc_access(db, user, doc, action)

    if doc.overall_status in (IngestStatus.REVIEW.value, IngestStatus.DUPLICATE_WARNING.value):
        try:
            from rag_kb.graph.build import get_ingest_graph
            snapshot = await get_ingest_graph().aget_state({"configurable": {"thread_id": norm_doc_id}})
        except Exception as err:
            logger.warning("[PipelineRecover] 读取 Checkpoint 失败或未初始化 (doc_id=%s): %s", norm_doc_id, err)
            pipeline_manager.drop_state(norm_doc_id)
            return doc, kb, eff_level, None
        if is_valid_review_checkpoint(snapshot, norm_doc_id) if doc.overall_status == IngestStatus.REVIEW.value else is_valid_duplicate_checkpoint(snapshot, norm_doc_id):
            recovered: Dict[str, Any] = dict(snapshot.values)
        else:
            pipeline_manager.drop_state(norm_doc_id)
            return doc, kb, eff_level, None

        _sync_doc_meta(recovered, doc, kb)
        recovered.update({"doc_id": norm_doc_id, "overall_status": doc.overall_status, "error": None})
        if not recovered.get("file_name"):
            recovered["file_name"] = doc.title
        if doc.overall_status == IngestStatus.REVIEW.value:
            recovered.update({"current_step_index": 7, "current_step_name": STEP_NAMES[6]})
            if not recovered.get("pending_reviews"):
                intr_rev = next(
                    (val["pending_reviews"] for t in (getattr(snapshot, "tasks", None) or ()) for intr in (getattr(t, "interrupts", None) or ())
                     if isinstance((val := getattr(intr, "value", intr)), dict) and val.get("pending_reviews")),
                    None,
                )
                if intr_rev:
                    recovered["pending_reviews"] = list(intr_rev)
        else:
            recovered.update({"current_step_index": 11, "current_step_name": STEP_NAMES[10]})
        if _has_full_steps(doc.pipeline_steps):
            recovered["steps"] = _strip_pending_resume_steps(doc.pipeline_steps)
        pipeline_manager.update_state(norm_doc_id, recovered)  # type: ignore[arg-type]
        return doc, kb, eff_level, recovered  # type: ignore[return-value]

    state = pipeline_manager.get_state(norm_doc_id)
    if doc.overall_status == "running":
        base_step_idx = _clamp_step(doc.current_step_index)
        base_steps = _strip_pending_resume_steps(doc.pipeline_steps) if _has_full_steps(doc.pipeline_steps) else _default_steps()
        if state is None:
            running_state: Dict[str, Any] = {
                "doc_id": norm_doc_id, "tenant_id": doc.tenant_id, "kb_id": str(kb.id), "kb_name": kb.name,
                "classification_level": int(doc.classification_level), "file_name": doc.title, "overall_status": "running",
                "current_step_index": base_step_idx, "current_step_name": STEP_NAMES[base_step_idx - 1],
                "steps": _copy_steps(base_steps), "pending_reviews": [], "error": None,
            }
        else:
            _sync_doc_meta(state, doc, kb)
            state["error"] = None
            if state.get("overall_status") != "running" or base_step_idx > _clamp_step(state.get("current_step_index")):
                state.update({"overall_status": "running", "current_step_index": base_step_idx, "current_step_name": STEP_NAMES[base_step_idx - 1], "steps": _copy_steps(base_steps)})
            else:
                state["overall_status"] = "running"
            running_state = {**state, "steps": _copy_steps(state["steps"] if _has_full_steps(state.get("steps")) else base_steps)}

        history = await pipeline_manager.get_history_async(norm_doc_id, since_id=0)
        if history:
            last_q = next((i for i in range(len(history) - 1, -1, -1) if history[i].get("event") == "pipeline_queued"), None)
            for evt in (history[last_q:] if last_q is not None else history):
                ename, edata = evt.get("event"), evt.get("data")
                if ename not in _RUNNING_REPLAY_EVENTS or not isinstance(edata, dict):
                    continue
                if ename == "step_progress" and last_q is None:
                    estep = _parse_positive_int(edata.get("step") if edata.get("step") is not None else edata.get("step_index"))
                    if estep is not None and estep < base_step_idx and edata.get("status") in ("failed", "pending_review", "duplicate_warning"):
                        continue
                apply_sse_event_to_state(running_state, ename, edata)

        final_step_idx = max(base_step_idx, _clamp_step(running_state.get("current_step_index")))
        running_state.update({"overall_status": "running", "current_step_index": final_step_idx, "current_step_name": STEP_NAMES[final_step_idx - 1], "error": None})
        return doc, kb, eff_level, running_state  # type: ignore[return-value]

    if state is None:
        if doc.overall_status in COMPACTABLE_STATUSES:
            pipeline_manager.converge_terminal_state(norm_doc_id, doc.overall_status, evict=False)
        return doc, kb, eff_level, None
    _sync_doc_meta(state, doc, kb)
    step_idx = len(STEP_NAMES) if doc.overall_status == "active" else _clamp_step(doc.current_step_index)
    state.update({"overall_status": IngestStatus.COMPLETED.value if doc.overall_status == "active" else doc.overall_status, "current_step_index": step_idx, "current_step_name": STEP_NAMES[step_idx - 1]})
    if _has_full_steps(doc.pipeline_steps):
        state["steps"] = _strip_pending_resume_steps(doc.pipeline_steps)
    if doc.overall_status != IngestStatus.FAILED.value:
        state["error"] = None
    elif isinstance(state.get("steps"), list):
        step_err = next((s.get("error") for s in state["steps"] if isinstance(s, dict) and s.get("error")), None)
        if step_err:
            state["error"] = step_err
    if state.get("overall_status") in COMPACTABLE_STATUSES:
        state = pipeline_manager.converge_terminal_state(norm_doc_id, str(state["overall_status"]), evict=False)  # type: ignore[assignment]
    return doc, kb, eff_level, state
