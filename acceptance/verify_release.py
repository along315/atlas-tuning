"""隔离容器内的正式配置回归，拒绝连接正常业务数据库。"""

import os
import re
import secrets
import subprocess
import sys

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.bootstrap import create_user
from app.core import PRODUCT, SessionLocal, engine
from app.main import app
from app.schema_check import differences


def verify_target() -> None:
    """无参数，核验专用数据库、非特权角色和配置，无返回，配置错误抛 RuntimeError。"""
    marker = os.environ.get("ATLAS_VERIFY_RUN", "")
    url = engine.url
    # 只允许当前脚本创建的空闲验收数据库，不能拿操作员已有部署做写入式自检。
    if (not re.fullmatch("[0-9a-f]{20}", marker) or url.database != "check_" + marker
            or url.host != "isolated-db" or url.username != "check_user"
            or os.getenv("ATLAS_ENV") != "production" or os.getenv("ATLAS_BOOTSTRAP_SCHEMA") != "0"
            or os.getenv("ATLAS_LLM_MODE") != "cli" or PRODUCT != "atlas-tuning" or not __debug__):
        raise RuntimeError("仅允许通过本仓 verify-release.sh 创建的专用环境运行")
    with engine.connect() as connection:
        result = connection.execute(text(
            "SELECT current_database(), current_user, rolsuper, rolcreatedb, rolcreaterole "
            "FROM pg_roles WHERE rolname = current_user"
        )).one()
        if tuple(result) != (url.database, url.username, False, False, False):
            raise RuntimeError("数据库实际身份不符合校验要求")
    drift = differences()
    if drift:
        raise RuntimeError("结构不符合版本基线 " + "，".join(drift))


def login(client: TestClient, name: str, password: str) -> None:
    """通过 client 测试客户端按 name 账号及 password 随机口令登录，无返回，错误抛 AssertionError。"""
    payload = {"username": name, "password": password}
    assert client.get("/api/auth/me").status_code == 401
    assert client.post("/api/auth/login", headers={"Origin": "https://other.example.invalid"},
                       json=payload).status_code == 403
    response = client.post("/api/auth/login", json=payload)
    response.raise_for_status()
    cookie = response.headers["set-cookie"].lower()
    assert all(flag in cookie for flag in ("secure", "httponly", "samesite=strict"))
    assert client.get("/api/auth/me").json()["shop_id"] == name


def inspect_business(first: TestClient, second: TestClient, sku: str) -> None:
    """以两个独立 TestClient 和随机商品编号 sku（str）检查模型训练与对齐及隔离，无返回，业务偏差抛断言或 HTTP 异常。"""
    info = first.get("/api/overview").raise_for_status().json()
    assert not info["demo_enabled"] and not info["runs"] and not info["datasets"]
    assert info["deployment"]["run_id"] == "base"
    assert info["product_id"] == ""
    # 随机商品编号可能含连续数字并提前命中个人资料校验。使用合法批次名称，确保验证的是正式档来源限制。
    refused = first.post("/api/datasets", json={"name": "展馆通行证客服语料", "source": "synthetic"})
    assert refused.status_code == 403 and "合成快照" in refused.json()["detail"]
    assert first.get("/api/overview").json()["datasets"] == []
    assert second.get("/api/overview").json()["datasets"] == []


def verify() -> None:
    """无参数，在两家空店核验生产身份、应用调用和注销，无返回，校验或数据库失败时抛异常。"""
    verify_target()
    seed = subprocess.run([sys.executable, "-m", "app.bootstrap", "--seed"], capture_output=True, timeout=60)
    assert seed.returncode != 0 and "生产" in seed.stderr.decode()
    passwords = {shop: secrets.token_urlsafe(32) for shop in ("willow", "cedar")}
    with SessionLocal.begin() as session:
        for shop, password in passwords.items():
            create_user(session, shop, "独立验收", "admin", shop, password)
    # 只启动一次真实应用生命周期，两次登录使用不同的浏览器会话，避免重复启动后台工作进程。
    origin = "https://release.example.invalid"
    with TestClient(app, base_url=origin) as first:
        second = TestClient(app, base_url=origin)
        try:
            assert first.get("/health").json()["service"] == PRODUCT
            for client, shop in ((first, "willow"), (second, "cedar")):
                login(client, shop, passwords[shop])
            inspect_business(first, second, "KIT-" + secrets.token_hex(4).upper())
            # 保存并重放被注销的旧会话，确认撤销在服务端已经生效。
            cookies = dict(first.cookies)
            first.post("/api/auth/logout").raise_for_status()
            first.cookies.update(cookies)
            assert first.get("/api/auth/me").status_code == 401
            assert second.get("/api/auth/me").json()["shop_id"] == "cedar"
            second.post("/api/auth/logout").raise_for_status()
        finally:
            second.close()
    print(PRODUCT, "生产模式、版本数据库、空店业务和会话隔离已通过。")


if __name__ == "__main__":
    verify()
