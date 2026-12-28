"""共享文本模型的部署、路由、取消和实机验证，所有对话均为合成数据。"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
import sys
import threading
import time

import pytest

from app import llm, model_check


def request(model: str = "atlas-lite") -> dict:
    """以 model（str 逻辑名）构建合成请求，返回 dict，无业务异常。"""
    return {"model": model, "messages": [{"role": "user", "content": "返回一个 JSON 对象，字段仅含整数 count。"}],
            "response_format": {"type": "json_object"}, "max_tokens": 64}


@pytest.fixture(autouse=True)
def deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    """用 monkeypatch（pytest 环境补丁）设置独立的合成生产配置，返回 None，无业务异常。"""
    monkeypatch.setenv("ATLAS_ENV", "production")
    monkeypatch.setenv("ATLAS_LLM_MODE", "appkey")
    monkeypatch.setenv("ATLAS_LLM_MODEL", "deployed-v1")
    monkeypatch.setenv("ATLAS_LLM_APPKEY", "synthetic-runtime-token")
    monkeypatch.delenv("ATLAS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("ATLAS_LLM_MODELS_JSON", raising=False)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    """用 monkeypatch（pytest 环境补丁）绑定回环兼容服务，产出状态字典，端口或传输失败抛 OSError。"""
    state = {"calls": [], "received": threading.Event(), "usage": {"prompt_tokens": 7, "completion_tokens": 5}}

    class Compatible(BaseHTTPRequestHandler):
        """受控回环服务，仅验证 HTTP 协议和可控故障，不承担真实模型生成。"""

        def log_message(self, format: str, *args: object) -> None:
            """屏蔽 format（str 日志模板）及 args（参数元组），返回 None，无业务异常。"""

        def do_POST(self) -> None:
            """处理一条合成 POST，无参数，返回 None，测试数据格式或网络故障抛 ValueError、OSError。"""
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            authorized = self.headers.get("Authorization") == "Bearer synthetic-runtime-token"
            state["calls"].append((self.path, authorized, body))
            state["received"].set()
            if state.get("observe_close"):
                self.connection.settimeout(3)
                try:
                    if self.connection.recv(1) == b"":
                        state["observe_close"].set()
                except ConnectionResetError:
                    state["observe_close"].set()
                except TimeoutError:
                    pass
                return
            content = state.get("content", '{"count":2}')
            reply = {"id": "chatcmpl-synthetic-42", "model": body["model"], "usage": state["usage"],
                     "choices": [{"index": 0, "finish_reason": "stop",
                                  "message": {"role": "assistant", "content": content}}]}
            reply.update(state.get("override", {}))
            for field in state.get("omit", []):
                del reply[field]
            raw = json.dumps(reply).encode()
            try:
                self.send_response(200 if authorized else 401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                # 客户端主动取消时不应为发送余下内容而再次发起请求。
                return

    with HTTPServer(("127.0.0.1", 0), Compatible) as server:
        monkeypatch.setenv("ATLAS_LLM_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield state
        finally:
            server.shutdown()
            worker.join(timeout=2)


def test_explicit_routes(api: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """用 api（回环状态字典）和 monkeypatch（环境补丁）检查两路 HTTP 请求，返回 None，失败抛 AssertionError。"""
    monkeypatch.setenv("ATLAS_LLM_MODELS_JSON", '{"atlas-lite":"deployed-v1","atlas-pro":"deployed-v2"}')
    for alias, target in (("atlas-lite", "deployed-v1"), ("atlas-pro", "deployed-v2")):
        result = llm.complete(request(alias))
        path, authorized, sent = api["calls"][-1]
        assert authorized and path == "/v1/chat/completions"
        assert sent == dict(request(alias), model=target, stream=False)
        assert result["source"] == "appkey" and result["model"] == target
        assert result["id"] == "chatcmpl-synthetic-42" and result["id_origin"] == "provider"
        assert result["usage"] == {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12}
        assert "cost" not in result and "cost_cents" not in result
    assert len(api["calls"]) == 2


@pytest.mark.parametrize("change,code", [
    ({"ATLAS_LLM_MODEL": None}, "configuration"),
    ({"ATLAS_LLM_MODEL": ""}, "configuration"),
    ({"ATLAS_LLM_APPKEY": None}, "configuration"),
    ({"ATLAS_LLM_BASE_URL": None}, "configuration"),
    ({"ATLAS_LLM_MODELS_JSON": '{"atlas-lite":"a","atlas-lite":"b"}'}, "configuration"),
    ({"ATLAS_LLM_MODELS_JSON": '{"atlas-lite":"--experimental"}'}, "configuration"),
    ({"ATLAS_LLM_MODELS_JSON": '{"atlas-pro":"deployed-v2"}'}, "model_not_allowed"),
    ({"ATLAS_LLM_MODE": "offline"}, "offline"),
    ({"ATLAS_LLM_MODE": ""}, "configuration"),
])
def test_configuration_fail_closed(api: dict, monkeypatch: pytest.MonkeyPatch, change: dict, code: str) -> None:
    """通过 api（记录字典）、monkeypatch（补丁）、change（配置字典）、code（错误码 str）验证零请求，返回 None，失败抛 AssertionError。"""
    for key, value in change.items():
        if value is None:
            monkeypatch.delenv(key)
        else:
            monkeypatch.setenv(key, value)
    with pytest.raises(llm.ModelError, match=code):
        llm.complete(request())
    assert api["calls"] == []


def test_no_silent_substitution(api: dict) -> None:
    """以 api（回环记录字典）验证未知目标和回包漂移均拒绝，返回 None，失败抛 AssertionError。"""
    with pytest.raises(llm.ModelError, match="model_not_allowed"):
        llm.complete(request("unapproved"))
    assert not api["calls"]
    api["override"] = {"model": "replaced"}
    with pytest.raises(llm.ModelError, match="model_mismatch"):
        llm.complete(request())
    api["omit"] = ["model"]
    with pytest.raises(llm.ModelError, match="model_mismatch"):
        llm.complete(request())
    assert len(api["calls"]) == 2


def test_check_rejects_static_reply(api: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """用 api（固定回包字典）与 monkeypatch（参数补丁）核对动态自检，返回 None，错误通过时抛 AssertionError。"""
    monkeypatch.setattr(sys, "argv", ["model_check", "--allow-remote"])
    with pytest.raises(SystemExit, match="校验"):
        model_check.main()
    assert len(api["calls"]) == 1


@pytest.mark.parametrize("source", ["appkey", "cli"])
@pytest.mark.skipif(os.getenv("ATLAS_RUNTIME_LIVE") != "1", reason="未显式启用本机隔离 Ollama 专项检查")
def test_live_runtime_check(source: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """用 source（通道 str）、monkeypatch（环境补丁）和 capsys（输出捕获）检验本机随机题，返回 None，失败抛 AssertionError 或 SystemExit。"""
    host = os.getenv("OLLAMA_HOST")
    assert host in {"http://127.0.0.1:11544", "http://127.0.0.1:11434"}
    monkeypatch.setenv("ATLAS_LLM_MODE", source)
    monkeypatch.setenv("ATLAS_LLM_MODEL", "qwen2.5:3b")
    monkeypatch.setenv("ATLAS_LLM_MODELS_JSON", '{"local-review":"qwen2.5:3b"}')
    monkeypatch.setenv("ATLAS_LLM_BASE_URL", host + "/v1")
    arguments = ["model_check", "--model", "local-review", "--timeout", "240"]
    if source == "appkey":
        arguments.append("--allow-loopback")
    monkeypatch.setattr(sys, "argv", arguments)
    model_check.main()
    report = json.loads(capsys.readouterr().out)
    assert report["verified"] is True and report["source"] == source and report["model"] == "qwen2.5:3b"
    assert report["id_origin"] == ("provider" if source == "appkey" else "adapter")
    assert report["usage"]["completion_tokens"] > 0 and report["usage"]["prompt_tokens"] > 0
    assert report["elapsed_ms"] > 0
    print(json.dumps(report, ensure_ascii=False))


def test_cancel_http_and_reuse_slot(api: dict) -> None:
    """用 api（回环服务字典）观察取消后的真实断连和后续单次调用，返回 None，失败抛 AssertionError 或超时异常。"""
    cancel = threading.Event()
    closed = api["observe_close"] = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(llm.complete, request(), 5, cancel=cancel)
        assert api["received"].wait(3)
        cancel.set()
        with pytest.raises(llm.ModelError, match="cancelled"):
            pending.result(timeout=1)
        assert closed.wait(2)
    del api["observe_close"]
    assert llm.complete(request())["source"] == "appkey"
    assert len(api["calls"]) == 2


@pytest.mark.parametrize("change", ["cancel", "offline", "rotation"])
def test_queued_request(api: dict, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    """依 api（请求字典）、monkeypatch（补丁）、change（变化类型 str）核对排队撤销和配置轮换，返回 None，失败抛 AssertionError。"""
    cancel, reached = threading.Event(), threading.Event()
    acquire = llm._SLOT.acquire

    def observed(timeout: float) -> bool:
        """以 timeout（float 等待秒数）尝试占用并发名额，返回 bool，非法时限抛 ValueError。"""
        reached.set()
        return acquire(timeout=timeout)

    monkeypatch.setattr(llm._SLOT, "acquire", observed)
    with ThreadPoolExecutor(max_workers=1) as worker:
        with llm._SLOT:
            pending = worker.submit(llm.complete, request(), 5, cancel=cancel)
            assert reached.wait(2)
            if change == "cancel":
                cancel.set()
                with pytest.raises(llm.ModelError, match="cancelled"):
                    pending.result(timeout=1)
            elif change == "offline":
                monkeypatch.setenv("ATLAS_LLM_MODE", "offline")
            else:
                monkeypatch.setenv("ATLAS_LLM_APPKEY", "rotated-synthetic-token")
        if change != "cancel":
            with pytest.raises(llm.ModelError, match="configuration"):
                pending.result(timeout=2)
    assert not api["calls"]


def test_cli_cancel_reaps_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """用 monkeypatch（进程边界补丁）检查 CLI 路由、真实子进程终止和回收，返回 None，失败抛 AssertionError 或超时异常。"""
    cancel, running = threading.Event(), threading.Event()
    children = []
    popen = llm.subprocess.Popen

    def which(name: str) -> str:
        """验证 name（程序名 str），返回测试程序路径 str，名称不符抛 AssertionError。"""
        assert name == "ollama"
        return "/isolated/ollama"

    def launch(argv: list[str], **kwargs: object) -> object:
        """校验 argv（参数列表）和 kwargs（启动参数字典）并运行合成进程，返回 Popen 对象，失败抛 AssertionError 或 OSError。"""
        assert argv[0] == "/isolated/ollama" and argv[2] == "model:tiny"
        assert kwargs["shell"] is False and "ATLAS_LLM_APPKEY" not in kwargs["env"]
        program = "print('  completion')" if argv[1] == "show" else "import time;time.sleep(10)"
        child = popen([sys.executable, "-I", "-B", "-c", program], **kwargs)
        children.append(child)
        if argv[1] == "run":
            running.set()
        return child

    monkeypatch.setenv("ATLAS_LLM_MODE", "cli")
    monkeypatch.setenv("ATLAS_LLM_MODELS_JSON", '{"atlas-lite":"model:tiny"}')
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11544")
    monkeypatch.setattr(llm.shutil, "which", which)
    monkeypatch.setattr(llm.subprocess, "Popen", launch)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(llm.complete, request(), 5, cancel=cancel)
        assert running.wait(3)
        cancel.set()
        with pytest.raises(llm.ModelError, match="cancelled"):
            pending.result(timeout=2)
    assert len(children) == 2 and children[0].returncode == 0 and children[1].returncode < 0


def test_attestation_and_usage(api: dict) -> None:
    """用 api（回环记录字典）验证凭证来源、费用和零计数处理，返回 None，失败抛 AssertionError。"""
    api["omit"] = ["id"]
    api["override"] = {"cost_cents": 100, "reasoning": "测试私有字段", "source": "cli",
                       "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
    result = llm.complete(request())
    assert result["id_origin"] == "adapter" and result["source"] == "appkey"
    assert not {"usage", "cost_cents", "reasoning"}.intersection(result)
    api["override"] = {"usage": {"prompt_tokens": 7, "completion_tokens": 80}}
    with pytest.raises(llm.ModelError, match="truncated"):
        llm.complete(request())


def test_check_permissions(api: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """用 api（回环记录字典）和 monkeypatch（环境补丁）检查自检授权，返回 None，越界访问抛 AssertionError。"""
    monkeypatch.setattr(sys, "argv", ["model_check"])
    with pytest.raises(SystemExit, match="收费"):
        model_check.main()
    monkeypatch.setenv("ATLAS_LLM_MODE", "offline")
    with pytest.raises(SystemExit, match="关闭"):
        model_check.main()
    assert api["calls"] == []
    monkeypatch.setenv("ATLAS_LLM_MODE", "appkey")
    monkeypatch.setattr(sys, "argv", ["model_check", "--allow-loopback"])
    monkeypatch.setenv("ATLAS_LLM_BASE_URL", "https://example.invalid/v1")

    def refused(*args: object, **kwargs: object) -> None:
        """捕获 args（参数元组）及 kwargs（关键字字典），不返回，任何非本机尝试均抛 AssertionError。"""
        raise AssertionError("不得访问回环外模型")

    monkeypatch.setattr(model_check, "complete", refused)
    with pytest.raises(SystemExit, match="回环"):
        model_check.main()


@pytest.mark.parametrize("bad", ['{"count":true}', '{"count":"2"}', '{"count":1,"count":2}', '[]', '{"count":2,"x":3}'])
def test_schema_is_enforced(api: dict, bad: str) -> None:
    """用 api（回环记录字典）和 bad（错误正文 str）验证结构化响应拒绝，返回 None，失败抛 AssertionError。"""
    schema = {"type": "object", "properties": {"count": {"type": "integer"}},
              "required": ["count"], "additionalProperties": False}
    body = request() | {"response_format": {"type": "json_schema", "json_schema": {
        "name": "result", "strict": True, "schema": schema}}}
    api["content"] = bad
    with pytest.raises(llm.ModelError, match="invalid_response"):
        llm.complete(body)


@pytest.mark.parametrize("url", [
    "https://models.example.invalid/synthetic-runtime-token/v1",
    "http://[::1]unexpected/v1",
    "https://[::1]unexpected/v1",
])
def test_endpoint_does_not_expose_token(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """通过 monkeypatch（补丁）设置 url（待核验地址 str），检查拒绝地址含密钥及异常主机，返回 None，失败抛 AssertionError。"""
    monkeypatch.setenv("ATLAS_LLM_BASE_URL", url)
    with pytest.raises(llm.ModelError, match="configuration"):
        llm._endpoint()


def test_local_tool_type_cannot_change() -> None:
    """无参数，检查本地模型不得把其他类型建议转换为函数调用，返回 None，失败抛 AssertionError。"""
    rules = {"lookup": llm.SchemaValidator(llm._schema({"type": "object", "properties": {}}))}
    item = {"type": "unknown", "function": {"name": "lookup", "arguments": {}}}
    with pytest.raises(llm.ModelError, match="invalid_tool"):
        llm._calls([item], rules, set(), local=True)


def test_misplaced_token_never_dispatched(api: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """用 api（回环记录字典）及 monkeypatch（补丁）验证误填认证值时拒绝出站，返回 None，失败抛 AssertionError。"""
    monkeypatch.setenv("ATLAS_LLM_MODEL", "synthetic-runtime-token")
    with pytest.raises(llm.ModelError, match="configuration"):
        llm.complete(request())
    assert not api["calls"]
