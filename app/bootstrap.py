"""独立初始化生产账号或显式加载隔离环境的合成样本。"""
import argparse
import getpass
import os
import re

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import domain
from .access import LoginRate, hasher
from .core import (
    Account, Actor, AuditEvent, Base, LoginSession, PRODUCT, ROLES, SAMPLE_ROLES, SessionLocal,
    audit, digest, engine, validate_config, validate_store,
)


def create_user(session: Session, username: str, name: str, role: str, shop: str, password: str, reset: bool = False) -> None:
    """传入数据库会话、账号、显示名、角色、店铺、口令与可选重置标志。无返回，冲突或输入无效抛 ValueError。"""
    if not re.fullmatch(r"[A-Za-z0-9._@-]{1,100}", username) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", shop):
        raise ValueError("账号或店铺格式不正确")
    if role not in ROLES or not 12 <= len(password) <= 512 or not 1 <= len(name.strip()) <= 120:
        raise ValueError("请提供有效角色、显示名和 12 至 512 位的口令")
    if not password.strip() or any(c in password for c in ("\r", "\n", "\x00")):
        raise ValueError("请使用单行非空口令")
    old = session.scalar(select(Account).where(Account.username == username).with_for_update())
    if old:
        if not reset or old.shop_id != shop or old.role != role:
            raise ValueError("账号已存在，重置时必须指定原店铺和角色")
        old.password_hash = hasher.hash(password)
        session.execute(delete(LoginRate).where(LoginRate.key == digest("account:" + username)))
        session.execute(delete(LoginSession).where(LoginSession.user_id == old.id))
    else:
        if reset:
            raise ValueError("找不到待重置的账号")
        old = Account(username=username, name=name.strip(), role=role, shop_id=shop, password_hash=hasher.hash(password))
        session.add(old)
        session.flush()
    operator = Actor("system:bootstrap", "admin", shop, "部署账号管理")
    audit(session, operator, "account.reset" if reset else "account.created", old.id, {"role": role})


def manage_account(session: Session, username: str, role: str, shop: str, action: str) -> int:
    """按会话、账号、角色、店铺和维护动作字符串处理已有身份，返回撤销会话数，身份冲突、非法动作或末位管理员停用抛 ValueError。"""
    if action not in {"disable", "enable", "revoke"} or role not in ROLES:
        raise ValueError("账号维护动作或角色无效")
    where = (Account.username == username, Account.role == role, Account.shop_id == shop)
    # SQLite 不支持行锁，使用条件更新串行化维护操作。PostgreSQL 对管理员按主键顺序取锁，防止并行停用最后两人。
    if session.get_bind().dialect.name == "sqlite":
        session.execute(update(Account).where(*where).values(enabled=Account.enabled))
    if role == "admin" and action == "disable":
        admins = session.scalars(select(Account.username).where(
            Account.shop_id == shop, Account.role == "admin", Account.enabled.is_(True)
        ).order_by(Account.id).limit(2).with_for_update()).all()
        if admins == [username]:
            raise ValueError("不可停用本店最后一个可用管理员")
    target = session.scalar(select(Account).where(*where).with_for_update().execution_options(populate_existing=True))
    if target is None:
        raise ValueError("账号、角色与店铺不匹配")
    if action != "revoke":
        target.enabled = action == "enable"
    # 启用时也撤销历史令牌，旧浏览器不会因为重新开放账号而恢复访问权限。
    removed = session.execute(delete(LoginSession).where(LoginSession.user_id == target.id)).rowcount
    operator = Actor("system:bootstrap", "admin", shop, "部署账号管理")
    audit(session, operator, "account." + action, target.id, {"role": role, "revoked": removed})
    return removed


def main() -> None:
    """读取命令行参数与环境口令并提交事务，无返回。参数错误终止，业务或数据库异常使整次初始化回滚。"""
    parser = argparse.ArgumentParser()
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--seed", action="store_true")
    commands.add_argument("--reset-password", action="store_true")
    commands.add_argument("--manage", choices=("disable", "enable", "revoke"))
    parser.add_argument("--username")
    parser.add_argument("--role", choices=sorted(ROLES))
    parser.add_argument("--shop")
    parser.add_argument("--name")
    args = parser.parse_args()
    validate_config()
    if os.getenv("ATLAS_BOOTSTRAP_SCHEMA", "1") == "1":
        Base.metadata.create_all(engine)
    with SessionLocal.begin() as session:
        validate_store(session)
        if args.seed:
            if os.getenv("ATLAS_ENV") == "production":
                parser.error("生产部署禁止写入合成样本")
            secret = os.getenv("ATLAS_SEED_PASSWORD", "")
            if not secret or any((args.username, args.name, args.role, args.shop)):
                parser.error("合成数据需要独立的 ATLAS_SEED_PASSWORD，不能与账号管理混用")
            # 直接调用模块也要保护已有业务库。逐表只探测一行，不读取正文，任何非空表都不能混入演练数据。
            for table in Base.metadata.sorted_tables:
                if session.scalar(select(1).select_from(table).limit(1)):
                    parser.error("合成初始化仅允许全新空库，禁止混入既有账号或业务记录")
            for suffix in ("a", "b"):
                shop = f"shop-{suffix}"
                for role, name in SAMPLE_ROLES.items():
                    create_user(session, f"{role}-{suffix}", name, role, shop, secret)
                session.flush()
                domain.seed(session, shop)
            # 与初始化同事务提交，避免将演示卷改名后当作正式业务库继续使用。
            session.add(AuditEvent(id="seed:" + PRODUCT, shop_id="shop-a", user_id="system:bootstrap",
                                   action="deployment.sample", resource=PRODUCT, detail={}))
        elif args.manage:
            if not all((args.username, args.role, args.shop)) or args.name:
                parser.error("账号维护需要原账号、店铺和角色")
            manage_account(session, args.username, args.role, args.shop, args.manage)
        else:
            if not all((args.username, args.role, args.shop)) or not (args.name or args.reset_password):
                parser.error("请提供 --username、--role、--shop、--name")
            secret = os.getenv("ATLAS_PASSWORD") or getpass.getpass("输入新口令 ")
            create_user(session, args.username, args.name or args.username, args.role, args.shop, secret, args.reset_password)


if __name__ == "__main__":
    try:
        main()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    except IntegrityError:
        raise SystemExit("账号初始化与现有记录冲突，操作已回滚") from None
