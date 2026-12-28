"""应用的租户身份、持久化和服务间调用边界。"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, HTTPException, Request
from sqlalchemy import JSON, BigInteger, Boolean, ForeignKey, String, create_engine, event, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

PRODUCT = "atlas-tuning"
ROLES = {"admin", "reviewer", "operator", "agent", "visitor"}
SAMPLE_ROLES = {"admin": "平台管理员", "operator": "运营专员", "reviewer": "审核主管",
                "agent": "销售顾问", "visitor": "访客"}
DATA_DIR = Path(os.getenv("ATLAS_DATA_DIR", "./data")).resolve()
DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
URL = os.getenv("DATABASE_URL") or f"sqlite:///{DATA_DIR / 'atlas.db'}"
engine = create_engine(URL, pool_pre_ping=True, hide_parameters=True, connect_args={"check_same_thread": False, "timeout": 20} if URL.startswith("sqlite") else {})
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
    # 追踪标识随已认证身份传递，在线程池内不依赖线程局部变量，也不参与身份相等比较。
    trace_id: str = field(default="", compare=False, repr=False)


def db() -> Iterator[Session]:
    """提供请求级 SQLAlchemy 会话。无参数，迭代返回 Session，连接错误由驱动抛出。"""
    with SessionLocal() as session:
        yield session


def digest(value: str) -> str:
    """计算随机令牌的存储摘要。value 为字符串，返回十六进制字符串，编码无效时抛 UnicodeError。"""
    return hashlib.sha256(value.encode()).hexdigest()


# 数据库地址和目录在引擎初始化时冻结，与本次进程的连接配置保持一致。
_INSTANCE_FALLBACK = json.dumps([str(DATA_DIR), engine.url.drivername, engine.url.host, engine.url.port, engine.url.database])


def session_cookie() -> str:
    """无参数，返回部署隔离的 Cookie 名称字符串，实例标识不合法时抛 ValueError。"""
    identifier = os.getenv("ATLAS_INSTANCE_ID")
    if identifier is None:
        # 直接运行时以独立数据目录和库位置区分实例。口令轮换不应改变实例身份。
        identifier = _INSTANCE_FALLBACK
    elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", identifier):
        raise ValueError("ATLAS_INSTANCE_ID 需为 1 至 96 位字母、数字、下划线或连字符，首位是字母或数字")
    return PRODUCT.replace("-", "_") + "_session_" + digest(identifier)[:24]


# 浏览器不按端口隔离 Cookie。只识别本实例的名称，不读写上版无实例区分的旧 Cookie。
COOKIE = session_cookie()


def session_digest(token: str) -> str:
    """将令牌字符串与当前实例共同绑定，返回服务端会话摘要字符串，编码失败抛 UnicodeError。"""
    return digest(f"session:v2:{COOKIE}:{token}")


def bind_actor(request: Request, identity: Actor) -> Actor:
    """将认证身份与当前请求的可信链路关联并返回 Actor，非法外部追踪值自动丢弃，无业务异常。"""
    trace_id = getattr(request.state, "atlas_trace_id", None) or uuid.uuid4().hex
    values = request.headers.getlist("x-atlas-trace-id")
    # 只有本机服务名册中已验证且可识别的服务允许延续上游链路，浏览器和重复头永不采信。
    if (identity.role == "service" and identity.name in _SERVICE_CODES and len(values) == 1
            and re.fullmatch(r"[0-9a-f]{32}", values[0])):
        trace_id = values[0]
    bound = Actor(identity.user_id, identity.role, identity.shop_id, identity.name, trace_id)
    request.state.atlas_trace_id = trace_id
    request.state.atlas_actor = bound
    return bound


# 权限仅取自受信的入站凭据和实际应用名，不能由 URL 参数或业务正文指定。
_PRODUCTS = (
    "atlas-agentsafety", "atlas-conversations", "atlas-evals", "atlas-harness", "atlas-gateway",
    "atlas-advisor", "atlas-studio", "atlas-assets", "atlas-clips", "atlas-coach", "atlas-tuning",
)
_CODES = {name: f"P{number:02d}" for number, name in enumerate(_PRODUCTS, start=1)}
_SERVICE_CODES = {alias: code for name, code in _CODES.items() for alias in (name, code)}
_ID = r"[A-Za-z0-9_:-]{1,128}"
# 每条规则列出目标、方法、整段路径和允许调用者。未列出的操作一律拒绝服务账号。
_SERVICE_RULES = {
    "P01": (("POST", "/api/check", {"P04", "P05", "P06"}),),
    "P02": (
        ("GET", "/api/knowledge/search", {"P01", "P04", "P06", "P10"}),
        ("GET", "/api/knowledge/" + _ID, {"P10"}),
        ("POST", "/api/ingest", {"P06", "P08", "P09"}),
        ("GET", "/api/exports", {"P06", "P10", "P11"}),
        ("GET", "/api/exports/rag", {"P06"}),
        ("GET", "/api/exports/exam", {"P10"}),
        ("GET", "/api/exports/(?:sharegpt|alpaca|openai|dpo)", {"P11"}),
    ),
    "P03": (
        ("POST", "/api/cases", {"P06", "P11"}),
        ("POST", "/api/models/compare", {"P11"}),
        ("GET", "/api/runs/" + _ID, {"P05"}),
    ),
    "P04": (("POST", "/api/runs", {"P03", "P06"}),),
    "P05": (("POST", "/api/v1/chat/completions", {"P03", "P04", "P06", "P07", "P10"}),),
    "P06": (("POST", "/api/chat", {"P03"}),),
    "P08": (
        ("GET", "/api/search", {"P04", "P06"}),
        ("GET", "/api/media/" + _ID, {"P04", "P06"}),
        ("HEAD", "/api/media/" + _ID, {"P04", "P06"}),
        ("POST", "/api/assets/import", {"P07", "P09"}),
    ),
    "P11": (
        ("GET", "/api/deployment", {"P05", "P06"}),
        ("POST", "/api/preview", {"P05", "P06"}),
        ("POST", "/api/compare", {"P03"}),
        ("POST", "/api/v1/chat/completions", {"P05"}),
    ),
}


def service_allowed(name: str, target: str, method: str, path: str) -> bool:
    """按调用方名称、目标仓名、方法和已解码路径四个 str 判定权限，返回 bool，无预期异常。"""
    if (method, path) == ("GET", "/api/auth/me"):
        return True
    code = _SERVICE_CODES.get(name)
    return any(method == verb and code in callers and re.fullmatch(pattern, path) is not None
               for verb, pattern, callers in _SERVICE_RULES.get(_CODES.get(target), ()))


def flag(key: str, default: bool) -> bool:
    """读取 key 字符串指定的布尔开关，缺省沿用 default 布尔值，返回 bool，不认识的值抛 ValueError。"""
    value = os.getenv(key, "1" if default else "0")
    if value not in {"0", "1"}:
        raise ValueError(f"{key} 仅允许 0 或 1")
    return value == "1"


def secure_cookie() -> bool:
    """无参数，返回 Cookie 是否强制 HTTPS 的 bool，非法配置或生产环境降级抛 ValueError。"""
    enabled = flag("ATLAS_SECURE_COOKIE", True)
    if not enabled and os.getenv("ATLAS_ENV") == "production":
        raise ValueError("生产环境必须启用 Secure Cookie")
    return enabled


def endpoint(value: str, allow_http: bool) -> str:
    """校验服务地址字符串和允许明文的布尔标志，返回规范根地址 str，地址错误抛脱敏 ValueError。"""
    try:
        parts = urlsplit(value)
        # 主机、端口和协议必须能被网络库一致解析，拒绝用户信息、附带路径和歧义分隔符。
        if (parts.hostname and parts.port != 0 and parts.username is None
                and parts.scheme in ({"http", "https"} if allow_http else {"https"})
                and parts.path in {"", "/"} and not re.search(r"[\\?#\s\x00-\x1f\x7f]", value)
                and "*" not in parts.netloc and not parts.netloc.endswith(":")):
            return value.rstrip("/")
    except (ValueError, TypeError, AttributeError, UnicodeError):
        pass
    raise ValueError("服务地址或来源配置无效，请检查协议、主机和端口")


def trusted_origins() -> set[str]:
    """无参数，返回配置的浏览器来源字符串集合，非空配置出现空项或无效地址时抛 ValueError。"""
    raw = os.getenv("ATLAS_ORIGINS", "").strip()
    return {endpoint(item.strip(), not secure_cookie()) for item in raw.split(",")} if raw else set()


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """从 JSON 字段对列表构造字典并检查重名，返回 dict，字段冲突抛 ValueError。"""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("服务配置中的字段重复")
    return result


def configuration(key: str, default: str) -> Any:
    """读取配置键与默认 JSON 字符串，返回解析后的对象，错误时抛不含原文的 ValueError。"""
    try:
        return json.loads(os.getenv(key, default), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        raise ValueError(f"{key} 不是有效的唯一字段 JSON") from None


def validate_identity(name: str, shop: str, token: str, seen: set[str]) -> None:
    """校验名称、店铺、令牌三个字符串，并更新已用令牌集合。无返回，格式非法或重复抛 ValueError。"""
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name)
            or not isinstance(shop, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", shop)
            or not isinstance(token, str) or not re.fullmatch(r"[!-~]{32,512}", token)
            or token in seen):
        raise ValueError("服务名称、店铺或令牌无效，令牌不得复用")
    seen.add(token)


def services() -> list[dict[str, str]]:
    """无参数，返回经验证的入站服务字典列表，配置错误或令牌重复抛 ValueError。"""
    entries = configuration("ATLAS_SERVICES_JSON", "[]")
    if not isinstance(entries, list):
        raise ValueError("ATLAS_SERVICES_JSON 必须是列表")
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"name", "shop_id", "token"}:
            raise ValueError("入站服务字段不完整或存在未知字段")
        # 同一身份可以同时持有两枚不同的令牌，保证轮换时无需中断服务。
        validate_identity(entry["name"], entry["shop_id"], entry["token"], seen)
    return entries


def peer_config(service: str, shop: str, cfg: dict, seen: set[str]) -> tuple[str, str]:
    """按服务名 str、店铺 str、配置字典和令牌集合校验目标，返回地址及令牌二元组，配置错误抛 ValueError。"""
    if not isinstance(cfg, dict) or set(cfg) != {"url", "token"}:
        raise ValueError("出站目标必须配置地址与独立令牌")
    validate_identity(service, shop, cfg["token"], seen)
    return endpoint(cfg["url"], flag("ATLAS_ALLOW_HTTP_PEERS", not secure_cookie())), cfg["token"]


def validate_config() -> None:
    """无参数，在建表及启动任务前核查运行配置和双向服务凭证，无返回，配置不一致抛 ValueError。"""
    mode = os.getenv("ATLAS_ENV", "development")
    if mode not in {"production", "development", "test"}:
        raise ValueError("ATLAS_ENV 应为 production、development 或 test")
    if mode == "production" and (not os.getenv("DATABASE_URL") or engine.dialect.name != "postgresql"):
        raise ValueError("生产环境必须显式配置 PostgreSQL 数据库")
    if mode == "production" and os.getenv("ATLAS_SEED_PASSWORD"):
        raise ValueError("生产实例不得加载样本初始化口令")
    secure_cookie()
    if session_cookie() != COOKIE:
        raise ValueError("实例标识已变化，请重启应用后再登录")
    # 来源地址由 Uvicorn 在明确声明的代理上解析，业务端不读取客户端自行提供的转发头。
    proxies = os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
    if proxies:
        try:
            networks = [ipaddress.ip_network(value.strip()) for value in proxies.split(",")]
            if any(net.prefixlen == 0 or net.network_address.is_multicast for net in networks):
                raise ValueError
        except ValueError:
            raise ValueError("FORWARDED_ALLOW_IPS 只能列出明确受信的代理地址或网段") from None
    flag("ATLAS_ALLOW_HTTP_PEERS", False)
    flag("ATLAS_BOOTSTRAP_SCHEMA", True)
    trusted_origins()
    seen = {entry["token"] for entry in services()}
    targets = configuration("ATLAS_PEERS_JSON", "{}")
    if not isinstance(targets, dict):
        raise ValueError("ATLAS_PEERS_JSON 必须按服务和店铺配置")
    for name, shops in targets.items():
        if not isinstance(shops, dict) or not shops:
            raise ValueError("出站服务没有配置店铺")
        for shop, cfg in shops.items():
            peer_config(name, shop, cfg, seen)


def validate_store(session: Session) -> None:
    """在给定 SQLAlchemy 会话中复核正式库来源，成功返回空，检测到内置演示库抛 ValueError，读库错误向上传递。"""
    if os.getenv("ATLAS_ENV") != "production":
        return
    # 新版种子留有固定的初始化事件。旧版本以两店的整组预置账号做兼容识别，不因单个同名管理员误伤正式库。
    if session.get(AuditEvent, "seed:" + PRODUCT) is not None:
        raise ValueError("当前为已标记的演示库，正式部署必须从审核后的数据初始化")
    baseline = {(f"{role}-{suffix}", name, role, f"shop-{suffix}")
                for role, name in SAMPLE_ROLES.items() for suffix in ("a", "b")}
    rows = session.execute(select(Account.username, Account.name, Account.role, Account.shop_id).where(
        Account.username.in_([row[0] for row in baseline])).limit(len(baseline)))
    if set(rows) == baseline:
        raise ValueError("当前数据库保留完整演示账号组，禁止切换为正式环境")


def resolve_actor(request: Request, session: Session) -> Actor:
    """根据 Request 和数据库 Session 核实调用方，返回 Actor，身份无效、越权或配置错误时抛 HTTPException。"""
    authorizations = request.headers.getlist("authorization")
    if authorizations:
        # 明确提供了错误服务身份时不得退回浏览器账号，避免意外提权。
        scheme, _, token = authorizations[0].partition(" ")
        if len(authorizations) == 1 and scheme.lower() == "bearer" and 32 <= len(token) <= 512:
            try:
                identities = services()
            except ValueError:
                raise HTTPException(503, "服务认证配置不可用") from None
            for item in identities:
                if secrets.compare_digest(item["token"].encode(), token.encode()):
                    # 权限拒绝同样需要知道发起服务和归属店铺，先绑定已验证身份，再判断资源权限。
                    identity = bind_actor(request, Actor("service:" + item["name"], "service", item["shop_id"], item["name"]))
                    if not service_allowed(item["name"], PRODUCT, request.method, request.scope["path"]):
                        raise HTTPException(403, "服务没有此操作权限")
                    return identity
        raise HTTPException(401, "服务凭证无效")
    token = request.cookies.get(COOKIE, "")
    if token:
        user = session.scalar(
            select(Account).join(LoginSession, LoginSession.user_id == Account.id).where(
                LoginSession.digest == session_digest(token), LoginSession.expires > int(time.time()), Account.enabled.is_(True)
            )
        )
        if user and user.role in ROLES:
            return bind_actor(request, Actor(user.id, user.role, user.shop_id, user.name))
    raise HTTPException(401, "请先登录或重新验证身份")


def actor(request: Request) -> Actor:
    """解析 Request 对应的 Actor。无有效身份时抛 HTTPException，数据库错误向上传递。"""
    # 独立查询身份后释放连接，避免长时间流式响应占用授权查询事务。
    with SessionLocal() as session:
        return resolve_actor(request, session)


def require(*roles: str) -> Callable[..., Actor]:
    """接收允许的角色字符串，返回 FastAPI 身份依赖。调用依赖越权时抛 HTTPException。"""
    def check(me: Actor = Depends(actor)) -> Actor:
        """检查已验证的 Actor 的角色，返回 Actor，越权时抛 HTTPException。"""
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
        cfg = configuration("ATLAS_PEERS_JSON", "{}")[service][me.shop_id]
        root, token = peer_config(service, me.shop_id, cfg, set())
        if not path.startswith("/api/") or any(piece in {".", ".."} for piece in path.split("/")):
            raise ValueError("服务路径无效")
        # 固定目标和认证头，不向重定向站点或环境代理转交服务令牌。
        headers = httpx.Headers(kwargs.pop("headers", {}))
        headers["Authorization"] = "Bearer " + token
        # 头部由认证上下文覆盖，业务调用方不能用自带的同名字段改写链路。
        headers["X-Atlas-Trace-ID"] = me.trace_id if re.fullmatch(r"[0-9a-f]{32}", me.trace_id) else uuid.uuid4().hex
        kwargs.pop("follow_redirects", None)
        timeout = kwargs.pop("timeout", 15)
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            return client.request(method, root + path, headers=headers, **kwargs)
    except (ValueError, KeyError, TypeError, httpx.HTTPError, httpx.InvalidURL):
        raise HTTPException(503, f"关联服务 {service} 未配置或暂时无法访问") from None
