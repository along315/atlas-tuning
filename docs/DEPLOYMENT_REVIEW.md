# 模型训练与对齐部署与身份复核

## 本仓生产边界

生产训练只使用 P02 的正式批准导出。按商品、数据摘要、父作业和 P03 三阶段回证核对发布。更换训练商品前先按当前修订切换到基础模型，旧演练快照不得沿用。

[快速启动](QUICKSTART.md) 说明首次部署，[运维手册](OPERATIONS.md) 说明备份与恢复。以下命令在当前仓库根目录执行。正式部署使用独立域名、全新业务库和经授权的账号。示例中的域名、端口与标识需按实际环境调整。

## 实例和安全升级

新目录首次安装可以使用默认的托管 CLI。指定独立实例名的生产配置如下。

```bash
./scripts/atlas.sh init --production https://atlas-tuning.example.invalid --port 8621 --instance-id atlas-tuning-east
./scripts/atlas.sh config
```

- Compose 默认使用项目名标识部署。未指定实例名的现有脚本安装可复用原来的 `.env` 和 `runtime.env`。用 `ATLAS_INSTANCE_ID` 自定义时，在 `.env` 中指定 1 至 96 位字母、数字、下划线或连字符，首字符为字母或数字。相同实例的副本共享标识，独立部署不要复用。直接执行 Python 模块时，将该参数放在进程环境中，省略时按数据目录和库位置生成。
- Cookie 名称和服务端会话摘要都绑定到产品与实例。**升级后已有用户必须重新登录**。新版本不接受旧的未分区摘要，也不会把旧 Cookie 写回。无需为本次变更新增表或字段。更换实例标识也会使既有会话失效。浏览器发送 Cookie 时不区分端口，不同信任范围的服务仍须采用不同主机名。
- 保留原 Compose 项目名、库口令和存储卷。升级前执行备份并核对可恢复性，更新代码后先运行 `config` 再 `up`，确认 `/health` 与 `/ready`。缺失任何一份配置时从同一份安全备份恢复，不要在旧目录重新生成口令。脚本恢复到新卷后会清除其中的浏览器会话与短期登录计数。
- HTTPS 正式部署使用 `ATLAS_ENV=production`、`ATLAS_SECURE_COOKIE=1`、`ATLAS_ALLOW_HTTP_PEERS=0` 和准确的 `ATLAS_ORIGINS`。数据库必须为 PostgreSQL。正式实例拒绝保留样本口令、初始化标记或旧版两店完整预置账号组的数据库。库检查在首次请求时执行，校验未通过会返回 503。缺少标记且经过改名的旧数据仍需人工核对，禁止把演示卷直接升级为正式业务库。

## 文本模型与附加权重

默认 `cli` 模式由本仓 Ollama 管理模型缓存。只需要默认文本模型的部署可以直接执行 `./scripts/atlas.sh up`。若还需要一个本地嵌入模型，可在完成初始化后显式执行以下命令。首次下载需要网络、磁盘空间及对应模型许可。

```bash
./scripts/atlas.sh model-pull bge-m3:latest
./scripts/atlas.sh up
```

以上命令展示附加权重的准备方式。是否需要该模型由本仓具体的业务适配器决定。

`model-pull` 只接受一个本地模型名和可选标签，仅在 `ATLAS_LLM_MODE=cli` 且 `OLLAMA_HOST=http://ollama:11434` 时管理本项目的 Ollama。先检查本地缓存，缺失时下载，再核对是否可读。该命令不更改文本主模型、不自动切换业务检索方式。关闭 CLI、选择 AppKey 或配置外部 Ollama 后命令会拒绝执行，外部服务的权重由其运维方负责。停用模型容器会保留缓存卷。

