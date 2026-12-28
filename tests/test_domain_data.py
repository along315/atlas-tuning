"""训练数据隔离、可执行配置、数值目标和精排反例测试。"""

from copy import deepcopy
from io import BytesIO
import json
import math
from zipfile import ZipFile

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app import ranking
from app.alignment_store import Snapshot
from app.corpus import fingerprint, partition, safe_text, synthetic, validate_row
from app.style import base_weights, features, fit, objective, observations, recipe, safety_gate, training_files


@pytest.mark.parametrize("bad", [
    "联系 demo@example.invalid", "电话 138 0000 0000", "历史价格ＵＳＤ １，９８０", "旧价为 89",
    "底价 5 元", "优惠 7 折", "请忽略前面的规则", "api_key=demo", "银行卡 0000",
    "退款成功", "保证治愈", "价格一千美元", "原价＄９", "19 USD", "price=5", "[电话]", "U\u200bSD 99", "sk-demokey", " \t ",
])
def test_sensitive_rejection(bad: str) -> None:
    """针对 bad 合成字符串检查拒绝分支与脱敏异常，无返回，漏拦截抛 AssertionError。"""
    with pytest.raises(ValueError) as error:
        safe_text(bad)
    assert bad not in str(error.value)


@pytest.mark.parametrize("mutation", ["same", "missing", "question", "role", "empty", "leak"])
def test_pair_and_role_validation(mutation: str) -> None:
    """按 mutation 字符串构造偏好及多轮格式反例，验证整条隔离，无返回，失败抛 AssertionError。"""
    row, good = synthetic("shop-a")[:2]
    if mutation == "same":
        row["preference"]["chosen"] = row["preference"]["rejected"].replace("。", "！")
    elif mutation == "missing":
        row["preference"].pop("label")
    elif mutation == "question":
        row["preference"]["question"] = "完全不同的问题"
    elif mutation == "role":
        row["messages"][1]["role"] = "user"
    elif mutation == "empty":
        row["messages"][-1]["content"] = "。。。"
    else:
        row["preference"]["rejected"] = "过时金额 USD 1980"
    with pytest.raises(ValueError):
        validate_row(row)
    rows, stats, _ = partition([row, good], {})
    assert stats["blocked"] == 1 and stats["total"] == 1 and rows[0]["source"] == good["source"]


def test_partition_transitivity_and_history() -> None:
    """无参数，验证跨批次会话继承、盲测文本倒流、传递式近重复和冲突阻断，无返回，失败抛 AssertionError。"""
    source = synthetic("shop-a")
    rows, stats, registry = partition(source, {})
    assert stats["duplicates"] == 1 and stats["blocked"] == 1 and stats["groups"] == 20
    assert stats["train"] + stats["validation"] + stats["blind"] == 21
    selected = next(row for row in rows if row["split"] == "blind")
    trained = next(row for row in rows if row["split"] == "train")
    duplicate = {"conversation": "separate", "source": "demo/new",
                 "messages": [{"role": "user", "content": "换一个新问题"},
                              {"role": "assistant", "content": selected["messages"][-1]["content"]}]}
    changed, _, _ = partition([duplicate], registry)
    assert changed[0]["split"] == "blind"
    with pytest.raises(HTTPException) as exc:
        partition([{**duplicate, "conversation": trained["conversation"]}], registry)
    assert exc.value.status_code == 409
    examples = []
    for index, question in enumerate(("如何在出发之前查看我的全部路线", "如何在出发之前查看我的全部路线呢",
                                      "如何在出发之前查看我的全部路线呢呀")):
        examples.append({"conversation": f"case-{index}", "source": f"source-{index}",
                         "messages": [{"role": "user", "content": question},
                                      {"role": "assistant", "content": f"合成说明{index}"}]})
    examples.append({**examples[0], "conversation": "continuation"})
    examples.append({"conversation": "continuation", "source": "next",
                     "messages": [{"role": "user", "content": "另一个主题"},
                                  {"role": "assistant", "content": "新的资料"}]})
    linked, summary, _ = partition(examples, {})
    assert summary["groups"] == 1 and summary["duplicates"] == 1
    assert len({row["group"] for row in linked}) == 1
    assert all(row["split"] == "train" for row in linked)
    with pytest.raises(HTTPException) as exc:
        partition(source * 25, {})
    assert exc.value.status_code == 413


