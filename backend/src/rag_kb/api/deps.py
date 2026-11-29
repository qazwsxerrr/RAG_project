"""src/rag_kb/api/deps.py —— FastAPI 鉴权依赖、极简身份 JWT 验签、Redis 秒级吊销与流式短票中心 (cv=1)。

核心职责：
1. 无状态 Bearer RS256 验签 + cv=1 极简身份声明校验（含 FastMCP On-Behalf-Of 委托声明提取）；
2. 每次请求实时以 PostgreSQL 单一事实源加载 EffectiveAuthzContext，并校验 Redis 停用/改权时间戳；
3. 流式短票 (preview/events) 绑定 user_id + doc_id + purpose + cv=1，支持滑动续期与最大寿命上限。
"""

import json
import secrets
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, Optional, Sequence
import jwt
from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from rag_kb.core.authz import (
    EffectiveAuthzContext,
    get_db_version_and_expiry_error,
    is_path_under_prefix,
    load_effective_authz_context,
)
from rag_kb.core.config import settings
from rag_kb.core.constants import Permissions
from rag_kb.core.redis_client import get_redis_client
from rag_kb.db.session import AsyncSessionLocal, get_db

_PUBLIC_KEY_CACHE: Optional[str] = None
_JWKS_CLIENT: Optional[jwt.PyJWKClient] = None

REVOKED_USER_KEY_PREFIX = "auth:revoked:"
PERM_CHANGED_USER_KEY_PREFIX = "auth:perm_changed_at:"
STREAM_TICKET_KEY_PREFIX = "auth:stream_ticket:"
SESSION_AUTH_ERROR_DETAILS = {
    "auth_revoked": "账号权限已变更、到期或停用，数据流已断开",
    "auth_expired": "访问凭据已过期，请续期后继续",
}


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"})


async def revoke_user_access(user_id: str, ttl_seconds: Optional[int] = None, authz_version: Optional[int] = None) -> None:
    clean_uid = (user_id or "").strip()
    if not clean_uid:
        raise ValueError("user_id 不能为空")
    ttl = max(600, int(ttl_seconds or settings.AUTH_REVOCATION_TTL_SECONDS))
    now_ms = int(time.time() * 1000)
    async with get_redis_client().pipeline(transaction=True) as pipe:
        pipe.set(f"{REVOKED_USER_KEY_PREFIX}{clean_uid}", "1", ex=ttl)
        pipe.set(f"{PERM_CHANGED_USER_KEY_PREFIX}{clean_uid}", str(now_ms), ex=max(ttl, int(settings.AUTH_REVOCATION_TTL_SECONDS)))
        await pipe.execute()


async def restore_user_access(user_id: str, authz_version: Optional[int] = None) -> int:
    clean_uid = (user_id or "").strip()
    if not clean_uid:
        return 0
    ttl = max(600, int(settings.AUTH_REVOCATION_TTL_SECONDS))
    now_ms = int(time.time() * 1000)
    async with get_redis_client().pipeline(transaction=True) as pipe:
        pipe.delete(f"{REVOKED_USER_KEY_PREFIX}{clean_uid}")
        pipe.set(f"{PERM_CHANGED_USER_KEY_PREFIX}{clean_uid}", str(now_ms), ex=ttl)
        results = await pipe.execute()
    return int(results[0] or 0)


async def publish_user_permission_changed_to_redis(user_id: str, authz_version: Optional[int] = None) -> None:
    clean_uid = (user_id or "").strip()
    if not clean_uid:
        raise ValueError("user_id 不能为空")
    ttl = max(600, int(settings.AUTH_REVOCATION_TTL_SECONDS))
    await get_redis_client().set(f"{PERM_CHANGED_USER_KEY_PREFIX}{clean_uid}", str(int(time.time() * 1000)), ex=ttl)


def _is_iat_ms_stale(raw_perm_changed_val: Any, token_iat_ms: Optional[int]) -> bool:
    return token_iat_ms is None or int(token_iat_ms) <= int(raw_perm_changed_val)


