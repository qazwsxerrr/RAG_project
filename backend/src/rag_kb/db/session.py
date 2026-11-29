"""src/rag_kb/db/session.py —— 数据库连接、唯一真源建表与默认租户/测试账号幂等播种。

严格连接真实 PostgreSQL 16 + pgvector，绝不降级。
"""

import uuid
from contextlib import asynccontextmanager
from typing import AsyncGenerator, List, Optional, Tuple
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from rag_kb.core.config import settings
from rag_kb.core.constants import ALL_ADMIN_PERMISSIONS, Permissions, Scope
from rag_kb.db.base import Base
from rag_kb.db.models import (
    Department,
    KnowledgeBase,
    Position,
    Role,
    SysUser,
    TenantPolicyEpoch,
    UserDepartment,
    UserRoleAssignment,
)

# 真实连接 PostgreSQL 16 数据库（高并发连接池扩容：适配 4 路并行召回与异步入库消费）
engine = create_async_engine(
    settings.async_database_url,
    echo=False,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT,
    pool_pre_ping=True,
    pool_recycle=300,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖注入：获取数据库会话"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


@asynccontextmanager
async def session_scope() -> AsyncGenerator[AsyncSession, None]:
    """提供带有自动 commit/rollback 边界的异步上下文管理器"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


INITIAL_DEPARTMENTS = [
    {"name": "公共知识库", "path": "/public", "parent_path": None, "sort_order": 0},
    {"name": "总公司", "path": "/总公司", "parent_path": None, "sort_order": 10},
    {"name": "研发中心", "path": "/总公司/研发中心", "parent_path": "/总公司", "sort_order": 20},
    {"name": "技术部", "path": "/总公司/研发中心/技术部", "parent_path": "/总公司/研发中心", "sort_order": 21},
    {"name": "产品部", "path": "/总公司/研发中心/产品部", "parent_path": "/总公司/研发中心", "sort_order": 22},
    {"name": "运营中心", "path": "/总公司/运营中心", "parent_path": "/总公司", "sort_order": 30},
    {"name": "运营部", "path": "/总公司/运营中心/运营部", "parent_path": "/总公司/运营中心", "sort_order": 31},
    {"name": "职能中心", "path": "/总公司/职能中心", "parent_path": "/总公司", "sort_order": 40},
    {"name": "人事行政部", "path": "/总公司/职能中心/人事行政部", "parent_path": "/总公司/职能中心", "sort_order": 41},
    {"name": "财务部", "path": "/总公司/职能中心/财务部", "parent_path": "/总公司/职能中心", "sort_order": 42},
    {"name": "总裁办", "path": "/总公司/总裁办", "parent_path": "/总公司", "sort_order": 50},
]

# (position_code, position_name, rank_order, default_clearance, min_clearance, max_clearance, is_locked, description)
INITIAL_POSITIONS: List[Tuple[str, str, int, int, int, int, bool, str]] = [
    ("INTERN_EXT", "实习 / 外部协作", 10, 1, 1, 1, True, "可看 L1 全员公开制度"),
    ("STAFF", "普通员工", 20, 2, 1, 2, False, "可看 L1-L2 文档"),
    ("SUPERVISOR", "部门主管", 30, 2, 2, 3, False, "默认 L2，可在 [L2, L3] 区间调整"),
    ("MANAGER", "部门经理", 40, 3, 3, 3, False, "可看有权部门/知识库内 L1-L3 文档"),
    ("DIRECTOR", "总监", 50, 3, 3, 3, False, "覆盖中心及下属多部门 L1-L3 文档"),
    ("EXECUTIVE", "公司高管", 60, 4, 4, 4, False, "满足 L1-L4 密级门槛，仍遵守知识库范围与受限库 ACL"),
]

_NON_INTERN_POSITIONS = ["STAFF", "SUPERVISOR", "MANAGER", "DIRECTOR", "EXECUTIVE"]

# (role_code, role_name, max_scope, permissions, allowed_positions)
INITIAL_ROLES: List[Tuple[str, str, str, List[str], Optional[List[str]]]] = [
    ("employee", "普通员工", Scope.DEPARTMENT.value, [Permissions.KB_RETRIEVE.value], None),
    ("accountant", "财务人员", Scope.DEPARTMENT.value, [Permissions.KB_RETRIEVE.value], None),
    (
        "developer",
        "研发工程师",
        Scope.DEPARTMENT.value,
        [
            Permissions.KB_RETRIEVE.value,
            Permissions.DOC_UPLOAD.value,
            Permissions.DOC_REVIEW.value,
            Permissions.DOC_DELETE.value,
        ],
        None,
    ),
    (
        "dept_manager",
        "部门经理",
        Scope.DEPARTMENT.value,
        [
            Permissions.KB_RETRIEVE.value,
            Permissions.DOC_UPLOAD.value,
            Permissions.DOC_REVIEW.value,
            Permissions.DOC_DELETE.value,
            Permissions.KB_MANAGE.value,
            Permissions.DOC_CLASSIFY.value,
        ],
        ["MANAGER", "DIRECTOR", "EXECUTIVE"],
    ),
    ("executive", "公司高管", Scope.ORG.value, [Permissions.KB_RETRIEVE.value], ["EXECUTIVE"]),
    (
        "security_admin",
        "安全合规管理员",
        Scope.ORG.value,
        [Permissions.KB_RETRIEVE.value, Permissions.KB_MANAGE.value, Permissions.DOC_CLASSIFY.value],
        ["DIRECTOR", "EXECUTIVE"],
    ),
    ("admin", "超级管理员", Scope.ORG.value, list(ALL_ADMIN_PERMISSIONS), _NON_INTERN_POSITIONS),
]

# 默认租户 6 个 Keycloak 测试账号及其直接角色分配
# (external_id, real_name, position_code, [(dept_path, is_primary)], [(role_code, scope, dept_path_or_none, reason)])
DEFAULT_KEYCLOAK_TEST_USERS = [
    (
        "7353fb24-423b-4588-a3ed-b2b39e1181a5",
        "admin",
        "EXECUTIVE",
        [("/总公司/研发中心/技术部", True)],
        [("admin", Scope.ORG.value, None, "测试账号初始化：系统管理员")],
    ),
    (
        "f56eb2cf-5202-40dc-836f-a75ba90aa32d",
        "developer",
        "STAFF",
        [("/总公司/研发中心/技术部", True)],
        [("developer", Scope.DEPARTMENT.value, "/总公司/研发中心/技术部", "测试账号初始化：技术部研发")],
    ),
    (
        "2dfcced8-71d0-4b46-8a73-1f38be4c3c9f",
        "accountant",
        "STAFF",
        [("/总公司/职能中心/财务部", True)],
        [("accountant", Scope.DEPARTMENT.value, "/总公司/职能中心/财务部", "测试账号初始化：财务部")],
    ),
    (
        "a8bc8ce0-8d67-40f0-925e-67dd428a082d",
        "multi_dept_staff",
        "STAFF",
        [("/总公司/研发中心/技术部", True), ("/总公司/职能中心/人事行政部", False)],
        [
            ("developer", Scope.DEPARTMENT.value, "/总公司/研发中心/技术部", "测试账号初始化：技术部研发"),
            ("employee", Scope.DEPARTMENT.value, "/总公司/职能中心/人事行政部", "测试账号初始化：人事部只读"),
        ],
    ),
    (
        "686b6044-1786-4e69-874c-ff444e41b1d1",
        "tech_manager",
        "MANAGER",
        [("/总公司/研发中心/技术部", True)],
        [("dept_manager", Scope.DEPARTMENT.value, "/总公司/研发中心/技术部", "测试账号初始化：技术部经理")],
    ),
    (
        "9ce8e6a8-baef-4705-a9f2-969c02a78828",
        "corp_exec",
        "EXECUTIVE",
        [("/总公司/总裁办", True)],
        [("executive", Scope.ORG.value, None, "测试账号初始化：总裁办高管")],
    ),
]


async def seed_tenant_defaults(session: AsyncSession, tenant_id: str) -> None:
    """为指定租户幂等播种策略版本、6 档标准职级、7 个角色模板、部门树、默认知识库（及默认租户测试账号）"""
    epoch_row = await session.get(TenantPolicyEpoch, tenant_id)
    if not epoch_row:
        session.add(TenantPolicyEpoch(tenant_id=tenant_id, policy_epoch=1))

    for code, name, rank_order, default_level, min_level, max_level, is_locked, desc in INITIAL_POSITIONS:
        pos = await session.get(Position, (tenant_id, code))
        if not pos:
            session.add(
                Position(
                    tenant_id=tenant_id,
                    position_code=code,
                    position_name=name,
                    rank_order=rank_order,
                    default_clearance_level=default_level,
                    min_clearance=min_level,
                    max_clearance=max_level,
                    is_locked=is_locked,
                    description=desc,
                )
            )

    for r_code, r_name, r_scope, r_perms, r_allowed_pos in INITIAL_ROLES:
        role = await session.get(Role, (tenant_id, r_code))
        if not role:
            session.add(
                Role(
                    tenant_id=tenant_id,
                    role_code=r_code,
                    role_name=r_name,
                    max_scope=r_scope,
                    permissions=list(r_perms),
                    allowed_positions=list(r_allowed_pos) if r_allowed_pos is not None else None,
                )
            )

    res = await session.execute(select(Department).where(Department.tenant_id == tenant_id))
    dept_by_path = {d.path: d for d in res.scalars().all()}

    for d_info in INITIAL_DEPARTMENTS:
        path = d_info["path"]
        if path in dept_by_path:
            continue
        parent = dept_by_path.get(d_info["parent_path"]) if d_info["parent_path"] else None
        dept = Department(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            parent_id=parent.id if parent else None,
            name=d_info["name"],
            path=path,
            sort_order=d_info["sort_order"],
            status="ACTIVE",
        )
        session.add(dept)
        dept_by_path[path] = dept

    await session.flush()

    kb_res = await session.execute(select(KnowledgeBase).where(KnowledgeBase.tenant_id == tenant_id))
    existing_kbs = kb_res.scalars().all()
    existing_kb_paths = {(kb.owner_dept_path, kb.visibility) for kb in existing_kbs}
    existing_kb_names = {kb.name for kb in existing_kbs}

    pub_dept = dept_by_path.get("/public")
    if pub_dept and ("/public", "PUBLIC") not in existing_kb_paths and "公司全员公共知识库" not in existing_kb_names:
        session.add(
            KnowledgeBase(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                name="公司全员公共知识库",
                description="全员公开 L1 知识库（员工手册、公开制度与公告）",
                owner_department_id=pub_dept.id,
                owner_dept_path="/public",
                visibility="PUBLIC",
                min_classification_level=1,
                default_doc_level=1,
                max_doc_level=1,
                status="ACTIVE",
                created_by="system_seed",
            )
        )
        existing_kb_names.add("公司全员公共知识库")

    for path, dept in dept_by_path.items():
        if path in ("/public", "/"):
            continue
        kb_name = f"{dept.name}知识库"
        if (path, "DEPARTMENT") in existing_kb_paths or kb_name in existing_kb_names:
            continue
        session.add(
            KnowledgeBase(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                name=kb_name,
                description=f"部门默认知识库 ({path})",
                owner_department_id=dept.id,
                owner_dept_path=path,
                visibility="DEPARTMENT",
                min_classification_level=2,
                default_doc_level=2,
                max_doc_level=4,
                status="ACTIVE",
                created_by="system_seed",
            )
        )
        existing_kb_names.add(kb_name)

    if tenant_id == settings.DEFAULT_TENANT_ID:
        for ext_id, real_name, pos_code, dept_specs, assign_specs in DEFAULT_KEYCLOAK_TEST_USERS:
            user = (
                await session.execute(
                    select(SysUser).where(
                        SysUser.tenant_id == tenant_id,
                        SysUser.id_source == "oidc:corp-sso",
                        SysUser.external_id == ext_id,
                    )
                )
            ).scalar_one_or_none()
            if user is None:
                user = (
                    await session.execute(
                        select(SysUser).where(
                            SysUser.tenant_id == tenant_id,
                            SysUser.id_source == "oidc:corp-sso",
                            func.lower(SysUser.real_name) == real_name.lower(),
                        )
                    )
                ).scalar_one_or_none()
                if user is not None:
                    user.external_id = ext_id
                    user.position_code = pos_code
                else:
                    user = SysUser(
                        id=uuid.uuid4(),
                        tenant_id=tenant_id,
                        external_id=ext_id,
                        id_source="oidc:corp-sso",
                        real_name=real_name,
                        is_active=True,
                        position_code=pos_code,
                        authz_version=1,
                    )
                    session.add(user)
                    await session.flush()

            existing_ud = (
                await session.execute(
                    select(UserDepartment).where(UserDepartment.tenant_id == tenant_id, UserDepartment.user_id == user.id)
                )
            ).scalars().all()
            if not existing_ud:
                for d_path, is_primary in dept_specs:
                    d_obj = dept_by_path.get(d_path)
                    if d_obj:
                        session.add(
                            UserDepartment(
                                id=uuid.uuid4(),
                                tenant_id=tenant_id,
                                user_id=user.id,
                                department_id=d_obj.id,
                                dept_path=d_obj.path,
                                is_primary=is_primary,
                            )
                        )

            existing_assigns = (
                await session.execute(
                    select(UserRoleAssignment).where(
                        UserRoleAssignment.tenant_id == tenant_id,
                        UserRoleAssignment.user_id == user.id,
                    )
                )
            ).scalars().all()
            if not existing_assigns:
                for r_code, scope, eff_path, reason in assign_specs:
                    eff_dept = dept_by_path.get(eff_path) if eff_path else None
                    session.add(
                        UserRoleAssignment(
                            id=uuid.uuid4(),
                            tenant_id=tenant_id,
                            user_id=user.id,
                            role_code=r_code,
                            scope=scope,
                            department_id=eff_dept.id if eff_dept else None,
                            source="SEED",
                            status="ACTIVE",
                            reason=reason,
                            granted_by="system_seed",
                        )
                    )


async def init_db():
    """初始化数据库扩展、数据表结构、HNSW/GIN 混合索引及默认租户权限基座"""
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector;"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto;"))
        await conn.run_sync(Base.metadata.create_all)

        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_docs_title_embedding
            ON rag_documents USING hnsw (title_embedding vector_cosine_ops);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_chunks_dense
            ON rag_document_chunks USING hnsw (dense_embedding vector_cosine_ops)
            WITH (m = 16, ef_construction = 64);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_chunks_gin_tsv
            ON rag_document_chunks USING gin(tsv_content);
        """))

    async with AsyncSessionLocal() as session:
        await seed_tenant_defaults(session, settings.DEFAULT_TENANT_ID)
        await session.commit()
