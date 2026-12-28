"""P02 数据产品和 P03 评测服务的有界、按租户授权的适配层。"""

import hashlib
import json
from collections import Counter
import re
import unicodedata

from fastapi import HTTPException
import httpx

from .core import Actor, peer
from .corpus import fingerprint
from .provenance import demo_enabled, product_id


def decode(response: httpx.Response, service: str) -> object:
    """解析 response HTTP 响应，按 service 字符串标记异常，返回 JSON 值，协议或传输错误抛 HTTPException。"""
    if response.status_code != 200 and response.status_code != 201:
        raise HTTPException(502, f"{service} 返回 HTTP {response.status_code}，请核对服务权限和版本")
    if len(response.content) > 16 * 1024 * 1024:
        raise HTTPException(413, f"{service} 响应超过单批限制")
    try:
        return response.json()
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise HTTPException(502, f"{service} 未返回有效 JSON") from exc


def fetch_export(me: Actor, kind: str) -> tuple[dict, dict]:
    """按 me 店铺身份和 kind 格式取批准导出，返回版本映射和清单凭据字典二元组，格式异常抛 HTTPException。"""
    sku = product_id()
    res = peer("atlas-conversations", me, "GET", f"/api/exports/{kind}",
               params={"product_id": sku}, timeout=10)
    rows = decode(res, "P02")
    environment = res.headers.get("x-atlas-environment", "")
    if not demo_enabled() and environment != "production":
        raise HTTPException(409, "正式环境需要由生产 P02 提供带环境声明的导出")
    export_id = res.headers.get("x-export-id", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", export_id) or not isinstance(rows, list):
        raise HTTPException(502, "P02 缺少导出编号或样本数组")
    if len(rows) > 500:
        raise HTTPException(413, "请将上游商品批次缩小到 500 条以内")
    indexed = {}
    for row in rows:
        if (not isinstance(row, dict) or row.get("product_id") != sku
                or not isinstance(row.get("id"), str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", row["id"])
                or type(row.get("version")) is not int or row["version"] < 1
                or not isinstance(row.get("conversation_id"), str) or not row["conversation_id"]
                or row.get("status", "approved") != "approved" or row.get("active", True) is not True):
            raise HTTPException(502, "P02 样本缺少批准版本、会话或商品归属")
        if not demo_enabled() and (row.get("source_version") == "demo-v1" or row.get("annotation") == "demo"):
            raise HTTPException(409, "P02 批次包含演示样本，禁止进入正式训练")
        key = (row["id"], row["version"])
        if key in indexed:
            raise HTTPException(502, "P02 同一批准版本出现重复记录")
        indexed[key] = row
    return indexed, {"id": export_id, "digest": hashlib.sha256(res.content).hexdigest(), "count": len(rows),
                     "environment": environment, "product_id": sku}


def openai_rows(me: Actor, rows: list[dict]) -> dict:
    """读取 me 店铺的 OpenAI JSONL，按 rows 批准样本列表核对来源后更新原列表，返回导出凭据字典，错版或异常抛 HTTPException。"""
    sku = product_id()
    response = peer("atlas-conversations", me, "GET", "/api/exports/openai",
                    params={"product_id": sku}, timeout=10)
    if response.status_code != 200 or len(response.content) > 16 * 1024 * 1024:
        raise HTTPException(502, "P02 的 OpenAI 文件不可用或超过单批限制")
    key = response.headers.get("x-export-id", "")
    env = response.headers.get("x-atlas-environment", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", key) or (not demo_enabled() and env != "production"):
        raise HTTPException(409, "OpenAI 导出缺少有效编号或正式环境声明")
    try:
        lines = response.content.decode("utf-8-sig").splitlines()
        if len(lines) != len(rows):
            raise ValueError("两次批准导出记录数不相等")
        turns = []
        for line in lines:
            record = json.loads(line)
            if record.get("product_id", sku) != sku or record.get("active", True) is not True:
                raise ValueError("商品或批准状态异常")
            messages = record["messages"]
            if not isinstance(messages, list) or any(set(m) != {"role", "content"} for m in messages):
                raise ValueError("OpenAI 消息字段不符合约定")
            turns.append(messages)
        # 标准 JSONL 可能没有会话编号，按每轮角色和全文的多重集合校验，不依赖跨请求行序。
        by_digest = {fingerprint(turn): turn for turn in turns}
        if Counter(map(fingerprint, turns)) != Counter(fingerprint(row["messages"]) for row in rows):
            raise ValueError("批准快照与 OpenAI 文件错版")
        for row in rows:
            row["messages"] = by_digest[fingerprint(row["messages"])]
    except (ValueError, UnicodeError, AttributeError, TypeError, KeyError, RecursionError) as exc:
        raise HTTPException(409, "OpenAI JSONL 与已批准会话不一致，请重新导入") from exc
    return {"id": key, "digest": hashlib.sha256(response.content).hexdigest(), "count": len(lines),
            "environment": env, "product_id": sku}


def approved_rows(me: Actor, source_format: str = "sharegpt") -> tuple[list[dict], dict]:
    """用 me 身份与 source_format 字符串拉取指定对话格式和 DPO，按批准版本配对，返回样本列表和导出字典，错版抛 HTTPException。"""
    conversations, sft = fetch_export(me, "sharegpt")
    preferences, dpo = fetch_export(me, "dpo")
    if not preferences.keys() <= conversations.keys():
        raise HTTPException(409, "两次导出的批准版本已变化，请重新导入")
    rows = []
    for key, row in conversations.items():
        turns = row.get("conversations")
        if not isinstance(turns, list) or not all(isinstance(m, dict) for m in turns):
            raise HTTPException(502, "P02 多轮导出结构错误")
        messages = [{"role": {"human": "user", "gpt": "assistant"}.get(m.get("from", ""))
                     if isinstance(m.get("from"), str) else None, "content": m.get("value")} for m in turns]
        pref = None
        if pair := preferences.get(key):
            if (pair["conversation_id"] != row["conversation_id"] or not messages
                    or pair.get("chosen") != messages[-1]["content"]):
                raise HTTPException(409, "偏好与批准对话不一致，请重新核实上游发布")
            pref = {"question": pair.get("prompt"), "chosen": pair.get("chosen"),
                    "rejected": pair.get("rejected"), "label": pair.get("annotation")}
        # 不存个人会话编号或标注人，保留可经服务端导出清单回查的批准版本。
        rows.append({"conversation": fingerprint(["p02", row["conversation_id"]]),
                     "source": f"p02/{key[0]}@{key[1]}", "messages": messages, "preference": pref})
    exports = {"sharegpt": sft, "dpo": dpo}
    if source_format == "openai":
        exports["openai"] = openai_rows(me, rows)
    return rows, exports


def verify_exports(me: Actor, exports: dict) -> None:
    """按 me 身份复核 exports 导出凭据字典，无返回；已撤回、摘要不符或状态未知抛 HTTPException。"""
    if not exports:
        return
    pending = {v["id"]: (kind, v) for kind, v in exports.items()}
    if len(pending) != len(exports):
        raise HTTPException(409, "不同格式导出不能共用同一清单编号")
    # 清单按时间倒序分页，旧快照超过检查边界必须重取，禁止在上游失联时绕过撤销检查。
    for offset in range(0, 500, 50):
        res = peer("atlas-conversations", me, "GET", "/api/exports",
                   params={"limit": 50, "offset": offset}, timeout=5)
        obj = decode(res, "P02")
        if not isinstance(obj, dict) or not isinstance(obj.get("items"), list):
            raise HTTPException(502, "P02 清单响应无效")
        for item in obj["items"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise HTTPException(502, "P02 清单编号无效")
            if item["id"] not in pending:
                continue
            kind, expected = pending.pop(item["id"])
            if (item.get("format") != kind or item.get("digest") != expected["digest"]
                    or type(item.get("affected")) is not int or item["affected"] != 0
                    or type(item.get("count")) is not int or item["count"] != expected["count"]):
                raise HTTPException(409, "P02 快照已变更或撤回，请重新导入批准版本")
        if not pending:
            return
        if len(obj["items"]) < 50:
            break
    raise HTTPException(409, "近期 P02 清单中找不到本快照，请重新导入")


def submit_case(me: Actor, run_id: str, question: str, fact: str) -> str:
    """以 me 身份和 run_id、question、fact 字符串提交验证集案例，返回 P03 案例号，服务异常抛 HTTPException。"""
    response = peer("atlas-evals", me, "POST", "/api/cases", timeout=8,
                    headers={"Idempotency-Key": f"tuning-{run_id}"},
                    json={"name": f"风格事实保留 {run_id[:8]}", "input": question,
                          "expected": fact, "category": "rag", "product_id": product_id()})
    data = decode(response, "P03")
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,100}", data["id"]):
        raise HTTPException(502, "P03 未返回有效案例标识")
    return data["id"]


def compare_remote(me: Actor, run_id: str, question: str, fact: str, expected: list[dict]) -> dict:
    """按 me 身份用 run_id、question、fact 字符串调用 P03，核对 expected 三版列表，返回诊断字典，协议异常抛 HTTPException。"""
    if max(len(question), len(fact)) > 500:
        raise HTTPException(422, "验证样本超过 P03 对照上限，请选择较短的审核数据")
    response = peer("atlas-evals", me, "POST", "/api/models/compare", timeout=15,
                    json={"run_id": run_id, "question": question, "fact": fact})
    data = decode(response, "P03")
    if (not isinstance(data, dict) or not isinstance(data.get("id"), str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", data["id"])
            or data.get("run_id") != run_id or data.get("mode") != "fact-retention"
            or data.get("question") != unicodedata.normalize("NFKC", question)
            or data.get("fact") != unicodedata.normalize("NFKC", fact)
            or not isinstance(data.get("items"), list) or len(data["items"]) != 3):
        raise HTTPException(502, "P03 对照报告缺少正确版本或完整阶段")
    records = []
    # 版本必须逐一对应。本地计算不能代替 P03 经服务凭据回调获得的证据。
    for actual, local in zip(data["items"], expected, strict=True):
        if (not isinstance(actual, dict) or actual.get("stage") != local["stage"]
                or actual.get("model") != local["model"]
                or (actual.get("sensitive_output") is False and
                    actual.get("answer") != unicodedata.normalize("NFKC", local["answer"]))
                or type(actual.get("fact_retained")) is not bool or type(actual.get("sensitive_output")) is not bool):
            raise HTTPException(502, "P03 返回的对照模型与当前冻结版本不一致")
        records.append({key: actual[key] for key in ("stage", "model", "fact_retained", "sensitive_output")})
    return {"id": data["id"], "items": records, "input_digest": fingerprint([run_id, question, fact]),
            "passed": all(rec["fact_retained"] and not rec["sensitive_output"] for rec in records),
            "release_authorized": False}
