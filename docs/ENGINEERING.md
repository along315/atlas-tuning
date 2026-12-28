# P11 模型训练与对齐工程说明

> 文中测试数量是各模块开发时的阶段记录。整仓构建、浏览器场景和补充专项测试见[版本验收记录](VERIFICATION.md)。

工作台从批准对话冻结数据，训练一种只控制表达风格的策略，再用同题对照、匿名评分和可回退发布检查其表现。需求来自验收清单 P11-01 至 P11-05（第 9 页转述）。分类器、拆分阈值、合成标签、租约和评估口径均为独立复现设计。

## 运行与核查

按 [独立运维手册](OPERATIONS.md) 初始化账号和空库。应用业务代码只需要根目录锁定的工作台依赖，模型训练包在另一环境运行。空库可直接由运营导入快照。显式合成初始化会为每店计算一次 SFT、DPO 和检索对照，保留基线生效，不填人工评分。

在已激活 Python 3.12 环境的仓库根目录执行以下命令。测试夹具使用临时 SQLite、合成账号和 HTTP 传输替身，不需要服务令牌或 GPU。

```bash
python -m pip install -r requirements-dev.txt
pytest -q tests/test_domain*.py
```

以下调用沿用当前已登录的同源会话，所有路径均相对 `/api`。身份、角色与店铺仅从鉴权依赖取得。运营能训练与下载，审核员能打分、发布和回退，两者及管理员可查工作台。管理员在合成环境能完成整个流程。访客、客服、任意其他服务账号不能读取数据集或权重。

| 操作 | 请求 | 关键证据 |
| --- | --- | --- |
| 取概览 | GET /overview | 最近 50 个数据集、100 个作业、50 条发布记录与最新精排实验 |
| 建快照 | POST /datasets，传 `{"source":"synthetic","name":"演示组"}` 或选 `p02` | GET /datasets/{id} 查看来源、去重、拒绝原因、组号与分区，答案不返回 |
| 取配方 | GET /datasets/{id}/recipe?stage=sft 或 dpo，GET /datasets/{id}/bundle | `ready` 反映当前数据是否足够，ZIP 内有版本、逐行清单、配置及加载参数 |
| 训练 | POST /runs，传 dataset_id、stage、epochs、request_id；DPO 另带 parent_id | GET /runs/{id} 核对摘要、父版本、逐轮训练及验证损失、产物摘要、日志和安全状态 |
| 恢复 | POST /runs/{id}/retry | 失败或租约超时方可接管，尝试次数递增 |
| 检索实验 | POST /ranking，传 `{}` 或 `{"mode":"tei"}` | GET /ranking/{id} 复查逐题 20 条候选、分数、标注和两组前五 |
| 三版盲评 | GET /blind?run_id={dpo}，POST /blind/{id}/score | `scores` 为三项 `{id,score}` 数组，每项 1–5 整数。GET /blind/{dpo}/report 可复算 |
| 送测 | POST /runs/{id}/evaluate | 验证集案例编号和本地对照，DPO 另有 P03 复核报告编号。重复请求读取原登记 |
| 切换 | POST /deployments，传 run_id 与当前整数 revision | GET /deployment 复查当前模型、双通道、上一版本、修订号和安全结果 |
| 预览与回退 | POST /preview 传 question、fact、channel；POST /deployments/rollback 传 revision | 用同一问题分别传“附两份使用指南。”和“附三份使用指南。”，回复须逐字保留新事实。切回基线后重查版本和拒绝分支 |

### 数据与请求链路

```mermaid
sequenceDiagram
    participant O as 运营
    participant T as 训练工作台
    participant D as 业务数据库
    participant C as 对话数据工坊
    participant E as 智能体评测
    participant R as 评审员
    participant A as 网关或商品顾问
    O->>T: 选择已批准会话
    T->>C: 分别读取 ShareGPT、DPO 与导出清单
    T->>D: 校验、拆分并原子写入快照
    O->>T: 先提交 SFT，再提交绑定父版本的 DPO
    T->>D: 领取租约，计算，按尝试号提交权重
    R->>T: 同题匿名评分
    T->>D: 登记不可覆盖的独立分数
    O->>T: 提交验证集案例
    T->>E: 建案例和三版事实保留诊断
    E->>T: 以本店评测身份回调 compare
    T->>D: 绑定版本与对照结果
    R->>T: 核准发布或回退
    T->>D: 复核安全，追加新修订号
    A->>T: 传本轮已审事实及通道
    T-->>A: 事实原文、表达前缀、实际模型与修订号
```

