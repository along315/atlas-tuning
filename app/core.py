"""应用的租户身份、持久化和服务间调用边界。"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, HTTPException, Request
from sqlalchemy import JSON, BigInteger, Boolean, ForeignKey, String, create_engine, event, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

PRODUCT = "atlas-tuning"
COOKIE = PRODUCT.replace("-", "_") + "_session"
ROLES = {"admin", "reviewer", "operator", "agent", "visitor"}
DATA_DIR = Path(os.getenv("ATLAS_DATA_DIR", "./data")).resolve()
DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
URL = os.getenv("DATABASE_URL") or f"sqlite:///{DATA_DIR / 'atlas.db'}"
engine = create_engine(URL, pool_pre_ping=True, connect_args={"check_same_thread": False, "timeout": 20} if URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


if URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def sqlite_rules(connection: Any, _: Any) -> None:
        """为开发库启用外键和等待锁。connection 为驱动连接，_ 为连接记录。无返回，驱动失败抛数据库异常。"""
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=20000")


class Base(DeclarativeBase):
    """统一注册应用与业务 ORM 表，支持迁移工具读取元数据。"""


class Account(Base):
    """一个账号固定属于一家店铺，权限只从服务端加载。"""

    __tablename__ = "atlas_accounts"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    username: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    shop_id: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(24))
    password_hash: Mapped[str] = mapped_column(String(255))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class LoginSession(Base):
    """保存随机会话令牌摘要，撤销和到期检查跨进程生效。"""

    __tablename__ = "atlas_sessions"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("atlas_accounts.id", ondelete="CASCADE"), index=True)
    expires: Mapped[int] = mapped_column(BigInteger, index=True)


class AuditEvent(Base):
    """业务操作审计，仅记录必要且经业务层裁剪的字段。"""

    __tablename__ = "atlas_audit"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: uuid.uuid4().hex)
    shop_id: Mapped[str] = mapped_column(String(100), index=True)
    user_id: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(160))
    resource: Mapped[str] = mapped_column(String(512))
    detail: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(BigInteger, default=lambda: int(time.time()))


@dataclass(frozen=True, slots=True)
class Actor:
    """不可修改的当前身份，避免下游使用请求体覆盖店铺或角色。"""

    user_id: str
    role: str
    shop_id: str
    name: str


def db() -> Iterator[Session]:
    """提供请求级 SQLAlchemy 会话。无参数，迭代返回 Session，连接错误由驱动抛出。"""
    with SessionLocal() as session:
        yield session


def digest(value: str) -> str:
    """计算随机令牌的存储摘要。value 为字符串，返回十六进制字符串，编码无效时抛 UnicodeError。"""
    return hashlib.sha256(value.encode()).hexdigest()


def resolve_actor(request: Request, session: Session) -> Actor:
    """根据 Request 和数据库 Session 核实调用方，返回 Actor，身份无效或禁用时抛 HTTPException。"""
    auth = request.headers.get("authorization", "")
    if auth:
        # 明确提供了错误服务身份时不得退回浏览器账号，避免意外提权。
        scheme, _, token = auth.partition(" ")
        if scheme.lower() == "bearer" and len(token) >= 32:
            for item in json.loads(os.getenv("ATLAS_SERVICES_JSON") or "[]"):
                if secrets.compare_digest(item["token"].encode(), token.encode()):
                    return Actor("service:" + item["name"], "service", item["shop_id"], item["name"])
        raise HTTPException(401, "服务凭证无效")
    token = request.cookies.get(COOKIE, "")
    if token:
        user = session.scalar(
            select(Account).join(LoginSession, LoginSession.user_id == Account.id).where(
                LoginSession.digest == digest(token), LoginSession.expires > int(time.time()), Account.enabled.is_(True)
            )
        )
        if user:
            return Actor(user.id, user.role, user.shop_id, user.name)
    raise HTTPException(401, "请先登录或重新验证身份")


def actor(request: Request) -> Actor:
    """解析 Request 对应的 Actor。无有效身份时抛 HTTPException，数据库错误向上传递。"""
    # 独立查询身份后释放连接，避免长时间流式响应占用授权查询事务。
    with SessionLocal() as session:
        return resolve_actor(request, session)


def require(*roles: str) -> Callable[..., Actor]:
    """接收允许的角色字符串，返回 FastAPI 身份依赖。调用依赖越权时抛 HTTPException。"""
    def check(me: Actor = Depends(actor)) -> Actor:
        """检查已验证的 Actor，返回原身份，角色不符抛 403。"""
        if me.role not in roles and me.role != "admin":
            raise HTTPException(403, "当前角色没有此操作权限")
        return me
    return check


def audit(session: Session, me: Actor, action: str, resource: str, detail: dict | None = None) -> None:
    """在 Session 中登记 Actor 的动作、资源标识和可选摘要字典，无返回。写入异常由提交方接收。"""
    session.add(AuditEvent(shop_id=me.shop_id, user_id=me.user_id, action=action, resource=str(resource), detail=detail or {}))


def peer(service: str, me: Actor, method: str, path: str, **kwargs: Any) -> httpx.Response:
    """按目标服务名、Actor、方法、路径与 httpx 选项发起请求，返回 Response，配置或连接异常抛 503。"""
    try:
        cfg = json.loads(os.getenv("ATLAS_PEERS_JSON") or "{}")[service][me.shop_id]
        root = cfg["url"].rstrip("/")
        parts = urlsplit(root)
        token = cfg["token"]
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username
                or parts.query or parts.fragment or len(token) < 32 or not path.startswith("/api/")):
            raise ValueError("服务配置无效")
        # 固定目标和认证头，不向重定向站点或环境代理转交服务令牌。
        headers = httpx.Headers(kwargs.pop("headers", {}))
        headers["Authorization"] = "Bearer " + token
        kwargs.pop("follow_redirects", None)
        timeout = kwargs.pop("timeout", 15)
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            return client.request(method, root + path, headers=headers, **kwargs)
    except (ValueError, KeyError, TypeError, httpx.HTTPError) as error:
        raise HTTPException(503, f"关联服务 {service} 未配置或暂时无法访问") from error
