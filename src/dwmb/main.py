from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.responses import Response
from starlette.types import Scope

from dwmb.api import api_router
from dwmb.config import get_settings
from dwmb.db.session import dispose_engine, get_sessionmaker
from dwmb.media import MediaError, get_storage
from dwmb.services.demo_seed import seed_demo_data
from dwmb.services.errors import DomainError
from dwmb.services.seed import seed_defaults


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    async with get_sessionmaker()() as session:
        await seed_defaults(session)
        if settings.seed_demo_data:
            await seed_demo_data(session)
    yield
    await dispose_engine()


class RevalidatingStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code < 400:
            response.headers["Cache-Control"] = "no-cache"
        return response


def create_app() -> FastAPI:
    settings = get_settings()
    application = FastAPI(
        title="DWMB lite API",
        version=settings.app_version,
        description="Локальная медиатека: сущности, граф связей, списки, поиск, провайдеры.",
        lifespan=lifespan,
    )

    @application.exception_handler(DomainError)
    async def domain_error_handler(_: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "code": exc.code, **exc.extra},
        )

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "Ошибка валидации запроса",
                "code": "request_validation_error",
                "errors": exc.errors(),
            },
        )

    @application.get("/healthz", tags=["service"])
    async def healthz() -> dict[str, str]:
        async with get_sessionmaker()() as session:
            await session.execute(text("SELECT 1"))
        return {"status": "ok", "app": settings.app_name, "version": settings.app_version}

    application.include_router(api_router, prefix="/api/v1")

    if settings.static_dir.exists():
        application.mount(
            "/static", RevalidatingStaticFiles(directory=str(settings.static_dir)), name="static"
        )

    @application.get("/media/{path:path}", include_in_schema=False)
    async def media_files(path: str) -> FileResponse:
        storage = get_storage()
        try:
            target = storage.resolve(path)
        except MediaError as exc:
            raise HTTPException(status_code=404, detail="Файл не найден") from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail="Файл не найден")
        return FileResponse(target, headers={"Cache-Control": "public, max-age=86400"})

    from dwmb.web.routes import router as web_router

    application.include_router(web_router)
    return application


app = create_app()
