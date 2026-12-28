# 模型训练与对齐专项复审

## 第一轮　逐条复核

对照需求资料第 3 至 9 页中数据、评测、网关、语音与训练链路，逐项核对验收索引和 P11-01 至 P11-05。工作树起点 7e201b5。使用独立合成数据执行 pytest -q tests/test_domain*.py tests/test_acceptance.py，改动前 63 项通过，用时 28.79 秒。

| 验收项 | 发现 | 处置目标 |
| --- | --- | --- |
| P11-01 | 原有多轮拆分、近重复和偏好校验有效。缺 OpenAI JSONL 路径。部署后仅检查本地冻结证明，无法及时获悉撤回 | 双清单逐轮比对，实际消费时复核 P02 |
| P11-02 | 训练包可以下载，作业只进入 CPU 分类器 | 受控异步执行、校验和重新加载真实适配器 |
| P11-03 | CPU 有独立 SFT、DPO，尚未运行 LLaMA-Factory。未获云训练授权 | 复用冻结父适配器并单独加载参考分布，保留云端禁用状态 |
| P11-04 | 只测固定数据，精排退化后缺少选择与发布约束 | 自有评测集、逐题复核、整批回退与正式准入 |
| P11-05 | 原有匿名盲评和回退可用，未限制评审覆盖程度，网关只加载 CPU | 绑定实际模型与评测证据，故障时禁止冒用版本，保留应急基线 |

隔离环境预检未发现 CUDA 设备。初装 PyArrow 27 与 NumPy 1.26 不兼容，修正为 PyArrow 18.1 后，独立环境可以导入 LLaMA-Factory 0.9.3、Torch 2.6.0 CPU、PEFT 0.15.2、Transformers 4.52.4。未下载模型权重、上传数据或启动云端训练。

## 第二轮　从空库与自有数据执行

- 在隔离虚拟环境安装 CPU 版 Torch 与训练框架，从合成会话的训练分区构造字符表和随机初始化的两层 Qwen2。调用 app.adapter_runtime 的 run_exp 入口实际执行 SFT、DPO 各两个优化步，权重目录彼此独立。DPO 输出记录了两次加载 artifacts/sft 并建立独立参考模型。
- 完整运行 python -m app.qlora_worker --cpu-smoke，分别得到验证损失 5.461905、0.692776。两次重载均核对了 28 个投影张量，禁用与启用适配器的最大 logits 差分别为 0.000493、0.000851。两次使用同一冻结 SFT 文件，DPO 输出摘要独立。自检只训练微型、非量化、随机模型，不进入发布记录。
- 新增 P02 OpenAI JSONL 读入，与 ShareGPT 的批准版本按逐轮内容和出现次数核对后关联 DPO。原数据与外部协议专项 49 项通过。自有知识集按提交顺序冻结，标注只参与统计，精排丢失任一原有相关文档则返回原前五。原有合成库仅用于开发和测试。
- 已确认 P03 旧有流程会在外部请求期间保留评测写锁。改为先提交占用、外部请求结束后按店铺与占用时间复核，错误时只释放自己一轮占用。已有 P03 与生产来源专项 7 项通过。
- 仍未运行 3B 四位训练、远端模型托管和真实跨服务部署。合成语料不证明风格质量或线上命中收益。

## 第三轮　权限、异常、并发与撤回

- 作业主键按店铺和请求号幂等，幂等参数含后端。GPU 训练以 queued 受理，工作者在短事务中领取，按尝试、作业状态、快照、父版本和租约续约及提交。中途取消阻断写回，过期或失败需显式重试。不同尝试使用不同目录，失败不会覆盖既有模型。
- P03 对照保留三分钟占用窗。用独立数据库连接读取已提交的占用，同一回调内再次受理返回 409。通过真实服务权限调用 /api/compare 并检查服务审计，证明 SQLite 回调可以独立提交。另模拟超期接管后旧请求失败，接管者记录未被旧执行者删除。四项首批专项通过，用时 6.79 秒。
- 正式实例从启动环境冻结严格准入策略。CPU 只供比较和基线恢复。审核发布需真实适配器、正式 P02 来源、独立验证、版本与输入一致的 P03 结果、双人覆盖全部盲题，DPO 均分至少达到量表的合格档且不低于两个对照，并复算同店同商品的自有 TEI 精排。P03 的 fact-retention 仍只代表事实保留。P02 清单无法复核时阻止使用该模型，基线回退独立可用。
- 线上模型路由按产物摘要确定，固定服务地址，拒绝非回环明文、重定向、错版、截断、额外承诺和事实变化。仅接受核准前缀加完整事实，服务失败会显式返回错误。未在真实托管节点测量吞吐或端到端时延。

