# 单仓一键运行

在本仓根目录执行以下命令。每个仓都能单独启动。首次建议只运行当前需要的仓库，避免同时下载多份模型。

## 本机首次体验

```bash
./scripts/atlas.sh up
./scripts/atlas.sh seed --prompt
./scripts/atlas.sh status
```

第一条命令在两个配置文件都不存在时自动初始化，构建应用，按需下载 `qwen2.5:3b`，等待模型服务、数据库和应用通过健康检查，再从应用容器执行 `ollama show`。打开脚本打印的 `http://127.0.0.1:端口/`，用刚才输入的口令登录 `admin-a`。在另一浏览器会话用 `admin-b` 核对店铺隔离。具体操作见 [本仓产品说明](PRODUCT.md)。健康检查和读取模型信息都不能证明实际业务推理成功。

只想运行离线算法时，在**全新目录**把首条命令换成 `./scripts/atlas.sh up --offline`。脚本不会启动模型服务或下载模型权重。首次构建镜像仍需访问镜像仓库及软件包源，包括复制 CLI 所需的镜像层。真正断网部署要提前准备镜像、依赖和必要的模型缓存。

### 环境与技术栈

- 主机使用 Linux、Bash 4.4+、Docker Engine、Compose 插件 2.24+、Buildx、OpenSSL、Python 3.9+ 标准库、GNU coreutils、GNU tar、findutils、grep、sed、cmp 和 flock。运行者须有当前 Docker 上下文的管理权限。首次运行前用 `docker context show` 核对目标。
- 前端使用 React 19、TypeScript、Vite 和 Node.js 22。Docker 构建时完成类型检查和打包，运行时由 Python 3.12、FastAPI、Uvicorn 同源提供页面和 API。
- 业务通过 SQLAlchemy 和 psycopg 访问 PostgreSQL 17 与 pgvector。数据库只加入本项目的内部网络。应用端口来自 [.env.example](../.env.example)，仅映射到宿主回环地址。数据库、应用文件和本地模型依次存放在项目专属的 `postgres_data`、`app_data`、`ollama_data` 卷。
- [主配置](../compose.yaml) 定义数据库和应用。[模型配置](../compose.cli.yaml) 补充宿主网关地址与可选的 Ollama 服务。模型服务使用[官方镜像](https://docs.ollama.com/docker)，与应用内 CLI 固定在同一版本和镜像摘要，不发布 11434 端口。每个项目只并行处理一次本地推理。
- 首次构建和运行需要为前端、Python 依赖、镜像层、模型权重及业务文件预留磁盘和内存。多仓共用一台推理机时，可按下文指向已有的 Ollama。

## 配置与模型

要先检查再启动，可分开执行。以下初始化示例分别适用于新的部署目录。

```bash
./scripts/atlas.sh init
./scripts/atlas.sh config
./scripts/atlas.sh up
```

`init` 仅创建缺失文件，重复执行保留已有文件。默认使用独立随机项目名、两份不同的 32 字节随机数据库口令、回环来源和 `ATLAS_SECURE_COOKIE=0`。同仓部署第二份请使用全新目录和未占用的端口，例如 `./scripts/atlas.sh init --port 18616`。不要在不同部署间复制项目名、凭据或数据卷。已有配置时直接编辑对应文件，再执行 `config` 和 `up`。切勿通过改项目名或重新初始化来尝试修复已有库的登录失败。

| 文件 | 用途 |
| --- | --- |
| `.env` | 保存 Compose 项目名、数据库口令、端口、Cookie、来源和跨服务授权。保持 `ATLAS_RUNTIME_ENV_FILE=./runtime.env`。 |
| `runtime.env` | 应用专用的机密文件。保存模型参数及本仓所需的业务配置，禁止写入数据库管理员口令。 |
| `.atlas/` | 权限 700 的本地运维目录，包含临时演示口令和独立恢复项目的配置。 |
| `backups/` | 权限 700 的本地备份目录。归档包含业务数据，应加密后转存。 |

两份配置须由当前用户持有，权限均为 600。脚本不用 `source` 加载配置。每行按 Compose 的 `KEY=value` 格式编写，含 `$`、空格或 `#` 的值用单引号包裹。保持项目名和运行配置路径为脚本生成的无引号格式。以上私有文件与目录已被 Git 和镜像构建上下文排除。勿强制加入版本管理、粘贴完整 Compose 展开结果、在命令行输入密钥或分享未脱敏日志。Docker 管理员仍可读取容器环境，正式部署应限制权限并使用受控的密钥下发流程。

### 选择模式

| 方案 | 首次命令 | 行为 |
| --- | --- | --- |
| 本仓 Ollama | `./scripts/atlas.sh up` | `ATLAS_LLM_MODE=cli`，`OLLAMA_HOST=http://ollama:11434`。默认模型为 `qwen2.5:3b`，缓存命中直接复用。 |
| 已有 Ollama | `./scripts/atlas.sh up --ollama-host http://host.docker.internal:11434 --model qwen2.5:3b` | 保持 CLI 模式。请先在可信的已有服务上准备模型。脚本只检查可用性，不替外部服务拉取、更新或停机。 |
| AppKey | `./scripts/atlas.sh init --mode appkey` | 先设置下述三项，再执行 `config` 与 `up`。脚本不调用付费接口做探测。 |
| 离线 | `./scripts/atlas.sh up --offline` | `ATLAS_LLM_MODE=offline`，使用本仓明确支持的本地业务路径。依赖真实供应商的能力仍需单独配置和验收。 |

已有 Ollama 必须允许应用容器访问。容器内的 `127.0.0.1` 只指向容器自身。Linux 宿主的服务若只监听主机回环，容器通常无法通过网关连接。可在受控私网提供入口并用防火墙限制来源，不要把未鉴权的模型接口发布到公网。

使用 AppKey 时，用安全编辑器在 `runtime.env` 中设置 `ATLAS_LLM_MODEL` 为供应商实际部署名、`ATLAS_LLM_BASE_URL` 为包含 `/v1` 的兼容 HTTPS 地址、`ATLAS_LLM_APPKEY` 为对应密钥。地址不含 `/chat/completions`、查询参数或凭据。明文 HTTP 仅限容器自身回环上的受控测试服务。配置校验只检查格式。实际业务请求可能产生费用，请先核对授权、数据范围和配额。

切换模式时修改 `runtime.env`，删除不再需要的密钥，再执行 `./scripts/atlas.sh up`。切换到外部 Ollama、AppKey 或离线模式会停止本仓原有的模型容器并保留模型卷。模型服务故障时请查看错误和日志，脚本不会静默改用其他供应商。各业务功能是否使用模型、是否还需独立的语音或图片服务，以本仓实现为准。

## 账号与正式部署

**演示环境**仅在全新本机库执行一次 `seed`。脚本拒绝生产、AppKey 以及已配置跨服务授权的环境。它在同一个初始化事务中锁定并检查 public 下的业务表，已有账号、审计、任务或其他业务数据都会阻止导入。工作室启动时写入的 LangGraph 结构迁移记录不属于业务数据。不要在已有数据上重试导入或手工清表。

- `./scripts/atlas.sh seed --prompt` 隐藏输入 12 至 512 个字符的自选口令。
- `./scripts/atlas.sh seed` 为本次演示生成独立随机口令，仅提示权限 600 的临时文件路径。通过安全编辑器读取，转存到密码管理器后删除该文件。若执行中断，先核对结果再处理文件。
- `./scripts/atlas.sh seed --password-stdin < "$DEMO_PASSWORD_FILE"` 可从受保护的单行口令文件读取。账号角色为 `admin`、`operator`、`reviewer`、`agent`、`visitor`，后缀 `-a` 和 `-b` 区分两店，本次合成账号共用演示口令。

**生产环境**使用独立目录和新卷，把下面的示例来源换成实际的 HTTPS 浏览器来源。不要带路径或尾部斜杠。在同机部署 HTTPS 反向代理，保留 Host，为流式响应关闭代理缓冲，按业务限制上传大小和超时。

```bash
./scripts/atlas.sh init --production https://atlas.example.invalid
./scripts/atlas.sh config
./scripts/atlas.sh up
./scripts/atlas.sh admin ops-admin shop-a '运营管理员'
```

生产初始化设置 `ATLAS_SECURE_COOKIE=1`。管理员口令默认隐藏输入，也可在末尾追加 `--password-stdin` 并通过安全管道提供。脚本只新建管理员，拒绝重置同名账号。按店铺和实际职责创建独立账号，核对 `/api/auth/me` 的角色和店铺，退出后复查该接口应返回 401。账号维护、跨服务授权、口令轮换、迁移和代理配置见 [运维手册](OPERATIONS.md)。初次自动建表不能替代上线迁移。

## 日常操作

| 命令 | 作用与边界 |
| --- | --- |
| `./scripts/atlas.sh config` | 解析当前部署配置，显示非敏感摘要。无需启动服务。 |
| `./scripts/atlas.sh status` | 查看本项目容器和健康状态，包括已退出的容器。 |
| `./scripts/atlas.sh logs app` | 查看最近 15 分钟内的最后 150 行。也可指定 `db`、`ollama` 或省略服务名。 |
| `./scripts/atlas.sh test` | 用 Buildx 构建前端和测试镜像，在无外网的临时容器中运行 pytest。测试使用合成数据和临时 SQLite，不挂载业务卷或注入部署凭据。PostgreSQL、浏览器及真实模型联调需分别验收。 |
| `./scripts/atlas.sh down` | 移除本仓容器和网络，保留数据库、文件及模型卷。下次直接执行 `up`。不接受删卷参数。 |

同一目录的维护命令串行执行。需要重新演示时，使用新的工作目录、项目名及空闲端口，保留原有卷供回看。

## 备份与恢复演练

在维护窗口暂停其他写入者，确认有足够磁盘空间，执行 `./scripts/atlas.sh backup`。若应用正在运行，脚本会先停止应用，并在成功或报错退出时尝试重新启动它。核对 `status` 和 `/health` 后再恢复外部写入。仅使用已确认成功的备份目录。

归档包含 PostgreSQL 自定义逻辑备份、应用文件压缩包、产品标识及 SHA-256 清单。配置、模型权重和外部服务的数据需独立保管。摘要能检测损坏，不能证明备份来源。仅恢复可信、与当前代码和数据库版本匹配的备份，先在隔离主机验证。

```bash
read -r -p '请输入备份目录 ' BACKUP
TARGET="restore-$(date -u +%Y%m%d%H%M%S)"
./scripts/atlas.sh restore "$BACKUP" "$TARGET"
```

相对路径按仓库根目录解析。目标名必须是 `restore-` 加 3 至 41 个小写字母、数字或连字符。已存在的容器、网络、数据卷、本地恢复记录或非空目标均会阻止恢复。脚本使用全新口令、独立卷和单事务导入，关闭跨服务授权和自动建表。恢复后应用保持未启动，数据库停止，配置保存在 `.atlas/restores/$TARGET/`。失败时也保留现场，请改用另一个全新目标重试。

在同一终端用下列命令复核恢复库，保持原部署不变。先确认当前终端没有导出其他项目的数据库口令和 Compose 配置。

```bash
RESTORE=(docker compose --env-file ".atlas/restores/$TARGET/.env" -p "$TARGET" -f compose.yaml)
"${RESTORE[@]}" up -d --wait db
"${RESTORE[@]}" exec -T db psql -X -U postgres -d atlas -c \
  'SELECT shop_id, count(*) FROM atlas_accounts GROUP BY shop_id;'
"${RESTORE[@]}" run --rm -T --no-deps --entrypoint du app -sh /data
"${RESTORE[@]}" stop db
```

切换流量前，独立核验文件校验值、典型记录、待执行任务、会话失效策略和业务权限，重新配置 HTTPS 来源、端口与受控凭据。恢复演练不会替代正式切换或自动销毁旧数据。

### 常见问题

- 端口冲突时修改 `.env` 的 `ATLAS_PORT`，本机 HTTP 同步修改 `ATLAS_ORIGINS`，再执行 `up`。浏览器访问回环地址，不要混用 localhost 与 127.0.0.1。
- CLI 检查失败时查看 `logs ollama`，核对下载网络、磁盘余量、容器能访问的地址和实际模型名。外部模式请在对应服务端检查模型。
- 数据库长期未就绪时核对项目名、原始口令、卷和 vector 扩展。更改配置文件不会修改已有数据库角色的真实口令，禁止通过删卷修复。
- 脚本拒绝不安全的本地权限时，先核对文件所有者和符号链接，再修正为 `chmod 600 .env runtime.env`。排障时只分享已脱敏信息。