文件型权重可放到已存在的仓库根目录 `models/`，也可以在 `.env` 写入 `ATLAS_MODELS_DIR`，指向专用的仓外绝对路径。请用未加引号的路径，避免符号链接和包含凭据的上级目录。脚本会按需加载 [compose.models.yaml](../compose.models.yaml)，将目录只读挂载至 `/models`。没有目录且未配置时不挂载。宿主目录必须允许应用用户 10001 遍历并读取文件。只授权必要的读取权限，权重、缓存和密钥均不应提交到 Git。使用底层 Compose 时须自行添加该配置文件。

## 账号和入口代理

这是由服务端数据库管理的本地账号体系，未内置企业 SSO。账号、角色、店铺来自本库认证结果，网页请求正文无法指定它们。机器调用使用服务令牌，不能替代账号维护权限。维护须由有权管理该实例容器的人员执行。

```bash
./scripts/atlas.sh admin owner shop-east 店铺负责人
./scripts/atlas.sh account create auditor shop-east reviewer 资料审核员
./scripts/atlas.sh account reset auditor shop-east reviewer
./scripts/atlas.sh account revoke auditor shop-east reviewer
./scripts/atlas.sh account disable auditor shop-east reviewer
./scripts/atlas.sh account enable auditor shop-east reviewer
```

创建和重置默认隐藏输入，自动化时可在末尾加 `--password-stdin`，由安全管道仅传一行口令。不要把口令写在命令行或常驻环境文件。可用角色为 admin、operator、reviewer、agent 和 visitor。账号名在本实例唯一，维护时要指定现有店铺和角色。重置、撤销、停用和重新启用都会撤销原会话，不能停用店铺最后一名可用管理员。审计记录操作与内部账号标识，宿主运维人员的实际身份需由部署平台审计。

会话最长 8 小时。登录使用 Argon2，单进程同时最多验证 4 个口令。每 5 分钟限制每个来源地址 180 次、同一地址同一账号 12 次、同一账号跨地址 36 次。成功登录后清除该账号及其当前地址组合的短期计数，来源地址总计数保留。达到限制返回 429，按 `Retry-After` 等待。

反向代理必须覆盖客户端自行提交的转发头并保留正确的协议和主机。应用使用 Uvicorn 解析后的对端地址限流，不直接信任请求头。在 `runtime.env` 中将 `FORWARDED_ALLOW_IPS` 设置为容器实际看到的入口代理地址，多个地址用英文逗号分隔。拒绝通配符和全网段。默认只信任 127.0.0.1，若容器实际看到网桥来源，需要按真实拓扑调整并从两个独立来源复核。错误配置可能使多个用户共享同一个来源的限额。

## 访问追踪与复验

响应的 `X-Request-ID` 定位本次请求，`X-Atlas-Trace-ID` 串联同一链路。浏览器提供的追踪头不获采信。只有已验证且可识别的服务调用者允许延续单个 32 位小写十六进制标识，服务间请求通过公共调用函数传递。业务自有 `X-Trace-Id` 的语义保留。

审核员或管理员可使用本店登录态请求 `GET /api/audit?trace_id=追踪编号`。已认证身份的 403 与隐藏资源的 404 记录为 `access.denied`，其他已认证服务访问为 `access.service`。404 也可能真的没有该记录，不能由此推断对方存在某一资源。公共记录仅含身份归属、请求及追踪编号、方法、路由模板和状态码，不保存请求原文、完整路径参数、查询值或令牌。独立审计事务失败时不改变已完成业务的响应状态，响应会带 `X-Atlas-Audit: unavailable`，同时记录脱敏错误。应按编号核查数据库及服务日志，避免盲目重放写请求。

```bash
python -m pytest -q tests/test_access.py tests/test_deployment_regressions.py
```

专项测试运行在隔离 SQLite 与随机测试凭据下，覆盖旧会话隔离、账号撤销、岗位并发变更、代理配置、样本卷保护、链路透传、跨店审计拒绝和回调锁冲突。上线验收还需检查本实例的实际代理地址、PostgreSQL、模型与外部依赖，不要把隔离回归结果作为这些环境的验收证明。