## 运行与复核方法

仅在已有许可和本地资源的隔离节点操作。正式库先执行 [增量升级与回退说明](../versions/f-261228-atlas-tuning/upgrade-business.sql)。首次建库沿用统一发布脚本。训练框架不进入 Web 依赖。使用独立 Python 3.12 环境，在仓库根通过 Web 解释器运行下方命令列出锁定版本。

```bash
python -c 'from app.style import TRAIN_ENV; print(" ".join(f"{k}=={v}" for k,v in TRAIN_ENV.items()))'
```

自检环境使用 CPU 版 torch 2.6.0、torchvision 0.21.0，其余版本按上方清单安装，跳过 bitsandbytes。由现有 Web 解释器启动工作者，ATLAS_TUNING_TRAINER_PYTHON 必须指向独立训练环境的 Python 可执行文件绝对路径。

```bash
python -m app.qlora_worker --cpu-smoke
```

GPU 环境安装清单中的 CUDA 对应版本和 bitsandbytes，准备许可范围内的 Qwen 本地 Hugging Face 缓存。ATLAS_TUNING_HUB_CACHE 指向缓存的 hub 目录。Web 与工作者使用相同 PostgreSQL、ATLAS_DATA_DIR 和部署环境，两端都显式设置 ATLAS_TUNING_GPU=1。一个工作进程绑定一张可见显卡。启用后按如下顺序验证。

1. 从 P02 导入已审核快照。以运营员身份向 POST /api/runs 提交 backend=llamafactory、dataset_id、stage=sft、epochs 和唯一 request_id。使用 python -m app.qlora_worker --once 领取一项，或使用 --serve 常驻。查看 GET /api/runs/{id} 的状态、诊断、训练和验证损失。无法领取时核对开关和共享数据库。日志只保留阶段、退出码和安全的类别描述。
2. SFT 成功后以新请求号提交同后端、同快照、stage=dpo、parent_id 为成功作业号。失败时按 /retry 从冻结数据重开，不续用半成品。训练限时 24 小时，心跳每 5 秒，租约 120 秒，每分钟及交付前复核 P02。操作员取消后旧进程不能写回。进程强制退出可能留下私有临时目录，恢复时先隔离旧进程，再核对尝试号和租约后清理废弃目录。
3. 在工作者上用 app.adapter_assets.location(run) 定位只含 adapter_config.json 与 adapter_model.safetensors 的目录。使用受信的 OpenAI 兼容本地推理服务，在同一固定修订基座上分别挂载 SFT、DPO。基座别名为 atlas-qwen- 加完整 QWEN_REVISION，适配器别名为 atlas-qlora- 加对应 Run.artifact。托管侧必须按 manifest.files 校验两个文件并禁止替换别名。同一 HTTP 端点应按请求别名原样回传 model。ATLAS_TUNING_INFERENCE_URL 仅填服务根地址，远程要求 HTTPS 和独立的 ATLAS_TUNING_INFERENCE_TOKEN，禁止传入第三方付费服务。别名回显依赖可信服务端部署，不能独立证明远端装载的权重。
4. 先完成 P03 同题回调、双人盲评，再提交同店自有标注精排实验。GET /api/runs/{id}/admission?study_id=实验号 复核。POST /api/deployments 绑定作业、实验和当前修订号。P05/P06 仍使用原入口。撤回 P02、模型下线或校验失败时可用新修订号切回 base。恢复到历史模型还需重验其原门禁证据。
5. 自有知识以 documents 和 questions 同批传入，文档 20 至 100 篇，问题 1 至 100 道。正式准入要求 TEI 两端配置精确版本，CPU 仅作本地实验。每题按前五命中与多标签微平均召回对照，同时保留前二十、排序分数和耗时。零命中或丢失任一原相关文档即退回粗召回前五。实验只决定本批选择与发布准入，不会修改外部知识库或其他系统的检索路由。

