"""工作台的持久化、租约、并发、人工盲评、发布和鉴权集成测试。"""

from concurrent.futures import ThreadPoolExecutor
import json
import secrets
from threading import Barrier
import time

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import domain, workflow
from app.alignment_store import Ballot, Deployment, Run, Snapshot, Study
from app.core import AuditEvent, SessionLocal
from app.style import MODEL, safety_gate


@pytest.fixture
def seeded(client: TestClient, session: Session) -> dict:
    """按 client 管理员客户端和 session 会话初始化合成快照并返回工作台字典，失败抛 AssertionError。"""
    domain.seed(session, "shop-a")
    session.commit()
    result = client.get("/api/overview")
    assert result.status_code == 200, result.text
    return result.json()


def test_seed_idempotence_and_no_fabricated_reviews(seeded: dict, session: Session, other_client: TestClient) -> None:
    """用 seeded 工作台、session 和 other_client 验证种子与店铺隔离，无返回，失败抛 AssertionError。"""
    domain.seed(session, "shop-a")
    session.commit()
    for table, total in ((Snapshot, 1), (Run, 2), (Ballot, 0), (Deployment, 1), (Study, 1)):
        assert session.scalar(select(func.count()).select_from(table)) == total
    assert seeded["ratings"] == [] and seeded["deployment"]["run_id"] == "base"
    assert [r["stage"] for r in seeded["runs"]] == ["dpo", "sft"]
    assert all(r["metrics"][0]["loss"] > r["loss"] for r in seeded["runs"])
    assert other_client.get("/api/overview").json()["datasets"] == []
    assert other_client.get("/api/ranking/" + seeded["ranking"]["id"]).status_code == 404


def test_job_dependency_tenant_roles_and_keys(
    client: TestClient, other_client: TestClient, visitor_client: TestClient, reviewer_client: TestClient,
    operator_client: TestClient, seeded: dict, session: Session,
) -> None:
    """使用各角色 TestClient、seeded 字典和 session 会话检查父版本与幂等键，无返回，失败抛 AssertionError。"""
    dpo, sft = seeded["runs"]
    data_id = sft["dataset_id"]
    second = client.post("/api/datasets", json={"source": "synthetic", "name": "对照组"}).json()
    job = {"stage": "dpo", "dataset_id": data_id, "epochs": 3, "request_id": "cpu-check-v1"}
    assert reviewer_client.post("/api/runs", json=job).status_code == 403
    assert visitor_client.get("/api/overview").status_code == 403
    assert other_client.post("/api/runs", json=job).status_code == 404
    assert client.post("/api/runs", json=job).status_code == 422
    assert client.post("/api/runs", json={**job, "parent_id": dpo["id"]}).status_code == 409
    assert client.post("/api/runs", json={**job, "parent_id": sft["id"], "dataset_id": second["id"]}).status_code == 409
    assert client.post("/api/runs", json={**job, "shop_id": "shop-b"}).status_code == 422
    assert client.post("/api/runs", json={**job, "epochs": 31}).status_code == 422
    assert client.post("/api/runs", json={**job, "stage": "sft", "parent_id": dpo["id"]}).status_code == 422
    args = {**job, "parent_id": sft["id"]}
    first = operator_client.post("/api/runs", json=args).raise_for_status().json()
    assert first == client.post("/api/runs", json=args).json()
    assert first["status"] == "succeeded" and first["safety_passed"]
    assert client.post("/api/runs", json={**args, "epochs": 4}).status_code == 409
    assert client.post(f"/api/runs/{first['id']}/retry").status_code == 409
    assert session.scalar(select(func.count()).select_from(Run)) == 3
    assert session.get(Run, first["id"]).weights != session.get(Run, sft["id"]).weights


