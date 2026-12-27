"""src/rag_kb/core/logging/audit.py —— 企业级操作与强一致安全审计日志服务。

严格遵循方案 §3.3.2 安全审计规范：
1. record_security_audit_in_tx(db, ...): 授权变更与单文档改密审计必须与业务写操作处于同一数据库事务，失败立即抛出异常回滚；
2. record_mandatory_security_audit(...): L3/L4 高密内容交付前必须持久化访问记录，写入失败立即抛出 AuditWriteError 阻断内容交付（绝不吞异常只记 warning）；
3. record_denial_audit(...): 403 越权拦截留痕，即使审计写入异常也绝不能把拒绝变成放行；
4. record_audit_log: 一般性异步业务可观测日志。
"""

import uuid
import logging
from typing import Optional, Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession
from rag_kb.db.session import AsyncSessionLocal
from rag_kb.db.models import AuditLog
from rag_kb.core.logging.context import get_request_id, get_tenant_id, get_user_id

logger = logging.getLogger("rag_kb.audit")


class AuditWriteError(RuntimeError):
    """安全审计写入失败异常（用于强一致审计与 L3/L4 交付前阻断）"""


def _build_audit_entry(
    action: str,
    resource_id: Optional[str] = None,
    duration_ms: int = 0,
    status: str = "SUCCESS",
    error_msg: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    request_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> AuditLog:
    return AuditLog(
        id=uuid.uuid4(),
        request_id=request_id or get_request_id(),
        tenant_id=tenant_id or get_tenant_id(),
        user_id=user_id or get_user_id(),
        action=action,
        resource_id=resource_id,
        duration_ms=duration_ms,
        status=status,
        error_msg=error_msg,
        details=details or {},
    )


async def record_security_audit_in_tx(
    db: AsyncSession,
    action: str,
    resource_id: Optional[str] = None,
    duration_ms: int = 0,
    status: str = "SUCCESS",
    error_msg: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    request_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> uuid.UUID:
    """
    在调用方的业务数据库事务内写入安全审计记录并 flush：
    - 若写入失败直接抛出 AuditWriteError，促使外层业务事务完整回滚；
    - 严禁吞异常或返回 None。
    """
    entry = _build_audit_entry(
        action=action,
        resource_id=resource_id,
        duration_ms=duration_ms,
        status=status,
        error_msg=error_msg,
        details=details,
        request_id=request_id,
        tenant_id=tenant_id,
        user_id=user_id,
    )
    try:
        db.add(entry)
        await db.flush()
        return entry.id
    except Exception as e:
        logger.error(f"[{entry.request_id}] 同事务安全审计写入失败 (将回滚业务变更): {e}", exc_info=True)
        raise AuditWriteError(f"安全审计写入失败，变更已中止: {e}") from e


async def record_mandatory_security_audit(
    action: str,
    resource_id: Optional[str] = None,
    duration_ms: int = 0,
    status: str = "SUCCESS",
    error_msg: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    request_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    db: Optional[AsyncSession] = None,
) -> uuid.UUID:
    """
    强制落盘安全审计（专用于 L3/L4 高密文档读取、预览、渲染、切图及高密问答交付前留痕）：
    - 必须在交付首字节前持久化提交；
    - 写入失败必须显式抛出 AuditWriteError 阻断访问，严禁只记 warning 后放行。
    """
    entry = _build_audit_entry(
        action=action,
        resource_id=resource_id,
        duration_ms=duration_ms,
        status=status,
        error_msg=error_msg,
        details=details,
        request_id=request_id,
        tenant_id=tenant_id,
        user_id=user_id,
    )
    try:
        if db is not None:
            db.add(entry)
            await db.commit()
            return entry.id
        async with AsyncSessionLocal() as session:
            session.add(entry)
            await session.commit()
            return entry.id
    except Exception as e:
        logger.error(f"[{entry.request_id}] 高密访问强制安全审计落盘失败 (阻断交付): {e}", exc_info=True)
        raise AuditWriteError(f"安全审计留痕失败，已中止高密内容交付: {e}") from e


async def record_denial_audit(
    action: str,
    resource_id: Optional[str] = None,
    error_msg: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    request_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Optional[uuid.UUID]:
    """
    越权拒绝事件审计留痕：
    - 使用独立事务落库，确保外层抛 403 时不被业务回滚抹除；
    - 审计写入失败记录 ERROR 日志，但绝不影响调用方继续抛出 403 拒绝（绝不将拒绝变为放行）。
    """
    entry = _build_audit_entry(
        action=action,
        resource_id=resource_id,
        duration_ms=0,
        status="FORBIDDEN",
        error_msg=error_msg,
        details=details,
        request_id=request_id,
        tenant_id=tenant_id,
        user_id=user_id,
    )
    try:
        async with AsyncSessionLocal() as session:
            session.add(entry)
            await session.commit()
            return entry.id
    except Exception as e:
        logger.error(f"[{entry.request_id}] 越权拒绝事件审计写入异常 (维持拒绝响应): {e}", exc_info=True)
        return None


async def record_audit_log(
    action: str,
    resource_id: Optional[str] = None,
    duration_ms: int = 0,
    status: str = "SUCCESS",
    error_msg: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    request_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Optional[uuid.UUID]:
    """一般性异步业务审计日志写入"""
    entry = _build_audit_entry(
        action=action,
        resource_id=resource_id,
        duration_ms=duration_ms,
        status=status,
        error_msg=error_msg,
        details=details,
        request_id=request_id,
        tenant_id=tenant_id,
        user_id=user_id,
    )
    try:
        async with AsyncSessionLocal() as session:
            session.add(entry)
            await session.commit()
            return entry.id
    except Exception as e:
        logger.warning(f"[{entry.request_id}] 异步写入审计日志失败 (非阻塞): {e}")
        return None
