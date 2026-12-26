"""FastAPI 应用入口。"""
from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.agent.intent import HybridIntentClassifier
from app.agent.orchestrator import Orchestrator
from app.api.routes import auth as auth_routes
from app.api.routes import cache as cache_routes
from app.api.routes import chat as chat_routes
from app.api.routes import kb as kb_routes
from app.api.routes import sql as sql_routes
from app.api.routes import system as system_routes
from app.api.routes import write as write_routes
from app.auth.service import AuthService
from app.cache.semantic_cache import SemanticCache
from app.context import AppContext
from app.core.config import get_settings
from app.core.exceptions import AppError, RateLimitError
from app.core.limits import AsyncRWLock, ConcurrencyGate, TokenBucketRateLimiter
from app.core.logging import get_logger, set_request_context, setup_logging
from app.db.engine import (
    dispose_engines,
    get_app_engine,
    get_business_engine,
    get_write_engine,
    init_app_db,
)
from app.db.executor import SQLExecutor
from app.db.schema import SchemaCatalog
from app.db.schema_index import SchemaIndex
from app.db.template_usage import TemplateUsageStore
from app.db.versions import VersionManager
from app.llm.service import LLMService
from app.rag.knowledge_base import KB_COLLECTION, KnowledgeBase
from app.text2sql.generator import SQLGenerator
from app.text2sql.optimizer import SQLOptimizer
from app.text2sql.templates import (
    TemplateRegistry,
    TemplateSelector,
    load_filter_values,
)
from app.write.actions import WriteRegistry
from app.write.service import WriteService
from app.vector.embeddings import get_embedder
from app.vector.store import VectorIndexer, get_vector_store

logger = get_logger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web" / "static"


def build_context() -> AppContext:
    settings = get_settings()
    settings.ensure_dirs()
    init_app_db(settings)

    business_engine = get_business_engine(settings)
    write_engine = get_write_engine(settings)
    app_engine = get_app_engine(settings)

    version_manager = VersionManager(app_engine)
    rw_lock = AsyncRWLock(
        settings.write_max_waiting, settings.write_lock_timeout_seconds
    )
    auth = AuthService(app_engine, settings)

    catalog = SchemaCatalog(
        business_engine,
        descriptions_path=settings.rag_dir.parent / "schema_descriptions.json",
    )
    if not catalog.tables:
        logger.warning(
            "业务库中没有表。请先执行 `python scripts/bootstrap.py` 初始化演示数据。"
        )

    embedder = get_embedder(settings)
    store = get_vector_store(settings)
    indexer = VectorIndexer(store, embedder)

    schema_index = SchemaIndex(catalog, store, indexer)
    if catalog.tables:
        schema_index.build()

    knowledge = KnowledgeBase(store, embedder, app_engine, settings)
    if store.count(KB_COLLECTION) == 0 and settings.rag_dir.exists():
        report = knowledge.ingest_dir()
        logger.info("startup auto-ingest knowledge: %s", report.to_dict())

    version_manager.ensure_tables(catalog.table_names)
    filter_values = load_filter_values(business_engine)
    cache = SemanticCache(
        store,
        embedder,
        app_engine,
        settings,
        filter_values=filter_values,
        version_manager=version_manager,
    )
    executor = SQLExecutor(
        business_engine,
        settings,
        rw_lock=rw_lock,
        version_manager=version_manager,
    )
    optimizer = SQLOptimizer(catalog, settings)
    llm = LLMService(settings)
    generator = SQLGenerator(llm, catalog, executor.guard, settings)
    templates = TemplateRegistry(
        template_file=settings.template_file,
        filter_values=filter_values,
        embedder=embedder,
        usage_store=TemplateUsageStore(app_engine),
    )
    template_selector = TemplateSelector(
        templates, llm, settings, catalog.dialect
    )
    write_registry = WriteRegistry(filter_values=filter_values)
    write_service = WriteService(
        business_engine=write_engine,
        app_engine=app_engine,
        registry=write_registry,
        version_manager=version_manager,
        cache=cache,
        rw_lock=rw_lock,
        settings=settings,
    )
    auth.ensure_bootstrap_admin()
    auth.cleanup_tokens()
    write_service.cleanup_proposals()
    classifier = HybridIntentClassifier(llm, settings.intent_rule_fast_path)
    limiter = TokenBucketRateLimiter(settings.rate_limit_rpm, settings.rate_limit_burst)
    gate = ConcurrencyGate(
        settings.llm_max_concurrency, settings.max_queue_size, settings.queue_timeout_seconds
    )

    orchestrator = Orchestrator(
        settings=settings,
        llm=llm,
        catalog=catalog,
        schema_index=schema_index,
        knowledge=knowledge,
        cache=cache,
        executor=executor,
        optimizer=optimizer,
        generator=generator,
        templates=templates,
        template_selector=template_selector,
        write_service=write_service,
        classifier=classifier,
        limiter=limiter,
        gate=gate,
        app_engine=app_engine,
    )
    return AppContext(
        settings=settings,
        llm=llm,
        store=store,
        embedder=embedder,
        catalog=catalog,
        schema_index=schema_index,
        knowledge=knowledge,
        cache=cache,
        executor=executor,
        optimizer=optimizer,
        generator=generator,
        templates=templates,
        template_selector=template_selector,
        auth=auth,
        version_manager=version_manager,
        rw_lock=rw_lock,
        write_registry=write_registry,
        write_service=write_service,
        classifier=classifier,
        limiter=limiter,
        gate=gate,
        orchestrator=orchestrator,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(settings.log_level)
    logger.info("starting %s v%s", settings.app_name, settings.app_version)
    context = build_context()
    app.state.ctx = context
    logger.info(
        "ready | llm=%s vector=%s tables=%d kb_chunks=%d",
        context.llm.mode,
        context.store.backend,
        len(context.catalog.tables),
        context.knowledge.stats()["chunks"],
    )
    try:
        yield
    finally:
        await context.llm.close()
        dispose_engines()
        logger.info("shutdown complete")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="端云一体化的对话式数据查询智能体：意图路由 + Text-to-SQL + RAG + 语义缓存",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        set_request_context(request_id, request.headers.get("X-User-ID", "-"))
        started = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Process-Time-Ms"] = str(elapsed_ms)
        return response

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError):
        headers = {}
        if isinstance(exc, RateLimitError):
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.to_dict()},
            headers=headers,
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception):
        logger.exception("未处理异常: %s", exc)
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "internal_error", "message": "服务内部错误"}},
        )

    prefix = settings.api_prefix
    app.include_router(auth_routes.router, prefix=prefix)
    app.include_router(write_routes.router, prefix=prefix)
    app.include_router(chat_routes.router, prefix=prefix)
    app.include_router(system_routes.router, prefix=prefix)
    app.include_router(cache_routes.router, prefix=prefix)
    app.include_router(kb_routes.router, prefix=prefix)
    app.include_router(sql_routes.router, prefix=prefix)

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index():
        index_path = WEB_DIR / "index.html"
        if index_path.exists():
            return FileResponse(
                index_path,
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        return JSONResponse(
            {"message": "AISQL API 已启动，前端静态文件缺失，请访问 /docs"}
        )

    return app


app = create_app()
