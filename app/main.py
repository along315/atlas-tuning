"""为业务 API、权限和打包后的前端提供同源服务入口。"""
import os
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from . import access, domain
from .core import Base, PRODUCT, engine


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """初始化 FastAPI 的数据库结构与可选业务任务，退出释放连接，初始化异常中止启动。"""
    try:
        if os.getenv("ATLAS_BOOTSTRAP_SCHEMA", "1") == "1":
            Base.metadata.create_all(engine)
        async with AsyncExitStack() as stack:
            if hasattr(domain, "lifespan"):
                await stack.enter_async_context(domain.lifespan(app))
            yield
    finally:
        engine.dispose()


app = FastAPI(title=PRODUCT, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def security(request: Request, call_next) -> Response:
    """检查 Request 来源并调用下游处理器，返回加固后的 Response，内部业务异常向上传递。"""
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        trusted = {x.strip() for x in os.getenv("ATLAS_ORIGINS", "").split(",") if x.strip()}
        trusted.add(str(request.base_url).rstrip("/"))
        if (origin and origin not in trusted) or request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "拒绝跨站写请求"}, status_code=403)
    request.state.request_id = uuid.uuid4().hex
    response = await call_next(request)
    response.headers.setdefault("X-Request-ID", request.state.request_id)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers.setdefault("Content-Security-Policy", "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' https: data: blob: http://127.0.0.1:*; media-src 'self' https: blob: http://127.0.0.1:*; worker-src 'self' blob:; connect-src 'self' blob:; frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.exception_handler(RequestValidationError)
async def validation(_: Request, exc: RequestValidationError) -> JSONResponse:
    """接收请求与参数校验异常，只返回字段位置和错误类型，避免密码或原始对话随错误回显，无额外异常。"""
    return JSONResponse({"detail": [{"loc": e["loc"], "type": e["type"]} for e in exc.errors()]}, status_code=422)


@app.get("/health")
def health() -> dict:
    """无参数，检查数据库连通性后返回状态字典，数据库异常使探针失败。"""
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"status": "ok", "service": PRODUCT}


app.include_router(access.router, prefix="/api")
app.include_router(domain.router, prefix="/api")
dist = Path(__file__).resolve().parents[1] / "web" / "dist"
if dist.is_dir():
    app.mount("/", StaticFiles(directory=dist, html=True), name="console")
