from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
import asyncio
import hashlib
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.config import Settings
from app.domain.models import DomainError
from app.repositories.sqlite import SQLiteRepository
from app.services.announcements import AnnouncementService
from app.services.catalog import CatalogService
from app.services.draw_service import DrawService
from app.services.mysekai import MysekaiService
from app.services.pjsk_intel import PjskIntelStore
from app.services.pjsk_intel import pump_deliveries as pump_pjsk_intel_deliveries
from app.services.stats_cache import StatsCache
from app.web.api import router
from app.web.pjsk_intel_api import internal_router as pjsk_intel_internal_router
from app.web.pjsk_intel_api import query_router as pjsk_intel_query_router
from app.web.mysekai_api import capture_router as mysekai_capture_router
from app.web.mysekai_api import watch_router as mysekai_watch_router
from app.web.mysekai_api import internal_router as mysekai_internal_router
from app.web.mysekai_api import router as mysekai_router
from app.web.errors import (
    domain_error_handler,
    error_response,
    http_error_handler,
    unexpected_error_handler,
    validation_error_handler,
)
from app.web.rate_limit import SlidingWindowLimiter
from app.web.sessions import SessionManager


logger = logging.getLogger(__name__)

# uvicorn only configures its own loggers; application INFO records need a root handler.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


