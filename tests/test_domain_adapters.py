"""以合成 HTTP 往返验证 P02、P03、P05 协议及 TEI 推理边界，不访问在线模型。"""

from hashlib import sha256
import json
import secrets
import unicodedata

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import domain, integrations, ranking
from app.alignment_store import Evaluation, Snapshot, Study
from app.core import Actor
from app.corpus import synthetic


def export_pair() -> tuple[list, list]:
    """无参数，按 P02 ShareGPT 和 DPO 两种公开格式构造合成数组二元组，无业务异常。"""
    share, pairs = [], []
    for i, entry in enumerate(synthetic("shop-a")[:10]):
        meta = {"id": f"article-{i}", "version": 3, "product_id": "TRAVEL-01",
                "conversation_id": f"conv-{i}", "source": "SQLite", "source_version": "2"}
        turns = [{"from": "human" if msg["role"] == "user" else "gpt", "value": msg["content"]}
                 for msg in entry["messages"]]
        share.append({**meta, "conversations": turns})
        pairs.append({**meta, "prompt": turns[-2]["value"], "chosen": turns[-1]["value"],
                      "rejected": "请自行查询。", "annotation": "demo", "annotator": "synthetic"})
    return share, pairs


def test_peer_batch_versions_and_revocation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, session: Session,
) -> None:
    """以 client、monkeypatch 和 session 验证 P02 实际请求映射、脱敏及发布撤回，无返回，失败抛 AssertionError。"""
    share, pairs = export_pair()
    token = secrets.token_urlsafe(36)
    root = "https://p02.invalid"
    monkeypatch.setenv("ATLAS_PEERS_JSON", json.dumps({"atlas-conversations": {
        "shop-a": {"url": root, "token": token}}}))
    state = {"withdrawn": False}
    manifests = {}
    original = httpx.Client.send

    def intercept(conn: httpx.Client, request: httpx.Request, **kwargs: object) -> httpx.Response:
        """按 conn 和 request 拦截 P02，其他 kwargs 选项透传，返回 HTTP 响应，映射错误抛 AssertionError。"""
        if request.url.host != "p02.invalid":
            return original(conn, request, **kwargs)
        assert request.headers["Authorization"] == "Bearer " + token
        assert request.method == "GET"
        kind = request.url.path.split("/")[-1]
        if kind == "exports":
            assert request.url.params["limit"] == "50"
            return httpx.Response(200, json={"items": [{**item, "affected": int(state["withdrawn"])}
                                                       for item in manifests.values()]})
        assert kind in ("dpo", "sharegpt") and request.url.params["product_id"] == "TRAVEL-01"
        rows = share if kind == "sharegpt" else pairs
        response = httpx.Response(200, json=rows, headers={"X-Export-Id": f"export-{kind}"})
        manifests[kind] = {"id": f"export-{kind}", "format": kind, "count": len(rows),
                           "digest": sha256(response.content).hexdigest()}
        return response

    monkeypatch.setattr(httpx.Client, "send", intercept)
    pairs[1].pop("annotation")
    pairs[2]["rejected"] = pairs[2]["chosen"]
    pairs[3]["rejected"] = "USD 1980"
    res = client.post("/api/datasets", json={"name": "本店核准语料", "source": "p02"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["blocked"] == 3 and data["total"] == 7 and data["dpo"] == 7
    assert data["exports"]["sharegpt"]["id"] == "export-sharegpt"
    snapshot = session.get(Snapshot, data["id"])
    assert "1980" not in str(snapshot.rows) and "conv-" not in str(snapshot.rows)
    assert all(r["source"].endswith("@3") and r["preference"]["label"] == "demo" for r in snapshot.rows)
    job = {"stage": "sft", "dataset_id": data["id"], "epochs": 1, "request_id": "first-p02"}
    first = client.post("/api/runs", json=job).raise_for_status().json()
    assert first["status"] == "succeeded"
    assert client.post("/api/deployments", json={"revision": 0, "run_id": first["id"]}).status_code == 409
    state["withdrawn"] = True
    assert client.post("/api/runs", json={**job, "request_id": "revoked-p02"}).status_code == 409
    assert client.get(f"/api/datasets/{data['id']}/bundle").status_code == 409
    assert client.post("/api/datasets", json={"name": "旧版本", "source": "p02"}).status_code == 409
    assert session.scalar(select(func.count()).select_from(Snapshot)) == 1


@pytest.mark.parametrize("defect,expected", [
    ("incomplete", 502), ("other-product", 502), ("wrong-version", 409), ("wrong-answer", 409),
    ("unapproved", 502), ("duplicate", 502), ("invalid", 502), ("no-export", 502), ("missing", 503),
])
def test_invalid_exports_are_atomic(
    defect: str, expected: int, client: TestClient, monkeypatch: pytest.MonkeyPatch, session: Session,
) -> None:
    """按 defect 字符串、expected 整数、client、monkeypatch、session 核对坏批次零写入，无返回，失败抛 AssertionError。"""
    share, pairs = export_pair()
    if defect == "incomplete":
        share[0].pop("conversation_id")
    if defect == "other-product":
        share[0]["product_id"] = "CITY-02"
    if defect == "wrong-version":
        pairs[0]["version"] += 1
    if defect == "wrong-answer":
        pairs[0]["chosen"] = "审核后变化的内容"
    if defect == "unapproved":
        share[0]["status"] = "rejected"
    if defect == "duplicate":
        share.append(share[0])

    def fake_peer(service: str, me: Actor, method: str, path: str, **kwargs: object) -> httpx.Response:
        """为 service、me、method、path、kwargs 的合成导出请求返回响应，协议错误抛 AssertionError。"""
        assert (service, method, me.shop_id) == ("atlas-conversations", "GET", "shop-a")
        if defect == "invalid":
            return httpx.Response(200, content=b"bad json")
        return httpx.Response(200, json=pairs if path.endswith("dpo") else share,
                              headers={} if defect == "no-export" else {"X-Export-Id": "batch"})

    if defect != "missing":
        monkeypatch.setattr(integrations, "peer", fake_peer)
    res = client.post("/api/datasets", json={"source": "p02", "name": "导出测试"})
    assert res.status_code == expected
    assert session.scalar(select(func.count()).select_from(Snapshot)) == 0


@pytest.mark.parametrize("outcome", ["ok", "sensitive", "mismatch", "wrong-input", "wrong-output", "unconfigured"])
def test_p03_candidate_comparison_and_gate(
    outcome: str, client: TestClient, monkeypatch: pytest.MonkeyPatch, session: Session,
) -> None:
    """用 outcome 模式、client、monkeypatch 和 session 检查 P03 回证与严格门禁，无返回，失败抛 AssertionError。"""
    domain.seed(session, "shop-a")
    session.commit()
    run = client.get("/api/overview").json()["runs"][0]
    data = session.get(Snapshot, run["dataset_id"])
    row = next(item for item in data.rows if item["split"] == "validation")
    question, fact = row["messages"][-2]["content"], row["fact"]
    request = {"question": question, "fact": fact, "run_id": run["id"]}
    comparison = client.post("/api/compare", json=request).json()["items"]
    received = []
    monkeypatch.setenv("ATLAS_TUNING_REQUIRE_P03", "1")

    def peer(service: str, me: Actor, method: str, path: str, **kwargs: object) -> httpx.Response:
        """校验 service、me、method、path 和 kwargs 请求并返回诊断 HTTP 响应，映射错误抛 AssertionError。"""
        assert (service, me.shop_id, method) == ("atlas-evals", "shop-a", "POST")
        received.append(path)
        if path == "/api/cases":
            assert kwargs["json"]["input"] == question and kwargs["json"]["expected"] == fact
            return httpx.Response(200, json={"id": "eval-case-id"})
        assert path == "/api/models/compare" and kwargs["json"] == request
        items = [{**v, "answer": unicodedata.normalize("NFKC", v["answer"]),
                  "fact_retained": True, "sensitive_output": outcome == "sensitive"} for v in comparison]
        subject = {k: unicodedata.normalize("NFKC", v) for k, v in request.items()}
        if outcome == "wrong-input":
            subject["fact"] = "另一个业务版本"
        if outcome == "wrong-output":
            items[-1]["answer"] = "错误模型回答"
        if outcome == "mismatch":
            items[-1]["model"] = "unknown"
        return httpx.Response(200, json={**subject, "id": "proof", "items": items, "mode": "fact-retention"})

    if outcome != "unconfigured":
        monkeypatch.setattr(integrations, "peer", peer)
    release = {"revision": 0, "run_id": run["id"]}
    assert client.post("/api/deployments", json=release).status_code == 409
    path = f"/api/runs/{run['id']}/evaluate"
    result = client.post(path, json={})
    if outcome in ("mismatch", "wrong-input", "wrong-output", "unconfigured"):
        assert result.status_code == (503 if outcome == "unconfigured" else 502)
        assert session.scalar(select(func.count()).select_from(Evaluation)) == 0
    else:
        assert result.status_code == 200 and result.json()["diagnostic"]["passed"] == (outcome == "ok")
        assert result.json()["diagnostic"]["release_authorized"] is False
        assert client.post(path, json={}).json() == result.json()
        assert received == ["/api/cases", "/api/models/compare"]
    assert client.post("/api/deployments", json=release).status_code == (200 if outcome == "ok" else 409)


def test_external_tei_protocol(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """以 client 与 monkeypatch 在 HTTP 传输层核对 TEI 双端点、版本和重排索引，无返回，失败抛 AssertionError。"""
    for kind in ("EMBED", "RERANK"):
        monkeypatch.setenv(f"ATLAS_TEI_{kind}_MODEL", "test-" + kind + "-v1")
        monkeypatch.setenv(f"ATLAS_TEI_{kind}_URL", f"https://{kind.lower()}.invalid")
    original = httpx.Client.send
    calls = []

    def intercept(conn: httpx.Client, req: httpx.Request, **kwargs: object) -> httpx.Response:
        """用 conn、req 及 kwargs 捕获推理传输并返回合成 HTTP 响应，映射异常抛 AssertionError。"""
        if req.url.host not in ("embed.invalid", "rerank.invalid"):
            return original(conn, req, **kwargs)
        calls.append(req.url.path)
        body = json.loads(req.content)
        assert req.method == "POST" and "Authorization" not in req.headers
        if req.url.path == "/embed":
            return httpx.Response(200, request=req, json=[[1.0, len(v) / 10] for v in body["inputs"]])
        assert len(body["texts"]) == 20 and body["raw_scores"] is False and body["query"]
        return httpx.Response(200, request=req, json=[{"index": i, "score": i / 20} for i in reversed(range(20))])

    monkeypatch.setattr(httpx.Client, "send", intercept)
    study = client.post("/api/ranking", json={"mode": "tei"}).raise_for_status().json()
    assert study["dimension"] == 2 and study["mode"] == "tei"
    assert study["encoder"] == "test-EMBED-v1" and study["reranker"] == "test-RERANK-v1"
    assert calls.count("/embed") == study["queries"] + 1 and calls.count("/rerank") == study["queries"]
    for row in study["details"]:
        assert row["after"] == row["recalled"][::-1][:5]


def test_tei_fail_closed(client: TestClient, monkeypatch: pytest.MonkeyPatch, session: Session) -> None:
    """使用 client、monkeypatch 与 session 验证超时、错维度、错索引和未配置零落库，无返回，失败抛 AssertionError。"""
    for kind in ("EMBED", "RERANK"):
        monkeypatch.delenv(f"ATLAS_TEI_{kind}_MODEL", raising=False)
    assert client.post("/api/ranking", json={"mode": "tei"}).status_code == 503
    monkeypatch.setenv("ATLAS_TEI_EMBED_URL", "http://embed.invalid")
    with pytest.raises(HTTPException) as invalid:
        ranking.tei_post("embed", {})
    assert invalid.value.status_code == 503

    def timeout(conn: httpx.Client, req: httpx.Request, **kwargs: object) -> httpx.Response:
        """以 conn、req、kwargs 对应的合成推理请求触发 ReadTimeout，无返回。"""
        raise httpx.ReadTimeout("demo@example.invalid")

    with monkeypatch.context() as changes:
        changes.setenv("ATLAS_TEI_EMBED_URL", "https://embed.invalid")
        changes.setattr(httpx.Client, "send", timeout)
        with pytest.raises(HTTPException) as exc:
            ranking.tei_post("embed", {})
        assert exc.value.status_code == 502 and "example.invalid" not in exc.value.detail
    for malformed in ([[1], [1, 2]], [[0], [1]], [[float("nan")], [1]], [["1"], [1]]):
        def wrong_vector(kind: str, payload: dict) -> list:
            """按 kind 字符串和 payload 字典返回本轮错误向量列表，无业务异常。"""
            return malformed

        monkeypatch.setattr(ranking, "tei_post", wrong_vector)
        with pytest.raises(HTTPException):
            ranking.tei_embed(["说明书", "指南"])

    def wrong_index(kind: str, payload: dict) -> list:
        """按 kind 字符串和 payload 字典返回索引重复的合成结果列表，无业务异常。"""
        return [{"index": 0, "score": 0.4}, {"index": 0, "score": 0.6}]

    monkeypatch.setattr(ranking, "tei_post", wrong_index)
    with pytest.raises(HTTPException):
        ranking.tei_scores("说明书", ["指南", "资料"])
    assert session.scalar(select(func.count()).select_from(Study)) == 0


def test_production_custom_sku_and_provenance(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, session: Session,
) -> None:
    """以登录客户端、环境替身和数据库会话验证正式商品完整训练链与错版阻断，返回空，失败抛 AssertionError。"""
    from app.alignment_store import Run

    sku = "NORTH:PACK-02"
    share, preferences = export_pair()
    for row in share + preferences:
        row["product_id"] = sku
    # 每个偏好反例采用不同事实，避免同一拒答被去重规则合并为单个不可再拆分的会话组。
    for pair, example in zip(preferences, synthetic("shop-a")[:len(preferences)], strict=True):
        pair.update(annotation="human", annotator="reviewer", rejected="请查阅资料，" + example["fact"])
    monkeypatch.setenv("ATLAS_ENV", "production")
    monkeypatch.setenv("ATLAS_TUNING_PRODUCT_ID", sku)
    manifests = {}
    environment = "test"
    diagnostic_calls = []

    def peer(service: str, me: Actor, method: str, path: str, **kwargs: object) -> httpx.Response:
        """用服务名、店铺身份、方法、路径和命名参数模拟 P02、P03 返回 HTTP 响应，契约错误抛 AssertionError。"""
        assert me.shop_id == "shop-a"
        if service == "atlas-conversations":
            assert method == "GET"
            if path == "/api/exports":
                return httpx.Response(200, json={"items": list(manifests.values())})
            kind = path.split("/")[-1]
            assert kind in {"sharegpt", "dpo"} and kwargs["params"]["product_id"] == sku
            rows = share if kind == "sharegpt" else preferences
            result = httpx.Response(200, json=rows, headers={
                "X-Export-Id": "source-" + kind, "X-Atlas-Environment": environment})
            manifests[kind] = {"format": kind, "id": "source-" + kind, "count": len(rows), "affected": 0,
                               "digest": sha256(result.content).hexdigest()}
            return result
        assert service == "atlas-evals" and method == "POST"
        payload = kwargs["json"]
        diagnostic_calls.append(path)
        if path == "/api/cases":
            assert payload["product_id"] == sku
            return httpx.Response(200, json={"id": "custom-case"})
        assert path == "/api/models/compare"
        items = client.post("/api/compare", json=payload).raise_for_status().json()["items"]
        records = [{**item, "answer": unicodedata.normalize("NFKC", item["answer"]),
                    "fact_retained": True, "sensitive_output": False} for item in items]
        normalized = {key: unicodedata.normalize("NFKC", value) for key, value in payload.items()}
        return httpx.Response(200, json={**normalized, "id": "custom-proof", "mode": "fact-retention",
                                         "items": records})

    monkeypatch.setattr(integrations, "peer", peer)
    create = {"name": "北地正式导出", "source": "p02"}
    for environment in ("", "development", "test"):
        assert client.post("/api/datasets", json=create).status_code == 409
    environment = "production"
    preferences[0]["annotation"] = "demo"
    assert client.post("/api/datasets", json=create).status_code == 409
    preferences[0]["annotation"] = "human"
    share[0]["source_version"] = "demo-v1"
    assert client.post("/api/datasets", json=create).status_code == 409
    share[0]["source_version"] = "2"
    assert session.scalar(select(func.count()).select_from(Snapshot)) == 0
    snapshot = client.post("/api/datasets", json=create).raise_for_status().json()
    assert all(item["product_id"] == sku for item in snapshot["exports"].values())
    assert client.get("/api/overview").json()["product_id"] == sku
    job = {"dataset_id": snapshot["id"], "epochs": 1, "request_id": "prod-sft", "stage": "sft"}
    parent = client.post("/api/runs", json=job).raise_for_status().json()
    child = client.post("/api/runs", json={**job, "stage": "dpo", "request_id": "prod-align",
                                         "parent_id": parent["id"]}).raise_for_status().json()
    release = {"revision": 0, "run_id": child["id"]}
    assert client.post("/api/deployments", json=release).status_code == 409
    response = client.post(f"/api/runs/{child['id']}/evaluate", json={})
    assert response.status_code == 200, (response.text, snapshot["validation"], snapshot["groups"])
    evaluation = response.json()
    assert evaluation["diagnostic"]["passed"] and diagnostic_calls == ["/api/cases", "/api/models/compare"]
    assert client.post("/api/deployments", json=release).status_code == 200
    assert client.get("/api/deployment").json()["run_id"] == child["id"]
    # 环境误切商品、父版本错绑和证据丢失都必须在在线读取时立即生效。
    monkeypatch.setenv("ATLAS_TUNING_PRODUCT_ID", "ANOTHER-SKU")
    assert client.get("/api/deployment").status_code == 409
    monkeypatch.setenv("ATLAS_TUNING_PRODUCT_ID", sku)
    sft = session.get(Run, parent["id"])
    sft.dataset_id = "other-snapshot"
    session.commit()
    assert client.get("/api/deployment").status_code == 409
    sft.dataset_id = snapshot["id"]
    session.commit()
    assert client.get("/api/deployment").status_code == 200
    proof = session.get(Evaluation, ("shop-a", child["id"]))
    proof.diagnostic = {"passed": True}
    session.commit()
    assert client.get("/api/deployment").status_code == 409
    assert client.post("/api/deployments/rollback", json={"revision": 1}).json()["run_id"] == "base"