async def get_session_auth_error(
    user_or_id: Any,
    token_iat_ms: Optional[int] = None,
    token_exp: Optional[int] = None,
    watched_doc_ids: Optional[Sequence[uuid.UUID]] = None,
) -> Optional[Literal["auth_revoked", "auth_expired"]]:
    """供活跃 SSE 长连接实时复核账号状态、双版本、Redis 吊销与目标文档权限"""
    ctx: Optional[EffectiveAuthzContext] = user_or_id if isinstance(user_or_id, EffectiveAuthzContext) else None
    clean_uid = (ctx.user_id if ctx is not None else str(user_or_id or "")).strip()
    eff_iat_ms = ctx.token_iat_ms if (ctx is not None and token_iat_ms is None) else token_iat_ms
    eff_exp = ctx.token_exp if (ctx is not None and token_exp is None) else token_exp
    if not clean_uid or eff_iat_ms is None or eff_iat_ms <= 0:
        return "auth_revoked"

    if ctx is not None:
        async with AsyncSessionLocal() as db:
            db_err = await get_db_version_and_expiry_error(db, ctx, watched_doc_ids=watched_doc_ids)
            if db_err:
                return db_err  # type: ignore[return-value]

    revoked_val, perm_changed_val = await get_redis_client().mget(
        f"{REVOKED_USER_KEY_PREFIX}{clean_uid}",
        f"{PERM_CHANGED_USER_KEY_PREFIX}{clean_uid}",
    )
    if revoked_val is not None or (perm_changed_val is not None and _is_iat_ms_stale(perm_changed_val, eff_iat_ms)):
        return "auth_revoked"
    if eff_exp is not None and int(time.time()) >= int(eff_exp):
        return "auth_expired"
    return None


async def assert_token_not_revoked_or_stale(user_id: str, token_iat_ms: Optional[int] = None) -> None:
    clean_uid = (user_id or "").strip()
    if not clean_uid:
        raise _unauthorized("【鉴权失败】缺少有效的用户标识")
    if token_iat_ms is None or token_iat_ms <= 0:
        raise _unauthorized("【鉴权失败】令牌缺少有效的毫秒级签发时间声明 (iat_ms)")
    revoked_val, perm_changed_val = await get_redis_client().mget(
        f"{REVOKED_USER_KEY_PREFIX}{clean_uid}",
        f"{PERM_CHANGED_USER_KEY_PREFIX}{clean_uid}",
    )
    if revoked_val is not None:
        raise _unauthorized("【鉴权失败】当前账号已被停用或令牌已吊销")
    if perm_changed_val is not None and _is_iat_ms_stale(perm_changed_val, token_iat_ms):
        raise _unauthorized("【鉴权失败】账号角色或部门权限已更新，请使用最新凭据重试")


async def issue_stream_ticket(user: EffectiveAuthzContext, doc_id: str, purpose: str) -> tuple[str, int]:
    if purpose not in ("preview", "events"):
        raise ValueError(f"不支持的短票用途: {purpose}")
    await assert_token_not_revoked_or_stale(user.user_id, token_iat_ms=user.token_iat_ms)
    ticket = secrets.token_urlsafe(32)
    ttl = max(15, min(300, int(settings.STREAM_TICKET_TTL_SECONDS)))
    record = {
        "cv": 1,
        "purpose": purpose,
        "doc_id": str(doc_id),
        "issued_at": int(time.time()),
        "user": user.to_ticket_snapshot(),
    }
    await get_redis_client().set(f"{STREAM_TICKET_KEY_PREFIX}{ticket}", json.dumps(record, ensure_ascii=False), ex=ttl)
    return ticket, ttl