@dataclass(slots=True)
class Services:
    announcements: AnnouncementService
    catalog: CatalogService
    repository: SQLiteRepository
    sessions: SessionManager
    draws: DrawService
    visitor_limiter: SlidingWindowLimiter
    ip_limiter: SlidingWindowLimiter
    stats_cache: StatsCache
    mysekai: MysekaiService
    mysekai_auth_limiter: SlidingWindowLimiter
    mysekai_submit_limiter: SlidingWindowLimiter
    pjsk_intel: PjskIntelStore


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    announcements = AnnouncementService(settings.announcements_path)
    catalog = CatalogService(settings.content_dir, settings.images_dir)
    repository = SQLiteRepository(settings.database_path)
    services = Services(
        announcements=announcements,
        catalog=catalog,
        repository=repository,
        sessions=SessionManager(repository, secure=settings.cookie_secure),
        draws=DrawService(
            catalog,
            repository,
            cooldown_seconds=settings.draw_cooldown_seconds,
        ),
        visitor_limiter=SlidingWindowLimiter(limit=30),
        ip_limiter=SlidingWindowLimiter(limit=60),
        stats_cache=StatsCache(settings.stats_cache_seconds),
        mysekai=MysekaiService(settings, repository),
        mysekai_auth_limiter=SlidingWindowLimiter(limit=5, window_seconds=300),
        mysekai_submit_limiter=SlidingWindowLimiter(limit=10, window_seconds=300),
        pjsk_intel=PjskIntelStore(settings),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if announcements.path.exists():
            try:
                announcements.load()
            except Exception:
                logger.exception("Announcement file could not be loaded; starting without announcements")
        catalog.load()
        await repository.initialize()
        # pjsk-intel：建表 + 启动发布队列泵（§12.5；推送失败自动重试）。
        await services.pjsk_intel.initialize()
        pump_task = asyncio.create_task(
            pump_pjsk_intel_deliveries(services.pjsk_intel, settings)
        )
        try:
            yield
        finally:
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)

    application = FastAPI(
        title="抽派生",
        version="0.1.0",
        docs_url=None if settings.environment == "production" else "/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    application.state.services = services
    application.state.settings = settings
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))
    application.add_exception_handler(DomainError, domain_error_handler)
    application.add_exception_handler(RequestValidationError, validation_error_handler)
    application.add_exception_handler(HTTPException, http_error_handler)
    application.add_exception_handler(Exception, unexpected_error_handler)

    @application.middleware("http")
    async def security_middleware(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            # Token-authenticated, non-browser callers: the Bot and the mobile
            # capture module send no Origin and carry a Bearer token instead.
            is_capture_upload = request.url.path.startswith("/harukiproxy/v3/")
            is_token_api = is_capture_upload or request.url.path in {
                "/internal/v1/mysekai/bind",
                "/internal/v1/mysekai/unbind",
                "/internal/v1/mysekai/switch-role",
                "/internal/v1/mysekai/gate",
                "/internal/v1/mysekai/watch",
                "/internal/v1/mysekai/watch-materials",
                "/internal/v1/mysekai/watch-materials/remove",
                "/internal/v1/mysekai/watch-status",
                "/internal/v1/mysekai/watch-reset",
                "/internal/v1/mysekai/watch-expire",
                "/internal/v1/mysekai/fixture-list",
                "/internal/v1/mysekai/talk-list",
                "/internal/v1/mysekai/music-record",
                "/internal/v1/mysekai/convert",
                "/internal/v1/mysekai/convert-watch",
                "/internal/v1/mysekai/convert-ack",
                "/internal/v1/mysekai/convert-reset",
                "/internal/v1/mysekai/convert-done",
                "/internal/v1/mysekai/latest-capture",
                "/internal/v1/mysekai/visits",
                "/internal/v1/mysekai/material-catalog",
                "/internal/v1/mysekai/help",
                "/internal/v1/mysekai/birthday-progress",
                "/internal/v1/mysekai/highlight-status",
                "/internal/v1/mysekai/highlight-set",
                "/internal/v1/mysekai/highlight-remove",
                "/internal/v1/mysekai/highlight-clear",
                "/internal/v1/mysekai/catalog-link",
                "/internal/v1/mysekai/master-update",
                "/internal/v1/mysekai/sync",
                "/internal/v1/mysekai/watch-link",
                "/internal/v1/pjsk-intel/ingest",
                "/internal/v1/pjsk-intel/run-status",
                "/internal/v1/pjsk-intel/source-state",
                "/internal/v1/pjsk-intel/latest",
                "/internal/v1/pjsk-intel/history",
                "/internal/v1/pjsk-intel/health",
                "/api/v1/mysekai/ingest",
                "/api/v1/mysekai/ingest-convert",
            }
            if not is_token_api:
                origin = request.headers.get("origin")
                if origin not in settings.allowed_origins:
                    return error_response(403, "invalid_origin", "请求来源不被允许")
            # The capture module posts the encrypted response body as-is.
            is_binary_upload = is_capture_upload or request.url.path in {
                "/api/v1/mysekai/ingest",
                "/api/v1/mysekai/ingest-convert",
            }
            if (
                request.method in {"POST", "PUT", "PATCH"}
                and not is_binary_upload
                and not request.headers.get("content-type", "").lower().startswith("application/json")
            ):
                return error_response(415, "json_required", "请求体必须使用 JSON")
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'sha256-UP0QZg7irvSMvOBz9mH2PIIE28+57UiavRfeVea0l3g='; script-src 'self'; connect-src 'self'; frame-ancestors 'none'"
        if request.url.path.startswith("/static/") and request.url.path.endswith((".html", ".css", ".js")):
            response.headers["Cache-Control"] = "no-cache"
        return response

    application.include_router(router)
    application.include_router(mysekai_router)
    application.include_router(mysekai_internal_router)
    application.include_router(mysekai_capture_router)
    application.include_router(mysekai_watch_router)
    application.include_router(pjsk_intel_internal_router)
    application.include_router(pjsk_intel_query_router)
    application.mount("/static", StaticFiles(directory=settings.project_root / "app" / "static"), name="static")
    application.mount("/content", StaticFiles(directory=settings.images_dir / "paro_avatars"), name="content")

    @application.get("/roomlist/watch", include_in_schema=False)
    async def watch_page():
        return FileResponse(
            settings.project_root / "app" / "static" / "watch.html",
            media_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    @application.get("/healthz")
    async def healthcheck():
        content_ok = True
        try:
            catalog.snapshot
        except Exception:
            content_ok = False
        database_ok = await repository.healthcheck()
        healthy = content_ok and database_ok
        return JSONResponse(
            status_code=200 if healthy else 503,
            content={"status": "ok" if healthy else "unhealthy", "database": database_ok, "content": content_ok},
        )

    @application.get("/")
    def index() -> HTMLResponse:
        static_dir = settings.project_root / "app" / "static"
        page = (static_dir / "index.html").read_text(encoding="utf-8")
        for filename in ("app.css", "profile-export.css", "profile-export.js", "export-image.js", "app.js"):
            version = hashlib.sha256((static_dir / filename).read_bytes()).hexdigest()[:16]
            page = page.replace(f'/static/{filename}"', f'/static/{filename}?v={version}"')
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    # 入口名故意中性化，避免被搜到；首页不再挂链接，只私下分发。
    @application.get("/roomlist")
    def roomlist_index() -> HTMLResponse:
        static_dir = settings.project_root / "app" / "static"
        page = (static_dir / "mysekai.html").read_text(encoding="utf-8")
        for filename in ("app.css", "mysekai.css", "mysekai.js"):
            version = hashlib.sha256((static_dir / filename).read_bytes()).hexdigest()[:16]
            page = page.replace(f'/static/{filename}"', f'/static/{filename}?v={version}"')
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    return application


app = create_app()
