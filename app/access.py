"""管理登录、服务端会话撤销、跨店隔离和授权审计查询。"""
import os
import secrets
import time
from dataclasses import asdict

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import BigInteger, Integer, String, delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from .core import Account, Actor, AuditEvent, Base, COOKIE, LoginSession, actor, audit, db, digest, require

router = APIRouter()
hasher = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)
DUMMY = hasher.hash(secrets.token_urlsafe(32))
TTL = 8 * 3600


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
    session.commit()
    user = session.scalar(select(Account).where(Account.username == username))
    # 对不存在的账号也执行等价的验证工作，不通过响应提示泄露注册状态。
    try:
        hasher.verify(user.password_hash if user else DUMMY, body.password.get_secret_value())
    except VerificationError:
        raise HTTPException(401, "账号或密码错误") from None
    if not user or not user.enabled:
        raise HTTPException(401, "账号或密码错误")
    token = secrets.token_urlsafe(40)
    session.execute(delete(LoginRate).where(LoginRate.key == key))
    session.execute(delete(LoginSession).where(LoginSession.expires <= now))
    if old := request.cookies.get(COOKIE):
        session.execute(delete(LoginSession).where(LoginSession.digest == digest(old)))
    session.add(LoginSession(user_id=user.id, digest=digest(token), expires=now + TTL))
    me = Actor(user.id, user.role, user.shop_id, user.name)
    audit(session, me, "login", user.id)
    session.commit()
    response.set_cookie(COOKIE, token, max_age=TTL, httponly=True, samesite="strict",
                        secure=os.getenv("ATLAS_SECURE_COOKIE", "1") == "1", path="/")
    return asdict(me)


@router.post("/auth/logout")
def logout(request: Request, response: Response, session: Session = Depends(db)) -> dict:
    """从 Request 读取令牌，在 Session 和 Response 同时撤销，返回状态字典，数据库异常回滚。"""
    token = request.cookies.get(COOKIE)
    if token:
        session.execute(delete(LoginSession).where(LoginSession.digest == digest(token)))
        session.commit()
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/me")
def current(me: Actor = Depends(actor)) -> dict:
    """返回 Actor 身份字典，身份缺失由依赖抛 401。"""
    return asdict(me)


@router.get("/audit")
def events(me: Actor = Depends(require("reviewer")), session: Session = Depends(db),
           limit: int = 50, offset: int = 0) -> dict:
    """按 Actor 店铺从 Session 分页读取审计，返回字典，越权或页码无效抛 403 或 422。"""
    if limit not in range(1, 201) or not 0 <= offset <= 100000:
        raise HTTPException(422, "分页范围不合法")
    rows = session.scalars(select(AuditEvent).where(AuditEvent.shop_id == me.shop_id).order_by(
        AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(limit).offset(offset))
    return {"items": [{"id": e.id, "action": e.action, "resource": e.resource, "user_id": e.user_id,
                       "detail": e.detail, "created_at": e.created_at} for e in rows]}