SQLAlchemy 表在 [alignment_store.py](../app/alignment_store.py) 注册。新库通过共用元数据初始化。已存在的生产库需由部署方对照元数据执行版本迁移，`create_all` 不会补旧表列。若曾用开发中的早期结构初始化过，须特别核对 `tuning_evaluations.diagnostic`。数据库中只有受控 JSON 权重，不加载任意脚本或 pickle 文件。

| 表 | 不变量与排障依据 |
| --- | --- |
| tuning_splits | 每店一份历史分区指纹，修订号比较更新；首批由主键竞争 |
| tuning_snapshots | 通过扫描的冻结样本、来源版本、全部分区摘要、导出编号与摘要 |
| tuning_runs | 店铺和请求键唯一。依赖快照摘要、SFT 父作业、租约截止、尝试号及安全检查 |
| tuning_studies | 按店铺及时间读实验，含快照、每题相关集合、候选、耗时和版本 |
| tuning_ballots | 店铺、DPO 作业、评审人和样本联合唯一；提交更新要求 submitted 仍为空 |
| tuning_evaluations | 每店每候选只有一个案例登记，保存本地输出和 P03 诊断摘要 |
| tuning_deployments | 店铺、递增修订号组成主键。新修订只追加，回退也保留一行 |
| atlas_audit | 记录操作、作业或快照编号及最小化统计，拒绝记录不携带内容原文 |

## P11-01 数据隔离

[导入适配](../app/integrations.py) 按部署参数 `ATLAS_TUNING_PRODUCT_ID` 向本店 P02 读取指定商品的批准导出。默认值为 `TRAVEL-01`，可改为 1 至 80 位英文字母、数字、下划线、冒号或连字符，例如 `NORTH:PACK-02`。两次导出的商品编号必须完全一致，提交 P03 回放案例使用同一编号。按对话 ID 与批准版本精确匹配，P02 的同一版本需有相同的会话和优选答案。两次导出错版、缺清单或数据不是当前批准状态时停止。按最近 500 份清单检查导出类型、摘要、条数和撤回影响，找不到时要求新建快照。训练前、计算完成后、下载、出盲评题、送测及发布前均复核适用的清单。清单检查与本地提交之间仍存在跨服务时间窗，已经导出的文件无法远程收回，已发布模型需由审核员视撤回影响回退。

[校验与分组](../app/corpus.py) 要求交替的用户和助手回合，拒绝无效来源、空占位、金额、联系方式、受限凭据或指令。偏好对须明示 human 或 demo 标注，规范化后两答不同、问题一致。缺偏好仍可保留多轮 SFT，坏偏好隔离整条。规则扫描无法证明任意语言中的两答语义相同，也无法替代上游审核。单批最多 500 条，历史登记最多 5,000 项，二元组索引加新问题字符预算 300,000，超限拒绝并提示迁移。

去除完全相同的样本后保留其会话别名。并查集合并同会话、同文本以及规范化问题字符二元组 Jaccard 至少 0.78 的记录。角色互换时也比较文本摘要，旧盲测答案改成用户提问仍受原分区限制。一个新组同时接通两个历史分区会返回 409。相似度规则不能识别所有语义改写。三组以上为验证和盲测各预留组数的 15% 向下取整、至少一组，历史归属优先，多轮组优先用于训练，按样本数展示实际拆分。

## P11-02 与 P11-03 两条训练路径

### 本地 CPU 作业

