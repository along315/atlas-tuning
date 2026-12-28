"""从空库验证自有评测、真实训练入口的隔离、上下游撤回和并发回调，全程使用合成数据。"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import secrets
import time
import unicodedata

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import adapter_assets, admission, domain, integrations, qlora_worker, ranking
from app.alignment_store import Evaluation, Run, Snapshot, Study
from app.core import Actor, AuditEvent, SessionLocal
from app.corpus import synthetic
from app.main import app


def corpus() -> dict:
    """无参数，构造不依赖内置评测库的合成知识和自有标签请求字典，无异常。"""
    topics = ["铅笔", "橡皮", "钢笔", "夹子", "尺子", "水彩", "毛笔", "墨汁", "记号笔", "画板",
              "胶水", "双面胶", "剪刀", "圆规", "信纸", "纸袋", "粉笔", "挂历", "白板", "软木板", "叠纸"]
    docs = [{"id": f"stationery-{i}", "text": f"{topic}适合在室内使用。"} for i, topic in enumerate(topics)]
    return {"mode": "cpu", "documents": docs,
            "questions": [{"question": "圆规如何使用", "expected": ["stationery-13"]},
                          {"question": "水彩与毛笔用在哪里", "expected": ["stationery-5", "stationery-6"]}]}


def create_job(client: TestClient, backend: str = "cpu") -> dict:
    """按 client 已登录客户端与 backend 后端字符串从空库创建快照，返回未提交的训练参数字典，失败抛 HTTPStatusError。"""
    data = client.post("/api/datasets", json={"name": "离线材料", "source": "synthetic"}).raise_for_status().json()
    return {"backend": backend, "stage": "sft", "epochs": 1, "dataset_id": data["id"], "request_id": "own-input-1"}


def two_stages(client: TestClient, params: dict) -> dict:
    """以 client 客户端和 params 冻结作业字典依次训练 CPU 两阶段，返回 DPO 作业字典，失败抛 HTTPStatusError 或 AssertionError。"""
    sft = client.post("/api/runs", json=params).raise_for_status().json()
    dpo = client.post("/api/runs", json={**params, "stage": "dpo", "request_id": "own-input-2",
                                         "parent_id": sft["id"]}).raise_for_status().json()
    assert dpo["status"] == sft["status"] == "succeeded"
    return dpo


def test_own_corpus_and_regression(client: TestClient, other_client: TestClient, reviewer_client: TestClient,
                                   monkeypatch: pytest.MonkeyPatch, session: Session) -> None:
    """用三个 TestClient、环境替身 monkeypatch 和数据库 session 验证逐题结果及整批退化回退，无返回，失败抛 AssertionError。"""
    request = corpus()
    assert client.get("/api/overview").json()["ranking"] is None
    assert reviewer_client.post("/api/ranking", json=request).status_code == 403
    result = client.post("/api/ranking", json=request).raise_for_status().json()
    assert result["source"] == "custom" and result["queries"] == 2
    assert result["documents"] == {r["id"]: r["text"] for r in request["documents"]}
    assert other_client.get("/api/ranking/" + result["id"]).status_code == 404
    for row, source in zip(result["details"], request["questions"], strict=True):
        assert row["question"] == source["question"] and row["expected"] == source["expected"]
        assert len(set(row["recalled"])) == 20 and row["before"] == row["recalled"][:5]
        assert row["after"] == [row["recalled"][i] for i in sorted(range(20), key=row["scores"].__getitem__, reverse=True)[:5]]
    # 在相同文档及问题上仅改变标注，候选与排序必须完全不变。
    changed = deepcopy(request)
    changed["questions"][0]["expected"] = ["stationery-4"]
    second = client.post("/api/ranking", json=changed).raise_for_status().json()
    assert second["snapshot"] != result["snapshot"]
    assert [r["after"] for r in result["details"]] == [r["after"] for r in second["details"]]

    def reverse(question: str, texts: list[str]) -> list[float]:
        """按 question 题目和 texts 候选列表强制反转排序，返回测试分数数组，参数错误抛 AssertionError。"""
        assert question and len(texts) == 20
        return list(range(20))

    monkeypatch.setattr(ranking, "local_scores", reverse)
    worse = client.post("/api/ranking", json=request).raise_for_status().json()
    assert worse["decision"]["regressions"] > 0 and not worse["decision"]["accepted"]
    assert all(r["selected"] == r["before"] for r in worse["details"])
    run = two_stages(client, create_job(client))
    assert client.post("/api/deployments", json={"run_id": run["id"], "study_id": worse["id"], "revision": 0}).status_code == 409
    assert session.scalar(select(func.count()).select_from(Study)) == 3


def test_bad_corpus_never_persisted(client: TestClient, monkeypatch: pytest.MonkeyPatch, session: Session) -> None:
    """用 client 客户端、monkeypatch 环境和 session 会话验证边界及无残存记录，无返回，失败抛 AssertionError。"""
    for mutation in ("short", "missing", "text", "duplicate", "empty", "unknown", "sensitive", "same"):
        body = corpus()
        if mutation == "short":
            body["documents"] = body["documents"][:19]
        elif mutation == "missing":
            del body["questions"]
        elif mutation == "text":
            body["documents"][0]["text"] = body["documents"][1]["text"]
        elif mutation == "duplicate":
            body["documents"][0]["id"] = body["documents"][1]["id"]
        elif mutation == "empty":
            body["questions"][0]["question"] = "？！"
        elif mutation == "unknown":
            body["questions"][0]["expected"] = ["foreign"]
        elif mutation == "same":
            body["questions"][0]["expected"] *= 2
        else:
            body["documents"][0]["text"] = "邮箱 demo@example.invalid"
        assert client.post("/api/ranking", json=body).status_code == 422
    monkeypatch.setenv("ATLAS_ENV", "production")
    assert client.post("/api/ranking", json={}).status_code == 422
    assert session.scalar(select(func.count()).select_from(Study)) == 0


def test_evaluation_callback_audit_and_reentry(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                                               session: Session) -> None:
    """用 client 登录客户端、monkeypatch 协议替身及 session 会话验证服务回调独立写库与并发幂等，无返回，失败抛 AssertionError。"""
    run = two_stages(client, create_job(client))
    key = ("shop-a", run["id"])
    endpoint = f"/api/runs/{run['id']}/evaluate"
    token = secrets.token_urlsafe(36)
    monkeypatch.setenv("ATLAS_SERVICES_JSON", json.dumps([{"shop_id": "shop-a", "token": token, "name": "atlas-evals"}]))
    calls = []

    def peer(service: str, me: Actor, method: str, path: str, **options: object) -> httpx.Response:
        """按 service、me、method、path 和 options 请求字段模拟 P03 并实际回调，返回 HTTP 响应，违约抛 AssertionError。"""
        calls.append(path)
        with SessionLocal() as fresh:
            assert fresh.get(Evaluation, key).status == "submitting"
        if path == "/api/cases":
            assert client.post(endpoint).status_code == 409
            assert options["headers"]["Idempotency-Key"] == "tuning-" + run["id"]
            return httpx.Response(200, json={"id": "own-case"})
        payload = options["json"]
        reply = client.post("/api/compare", headers={"Authorization": "Bearer " + token}, json=payload)
        assert reply.status_code == 200
        rows = [{**it, "answer": unicodedata.normalize("NFKC", it["answer"]),
                 "fact_retained": True, "sensitive_output": False} for it in reply.json()["items"]]
        normalized = {k: unicodedata.normalize("NFKC", v) for k, v in payload.items()}
        return httpx.Response(200, json={**normalized, "items": rows, "id": "p03-case", "mode": "fact-retention"})

    monkeypatch.setattr(integrations, "peer", peer)
    result = client.post(endpoint).raise_for_status().json()
    assert result["status"] == "submitted" and result["diagnostic"]["passed"]
    assert client.post(endpoint).json() == result and calls == ["/api/cases", "/api/models/compare"]
    assert session.scalar(select(AuditEvent).where(AuditEvent.user_id == "service:atlas-evals"))


def test_evaluation_stale_owner(client: TestClient, monkeypatch: pytest.MonkeyPatch, session: Session) -> None:
    """用 client 登录客户端、monkeypatch 上游替身与 session 会话验证过期接管和旧请求迟到，无返回，失败抛 AssertionError。"""
    run = two_stages(client, create_job(client))
    key = ("shop-a", run["id"])
    session.add(Evaluation(shop_id=key[0], run_id=key[1], status="submitting", created_at="2000-01-01", comparison=[]))
    session.commit()

    def takeover(me: Actor, run_id: str, question: str, fact: str) -> str:
        """按 me 身份及 run_id、question、fact 字符串模拟接管后旧请求失败，永不返回，特意抛 HTTPException。"""
        with SessionLocal.begin() as db:
            row = db.get(Evaluation, key)
            assert row.created_at != "2000-01-01"
            row.created_at = "2099-01-01"
        raise HTTPException(503, "模拟上游临时故障")

    monkeypatch.setattr(domain, "submit_case", takeover)
    assert client.post(f"/api/runs/{run['id']}/evaluate").status_code == 503
    session.expire_all()
    assert session.get(Evaluation, key).created_at == "2099-01-01"


def test_gpu_queue_cancel_expire_and_corrupt_inputs(client: TestClient, other_client: TestClient,
                                                    reviewer_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """以三名 TestClient、monkeypatch 环境替身验证队列授权、接管、取消、迟到与重试，无返回，失败抛 AssertionError。"""
    params = create_job(client, "llamafactory")
    assert client.post("/api/runs", json=params).status_code == 503
    monkeypatch.setenv("ATLAS_TUNING_GPU", "1")
    queued = client.post("/api/runs", json=params).raise_for_status().json()
    assert queued["backend"] == "llamafactory" and queued["status"] == "queued"
    assert client.post("/api/runs", json=params).json() == queued
    assert client.post("/api/runs", json={**params, "backend": "cpu"}).status_code == 409
    uri = "/api/runs/" + queued["id"]
    assert reviewer_client.post(uri + "/cancel").status_code == 403
    assert other_client.post(uri + "/cancel").status_code == 404
    with SessionLocal() as first:
        claimed = qlora_worker.claim(first)
        assert claimed.id == queued["id"] and claimed.status == "running"
        assert client.post(uri + "/retry").status_code == 409
        assert client.post(uri + "/cancel").json()["status"] == "cancelled"
        with pytest.raises(qlora_worker.LeaseLost):
            qlora_worker.guarded_update(first, claimed, {"status": "succeeded"})
    assert client.post(uri + "/retry").json()["attempt"] == 2
    with SessionLocal() as second:
        expired = qlora_worker.claim(second)
        second.expunge(expired)
        second.execute(update(Run).where(Run.id == expired.id).values(lease_until=time.time() - 1))
        second.commit()
        assert client.post(uri + "/retry").json()["attempt"] == 3
        with pytest.raises(qlora_worker.LeaseLost):
            qlora_worker.guarded_update(second, expired, {"status": "succeeded"})
    # 未配置解释器时要真实进入失败流程，禁止用 CPU 结果冒充 GPU 产物。
    monkeypatch.delenv("ATLAS_TUNING_TRAINER_PYTHON", raising=False)
    assert qlora_worker.work_once()
    failed = client.get(uri).json()
    assert failed["status"] == "failed" and failed["error"] and not failed["artifact"]
    assert not client.get(uri + "/admission").json()["allowed"]
    assert not qlora_worker.work_once()
    cpu = client.post("/api/runs", json={**params, "request_id": "cpu-parent", "backend": "cpu"}).json()
    assert client.post("/api/runs", json={**params, "stage": "dpo", "request_id": "bad-parent",
                                         "parent_id": cpu["id"]}).status_code == 409


def test_metrics_and_files(tmp_path: Path) -> None:
    """用 tmp_path 临时目录检查日志完整性、非法权重路径和文件更改，无返回，失败抛 AssertionError。"""
    state = {"global_step": 1, "max_steps": 1, "log_history": [
        {"step": 1, "epoch": 1, "loss": 0.6}, {"step": 1, "epoch": 1, "eval_loss": 0.7}]}
    assert adapter_assets.training_metrics(state, True)[0]["val_loss"] == 0.7
    for bad in ({"global_step": 2}, {"log_history": state["log_history"][:1]},
                {"log_history": [{"epoch": 1, "step": 1, "loss": float("nan")}]},
                {"log_history": [{"epoch": 1, "step": 2, "loss": 1}]}):
        with pytest.raises(ValueError):
            adapter_assets.training_metrics({**state, **bad}, True)
    conf, weights = (tmp_path / name for name in adapter_assets.FILES)
    conf.write_text("{}")
    weights.write_bytes(b"invalid")
    old = adapter_assets.file_manifest(tmp_path)
    weights.write_bytes(b"changed")
    assert adapter_assets.file_manifest(tmp_path) != old
    weights.unlink()
    weights.symlink_to(conf)
    with pytest.raises(ValueError):
        adapter_assets.file_manifest(tmp_path)


def test_model_attestation_and_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    """用 monkeypatch 协议替身核实服务版本、事实逐字保留及越界输出阻断，无返回，失败抛 AssertionError。"""
    identity = {"alias": "atlas-qlora-" + "f" * 64}
    question, fact = "如何查阅", "查阅新说明书。"
    with pytest.raises(HTTPException) as error:
        adapter_assets.generate(identity, question, fact)
    assert error.value.status_code == 503
    monkeypatch.setenv("ATLAS_TUNING_INFERENCE_URL", "http://127.0.0.1:19590")
    reply = {"model": identity["alias"], "choices": [{"finish_reason": "stop",
             "message": {"role": "assistant", "content": "您好，" + fact}}]}

    def send(conn: httpx.Client, request: httpx.Request, **options: object) -> httpx.Response:
        """解析 conn 连接、request 请求和 options 选项以验证上游推理，返回模拟 HTTP 响应，参数错误抛 AssertionError。"""
        assert request.url.path == "/v1/chat/completions" and json.loads(request.content)["model"] == identity["alias"]
        return httpx.Response(200, json=reply, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    assert adapter_assets.generate(identity, question, fact) == "您好，" + fact
    reply["model"] = "other"
    with pytest.raises(HTTPException) as mismatch:
        adapter_assets.generate(identity, question, fact)
    assert mismatch.value.status_code == 502
    reply["model"] = identity["alias"]
    reply["choices"][0]["message"]["content"] = "查阅旧说明书。"
    with pytest.raises(HTTPException) as altered:
        adapter_assets.generate(identity, question, fact)
    assert altered.value.status_code == 502


def test_openai_export_and_withdrawal(client: TestClient, monkeypatch: pytest.MonkeyPatch, session: Session) -> None:
    """通过 client、monkeypatch 和 session 验证 OpenAI 逐轮比对、错批原子拒绝及撤回即时生效，无返回，失败抛 AssertionError。"""
    source = synthetic("shop-a")[:14]
    exports = {"sharegpt": [], "dpo": [], "openai": []}
    for i, row in enumerate(source):
        meta = {"id": f"record-{i}", "version": 1, "product_id": "TRAVEL-01", "conversation_id": f"conversation-{i}"}
        turns = [{"from": "gpt" if msg["role"] == "assistant" else "human", "value": msg["content"]}
                 for msg in row["messages"]]
        exports["sharegpt"].append({**meta, "conversations": turns})
        exports["openai"].insert(0, {"messages": deepcopy(row["messages"])})
        exports["dpo"].append({**meta, "prompt": turns[-2]["value"], "chosen": turns[-1]["value"],
                               "annotation": "human", "rejected": "请查阅资料，" + row["fact"]})
    manifests = {}

    def peer(service: str, me: Actor, method: str, path: str, **options: object) -> httpx.Response:
        """按 service、me、method、path 和 options 查询选项生成合成 P02 HTTP 响应，调用身份错误抛 AssertionError。"""
        assert service == "atlas-conversations" and method == "GET" and me.shop_id == "shop-a"
        kind = path.split("/")[-1]
        if kind == "exports":
            return httpx.Response(200, json={"items": list(manifests.values())})
        rows = exports[kind]
        raw = ("\n".join(json.dumps(r) for r in rows) if kind == "openai" else json.dumps(rows)).encode()
        manifests[kind] = {"id": kind, "format": kind, "count": len(rows),
                           "digest": sha256(raw).hexdigest(), "affected": 0}
        return httpx.Response(200, content=raw, headers={"X-Export-Id": kind})

    monkeypatch.setattr(integrations, "peer", peer)
    body = {"source": "p02", "format": "openai", "name": "自有会话"}
    wrong = exports["openai"][0]["messages"][-1]
    original = wrong["content"]
    wrong["content"] = "不匹配的末轮"
    assert client.post("/api/datasets", json=body).status_code == 409
    assert session.scalar(select(func.count()).select_from(Snapshot)) == 0
    wrong["content"] = original
    data = client.post("/api/datasets", json=body).raise_for_status().json()
    assert set(data["exports"]) == set(exports) and data["total"] == len(source)
    run = two_stages(client, {"stage": "sft", "dataset_id": data["id"], "epochs": 1, "request_id": "p02-jsonl"})
    sample = {"run_id": run["id"], "channel": "voice", "question": "如何查阅", "fact": "查阅手册。"}
    assert client.post("/api/preview", json=sample).status_code == 200
    manifests["openai"]["affected"] = 1
    assert client.post("/api/preview", json=sample).status_code == 409
    assert client.get(f"/api/datasets/{data['id']}/bundle").status_code == 409
    assert client.post("/api/compare", json={k: v for k, v in sample.items() if k != "channel"}).status_code == 409


def test_strict_admission_and_rollback(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """以 client 客户端和 monkeypatch 启动状态验证严格准入及独立应急回退，返回空，失败抛 AssertionError。"""
    run = two_stages(client, create_job(client))
    endpoint = f"/api/runs/{run['id']}/admission"
    assert client.get(endpoint).json()["allowed"]
    assert client.post("/api/deployments", json={"run_id": run["id"], "revision": 0}).status_code == 200
    monkeypatch.setattr(app.state, "tuning_strict", True)
    result = client.get(endpoint).json()
    assert result["strict"] and not result["allowed"]
    assert all(any(key in reason for reason in result["reasons"]) for key in ("P03", "适配器", "盲测", "精排"))
    assert client.get("/api/deployment").status_code == 409
    assert client.post("/api/deployments/rollback", json={"revision": 1}).json()["run_id"] == "base"
    assert client.post("/api/deployments", json={"run_id": run["id"], "revision": 2}).status_code == 409


def test_study_proof_recomputed(monkeypatch: pytest.MonkeyPatch) -> None:
    """用 monkeypatch 嵌入及排序替身验证同商品准入、结果篡改和后端换版拦截，返回空，失败抛 AssertionError。"""
    body = corpus()
    monkeypatch.setenv("ATLAS_TEI_EMBED_MODEL", "encoder-test")
    monkeypatch.setenv("ATLAS_TEI_RERANK_MODEL", "reranker-test")
    monkeypatch.setattr(ranking, "tei_embed", vectorize)
    monkeypatch.setattr(ranking, "tei_scores", keep_order)
    result = ranking.evaluate(**{**body, "mode": "tei"})
    assert admission.valid_study(result)
    forged = deepcopy(result)
    forged["details"][0]["after"].reverse()
    assert not admission.valid_study(forged)
    forged = deepcopy(result)
    forged["documents"]["stationery-1"] = "替换知识正文"
    assert not admission.valid_study(forged)
    monkeypatch.setenv("ATLAS_TEI_RERANK_MODEL", "reranker-new")
    assert not admission.valid_study(result)


def vectorize(texts: list[str]) -> list[list[float]]:
    """将 texts 合成字符串列表编码为本地向量矩阵供协议测试，返回浮点数列表，空向量抛 ValueError。"""
    return [ranking.embedding(text) for text in texts]


def keep_order(question: str, texts: list[str]) -> list[float]:
    """根据 question 题目及 texts 文档列表返回保序分数，测试同分母相同召回的退化边界，空题抛 AssertionError。"""
    assert question
    return [1 - index / len(texts) for index in range(len(texts))]


def test_production_no_implicit_product(client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """以 client 登录客户端、session 隔离会话及 monkeypatch 环境验证正式缺商品时可读不可写，无返回，失败抛 AssertionError。"""
    assert client.get("/api/overview").json()["product_id"] == "TRAVEL-01"
    monkeypatch.setenv("ATLAS_ENV", "production")
    # 模拟升级前已存在的有商品凭据快照，必须在任何外部调用和新作业写入前拦截。
    proof = {"environment": "production", "product_id": "TRAVEL-01", "count": 0, "digest": "1" * 64}
    data = Snapshot(shop_id="shop-a", name="历史批准快照", source="p02", digest=ranking.fingerprint([]),
                    rows=[], stats={}, exports={fmt: {**proof, "id": fmt} for fmt in ("sharegpt", "dpo")})
    session.add(data)
    session.commit()
    for value in (None, "", " invalid product "):
        if value is None:
            monkeypatch.delenv("ATLAS_TUNING_PRODUCT_ID", raising=False)
        else:
            monkeypatch.setenv("ATLAS_TUNING_PRODUCT_ID", value)
        response = client.get("/api/overview").raise_for_status().json()
        assert response["product_id"] == "" and not response["demo_enabled"]
        for endpoint, body in (("/api/datasets", {"source": "p02", "name": "不得领取"}),
                               ("/api/runs", {"stage": "sft", "dataset_id": data.id, "epochs": 1,
                                              "request_id": "missing-product"}),
                               ("/api/ranking", {**corpus(), "mode": "tei"})):
            failure = client.post(endpoint, json=body)
            assert failure.status_code == 503 and "ATLAS_TUNING_PRODUCT_ID" in failure.json()["detail"]
    assert session.scalar(select(func.count()).select_from(Run)) == 0
    assert session.scalar(select(func.count()).select_from(Study)) == 0
    assert session.scalar(select(func.count()).select_from(Snapshot)) == 1
    monkeypatch.setenv("ATLAS_TUNING_PRODUCT_ID", "SHOP:OWN-02")
    assert client.get("/api/overview").json()["product_id"] == "SHOP:OWN-02"
