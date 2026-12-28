# 文本大模型接入

`app/llm.py` 提供同步的单次文本对话适配器，依赖 Python 3.12、Pydantic v2 及其 pydantic-core、httpx。它不启动服务、不选择业务降级路径、不执行工具、不生成业务卡片。工具授权、店铺隔离、输入脱敏、事实核验和输出审查仍由网关与业务运行时完成。

## 选择部署方式

| 环境变量 | 作用和边界 |
| --- | --- |
| `ATLAS_LLM_MODE` | 默认 `cli`，也支持 `appkey` 和 `offline`。非法值拒绝启动本次调用。 |
| `ATLAS_LLM_MODEL` | 默认物理模型。CLI 缺省为 `qwen2.5:3b`，生产 AppKey 必须显式配置。 |
| `ATLAS_LLM_MODELS_JSON` | 可选的逻辑模型到物理模型映射。设置后只接受声明的别名、默认物理模型本名或省略模型的请求。 |
| `OLLAMA_HOST` | 可选，指向受信任的隔离 Ollama，例如 `http://127.0.0.1:11434`。容器内部署时可填受控内网服务名。 |
| `ATLAS_LLM_BASE_URL` | 仅 AppKey 使用。要求以 `/v1` 或 `/v1/` 结尾，适配器补上 `/chat/completions`。 |
| `ATLAS_LLM_APPKEY` | 仅 AppKey 使用。从部署密钥管理系统注入 Bearer 令牌，不写进代码、文档样例、日志、模型输入或命令行。 |

**CLI**。在 Linux 上给应用进程提供可信的系统 `ollama` 可执行文件、已运行的隔离 Ollama 和预先缓存的本地文本模型。先用 `ollama show qwen2.5:3b` 核对模型存在并具有 completion 能力。程序会先做同一检查，再用 `ollama run`，通过标准输入传入对话，禁用历史记录，不启动 shell、实验代理或网页搜索。模型缺失会直接失败。部署方应在服务端禁止云模型及不必要的网络出口，固定本地模型来源，并按资源配置 `OLLAMA_NUM_PARALLEL=1`。环境中的 `OLLAMA_HOST` 只能由受信任的运维人员设置。

**AppKey**。远端必须使用 HTTPS，校验证书，不走环境代理，不跟随重定向。仅明确的 `127.0.0.1`、`[::1]` 与 `localhost` 可使用 HTTP，其中 localhost 固定到 IPv4 回环。禁止 URL 用户信息、查询串、片段、路径穿越和嵌入密钥。切换前先确认供应商与材料发送均已获批准。模型调用可能计费，错误或超时不会自动重试。

**离线**。`mode()` 只读当前选择，`offline` 下 `complete` 抛 `ModelError("offline")`。业务方可独立选择有清晰来源的离线算法，并通过同一授权和审计链路处理。其他模式的故障不会自动改用离线答案。

## 模型选择与发布核对

通过 `model_for(requested)` 读取逻辑名实际将使用的部署模型。它只解析路由，不会下载模型、发起推理或检查供应商是否在线。应用层还应核验已批准的版本、租户权限、部署环境和实际返回模型。

- 单模型部署不配置映射。生产环境只接受默认物理模型、无模型参数或已有业务别名 `atlas-auto`、`atlas-lite`、`atlas-pro`、`asset-summary`、`clip-highlights`、`local`、`local-extractive`、`local-brief`、`baseline`。这些场景使用同一个部署，不能据此宣称不同模型分流。未启用映射的开发环境保留旧版行为，额外逻辑名仍使用默认部署。
- 如需分流，示例配置为 `ATLAS_LLM_MODELS_JSON='{"atlas-lite":"approved-small","atlas-pro":"approved-large"}'`。请用已部署名称替换示例，逐一列出本仓需要的逻辑名。映射至多 64 条，拒绝重复键、空配置、命令式名称和覆盖默认物理模型本名。只有部署配置能决定物理模型，禁止从请求指定 CLI 程序。映射不取代网关的候选评测与上线审批。
- `ATLAS_ENV=production` 或显式映射时，AppKey 返回的 `model` 必须与发送模型完全一致。供应商若用别名请求、返回另一版本名，请配置双方一致的物理名称并重新验证。CLI 只允许已缓存文本模型。显式空端点、无效端口、云模型标记和远程模型能力将被拒绝。

## 同步调用

