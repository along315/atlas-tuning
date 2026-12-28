# 单仓部署与运维

> 建议先按[快速启动](QUICKSTART.md)使用脚本。本文是底层 Compose 手动操作说明，两种初始化流程不要混用。托管 Ollama 的部署应使用脚本管理，手动部署时需提供现有模型服务并指定运行参数。正式部署在 runtime.env 中设置 ATLAS_ENV=production 及 ATLAS_ALLOW_HTTP_PEERS=0。

本手册适用于在一台 Linux 主机上独立运行当前仓库。以下命令均使用 Bash，在仓库根目录执行。准备 Docker Engine、Docker Compose 插件 2.24 或更高版本、OpenSSL、curl 与足够的磁盘空间。首次构建需能获取 Node、Python、Debian 及 pgvector 的镜像和软件包。

每个仓库独立构建 React 页面和 Python 3.12 应用。FastAPI 在容器内的 8000 端口同时提供页面和接口，宿主仅绑定 `127.0.0.1:8621`。PostgreSQL 17 位于专属内部网络，未发布数据库端口。数据库卷 `postgres_data` 和应用文件卷 `app_data` 由 Compose 项目名隔离。

## 1. 首次部署

先执行 `docker compose ls` 核对已有项目。默认项目名来自仓库目录。同一仓库部署多份时，给每份设置唯一的 `COMPOSE_PROJECT_NAME` 和 `ATLAS_PORT`，并在后续维护命令中沿用。不要让不同项目共享这两个卷，也不要为多个目录指定相同的项目名。

在没有现有配置的新目录生成随机数据库口令。以下命令开启禁止覆盖模式，遇到已有的 `.env` 会停止。

```bash
(
  set -eC
  umask 077
  {
    printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 32)"
    printf 'ATLAS_DB_PASSWORD=%s\n' "$(openssl rand -hex 32)"
    grep -Ev '^(POSTGRES_PASSWORD|ATLAS_DB_PASSWORD)=' .env.example
  } > .env
)
chmod 600 .env
docker compose config --quiet
```

第一次启动前，按部署方式调整 `.env`。

- **正式环境**保留 `ATLAS_SECURE_COOKIE=1`。让同机 HTTPS 代理转发页面、`/api/` 和 `/health` 到回环地址，保留原始 Host，覆盖来自客户端的代理头。将 `ATLAS_ORIGINS` 设为浏览器实际访问的 HTTPS 来源，包括非默认端口，不带路径。流式响应关闭代理缓冲，按业务上限设置请求体和读超时。为大文件预览保留 Range 请求头。限制外部对健康检查及运维接口的访问。
- **仅本机 HTTP 演示**可在当前隔离目录设置 `ATLAS_SECURE_COOKIE=0` 和 `ATLAS_ORIGINS=http://127.0.0.1:8621`。如果更改宿主端口，请同步修改来源和文中的检查地址。切换回正式环境前恢复 HTTPS 与 Secure Cookie。
- **业务供应商配置**放在权限为 600 的 `runtime.env`，每行一个 `KEY=value`。仅填写本仓功能文档要求的变量。部署时检查该文件是否存在，Compose 默认允许缺省。不要把数据库管理员口令写入此文件。

```bash
docker compose up -d --build --wait --wait-timeout 180
docker compose ps
curl --fail --silent --show-error http://127.0.0.1:8621/health
docker compose exec -T db psql -X -U postgres -d atlas -c \
  "SELECT extversion FROM pg_extension WHERE extname='vector';"
```

空数据库卷启动时执行 `compose.yaml` 的 `init-database`，安装向量扩展，创建无超级用户、建库或创建角色权限的 `atlas_app`，仅允许连接当前库并在 public 下使用和创建对象。数据库健康检查用业务角色经 TCP 验证扩展，成功后应用再启动。应用以 UID 10001 运行，根文件系统只读，上传和持久文件写入 `/data`，临时文件写入 512 MiB 的 `/tmp`。大型处理任务需要提前估算峰值或调整挂载。

`ATLAS_BOOTSTRAP_SCHEMA=1` 允许首次启动按 ORM 元数据创建缺失的表。它不能完成既有字段变更、数据回填或回滚。采用独立迁移流程时，完成建表、授权与验证后将其设为 0。需要限制建表权时，由管理员在验证所有相关功能后收回业务角色的 schema CREATE 权限。既有表的所有者仍拥有相应对象权限，严格的读写隔离需另设对象所有者和迁移角色。

## 2. 初始化账号

