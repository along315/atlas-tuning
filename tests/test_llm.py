"""共享模型契约测试。使用合成对话和回环 HTTP，真实 Ollama 仅在显式启用时调用。"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

# 独立仓从 app 导入；尚未复制时允许在共享目录单独验收。
if (Path(__file__).resolve().parents[1] / "app" / "llm.py").is_file():
    from app import llm
else:
    import llm


@pytest.fixture(autouse=True)
def isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    """用 monkeypatch（pytest 补丁）隔离部署配置，返回 None，无业务异常。"""
    for name in ("ATLAS_LLM_MODE", "ATLAS_LLM_APPKEY", "ATLAS_LLM_BASE_URL", "ATLAS_LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)


def question(text: str = "返回一段测试文本。") -> dict:
    """从 text（用户文本 str）创建独立请求 dict，无业务异常。"""
    return {"messages": [{"role": "user", "content": text}], "model": "atlas-auto"}


def lookup(name: str = "lookup") -> dict:
    """按 name（函数名 str）声明只接受合成商品编码的工具，返回 dict，无业务异常。"""
    schema = {"type": "object", "properties": {"sku": {"type": "string", "pattern": "^[A-Z]+-[0-9]+$"}},
              "required": ["sku"], "additionalProperties": False}
    return {"type": "function", "function": {"name": name, "parameters": schema}}


def action(identifier: str = "act1", name: str = "lookup", arguments: str = '{"sku":"KT-27"}') -> dict:
    """以 identifier、name、arguments（三个 str）生成工具建议 dict，无业务异常。"""
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": arguments}}


def response(text: str | None = "合成回复", calls: list | None = None, reason: str = "stop") -> dict:
    """组合 text（可选文本）、calls（候选列表）和 reason（结束码 str），返回模拟供应商 dict，无业务异常。"""
    message = {"role": "assistant", "content": text, "reasoning_content": "不可公开的合成字段"}
    if calls is not None:
        message["tool_calls"] = calls
    return {"model": "example-v2", "choices": [{"finish_reason": reason, "message": message}]}


def reject(code: str, body: dict, timeout: float | None = None) -> None:
    """检查 body（请求字典）在 timeout（秒）下只抛 code（str）错误，返回 None，断言失败抛 AssertionError。"""
    with pytest.raises(llm.ModelError) as error:
        llm.complete(body, timeout)
    assert str(error.value) == error.value.code == code


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> dict:
    """通过 monkeypatch（pytest 补丁）替换子进程边界，返回调用字典，异常由测试断言报告。"""
    state = {"out": b"ok\n", "err": b"prompt eval count: 11 token(s)\neval count: 2 token(s)\n", "runs": []}

    def executable(name: str) -> str:
        """核对 name（可执行文件名 str），返回固定测试路径 str，名称异常抛 AssertionError。"""
        assert name == "ollama"
        return "/test/bin/ollama"

    def run(argv: list[str], env: dict, data: bytes, deadline: float) -> tuple[bytes, bytes]:
        """记录 argv、env、data 和 deadline（参数、环境、输入、截止秒），返回合成输出字节对，断言失败抛 AssertionError。"""
        assert time.monotonic() < deadline
        if argv[1] == "show":
            return b"  Capabilities\n    completion    \n", b""
        state["runs"].append((argv, env, data))
        return state["out"], state["err"]

    monkeypatch.setattr(llm.shutil, "which", executable)
    monkeypatch.setattr(llm, "_process", run)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11544")
    return state


def test_modes_and_cli_boundary(cli: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """用 cli（进程记录）及 monkeypatch（环境补丁）验证模式、参数边界与用量，返回 None，失败抛 AssertionError。"""
    assert llm.mode() == "cli"
    monkeypatch.setenv("ATLAS_LLM_APPKEY", "synthetic-secret")
    body = question("请原样解释 --experimental $(echo demo) 字符串")
    body["model"] = "--experimental"
    result = llm.complete(body)
    argv, env, data = cli["runs"][0]
    assert argv == ["/test/bin/ollama", "run", "qwen2.5:3b", "--nowordwrap", "--hidethinking", "--verbose"]
    assert env["OLLAMA_HOST"] == "http://127.0.0.1:11544"
    assert "synthetic-secret" not in str(env) and "synthetic-secret" not in data.decode()
    assert body["messages"][0]["content"] in data.decode()
    assert result["source"] == "cli" and result["model"] == "qwen2.5:3b"
    assert result["usage"] == {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13}
    assert result["choices"][0]["message"]["content"] == "ok"
    assert "cost" not in result and json.loads(json.dumps(result)) == result
    cli["err"] = b""
    assert "usage" not in llm.complete(body)
    reject("invalid_response", dict(body, max_tokens=40))
    monkeypatch.setenv("ATLAS_LLM_MODEL", "--experimental")
    reject("configuration", body)
    monkeypatch.setenv("ATLAS_LLM_MODE", "offline")
    reject("offline", body)
    monkeypatch.setenv("ATLAS_LLM_MODE", "unknown")
    reject("configuration", body)
    assert len(cli["runs"]) == 3


@pytest.mark.parametrize("changes", [
    {"stream": True}, {"max_tokens": True}, {"max_tokens": 3, "max_completion_tokens": 4},
    {"temperature": float("nan")}, {"top_p": -1}, {"messages": []}, {"command": "echo"},
    {"messages": [{"role": "user", "content": "字" * 50000}]}, {"response_format": {"type": "other"}},
    {"response_format": {"type": "json_schema", "json_schema": {"name": "out", "schema": {
        "type": "object", "$ref": "https://example.invalid/nothing"}}}},
])
def test_reject_input(cli: dict, changes: dict) -> None:
    """用 changes（非法字段字典）及 cli（进程记录）验证入站拒绝，返回 None，失败抛 AssertionError。"""
    reject("invalid_request", question() | changes)
    assert not cli["runs"]


def test_cli_schema_and_budget(cli: dict) -> None:
    """用 cli（进程记录）验证嵌套结构、重复键及真实计数上限，返回 None，失败抛 AssertionError。"""
    schema = {"type": "object", "properties": {"labels": {"type": "array", "minItems": 1,
              "items": {"type": "string", "enum": ["甲", "乙"]}}, "qty": {"type": "integer", "minimum": 1}},
              "required": ["labels", "qty"], "additionalProperties": False}
    body = question() | {"response_format": {"type": "json_schema", "json_schema": {
        "name": "record", "strict": True, "schema": schema}}}
    cli["out"] = '{"labels":["甲"],"qty":2}'.encode()
    result = llm.complete(body)
    assert json.loads(result["choices"][0]["message"]["content"]) == {"labels": ["甲"], "qty": 2}
    assert cli["runs"][0][0][-2:] == ["--format", "json"]
    reject("truncated", dict(body, max_completion_tokens=1))
    for invalid in ('{"labels":[],"qty":1}', '{"labels":["丙"],"qty":1}', '{"labels":["甲"],"qty":true}',
                    '{"labels":["甲"],"qty":1,"qty":2}', '[]', '{"x":NaN}', '{"x":1e999}', '{"qty":', '文字{}'):
        cli["out"] = invalid.encode()
        reject("invalid_response", body)
    cli["out"] = b"not-json"
    reject("invalid_response", question() | {"response_format": {"type": "json_object"}})


def test_tool_history_and_selection(cli: dict) -> None:
    """以 cli（进程记录）验证逆序观察、候选约束和串行限制，返回 None，失败抛 AssertionError。"""
    body = question() | {"tools": [lookup(), lookup("scan")]}
    body["messages"] += [
        {"role": "assistant", "content": None, "tool_calls": [action(), action("act2", "scan")]},
        {"role": "tool", "tool_call_id": "act2", "content": "已扫描"},
        {"role": "tool", "tool_call_id": "act1", "content": "已查询"},
    ]
    cli["out"] = b'{"tool_calls":[{"name":"lookup","arguments":{"sku":"KT-27"}}]}'
    msg = llm.complete(body)["choices"][0]["message"]
    assert msg["content"] is None and msg["tool_calls"][0]["id"] not in ("act1", "act2")
    assert msg["tool_calls"][0]["function"] == action()["function"]
    assert "已查询" in cli["runs"][0][2].decode()
    reject("invalid_tool", dict(body, tool_choice={"type": "function", "function": {"name": "scan"}}))
    reject("invalid_tool", dict(body, tools=[lookup(), lookup()]))
    reject("invalid_request", dict(body, tools=[lookup("bad name")]))
    reject("invalid_tool", dict(body, messages=body["messages"][:-1]))
    reject("invalid_tool", dict(body, messages=body["messages"] + [body["messages"][-1]]))
    cli["out"] = b'{"content":"done"}'
    reject("invalid_tool", dict(body, tool_choice="required"))
    for calls in ([action(name="other")], [action(arguments="[]")], [action(arguments='{"sku":false}')],
                  [action(arguments='{"sku":"bad"}')], [action(arguments='{"sku":"KT-27","extra":1}')],
                  [action(), action("act3")]):
        cli["out"] = json.dumps({"tool_calls": calls}).encode()
        reject("invalid_tool", dict(body, parallel_tool_calls=False))


def test_deadlines(cli: dict) -> None:
    """用 cli（进程记录）验证等待并发槽也消耗预算，返回 None，失败抛 AssertionError。"""
    for timeout in (0, -1, 301, True, float("nan"), float("inf")):
        reject("invalid_request", question(), timeout)
    with llm._SLOT:
        reject("timeout", question(), 0.02)
    assert not cli["runs"]
    assert llm.complete(question())["choices"][0]["finish_reason"] == "stop"


def test_bounded_pipes() -> None:
    """无参数，用合成子进程检查超时终止、双管道上限与非零退出，返回 None，失败抛 AssertionError。"""
    for script, seconds, expected in (
        ("import time; time.sleep(8)", 0.08, "timeout"),
        ("import sys; sys.stderr.buffer.write(b'x' * 600000)", 3, "truncated"),
        ("import sys; sys.stdout.buffer.write(b'y' * 600000)", 3, "truncated"),
        ("raise SystemExit(1)", 3, "unavailable"),
    ):
        start = time.monotonic()
        with pytest.raises(llm.ModelError, match=expected):
            llm._process([sys.executable, "-I", "-B", "-c", script], {}, b"", start + seconds)
        assert time.monotonic() - start < seconds + 1


@pytest.fixture
def http_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    """利用 monkeypatch（pytest 环境补丁）提供临时回环端点，产出请求记录字典，绑定失败抛 OSError。"""
    state = {"status": 200, "response": response(), "requests": [], "delay": 0}

    class Handler(BaseHTTPRequestHandler):
        """只在回环地址接收合成对话，测试认证、错误与响应大小限制。"""

        def log_message(self, format: str, *args: object) -> None:
            """忽略 format（日志模板 str）和 args（位置参数），返回 None，避免输出请求详情，无业务异常。"""

        def do_POST(self) -> None:
            """处理一次测试 POST，无参数，返回 None，非法测试请求抛 ValueError 或 OSError。"""
            payload = json.loads(self.rfile.read(int(self.headers["content-length"])))
            state["requests"].append((self.path, self.headers.get("Authorization"), payload))
            raw = state.get("raw", json.dumps(state["response"]).encode())
            time.sleep(state["delay"])
            try:
                self.send_response(state["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if state["status"] == 307:
                    self.send_header("Location", "/forbidden")
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                # 延迟或超限时，客户端预期会在测试端写完之前关闭连接。
                return

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setenv("ATLAS_LLM_BASE_URL", f"http://localhost:{server.server_port}/api/v1/")
        monkeypatch.setenv("ATLAS_LLM_MODE", "appkey")
        monkeypatch.setenv("ATLAS_LLM_APPKEY", "synthetic-local-token")
        monkeypatch.setenv("ATLAS_LLM_MODEL", "configured-model")
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield state
        finally:
            server.shutdown()
            worker.join(timeout=1)


def test_appkey_mapping(http_api: dict) -> None:
    """使用 http_api（回环服务状态）核对路径、请求映射与用量真实性，返回 None，失败抛 AssertionError。"""
    body = question() | {"response_format": {"type": "json_object"}, "temperature": 0.3, "top_p": 0.8,
                         "max_tokens": 16, "tools": [lookup()], "tool_choice": "none", "stream": False}
    http_api["response"] = response('{"qty": 7}')
    result = llm.complete(body)
    path, auth, uploaded = http_api["requests"][0]
    assert (path, auth) == ("/api/v1/chat/completions", "Bearer synthetic-local-token")
    assert uploaded == dict(body, model="configured-model")
    assert result["source"] == "appkey" and result["model"] == "example-v2"
    assert "usage" not in result and "reasoning_content" not in json.dumps(result)
    assert "synthetic-local-token" not in json.dumps(result)
    assert json.loads(result["choices"][0]["message"]["content"]) == {"qty": 7}
    http_api["response"]["usage"] = {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
    assert llm.complete(body)["usage"]["total_tokens"] == 8
    http_api["response"]["usage"]["total_tokens"] = 9
    reject("invalid_response", body)
    http_api["response"]["usage"] = {"prompt_tokens": 5, "completion_tokens": True}
    reject("invalid_response", body)


def test_appkey_tools(http_api: dict) -> None:
    """使用 http_api（回环服务状态）验证工具名、调用标识及截断，返回 None，失败抛 AssertionError。"""
    body = question() | {"tools": [lookup()], "tool_choice": "required"}
    http_api["response"] = response(None, [action()], "tool_calls")
    msg = llm.complete(body)["choices"][0]["message"]
    assert msg == {"role": "assistant", "content": None, "tool_calls": [action()]}
    reject("invalid_tool", dict(body, tool_choice="none"))
    for invalid in ([action(), action()], [action(name="unknown")], [action(identifier="")],
                    [action(arguments='{"sku":"KT-27","sku":"KT-28"}')]):
        http_api["response"] = response(None, invalid, "tool_calls")
        reject("invalid_tool", body)
    http_api["response"] = response(None, [action()], "length")
    reject("truncated", body)
    http_api["response"] = response("半个答复", reason="length")
    reject("truncated", question())


def test_appkey_transport_failures(http_api: dict, caplog: pytest.LogCaptureFixture) -> None:
    """使用 http_api（回环服务）和 caplog（日志捕获）检查流量、超时及脱敏，返回 None，失败抛 AssertionError。"""
    http_api["response"] = response("代理回显 Bearer synthetic-local-token")
    reject("invalid_response", question())
    http_api.update(raw=b"synthetic-local-token", status=307)
    reject("unavailable", question())
    assert len(http_api["requests"]) == 2
    http_api.update(status=401)
    reject("unavailable", question())
    http_api.update(status=200)
    reject("invalid_response", question())
    http_api.update(raw=b"x" * (llm._RESPONSE_LIMIT + 1))
    reject("truncated", question())
    http_api.update(raw=b"{}", delay=0.25)
    reject("timeout", question(), 0.1)
    assert "synthetic-local-token" not in caplog.text


@pytest.mark.parametrize("url", [
    "http://api.example.invalid/v1", "http://localhost.example.invalid/v1", "http://127.0.0.1@other.invalid/v1",
    "https://user:pass@example.invalid/v1", "https://example.invalid/v1?x=1", "https://example.invalid/v1#frag",
    "https://example.invalid", "https://example.invalid/../v1", "https://example.invalid:77777/v1",
    "http://[::1]/v1/redirect", "http://127.0.0.1:0/v1",
])
def test_invalid_endpoint(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """用 monkeypatch（环境补丁）校验 url（非法地址 str），只解析配置，返回 None，失败抛 AssertionError。"""
    monkeypatch.setenv("ATLAS_LLM_BASE_URL", url)
    monkeypatch.setenv("ATLAS_LLM_APPKEY", "synthetic-local-token")
    with pytest.raises(llm.ModelError, match="configuration"):
        llm._endpoint()


def test_https_and_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """用 monkeypatch（环境补丁）验证 HTTPS 解析和缺失密钥拒绝，返回 None，失败抛 AssertionError。"""
    monkeypatch.setenv("ATLAS_LLM_MODE", "appkey")
    monkeypatch.setenv("ATLAS_LLM_BASE_URL", "https://models.example.invalid/api/v1")
    reject("configuration", question())
    monkeypatch.setenv("ATLAS_LLM_APPKEY", "synthetic-local-token")
    assert llm._endpoint()[0] == "https://models.example.invalid/api/v1/chat/completions"


@pytest.fixture
def local_model() -> None:
    """无参数，限制真实测试只能命中指定的本机回环端点，返回 None，未启用跳过、地址不符抛 AssertionError。"""
    if os.getenv("ATLAS_LLM_LIVE") != "1":
        pytest.skip("仅在显式指定本机隔离 Ollama 后执行")
    assert os.getenv("OLLAMA_HOST") in {"http://127.0.0.1:11544", "http://127.0.0.1:11434"}


def live(body: dict) -> dict:
    """用 body（合成对话字典）执行一次本机推理，校验可序列化性并返回候选 dict，失败抛 AssertionError 或 ModelError。"""
    result = llm.complete(body, 240)
    assert result["source"] == "cli" and result["model"] == "qwen2.5:3b"
    assert json.loads(json.dumps(result, ensure_ascii=False, allow_nan=False)) == result
    assert result["usage"]["completion_tokens"] > 0
    return result["choices"][0]


@pytest.mark.usefixtures("local_model")
def test_live_text() -> None:
    """无参数，核对本机模型的文本复述，返回 None，失败抛 AssertionError 或 ModelError。"""
    plain = live(question("请原样抄写引号内的两个汉字，不得换成近义词。只输出这两个字：“远行”。") | {"max_tokens": 32})
    assert plain["finish_reason"] == "stop"
    assert "远行" in plain["message"]["content"]


@pytest.mark.usefixtures("local_model")
def test_live_json_schema() -> None:
    """无参数，验证本机模型生成的结构化回复含正确数值，返回 None，失败抛 AssertionError 或 ModelError。"""
    schema = {"type": "object", "properties": {"qty": {"type": "integer"}},
              "required": ["qty"], "additionalProperties": False}
    data = live(question("返回 JSON 对象，唯一字段 qty 的值为数字 7。") | {
        "max_tokens": 64, "response_format": {"type": "json_schema", "json_schema": {"name": "qty", "schema": schema}}
    })
    assert json.loads(data["message"]["content"]) == {"qty": 7}


@pytest.mark.usefixtures("local_model")
def test_live_tool_round_trip() -> None:
    """无参数，核对本机模型的工具候选和观察后答案，返回 None，失败抛 AssertionError 或 ModelError。"""
    body = question("通过 lookup 查询商品 KT-27 的颜色。请用查询结果回答问题。") | {
        "tools": [lookup()], "max_tokens": 128, "parallel_tool_calls": False}
    decision = live(dict(body, tool_choice="required"))
    msg = decision["message"]
    call = msg["tool_calls"][0]
    assert call["function"]["name"] == "lookup" and json.loads(call["function"]["arguments"]) == {"sku": "KT-27"}
    # 观察值来自测试夹具。模型只提出候选，没有真实查询权限。
    body["messages"] += [msg, {"role": "tool", "tool_call_id": call["id"], "content": "商品 KT-27 的颜色是天蓝色。"}]
    answer = live(body)
    assert answer["finish_reason"] == "stop"
    assert "天蓝色" in answer["message"]["content"]
