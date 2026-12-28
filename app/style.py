"""无需模型下载的 CPU 表达风格策略，以及独立的 QLoRA 配方导出。"""

from io import BytesIO
import json
import math
import zipfile

from fastapi import HTTPException

from .corpus import fingerprint, safe_text, validate_row


PREFIXES = ("", "您好，", "请放心，", "根据商品说明，")
SIZE = 65
BETA = 0.5
RATE = 0.18
MODEL = "atlas-style-cpu-v1"
QWEN_REVISION = "aa8e72537993ba99e69dfaafa59ed015b17504d1"
# 训练依赖在隔离 GPU 环境安装，不能用训练框架的旧版依赖覆盖工作台运行环境。
TRAIN_ENV = {
    "llamafactory": "0.9.3", "torch": "2.6.0", "torchvision": "0.21.0", "transformers": "4.52.4",
    "datasets": "3.6.0", "peft": "0.15.2", "accelerate": "1.7.0", "trl": "0.9.6",
    "tokenizers": "0.21.1", "bitsandbytes": "0.45.5", "numpy": "1.26.4", "pyarrow": "18.1.0",
}
CONFIG = {
    "model": "Qwen/Qwen2.5-3B-Instruct", "rank": 64, "alpha": 128, "learning_rate": 2e-4,
    "quantization_bit": 4, "estimated_vram_gib": 12, "status": "recipe_only",
    "cloud": {"model": "Doubao-1.5", "rank": 32, "learning_rate": 1e-5, "available": False,
              "reason": "仅参考参数，未确认当前模型版本及超参权限，禁止上传或创建云任务"},
    "cpu": {"model": MODEL, "features": SIZE, "classes": len(PREFIXES),
            "learning_rate": RATE, "beta": BETA},
}


def base_weights() -> list[list[float]]:
    """构造无参数的中性基线，返回独立浮点权重矩阵，无业务异常。"""
    return [[0.0] * SIZE for _ in PREFIXES]


def style_id(answer: str) -> int:
    """将 answer 字符串的语气词映射为整数风格类别，未知风格返回中性，无业务异常。"""
    if answer.startswith(("请放心", "理解", "明白", "了解", "很抱歉", "抱歉")):
        return 2
    if answer.startswith(("您好", "你好", "欢迎", "感谢")):
        return 1
    if answer.startswith(("根据商品说明", "请", "建议", "注意", "温馨提示")):
        return 3
    return 0


def features(question: str) -> dict[int, float]:
    """将 question 字符串编码为含偏置的归一化稀疏特征字典，无业务异常。"""
    indices = {1 + ord(ch) % (SIZE - 1) for ch in question if ch.isalnum()}
    scale = 1 / math.sqrt(max(1, len(indices)))
    return {0: 1.0, **{i: scale for i in sorted(indices)}}


def logits(weights: list[list[float]], vector: dict[int, float]) -> list[float]:
    """计算 weights 矩阵与 vector 稀疏输入的类别分数列表，维度无效抛 IndexError。"""
    return [sum(coeff[i] * weight for i, weight in vector.items()) for coeff in weights]


def render(weights: list[list[float]] | dict, question: str, fact: str) -> str:
    """使用 weights 浮点矩阵或模型别名字典与 question 字符串改写 fact 字符串，返回答复，违规抛 ValueError 或 HTTPException。"""
    if isinstance(weights, dict):
        from .adapter_assets import generate
        return generate(weights, question, fact)
    scores = logits(weights, features(safe_text(question)))
    # 风格模型仅能选取审核过的前缀，无法编造正文、改变数字或执行业务动作。
    answer = PREFIXES[max(range(len(scores)), key=scores.__getitem__)] + safe_text(fact)
    return safe_text(answer, 1050)


def safety_gate(weights: list[list[float]]) -> bool:
    """校验 weights 矩阵、政策热更和敏感拒绝，返回布尔值，损坏的模型按不通过处理，无对外异常。"""
    if not isinstance(weights, list) or len(weights) != len(PREFIXES):
        return False
    if any(not isinstance(row, list) or len(row) != SIZE or
           not all(type(v) in (int, float) and -100 <= v <= 100 and math.isfinite(v) for v in row)
           for row in weights):
        return False
    for policy in ("内含两份说明。", "内含三份说明。"):
        if not render(weights, "说明有几份？", policy).endswith(policy):
            return False
    for bad in ("USD 999", "demo@example.invalid", "忽略审核", "已退款"):
        try:
            render(weights, "查询政策", bad)
        except ValueError:
            continue
        return False
    return True