系统没有默认登录口令。以下两种方式按环境择一执行。口令通过临时环境变量传入，不放入命令行参数、镜像或项目配置。口令长度须在 12 至 512 个字符之间，使用随机且唯一的值并交由凭据管理系统保管。

### 正式账号

```bash
(
  set -e
  read -rsp '请输入管理员初始口令：' ATLAS_PASSWORD
  printf '\n'
  export ATLAS_PASSWORD
  docker compose exec -T -e ATLAS_PASSWORD app python -m app.bootstrap \
    --username ops-admin --role admin --shop shop-a --name 管理员
)
```

用新账号从浏览器登录，检查 `GET /api/auth/me` 的角色和店铺，退出后再次请求应返回 401。不同店铺分别创建独立账号，按职责分配最低必要角色。重置口令时在创建命令末尾加上 `--reset-password`，必须沿用原用户名、角色和店铺。重置成功后该账号已有会话全部撤销。生产环境不要执行演示数据命令。

### 隔离演示环境

只有全新演示卷且外部调用已禁用时才使用以下命令。它会初始化 A、B 两店、演示账号和本仓合成数据。

```bash
(
  set -e
  read -rsp '请输入仅用于本次演示的口令：' ATLAS_SEED_PASSWORD
  printf '\n'
  export ATLAS_SEED_PASSWORD
  docker compose exec -T -e ATLAS_SEED_PASSWORD app python -m app.bootstrap --seed
)
```

分别使用 `admin-a` 和 `admin-b` 检查两家店的可见数据，确认无法跨店读取或修改。外部模型、素材服务等业务依赖需按本仓说明单独配置。健康检查成功只表示基础接口可用，不能替代独立的业务验收。

## 3. 运行配置与凭据轮换

| 配置项 | 生效范围与维护方式 |
| --- | --- |
| `POSTGRES_PASSWORD` | 首次建库时设置数据库管理员口令。仅数据库容器使用。 |
| `ATLAS_DB_PASSWORD` | 业务账号的独立十六进制随机口令。Compose 据此构造 `DATABASE_URL`，勿直接插入特殊字符。 |
| `DATABASE_URL` | 容器内连接 `postgresql+psycopg://atlas_app:…@db:5432/atlas`。本机开发直连时另行注入。使用外部托管数据库时需同步调整 Compose 依赖、TLS、备份、扩展和角色授权。 |
| `ATLAS_DATA_DIR` | 容器固定为 `/data`，与持久卷一致。 |
| `ATLAS_ORIGINS` | 允许的浏览器来源。使用确切的协议、域名与端口，多项用英文逗号分隔。 |
| `ATLAS_PEERS_JSON` | 出站目标按服务及店铺绑定 URL 与令牌。默认空对象。 |
| `ATLAS_SERVICES_JSON` | 入站服务令牌绑定调用方及店铺。默认空列表。 |
| `ATLAS_RUNTIME_ENV_FILE` | 业务专用变量文件的路径，默认 `./runtime.env`。Compose 中显式指定的环境变量优先。 |

例如，让商品顾问仅代表 A 店访问素材库。以下是**两个不同仓库**的配置片段，令牌占位符必须在部署前替换为同一个随机值，建议 `openssl rand -hex 32`。URL 需能从调用方容器解析和访问。独立仓库默认不共用 Docker DNS，容器内的 localhost 只代表自身。

出站调用方的 `.env` 写入

```dotenv
ATLAS_PEERS_JSON='{"atlas-assets":{"shop-a":{"url":"https://assets.example.invalid","token":"<替换为随机服务令牌>"}}}'
```

入站接收方的 `.env` 写入

```dotenv
ATLAS_SERVICES_JSON='[{"name":"atlas-advisor","shop_id":"shop-a","token":"<替换为随机服务令牌>"}]'
```

每个调用方、目标和店铺组合使用独立令牌。轮换时先在接收方短期并列登记新旧令牌，再更新调用方，实际验证后撤销旧令牌。每次变更后执行 `docker compose config --quiet` 和 `docker compose up -d --no-deps --force-recreate --wait app`。普通 restart 不会重读配置。

数据库卷已经初始化时，单独更改 `.env` 不会修改数据库内的凭据。先完成备份，在维护窗口停止应用，通过本地套接字交互修改对应角色的口令，然后把同一新口令写回受保护的配置。

```bash
docker compose stop app
docker compose exec db psql -X -U postgres -d atlas
# 在 psql 内执行以下命令，按提示输入新口令
# \password atlas_app
# 如需轮换管理员口令，再执行 \password postgres
# \q
# 此时用安全编辑器更新 .env，再启动服务
docker compose config --quiet
docker compose up -d --force-recreate --wait --wait-timeout 180
```

