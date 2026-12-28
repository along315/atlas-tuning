"""仅由受控训练进程使用的独立运行时。隔离解释器不导入 Web 服务或数据库凭据。"""

from __future__ import annotations

import gc
from importlib.metadata import version
import json
from pathlib import Path
import sys


def create_tiny_model() -> None:
    """无参数，在工作目录创建随机初始化的微型 Qwen2 与字符分词器，无返回，依赖或磁盘错误向上传递。"""
    import torch
    from tokenizers import Tokenizer, models, pre_tokenizers
    from transformers import PreTrainedTokenizerFast, Qwen2Config, Qwen2ForCausalLM

    # 只使用训练分区建立字符表，防止验证问题通过词表构造参与训练。
    corpus = Path("data/atlas_sft_train.json").read_text(encoding="utf-8")
    special = ["<unk>", "<|endoftext|>", "<|im_start|>", "<|im_end|>"]
    vocab = {s: i for i, s in enumerate(special + sorted(set(corpus + "systemuserassistant\n")))}
    core = Tokenizer(models.WordLevel(vocab, unk_token="<unk>"))
    core.pre_tokenizer = pre_tokenizers.Split("", behavior="isolated")
    tokenizer = PreTrainedTokenizerFast(tokenizer_object=core, unk_token=special[0], pad_token=special[1],
                                       eos_token=special[3], additional_special_tokens=special[2:])
    tokenizer.save_pretrained("tiny")
    torch.manual_seed(42)
    config = Qwen2Config(vocab_size=len(tokenizer), hidden_size=32, intermediate_size=64,
                         num_hidden_layers=2, num_attention_heads=4, num_key_value_heads=2,
                         bos_token_id=1, eos_token_id=3, pad_token_id=1, max_position_embeddings=1024)
    Qwen2ForCausalLM(config).save_pretrained("tiny")


def validate_tensors(directory: Path, config: dict, shape: tuple[int, int, int, int]) -> int:
    """按 directory 目录、config 训练字典及 shape 层数和三个通道宽度元组验证 LoRA，返回张量数，缺失或损坏抛 ValueError。"""
    import torch
    from safetensors.torch import load_file

    layers, hidden, kv, intermediate = shape
    targets = {"self_attn.q_proj": (hidden, hidden), "self_attn.k_proj": (hidden, kv),
               "self_attn.v_proj": (hidden, kv), "self_attn.o_proj": (hidden, hidden),
               "mlp.gate_proj": (hidden, intermediate), "mlp.up_proj": (hidden, intermediate),
               "mlp.down_proj": (intermediate, hidden)}
    weights = load_file(str(directory / "adapter_model.safetensors"), device="cpu")
    rank = config["lora_rank"]
    expected = {}
    for layer in range(layers):
        for name, (width, height) in targets.items():
            prefix = f"base_model.model.model.layers.{layer}.{name}"
            expected[f"{prefix}.lora_A.weight"] = (rank, width)
            expected[f"{prefix}.lora_B.weight"] = (height, rank)
    if set(weights) != set(expected):
        raise ValueError("训练产物缺少完整的 Qwen2 投影矩阵或含多余张量")
    for key, tensor in weights.items():
        if (tuple(tensor.shape) != expected[key] or not tensor.is_floating_point()
                or not torch.isfinite(tensor).all().item()):
            raise ValueError("LoRA 权重维度、精度或有限性校验失败")
    if not any(torch.count_nonzero(t).item() for key, t in weights.items() if key.endswith("lora_B.weight")):
        raise ValueError("所有增量矩阵均为零，未产生有效更新")
    return len(weights)


def reload_model(config: dict, smoke: bool) -> dict:
    """按 config 训练字典、smoke 布尔标志独立重载适配器，返回校验证据字典，模型异常抛 ValueError 或 RuntimeError。"""
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    output = Path(config["output_dir"])
    adapter = json.loads((output / "adapter_config.json").read_text(encoding="utf-8"))
    if (adapter["base_model_name_or_path"] != config["model_name_or_path"] or adapter["peft_type"] != "LORA"
            or adapter["r"] != config["lora_rank"] or adapter["lora_alpha"] != config["lora_alpha"]
            or adapter["task_type"] != "CAUSAL_LM"):
        raise ValueError("适配器来源或参数不匹配")
    count = validate_tensors(output, config, (2, 32, 16, 64) if smoke else (36, 2048, 256, 11008))
    kwargs = {"revision": config["model_revision"], "local_files_only": True, "trust_remote_code": False}
    tokenizer = AutoTokenizer.from_pretrained(config["model_name_or_path"], **kwargs)
    if not smoke:
        kwargs.update(device_map={"": 0}, quantization_config=BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=torch.bfloat16))
    base = AutoModelForCausalLM.from_pretrained(config["model_name_or_path"], **kwargs)
    model = PeftModel.from_pretrained(base, str(output), is_trainable=False, local_files_only=True).eval()
    # 重新读取磁盘模型并对同一输入关闭、启用增量，排除空壳权重和装载后仍然只运行基座的情形。
    batch = tokenizer("您好，请问如何查看资料？", return_tensors="pt").to(model.device)
    with torch.inference_mode():
        with model.disable_adapter():
            before = model(**batch).logits[:, -1].float()
        after = model(**batch).logits[:, -1].float()
    if not torch.isfinite(after).all().item() or not torch.isfinite(before).all().item() or torch.equal(before, after):
        raise ValueError("适配器重加载未通过有限性和有效性对照")
    return {"reloaded": True, "tensors": count, "device": model.device.type,
            "max_logit_delta": float((after - before).abs().max())}


def execute(stage: str, smoke: bool = False) -> dict:
    """以 stage 阶段字符串及 smoke 本地短训标志执行真实训练，返回校验字典，框架失败或依赖错版抛异常。"""
    import torch
    from llamafactory.train.tuner import run_exp

    config = json.loads(Path(f"{stage}.json").read_text(encoding="utf-8"))
    pins = json.loads(Path("versions.json").read_text(encoding="utf-8"))
    for package, required in pins.items():
        if smoke and package == "bitsandbytes":
            continue
        if version(package).split("+")[0] != required:
            raise RuntimeError(f"依赖版本不匹配 {package}")
    if smoke:
        if stage == "sft":
            create_tiny_model()
        # 仅隔离自检可替换为微型随机权重；生产 worker 没有 CPU 降级或缩减训练步数的分支。
        config.update(model_name_or_path="tiny", use_cpu=True, bf16=False, gradient_checkpointing=False,
                      lora_rank=4, lora_alpha=8, cutoff_len=512, gradient_accumulation_steps=1,
                      num_train_epochs=1.0, max_steps=2, disable_tqdm=True)
        config.pop("quantization_bit")
        if stage == "dpo":
            config.update(ref_model="tiny")
            config.pop("ref_model_quantization_bit")
    elif not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise RuntimeError("本机缺少可用的 BF16 CUDA 设备")
    Path("phase").write_text("training", encoding="utf-8")
    run_exp(args=config)
    gc.collect()
    if not smoke:
        torch.cuda.empty_cache()
    Path("phase").write_text("reload", encoding="utf-8")
    return reload_model(config, smoke)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in {"sft", "dpo"} or sys.argv[2] not in {"train", "smoke"}:
        raise SystemExit("需要指定阶段及执行模式")
    report = execute(sys.argv[1], sys.argv[2] == "smoke")
    Path("verification.json").write_text(json.dumps(report, allow_nan=False), encoding="utf-8")
