"""FastAPI application entrypoint."""

# 应用生命周期集中管理数据库、MCP、检查点与长期记忆资源，避免请求内重复创建连接。

import asyncio
import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

# psycopg3 的异步连接不兼容 Windows 默认 ProactorEventLoop；必须在 Uvicorn 创建事件循环前切换。
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from agent.agent_factory import create_agent_service
from agent.translator_token_provider import TranslatorTokenProvider
from agent.checkpointer import create_checkpointer_context
from api.router import router
from config.load_settings import load_settings
from config.settings import Settings
from core.errors import DomainError
from common.httpx_client import HttpxClient
from core.logging_config import configure_logging
from core.request_context import request_id_var
from core.startup_secrets import resolve_runtime_secrets
from database.engine import create_engine
from mcp_runtime.mcp_client_manager import McpClientManager
from mcp_runtime.mcp_header_resolver import McpHeaderResolver
from observability.langfuse_observability import LangfuseObservability
from services.knowledge_service import KnowledgeService
from services.memory_service import MemoryService
from services.quota_service import QuotaService
from sandbox.workspace_cleanup import gke_workspace_cleanup_loop

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, database_url: str | None = None) -> FastAPI:
    """Create an application with resources owned by its lifespan."""
    configured_settings = settings

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 延迟到服务实际启动时读取 YAML，避免模块导入或测试依赖本机私密环境变量。
        runtime_settings = configured_settings or load_settings()
        knowledge_engine = None
        knowledge = runtime_settings.tools.knowledge
        if knowledge is not None:
            knowledge_engine = create_async_engine(
                knowledge.database_url.get_secret_value(),
                pool_pre_ping=True,
                hide_parameters=True,
                connect_args={
                    "server_settings": {
                        "default_transaction_read_only": "on",
                        "statement_timeout": "5000",
                    },
                },
            )
        try:
            async with application_resources(app, runtime_settings, knowledge_engine):
                yield
        finally:
            if knowledge_engine is not None:
                await knowledge_engine.dispose()

    @asynccontextmanager
    async def application_resources(
        app: FastAPI, runtime_settings: Settings, knowledge_engine: AsyncEngine | None
    ):
        configure_logging(runtime_settings)
        app.state.runtime_secrets = await resolve_runtime_secrets(runtime_settings)
        app.state.httpx_client = None
        app.state.translator_token_provider = None
        if runtime_settings.tools.danaan_json_schema_url is not None or runtime_settings.agent.token_auth is not None:
            app.state.httpx_client = HttpxClient(runtime_settings.tools.root_ca_path)
            logger.info("httpx_client_initialized root_ca_path=%s", runtime_settings.tools.root_ca_path)
        if runtime_settings.agent.token_auth is not None:
            if app.state.httpx_client is None:
                raise RuntimeError("HTTP client is required for translator token authentication")
            app.state.translator_token_provider = TranslatorTokenProvider(
                runtime_settings.agent.token_auth,
                app.state.runtime_secrets.require_translator_service_account_password(),
                app.state.httpx_client,
            )
        knowledge_service = None
        knowledge = runtime_settings.tools.knowledge
        if knowledge is not None:
            if knowledge_engine is None or app.state.translator_token_provider is None:
                raise RuntimeError("Knowledge search requires PostgreSQL and translator token authentication")
            knowledge_service = KnowledgeService(
                knowledge,
                knowledge_engine,
                app.state.httpx_client.async_client,
                app.state.translator_token_provider,
            )
        app.state.langfuse_observability = None
        if runtime_settings.langfuse.enabled:
            app.state.langfuse_observability = LangfuseObservability(
                runtime_settings.langfuse,
                runtime_settings.agent_env,
                app.state.runtime_secrets,
            )
            logger.info("langfuse_initialized environment=%s base_url=%s", runtime_settings.agent_env, runtime_settings.langfuse.base_url)
        engine = create_async_engine(database_url, pool_pre_ping=True) if database_url else create_engine(runtime_settings)
        app.state.settings = runtime_settings
        app.state.ready = False
        app.state.engine = engine
        app.state.session_factory = async_sessionmaker(engine, expire_on_commit=False)
        # In the production single-instance deployment, a process restart interrupts
        # every in-flight stream.  Release their durable quota reservations before
        # accepting traffic again.  Tests inject a database URL before schema setup.
        if database_url is None:
            async with app.state.session_factory() as session:
                recovered = await QuotaService(session, runtime_settings.agent).recover_startup_reservations()
                if recovered:
                    logger.warning("quota_startup_recovery_complete count=%s", recovered)
        app.state.mcp_manager = McpClientManager(
            runtime_settings,
            McpHeaderResolver(
                runtime_settings,
                app.state.runtime_secrets,
                app.state.translator_token_provider,
            ),
        )
        await app.state.mcp_manager.start()
        logger.info("application_resources_initializing env=%s", runtime_settings.agent_env)
        if database_url is None:
            async with create_checkpointer_context(runtime_settings) as checkpointer:
                await checkpointer.setup()
                app.state.checkpointer = checkpointer
                from langgraph.store.postgres import AsyncPostgresStore

                async with AsyncPostgresStore.from_conn_string(runtime_settings.psycopg_url) as memory_store:
                    await memory_store.setup()
                    app.state.memory_service = MemoryService(memory_store)
                    app.state.agent_service = create_agent_service(
                        runtime_settings,
                        app.state.mcp_manager,
                        app.state.memory_service,
                        app.state.runtime_secrets,
                        app.state.langfuse_observability,
                        app.state.httpx_client,
                        checkpointer,
                        app.state.session_factory,
                        app.state.translator_token_provider,
                        knowledge_service=knowledge_service,
                    )
                    app.state.workspace_cleanup_task = None
                    workspace_service = getattr(app.state.agent_service, "gke_workspace_service", None)
                    if workspace_service is not None:
                        app.state.workspace_cleanup_task = asyncio.create_task(
                            gke_workspace_cleanup_loop(app.state.session_factory, workspace_service)
                        )
                    logger.info("application_resources_ready persistence=postgres")
                    app.state.ready = True
                    try:
                        yield
                    finally:
                        app.state.ready = False
                        if app.state.workspace_cleanup_task is not None:
                            app.state.workspace_cleanup_task.cancel()
                        if app.state.httpx_client is not None:
                            await app.state.httpx_client.close()
                        if app.state.langfuse_observability is not None:
                            await app.state.langfuse_observability.close()
                        await app.state.mcp_manager.close()
                        await engine.dispose()
        else:
            from langgraph.store.memory import InMemoryStore

            app.state.checkpointer = None
            app.state.memory_service = MemoryService(InMemoryStore())
            app.state.agent_service = create_agent_service(
                runtime_settings,
                app.state.mcp_manager,
                app.state.memory_service,
                app.state.runtime_secrets,
                app.state.langfuse_observability,
                app.state.httpx_client,
                session_factory=app.state.session_factory,
                translator_token_provider=app.state.translator_token_provider,
                knowledge_service=knowledge_service,
            )
            app.state.workspace_cleanup_task = None
            workspace_service = getattr(app.state.agent_service, "gke_workspace_service", None)
            if workspace_service is not None:
                app.state.workspace_cleanup_task = asyncio.create_task(
                    gke_workspace_cleanup_loop(app.state.session_factory, workspace_service)
                )
            logger.info("application_resources_ready persistence=in_memory")
            app.state.ready = True
            try:
                yield
            finally:
                app.state.ready = False
                if app.state.workspace_cleanup_task is not None:
                    app.state.workspace_cleanup_task.cancel()
                if app.state.httpx_client is not None:
                    await app.state.httpx_client.close()
                if app.state.langfuse_observability is not None:
                    await app.state.langfuse_observability.close()
                await app.state.mcp_manager.close()
                await engine.dispose()

    app = FastAPI(title="Danaan AI Assistant", lifespan=lifespan)
    app.include_router(router)

    @app.get("/health", include_in_schema=False)
    async def health(request: Request) -> JSONResponse:
        """返回资源是否已完成初始化；此探针接口不需要认证。"""
        if not request.app.state.ready:
            return JSONResponse(status_code=503, content={"status": "not_ready"})
        return JSONResponse(content={"status": "ok"})

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
        logger.warning(
            "api_domain_error",
            extra={"fields": {"code": exc.code, "status_code": exc.status_code, "path": request.url.path}},
        )
        return JSONResponse(
            status_code=exc.status_code, content={"code": exc.code, "message": exc.message}
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        """Return a stable validation error without logging potentially sensitive request bodies."""
        logger.warning(
            "api_validation_failed",
            extra={"fields": {"path": request.url.path, "error_count": len(exc.errors())}},
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"code": "VALIDATION_ERROR", "message": "Request validation failed"},
        )

    @app.exception_handler(HTTPException)
    async def http_error_handler(request: Request, exc: HTTPException) -> JSONResponse:
        """Record protocol-level errors while preserving their intentional HTTP status."""
        logger.warning(
            "api_http_error",
            extra={"fields": {"path": request.url.path, "status_code": exc.status_code}},
        )
        message = exc.detail if isinstance(exc.detail, str) else "Request failed"
        return JSONResponse(status_code=exc.status_code, content={"code": "HTTP_ERROR", "message": message})

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, _: Exception) -> JSONResponse:
        """Log unanticipated failures with a support ID without exposing implementation details."""
        error_id = str(uuid.uuid4())
        logger.exception(
            "api_unhandled_error",
            extra={"fields": {"error_id": error_id, "method": request.method, "path": request.url.path}},
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"code": "INTERNAL_ERROR", "message": "Internal server error", "error_id": error_id},
        )

    @app.middleware("http")
    async def request_logging(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID", str(uuid.uuid4()))
        token = request_id_var.set(request_id)
        request.state.request_id = request_id
        started = time.perf_counter()
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            logger.info(
                "http_request_completed",
                extra={
                    "fields": {
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": response.status_code,
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                    }
                },
            )
            return response
        finally:
            request_id_var.reset(token)

    return app


app = create_app()


def start_server() -> None:
    """以模块方式启动本地 Uvicorn 服务。"""
    # Windows 下必须显式指定 SelectorEventLoop。部分 Uvicorn 版本会直接创建 ProactorEventLoop，
    # 从而绕过模块导入阶段设置的 event loop policy，导致 psycopg3 异步 Checkpointer 无法启动。
    import uvicorn

    logger.info("server_starting host=0.0.0.0 port=38085")
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=38085,
        loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
        app_dir=str(Path(__file__).resolve().parent),
    )


if __name__ == "__main__":
    start_server()