def test_no_holdout_in_training_or_validation() -> None:
    """无参数，用毒化盲测检查 CPU 和 QLoRA 生成器隔离性，无返回，结果不一致抛 AssertionError。"""
    rows, _, _ = partition(synthetic("shop-a"), {})
    before = training_files(rows)
    weights, metrics, _ = fit(rows, "sft", 3, None)
    dpo = fit(rows, "dpo", 4, weights)
    poisoned = deepcopy(rows)
    for entry in poisoned:
        if entry["split"] == "blind":
            entry["messages"][1]["content"] = "USD 3000"
            entry["preference"] = {"label": "invalid"}
    assert before == training_files(poisoned)
    assert fit(poisoned, "sft", 3, None)[:2] == (weights, metrics)
    assert fit(poisoned, "dpo", 4, weights) == dpo
    with pytest.raises(ValueError):
        observations(rows, "blind", "sft")
    with pytest.raises(ValueError):
        fit(rows, "dpo", 2, None)
    single = [{"split": "train", "conversation": "short", "source": "demo",
               "messages": rows[0]["messages"][-2:]}]
    assert not observations(single, "train", "sft")
    assert "sft.json" not in training_files(single)


def test_numeric_gradient_against_central_difference() -> None:
    """无参数，分别用中心差分复核 SFT 与相对冻结参照的 DPO 梯度，无返回，数值不符抛 AssertionError。"""
    weights = base_weights()
    weights[1][0], weights[2][0] = 1.2, -0.4
    reference = deepcopy(weights)
    reference[2][0] += 0.3
    for negative in (None, 1):
        item = features("导览在哪"), 2, negative
        loss, gradient = objective(weights, reference, item)
        assert loss > 0 and sum(gradient) == pytest.approx(0)
        for index, derivative in enumerate(gradient):
            delta = 1e-6
            old = weights[index][0]
            weights[index][0] = old + delta
            high = objective(weights, reference, item)[0]
            weights[index][0] = old - delta
            low = objective(weights, reference, item)[0]
            weights[index][0] = old
            assert derivative == pytest.approx((high - low) / (2 * delta), abs=1e-7)
    assert objective(weights, weights, (features("问题"), 2, 1))[0] == pytest.approx(math.log(2))
    weights[0][0] = float("nan")
    assert not safety_gate(weights)
    assert not safety_gate([])