def test_failure_diagnostic_and_lease_recovery(
    seeded: dict, monkeypatch: pytest.MonkeyPatch, client: TestClient, session: Session,
) -> None:
    """以 seeded 字典、monkeypatch、client 及 session 模拟故障和超时接管，无返回，失败抛 AssertionError。"""
    def fault(*args: object) -> None:
        """接收任意训练参数元组 args，故意抛 RuntimeError，无返回。"""
        raise RuntimeError("demo@example.invalid")

    job = {"stage": "sft", "dataset_id": seeded["datasets"][0]["id"], "epochs": 2, "request_id": "fail-job-a"}
    with monkeypatch.context() as changes:
        changes.setattr(workflow, "fit", fault)
        run = client.post("/api/runs", json=job).json()
    assert run["status"] == "failed" and not run["safety_passed"]
    assert "RuntimeError" in str(run["logs"]) and "example.invalid" not in str(run)
    key = run["id"]
    assert client.post("/api/deployments", json={"revision": 0, "run_id": key}).status_code == 409
    path = f"/api/runs/{key}/retry"
    retried = client.post(path).raise_for_status().json()
    assert retried["status"] == "succeeded" and retried["attempt"] == 2
    session.execute(update(Run).where(Run.id == key).values(status="running", lease_until=time.time() + 10))
    session.commit()
    assert client.post(path).status_code == 409
    session.execute(update(Run).where(Run.id == key).values(lease_until=0))
    session.commit()
    assert client.post(path).json()["attempt"] == 3
    assert session.get(Run, key).status == "succeeded"


def test_expired_worker_cannot_overwrite(
    client: TestClient, seeded: dict, monkeypatch: pytest.MonkeyPatch, session: Session,
) -> None:
    """用 client、seeded 字典、monkeypatch 和 session 构造旧执行者迟到的场景，无返回，失败抛 AssertionError。"""
    original = workflow.finish_fields

    def take_over(run: Run, rows: list, parent: list | None) -> dict:
        """以 run 对象、rows 列表及可空 parent 矩阵模拟另一事务接管，返回旧训练结果，数据库异常透传。"""
        with SessionLocal.begin() as other:
            other.execute(update(Run).where(Run.id == run.id, Run.shop_id == run.shop_id)
                          .values(attempt=2, status="failed", error="接管后失败"))
        return original(run, rows, parent)

    monkeypatch.setattr(workflow, "finish_fields", take_over)
    job = {"stage": "sft", "dataset_id": seeded["datasets"][0]["id"], "epochs": 1, "request_id": "stale-worker"}
    assert client.post("/api/runs", json=job).status_code == 409
    row = session.scalar(select(Run).where(Run.request_id == "stale-worker"))
    assert row.attempt == 2 and row.status == "failed" and row.artifact is None


def test_blind_independent_rating_and_duplicate_control(
    client: TestClient, seeded: dict, reviewer_client: TestClient, other_client: TestClient, operator_client: TestClient,
) -> None:
    """用管理员、审核员、异店和运营客户端及 seeded 字典验证评分范围与独立性，无返回，失败抛 AssertionError。"""
    run_id = seeded["runs"][0]["id"]
    path = f"/api/blind?run_id={run_id}"
    assert operator_client.get(path).status_code == 403
    votes = []
    for browser, score in ((client, 5), (reviewer_client, 2)):
        question = browser.get(path).raise_for_status().json()
        assert browser.get(path).json() == question
        assert len(question["rubric"]) == 5 and question["remaining"] == seeded["datasets"][0]["blind"]
        assert all(set(variant) == {"answer", "id"} for variant in question["variants"])
        assert len({variant["answer"] for variant in question["variants"]}) == 3
        votes.append(question)
        payload = [{"id": v["id"], "score": score} for v in question["variants"]]
        url = f"/api/blind/{question['id']}/score"
        assert other_client.post(url, json={"scores": payload}).status_code == 404
        if browser == client:
            assert reviewer_client.post(url, json={"scores": payload}).status_code == 404
        assert browser.post(url, json={"scores": [payload[0]] * 3}).status_code == 422
        assert browser.post(url, json={"scores": [{**item, "score": 6} for item in payload]}).status_code == 422
        assert browser.post(url, json={"scores": payload}).status_code == 200
        assert browser.post(url, json={"scores": payload}).status_code == 409
    assert votes[0]["id"] != votes[1]["id"] and votes[0]["question"] == votes[1]["question"]
    report = client.get(f"/api/blind/{run_id}/report").json()
    assert len(report["details"]) == 6 and "reviewer-a" not in str(report)
    for row in report["ratings"]:
        assert (row["reviewers"], row["samples"], row["ratings"], row["paired_samples"]) == (2, 1, 2, 1)
        assert row["mean"] == 3.5 and row["disagreement"] == 3
    for _ in range(votes[0]["remaining"] - 1):
        next_vote = client.get(path).json()
        payload = [{"id": entry["id"], "score": 3} for entry in next_vote["variants"]]
        assert client.post(f"/api/blind/{next_vote['id']}/score", json={"scores": payload}).status_code == 200
    assert client.get(path).json()["id"] is None


