"""src/rag_kb/core/constants.py —— 极简带范围 RBAC + 少量 ABAC 全局常量单一事实源。

跨 Python / Vue 严格对齐：
1. Permissions: 7 个原子权限点（彻底取消通配符 *、kb:grant 与拆分定密/降密编码）；
2. KB_ACL_ACTIONS: 单知识库 ACL (kb_grants.action) 允许复用的 5 个资源操作权限点；
3. Scope: 单一范围枚举（ACL_ONLY < DEPARTMENT < ORG）；
4. ClassificationLevel: L1-L4 密级枚举与文案；
5. IngestStatus & STEP_NAMES: 11 步入库流水线状态。
"""

from enum import Enum, IntEnum
from typing import Dict, FrozenSet, List, Set


class Permissions(str, Enum):
    """全局 7 个原子权限点单一事实源（与 Java PermissionResolver & 前端严格对齐）"""

    KB_RETRIEVE = "kb:retrieve"
    DOC_UPLOAD = "doc:upload"
    DOC_REVIEW = "doc:review"
    DOC_DELETE = "doc:delete"
    KB_MANAGE = "kb:manage"
    DOC_CLASSIFY = "doc:classify"
    SYSTEM_ADMIN = "system:admin"


KNOWN_PERMISSION_VALUES: Set[str] = {p.value for p in Permissions}

ALL_ADMIN_PERMISSIONS: List[str] = [p.value for p in Permissions]

# 单知识库 ACL (kb_grants.action) 与资源守卫唯一允许的 5 个资源操作权限点
KB_ACL_ACTIONS: FrozenSet[str] = frozenset({
    Permissions.KB_RETRIEVE.value,
    Permissions.DOC_UPLOAD.value,
    Permissions.DOC_REVIEW.value,
    Permissions.DOC_DELETE.value,
    Permissions.KB_MANAGE.value,
})


class Scope(str, Enum):
    """唯一范围枚举（ACL_ONLY < DEPARTMENT < ORG）"""

    ACL_ONLY = "ACL_ONLY"
    DEPARTMENT = "DEPARTMENT"
    ORG = "ORG"


SCOPE_WEIGHTS: Dict[str, int] = {
    Scope.ACL_ONLY.value: 10,
    Scope.DEPARTMENT.value: 20,
    Scope.ORG.value: 30,
}

VALID_SCOPES: Set[str] = set(SCOPE_WEIGHTS.keys())


def is_scope_within(scope: str, max_scope: str) -> bool:
    s_w = SCOPE_WEIGHTS.get(str(scope or "").strip().upper(), -1)
    m_w = SCOPE_WEIGHTS.get(str(max_scope or "").strip().upper(), -1)
    return s_w > 0 and m_w > 0 and s_w <= m_w


class ClassificationLevel(IntEnum):
    """企业文档与知识库 L1-L4 密级"""

    L1_PUBLIC = 1
    L2_DEPARTMENT = 2
    L3_CONFIDENTIAL = 3
    L4_TOP_SECRET = 4


CLASSIFICATION_LABELS: Dict[int, str] = {
    1: "L1 全员公开",
    2: "L2 部门内部",
    3: "L3 管理层机密",
    4: "L4 高层核心机密",
}


class IngestStatus(str, Enum):
    QUEUED = "queued"
    PENDING = "pending"
    INGEST = "ingest"
    MINERU = "mineru"
    LOADER = "loader"
    UPLOAD = "upload"
    ENRICH = "enrich"
    TABLE = "table"
    REVIEW = "pending_review"
    TABLE_APPLY = "table_apply"
    SPLITTER = "splitter"
    EMBEDDER = "embedder"
    STORED = "completed"
    COMPLETED = "completed"
    FAILED = "failed"
    DUPLICATE_WARNING = "duplicate_warning"


# 11 个标准执行节点名称
STEP_NAMES: List[str] = [
    "接入",            # 1
    "版面解析",        # 2
    "内容加载",        # 3
    "图片上传",        # 4
    "图片描述",        # 5
    "表格转文本",      # 6
    "人工审核",        # 7
    "表格回填",        # 8
    "切分",            # 9
    "向量化",          # 10
    "入库",            # 11
]
