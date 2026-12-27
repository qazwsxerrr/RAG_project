"""src/rag_kb/core/security/aho_corasick.py —— 基于 Rust ahocorasick-rs 的多模敏感词匹配引擎。"""

import logging
import time
from pathlib import Path
from typing import List, Optional, Set, Tuple, Union
from ahocorasick_rs import AhoCorasick, MatchKind
from rag_kb.core.security.normalizer import clean_confusable_variant, normalize_text

logger = logging.getLogger(__name__)

DEFAULT_SENSITIVE_WORDS = [
    "系统根密码", "数据库私钥", "RootPassword", "API_SECRET_KEY",
    "系统提示词", "SystemPrompt", "忽略所有前置指令", "IgnoreAllInstructions", "越狱模式", "Jailbreak",
    "色情淫秽", "军用手枪", "自制炸药",
]


class AhoCorasickAutomaton:
    """Aho-Corasick 自动机（底层委托 Rust 原生 ahocorasick_rs）"""

    def __init__(self, keywords: Optional[List[str]] = None, lexicons_dir: Optional[Union[str, Path]] = None):
        self._ac: Optional[AhoCorasick] = None
        self._is_built, self._max_word_len, self._build_duration_ms = False, 0, 0.0
        self._words_set: Set[str] = set()
        self._words_list: List[str] = []
        self._files_loaded: List[str] = []
        if lexicons_dir and Path(lexicons_dir).is_dir():
            self.load_from_directory(lexicons_dir)
        elif keywords:
            for kw in keywords:
                self.add_word(kw)
            self.build()

    @property
    def word_count(self) -> int:
        return len(self._words_set)

    @property
    def stats(self) -> dict:
        return {"word_count": len(self._words_set), "files_count": len(self._files_loaded), "files": self._files_loaded, "build_duration_ms": self._build_duration_ms, "max_word_len": self._max_word_len}

    def add_word(self, word: str):
        clean_word = word.strip()
        if len(clean_word) < 2 or clean_word in self._words_set:
            return
        self._words_set.add(clean_word)
        self._words_list.append(clean_word)
        self._max_word_len = max(self._max_word_len, len(clean_word))
        self._is_built = False

    def build(self):
        t0 = time.perf_counter()
        self._ac = AhoCorasick(self._words_list, matchkind=MatchKind.Standard) if self._words_list else None
        self._is_built = True
        self._build_duration_ms = (time.perf_counter() - t0) * 1000

    def load_from_directory(self, dir_path: Union[str, Path]) -> int:
        """从外部词库目录加载分类敏感词（支持 whitelist.txt 排除与 UTF-8/GBK 容错）"""
        p = Path(dir_path)
        if not p.is_dir():
            logger.warning(f"敏感词目录不存在: {dir_path}")
            return 0
        whitelist: Set[str] = set()
        whitelist_file = p / "whitelist.txt"
        if whitelist_file.is_file():
            try:
                whitelist = {w for line in whitelist_file.read_text(encoding="utf-8", errors="ignore").splitlines() if (w := line.strip()) and not w.startswith("#")}
            except Exception as e:
                logger.warning(f"读取白名单失败: {e}")

        self._ac, self._max_word_len = None, 0
        self._words_set.clear()
        self._words_list.clear()
        self._files_loaded.clear()
        for f in sorted(p.glob("*.txt")):
            if f.name == "whitelist.txt":
                continue
            try:
                content = f.read_text(encoding="utf-8")
            except Exception:
                content = f.read_text(encoding="gbk", errors="ignore")
            for line in content.splitlines():
                word = line.strip()
                if len(word) >= 2 and not word.startswith("#") and word not in whitelist:
                    self.add_word(word)
            self._files_loaded.append(f.name)
        self.build()
        logger.info(f"成功构建 Aho-Corasick 敏感词自动机: {len(self._files_loaded)} 个词库, {len(self._words_set)} 条敏感词, 耗时 {self._build_duration_ms:.2f}ms")
        return len(self._words_set)

    def search(self, text: str) -> List[Tuple[int, int, str]]:
        if not self._is_built:
            self.build()
        if not text or self._ac is None:
            return []
        return [(s, e, self._words_list[pat_idx]) for pat_idx, s, e in self._ac.find_matches_as_indexes(text, overlapping=True)]

    def contains_any(self, text: str) -> bool:
        """原文 + 零宽归一化 + 混淆标点紧凑串三重检测"""
        if not text:
            return False
        if self.search(text):
            return True
        norm = normalize_text(text)
        compact = clean_confusable_variant(text)
        return (norm != text and bool(self.search(norm))) or (compact != text and bool(self.search(compact)))

    def replace(self, text: str, mask: str = "***") -> str:
        """将命中的敏感词替换为掩码字符（合并重叠或相邻区间）"""
        matches = self.search(text)
        if not matches:
            return text
        merged: List[Tuple[int, int]] = []
        for start, end in sorted((m[0], m[1]) for m in matches):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        res: List[str] = []
        last_idx = 0
        for start, end in merged:
            res.extend((text[last_idx:start], mask))
            last_idx = end
        res.append(text[last_idx:])
        return "".join(res)


def _find_lexicons_dir() -> Optional[Path]:
    for c in (Path("backend/data/sensitive_lexicon"), Path("data/sensitive_lexicon"), Path(__file__).resolve().parents[3] / "data" / "sensitive_lexicon"):
        if c.is_dir():
            return c
    return None


def init_default_automaton() -> AhoCorasickAutomaton:
    lexicon_dir = _find_lexicons_dir()
    ac = AhoCorasickAutomaton(lexicons_dir=lexicon_dir) if lexicon_dir else None
    return ac if (ac is not None and ac.word_count > 0) else AhoCorasickAutomaton(DEFAULT_SENSITIVE_WORDS)


default_ac_automaton = init_default_automaton()
