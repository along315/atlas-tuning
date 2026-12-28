"""管理登录、服务端会话撤销、跨店隔离和授权审计查询。"""
import secrets
import time
import re
from threading import BoundedSemaphore

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import BigInteger, Integer, String, delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from .core import (
    Account, Actor, AuditEvent, Base, COOKIE, LoginSession, ROLES, actor, audit, db,
    digest, require, secure_cookie, session_digest,
)

router = APIRouter()
hasher = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)
DUMMY = hasher.hash(secrets.token_urlsafe(32))
TTL = 8 * 3600
# 每次口令校验使用约 32 MiB，避免登录高峰占满工作进程的所有内存与线程。
VERIFY_SLOTS = BoundedSemaphore(4)


def public_identity(me: Actor) -> dict:
    """将已验证的 Actor 映射为兼容登录与会话查询的四字段字典，不包含内部链路信息，无业务异常。"""
    return {"user_id": me.user_id, "role": me.role, "shop_id": me.shop_id, "name": me.name}


class LoginRate(Base):
    """记录短窗口登录次数，跨工作进程共享并自动回收过期行。"""

    __tablename__ = "atlas_login_rate"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    hits: Mapped[int] = mapped_column(Integer)
    until: Mapped[int] = mapped_column(BigInteger, index=True)


class Login(BaseModel):
    """接收账号和秘密字符串，验证失败响应不回显请求体。"""

    username: str = Field(min_length=1, max_length=100)
    password: SecretStr = Field(min_length=1, max_length=512)


def check_rate(session: Session, key: str, now: int, limit: int) -> None:
    """按摘要键、秒时间和次数上限原子计数，操作给定 Session。无返回，超限抛 429。"""
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(LoginRate).values(key=key, hits=1, until=now + 300)
    hits = session.scalar(stmt.on_conflict_do_update(
        index_elements=[LoginRate.key], set_={"hits": LoginRate.hits + 1}
    ).returning(LoginRate.hits))
    if hits > limit:
        session.commit()
        raise HTTPException(429, "登录尝试过多，请稍后重试", headers={"Retry-After": "300"})


@router.post("/auth/login")
def login(body: Login, request: Request, response: Response, session: Session = Depends(db)) -> dict:
    """校验 Login、Request 来源和 Session，给 Response 设置 Cookie，返回身份字典，失败抛 401 或 429。"""
    now = int(time.time())
    ip = request.client.host if request.client else "unknown"
    username = body.username.strip()
    session.execute(delete(LoginRate).where(LoginRate.until <= now))
    check_rate(session, digest("ip:" + ip), now, 180)
    key = digest(f"user:{ip}:{username}")
    check_rate(session, key, now, 12)
    # 多个出口地址上的同一账号也需要总上限。仅持久化用户名摘要，成功登录后重新计数。
    account_key = digest("account:" + username)
    check_rate(session, account_key, now, 36)
    session.commit()
    # 只保留凭据快照，释放读事务后再执行高开销校验，避免占用连接和阻塞重置操作。
    snapshot = session.execute(select(Account.id, Account.password_hash, Account.enabled, Account.role, Account.shop_id).where(
        Account.username == username)).one_or_none()
    session.rollback()
    # 对不存在的账号也执行等价的验证工作，不通过响应提示泄露注册状态。
    if not VERIFY_SLOTS.acquire(blocking=False):
        raise HTTPException(429, "登录验证繁忙，请稍后重试", headers={"Retry-After": "2"})
    try:
        hasher.verify(snapshot.password_hash if snapshot else DUMMY, body.password.get_secret_value())
    except (InvalidHashError, VerificationError):
        raise HTTPException(401, "账号或密码错误") from None
    finally:
        VERIFY_SLOTS.release()
    if not snapshot or not snapshot.enabled or snapshot.role not in ROLES:
        raise HTTPException(401, "账号或密码错误")
    # 在发放会话的同一事务复核凭据并锁定该行。条件更新同时兼容无行锁语法的 SQLite。
    # 重置先完成会导致条件失配，重置在后则会等待本次提交并撤销刚生成的会话。
    user = session.scalar(update(Account).where(
        Account.id == snapshot.id, Account.username == username, Account.enabled.is_(True),
        Account.password_hash == snapshot.password_hash, Account.role == snapshot.role, Account.shop_id == snapshot.shop_id,
    ).values(enabled=True).returning(Account).execution_options(populate_existing=True))
    if user is None:
        raise HTTPException(401, "账号或密码错误")
    now = int(time.time())
    token = secrets.token_urlsafe(40)
    session.execute(delete(LoginRate).where(LoginRate.key.in_([key, account_key])))
    session.execute(delete(LoginSession).where(LoginSession.expires <= now))
    if old := request.cookies.get(COOKIE):
        session.execute(delete(LoginSession).where(LoginSession.digest == session_digest(old)))
    session.add(LoginSession(user_id=user.id, digest=session_digest(token), expires=now + TTL))
    me = Actor(user.id, user.role, user.shop_id, user.name)
    audit(session, me, "login", user.id)
    session.commit()
    response.set_cookie(COOKIE, token, max_age=TTL, httponly=True, samesite="strict",
                        secure=secure_cookie(), path="/")
    return public_identity(me)


@router.post("/auth/logout")
def logout(request: Request, response: Response, session: Session = Depends(db)) -> dict:
    """从 Request 读取令牌，在 Session 和 Response 同时撤销，返回状态字典，数据库异常回滚。"""
    token = request.cookies.get(COOKIE)
    if token:
        session.execute(delete(LoginSession).where(LoginSession.digest == session_digest(token)))
        session.commit()
    response.delete_cookie(COOKIE, path="/", secure=secure_cookie(), httponly=True, samesite="strict")
    return {"ok": True}


@router.get("/auth/me")
def current(me: Actor = Depends(actor)) -> dict:
    """返回 Actor 身份字典，身份缺失由依赖抛 401。"""
    return public_identity(me)


@router.get("/audit")
def events(me: Actor = Depends(require("reviewer")), session: Session = Depends(db),
           limit: int = 50, offset: int = 0, trace_id: str | None = None) -> dict:
    """按 Actor 店铺从 Session 分页读取审计，整数 limit 和 offset 限制范围，可选追踪串筛选；返回字典，越权或参数无效抛 HTTPException。"""
    if limit not in range(1, 201) or not 0 <= offset <= 100000:
        raise HTTPException(422, "分页范围不合法")
    query = select(AuditEvent).where(AuditEvent.shop_id == me.shop_id)
    if trace_id is not None:
        if not re.fullmatch(r"[0-9a-f]{32}", trace_id):
            raise HTTPException(422, "追踪标识格式无效")
        query = query.where(AuditEvent.resource == trace_id, AuditEvent.action.in_(("access.denied", "access.service")))
    rows = session.scalars(query.order_by(
        AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(limit).offset(offset))
    return {"items": [{"id": e.id, "action": e.action, "resource": e.resource, "user_id": e.user_id,
                       "detail": e.detail, "created_at": e.created_at} for e in rows]}