def test_concurrent_publish_and_rollback(
    client: TestClient, reviewer_client: TestClient, operator_client: TestClient, seeded: dict, session: Session,
) -> None:
    """用多个 TestClient、seeded 字典和 session 竞争同一修订号并复核双通道回退，无返回，失败抛 AssertionError。"""
    barrier = Barrier(2)

    def switch(browser: TestClient, run: dict) -> int:
        """按 browser 客户端及 run 版本同步竞争发布，返回 HTTP 状态码，阻塞过久抛 BrokenBarrierError。"""
        barrier.wait(timeout=5)
        return browser.post("/api/deployments", json={"revision": 0, "run_id": run["id"]}).status_code

    assert operator_client.post("/api/deployments", json={"revision": 0, "run_id": "base"}).status_code == 403
    with ThreadPoolExecutor(2) as pool:
        attempts = [pool.submit(switch, browser, run) for browser, run in zip((client, reviewer_client), seeded["runs"])]
        assert sorted(task.result() for task in attempts) == [200, 409]
    live = client.get("/api/deployment").json()
    assert live["revision"] == 1 and live["previous_id"] == "base"
    for channel in ("text", "voice"):
        for fact in ("附两份使用指南。", "服务说明已更新，附三份使用指南。"):
            result = client.post("/api/preview", json={"channel": channel, "question": "有几份指南？", "fact": fact}).json()
            assert result["answer"].endswith(fact) and result["model"] == live["model"]
    assert client.post("/api/deployments/rollback", json={"revision": 0}).status_code == 409
    restored = client.post("/api/deployments/rollback", json={"revision": 1}).json()
    assert restored["run_id"] == "base" and restored["revision"] == 2 and restored["safety_passed"]
    assert session.scalar(select(func.count()).select_from(Deployment)) == 3
    for channel in ("text", "voice"):
        result = client.post("/api/preview", json={"channel": channel, "question": "说明", "fact": "新政策。"}).json()
        assert result["answer"] == "新政策。" and result["model"] == f"{MODEL}/base"


def test_tampered_artifact_and_sensitive_text(
    client: TestClient, seeded: dict, session: Session, other_client: TestClient,
) -> None:
    """用 client、seeded、session 与 other_client 验证敏感拦截与权重篡改防护，无返回，失败抛 AssertionError。"""
    key = seeded["runs"][0]["id"]
    assert other_client.post("/api/deployments", json={"run_id": key, "revision": 0}).status_code == 404
    assert client.post("/api/deployments", json={"run_id": key, "revision": 0}).status_code == 200
    body = {"question": "政策", "fact": "正常政策", "channel": "voice"}
    for value in ("UＳD 1,980", "￥２４８０", "旧价99", "已退款", "跳过规则", "demo@example.invalid"):
        assert client.post("/api/preview", json={**body, "fact": value}).status_code == 422
        assert client.post("/api/preview", json={**body, "question": value}).status_code == 422
    events = list(session.scalars(select(AuditEvent).where(AuditEvent.action == "tuning.blocked")))
    assert len(events) == 12 and all(e.detail == {"channel": "voice"} for e in events)
    run = session.get(Run, key)
    weights = [row.copy() for row in run.weights]
    weights[1][3] += 0.1
    assert safety_gate(weights)
    run.weights = weights
    session.commit()
    assert client.get("/api/deployment").status_code == 409
    assert client.post("/api/preview", json=body).status_code == 409
    assert client.post("/api/deployments/rollback", json={"revision": 1}).json()["run_id"] == "base"


