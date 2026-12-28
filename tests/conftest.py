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
# 在应用模块导入前隔离检查点数据库、供应商、代理及追踪凭据，避免启动钩子连接开发者的真实服务。
_prefixes = (
    "ATLAS_", "ADVISOR_", "STUDIO_", "ASSET_", "CLIPS_", "COACH_", "SAFETY_", "HARNESS_",
    "OPENAI_", "ANTHROPIC_", "ARK_", "DASHSCOPE_", "DEEPSEEK_", "GROQ_", "OLLAMA_", "AZURE_OPENAI_",
    "LANGCHAIN_", "LANGSMITH_", "LANGGRAPH_", "HF_", "HUGGINGFACE_", "OTEL_", "TEI_", "VOICE_",
)
# 真实推理测试必须同时显式启用且仅使用回环地址。其余部署设置全部隔离。
_live = os.getenv("ATLAS_LLM_LIVE") == "1"
_runtime_live = os.getenv("ATLAS_RUNTIME_LIVE") == "1"
_host = os.getenv("OLLAMA_HOST", "")
for key in tuple(os.environ):
    if key.upper().startswith(_prefixes) or key.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}:
        os.environ.pop(key)
# 绝不采用开发者已有的 DATABASE_URL，避免清理操作落到现有数据库。
if _live and _host in {"http://127.0.0.1:11544", "http://127.0.0.1:11434"}:
    os.environ.update(ATLAS_LLM_LIVE="1", OLLAMA_HOST=_host)
# 动态自检单独开关，不沿用外部 AppKey。只将核准的本机地址交还测试。
if _runtime_live and _host in {"http://127.0.0.1:11544", "http://127.0.0.1:11434"}:
    os.environ.update(ATLAS_RUNTIME_LIVE="1", OLLAMA_HOST=_host)
os.environ["ATLAS_ENV"] = "test"
os.environ["ATLAS_LLM_MODE"] = "offline"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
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