以下命令只向已准备好的本机 Ollama 发送合成问题。请在仓库根目录、应用虚拟环境中执行。

```bash
export ATLAS_LLM_MODE=cli
export ATLAS_LLM_MODEL=qwen2.5:3b
export OLLAMA_HOST=http://127.0.0.1:11434
python - <<'PY'
import json
from app.llm import complete, mode, ModelError

try:
    result = complete({
        "messages": [{"role": "user", "content": "只返回 JSON 对象，字段 qty 的值为数字 7。"}],
        "response_format": {"type": "json_object"},
        "max_tokens": 64,
    }, timeout=90)
    obj = json.loads(result["choices"][0]["message"]["content"])
    assert obj == {"qty": 7}
    print(result["source"], result["model"], result.get("usage"))
except ModelError as error:
    print(mode(), error.code)
    raise
PY
```

每次返回一个可 JSON 序列化的字典。`source` 为 `cli` 或 `appkey`，`created` 为适配器生成回执的时间。可用的供应商编号写入 `id` 并标记 `id_origin=provider`，缺失或格式无效时标记 `adapter` 并生成本地编号。后者不能作为支付凭证。`model_origin` 为 CLI 实际启动名 `cli`、上游回包 `provider` 或开发单模型兼容路径的配置值 `configured`。`choices[0].message.role` 为 `assistant`。正常完成时 `finish_reason` 为 `stop`，结构化的 `content` 仍为 JSON 字符串。工具建议时结束原因为 `tool_calls`，此时应读取 `message.tool_calls`。

只有 CLI 的 `--verbose` 执行统计或兼容服务明确返回的输入及输出计数可计入 `usage`。总数由两项相加，服务端同时给出的总数须一致。没有用量或全零占位时省略该键，费用待核对。模块不计算费用，不推算历史使用量，不提供供应商私有推理字段。

## 支持的请求与校验

- 接收 1 至 128 条文本 `messages`，角色可为 `system`、`developer`、`user`、`assistant`、`tool`。仅支持 `n=1`、`stream=false`。不接受二进制媒体、流式输入、任意 URL 或自定义请求头字段。
- 可选 `temperature` 为 0 至 2，`top_p` 大于 0 且至多 1。`max_tokens` 与 `max_completion_tokens` 二选一，范围 1 至 32768。AppKey 转交这些参数。当前 Ollama CLI 无对应采样和生成上限开关，采样使用已部署模型的默认设置。CLI 在提示中传达输出预算，完成后按实际生成数拒绝超限结果。显式指定了预算但 CLI 缺失生成计数时拒绝交付。这不是推理开始前的硬性 token 限流。
- `response_format.type` 支持 `text`、`json_object` 与 `json_schema`。后者要求 `json_schema.name` 和对象根 `json_schema.schema`，可带 `strict`、`description`。CLI 使用 `--format json` 约束外层，再本地验证。两种通道都拒绝重复键、非有限数字、截断、数组根或代码围栏。JSON 合法不代表业务事实正确。
- Schema 子集要求每层声明类型，支持 object、array、string、integer、number、boolean、null。可用 properties、required、布尔 additionalProperties、items、minItems、maxItems、minLength、maxLength、pattern、minimum、maximum、标量 enum 或 const，允许 title、description、default 注释。最大嵌套深度为 12，未支持的断言和远程引用直接拒绝。正则采用 pydantic-core 的非回溯引擎。

## 工具回合

`tools` 最多 32 项，只接受 `type=function`，名称为 1 至 64 个英文字母、数字、下划线或连字符且不可重复。`tool_choice` 支持 `auto`、`none`、`required` 或指定已声明的函数。`parallel_tool_calls=false` 时只可建议一个工具，否则最多 12 个。仅返回通过名称及对象参数约束的候选。建议业务声明显式设置 `additionalProperties=false`。

1. 调用方只提交本次有权限的声明。CLI 对话和声明作为带角色的 JSON 文本输入，模型仅生成名称与参数，适配器分配新 ID。AppKey 使用上游标准工具 ID。
2. 调用方核验 `function.arguments` 的 JSON 对象、资源归属、参数、风险与预算。任何字符串输出都不能用作执行命令。业务方独立决定是否执行。工具调用失败也应形成脱敏观察。
3. 继续对话时保留上一条 assistant 消息，追加 `{"role":"tool","tool_call_id":"对应 ID","content":"脱敏观察"}`。同轮可逆序返回，不可漏回、重复或跨轮借用。历史中的工具也须在声明中。可用 `tool_choice="none"` 结束候选选择并保留历史校验。