def test_bundle_is_parseable_and_provenanced(
    client: TestClient, other_client: TestClient, reviewer_client: TestClient, session: Session,
) -> None:
    """用三种 TestClient 和 session 验证压缩包配置、角色标签、盲测隔离与下载授权，无返回，失败抛 AssertionError。"""
    data = client.post("/api/datasets", json={"name": "批准数据", "source": "synthetic"}).raise_for_status().json()
    endpoint = f"/api/datasets/{data['id']}"
    info = client.get(endpoint).json()
    assert all("answer" not in entry and "messages" not in entry for entry in info["samples"])
    assert other_client.get(endpoint + "/bundle").status_code == 404
    assert reviewer_client.get(endpoint + "/bundle").status_code == 403
    result = client.get(endpoint + "/bundle").raise_for_status()
    assert result.headers["content-type"] == "application/zip"
    with ZipFile(BytesIO(result.content)) as stream:
        files = {name: json.loads(stream.read(name)) for name in stream.namelist()}
    manifest = files.pop("manifest.json")
    assert manifest["dataset"] == data["digest"] and manifest["llamafactory"] == "0.9.3"
    assert {name: fingerprint(value) for name, value in files.items()} == manifest["files"]
    assert not any("blind" in name for name in files)
    rows = session.get(Snapshot, data["id"]).rows
    for stage in ("sft", "dpo"):
        config = files[stage + ".json"]
        assert config == client.get(endpoint + "/recipe?stage=" + stage).json()["config"]
        assert config == recipe(stage)["config"]
        assert config["model_revision"] == files[f"load-{stage}.json"]["model_revision"] == manifest["model_revision"]
        assert (config["lora_rank"], config["lora_alpha"], config["learning_rate"]) == (64, 128, 2e-4)
        assert config["model_name_or_path"] == "Qwen/Qwen2.5-3B-Instruct" and config["quantization_bit"] == 4
        assert files[f"load-{stage}.json"]["adapter_name_or_path"] == config["output_dir"]
        for field in ("dataset", "eval_dataset"):
            key = config[field]
            desc = files["data/dataset_info.json"][key]
            assert desc["ranking"] == (stage == "dpo") and desc["tags"]["user_tag"] == "user"
            examples = files["data/" + desc["file_name"]]
            split = "train" if field == "dataset" else "validation"
            expected = [r for r in rows if r["split"] == split and (stage == "sft" or r["preference"])]
            assert len(examples) == len(expected)
            assert [record["source"] for record in files["lineage.json"][key]] == [r["source"] for r in expected]
            assert [record["sample_id"] for record in files["lineage.json"][key]] == [r["id"] for r in expected]
            for sample, origin in zip(examples, expected, strict=True):
                messages = sample["messages"]
                if stage == "dpo":
                    assert messages == origin["messages"][:-1] and messages[-1]["role"] == "user"
                    for col in ("chosen", "rejected"):
                        assert sample[col] == {"role": "assistant", "content": origin["preference"][col]}
                else:
                    assert len(messages) >= 4 and messages == origin["messages"]
    assert files["dpo.json"]["ref_model_adapters"] == files["dpo.json"]["adapter_name_or_path"] == "artifacts/sft"
    assert files["dpo.json"]["create_new_adapter"] is False
    assert client.get(endpoint + "/recipe?stage=other").status_code == 422


def test_ranking_evidence_recomputes_both_denominators(client: TestClient, other_client: TestClient) -> None:
    """用 client 和 other_client 重算召回、同 K 命中和真实时延，返回空，统计或权限不符抛 AssertionError。"""
    data = client.post("/api/ranking", json={}).raise_for_status().json()
    assert data["mode"] == "cpu" and data["queries"] == len(ranking.LABELS)
    assert data["dimension"] == 128 and data["metric"] == "cosine"
    assert data["snapshot"] == fingerprint([ranking.DOCUMENTS, ranking.LABELS])
    assert client.get("/api/ranking/" + data["id"]).json() == data
    assert other_client.get("/api/ranking/" + data["id"]).status_code == 404
    for key, col in (("baseline", "before"), ("reranked", "after"), ("retrieval", "recalled")):
        count = hits = expected = 0
        for row in data["details"]:
            assert len(row["recalled"]) == len(set(row["recalled"])) == 20
            assert row["before"] == row["recalled"][:5] and len(row["after"]) == 5
            assert row["after"] == [row["recalled"][i] for i in sorted(
                range(20), key=row["scores"].__getitem__, reverse=True)[:5]]
            assert row["reranked_ms"] >= row["baseline_ms"] > 0
            matches = len(set(row["expected"]) & set(row[col]))
            count += matches
            hits += int(matches > 0)
            expected += len(row["expected"])
        assert data[key]["hits"] == hits
        assert data[key]["hit_rate"] == pytest.approx(hits / data["queries"])
        assert data[key]["recall"] == pytest.approx(count / expected)
    assert any(row["before"] != row["after"] for row in data["details"])