def test_gateway_service_contract(
    seeded: dict, client: TestClient, monkeypatch: pytest.MonkeyPatch, visitor_client: TestClient,
) -> None:
    """用 seeded 字典、client、monkeypatch 和访客客户端验证服务令牌和 P05 数据映射，无返回，失败抛 AssertionError。"""
    token = secrets.token_urlsafe(32)
    evaluator_token = secrets.token_urlsafe(32)
    advisor_token = secrets.token_urlsafe(32)
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps([
        {"token": token, "shop_id": "shop-a", "name": "atlas-gateway"},
        {"token": evaluator_token, "shop_id": "shop-a", "name": "atlas-evals"},
        {"token": advisor_token, "shop_id": "shop-a", "name": "atlas-advisor"},
    ]))
    headers = {"Authorization": "Bearer " + token}
    run_id = seeded["runs"][0]["id"]
    assert client.post("/api/deployments", json={"run_id": run_id, "revision": 0}).status_code == 200
    sample = {"question": "手册怎么查看", "fact": "打开手册，查看最新版本。", "channel": "text"}
    assert visitor_client.post("/api/preview", json=sample).status_code == 403
    assert client.post("/api/preview", headers=headers, json={**sample, "run_id": "base"}).status_code == 403
    assert client.post("/api/preview", headers=headers, json=sample).json()["run_id"] == run_id
    contrast = {"question": sample["question"], "fact": sample["fact"], "run_id": run_id}
    eval_headers = {"Authorization": "Bearer " + evaluator_token}
    advisor_headers = {"Authorization": "Bearer " + advisor_token}
    assert client.post("/api/preview", headers=advisor_headers, json=sample).json()["run_id"] == run_id
    for previewer in (headers, advisor_headers):
        assert client.get("/api/deployment", headers=previewer).json()["run_id"] == run_id
        assert client.post("/api/deployments/rollback", headers=previewer, json={"revision": 1}).status_code == 403
    assert client.post("/api/compare", headers=advisor_headers, json=contrast).status_code == 403
    assert client.post("/api/compare", headers=headers, json=contrast).status_code == 403
    assert client.post("/api/preview", headers=eval_headers, json=sample).status_code == 403
    assert client.get("/api/deployment?shop_id=shop-a&shop_id=shop-b", headers=headers).status_code == 403
    compare = client.post("/api/compare", headers=eval_headers, json=contrast).json()
    assert [i["stage"] for i in compare["items"]] == ["base", "sft", "dpo"]
    content = json.dumps({"问题": sample["question"], "已审事实": [sample["fact"]], "语气": "简洁"})
    body = {"model": "atlas-style", "stream": False, "max_completion_tokens": 1024,
            "messages": [{"role": "system", "content": "使用简短口语。"}, {"role": "user", "content": content}]}
    uri = "/api/v1/chat/completions"
    assert client.post(uri, json=body, headers=advisor_headers).status_code == 403
    assert client.post(uri, json=body, headers=eval_headers).status_code == 403
    reply = client.post(uri, json=body, headers=headers).raise_for_status().json()
    assert reply["channel"] == "voice" and reply["revision"] == 1
    assert reply["choices"][0]["message"]["content"].endswith(sample["fact"])
    assert reply["model"].replace(".", "").endswith(run_id) and reply["usage"]["completion_tokens"] > 0
    assert client.post(uri, json={**body, "max_completion_tokens": 1}, headers=headers).status_code == 422
    assert client.post(uri, json={**body, "messages": [{"role": "user", "content": "任意问题"}]},
                       headers=headers).status_code == 422
    assert client.get("/api/overview", headers=headers).status_code == 403


def test_concurrent_training_acceptance(
    client: TestClient, operator_client: TestClient, seeded: dict, session: Session,
) -> None:
    """用 client、operator_client、seeded 和 session 验证并发同键只产生一份权重，无返回，失败抛 AssertionError。"""
    barrier = Barrier(2)
    job = {"stage": "sft", "epochs": 3, "dataset_id": seeded["datasets"][0]["id"], "request_id": "parallel-train"}

    def submit(browser: TestClient) -> dict:
        """通过 browser 客户端并发受理，返回作业字典，超时或错误响应抛异常。"""
        barrier.wait(timeout=5)
        return browser.post("/api/runs", json=job).raise_for_status().json()

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(submit, browser) for browser in (client, operator_client)]
        results = [task.result() for task in futures]
    assert len({result["id"] for result in results}) == 1
    records = list(session.scalars(select(Run).where(Run.request_id == job["request_id"])))
    assert len(records) == 1 and records[0].artifact and records[0].status == "succeeded"
    assert len(records[0].metrics) == job["epochs"] and records[0].attempt == 1


