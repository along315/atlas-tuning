# 模型训练与对齐

冻结审核语料，按会话和相似组拆分训练与盲测。跟踪基础版本、SFT、DPO 的父子关系，把同题比较、盲评和回退放在一个工作台。

[查看实机操作视频 · 21.4 秒](docs/media/walkthrough.mp4)　[五轮复审与复验](docs/RELEASE.md)　[快速启动](docs/QUICKSTART.md)　[接口清单](docs/API.md)　[工程实现](docs/ENGINEERING.md)　[验收记录](docs/VERIFICATION.md)

![模型训练与对齐的操作工作台](docs/media/overview.png)

## 运行自己的实例

需要 Linux、Bash、Docker Engine 和 Compose 插件、Buildx、Python 3、OpenSSL、GNU coreutils 与 flock。公开仓库可以直接克隆。Docker 会构建前后端并准备 PostgreSQL，首次启用 CLI 时会下载本地模型。无需在宿主机安装 Node 或单独维护 PostgreSQL。

```bash
git clone https://github.com/along315/atlas-tuning.git
cd atlas-tuning
./scripts/atlas.sh up
./scripts/atlas.sh admin owner shop-a 管理员
./scripts/atlas.sh status
curl -fsS http://127.0.0.1:8621/health
```

打开 [本机工作台](http://127.0.0.1:8621/)，使用刚创建的账号和交互输入的口令登录。默认仅监听回环地址。远程部署需要 HTTPS 代理，按[正式部署与恢复](docs/QUICKSTART.md)初始化。

## 先用自有知识做一次可回看的精排对照

1. 运营或管理员进入「知识精排」，评测语料选「自有知识与标注」，精排模式选「本地 CPU」。准备植物园通行证（`GARDEN-PASS`）的 20 至 100 条脱敏说明，编号唯一。
2. 将两列资料按行粘贴到「文档清单」，不带表头。首行可写 `GARDEN-1 | 在植物园入口扫码激活。`，其余分别写停车、讲解、寄存等不同条款。在「问题与相关文档」填 `植物园通行证如何激活？ | GARDEN-1`。
3. 点击「运行精排对照」。记下实验编号，展开「逐题证据」，核对同一组 20 个候选中两种排序的前 5 名是否包含标注文档。用「读取实验」按编号查回，单题结果仅说明这一题的排序变化。
4. 本地对照用粘贴的语料。TEI 模式另需嵌入与精排两个服务。默认文字 CLI 不会训练模型。正式实例的就绪检查要求 `ATLAS_TUNING_PRODUCT_ID=GARDEN-PASS` 和同店 P02、P03 授权。若要训练，先在 P02 准备已审多轮样本和同题人工偏好，再用同一快照的成功监督训练版本做偏好对齐。GPU 环境需另备。

## 训练作业与发布准入

保留 CPU 小模型实验，增加独立训练任务与权重核对，精排对照可用自己的文档和标注。下游使用前检查训练、评估和发布依据。

未执行完整 GPU QLoRA。需要受控训练机、授权底模、同店 P02 语料和 P03 验收。配方、单个权重文件与可部署服务分别核验。

[业务复核](docs/BUSINESS_REVIEW.md) · [页面复核](docs/FRONTEND_REVIEW.md) · [部署与账号](docs/DEPLOYMENT_REVIEW.md) · [升级和回退](docs/UPGRADE.md) · [就绪检查](docs/READINESS.md)

下图来自本机 HTTPS 配置，使用独立空库创建管理员后登录。没有导入演练数据。部署时先用 `/health` 确认进程存活，再检查 `/ready` 和管理员接口 `/api/admin/readiness`。上游凭据及模型效果另行验收。

![模型训练与对齐首次登录](docs/media/production.png)

## 复现视频中的案例

在另一份全新克隆的仓库目录里运行下面的命令。若本机已运行当前项目，先停止前一实例或在首次启动时加上 `--port 新端口`。样本只写入全新的本机验收库，不能导入已经创建管理员的实例。

```bash
./scripts/atlas.sh up --offline
./scripts/atlas.sh seed --prompt
./scripts/atlas.sh status
```

用 `admin-a` 和刚设置的样本口令登录。B 店账号为 `admin-b`，两店数据彼此隔离。录制使用合成数据和显式离线的模型配置。训练和偏好对齐均为实际 CPU 计算，录屏未调用云端或 GPU。

1. 在「实验配置」中沿用合成数据集，选择 SFT 监督微调，设置 8 轮并启动。
2. 查看实测损失曲线和逐轮训练日志，点击「接续 DPO」，确认父版本指向刚完成的 SFT 实验。
3. 执行 8 轮偏好对齐，复查 DPO 默认父版本，展开「模型产物与版本关系」，核对新实验编号和父版本。

两次训练都使用本地 CPU 小模型，不涉及云端训练、盲评打分或上线发布。

[打开或下载 MP4](docs/media/walkthrough.mp4) · [重跑浏览器场景](e2e/README.md)

![模型训练与对齐的案例结果](docs/media/result.png)

## 技术栈与调用链

| 层次 | 实现 |
|---|---|
| 浏览器 | React 19、TypeScript、Vite、Node.js 22 构建，依赖见 [package-lock.json](web/package-lock.json) |
| 应用 | Python 3.12、FastAPI、SQLAlchemy、psycopg、httpx、Argon2，会话与页面同源 |
| 数据 | PostgreSQL 17、pgvector，独立数据库与文件卷。SQLite 用于隔离回归 |
| 专项依赖 | Python CPU 训练、偏好优化、LLaMA-Factory 训练包、可选精排服务 |
| 模型 | Ollama CLI 默认使用 `qwen2.5:3b`，也支持兼容 Chat Completions 的 AppKey |
| 发布 | Docker 多阶段构建、非 root 运行、Compose 健康检查、GitHub Actions |

```mermaid
flowchart LR
    A["冻结语料与防泄漏拆分"] --> B["监督训练和偏好对齐"] --> C["匿名盲评、发布和回退"]
    B --> D["本店业务记录与审计"]
```

本仓实际执行 CPU 表达策略训练。另可导出 QLoRA 训练包，用独立 GPU 环境的 llamafactory-cli 执行。在线文本 CLI 和 AppKey 适配器可独立自检，不能代替训练器。

模型参数存放在本机 `runtime.env`。使用 AppKey 时，先执行 `./scripts/atlas.sh init --mode appkey --model 模型名`，通过安全编辑器设置 `ATLAS_LLM_BASE_URL` 和 `ATLAS_LLM_APPKEY`，再执行 `./scripts/atlas.sh up`。已有实例直接编辑原配置。禁止提交密钥。详见[模型接入和失败语义](docs/MODELS.md)。

## 执行脚本

| 命令 | 作用 |
|---|---|
| `./scripts/verify-release.sh fresh` | 用正式配置从版本 SQL 建立独立空库，检查两店权限、会话与本仓业务 |
| `./scripts/verify-release.sh upgrade` | 通过 Git 历史恢复上版结构，带数据升级并执行相同检查 |
| `./scripts/atlas.sh account create editor shop-a operator 运营` | 交互创建独立岗位账号 |
| `./scripts/atlas.sh account revoke editor shop-a operator` | 撤销该账号已有会话 |
| `./scripts/atlas.sh config` | 校验配置，不输出完整密钥 |
| `./scripts/atlas.sh test` | 构建页面并在隔离容器中运行后端测试 |
| `./scripts/atlas.sh logs app` | 查看近期应用日志 |
| `./scripts/atlas.sh backup` | 短暂停止业务，备份数据库和文件卷 |
| `./scripts/atlas.sh restore 备份目录 restore-check` | 在新项目和空卷里恢复，不覆盖原实例 |
| `./scripts/atlas.sh down` | 停止本仓容器，保留数据卷 |

直接开发可先安装[系统依赖](docs/OPERATIONS.md)，再运行以下命令。前端构建结果由 FastAPI 托管。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest -q
(cd web && npm ci && npm run build)
```

## 交付范围

录屏对应 CPU 小模型。未执行 Qwen 全量权重训练、真实 GPU QLoRA 或云端 LoRA。未将合成盲评、离线检索或导出的配置文件当作商业模型效果。

- [产品目标与权限](docs/PRODUCT.md) · [分项验收设计](docs/DELIVERY.md) · [前端版本说明](web/docs/features/README.md)
- [后端版本与建库](versions/f-261228-atlas-tuning/update.md) · [OpenAPI 文件](docs/openapi.json) · [运维手册](docs/OPERATIONS.md)
- 可选关联仓库　[对话数据工坊](https://github.com/along315/atlas-conversations) · [智能体评测](https://github.com/along315/atlas-evals) · [模型治理网关](https://github.com/along315/atlas-gateway) · [智能商品顾问](https://github.com/along315/atlas-advisor)
- 实现参考　[LLaMA-Factory](https://github.com/hiyouga/LLaMA-Factory) · [text-embeddings-inference](https://github.com/huggingface/text-embeddings-inference)。具体采用范围和取舍见[工程说明](docs/ENGINEERING.md)。
