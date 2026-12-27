"""src/rag_search/fusion.py —— 检索链路的加权倒数排名动态融合 (RRF)。"""

from typing import Any, Dict, List

SCENE_WEIGHT_PROFILES: Dict[str, Dict[str, float]] = {
    "academic": {"dense": 0.40, "hyde": 0.30, "bm25": 0.15, "sparse": 0.15},
    "technical": {"dense": 0.40, "hyde": 0.30, "bm25": 0.15, "sparse": 0.15},
    "troubleshooting": {"bm25": 0.45, "sparse": 0.35, "dense": 0.10, "hyde": 0.10},
    "compliance": {"bm25": 0.45, "sparse": 0.35, "dense": 0.10, "hyde": 0.10},
    "general": {"dense": 0.30, "sparse": 0.25, "bm25": 0.25, "hyde": 0.20},
    "qa": {"dense": 0.30, "sparse": 0.25, "bm25": 0.25, "hyde": 0.20},
}


def fuse(
    candidates: List[Dict[str, Any]],
    scene_type: str = "general",
    k: int = 60,
    top_n: int = 29,
) -> List[Dict[str, Any]]:
    """将四路候选切片按场景化加权倒数排名合并去重并排序"""
    if not candidates:
        return []

    weights = SCENE_WEIGHT_PROFILES.get(scene_type, SCENE_WEIGHT_PROFILES["general"])
    merged: Dict[str, Dict[str, Any]] = {}
    rrf_scores: Dict[str, float] = {}

    for cand in candidates:
        c_id = str(cand["chunk_id"])
        ch_name = cand.get("channel", "dense")
        rank = cand.get("channel_ranks", {}).get(ch_name, cand.get("rank", 1))
        if c_id not in merged:
            merged[c_id] = {**cand, "channel_ranks": {}}
            rrf_scores[c_id] = 0.0
        merged[c_id]["channel_ranks"][ch_name] = rank
        rrf_scores[c_id] += weights.get(ch_name, 0.25) * (1.0 / (k + rank))

    sorted_items = sorted(merged.values(), key=lambda x: rrf_scores[str(x["chunk_id"])], reverse=True)
    for item in sorted_items:
        item["score"] = round(rrf_scores[str(item["chunk_id"])], 6)
    return sorted_items[:top_n]
