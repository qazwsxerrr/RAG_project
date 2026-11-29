"""backend/src/rag_kb/api/admin/__init__.py —— 极简权限治理控制面子路由 (/api/v1/admin/*)。"""

from fastapi import APIRouter

from rag_kb.core.logging.audit import record_security_audit_in_tx
from rag_kb.api.admin.knowledge_bases import delete_kb_grant, router as _kb_router
from rag_kb.api.admin.policies import router as _policies_router
from rag_kb.api.admin.users import router as _users_router

router = APIRouter(prefix="/admin", tags=["RAG 权限关系治理"])
router.include_router(_users_router)
router.include_router(_policies_router)
router.include_router(_kb_router)

__all__ = ["router", "delete_kb_grant", "record_security_audit_in_tx"]
