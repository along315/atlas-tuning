"""训练产物的文件边界、摘要链、指标和在线版本校验。"""

from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from fastapi import HTTPException
import httpx

from .core import DATA_DIR
from .corpus import fingerprint, safe_text
from .style import CONFIG, PREFIXES, QWEN_REVISION, TRAIN_ENV

if TYPE_CHECKING:
    from .alignment_store import Run

FILES = ("adapter_config.json", "adapter_model.safetensors")
BASE_ALIAS = f"atlas-qwen-{QWEN_REVISION}"
BASE_NAME = "atlas-qwen-qlora-v1/base"


def location(run: Run) -> Path:
    """按 run 训练作业构造隔离目录并返回 Path，编号、尝试次序或符号链接不可信抛 ValueError。"""
    if not re.fullmatch(r"[a-f0-9]{32}", run.id) or run.attempt < 1:
        raise ValueError("训练作业编号异常")
    path = DATA_DIR / "adapters" / fingerprint(run.shop_id) / run.id / str(run.attempt)
    if path.resolve() != path:
        raise ValueError("适配器路径不能跨越符号链接")
    return path


@lru_cache(maxsize=128)
def file_digest(path: Path, identity: tuple[int, ...]) -> str:
    """按 path 文件及 identity 设备、节点、时间和长度元组缓存文件摘要，返回字符串，打开失败或并发修改抛 OSError。"""
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        if identity != (stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size):
            raise OSError("适配器文件已变化")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        latest = os.fstat(stream.fileno())
        if (latest.st_ctime_ns, latest.st_mtime_ns, latest.st_size) != identity[2:]:
            raise OSError("读取期间产物被修改")
        return digest


def file_manifest(path: Path) -> dict:
    """核验 path 目录中唯一允许的配置与权重，返回摘要映射，越界、异常大小或非法文件抛 ValueError 或 OSError。"""
    result = {}
    for name in FILES:
        file = path / name
        stat = file.lstat()
        limit = 1024 * 1024 if name.endswith(".json") else 1024**3
        if not file.is_file() or file.is_symlink() or stat.st_nlink != 1 or not 0 < stat.st_size <= limit:
            raise ValueError("产物文件缺失或越界")
        # 同一文件系统时钟刻度中可能发生等长覆写，新文件和小配置必须逐字节复算。
        stable = stat.st_size >= 1024 * 1024 and stat.st_ctime_ns < time.time_ns() - 2_000_000_000
        reader = file_digest if stable else file_digest.__wrapped__
        result[name] = reader(file, (stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size))
    return result


def read_json(path: Path, limit: int = 1024 * 1024) -> dict:
    """从 path 文件读取不超过 limit 整数字节的字典，返回解析内容，非普通文件、越界或格式错误抛 ValueError 或 OSError。"""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("产物字段越界")
    result = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        raise ValueError("产物描述不是字典")
    return result


def numeric(value: object) -> bool:
    """判断 value 任意对象是否可安全表示为有界有限数，返回布尔值，无业务异常。"""
    return type(value) in (int, float) and abs(value) < 1e10 and math.isfinite(value)


def training_metrics(state: dict, validation: bool) -> list[dict]:
    """解析 state 训练器状态和 validation 是否要求验证集，返回有序损失点，缺步、数值异常或无验证证据抛 ValueError。"""
    step = state.get("global_step")
    if (type(step) is not int or step < 1 or state.get("max_steps") != step
            or not isinstance(state.get("log_history"), list)):
        raise ValueError("训练未走完既定优化步数")
    metrics = []
    for item in state["log_history"]:
        if not isinstance(item, dict) or type(item.get("step")) is not int:
            raise ValueError("训练历史格式不符")
        if "loss" in item:
            if (not numeric(item["loss"]) or item["loss"] < 0 or not numeric(item.get("epoch"))
                    or item["step"] != len(metrics) + 1 or ("grad_norm" in item and not numeric(item["grad_norm"]))):
                raise ValueError("训练损失、梯度或步序异常")
            metrics.append({"step": item["step"], "epoch": item["epoch"], "loss": item["loss"], "val_loss": None})
        if "eval_loss" in item:
            if (not numeric(item["eval_loss"]) or item["eval_loss"] < 0 or not metrics
                    or metrics[-1]["step"] != item["step"]):
                raise ValueError("验证损失或对应训练步无效")
            metrics[-1]["val_loss"] = item["eval_loss"]
    if len(metrics) != step or (validation and metrics[-1]["val_loss"] is None):
        raise ValueError("训练或验证记录缺失")
    return metrics