## 时限和失败处理

`complete(body, timeout=None, *, cancel=None)` 可传入每次调用独立的 `threading.Event`，由调用方设置事件通知取消。事件无需清除，也不应与另一请求复用。排队、CLI 预检、生成和 HTTP 等待会响应取消并丢弃迟到结果。排队期间配置被替换时拒绝改投。调用方仍需在最终业务写入前核对取消状态和资源归属。

单进程最多一个推理请求。同步调用方可通过自己的线程池接入异步应用。超时单位为秒，默认 60，合法区间为大于 0 至 300，包含并发排队、预检和传输时间。多进程或跨仓需另行在服务端限制并发。请求和 CLI 最终提示分别不超过 128 KiB，HTTP 回包、CLI 标准输出和标准错误各自上限 512 KiB。字节上限不能保证模型上下文足够，部署时还要按实际上下文窗口控制历史和工具材料。CLI 本地超时会终止和回收子进程，网络超时无法证明上游已停止推理或未计费。

| ModelError.code | 处理建议 |
| --- | --- |
| offline | 在调用点明确选择离线业务路径。 |
| configuration | 检查模式、模型、受信任端点及凭据注入。 |
| model_not_allowed | 请求的逻辑名未获部署授权，请核对模型映射。 |
| model_mismatch | 返回模型缺失或与授权版本不符，拒绝采纳和切换。 |
| cancelled | 已撤销本次等待，不能继续执行工具或自动重放。 |
| invalid_request | 检查消息格式、非法声明字段、超时参数及 Schema 支持范围。 |
| invalid_tool | 检查候选名称、调用 ID 配对、参数与工具策略。禁止执行本次候选。 |
| timeout | 记录超时与预算，按业务规则结束或转人工。 |
| unavailable | 检查本机可执行文件、模型缓存、上游可达性和服务状态。 |
| invalid_response | 拒绝结构、用量或敏感回显异常的回复。 |
| truncated | 丢弃整次输出，禁止拼接或执行不完整参数。 |

## 复核

常规测试只使用合成子进程和本机临时 HTTP 服务，不依赖真实账号、供应商、数据库或 Ollama。指定 `--noconftest` 可隔离各仓业务测试夹具。

```bash
python -m pytest --noconftest -q tests/test_llm.py tests/test_runtime_models.py -k 'not live'
```

真实 CLI 验证需要预先缓存的 `qwen2.5:3b`。下列测试逐次核验文本复述、结构化数值、工具名称和参数、合成观察后的回答、回包序列化和真实计数。仅启用本机 11434 或 11544 端口。独立命令保留环境开关，避免业务测试夹具清空变量。请勿并行运行这组用例。

```bash
ATLAS_LLM_LIVE=1 OLLAMA_HOST=http://127.0.0.1:11434 \
  python -m pytest --noconftest -q tests/test_llm.py -k live --durations=4
```

### 双通道专项验证

同一台本机 Ollama 可用于 CLI 和 OpenAI 兼容接口的真实推理。专项检查使用合成 Bearer 令牌，要求两个通道分别正确回写运行时随机生成的五位整数，核对实际模型名、回执来源、真实词元和耗时。不要并行运行，不会自动安装或下载模型。

```bash
ATLAS_RUNTIME_LIVE=1 OLLAMA_HOST=http://127.0.0.1:11434 \
  python -m pytest --noconftest -q -s tests/test_runtime_models.py -k live_runtime
```

在当前部署下可执行 `python -m app.model_check --timeout 120`。可加 `--model` 选择已批准的逻辑名。AppKey 默认拒绝发送自检请求，本机兼容服务需加 `--allow-loopback`，外部服务仅在明确授权并核对计费后使用 `--allow-remote`。自检只输出通道、模型、回执来源、耗时和已知用量。动态题能发现静态成功响应，不能证明模型权重来源或业务准确率。

真实输出和耗时会随模型、硬件、排队和采样变化。未启用时三项原有 CLI 检查与两项专项检查均明确跳过。真实本机兼容接口只验证本地推理，认证头检查由受控测试服务另行完成。未覆盖外部供应商的真实认证、TLS 联调、计费及可用性。