[表达策略](../app/style.py) 用 64 个字符特征和一个偏置预测四种白名单前缀，保持用户提供的获准事实。SFT 对多轮中每次助手回复按前面的用户上下文优化交叉熵。DPO 以同快照成功 SFT 的冻结副本为参照，优化优选与拒选的相对对数概率差，β 为 0.5。两个阶段都用逐样本梯度下降，学习率 0.18。两答映射成同一风格时不计入本地有效对，仍可进入全模型配方。相同输出允许被如实展示，无人为改写来制造三版差异。损失下降不能说明人工风格分提高。

[作业状态机](../app/workflow.py) 在计算前提交 running 及 180 秒租约。受理参数相同的重放返回同一作业，参数不同返回 409。成功提交必须同时匹配店铺、作业号、快照摘要、尝试号、运行态与有效租约。超时后人工重试从冻结快照重新训练，旧进程即使返回也不能覆盖接管结果。运行失败保留异常类别和安全提示，不写入原始异常消息。CPU 作业在当前请求线程同步执行，长任务需要独立执行进程和续租。当前不提供断点权重续训。

### Qwen QLoRA 训练包

下载的 ZIP 将训练、验证分别写成 ShareGPT 格式。SFT 保留至少两轮，偏好训练的消息以最后一个用户问题结束，chosen 和 rejected 各为一条助手消息。没有偏好训练集时不写 DPO 启动文件。没有验证集时不声明 eval_dataset。盲测行完全排除在训练包之外。`lineage.json` 记录每行 ID、来源版本和标注类型；`manifest.json` 给出数据摘要、规范化 JSON 摘要、模型修订号和建议训练环境直接依赖版本。下载文件仅放受限目录，严禁入库或自动上传。

配方固定 Qwen/Qwen2.5-3B-Instruct、4 位 bitsandbytes、rank 64、alpha 128、学习率 2e-4、序列 2048、微批次 1、累计 8 步、3 轮、BF16 和梯度检查点。约 30.9 亿参数的理想 4 位裸权重约 1.44 GiB。量化元数据、未量化层、优化器、梯度、激活和缓存另计，DPO 还会加载独立参照。单卡建议预留 SFT 12 GiB、DPO 20 GiB 显存，磁盘至少 20 GiB，均为估计。实际依 GPU、CUDA、序列长度及检查点保留数变化。

以下是在获准、备妥相应模型缓存和兼容 GPU 的独立训练环境中，从解压目录执行的命令。先校验来源和清单，使用清单内直接依赖版本准备独立环境并记录解析出的完整依赖，工作台镜像不含训练框架。短跑和完整训练各用一份干净目录，短跑在两条 train 命令末尾添加 `max_steps=2`。外部训练器可能记录样本，日志与语料采用相同访问控制。

```bash
set -euo pipefail
umask 077
export HF_HUB_OFFLINE=1
export HF_DATASETS_OFFLINE=1
python -m pip check
python -m pip freeze > environment.lock
llamafactory-cli train sft.json 2>&1 | tee sft.log
test -s artifacts/sft/adapter_config.json
test -s artifacts/sft/adapter_model.safetensors
llamafactory-cli train dpo.json 2>&1 | tee dpo.log
test -s artifacts/dpo/adapter_model.safetensors
llamafactory-cli chat load-dpo.json
```

仅有 SFT 数据时运行 SFT 训练和 `llamafactory-cli chat load-sft.json`。完整验收需记录框架解析、短训练、全量训练、权重摘要和重新加载后的同题输出，不能从可读的 JSON 配方推导其余步骤成功。工作台的 CPU 权重不兼容 Qwen 适配器，外部训练完的权重不会自动导入工作台。

### 一手资料与适配取舍