async def verify_stream_ticket(
    ticket: str,
    expected_doc_id: str,
    expected_purpose: str,
    db: Optional[AsyncSession] = None,
) -> EffectiveAuthzContext:
    clean_ticket = (ticket or "").strip()
    if not clean_ticket:
        raise _unauthorized("【鉴权失败】缺少有效的流式访问短票")
    redis_cli = get_redis_client()
    redis_key = f"{STREAM_TICKET_KEY_PREFIX}{clean_ticket}"
    raw = await redis_cli.get(redis_key)
    if not raw:
        raise _unauthorized("【鉴权失败】流式访问短票不存在或已过期，请重新打开")

    data = json.loads(raw)
    if isinstance(data.get("cv"), bool) or data.get("cv") != 1:
        await redis_cli.delete(redis_key)
        raise _unauthorized(f"【鉴权失败】流式短票契约版本不受支持 cv={data.get('cv')}（仅接受 cv=1）")
    if data.get("doc_id") != str(expected_doc_id) or data.get("purpose") != expected_purpose:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【越权访问拦截】短票严禁跨资源或跨用途复用")
    if data.get("issued_at") is None:
        raise _unauthorized("【鉴权失败】流式短票缺少必填时间戳字段")

    issued_at = int(data["issued_at"])
    max_lifetime = max(60, int(settings.STREAM_TICKET_MAX_LIFETIME_SECONDS))
    elapsed = max(0, int(time.time()) - issued_at)
    if elapsed >= max_lifetime:
        await redis_cli.delete(redis_key)
        raise _unauthorized("【鉴权失败】单次预览会话已达最大有效时长，请重新打开文档")

    user_snap = data.get("user")
    if not isinstance(user_snap, dict) or isinstance(user_snap.get("cv"), bool) or user_snap.get("cv") != 1:
        await redis_cli.delete(redis_key)
        raise _unauthorized("【鉴权失败】流式短票用户快照非法，请重新获取")

    async def _load(session: AsyncSession) -> EffectiveAuthzContext:
        return await load_effective_authz_context(
            db=session,
            user_id=str(user_snap["user_id"]),
            tenant_id=str(user_snap["tenant_id"]),
            username=str(user_snap.get("username") or ""),
            token_authz_ver=int(user_snap["authz_ver"]),
            token_policy_epoch=int(user_snap["policy_epoch"]),
            token_iat_ms=int(user_snap["token_iat_ms"]),
            token_exp=issued_at + max_lifetime,
            delegated_agent_id=user_snap.get("delegated_agent_id"),
        )

    if db is not None:
        ctx = await _load(db)
    else:
        async with AsyncSessionLocal() as session:
            ctx = await _load(session)

    await assert_token_not_revoked_or_stale(ctx.user_id, token_iat_ms=ctx.token_iat_ms)
    if expected_purpose == "preview":
        sliding_ttl = min(max(60, int(settings.STREAM_TICKET_SLIDING_TTL_SECONDS)), max_lifetime - elapsed)
        await redis_cli.expire(redis_key, sliding_ttl)

    from rag_kb.core.logging.context import get_trace_context
    trace_ctx = get_trace_context()
    trace_ctx.user_id, trace_ctx.tenant_id = ctx.user_id, ctx.tenant_id
    return ctx


def get_jwt_public_key(token: Optional[str] = None) -> Any:
    global _PUBLIC_KEY_CACHE, _JWKS_CLIENT
    if settings.JWT_JWKS_URL:
        if _JWKS_CLIENT is None:
            _JWKS_CLIENT = jwt.PyJWKClient(settings.JWT_JWKS_URL)
        if token:
            try:
                return _JWKS_CLIENT.get_signing_key_from_jwt(token).key
            except Exception as e:
                raise _unauthorized(f"【鉴权失败】从 JWKS 获取公钥失败: {e}")
    if _PUBLIC_KEY_CACHE:
        return _PUBLIC_KEY_CACHE
    if settings.JWT_PUBLIC_KEY and settings.JWT_PUBLIC_KEY.strip():
        _PUBLIC_KEY_CACHE = settings.JWT_PUBLIC_KEY.strip()
        return _PUBLIC_KEY_CACHE
    if settings.JWT_PUBLIC_KEY_PATH:
        key_path = Path(settings.JWT_PUBLIC_KEY_PATH)
        if not key_path.is_absolute():
            from rag_kb.core.config import WORKSPACE_ROOT
            key_path = WORKSPACE_ROOT / key_path
        if key_path.is_file():
            _PUBLIC_KEY_CACHE = key_path.read_text(encoding="utf-8").strip()
            return _PUBLIC_KEY_CACHE
    raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="【鉴权中心配置致命错误】未找到有效的 JWT RS256 验签公钥！")


def verify_jwt_setup_on_startup() -> None:
    if settings.JWT_JWKS_URL:
        try:
            jwk_set = jwt.PyJWKClient(settings.JWT_JWKS_URL).get_jwk_set()
            if not jwk_set or not getattr(jwk_set, "keys", None):
                raise RuntimeError(f"JWKS 端点返回密钥列表为空: {settings.JWT_JWKS_URL}")
            return
        except Exception as e:
            raise RuntimeError(f"【启动鉴权自检失败】无法连接远程 JWKS ({settings.JWT_JWKS_URL}): {e}")
    try:
        pub_key = get_jwt_public_key()
        if not pub_key or "BEGIN PUBLIC KEY" not in str(pub_key):
            raise RuntimeError("公钥内容缺少 BEGIN PUBLIC KEY 标识")
    except Exception as e:
        raise RuntimeError(f"【启动鉴权自检失败】未配置有效的 JWT RS256 验签公钥: {e}")


