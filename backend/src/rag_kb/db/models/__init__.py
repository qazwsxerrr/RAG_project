"""src/rag_kb/db/models/__init__.py —— SQLAlchemy ORM 聚合导出。"""

from rag_kb.db.models.chat import ChatMessage, ChatSession
from rag_kb.db.models.knowledge import Document, DocumentChunk, DocumentReviewItem, KbGrant, KnowledgeBase
from rag_kb.db.models.org_authz import (
    AuditLog,
    Department,
    Position,
    Role,
    SysUser,
    TenantPolicyEpoch,
    UserDepartment,
    UserRoleAssignment,
)

__all__ = [
    "AuditLog",
    "ChatMessage",
    "ChatSession",
    "Department",
    "Document",
    "DocumentChunk",
    "DocumentReviewItem",
    "KbGrant",
    "KnowledgeBase",
    "Position",
    "Role",
    "SysUser",
    "TenantPolicyEpoch",
    "UserDepartment",
    "UserRoleAssignment",
]
