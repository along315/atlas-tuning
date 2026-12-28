"""核验公开就绪、管理员细节隔离、真实表结构、文件卷和不会触发推理的模型检查。"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, Table

from app import core, readiness
from app.main import app


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """使用 monkeypatch（pytest.MonkeyPatch）清除其他测试留下的公开缓存，无返回，补丁异常向上传递。"""
    monkeypatch.setattr(app.state, "readiness_result", (0.0, False), raising=False)


def test_public_ready_minimal_and_admin_scope(client: TestClient, visitor_client: TestClient) -> None:
    """用管理员和访客 TestClient 验证公开返回与角色边界，无返回，不符抛 AssertionError。"""
    public = visitor_client.get("/ready", headers={"X-Atlas-Trace-ID": "7" * 32})
    assert public.status_code == 200 and public.json() == {"ready": True}
    assert public.headers["cache-control"] == "no-store"
    assert len(public.headers["x-atlas-trace-id"]) == 32 and public.headers["x-atlas-trace-id"] != "7" * 32
    assert visitor_client.get("/api/admin/readiness").status_code == 403
    visitor_client.cookies.clear()
    assert visitor_client.get("/api/admin/readiness").status_code == 401
    assert visitor_client.get("/ready").json() == {"ready": True}
    status = client.get("/api/admin/readiness")
    assert status.status_code == 200 and status.json()["ready"], status.text
    checks = status.json()["checks"]
    assert {"configuration", "storage", "capacity", "store", "schema", "business"} <= checks.keys()
    assert all(set(item) == {"status", "note", "required"} for item in checks.values())
    assert "shop-a" not in status.text and str(core.DATA_DIR) not in status.text


def test_schema_failure_is_not_liveness(client: TestClient) -> None:
    """用 TestClient 验证缺失映射表导致就绪失败但数据库可连，无返回，不符抛 AssertionError。"""
    # 在本测试进程声明一张未迁移的映射，不删除后台任务依赖的业务表。
    table = Table("readiness_unmigrated_table", core.Base.metadata, Column("id", Integer, primary_key=True))
    try:
        assert client.get("/health").status_code == 200
        unavailable = client.get("/ready")
        assert unavailable.status_code == 503 and unavailable.json() == {"ready": False}
        detail = client.get("/api/admin/readiness")
        assert detail.json()["checks"]["schema"]["status"] == "failed"
        assert table.name not in detail.text
    finally:
        core.Base.metadata.remove(table)
    # 管理员总是重新检查，公共探针在十秒内保留原始结果。
    assert client.get("/api/admin/readiness").json()["ready"] is True
    assert client.get("/ready").status_code == 503


def test_probe_file_and_capacity(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """用 TestClient、临时 Path 和 pytest.MonkeyPatch 检查回读、清理及空间下限，无返回，文件错误或断言失败向上传递。"""
    assert readiness.storage_writable(tmp_path)
    assert not list(tmp_path.iterdir())
    monkeypatch.setenv("ATLAS_READY_MIN_FREE_MIB", str(2**52))
    details = client.get("/api/admin/readiness").json()
    assert not details["ready"] and details["checks"]["capacity"]["status"] == "failed"
    monkeypatch.setenv("ATLAS_READY_MIN_FREE_MIB", "1")
    invalid = tmp_path / "not-a-volume"
    invalid.write_bytes(b"keep")
    monkeypatch.setattr(core, "DATA_DIR", invalid)
    result = client.get("/api/admin/readiness")
    assert not result.json()["ready"] and result.json()["checks"]["storage"]["status"] == "failed"
    assert invalid.read_bytes() == b"keep" and str(invalid) not in result.text


def test_config_error_redacted(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """使用 TestClient 和 pytest.MonkeyPatch 验证非法配置不回显输入，无返回，错误时抛 AssertionError。"""
    secret = "private-deployment-marker"
    monkeypatch.setenv("ATLAS_PEERS_JSON", '{"bad":"' + secret + '"}')
    response = client.get("/api/admin/readiness")
    assert response.json()["checks"]["configuration"]["status"] == "failed"
    assert not response.json()["ready"] and secret not in response.text
    public = client.get("/ready")
    assert public.status_code == 503 and public.json() == {"ready": False}


def test_business_dependency_missing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """用 TestClient 和 pytest.MonkeyPatch 验证本项目选定的依赖缺失会拒绝就绪，无返回，断言失败抛 AssertionError。"""
    monkeypatch.setenv("ATLAS_TUNING_REQUIRE_P03", '1')
    detail = client.get("/api/admin/readiness").json()
    assert detail["checks"]["atlas-evals"]["status"] == "failed", detail
    assert not detail["ready"] and client.get("/ready").status_code == 503