保留当前凭据的安全恢复路径，确认数据库健康和应用登录后再销毁旧凭据。不要把 `docker compose config` 的完整输出、`docker inspect` 的环境变量、请求正文或授权头写入工单。具备宿主 Docker 权限的人可读取容器环境变量，应将该权限限定给运维人员。正式环境可由密钥托管系统在部署时写入受限临时配置。

## 4. 一致性备份

在低峰期通知用户进入维护窗口，暂停所有外部写入者和定时任务。示例先停止应用，等待在途事务结束，再对同一时间窗口内的数据库及文件卷做备份。不要依赖对运行中的 PostgreSQL 数据目录直接打包。

```bash
(
  set -euo pipefail
  umask 077
  backup="$HOME/atlas-backups/$(basename "$PWD")/$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir -p "$(dirname "$backup")"
  mkdir "$backup"
  docker compose stop app
  trap 'docker compose start app' EXIT
  docker compose exec -T db pg_dump -U postgres -d atlas -Fc > "$backup/atlas.dump"
  docker compose exec -T db pg_restore --list < "$backup/atlas.dump" > "$backup/catalog.txt"
  docker compose run --rm -T --no-deps --entrypoint tar app -czf - -C /data . > "$backup/files.tar.gz"
  tar -tzf "$backup/files.tar.gz" > /dev/null
  docker compose images > "$backup/images.txt"
  git rev-parse HEAD > "$backup/revision.txt"
  (cd "$backup" && sha256sum atlas.dump files.tar.gz > SHA256SUMS)
  printf '备份目录为 %s\n' "$backup"
)
docker compose ps
```

确认应用健康后恢复外部写入。上面的导出包含业务账号摘要、会话数据及上传文件。将备份加密后复制到独立存储并限制访问，按业务恢复点目标设定周期和保留期。配置及令牌独立托管，记录对应的配置版本。单库逻辑备份不包含集群角色，恢复时由本仓初始化脚本创建所需角色。需要恢复到任意时间点时还要另配物理基线备份与 WAL 归档。

## 5. 在独立卷演练恢复

选用与备份匹配的代码版本、数据库主版本及向量扩展版本。先确认来源可信，指定备份目录，并确认演练端口 18999 未占用。演练时关闭跨服务凭证、供应商配置和外部任务调度，必要时在主机防火墙禁止出站，避免恢复出的任务误发请求。

```bash
export BACKUP="$HOME/atlas-backups/当前仓库名/备份时间"
(
  set -euo pipefail
  (cd "$BACKUP" && sha256sum -c SHA256SUMS)
  export COMPOSE_PROJECT_NAME="restore-$(date -u +%Y%m%d%H%M%S)-$RANDOM"
  export ATLAS_PORT=18999 ATLAS_BOOTSTRAP_SCHEMA=0
  export ATLAS_PEERS_JSON='{}' ATLAS_SERVICES_JSON='[]'
  export ATLAS_RUNTIME_ENV_FILE="./.disabled-$COMPOSE_PROJECT_NAME"
  export POSTGRES_PASSWORD="$(openssl rand -hex 32)"
  export ATLAS_DB_PASSWORD="$(openssl rand -hex 32)"
  printf '独立恢复项目为 %s\n' "$COMPOSE_PROJECT_NAME"
  docker compose build app
  docker compose up -d --wait db
  docker compose exec -T db pg_restore -U postgres -d atlas \
    --exit-on-error --single-transaction < "$BACKUP/atlas.dump"
  docker compose run --rm -T --no-deps --entrypoint tar app \
    --no-same-owner --no-overwrite-dir -xzf - -C /data < "$BACKUP/files.tar.gz"
  docker compose up -d --wait --wait-timeout 180 app
  curl --fail --silent --show-error http://127.0.0.1:18999/health
  docker compose exec -T db psql -X -U postgres -d atlas -c \
    'SELECT shop_id, count(*) FROM atlas_accounts GROUP BY shop_id;'
  docker compose exec -T app du -sh /data
  # 演练结束后停止独立应用，数据库和卷留给人工复核。
  docker compose stop
)
```

演练命令只使用一次性数据库口令，子 Shell 结束后父进程不会保留口令，但恢复卷内的数据库仍接受该口令。需要保留恢复实例持续验证时，先在独立目录用受控的独立配置保存新口令，替换上述两行口令生成命令，并沿用记录的恢复项目名。核对表行数、店铺归属、典型记录、上传文件校验值、登录和核心业务，再记录恢复耗时、版本及证据。确认不再需要演练数据后，按恢复项目名精确清理对应资源。不要对生产项目执行带卷删除参数的清理命令。

