"""用每次不同的合成问题验证当前部署的文本推理通道，不输出提示词、供应商原文及认证信息。"""
from __future__ import annotations

import argparse
import json
import secrets
import time
from urllib.parse import urlsplit

from .llm import ModelError, _endpoint, complete, mode, model_for


def _verify(channel: str, requested: str | None, timeout: float) -> dict:
    """按 channel（通道 str）、requested（可选路由 str）、timeout（秒 float）验证回执，返回摘要 dict，失败抛 ModelError 或 SystemExit。"""
    expected = model_for(requested)
    # 固定健康检查可能被缓存、静态桩或上一轮响应误判为成功。挑战值每次独立产生，不传入架构约束。
    number = 10000 + secrets.randbelow(90000)
    prompt = f"请将数字 {number} 原样写入 count 字段。只输出一个 JSON 对象，count 为整数，不加其他字段。"
    body = {"messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"}, "max_tokens": 64}
    if requested is not None:
        body["model"] = requested
    start = time.monotonic()
    data = complete(body, timeout)
    if data["source"] != channel or data["model"] != expected or data["model_origin"] == "configured":
        raise SystemExit("返回的模型或通道未通过校验。")
    answer = json.loads(data["choices"][0]["message"]["content"])
    if type(answer.get("count")) is not int or answer != {"count": number}:
        raise SystemExit("模型已返回，但未通过本次随机答案校验。")
    return {"source": channel, "model": data["model"], "verified": True,
            "id_origin": data["id_origin"], "usage": data.get("usage"),
            "elapsed_ms": round((time.monotonic() - start) * 1000)}


def main() -> None:
    """读取授权范围、模型名与时限，无函数参数，成功打印摘要并返回 None，拒绝、配置或调用失败抛 SystemExit。"""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    access = parser.add_mutually_exclusive_group()
    access.add_argument("--allow-remote", action="store_true", help="显式允许 AppKey 服务执行一次可能收费的调用")
    access.add_argument("--allow-loopback", action="store_true", help="仅允许受控本机回环 AppKey 接口")
    parser.add_argument("--model", help="检查已配置的逻辑模型名，缺省使用默认部署")
    parser.add_argument("--timeout", type=float, default=60.0, help="本次检查的总时限，单位为秒，最多 300 秒")
    args = parser.parse_args()
    try:
        source = mode()
        if source == "offline":
            raise SystemExit("当前已显式关闭在线与 CLI 模型调用。")
        if args.allow_loopback:
            # 仅本机检查不能在模式或地址误配时意外访问远端。
            if source != "appkey" or urlsplit(_endpoint()[0]).hostname not in {"127.0.0.1", "::1"}:
                raise SystemExit("本机检查只允许回环 AppKey 服务。")
        elif source == "appkey" and not args.allow_remote:
            raise SystemExit("AppKey 请求可能收费。受控回环测试请添加 --allow-loopback，其他服务需 --allow-remote。")
        print(json.dumps(_verify(source, args.model, args.timeout), ensure_ascii=False, allow_nan=False))
    except ModelError as exc:
        raise SystemExit("模型检查失败（" + exc.code + "）") from None


if __name__ == "__main__":
    main()
