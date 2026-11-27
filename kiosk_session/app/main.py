"""FastAPI application entry point."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api.routes import router
from .database import init_db
from .engine import ApiError


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        init_db()
        yield

    app = FastAPI(
        title="Kiosk Session Control",
        version="1.0.0",
        lifespan=lifespan,
        description="Session control backend for public-library kiosks with "
                    "public/private media, credentialed handoffs, answer "
                    "revocation and occurrence-bound write tokens.")

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}})

    app.include_router(router)
    return app


app = create_app()
