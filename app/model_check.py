"""发送一个无业务数据的短请求，验证部署选择的本地 CLI 或兼容 AppKey 服务。"""
import argparse
import json

from .llm import ModelError, complete, mode


def main() -> None:
    """从命令行读取是否允许远端计费，无函数参数和返回值，模式错误或请求失败抛 SystemExit。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-remote", action="store_true", help="显式允许 AppKey 服务执行一次可能收费的调用")
    args = parser.parse_args()
    try:
        source = mode()
        if source == "offline":
            raise SystemExit("当前已显式关闭在线与 CLI 模型调用。")
        if source == "appkey" and not args.allow_remote:
            raise SystemExit("AppKey 请求可能收费，确认后添加 --allow-remote。")
        data = complete({"messages": [{"role": "user", "content": "请只返回字段 count 值为数字 2 的 JSON 对象。"}],
                         "response_format": {"type": "json_object"}, "max_tokens": 64})
        # 不把供应商原始响应打印到终端，只有结构和已知答案都正确才视为验证成功。
        result = json.loads(data["choices"][0]["message"]["content"])
        if result != {"count": 2}:
            raise SystemExit("模型已返回，但未通过预期答案校验。")
        print(json.dumps({"source": data["source"], "model": data["model"], "verified": True,
                          "usage": data.get("usage")}, ensure_ascii=False))
    except ModelError as exc:
        raise SystemExit("模型检查失败（" + exc.code + "）") from None


if __name__ == "__main__":
    main()