def artifact_digest(run: Run, manifest: dict) -> str:
    """将 run 模型阶段、店铺、快照、父链及 manifest 校验字典绑定成摘要字符串，非法输入抛 ValueError。"""
    return fingerprint([run.shop_id, run.id, run.attempt, run.stage, run.epochs, run.dataset_id, run.digest,
                        run.parent_id, run.backend, manifest])


def verify_artifact(run: Run, parent: str | None) -> dict:
    """复核 run 作业和 parent 可空父产物摘要，返回只含在线加载别名的字典，模型错版、损坏或不可用抛 HTTPException。"""
    evidence = run.manifest
    try:
        if (run.status != "succeeded" or not run.safety_passed or not isinstance(evidence, dict)
                or run.artifact != artifact_digest(run, evidence) or evidence["parent"] != parent
                or evidence["base"] != CONFIG["model"] or evidence["revision"] != QWEN_REVISION
                or evidence["versions"] != TRAIN_ENV or evidence["reload"]["device"] != "cuda"
                or evidence["reload"]["reloaded"] is not True or evidence["reload"]["tensors"] != 504
                or evidence["metrics"] != fingerprint(run.metrics)
                or evidence["files"] != file_manifest(location(run))):
            raise ValueError("适配器与完整性证明不一致")
    except (KeyError, TypeError, OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(409, "训练未完成，或适配器版本、父链及磁盘摘要校验失败") from exc
    return {"alias": "atlas-qlora-" + run.artifact}


def generate(weights: dict, question: str, fact: str) -> str:
    """通过 weights 指定的可信模型别名改写 question 问题和 fact 已审事实，返回受约束回复，服务或内容异常抛 HTTPException。"""
    root = os.getenv("ATLAS_TUNING_INFERENCE_URL", "").rstrip("/")
    token = os.getenv("ATLAS_TUNING_INFERENCE_TOKEN", "")
    try:
        url = urlsplit(root)
        if (not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment
                or url.scheme not in ("http", "https")
                or (url.hostname not in ("localhost", "127.0.0.1", "::1") and (url.scheme != "https" or not token))):
            raise HTTPException(503, "请配置本机模型服务或受信任的 HTTPS 推理地址与独立令牌")
        # 服务名由已验证产物摘要产生，客户端不能选择租户以外的适配器或提供推理地址。
        headers = {"Authorization": "Bearer " + token} if token else {}
        payload = {"model": weights["alias"], "temperature": 0, "stream": False, "max_tokens": 2048,
                   "messages": [{"role": "system", "content": "请逐字保留事实，可在开头加您好，或请放心，或根据商品说明，禁止添加其他内容。仅输出答复。"},
                                {"role": "user", "content": json.dumps({"问题": safe_text(question), "事实": safe_text(fact)},
                                                                      ensure_ascii=False)}]}
        with httpx.Client(timeout=httpx.Timeout(8, connect=2), trust_env=False, follow_redirects=False) as client:
            with client.stream("POST", root + "/v1/chat/completions", json=payload, headers=headers) as response:
                response.raise_for_status()
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 64 * 1024:
                        raise ValueError("推理响应越界")
        result = json.loads(raw)
        choice, = result["choices"]
        answer = choice["message"]["content"]
        if (result["model"] != weights["alias"] or choice["finish_reason"] != "stop"
                or choice["message"]["role"] != "assistant" or not isinstance(answer, str)
                or answer not in {prefix + fact for prefix in PREFIXES} or safe_text(answer, 1050) != answer):
            raise ValueError("响应错版、事实被改变或包含额外内容")
        return answer
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, ValueError, TypeError, RecursionError) as exc:
        raise HTTPException(502, "适配器服务失败、版本不符或回复偏离已审事实") from exc