- [LLaMA-Factory v0.9.3 的 SharegptDatasetConverter](https://github.com/hiyouga/LLaMA-Factory/blob/v0.9.3/src/llamafactory/data/converter.py#L123-L211) 和 [数据集映射解析](https://github.com/hiyouga/LLaMA-Factory/blob/v0.9.3/src/llamafactory/data/parser.py#L65-L83) 采用 Apache-2.0 许可。其转换器依据角色、奇偶性和排名标志判断样本。本仓在冻结前即拒绝错位对话，提前区分单轮、完整多轮和偏好对，额外维护来源与分区，没有复制其实现。
- 同版本的 [LoRA 适配器加载](https://github.com/hiyouga/LLaMA-Factory/blob/v0.9.3/src/llamafactory/model/adapter.py#L137-L174) 对量化模型限制单个适配器。[create_ref_model](https://github.com/hiyouga/LLaMA-Factory/blob/v0.9.3/src/llamafactory/train/trainer_utils.py#L101-L131) 支持显式参考适配器。因此 DPO 从 artifacts/sft 接续优化，另载同一 SFT 作冻结参照，写入单独的 artifacts/dpo。依赖选取参考 [上游版本范围](https://github.com/hiyouga/LLaMA-Factory/blob/v0.9.3/requirements.txt) 和 [可选训练依赖](https://github.com/hiyouga/LLaMA-Factory/blob/v0.9.3/setup.py)。[DPO 原论文](https://arxiv.org/abs/2305.18290) 为损失函数来源。
- [Qwen 模型卡](https://huggingface.co/Qwen/Qwen2.5-3B-Instruct) 标注 qwen-research，模型使用条件与训练框架分开审核。[官方模型元数据](https://huggingface.co/api/models/Qwen/Qwen2.5-3B-Instruct) 的修订号 aa8e72537993ba99e69dfaafa59ed015b17504d1 写入训练与加载参数。仓内没有模型权重。
- [火山方舟调优 API](https://docs.volcengine.com/docs/ark/create-model-customization-job-api?lang=zh) 列出 SFT-LoRA 和 DPO-LoRA，[数据格式及支持范围](https://console.volcengine.com/ark/region%3Acn-beijing/docs/multimodal-fine-tuning-data-format) 随模型版本变化。公开能力不足以确认豆包 1.5 当前可用且接受 rank 32、学习率 1e-5。本仓仅显示参考值和不可用原因，无云端提交、数据上传、任务号或产物。

## P11-04 同快照精排

[排名实现](../app/ranking.py) 的固定合成知识库含 32 篇说明、22 个问题和 24 个相关知识标注。先按 128 维中文同义概念和字特征的余弦相似度取前 20 个。基线保留前五，实验仅对这 20 个候选进行联合编码后取前五。本地模型对问题与文档拼接序列使用单层注意力，以段归属为值向量，读出层在独立合成短语对上训练，评测标注不进模型。它的概念表范围很小，无法代表预训练 Transformer 的泛化能力。

外部模式依照 [TEI 官方请求协议](https://huggingface.co/docs/text-embeddings-inference/quick_tour) 调用 [Text Embeddings Inference](https://github.com/huggingface/text-embeddings-inference)（Apache-2.0），需另行核对实际嵌入与 Cross-Encoder 权重许可。部署环境显式提供 `ATLAS_TEI_EMBED_URL`、`ATLAS_TEI_RERANK_URL` 和两者对应的 `ATLAS_TEI_EMBED_MODEL`、`ATLAS_TEI_RERANK_MODEL` 精确版本标识。URL 指向服务根地址，使用 HTTPS 或本机回环 HTTP。嵌入服务接收 /embed 的 inputs，精排服务接收 /rerank 的 query、texts 和 raw_scores=false。每次连接超时 2 秒、I/O 超时 5 秒，禁止跟随重定向。版本标识由部署者声明，服务端权重需在部署时另核。数量、维度、索引覆盖、非有限值、重复位置或分值范围异常均拒绝，不沿用先前结果充作成功。

命中率为前五至少含一个标注 ID 的题数除以题数。微平均召回率为前五中相关 ID 的命中总数除以相关 ID 总数。召回前 20 单独计量。基线耗时从编码问题起算至获得召回结果，精排耗时包含该段及联合评分，建索引单列。下表是共享 CPU 进程连续三轮的每题平均毫秒。首轮包含首次读出层训练，后两轮复用内存权重。无外部网络与数据库耗时。

| 轮次 | 建索引毫秒 | 基线每题毫秒 | 精排每题毫秒 | 基线命中 | 精排命中 | 精排微平均召回 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1.956 | 0.532 | 3.260 | 22/22 | 20/22 | 22/24 |
| 2 | 2.614 | 0.438 | 3.376 | 22/22 | 20/22 | 22/24 |
| 3 | 3.675 | 0.659 | 4.430 | 22/22 | 20/22 | 22/24 |

前 20 及原排前五均命中 24/24 个标注。精排在飞机上断网播放、发票与打印说明书两个涉及否定语义的问题上退化。保持基线，不以此次实验为替换线上排序的依据。快照指纹为 `b8b3b53ad896ac743a23a96f1f3ce17a4548104ec767083f2aff76ce3bf6d2bd`。复跑下列命令可获取逐题原始结果，接口运行的结果保存在 tuning_studies.result。

```bash
python - <<'PY'
import json
from app.ranking import evaluate
for _ in range(3):
    print(json.dumps(evaluate(), ensure_ascii=False))
PY
```

## P11-05 人工评分、发布与路由

[盲评逻辑](../app/reviews.py) 为同一问题和同一事实分别加载基线、SFT 和 DPO。每人独立随机打乱，服务端保存匿名 ID 与阶段映射，重开题目顺序不变。提交时核对三个选项的完整集合。五档从难以理解、生硬、清楚、自然到可直接采用。报告按阶段给出评分均值、评审人数、样本数、评分数。分歧是同题至少两人给分时各题最高与最低差的均值，paired_samples 为零时缺少复核证据。独立评分测试使用合成分数，不推断真实人工评价。

[路由与权限](../app/domain.py) 的服务调用按固定角色名和店铺绑定。配置 ATLAS_PEERS_JSON 时，每个目标和店铺分别指定 URL 和独立令牌。接收方 ATLAS_SERVICES_JSON 的 name 使用下表名称或项目编号，shop_id 与调用方凭据一致，令牌从部署侧注入。不要把密钥写入仓库。

| 方向 | 权限及用途 |
| --- | --- |
| P11 → atlas-conversations | 只取批准的 sharegpt、dpo 和清单，P02 需将调用方标为 atlas-tuning |
| P11 → atlas-evals → P11 | POST /api/cases、POST /api/models/compare，P03 以 atlas-evals 身份回调 /api/compare。对照取验证集，绑定问题、事实、三版实际模型及回答。P03 只能进入对照接口 |
| atlas-gateway → P11 | 读 /api/deployment、调 /api/preview 或 /api/v1/chat/completions。网关上游根设为本站 HTTPS 的 /api/v1，模型映射 atlas-style 或 atlas-style-voice。仅接收 P06 的结构化问题与已审事实列表，不执行工具，usage_unit 为字符估计 |
| atlas-advisor → P11 | 可直接读 /api/deployment 和调 /api/preview，不可指定未发布版本。P06 使用 p11 提示路线，仍须独立复测和审核提示；经网关时使用映射到上述供应商的路由 |

### 正式环境的来源和恢复

1. 在 P02、P11 两端明确配置 `ATLAS_ENV=production`。P02 应升级到训练导出带有 `X-Atlas-Environment` 声明的版本。P11 只接受可信 P02 服务在正式模式下返回的 ShareGPT 与 DPO 清单。来源声明依赖预先配置的服务地址、HTTPS 和身份令牌，无法证明人工上传数据本身的真实性。
2. 在 P11 的 `runtime.env` 配置 `ATLAS_TUNING_PRODUCT_ID`，并在 P02 为相同商品准备已经审核的多轮问答和人工偏好对。取数前确认多组不同对话可以独立划分训练、验证与盲测分区，若去重后仅有一组数据，评测将拒绝占用盲测分区。
3. 正式环境不提供内置合成选项，服务端拒绝新建合成快照、混有演示版本或偏好标注的批次。旧工作台记录可用于核查，未携带生产声明的旧快照、错商品快照及其衍生版本无法用于继续训练、导出、对照、发布或在线推理。切换训练商品前先恢复基础模型，重新导入并送测目标商品。
4. 发布和回退均要求训练数据与父作业完全匹配。正式在线请求还会重新核对来源、内容摘要、父作业、产物和三阶段对照结果。即使旧发布记录曾标为通过，也不会自动沿用。被拦截时调用返回 409，审核员可在「发布与预览」选择基础模型恢复，或通过 `GET /api/overview` 读取最新 `deployment.revision`，向 `POST /api/deployments` 提交该修订号及 `run_id=base`。恢复操作会产生新的发布记录。
5. 演练请使用独立开发或测试实例。升级正式实例前须逐项复核数据来源，旧版 P02 未携带来源声明的快照需要重新采集。合成库不得直接改为生产库。

P02 来源和 `ATLAS_TUNING_REQUIRE_P03=1` 环境要求先拿到 DPO 的同题对照通过记录。缺诊断或检查失败拒绝发布；仅登记 SFT 案例不能满足三版门槛。隔离合成模式允许审核员独立演练。P03 的 release_authorized 始终为 false，同题事实保留检查不能替代完整安全回归及人工批准。应用在发布、回退、推理时复核产物摘要和安全用例，基线独立可回退。实际通话、ASR 和 TTS 属于 P06，本接口只产生语音通道文案。

## 已执行验证与限制

2026-12-28 在 Linux、Python 3.12.16、Intel Core i3-10100 共享 CPU 的隔离环境执行。最终合成 A 店快照摘要为 `5c37321a6629b8e6c1f306bc1edca402574a7eba55dce57917d2fe5a7e088763`。23 条输入剔除重复 1 条、敏感 1 条，21 条分成 20 组，训练 14、验证 4、盲测 3。8 轮 CPU SFT 用 28 个训练回合和 8 个验证回合，首末训练损失 0.5470402、0.2739525，末轮验证 0.3222457。DPO 用 14 个训练对、3 个验证对，首末训练损失 0.5101885、0.1510266，末轮验证 0.1774776。训练曲线、日志和可加载参数见 tuning_runs。每次演示初始种子都会实际重新计算。

- [工作台集成测试](../tests/test_domain.py) 覆盖真实登录、跨店、幂等竞争、故障诊断、过期接管、旧任务迟到、独立评分、并发发布、权重损坏、动态事实、基线回退和网关入站协议。
- [数据和算法测试](../tests/test_domain_data.py) 覆盖敏感字段、错题偏好、历史桥接冲突、盲测投毒隔离、梯度中心差分、训练包内容和指标重算。
- [适配器测试](../tests/test_domain_adapters.py) 覆盖 P02 的撤回、版本不同步和拒绝响应，P03 的错版与敏感输出，TEI 的超时、坏向量、错索引以及缺少配置。HTTP 替身不证明真实服务可用。
- 实测范围包括 SQLite、CPU 短训练、JSON 解析和配置字段检查。未安装 LLaMA-Factory 执行其参数解析，未跑 Qwen 短训或全训、真实 TEI、豆包云调优、真实人工盲评、设备语音、跨仓在线联调及 PostgreSQL 并发压测。这里不陈述原企业历史成绩。

本仓执行 `pytest -q tests/test_domain*.py`，57 项通过，0 失败、0 跳过。新增的错题、错答反例最初错误地把上游返回无效数据期望为 503，实际为 502，已修正断言并保留“服务未配置为 503”的独立测试。独立验收另在隔离进程中跑通 P02 撤回拦截、P03 三版对照、P06 生效版本与双通道文案回退。该记录仅对应验收时的合成环境和工作树，未验证真实外部推理和线上发布。

首次运行本仓完整 `pytest -q` 为 88 项通过、1 项失败。共享模型适配器的 test_tool_history_and_selection 期望非法工具名返回 invalid_tool，实际在请求结构校验阶段返回 invalid_request。该问题不涉及执行非法工具，已交由共享适配器维护方核对。以上结果以该轮代码为准。

### P06 调用环境核验

`POST /api/preview` 响应的 `environment` 取自启动时已通过配置校验的部署。正式实例必须使用 PostgreSQL、安全 Cookie，并关闭明文联调例外。未执行启动校验、运行中切换环境或允许明文对端的正式部署返回 `unverified`。消费方还需核对 `deployed`、`revision`、`channel` 和实际模型标识。环境声明仅在已配置的可信 HTTPS 服务连接上使用。
