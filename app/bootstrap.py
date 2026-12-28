"""独立初始化生产账号或显式加载隔离环境的合成样本。"""
import argparse
import getpass
import os
import re

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import domain
from .access import hasher
from .core import Account, Base, LoginSession, ROLES, SessionLocal, engine, validate_config


def create_user(session: Session, username: str, name: str, role: str, shop: str, password: str, reset: bool = False) -> None:
    """传入数据库会话、账号、显示名、角色、店铺、口令与可选重置标志。无返回，冲突或输入无效抛 ValueError。"""
    if not re.fullmatch(r"[A-Za-z0-9._@-]{1,100}", username) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", shop):
        raise ValueError("账号或店铺格式不正确")
    if role not in ROLES or not 12 <= len(password) <= 512 or not 1 <= len(name.strip()) <= 120:
        raise ValueError("请提供有效角色、显示名和 12 至 512 位的口令")
    old = session.scalar(select(Account).where(Account.username == username).with_for_update())
    if old:
        if not reset or old.shop_id != shop or old.role != role:
            raise ValueError("账号已存在，重置时必须指定原店铺和角色")
        old.password_hash = hasher.hash(password)
        session.execute(delete(LoginSession).where(LoginSession.user_id == old.id))
    else:
        if reset:
            raise ValueError("找不到待重置的账号")
        session.add(Account(username=username, name=name, role=role, shop_id=shop, password_hash=hasher.hash(password)))


def main() -> None:
    """读取命令行参数与环境口令并提交事务，无返回。参数错误终止，业务或数据库异常使整次初始化回滚。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", action="store_true")
    parser.add_argument("--reset-password", action="store_true")
    parser.add_argument("--username")
    parser.add_argument("--role", choices=sorted(ROLES))
    parser.add_argument("--shop")
    parser.add_argument("--name")
    args = parser.parse_args()
    validate_config()
    if os.getenv("ATLAS_BOOTSTRAP_SCHEMA", "1") == "1":
        Base.metadata.create_all(engine)
    with SessionLocal.begin() as session:
        if args.seed:
            if os.getenv("ATLAS_ENV") == "production":
                parser.error("生产部署禁止写入合成样本")
            secret = os.getenv("ATLAS_SEED_PASSWORD", "")
            if not secret or args.reset_password or args.username:
                parser.error("合成数据需要独立的 ATLAS_SEED_PASSWORD，不能与账号管理混用")
            if session.scalar(select(Account.id).limit(1)):
                parser.error("合成初始化仅允许空账号库，禁止覆写既有用户")
            for suffix in ("a", "b"):
                shop = f"shop-{suffix}"
                for role, name in {"admin": "平台管理员", "operator": "运营专员", "reviewer": "审核主管",
                                   "agent": "销售顾问", "visitor": "访客"}.items():
                    create_user(session, f"{role}-{suffix}", name, role, shop, secret)
                session.flush()
                domain.seed(session, shop)
        else:
            if not all((args.username, args.role, args.name, args.shop)):
                parser.error("请提供 --username、--role、--shop、--name")
            secret = os.getenv("ATLAS_PASSWORD") or getpass.getpass("输入新口令 ")
            create_user(session, args.username, args.name, args.role, args.shop, secret, args.reset_password)


if __name__ == "__main__":
    main()
