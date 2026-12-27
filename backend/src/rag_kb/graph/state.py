"""src/rag_kb/graph/state.py —— 定义入库流水线的状态契约 IngestState 及默认状态工厂。"""

import uuid
from typing import Any, Dict, List, Optional, TypedDict
from rag_kb.core.constants import IngestStatus, STEP_NAMES


class IngestState(TypedDict):
    """入库流水线 LangGraph 全局流转状态契约（含多维权限元数据）"""
    # 基础文档标识与多维权限元数据
    doc_id: str
    tenant_id: str
    kb_id: Optional[str]
    kb_name: Optional[str]
    classification_level: Optional[int]
    created_by: Optional[str]
    uploader_clearance: Optional[int]

    file_name: str
    file_bytes: Optional[bytes]
    temp_file_path: Optional[str]
    source_url: Optional[str]
    raw_oss_url: Optional[str]
    file_hash: Optional[str]
    department: str
    category: str
    tags: List[str]

    # 控制状态与整体进度
    overall_status: str
    current_step_index: int
    current_step_name: str
    steps: List[Dict[str, Any]]
    skip_review: bool

    # 阶段 2 & 3: MinerU 与 Markdown 加载产物
    parsed_dir: Optional[str]
    parse_res: Optional[Dict[str, Any]]
    content_list: List[Dict[str, Any]]
    md_content: Optional[str]

    # 阶段 4 & 5: 配图上传与多模态提炼产物
    image_urls: Dict[str, str]

    # 阶段 6 & 7: 表格、代码块、流程图与人机审核挂起
    processed_tables: List[Any]
    processed_code_blocks: List[Any]
    processed_mermaid_flowcharts: List[Any]
    pending_reviews: List[Dict[str, Any]]
    review_asset_oss_map: Dict[str, str]
    review_results: Optional[Any]

    # 阶段 8: 描述回填增强 Markdown
    enhanced_md_content: Optional[str]
    enhanced_md_path: Optional[str]
    enhanced_md_oss_url: Optional[str]

    # 阶段 9 & 10: 两阶段切分与向量索引产物
    raw_chunks: List[Any]
    dense_embeddings: List[List[float]]
    sparse_vectors: List[Dict[str, float]]
    tsv_strings: List[str]

    # 异常中断与诊断
    error: Optional[str]
    failed_step: Optional[int]
    resume_from_step: Optional[int]
    force_overwrite: Optional[bool]
    allow_duplicate: Optional[bool]
    dedup_res: Optional[Dict[str, Any]]
    confirmed_overwrite_doc_id: Optional[str]
    confirmed_overwrite_version: Optional[int]
    last_decision_id: Optional[str]


def get_default_state(
    file_name: str,
    doc_id: Optional[str] = None,
    file_bytes: Optional[bytes] = None,
    temp_file_path: Optional[str] = None,
    source_url: Optional[str] = None,
    department: str = "/总公司/研发中心/技术部",
    category: str = "技术规范",
    tags: Optional[List[str]] = None,
    skip_review: bool = False,
    tenant_id: str = "default_tenant",
    kb_id: Optional[str] = None,
    kb_name: Optional[str] = None,
    classification_level: Optional[int] = None,
    created_by: Optional[str] = None,
    uploader_clearance: Optional[int] = None,
) -> IngestState:
    """构造初始入库流水线状态字典"""
    actual_doc_id = doc_id or str(uuid.uuid4())
    steps_initial = [
        {
            "step_index": i + 1,
            "name": name,
            "status": "waiting",
            "duration_ms": 0,
            "error": None,
        }
        for i, name in enumerate(STEP_NAMES)
    ]
    if steps_initial:
        steps_initial[0]["skip_review"] = bool(skip_review)

    state: IngestState = {
        "doc_id": actual_doc_id,
        "tenant_id": tenant_id or "default_tenant",
        "kb_id": str(kb_id) if kb_id else None,
        "kb_name": kb_name,
        "classification_level": int(classification_level) if classification_level is not None else None,
        "created_by": created_by,
        "uploader_clearance": int(uploader_clearance) if uploader_clearance is not None else None,

        "file_name": file_name,
        "file_bytes": file_bytes,
        "temp_file_path": temp_file_path,
        "source_url": source_url,
        "raw_oss_url": None,
        "file_hash": None,
        "department": department,
        "category": category,
        "tags": list(tags) if tags else [],

        "overall_status": IngestStatus.PENDING.value,
        "current_step_index": 1,
        "current_step_name": STEP_NAMES[0],
        "steps": steps_initial,
        "skip_review": skip_review,

        "parsed_dir": None,
        "parse_res": None,
        "content_list": [],
        "md_content": None,

        "image_urls": {},
        "processed_tables": [],
        "processed_code_blocks": [],
        "processed_mermaid_flowcharts": [],
        "pending_reviews": [],
        "review_asset_oss_map": {},
        "review_results": None,

        "enhanced_md_content": None,
        "enhanced_md_path": None,
        "enhanced_md_oss_url": None,

        "raw_chunks": [],
        "dense_embeddings": [],
        "sparse_vectors": [],
        "tsv_strings": [],

        "error": None,
        "failed_step": None,
        "resume_from_step": None,
        "force_overwrite": False,
        "allow_duplicate": False,
        "dedup_res": {},
        "confirmed_overwrite_doc_id": None,
        "confirmed_overwrite_version": None,
        "last_decision_id": None,
    }
    return state
