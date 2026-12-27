"""src/rag_kb/utils/tokenize.py —— 中文分词与归一化稀疏特征工具。"""

import math
import re
from typing import Dict, List
import jieba

COMMON_DOMAIN_WORDS = ["微服务", "高可用", "大模型", "知识库", "分布式", "中间件", "架构设计"]
for _word in COMMON_DOMAIN_WORDS:
    jieba.add_word(_word)

STOP_PUNCT_PATTERN = re.compile(r"^[\s!\"#$%&'()*+,-./:;<=>?@\[\\\]^_`{|}~·，。！？；：、“”‘’（）《》【】—…]+$")


def cut_for_index(text: str) -> str:
    """提取空格分隔的中文分词序列，供 Tantivy BM25 索引与 PostgreSQL to_tsvector 写入"""
    if not text or not text.strip():
        return ""
    tokens: List[str] = []
    for w in jieba.cut_for_search(text):
        w_clean = w.strip()
        if not w_clean or STOP_PUNCT_PATTERN.match(w_clean):
            continue
        tokens.append(w_clean.replace("'", ""))
    return " ".join(tokens)


def normalize_sparse_vector(sparse_dict: Dict[str, float]) -> Dict[str, float]:
    """对稀疏向量词频字典执行 L2 模长归一化"""
    if not sparse_dict:
        return {}
    norm = math.sqrt(sum(w ** 2 for w in sparse_dict.values()))
    if norm == 0:
        return sparse_dict
    return {token: round(weight / norm, 6) for token, weight in sparse_dict.items()}


def extract_sparse_vector(text: str) -> Dict[str, float]:
    """计算文本词项对数阻尼词频 (TF) 权重，并执行 L2 归一化"""
    if not text or not text.strip():
        return {}
    raw_freq: Dict[str, float] = {}
    for w in jieba.cut_for_search(text):
        w_clean = w.strip()
        if not w_clean or STOP_PUNCT_PATTERN.match(w_clean):
            continue
        raw_freq[w_clean] = raw_freq.get(w_clean, 0.0) + 1.0
    tf_weights = {token: 1.0 + math.log(count) for token, count in raw_freq.items()}
    return normalize_sparse_vector(tf_weights)
