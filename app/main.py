"""为业务 API、权限和打包后的前端提供同源服务入口。"""
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import access, domain
from .core import Base, PRODUCT, engine, trusted_origins, validate_config

logger = logging.getLogger("atlas.http")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """初始化 FastAPI 的数据库结构与可选业务任务，退出释放连接，初始化异常中止启动。"""
    try:
        validate_config()
        if os.getenv("ATLAS_BOOTSTRAP_SCHEMA", "1") == "1":
            Base.metadata.create_all(engine)
        async with AsyncExitStack() as stack:
            if hasattr(domain, "lifespan"):
                await stack.enter_async_context(domain.lifespan(app))
            yield
    finally:
        engine.dispose()


app = FastAPI(title=PRODUCT, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def write_allowed(request: Request) -> bool:
    """核对 Request 的浏览器来源和站点上下文，返回允许写入的 bool。非法来源返回 False，无预期异常。"""
    origins = request.headers.getlist("origin")
    sites = request.headers.getlist("sec-fetch-site")
    if len(origins) > 1 or len(sites) > 1 or (sites and sites[0] not in {"same-origin", "same-site"}):
        return False
    try:
        # 只有未配置白名单时才使用同源回退，防止 Host 头为显式白名单追加新来源。
        trusted = trusted_origins() or {str(request.base_url).rstrip("/")}
        if origins:
            return origins[0] in trusted
        if "referer" in request.headers:
            referer = urlsplit(request.headers["referer"])
            return f"{referer.scheme}://{referer.netloc}" in trusted
    except ValueError:
        return False
    # 浏览器的同站子域不等于同源。无浏览器元数据的客户端可用于命令行和跨仓调用。
    return not sites or sites[0] == "same-origin"


@app.middleware("http")
async def security(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """检查 Request 来源并调用异步处理函数，返回加固后的 Response，内部业务异常向上传递。"""
    request.state.request_id = uuid.uuid4().hex
    if request.method not in {"GET", "HEAD", "OPTIONS"} and not write_allowed(request):
        response = JSONResponse({"detail": "拒绝跨站写请求"}, status_code=403)
    elif len(request.headers.getlist("authorization")) > 1:
        response = JSONResponse({"detail": "认证头冲突"}, status_code=401)
    elif request.scope["path"] in {"/api/auth/login", "/api/auth/logout"} and "authorization" in request.headers:
        # 登录与退出只操作浏览器会话，不允许服务头与浏览器身份混用。
        response = JSONResponse({"detail": "请使用浏览器会话操作"}, status_code=403)
    else:
        response = await call_next(request)
    response.headers.setdefault("X-Request-ID", request.state.request_id)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers.setdefault("Content-Security-Policy", "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' https: data: blob: http://127.0.0.1:*; media-src 'self' https: blob: http://127.0.0.1:*; worker-src 'self' blob:; connect-src 'self' blob:; frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.exception_handler(SQLAlchemyError)
async def database_error(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """接收 Request 和数据库异常，仅记录关联标识与异常类型，返回脱敏的 503 响应，无预期异常。"""
    # 数据库驱动的 DETAIL 也可能含完整业务行，不能把原始异常和回溯写入常规容器日志。
    logger.error("数据库操作失败 request_id=%s error=%s", request.state.request_id, type(exc).__name__)
    return JSONResponse({"detail": "数据服务暂时不可用"}, status_code=503)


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