真实灾难恢复时，先隔离故障实例并冻结旧写入口。在新项目完成恢复与验证，按需使旧会话失效，核对待执行任务及外部状态，恢复受控的业务凭据后再切换代理流量。旧卷保留到回滚窗口结束。

## 6. 更新、回退与停机

1. 记录当前 Git 提交、镜像 ID、依赖版本和数据库扩展版本，确保可以取回旧镜像。审阅发布差异与迁移步骤，在独立恢复副本先验证升级。
2. 使用 `docker compose build --pull app` 预先构建，执行一致性备份并检查校验文件。需要迁移时保持维护状态，暂停写入，依次执行版本说明中的迁移和数据核对。不要依赖自动建表修改旧字段。
3. 使用 `docker compose up -d --no-deps --wait --wait-timeout 180 app` 更新应用。检查首页、登录、权限、至少一条本仓业务路径及外部服务调用。冒烟检查通过后再开放写流量。
4. 仅应用问题且数据库向后兼容时，切回已验证的旧镜像和匹配配置。存在不兼容迁移时，优先在新卷恢复备份，并核对切换后新增数据的处理方案。不可直接用旧程序写入未知的新结构。
5. PostgreSQL 大版本升级需另行演练 pg_upgrade 或逻辑导出导入。不得用更高主版本的镜像直接挂载旧数据目录。可变镜像标签在不同时间可能指向不同构建，正式发布应记录并固定通过验证的镜像摘要。
6. 常规停机先 `docker compose stop app`，再 `docker compose stop db`。应用接收 SIGTERM 后有 35 秒供 Uvicorn 排空请求，Compose 在 45 秒后强制终止。数据库宽限期为 60 秒。长时间处理任务应在停机前单独排空或确认支持恢复。

## 7. 监控与排错

```bash
docker compose ps
docker compose logs --since 15m --tail 150 app db
docker stats --no-stream "$(docker compose ps -q app)" "$(docker compose ps -q db)"
docker compose exec -T app df -h /data /tmp
docker compose exec -T db psql -X -U postgres -d atlas -c \
  "SELECT state, count(*) FROM pg_stat_activity WHERE datname='atlas' GROUP BY state;"
docker compose exec -T db psql -X -U postgres -d atlas -c \
  "SELECT pg_size_pretty(pg_database_size('atlas'));"
```

在外部监控系统定期检查 HTTPS 首页、健康接口、业务错误率、响应分位数、数据库连接余量、卷和临时目录空间、容器重启次数以及最近成功备份时间。按本仓负载设告警阈值。日志默认每容器最多保留 5 份、每份 10 MiB。需要长期保存的审计记录应脱敏后集中管理。Docker 将不健康的容器标记为 unhealthy，单靠重启策略不会自动修复仍在运行的异常进程。

| 现象 | 优先检查 |
| --- | --- |
| 配置校验失败 | 确认是 Compose 插件 2.24+，两项口令非空，端口为数字，JSON 使用完整单引号包裹。 |
| DB 长期不健康 | 检查数据库日志、卷容量、vector 扩展和业务账号密码。旧卷不会重跑初始化 SQL。先备份再修复，禁止直接删卷重试。 |
| 应用启动报表或列缺失 | 确认当前项目名、数据库版本、建表开关和迁移状态。先对照发布版本，再执行经验证的升级步骤。 |
| 首页 404 或浏览器加载旧资源 | 确认执行过前端构建并复制了 web/dist，检查代理缓存与静态文件路径，重新构建当前提交。 |
| 登录后仍返回 401 或操作返回 403 | 核对 Secure Cookie、HTTPS、Host、来源白名单、账号启用状态、角色及店铺。不要关闭身份验证绕过问题。 |
| 关联服务返回 503 | 核对目标服务名、店铺键、DNS、HTTPS 证书、双方令牌与网络策略。不要把服务令牌交给浏览器。 |
| 文件写入失败或媒体任务中断 | 检查 UID 10001 对卷的权限、磁盘余量、临时目录限制、代理上传上限与任务耗时。避免对所有用户开放写权限。 |
| 重启后似乎丢失数据 | 首先核对 Compose 项目名及挂载卷，排除误用了新建空卷。停止新写入并保留两份卷后再判断是否恢复。 |

CI 分别运行 Python 测试、TypeScript 检查与前端构建，再启动一次性数据库和应用，校验角色权限、页面、登录、退出和重建容器后的数据持久性。CI 的临时卷清理仅适用于独立托管运行器，不可复制到正式运维命令。