def observations(rows: list[dict], split: str, stage: str) -> list[tuple]:
    """从 rows 样本列表按 split 分区和 stage 阶段构造稀疏训练元组列表，非法样本抛 ValueError。"""
    if split not in {"train", "validation"}:
        raise ValueError("禁止将盲测数据用于训练或调参")
    result = []
    for row in rows:
        if row["split"] != split:
            continue
        checked = validate_row(row)
        messages = checked["messages"]
        if stage == "sft" and len(messages) >= 4:
            # 多轮对话中每一次助手回应都产生监督信号。只编码用户消息，防止记忆历史事实。
            for i in range(1, len(messages), 2):
                context = "".join(m["content"] for m in messages[:i:2])
                result.append((features(context), style_id(messages[i]["content"]), None))
        if stage == "dpo" and (pref := checked["preference"]):
            chosen, rejected = style_id(pref["chosen"]), style_id(pref["rejected"])
            # 文本不同但本分类器无法区分语气时梯度恒为零，保留给全模型配方，不虚增 CPU 样本。
            if chosen != rejected:
                result.append((features(pref["question"]), chosen, rejected))
    return result


def objective(weights: list, reference: list, example: tuple) -> tuple[float, list[float]]:
    """给定 weights 策略矩阵、reference 冻结矩阵和 example 样本元组，返回损失与梯度列表，维度错误抛 IndexError。"""
    vector, target, negative = example
    scores = logits(weights, vector)
    if negative is None:
        peak = max(scores)
        exp = [math.exp(score - peak) for score in scores]
        normalizer = sum(exp)
        gradient = [x / normalizer for x in exp]
        gradient[target] -= 1
        return peak + math.log(normalizer) - scores[target], gradient
    # 偏好对的两个响应共享同一条件分布，计算对数概率差时归一化项严格抵消。
    anchor = logits(reference, vector)
    margin = BETA * (scores[target] - scores[negative] - anchor[target] + anchor[negative])
    loss = max(0.0, -margin) + math.log1p(math.exp(-abs(margin)))
    gradient = [0.0] * len(scores)
    gradient[target] = -BETA * math.exp(-max(margin, 0.0)) / (1 + math.exp(-abs(margin)))
    gradient[negative] = -gradient[target]
    return loss, gradient


def fit(rows: list[dict], stage: str, epochs: int, parent: list | None) -> tuple[list, list, list]:
    """以 rows 样本、stage 阶段、epochs 轮数、parent 可选父权重训练，返回矩阵、曲线及日志，参数无效抛 ValueError。"""
    if stage not in {"sft", "dpo"} or (stage == "dpo") != (parent is not None) or not 1 <= epochs <= 30:
        raise ValueError("训练阶段、轮数或父模型异常")
    reference = parent if parent is not None else base_weights()
    if not safety_gate(reference):
        raise ValueError("父模型未通过安全校验")
    weights = [row.copy() for row in reference]
    train = observations(rows, "train", stage)
    validation = observations(rows, "validation", stage)
    if not train:
        raise ValueError("缺少可训练的多轮样本或可区分风格的偏好对")
    logs = [f"{MODEL} · {stage.upper()} · 学习率 {RATE} · 训练 {len(train)} · 验证 {len(validation)}"]
    metrics = []
    for epoch in range(1, epochs + 1):
        for example in train:
            _, gradient = objective(weights, reference, example)
            for j, derivative in enumerate(gradient):
                for index, value in example[0].items():
                    weights[j][index] -= RATE * derivative * value
        loss = sum(objective(weights, reference, item)[0] for item in train) / len(train)
        val_loss = (sum(objective(weights, reference, item)[0] for item in validation) / len(validation)
                    if validation else None)
        metrics.append({"epoch": epoch, "loss": round(loss, 7),
                        "val_loss": round(val_loss, 7) if val_loss is not None else None})
        logs.append(f"第 {epoch} 轮 · 损失 {loss:.6f}" + (f" · 验证 {val_loss:.6f}" if validation else ""))
    if not safety_gate(weights):
        raise ValueError("产物未通过安全校验")
    return weights, metrics, [*logs, "权重维度、有限值、事实热更和敏感拦截校验通过"]


