"""Local FastAPI server. Liveness never depends on credentials."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from forgeagent.db.config import test_database_url
from forgeagent.runner.workspace import PROFILES

from . import auth, chat, indexes, projects, tasks
from .common import Cache, Problem, Resources


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    key = os.environ["FORGEAGENT_JWT_SECRET"]
    if len(key.encode()) < 32:
        raise ValueError("JWT signing key must be at least 32 bytes")
    db = create_async_engine(
        test_database_url(), hide_parameters=True, pool_size=5, max_overflow=0, pool_timeout=3
    )
    redis = Redis(
        host="127.0.0.1",
        port=int(os.getenv("FORGEAGENT_REDIS_PORT", "56379")),
        socket_timeout=0.5,
        socket_connect_timeout=0.5,
        retry=Retry(NoBackoff(), 0),
    )
    app.state.resources = Resources(
        db,
        Cache(redis),
        key,
        os.getenv("FORGEAGENT_ORIGIN", "http://localhost:8000"),
        os.getenv("FORGEAGENT_DEMO_REGISTER") == "1",
    )
    try:
        yield
    finally:
        app.state.resources = None
        await redis.aclose()
        await db.dispose()


app = FastAPI(title="ForgeAgent", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(projects.router)
app.include_router(tasks.router)
app.include_router(indexes.router)
app.include_router(chat.router)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


class Context:
    """Wrap ASGI directly so timeouts measure writes to the client."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        request.state.request_id = uuid4()
        started = False

        async def respond(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = str(request.state.request_id)
                headers["Cache-Control"] = "no-store"
                headers["X-Frame-Options"] = "DENY"
            await send(message)

        try:
            await self.app(scope, receive, respond)
        except (SQLAlchemyError, OSError):
            if started:
                raise
            response = await handle(request, Problem(503, "DEPENDENCY", "服务暂时不可用"))
            await response(scope, receive, respond)


app.add_middleware(Context)


@app.exception_handler(Problem)
async def handle(request: Request, error: Problem) -> JSONResponse:
    return JSONResponse(
        {
            "code": error.code,
            "message": error.message,
            "request_id": str(request.state.request_id),
            "retryable": error.status in (429, 503),
        },
        status_code=error.status,
        headers={"Retry-After": str(error.wait)} if error.wait else None,
    )


@app.exception_handler(RequestValidationError)
async def invalid(request: Request, error: RequestValidationError) -> JSONResponse:
    if any(item["type"] == "json_invalid" for item in error.errors()):
        return await handle(request, Problem(400, "INVALID_JSON", "JSON 格式错误"))
    return await handle(request, Problem(422, "INVALID_INPUT", "请检查输入字段、长度及格式"))


@app.exception_handler(HTTPException)
async def http_error(request: Request, error: HTTPException) -> JSONResponse:
    return await handle(request, Problem(error.status_code, "HTTP_ERROR", "请求路径或方法不可用"))


@app.get("/", response_class=HTMLResponse)
async def home(request: Request) -> Response:
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "registration": request.app.state.resources.registration,
            "cases": [
                dict(
                    revision=s["revision"],
                    instruction=s["instruction"],
                    test_profile=s["test_profile_id"],
                )
                for s in PROFILES.values()
            ],
        },
    )


@app.get("/healthz")
@app.get("/v1/health/live")
async def health() -> dict[str, str]:
    return {"status": "ok"}