async def authenticate_bearer_header(
    authorization: Optional[str] = None,
    db: Optional[AsyncSession] = None,
) -> EffectiveAuthzContext:
    """校验极简身份 RS256 JWT (cv=1) 并实时以 PostgreSQL 单一事实源加载 EffectiveAuthzContext"""
    if not authorization or not authorization.strip():
        raise _unauthorized("【鉴权失败】缺少必要的 Authorization 请求头凭据")
    parts = authorization.strip().split(" ")
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise _unauthorized("【鉴权失败】Authorization 格式必须为 Bearer <token>")

    token = parts[1]
    try:
        payload = jwt.decode(
            token,
            get_jwt_public_key(token),
            algorithms=["RS256"],
            audience=settings.JWT_AUDIENCE,
            issuer=settings.JWT_ISSUER,
            options={"require": ["exp", "iat", "iat_ms", "sub", "iss", "aud"]},
        )
    except jwt.PyJWTError as e:
        raise _unauthorized(f"【鉴权失败】JWT 令牌验签失败或已过期: {e}")

    for claim in ("sub", "username", "tenant_id", "authz_ver", "policy_epoch", "is_to_c", "cv", "typ"):
        if claim not in payload or payload[claim] is None:
            raise _unauthorized(f"【鉴权失败】JWT 载荷缺少必填字段: {claim}")
    if payload["typ"] != "access":
        raise _unauthorized(f"【鉴权失败】不支持的令牌类型: {payload['typ']}")
    cv = payload["cv"]
    if isinstance(cv, bool) or cv != 1:
        raise _unauthorized(f"【鉴权失败】不受支持的契约版本 cv={cv}（仅接受 cv=1）")
    if bool(payload["is_to_c"]):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="【访问拒绝】本系统当前版本仅面向 To B 内部员工，拒绝 To C 访问")

    try:
        int(payload["iat"])
        token_iat_ms = int(payload["iat_ms"])
        token_exp = int(payload["exp"])
        token_authz_ver = int(payload["authz_ver"])
        token_policy_epoch = int(payload["policy_epoch"])
    except (ValueError, TypeError):
        raise _unauthorized("【鉴权失败】JWT 数值/时间戳声明格式非法")

    user_id_str = str(payload["sub"]).strip()
    tenant_id_str = str(payload["tenant_id"]).strip()
    if not user_id_str or not tenant_id_str:
        raise _unauthorized("【鉴权失败】JWT sub/tenant_id 不能为空")

    # 保留 FastMCP On-Behalf-Of 受托 Agent 身份声明提取
    delegated_agent_id: Optional[str] = None
    act_claim = payload.get("act")
    if isinstance(act_claim, dict) and act_claim.get("sub"):
        delegated_agent_id = str(act_claim["sub"]).strip() or None
    else:
        for k in ("agent_id", "azp", "client_id"):
            if payload.get(k):
                delegated_agent_id = str(payload[k]).strip() or None
                break

    async def _load(session: AsyncSession) -> EffectiveAuthzContext:
        return await load_effective_authz_context(
            db=session,
            user_id=user_id_str,
            tenant_id=tenant_id_str,
            username=str(payload["username"]),
            token_authz_ver=token_authz_ver,
            token_policy_epoch=token_policy_epoch,
            token_iat_ms=token_iat_ms,
            token_exp=token_exp,
            delegated_agent_id=delegated_agent_id,
        )

    if db is not None:
        ctx = await _load(db)
    else:
        async with AsyncSessionLocal() as session:
            ctx = await _load(session)

    await assert_token_not_revoked_or_stale(ctx.user_id, token_iat_ms=token_iat_ms)

    from rag_kb.core.logging.context import get_trace_context
    trace_ctx = get_trace_context()
    trace_ctx.user_id, trace_ctx.tenant_id = ctx.user_id, ctx.tenant_id
    return ctx


async def get_current_user(authorization: Optional[str] = Header(None, alias="Authorization")) -> EffectiveAuthzContext:
    return await authenticate_bearer_header(authorization=authorization, db=None)


async def get_current_user_with_db(
    authorization: Optional[str] = Header(None, alias="Authorization"),
    db: AsyncSession = Depends(get_db),
) -> EffectiveAuthzContext:
    return await authenticate_bearer_header(authorization=authorization, db=db)


def require_permission(perm: Any) -> Callable:
    perm_val = perm.value if isinstance(perm, Permissions) else str(perm)

    async def _perm_dependency(user: EffectiveAuthzContext = Depends(get_current_user_with_db)) -> EffectiveAuthzContext:
        if not user.has_permission(perm_val):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"【权限不足】当前操作需要 [{perm_val}] 权限点，您的有效角色缺乏此权限",
            )
        return user

    return _perm_dependency