### 一手来源与适配范围

- [LLaMA-Factory 0.9.3 训练分派](https://github.com/hiyouga/LLaMA-Factory/blob/v0.9.3/src/llamafactory/train/tuner.py) 和 [DPO 工作流](https://github.com/hiyouga/LLaMA-Factory/blob/v0.9.3/src/llamafactory/train/dpo/workflow.py) 采用 Apache-2.0。核对 run_exp 分派、成对数据整理和 create_ref_model 装载行为。工作者在隔离解释器中调用原入口，独立复制并复核 SFT，避免以裸基座替代参考模型。
- [Qwen 指定修订配置](https://huggingface.co/Qwen/Qwen2.5-3B-Instruct/blob/aa8e72537993ba99e69dfaafa59ed015b17504d1/config.json) 给出 36 层、隐藏维度 2048、中间层 11008 和 2 个键值头。根据这些维度核对每层七个投影的两组低秩矩阵共 504 个张量，按 [Qwen 模型许可](https://huggingface.co/Qwen/Qwen2.5-3B-Instruct/blob/main/LICENSE) 独立确认实际用途授权。仓内未分发任何权重。
- 云调优和火山引擎专有嵌入端点均未启用，未上传数据、创建付费任务或声称已验证其生产权限。当前外部向量协议限 TEI，既有 CPU 语义词表仅作对照。长期效果仍需在授权评测集和真实设备复核。

## 第四轮　专项复验与失败记录

- 应用入口在协作期间出现一次共享模块语法中断。业务路由改写引入了错误的字面换行转义，已修复全部位置并重跑 python -m compileall -q app tests/test_business_evolution.py。未修改共享入口或降低断言。
- 串行执行 pytest -q tests/test_business_evolution.py tests/test_domain*.py tests/test_acceptance.py，71 项通过，1 项失败，用时 92.84 秒。失败项 test_metrics_and_files 使用等长不同字节连续覆盖测试文件，在同一文件系统时钟刻度内读到了旧缓存摘要。原有业务专项 63 项均通过。
- 修复时保留原失败断言，改为小文件或创建、变更不足两秒的文件全部重算。旧大文件缓存仍绑定设备、节点、状态时间、修改时间和大小，读取前后复核文件身份及时间。另加一项独立精排证据测试，复算模型换版和正文、排名篡改。验证仅在单个隔离 SQLite 实例执行，没有运行整仓构建或真实外部服务。

## 第五轮　复读修改与负例验证

- 等长覆写缺陷修复后重新执行 pytest -q tests/test_business_evolution.py，10 项通过，用时 8.76 秒。逐项复读了训练器退出、撤销与重试、工作者跨租约回写、旧占用过期、独立审计、OpenAI 对话错配及撤回、虚假服务版本、事实被改写、评分不足、精排退化和跨店访问。完整性负例覆盖缺步、非有限损失、丢失验证日志、文件变更及符号链接。
- 最后复核发现训练商品存在默认示例值。现仅开发和测试环境保留示例默认商品。正式部署必须为每个实例显式设置 ATLAS_TUNING_PRODUCT_ID 并与 P02 批准清单一致，不能自动采用示例或历史记录。未设置、空值或非法编码时 /api/overview 返回空字符串，管理页仍可显示。P02 领取、历史批准快照再训练及自有精排在外调和写库前返回 503。既有部署升级前先设置原绑定编号并确认权属，若有意换商品需切回基线、重新导入和评测，不能沿用其他商品的适配器和实验。
- 限制仍包括真实 GPU 显存与多进程争抢、正式模型许可、TEI 和推理节点真实挂载、跨服务容量及设备回放。PostgreSQL 增量 SQL 和锁语义仍需在独立正式同构库进行上线演练。本次仅按授权使用本仓 SQLite 及合成语料，没有运行真实付费模型、云训练或重启任何其他服务。
- 最终执行 pytest -q tests/test_business_evolution.py tests/test_domain.py tests/test_domain_adapters.py -k 'business_evolution or production or preview_attests'，14 项通过，27 项未选，用时 10.12 秒。包含全部 11 项本轮新增专项和原有 3 项正式来源及环境检查。python -m compileall -q app tests/test_business_evolution.py、业务文件 Ruff F 规则和 git diff --check 通过。最终整仓测试由统一验收执行。