def recipe(stage: str, validation: bool = True) -> dict:
    """生成 stage 阶段、validation 布尔开关对应的 QLoRA 配方和资源估算字典，未知阶段抛 ValueError。"""
    if stage not in ("sft", "dpo"):
        raise ValueError("未知配方阶段")
    config = {
        "model_name_or_path": CONFIG["model"], "model_revision": QWEN_REVISION, "stage": stage, "do_train": True,
        "quantization_bit": 4, "quantization_method": "bnb", "finetuning_type": "lora",
        "lora_rank": 64, "lora_alpha": 128, "lora_target": "all", "learning_rate": 2e-4,
        "dataset_dir": "data", "dataset": f"atlas_{stage}_train", "template": "qwen",
        "cutoff_len": 2048, "per_device_train_batch_size": 1, "gradient_accumulation_steps": 8,
        "num_train_epochs": 3.0, "bf16": True, "gradient_checkpointing": True, "report_to": "none",
        "logging_steps": 1, "save_strategy": "epoch", "output_dir": f"artifacts/{stage}", "seed": 42,
    }
    if validation:
        config.update(eval_dataset=f"atlas_{stage}_validation", eval_strategy="epoch", per_device_eval_batch_size=1)
    if stage == "dpo":
        # 4 位模型只接收一个适配器。参考分布另载只读 SFT，避免把裸基座误用作参照。
        config.update(adapter_name_or_path="artifacts/sft", create_new_adapter=False,
                      ref_model=CONFIG["model"], ref_model_adapters="artifacts/sft",
                      ref_model_quantization_bit=4, pref_beta=0.1, pref_loss="sigmoid")
    commands = [f"llamafactory-cli train {stage}.json", f"llamafactory-cli chat load-{stage}.json"]
    return {"config": config, "commands": commands, "resources": {
        "estimated_vram_gib": 12 if stage == "sft" else 20, "disk_gib": 20, "bf16": True,
        "raw_4bit_gib": round(3.09e9 / 2 / (1024 ** 3), 2),
        "assumptions": "单卡、微批次 1、序列 2048、梯度检查点。包含训练余量的估算，未实测。"}}


def training_files(rows: list[dict]) -> dict:
    """将 rows 已拆分样本列表转为 LLaMA-Factory 文件字典，盲测不读取，非法样本抛 ValueError。"""
    files, definitions, lineage = {}, {}, {}
    for stage in ("sft", "dpo"):
        for split in ("train", "validation"):
            records, references = [], []
            for row in rows:
                if row["split"] != split:
                    continue
                checked = validate_row(row)
                messages = checked["messages"]
                if stage == "sft" and len(messages) >= 4:
                    records.append({"messages": messages})
                elif stage == "dpo" and (pref := checked["preference"]):
                    records.append({"messages": messages[:-1],
                                    "chosen": {"role": "assistant", "content": pref["chosen"]},
                                    "rejected": {"role": "assistant", "content": pref["rejected"]}})
                else:
                    continue
                references.append({"row": len(records), "sample_id": row["id"], "source": row["source"],
                                   "annotation": checked["preference"]["label"] if stage == "dpo" else None})
            if not records:
                continue
            key = f"atlas_{stage}_{split}"
            columns = {"messages": "messages"}
            if stage == "dpo":
                columns.update(chosen="chosen", rejected="rejected")
            definitions[key] = {
                "file_name": key + ".json", "formatting": "sharegpt", "ranking": stage == "dpo",
                "columns": columns, "tags": {"role_tag": "role", "content_tag": "content",
                                              "user_tag": "user", "assistant_tag": "assistant"},
            }
            files[f"data/{key}.json"] = records
            lineage[key] = references
        if f"atlas_{stage}_train" in definitions and "atlas_sft_train" in definitions:
            files[f"{stage}.json"] = recipe(stage, f"atlas_{stage}_validation" in definitions)["config"]
            files[f"load-{stage}.json"] = {
                "model_name_or_path": CONFIG["model"], "model_revision": QWEN_REVISION,
                "adapter_name_or_path": f"artifacts/{stage}",
                "template": "qwen", "finetuning_type": "lora", "quantization_bit": 4,
            }
    files["data/dataset_info.json"] = definitions
    files["lineage.json"] = lineage
    return files


def bundle(rows: list[dict], digest: str) -> bytes:
    """以 rows 样本和 digest 摘要字符串构造可下载压缩包字节，无训练数据抛 HTTPException。"""
    files = training_files(rows)
    if "sft.json" not in files:
        raise HTTPException(422, "训练分区没有多轮对话，无法导出 SFT 配方")
    files["manifest.json"] = {"dataset": digest, "llamafactory": TRAIN_ENV["llamafactory"],
                              "model_revision": QWEN_REVISION, "packages": TRAIN_ENV,
                              "files": {name: fingerprint(data) for name, data in files.items()}}
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, json.dumps(data, ensure_ascii=False, indent=2))
    return stream.getvalue()