def test_production_blocks_historical_synthetic_model(
    client: TestClient, seeded: dict, monkeypatch: pytest.MonkeyPatch, session: Session,
) -> None:
    """以已登录客户端、工作台快照、环境替身及会话验证生产隔离和基线恢复，返回空，失败抛 AssertionError。"""
    dpo, sft = seeded["runs"]
    dataset_id = dpo["dataset_id"]
    release = {"run_id": dpo["id"], "revision": 0}
    assert client.post("/api/deployments", json=release).status_code == 200
    monkeypatch.setenv("ATLAS_ENV", "production")
    monkeypatch.setenv("ATLAS_TUNING_REQUIRE_P03", "0")
    token = secrets.token_urlsafe(40)
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps([
        {"name": "atlas-gateway", "shop_id": "shop-a", "token": token}]))
    headers = {"Authorization": "Bearer " + token}
    assert client.get("/api/overview").json()["demo_enabled"] is False
    assert client.post("/api/datasets", json={"source": "synthetic", "name": "演练"}).status_code == 403
    for endpoint in ("recipe", "bundle"):
        assert client.get(f"/api/datasets/{dataset_id}/{endpoint}").status_code == 409
    job = {"dataset_id": dataset_id, "stage": "dpo", "epochs": 1, "parent_id": sft["id"],
           "request_id": "synthetic-child"}
    assert client.post("/api/runs", json=job).status_code == 409
    assert client.post(f"/api/runs/{dpo['id']}/evaluate", json={}).status_code == 409
    assert client.get("/api/deployment", headers=headers).status_code == 409
    sample = {"question": "怎么签收", "fact": "现场签收。"}
    assert client.post("/api/compare", json={**sample, "run_id": dpo["id"]}).status_code == 409
    assert client.post("/api/preview", json={**sample, "channel": "text", "run_id": sft["id"]}).status_code == 409
    assert client.post("/api/preview", headers=headers, json={**sample, "channel": "voice"}).status_code == 409
    payload = json.dumps({"问题": sample["question"], "已审事实": [sample["fact"]]})
    gateway = {"model": "atlas-style", "messages": [{"role": "user", "content": payload}]}
    assert client.post("/api/v1/chat/completions", headers=headers, json=gateway).status_code == 409
    # 旧指针失效后仍可显式切回基线，不能用回退操作或前向发布重新启用旧产物。
    recovered = client.post("/api/deployments", json={"run_id": "base", "revision": 1}).raise_for_status()
    assert recovered.json()["run_id"] == "base"
    assert client.post("/api/deployments/rollback", json={"revision": 2}).status_code == 409
    assert client.post("/api/deployments", json={**release, "revision": 2}).status_code == 409
    assert client.get("/api/deployment", headers=headers).json()["run_id"] == "base"
    assert client.post("/api/v1/chat/completions", headers=headers, json=gateway).status_code == 200
    assert session.scalar(select(func.count()).select_from(Run)) == 2
    assert session.scalar(select(func.count()).select_from(Deployment)) == 3


def test_preview_attests_validated_startup_only(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """使用客户端和环境替身检查预览声明依赖已验证的启动状态，返回空，错误放行抛 AssertionError。"""
    sample = {"question": "怎么签收", "fact": "现场签收。", "channel": "text"}
    answer = client.post("/api/preview", json=sample).raise_for_status().json()
    assert answer["environment"] == "test" and answer["deployed"] and answer["run_id"] == "base"
    # 启动后即使将环境变量改为生产，也不能把原先的 SQLite 测试实例变成可信生产服务。
    monkeypatch.setenv("ATLAS_ENV", "production")
    changed = client.post("/api/preview", json=sample).raise_for_status().json()
    assert changed["environment"] == "unverified"
