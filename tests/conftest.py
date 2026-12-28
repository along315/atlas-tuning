"""强制隔离每次测试使用的数据库、用户、认证与文件目录。"""
from __future__ import annotations

import os
import secrets
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

_tmp = tempfile.TemporaryDirectory(prefix="atlas-tests-")
_root = Path(_tmp.name)
# 绝不采用开发者已有的 DATABASE_URL，避免清理操作落到现有数据库。
os.environ["ATLAS_DATA_DIR"] = str(_root)
os.environ["DATABASE_URL"] = f"sqlite:///{_root}/isolated.db"
os.environ["ATLAS_SECURE_COOKIE"] = "0"
os.environ["ATLAS_PEERS_JSON"] = "{}"
os.environ["ATLAS_SERVICES_JSON"] = "[]"
os.environ["ATLAS_BOOTSTRAP_SCHEMA"] = "1"

from app.access import hasher
from app.core import Account, Base, SessionLocal, engine
from app.main import app

PASSWORD = secrets.token_urlsafe(24)
_HASH = hasher.hash(PASSWORD)


@pytest.fixture(autouse=True)
def database() -> Iterator[None]:
    """无参数，在临时目录重建数据表与登录身份，返回迭代器，初始化失败抛测试异常。"""
    assert engine.url.database == str(_root / "isolated.db")
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal.begin() as txn:
        for suffix in ("a", "b"):
            for role in ("admin", "operator", "reviewer", "agent", "visitor"):
                user = role + "-" + suffix
                txn.add(Account(id=user, username=user, name=user, role=role, password_hash=_HASH, shop_id="shop-" + suffix))
    yield
    engine.dispose()


@pytest.fixture
def session(database: None) -> Iterator[Session]:
    """依赖隔离库，返回独立 Session 迭代器，驱动异常交给测试处理。"""
    with SessionLocal() as connection:
        yield connection


def logged_in(browser: TestClient, username: str) -> TestClient:
    """TestClient 通过字符串账号完成登录并返回客户端，未成功抛 AssertionError。"""
    res = browser.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert res.status_code == 200, res.text
    return browser


@pytest.fixture
def client(database: None) -> Iterator[TestClient]:
    """依赖隔离库，返回 A 店管理员 TestClient 迭代器，登录失败抛断言异常。"""
    with TestClient(app) as browser:
        yield logged_in(browser, "admin-a")


def user_client(username: str) -> Iterator[TestClient]:
    """按账号字符串创建独立 Cookie 容器，返回客户端迭代器，登录异常向上传递。"""
    browser = TestClient(app)
    try:
        yield logged_in(browser, username)
    finally:
        browser.close()


@pytest.fixture
def other_client(database: None) -> Iterator[TestClient]:
    """依赖隔离库，返回 B 店管理员客户端迭代器，登录失败抛断言异常。"""
    yield from user_client("admin-b")


@pytest.fixture
def visitor_client(database: None) -> Iterator[TestClient]:
    """依赖隔离库，返回访客客户端迭代器，登录失败抛断言异常。"""
    yield from user_client("visitor-a")


@pytest.fixture
def operator_client(database: None) -> Iterator[TestClient]:
    """依赖隔离库，返回运营客户端迭代器，登录失败抛断言异常。"""
    yield from user_client("operator-a")


@pytest.fixture
def reviewer_client(database: None) -> Iterator[TestClient]:
    """依赖隔离库，返回审核员客户端迭代器，登录失败抛断言异常。"""
    yield from user_client("reviewer-a")
