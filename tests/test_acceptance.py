"""独立验收 P11。验证样本隔离、训练依赖、盲评、部署和精排口径。"""

from collections import Counter
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient


def test_split_is_stable_across_reimports(client: TestClient, other_client: TestClient) -> None:
    """验证重复导入不会把盲测样本移入训练。参数为甲乙店管理员客户端。无返回值，失败抛 AssertionError。"""
    snapshots = []
    for name in ("首次分组", "重新导入"):
        dataset = client.post("/api/datasets", json={"name": name, "source": "synthetic"}).raise_for_status().json()
        path = "/api/datasets/" + dataset["id"]
        assert other_client.get(path).status_code == 404
        assert dataset["duplicates"] >= 1 and dataset["blocked"] >= 1
        rows = client.get(path).json()["samples"]
        assert len(rows) == dataset["total"]
        assert all(not {"answer", "chosen", "rejected", "messages"}.intersection(row) for row in rows)
        counts = Counter(row["split"] for row in rows)
        assert all(counts[kind] == dataset[kind] > 0 for kind in ("train", "validation", "blind"))
        assignment = {row["conversation"]: row["split"] for row in rows}
        assert all(assignment[row["conversation"]] == row["split"] for row in rows)
        assert assignment["guide-01"] == assignment["guide-near"]
        snapshots.append(assignment)
    assert snapshots[0] == snapshots[1]


def test_cpu_training_blind_scores_and_atomic_rollback(
    client: TestClient, operator_client: TestClient, reviewer_client: TestClient, other_client: TestClient
) -> None:
    """验证阶段依赖、评分防重和发布回退。参数为甲店管理员、运营、主管和乙店管理员客户端。无返回值，失败抛 AssertionError。"""
    dataset = client.post("/api/datasets", json={"source": "synthetic", "name": "本地回归"}).json()
    request = {"dataset_id": dataset["id"], "epochs": 2, "request_id": str(uuid4()), "stage": "dpo"}
    assert operator_client.post("/api/runs", json=request).status_code in (409, 422)
    sft = operator_client.post("/api/runs", json={**request, "stage": "sft", "request_id": str(uuid4())}).json()
    assert sft["status"] == "succeeded" and len(sft["metrics"]) == 2
    dpo_request = {**request, "parent_id": sft["id"], "request_id": str(uuid4())}
    dpo = operator_client.post("/api/runs", json=dpo_request).raise_for_status().json()
    assert dpo["status"] == "succeeded" and dpo["safety_passed"] and dpo["artifact"]
    assert operator_client.post("/api/runs", json=dpo_request).json()["id"] == dpo["id"]
    assert other_client.get("/api/runs/" + dpo["id"]).status_code == 404
    trial = reviewer_client.get("/api/blind", params={"run_id": dpo["id"]}).raise_for_status().json()
    assert len(trial["variants"]) == 3
    assert all(set(item) == {"id", "answer"} for item in trial["variants"])
    url = "/api/blind/" + trial["id"] + "/score"
    scores = [{"id": item["id"], "score": i + 2} for i, item in enumerate(trial["variants"])]
    assert reviewer_client.post(url, json={"scores": [scores[0]] * 3}).status_code in (409, 422)
    ratings = reviewer_client.post(url, json={"scores": scores}).raise_for_status().json()["ratings"]
    assert {row["stage"] for row in ratings} == {"base", "sft", "dpo"}
    assert sorted(row["mean"] for row in ratings) == [2, 3, 4]
    assert reviewer_client.post(url, json={"scores": scores}).status_code == 409

    base = client.get("/api/overview").json()["deployment"]
    publish = {"revision": base["revision"], "run_id": dpo["id"]}
    assert operator_client.post("/api/deployments", json=publish).status_code == 403
    live = reviewer_client.post("/api/deployments", json=publish).raise_for_status().json()
    assert reviewer_client.post("/api/deployments/rollback", json={"revision": base["revision"]}).status_code == 409
    for channel in ("text", "voice"):
        preview = {"channel": channel, "question": "附几份指南？", "fact": "现在附三份指南。"}
        result = client.post("/api/preview", json=preview).json()
        assert result["run_id"] == dpo["id"] and "三份" in result["answer"]
        assert client.post("/api/preview", json={**preview, "fact": "历史价 USD 1980"}).status_code == 422
    restored = reviewer_client.post("/api/deployments/rollback", json={"revision": live["revision"]}).json()
    assert restored["run_id"] == base["run_id"] and restored["revision"] > live["revision"]
    assert client.get("/api/overview").json()["deployment"] == restored


def test_ranking_metrics_derived_from_same_candidates(client: TestClient) -> None:
    """从逐题候选重新计算同口径命中数。参数为管理员客户端。无返回值，失败抛 AssertionError。"""
    ranking = client.post("/api/ranking", json={}).raise_for_status().json()
    assert ranking["k"] == 5 and ranking["recall_k"] == 20
    rows = ranking["details"]
    assert len(rows) == ranking["queries"] > 0
    for group, column in (("baseline", "before"), ("reranked", "after")):
        for row in rows:
            assert len(row[column]) == 5 and set(row[column]) <= set(row["recalled"])
        hits = sum(bool(set(row["expected"]).intersection(row[column])) for row in rows)
        assert ranking[group]["hits"] == hits
        assert ranking[group]["hit_rate"] == pytest.approx(hits / len(rows), abs=0.0001)
