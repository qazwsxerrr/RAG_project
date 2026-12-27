"""src/rag_kb/core/security/stream_moderation.py —— 双流敏感词熔断、核心凭据守卫与 PII 脱敏管道。"""

import logging
from typing import Any, AsyncGenerator, Dict, Optional, Tuple

from rag_kb.core.security.aho_corasick import AhoCorasickAutomaton, default_ac_automaton
from rag_kb.core.security.credential_guard import (
    CREDENTIAL_FUSE_MESSAGE,
    EOF_UNCLOSED_CRED_RE,
    UNCLOSED_CRED_TAIL_RE,
    detect_credential_leak,
)
from rag_kb.core.security.pii_masker import StreamingPIIMasker

logger = logging.getLogger(__name__)

FUSE_BREAKER_MESSAGE = "\n\n【系统安全拦截】检测到输出内容包含违规敏感信息，已强制终止响应！"


class StreamModerator:
    """流式安全合规、凭据泄漏熔断与 PII 隐私脱敏复合管道"""

    def __init__(
        self,
        automaton: Optional[AhoCorasickAutomaton] = None,
        buffer_window: int = 36,
        max_candidate_chars: int = 256,
    ):
        self.automaton = automaton or default_ac_automaton
        self.buffer_window = buffer_window
        self.max_candidate_chars = max_candidate_chars

    def _detect_fuse_message(self, text: str, stage: str) -> Optional[str]:
        cred_leak = detect_credential_leak(text)
        if cred_leak:
            logger.critical(f"{stage}触发系统凭据熔断 ({cred_leak})！强制终止大模型推流！")
            return CREDENTIAL_FUSE_MESSAGE
        if self.automaton.contains_any(text):
            hits = [m[2] for m in self.automaton.search(text)]
            logger.warning(f"{stage}触发安全熔断！命中违规词: {hits}，强制终止大模型推流！")
            return FUSE_BREAKER_MESSAGE
        return None

    async def filter_chat_stream(
        self,
        chat_stream: AsyncGenerator[Tuple[str, str], None],
        moderation_meta: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[Tuple[str, str], None]:
        """双流 (reasoning 与 message) 统一安全防护与脱敏管道。

        两通道各自维护独立的滚动原始检测尾窗、暂扣缓冲与 StreamingPIIMasker：
        每帧先检测再放行；任一通道命中凭据外泄、违规敏感词或未闭合高危候选超限时，
        立即以 ("message", fuse_msg) 熔断并终止整条流。
        """
        raw_tails: Dict[str, str] = {}
        buffers: Dict[str, str] = {}
        maskers: Dict[str, StreamingPIIMasker] = {}
        hold_window = max(self.buffer_window, 24, getattr(self.automaton, "_max_word_len", 12) * 3)

        async for event_type, token in chat_stream:
            if not token:
                continue

            ch_type = "reasoning" if event_type == "reasoning" else "message"
            merged_tail = raw_tails.get(ch_type, "") + token
            raw_tail = merged_tail[-1024:]
            raw_tails[ch_type] = raw_tail
            buf = buffers.get(ch_type, "") + token
            masker = maskers.setdefault(ch_type, StreamingPIIMasker())

            fuse_msg = self._detect_fuse_message(
                merged_tail if len(merged_tail) > 1024 else raw_tail,
                f"问答[{ch_type}]流",
            )
            if not fuse_msg and len(buf) > len(merged_tail):
                fuse_msg = self._detect_fuse_message(buf, f"问答[{ch_type}]流")
            if fuse_msg:
                if moderation_meta is not None:
                    moderation_meta.update({"fused": True, "fuse_message": fuse_msg})
                yield ("message", fuse_msg)
                return

            safe_cut = max(0, len(buf) - hold_window)
            cand = UNCLOSED_CRED_TAIL_RE.search(buf)
            if cand:
                if len(buf) - cand.start() > self.max_candidate_chars:
                    logger.critical(
                        f"问答[{ch_type}]流未闭合高危凭据候选超过上限 ({self.max_candidate_chars} 字符)，"
                        "Fail-Closed 强制终止大模型推流！"
                    )
                    if moderation_meta is not None:
                        moderation_meta.update({"fused": True, "fuse_message": CREDENTIAL_FUSE_MESSAGE})
                    yield ("message", CREDENTIAL_FUSE_MESSAGE)
                    return
                safe_cut = min(safe_cut, cand.start())

            if safe_cut > 0:
                head_part = buf[:safe_cut]
                buf = buf[safe_cut:]
                masked_output = masker.process_chunk(head_part)
                if masked_output:
                    yield (ch_type, masked_output)

            buffers[ch_type] = buf

        for ch_type, buf in buffers.items():
            masker = maskers[ch_type]
            raw_tail = raw_tails.get(ch_type, "")
            if raw_tail or buf:
                fuse_msg = self._detect_fuse_message(raw_tail or buf, f"问答[{ch_type}]流尾冲刷")
                if not fuse_msg and buf and buf != raw_tail:
                    fuse_msg = self._detect_fuse_message(buf, f"问答[{ch_type}]流尾冲刷")
                if not fuse_msg and EOF_UNCLOSED_CRED_RE.search(buf):
                    logger.critical(f"问答[{ch_type}]流尾冲刷检测到未闭合高危凭据候选，Fail-Closed 强制终止推流！")
                    fuse_msg = CREDENTIAL_FUSE_MESSAGE
                if fuse_msg:
                    if moderation_meta is not None:
                        moderation_meta.update({"fused": True, "fuse_message": fuse_msg})
                    yield ("message", fuse_msg)
                    return

            if buf:
                masked_tail = masker.process_chunk(buf)
                if masked_tail:
                    yield (ch_type, masked_tail)

            final_flush = masker.flush()
            if final_flush:
                yield (ch_type, final_flush)


default_stream_moderator = StreamModerator()
