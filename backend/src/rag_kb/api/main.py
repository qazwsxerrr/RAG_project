"""src/rag_kb/api/main.py —— FastAPI 应用入口，负责应用装配、BM25 索引预热与异步生命周期管理。"""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from rag_kb.api.admin import router as admin_router
from rag_kb.api.auth import router as auth_router
from rag_kb.api.knowledge_bases import router as knowledge_bases_router
from rag_kb.api.retrieval import router as retrieval_router
from rag_kb.api.routes import router as documents_router, router_chunks as chunks_router
from rag_kb.api.sessions import router as sessions_router
from rag_kb.api.system import router as system_router
from rag_kb.core.config import settings
from rag_kb.db.session import AsyncSessionLocal, init_db


async def _safe_await(coro) -> None:
    try:
        await coro
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理器"""
    from rag_kb.api.deps import verify_jwt_setup_on_startup
    from rag_kb.api.system import hydrate_llm_health_tracker_from_db
    from rag_kb.core.logging import setup_logging
    from rag_kb.core.network.http_pool import close_http_pools
    from rag_kb.core.redis_client import close_redis_clients, verify_redis_on_startup
    from rag_kb.graph.build import close_postgres_checkpointer, init_postgres_checkpointer
    from rag_kb.services.mcp import get_mcp_http_app
    from rag_kb.services.pipeline.ingest_queue import ingest_queue_service
    from rag_search.bm25_index import close_bm25_indices, init_bm25_indices

    setup_logging()
    verify_jwt_setup_on_startup()
    checkpointer_ready, worker_started = False, False
    try:
        await init_db()
        await init_postgres_checkpointer()
        checkpointer_ready = True
        await verify_redis_on_startup()
        await ingest_queue_service.start_worker()
        worker_started = True
        await hydrate_llm_health_tracker_from_db()
        async with AsyncSessionLocal() as bm25_db:
            await init_bm25_indices(bm25_db)
        mcp_http_app = get_mcp_http_app()
    except BaseException:
        if worker_started:
            await _safe_await(ingest_queue_service.stop_worker())
        try:
            close_bm25_indices()
        except Exception:
            pass
        await _safe_await(close_redis_clients())
        if checkpointer_ready:
            await _safe_await(close_postgres_checkpointer())
        await _safe_await(close_http_pools())
        raise

    try:
        async with mcp_http_app.lifespan(app):
            yield
    finally:
        await ingest_queue_service.stop_worker()
        close_bm25_indices()
        await close_postgres_checkpointer()
        await close_http_pools()
        await close_redis_clients()


def create_app() -> FastAPI:
    """FastAPI 工厂方法"""
    app = FastAPI(
        title="企业级多模态 RAG 知识库系统", version="2.0.0",
        description="基于 LangGraph 1.2+ 的企业级多模态 RAG 架构后端 API 服务",
        docs_url="/docs", redoc_url="/redoc", lifespan=lifespan,
    )
    from rag_kb.core.logging import TraceLoggingMiddleware
    app.add_middleware(TraceLoggingMiddleware)
    app.add_middleware(
        CORSMiddleware, allow_origins=settings.CORS_ORIGINS, allow_credentials=True,
        allow_methods=["*"], allow_headers=["*"],
    )

    prefix = settings.API_V1_PREFIX
    for r in (auth_router, admin_router, knowledge_bases_router, retrieval_router, documents_router, chunks_router, sessions_router, system_router):
        app.include_router(r, prefix=prefix)

    from rag_kb.services.mcp import get_mcp_http_app
    app.mount("/mcp", get_mcp_http_app())

    @app.get("/health", tags=["监控"])
    @app.get(f"{prefix}/health", tags=["监控"])
    async def health_check():
        try:
            async with AsyncSessionLocal() as session:
                await session.execute(text("SELECT 1"))
            db_status = "online"
        except Exception as e:
            db_status = f"error: {e}"
        try:
            from rag_kb.core.redis_client import check_redis_health
            redis_status = await check_redis_health()
        except Exception as e:
            redis_status = f"error: {e}"
        oss_ok = bool(settings.COS_SECRET_ID and settings.COS_SECRET_KEY and settings.COS_REGION and settings.COS_BUCKET)
        return {
            "status": "ok" if (db_status == "online" and redis_status == "online") else "degraded",
            "app_name": "rag_kb_enterprise", "version": "2.0.0", "engine": "LangGraph 1.2+",
            "db_status": db_status, "redis_status": redis_status,
            "oss_status": "online" if oss_ok else "unconfigured",
            "model_name": settings.active_model_name, "embedding_model": settings.EMBEDDING_MODEL,
        }

    @app.get("/", tags=["监控"])
    async def root():
        return {"message": "Welcome to Enterprise Multimodal RAG API (LangGraph Edition)", "docs_url": "/docs", "version": "2.0.0"}

    return app


app = create_app()

if __name__ == "__main__":
    import sys, uvicorn
    uvicorn.run(
        "rag_kb.api.main:app", host=settings.HOST, port=settings.PORT, reload=settings.DEBUG,
        access_log=False, loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
    )
