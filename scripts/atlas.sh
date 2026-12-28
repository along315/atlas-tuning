#!/usr/bin/env bash
# 统一管理本仓的独立 Compose 栈。凭据只在权限受限的文件、管道和对应容器内流转。
set +x
set -Eeuo pipefail
umask 077
unset CDPATH
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

# 防止另外一个项目导出的 Compose 变量覆盖当前仓库的配置或把操作指向其他项目。
unset COMPOSE_FILE COMPOSE_PROFILES COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES COMPOSE_REMOVE_ORPHANS
unset POSTGRES_PASSWORD ATLAS_DB_PASSWORD ATLAS_PORT ATLAS_SECURE_COOKIE ATLAS_ORIGINS
unset ATLAS_BOOTSTRAP_SCHEMA ATLAS_RUNTIME_ENV_FILE ATLAS_PEERS_JSON ATLAS_SERVICES_JSON
unset ATLAS_LLM_MODE ATLAS_LLM_MODEL OLLAMA_HOST ATLAS_LLM_APPKEY ATLAS_LLM_BASE_URL
unset ATLAS_PASSWORD ATLAS_SEED_PASSWORD ATLAS_INSTANCE_ID FORWARDED_ALLOW_IPS ATLAS_MODELS_DIR

# 显示命令用法。无参数，返回状态 0，标准输出不可写时返回非零。
usage() {
    cat <<'HELP'
在仓库根目录运行 scripts/atlas.sh 命令 [选项]
  init [--production https://域名] [--port 端口] [--mode cli|offline|appkey]
       [--ollama-host http://地址:11434] [--model 模型名] [--instance-id 实例标识]
  up [首次初始化选项]             构建并等待服务就绪，首次可用 --offline
  config                         仅校验配置，不展示密钥，不启动容器
  model-pull 模型名[:版本]          仅为本仓托管的 Ollama 准备一个额外的本地模型
  seed [--prompt|--password-stdin] 仅为全新本机演示库加载样本，默认生成临时口令文件
  admin 用户名 店铺 显示名 [--password-stdin]  创建管理员，默认隐藏输入
  account create 用户名 店铺 角色 显示名 [--password-stdin]  创建独立岗位账号
  account reset 用户名 店铺 角色 [--password-stdin]           重置口令并撤销会话
  account disable|enable|revoke 用户名 店铺 角色             停用、启用或撤销全部会话
  status | logs [app|db|ollama]  查看容器或最近的日志
  backup                         暂停正在运行的应用，备份数据库与文件卷
  restore 备份目录 restore-新项目名  仅恢复到新卷，不自动启动业务
  test                           构建前端并在独立容器运行后端测试
  down                           停机并保留所有数据卷
HELP
}

# 输出错误并结束执行。参数为一条不含凭据的字符串，退出码 1，不抛其他异常。
fail() {
    printf '操作中止。%s\n' "$1" >&2
    exit 1
}

# 核对私有文件。参数为文件路径字符串，成功返回 0，权限、所有者或类型异常时退出。
check_secret() {
    [[ -f $1 && ! -L $1 && -O $1 && $(stat -c %a -- "$1") == 600 ]] ||
        fail "$1 必须为当前用户持有的普通文件，权限须为 600。"
}

# 保证临时文件和备份目录不经符号链接转向其他位置。参数为相对目录字符串，成功返回 0，失败时退出。
private_directory() {
    if [[ ! -e $1 && ! -L $1 ]]; then mkdir -m 700 -- "$1"; fi
    [[ -d $1 && ! -L $1 && -O $1 && $(stat -c %a -- "$1") == 700 ]] ||
        fail "$1 必须是当前用户持有的独立目录，权限须为 700。"
}

# 生成基础配置。参数为项目名、宿主端口、安全标记、来源、业务配置路径和建表标记字符串。
# 向标准输出返回配置，由调用方重定向到受限文件，随机源或写入失败时退出。
write_env() {
    local db_admin db_app
    db_admin=$(openssl rand -hex 32)
    db_app=$(openssl rand -hex 32)
    [[ $db_admin =~ ^[a-f0-9]{64}$ && $db_app =~ ^[a-f0-9]{64}$ && $db_admin != "$db_app" ]] ||
        fail '数据库随机口令生成失败。'
    cat <<ENV
COMPOSE_PROJECT_NAME=$1
POSTGRES_PASSWORD=$db_admin
ATLAS_DB_PASSWORD=$db_app
ATLAS_PORT=$2
ATLAS_SECURE_COOKIE=$3
ATLAS_ORIGINS=$4
ATLAS_BOOTSTRAP_SCHEMA=$6
ATLAS_PEERS_JSON='{}'
ATLAS_SERVICES_JSON='[]'
ATLAS_RUNTIME_ENV_FILE=$5
ENV
}

# 初始化当前仓库。参数为可选的模式、模型、地址、生产来源及端口字符串，成功返回 0。
# 非法选项、文件冲突或不安全的地址会中止，绝不通过执行配置文件读取参数。
initialize() {
    local mode=cli model=qwen2.5:3b host=http://ollama:11434 secure=0 origin='' port suffix instance=''
    port=$(sed -n 's/^ATLAS_PORT=\([0-9]*\)$/\1/p' .env.example)
    while (($#)); do
        case $1 in
            --offline) mode=offline; shift; continue ;;
            --mode|--model|--ollama-host|--production|--port|--instance-id)
                (($# >= 2)) && [[ -n $2 ]] || fail '初始化选项缺少参数。' ;;
            *) fail '未知初始化选项，请查看 help。' ;;
        esac
        case $1 in
            --mode) mode=$2 ;;
            --model) model=$2 ;;
            --ollama-host) host=$2 ;;
            --production) secure=1; origin=$2 ;;
            --port) port=$2 ;;
            --instance-id) instance=$2 ;;
        esac
        shift 2
    done
    [[ -z $instance || $instance =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}$ ]] || fail '实例标识须以字母或数字开头，最长 96 位。'
    [[ $mode =~ ^(cli|appkey|offline)$ ]] || fail '模式可选 cli、appkey 或 offline。'
    [[ $model =~ ^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,126}(:[a-zA-Z0-9._-]{1,64})?$ ]] || fail '模型名格式错误。'
    [[ $host =~ ^https?://[a-zA-Z0-9._-]+(:[0-9]{1,5})?$ ]] || fail 'Ollama 地址需为不含凭据和路径的 HTTP(S) 来源。'
    [[ $port =~ ^[1-9][0-9]{0,4}$ ]] && ((port <= 65535)) || fail '请指定 1 至 65535 的宿主端口。'
    if ((secure)); then
        [[ $origin =~ ^https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?$ ]] || fail '生产来源须为不带路径的 HTTPS 来源。'
    else
        origin="http://127.0.0.1:$port"
    fi
    # 先检查两个目标，避免其中一个是链接时仍在旁边创建另一份不配套的配置。
    local file
    for file in .env runtime.env; do
        [[ ! -L $file && ( ! -e $file || -f $file ) ]] || fail "$file 不能是链接或特殊文件。"
    done
    # 两份文件必须属于同一次初始化。单独重建任何一份都可能让既有卷使用错误的运行档位或口令。
    if [[ -e .env && ! -e runtime.env || ! -e .env && -e runtime.env ]]; then
        fail '现有配置不完整，请从同一份安全备份恢复缺失的 .env 或 runtime.env。'
    fi
    if [[ -e .env && -n $instance ]]; then
        [[ $(sed -n 's/^ATLAS_INSTANCE_ID=//p' .env) == "$instance" ]] ||
            fail '已有实例标识与指定值不一致，请勿覆盖已有部署。'
    fi
    # 显式请求生产部署时不得悄悄沿用本机 HTTP 配置。
    if ((secure)) && [[ -e .env ]]; then
        [[ $(sed -n 's/^ATLAS_ENV=//p' runtime.env) == production &&
            $(sed -n 's/^ATLAS_SECURE_COOKIE=//p' .env) == 1 &&
            $(sed -n 's/^ATLAS_ORIGINS=//p' .env) == "$origin" ]] ||
            fail '已有部署与指定生产来源不一致，未改动配置。请为生产使用全新目录。'
    fi
    if [[ ! -e .env ]]; then
        # 随机后缀使同一仓库的多个独立副本也不会误用原部署的数据卷。
        suffix=$(openssl rand -hex 6)
        write_env "$product-$suffix" "$port" "$secure" "$origin" ./runtime.env 1 > "$scratch/base"
        if [[ -n $instance ]]; then printf 'ATLAS_INSTANCE_ID=%s\n' "$instance" >> "$scratch/base"; fi
        ln -T -- "$scratch/base" .env
        printf '已生成 .env，项目为 %s-%s。\n' "$product" "$suffix"
    else
        printf '保留已有 .env，初始化参数不会改写它。\n'
    fi
    if [[ ! -e runtime.env ]]; then
        cat > "$scratch/runtime" <<ENV
# 仅本机保存。密钥通过安全编辑器写入，含特殊字符的值用单引号包裹。
ATLAS_ENV=$(if ((secure)); then printf production; else printf development; fi)
ATLAS_ALLOW_HTTP_PEERS=$(if ((secure)); then printf 0; else printf 1; fi)
# 仅信任真正的入口代理地址。部署代理后按实际网络修改，禁止使用通配符。
FORWARDED_ALLOW_IPS=127.0.0.1
ATLAS_LLM_MODE=$mode
ATLAS_LLM_MODEL=$model
OLLAMA_HOST=$host
ATLAS_LLM_BASE_URL=
ATLAS_LLM_APPKEY=
ENV
        ln -T -- "$scratch/runtime" runtime.env
        printf '已生成 runtime.env，模型模式为 %s。\n' "$mode"
    else
        printf '保留已有 runtime.env，模型参数以文件内容为准。\n'
    fi
}

# 将任意个字符串参数逐个传给本仓 Compose。返回对应命令状态，Docker 故障由调用方处理。
compose() {
    local -a layers=(-f compose.yaml -f compose.cli.yaml)
    # 缺省不挂载任何宿主目录。恢复时只加载目标栈设置，不能继承原部署的私有权重。
    if [[ $env_file == .env ]] && { [[ -e models || -L models ]] || grep -Eq '^[[:space:]]*ATLAS_MODELS_DIR=' "$env_file"; }; then
        [[ -f compose.models.yaml && ! -L compose.models.yaml ]] || fail '本机模型配置缺少 compose.models.yaml。'
        layers+=(-f compose.models.yaml)
    fi
    docker compose --env-file "$env_file" -p "$project" "${layers[@]}" --profile cli "$@"
}

# 读取 Compose 解析后的实际参数。无参数，仅返回经过白名单校验的非敏感字段。
# 配置无效或可能误连其他环境时退出，原始配置、AppKey 和完整连接串不会输出到终端。
resolve_settings() {
    compose config --format json 2>/dev/null | python3 - "$action" 3<&0 <<'PY'
import ipaddress, json, os, re, sys
from pathlib import Path
from urllib.parse import urlsplit

try:
    with os.fdopen(3) as stream:
        config = json.load(stream)
except ValueError:
    sys.exit("Compose 解析失败，请检查插件版本及两个配置文件的格式。")
app = config["services"]["app"]
env = app["environment"]
for mount in app.get("volumes", []):
    if mount.get("target") != "/models":
        continue
    source = Path(mount["source"])
    resolved = source.resolve()
    project = Path.cwd().resolve()
    # 不接受指向仓库、项目祖先或凭据目录的宽泛挂载，且不能让 Docker 静默创建不存在的路径。
    if (mount.get("type") != "bind" or mount.get("read_only") is not True
            or mount.get("bind", {}).get("create_host_path") is True or not source.is_dir()
            or source.is_symlink() or resolved == project or resolved in project.parents
            or project in resolved.parents and resolved != project / "models"):
        sys.exit("本机权重请使用已有的 ./models 或独立的仓外模型目录，必须只读且不可为符号链接。")
db = config["services"]["db"]["environment"]
port = app["ports"][0]
if (len(app["ports"]) != 1 or port["host_ip"] != "127.0.0.1"
        or not str(port["published"]).isdigit()):
    sys.exit("应用只能通过单个回环端口发布。")
if ("POSTGRES_PASSWORD" in env or db["ATLAS_DB_PASSWORD"] == db["POSTGRES_PASSWORD"]
        or not re.fullmatch("[A-Fa-f0-9]+", db["ATLAS_DB_PASSWORD"])):
    sys.exit("请分离数据库口令，业务数据库口令须为十六进制，应用禁止接收管理员口令。")
if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", env.get("ATLAS_INSTANCE_ID") or ""):
    sys.exit("请检查 .env 的实例标识，留空时应能解析到当前 Compose 项目名。")
if env.get("ATLAS_PASSWORD") or env.get("ATLAS_SEED_PASSWORD"):
    sys.exit("禁止把账号口令保存到常驻容器环境，请通过一次性口令管道维护账号。")
try:
    forwarded = env.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
    proxies = [ipaddress.ip_network(value.strip()) for value in forwarded.split(",")] if forwarded else []
    if any(net.prefixlen == 0 or net.network_address.is_multicast for net in proxies):
        raise ValueError
except ValueError:
    sys.exit("请为 FORWARDED_ALLOW_IPS 设置明确的代理 IP 地址或受信网段。")
cookie = env.get("ATLAS_SECURE_COOKIE")
deployment = env.get("ATLAS_ENV")
if cookie == "1" and (deployment != "production" or env.get("ATLAS_ALLOW_HTTP_PEERS", "0") != "0"):
    sys.exit("HTTPS 部署需要 ATLAS_ENV=production 并关闭明文对端。")
if cookie == "0" and deployment not in ("development", "test"):
    sys.exit("本机 HTTP 部署须在 runtime.env 明确开发或测试环境。")
origins = env.get("ATLAS_ORIGINS", "").split(",")
if cookie == "0":
    if origins != ["http://127.0.0.1:" + str(port["published"])]:
        sys.exit("本机 HTTP 演示仅允许当前回环地址，请同步更新端口与来源。")
elif cookie != "1" or not all(re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?", value) for value in origins):
    sys.exit("生产模式须开启安全 Cookie，并配置完整的 HTTPS 来源。")
try:
    for origin in origins:
        if not urlsplit(origin).hostname or urlsplit(origin).port == 0:
            raise ValueError
    if env.get("ATLAS_BOOTSTRAP_SCHEMA") not in ("0", "1"):
        raise ValueError
except ValueError:
    sys.exit("来源主机、端口或建表配置不合法。")
mode = env.get("ATLAS_LLM_MODE", "")
model = env.get("ATLAS_LLM_MODEL", "")
host = env.get("OLLAMA_HOST", "")
if mode not in ("cli", "appkey", "offline"):
    sys.exit("请在 runtime.env 设置 ATLAS_LLM_MODE。")
if mode != "offline" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,126}(?::[A-Za-z0-9._-]{1,64})?", model or ""):
    sys.exit("请检查模型名。")
if mode == "cli" and model.lower().endswith((":cloud", "-cloud")):
    sys.exit("CLI 仅允许使用本地模型。")
if mode == "cli" and not re.fullmatch(r"https?://[a-zA-Z0-9._-]+(:[0-9]{1,5})?", host):
    sys.exit("请检查 OLLAMA_HOST，地址中禁止包含凭据。")
if mode == "appkey":
    base = env.get("ATLAS_LLM_BASE_URL") or ""
    try:
        url = urlsplit(base)
        local = url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
        if (not re.fullmatch(r"[!-~]{1,4096}", env.get("ATLAS_LLM_APPKEY") or "")
                or not re.fullmatch(r"[!-~]+", base) or not url.hostname or url.port == 0
                or url.username is not None or any(c in base for c in ("?", "#", "\\", "%"))
                or url.netloc.endswith(":") or not re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)*/v1/?", url.path)
                or (url.scheme != "https" and not local)):
            raise ValueError
    except ValueError:
        sys.exit("AppKey 模式需要以 /v1 结尾的 HTTPS 兼容地址和有效密钥，HTTP 仅限容器回环。")
try:
    peers = json.loads(env["ATLAS_PEERS_JSON"])
    services = json.loads(env["ATLAS_SERVICES_JSON"])
except ValueError:
    sys.exit("请检查跨服务配置的 JSON 格式。")
if not isinstance(peers, dict) or not isinstance(services, list):
    sys.exit("跨服务出站配置须为对象，入站配置须为数组。")
if sys.argv[1] == "seed" and (cookie != "0" or peers or services or mode == "appkey"):
    sys.exit("仅允许在未接入外部服务和 AppKey 的本机演示环境加载样本。")
print(mode, model if mode == "cli" else "-", int(host == "http://ollama:11434"), port["published"], cookie)
PY
}


# 检查配置文件并固定操作目标。无参数，成功返回 0，项目名或凭据文件异常时退出。
load_project() {
    check_secret .env
    check_secret runtime.env
    project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env)
    [[ $project =~ ^[a-z0-9][a-z0-9_-]{0,62}$ ]] || fail '请在 .env 单独设置明确的 COMPOSE_PROJECT_NAME。'
    [[ $project == "$product" || $project == "$product-"* ]] || fail '项目名与本仓产品不符，请检查是否误用了其他仓库的配置。'
    [[ $(sed -n 's/^ATLAS_RUNTIME_ENV_FILE=//p' .env) == ./runtime.env ]] ||
        fail '脚本固定使用仓库根目录的 ./runtime.env。'
    # 确保传给 Compose 的文件就是刚检查过的文件。
    export ATLAS_RUNTIME_ENV_FILE=./runtime.env
    # 供应商配置缺失不应妨碍排错与停机。仍须通过 Compose 语法和本仓目标检查。
    case $action in
        status|logs|down|backup)
            compose config --quiet 2>/dev/null || fail 'Compose 配置解析失败。'
            return ;;
    esac
    local settings configured_models
    if grep -Eq '^[[:space:]]*ATLAS_MODELS_DIR=' "$env_file"; then
        configured_models=$(sed -n 's/^[[:space:]]*ATLAS_MODELS_DIR=//p' "$env_file")
        [[ $configured_models == /* || $configured_models == ./models ]] ||
            fail 'ATLAS_MODELS_DIR 应使用未加引号的仓外绝对路径或 ./models。'
    fi
    settings=$(resolve_settings) || fail '配置校验未通过。'
    read -r mode model managed port secure <<< "$settings"
}

# 为本项目托管的 Ollama 准备一个命名模型。参数为模型名和可选标签组成的字符串。
# 仅执行固定的 show 与 pull 命令，成功返回 0，非托管模式、模型名错误和拉取失败时退出。
pull_model() {
    (($# == 1)) || fail 'model-pull 仅接受一个模型名称。'
    local target=$1
    [[ $mode == cli && $managed == 1 ]] || fail 'model-pull 只支持本仓托管的 Ollama，其他模式请由模型服务方管理。'
    [[ $target =~ ^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,126}(:[a-zA-Z0-9._-]{1,64})?$ &&
        $target != */ && $target != *..* && $target != *//* && $target != */:* &&
        ${target,,} != *:cloud && ${target,,} != *-cloud ]] || fail '模型名或标签不合法，仅限本地可执行的模型。'
    compose up -d --wait --wait-timeout 180 ollama
    if ! compose exec -T ollama ollama show "$target" >/dev/null 2>&1; then
        compose exec -T ollama ollama pull "$target"
        compose exec -T ollama ollama show "$target" >/dev/null ||
            fail '下载后未确认本地模型，请核对模型服务。'
    fi
    printf '本仓托管服务已确认模型 %s，未更改文本主模型或业务配置。\n' "$target"
}

# 启动依赖并等待健康检查。无参数，成功返回 0，构建、模型检查或服务就绪失败时退出。
start_stack() {
    if [[ $mode == cli && $managed == 1 ]]; then
        compose up -d --wait --wait-timeout 180 ollama
        # 缓存命中直接复用，避免普通重启刷新同名模型或要求再次联网。
        if ! compose exec -T ollama ollama show "$model" >/dev/null 2>&1; then
            compose exec -T ollama ollama pull "$model"
        fi
    else
        # 切换模式时仅停止本项目原有模型容器，保留缓存，不向外部实例发送管理命令。
        local running
        running=$(compose ps --status running -q ollama)
        if [[ -n $running ]]; then compose stop ollama; fi
    fi
    compose up -d --build --wait --wait-timeout 180 app
    compose exec -T app python -m app.schema_check
    if [[ $mode == cli ]]; then
        compose exec -T app ollama show "$model" >/dev/null ||
            fail '应用内的 CLI 无法读取模型，请检查容器网络、服务地址及模型名。'
    fi
    printf '项目 %s 已就绪，模型配置为 %s。\n' "$project" "$mode"
    if [[ $secure == 0 ]]; then
        printf '浏览器入口为 http://127.0.0.1:%s/ 。\n' "$port"
    else
        printf '请由 HTTPS 代理转发到 127.0.0.1:%s，使用配置的 HTTPS 来源登录。\n' "$port"
    fi
}

# 从终端或管道读取一次性口令。参数为输入方式字符串，结果写入调用方的局部变量 password。
# 成功返回 0，输入中断、空口令或不符合长度限制时退出，不接受命令行口令。
read_password() {
    case $1 in
        --prompt)
            [[ -t 0 ]] || fail '请从交互终端输入口令，自动化场景请显式使用 --password-stdin。'
            IFS= read -rs -p '请输入 12 至 512 字符的口令：' password || fail '口令输入中断。'
            printf '\n' >&2 ;;
        --password-stdin)
            [[ ! -t 0 ]] || fail '标准输入须来自管道或受保护的文件。'
            IFS= read -r password || [[ -n $password ]] || fail '未读到口令。' ;;
        *) fail '请使用 --prompt 或 --password-stdin。' ;;
    esac
    ((${#password} >= 12 && ${#password} <= 512)) || fail '口令必须为 12 至 512 个字符。'
}

# 加载演示样本。参数为可选的输入方式字符串，成功返回 0，已有数据或数据库异常时退出。
# 通过标准输入传递口令，命令行和 Compose 配置中都不包含该值。
seed_demo() {
    local password='' secret_file='' program
    (($# <= 1)) || fail 'seed 只接受一个口令输入选项。'
    if (($#)); then
        read_password "$1"
    else
        secret_file=$(mktemp .atlas/seed-password.XXXXXXXX)
        openssl rand -hex 24 > "$secret_file"
        check_secret "$secret_file"
        IFS= read -r password < "$secret_file"
    fi
    program=$(cat <<'PY'
import json, os, sys
from sqlalchemy import event, inspect
from app import bootstrap
from app.core import Base, PRODUCT, SessionLocal, engine

# 在实际容器中复核模式，避免仅编辑宿主文件就绕过已运行的生产环境限制。
if (os.getenv("ATLAS_ENV") not in ("development", "test") or os.getenv("ATLAS_SECURE_COOKIE") != "0"
        or os.getenv("ATLAS_LLM_MODE") not in ("cli", "offline")
        or json.loads(os.environ["ATLAS_PEERS_JSON"]) or json.loads(os.environ["ATLAS_SERVICES_JSON"])
        or engine.url.get_backend_name() != "postgresql" or engine.url.host != "db"
        or engine.url.database != "atlas" or PRODUCT != sys.argv[1]):
    sys.exit("运行中的服务不符合本机演示环境要求，请核对目标和配置。")
if not set(Base.metadata.tables).issubset(inspect(engine).get_table_names(schema="public")):
    sys.exit("业务结构尚未准备好，请先确认应用建表成功。")

@event.listens_for(SessionLocal, "after_begin", once=True)
def guard_empty(session, transaction, connection):
    """在首次业务事务内锁定并检查空库。参数为 Session、SessionTransaction 和 Connection。
    无返回值，已有行时抛 SystemExit，锁超时或查询失败时抛数据库异常并回滚。
    """
    connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
    # 锁阻止并发写入，允许普通读取和健康探针继续工作。直到初始化提交才会释放。
    tables = sorted(inspect(connection).get_table_names(schema="public"))
    if "atlas_accounts" not in tables:
        raise SystemExit("缺少账号表，已拒绝导入。")
    for table in tables:
        # 工作室启动即记录 LangGraph 的结构版本。检查点和全部业务表仍须为空。
        if PRODUCT == "atlas-studio" and table == "checkpoint_migrations":
            continue
        name = "public." + connection.dialect.identifier_preparer.quote_identifier(table)
        connection.exec_driver_sql(f"LOCK TABLE {name} IN SHARE ROW EXCLUSIVE MODE")
        if connection.exec_driver_sql(f"SELECT 1 FROM {name} LIMIT 1").first():
            raise SystemExit("已有账号或业务数据，拒绝导入。请使用全新独立的演示环境。")

os.environ["ATLAS_SEED_PASSWORD"] = sys.stdin.readline().rstrip("\n")
sys.argv = ["app.bootstrap", "--seed"]
try:
    bootstrap.main()
except Exception as error:
    sys.exit("演示初始化失败，错误类型为 " + type(error).__name__)
PY
)
    if ! printf '%s\n' "$password" | compose exec -T app python -c "$program" "$product"; then
        [[ -z $secret_file ]] || printf '如连接中断，请先核实初始化结果。临时口令文件为 %s。\n' "$secret_file" >&2
        fail '演示初始化未确认成功。'
    fi
    printf '已初始化 A、B 店合成样本，管理员账号为 admin-a 和 admin-b。\n'
    if [[ -n $secret_file ]]; then
        printf '临时口令文件为 %s，请安全取用，转存后删除。\n' "$secret_file"
    fi
}

# 创建管理员。参数依次为账号、店铺、显示名称和可选口令输入方式字符串。
# 成功返回 0，参数错误、账号冲突或数据库写入失败时退出，不允许重置已有账号。
create_admin() {
    local password=''
    (($# == 3 || $# == 4)) || fail '用法为 admin 用户名 店铺 显示名 [--password-stdin]。'
    [[ $1 =~ ^[a-zA-Z0-9._@-]{1,100}$ && $2 =~ ^[a-zA-Z0-9_-]{1,100}$ && -n $3 ]] ||
        fail '用户名、店铺标识或显示名无效。'
    read_password "${4:---prompt}"
    printf '%s\n' "$password" | compose exec -T app sh -ec '
        IFS= read -r ATLAS_PASSWORD
        export ATLAS_PASSWORD
        exec python -m app.bootstrap --role=admin --username="$1" --shop="$2" --name="$3"
    ' atlas-admin "$1" "$2" "$3"
    printf '管理员已创建，请经当前部署入口核验店铺与权限。\n'
}

# 维护指定店铺的账号。参数为动作、用户名、店铺、原角色、可选显示名和口令输入方式。
# 成功返回 0，角色或店铺不符、账号冲突、停用最后一名管理员时返回非零。
manage_account() {
    (($# >= 4)) || fail '用法为 account 操作 用户名 店铺 角色 [显示名] [--password-stdin]。'
    local task=$1 user=$2 shop=$3 role=$4 password=''
    shift 4
    [[ $user =~ ^[a-zA-Z0-9._@-]{1,100}$ && $shop =~ ^[a-zA-Z0-9_-]{1,100}$ ]] ||
        fail '账号或店铺标识不合法。'
    [[ $role =~ ^(admin|operator|reviewer|agent|visitor)$ ]] || fail '角色无效。'
    local -a args=("--username=$user" "--shop=$shop" "--role=$role")
    case $task in
        create)
            (($# == 1 || $# == 2)) && [[ -n $1 ]] || fail '创建账号需要显示名及可选的口令输入方式。'
            args+=("--name=$1")
            shift ;;
        reset)
            (($# <= 1)) || fail '重置口令仅接受可选的口令输入方式。'
            args+=(--reset-password) ;;
        disable|enable|revoke)
            (($# == 0)) || fail '状态维护不接受显示名或口令。'
            compose exec -T app python -m app.bootstrap "${args[@]}" --manage="$task"
            printf '已更新账号状态并撤销原会话。\n'
            return ;;
        *) fail '账号操作应为 create、reset、disable、enable 或 revoke。' ;;
    esac
    read_password "${1:---prompt}"
    printf '%s\n' "$password" | compose exec -T app sh -ec '
        IFS= read -r ATLAS_PASSWORD
        export ATLAS_PASSWORD
        exec python -m app.bootstrap "$@"
    ' atlas-account "${args[@]}"
    printf '账号维护已完成，请使用本店账号重新验证。\n'
}

# 检查备份的归属、摘要和归档结构。参数为备份目录字符串，成功返回 0，内容异常时退出。
verify_backup() {
    local dir=$1 file
    [[ -d $dir && ! -L $dir ]] || fail '找不到普通备份目录。'
    for file in PRODUCT atlas.dump files.tar.gz SHA256SUMS; do
        [[ -s $dir/$file && -f $dir/$file && ! -L $dir/$file ]] || fail '备份不完整或含链接。'
    done
    # 只校验固定成员，不把来自备份的清单当作待打开的任意文件列表。
    (cd -- "$dir" && sha256sum PRODUCT atlas.dump files.tar.gz | cmp -s - SHA256SUMS) ||
        fail '备份摘要校验失败。'
    [[ $(<"$dir/PRODUCT") == "$product" ]] || fail '备份来自其他产品，禁止跨仓恢复。'
    [[ $(head -c 5 -- "$dir/atlas.dump") == PGDMP ]] || fail '数据库备份并非 PostgreSQL 自定义归档。'
    tar -tzf "$dir/files.tar.gz" >/dev/null || fail '文件卷压缩包损坏。'
    # 备份阶段就拒绝恢复器不接受的条目，避免演练时才发现归档不能使用。
    python3 - "$dir/files.tar.gz" <<'PY'
import pathlib, sys, tarfile

with tarfile.open(sys.argv[1], "r|gz") as archive:
    for item in archive:
        path = pathlib.PurePosixPath(item.name)
        if path.is_absolute() or ".." in path.parts or not (item.isdir() or item.isfile()):
            sys.exit("文件卷仅允许相对路径的普通文件和目录。")
PY
}

# 备份同一维护窗口的数据库和文件。无参数，成功返回 0 并打印备份路径。
# 失败保留现场，仅原先运行的应用会在子进程退出时尝试恢复。
backup_stack() (
    local dir running owner
    # Compose run 会自动创建缺失的卷，备份时必须避免把新空卷误当成业务数据。
    owner=$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' "${project}_app_data")
    [[ $owner == "$project" ]] || fail '应用文件卷不属于当前部署。'
    private_directory backups
    dir=$(mktemp -d "backups/$project-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXXXX")
    running=$(compose ps --status running -q app)
    if [[ -n $running ]]; then
        compose stop app
        trap 'compose start app || { printf "应用重启失败，请检查 status 和 logs。\n" >&2; exit 1; }' EXIT
    fi
    # 数据库使用逻辑归档，避免直接复制运行中的 PostgreSQL 数据目录。
    compose exec -T db pg_dump -U postgres -d atlas -Fc > "$dir/atlas.dump"
    compose exec -T db pg_restore --list < "$dir/atlas.dump" >/dev/null
    compose run --rm -T --no-deps --entrypoint tar app -czf - -C /data . > "$dir/files.tar.gz"
    printf '%s\n' "$product" > "$dir/PRODUCT"
    (cd -- "$dir" && sha256sum PRODUCT atlas.dump files.tar.gz > SHA256SUMS)
    verify_backup "$dir"
    printf '已验证备份目录 %s，请加密后转存。\n' "$dir"
)

# 确认目标没有任何历史资源。参数为新项目名字符串，成功返回 0，命中或 Docker 查询失败时退出。
check_new_target() {
    local label="label=com.docker.compose.project=$1" existing volumes
    existing=$(docker container ls -aq --filter "$label")
    [[ -z $existing ]] || fail '恢复目标已有容器。'
    existing=$(docker network ls -q --filter "$label")
    [[ -z $existing ]] || fail '恢复目标已有网络。'
    existing=$(docker volume ls -q --filter "$label")
    [[ -z $existing ]] || fail '恢复目标已有数据卷。'
    # 未标记的同名卷也可能包含数据，不能只检查 Compose 标签。
    volumes=$(docker volume ls -q)
    if grep -Eq "^$1_(postgres_data|app_data|ollama_data)$" <<< "$volumes"; then
        fail '发现同名历史数据卷，拒绝恢复。'
    fi
}

# 在全新的项目恢复逻辑归档和文件。参数为备份目录、新项目名两个字符串。
# 成功返回 0，已有库、目标有数据、归档异常或恢复失败时退出，保留独立现场供检查。
restore_stack() (
    (($# == 2)) || fail '必须明确指定备份目录和 restore- 开头的新项目名。'
    local dir=$1 project=$2 state env_file count
    [[ $project =~ ^restore-[a-z0-9][a-z0-9-]{2,40}$ ]] || fail '目标须为 restore- 加 3 至 41 位小写字母、数字或连字符。'
    if [[ -f .env && ! -L .env ]] && grep -Fxq -- "COMPOSE_PROJECT_NAME=$project" .env; then
        fail '禁止将当前部署用作恢复目标。'
    fi
    [[ $dir == /* ]] || dir="$PWD/$dir"
    verify_backup "$dir"
    check_new_target "$project"
    private_directory .atlas/restores
    state=".atlas/restores/$project"
    # 原子占用本机目标名，连失败演练也不复用，避免并发恢复或覆盖旧凭据。
    mkdir -m 700 -- "$state" || fail '该恢复项目已有记录，请更换全新项目名。'
    env_file="$state/.env"
    printf 'ATLAS_LLM_MODE=offline\n' > "$state/runtime.env"
    write_env "$project" 18999 1 '' "./$state/runtime.env" 0 > "$env_file"
    compose config --quiet
    compose build app
    # 构建可能耗时较长，创建卷之前再次确认目标仍为空。
    check_new_target "$project"
    compose up -d --wait --wait-timeout 180 db
    trap 'compose stop db || { printf "请检查恢复库停机状态。\n" >&2; exit 1; }' EXIT
    count=$(compose exec -T db psql -X -v ON_ERROR_STOP=1 -U postgres -d atlas -Atqc \
        "SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema')")
    [[ $count == 0 ]] || fail '新库存在用户表，拒绝导入。'
    compose exec -T db pg_restore --list < "$dir/atlas.dump" >/dev/null
    # 先检查卷是否为空并限制归档成员类型。只提取普通文件和目录，拒绝链接与路径穿越。
    compose run --rm -T --no-deps --entrypoint python app -c '
import pathlib, sys, tarfile

root = pathlib.Path("/data")
if any(root.iterdir()):
    sys.exit("目标文件卷非空，拒绝恢复。")
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as archive:
    for item in archive:
        path = pathlib.PurePosixPath(item.name)
        if path.is_absolute() or ".." in path.parts or not (item.isdir() or item.isfile()):
            sys.exit("文件卷包含不安全的归档条目。")
        if item.isfile() and (root / path).exists():
            sys.exit("文件卷中存在重复路径。")
        archive.extract(item, root, filter="data")
' < "$dir/files.tar.gz"
    compose exec -T db pg_restore -U postgres -d atlas --exit-on-error --single-transaction < "$dir/atlas.dump"
    compose exec -T db psql -X -v ON_ERROR_STOP=1 -U postgres -d atlas -Atqc \
        'SELECT 1 FROM public.atlas_accounts LIMIT 1' >/dev/null
    # 备份中的浏览器会话不应在恢复副本复活，即使运维随后复用旧实例标识。
    compose exec -T db psql -X -v ON_ERROR_STOP=1 -U postgres -d atlas -1 -c \
        'DELETE FROM public.atlas_sessions; DELETE FROM public.atlas_login_rate;' >/dev/null
    printf '已恢复至 %s，独立配置在 %s。应用未启动，数据库将停止。\n' "$project" "$env_file"
)

# 构建经过前端检查的应用，再在无外网、无业务卷的临时容器运行 pytest。
# 无参数，返回测试退出码，构建、复制或 Docker 错误时退出，不读取部署凭据。
test_stack() {
    local context="$scratch/checks"
    mkdir -p "$context/tests"
    cp -- requirements*.txt pytest.ini "$context/"
    # 应用构建上下文默认排除测试。额外上下文只复制本仓测试源，排除缓存和本地密钥。
    find tests -type f -name '*.py' -exec cp --parents -- '{}' "$context/" \;
    {
        cat Dockerfile
        printf '\n'
        cat <<'BUILD'
FROM runtime AS atlas-checks
USER root
COPY --from=checks --chown=10001:10001 / /srv/atlas/
RUN python -m pip install --no-cache-dir -r requirements-dev.txt && python -m pip check
USER 10001:10001
BUILD
    } | docker buildx build --load --build-context "checks=$context" --target atlas-checks \
        --iidfile "$scratch/image" -f - .
    docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,nodev,mode=1777 \
        -e ATLAS_LLM_MODE=offline -e ATLAS_DATA_DIR=/tmp/isolated -e HOME=/tmp \
        "$(<"$scratch/image")" python -m pytest -p no:cacheprovider -q
}

# 分发脚本命令。参数为命令名及相应字符串选项，返回所选操作状态，错误选项立即退出。
main() {
    action=${1:-help}
    if (($#)); then shift; fi
    case $action in
        help|-h|--help) usage; return ;;
        status|backup|config|test|down) (($# == 0)) || fail '该命令不接受额外参数。' ;;
        logs) (($# <= 1)) && [[ ${1:-app} =~ ^(app|db|ollama)$ ]] || fail '日志目标可选 app、db 或 ollama。' ;;
        up|init|seed|admin|account|model-pull|restore) ;;
        *) fail '未知命令，请查看 scripts/atlas.sh help。' ;;
    esac
    product=$(sed -n 's/^PRODUCT = "\(atlas-[a-z0-9-]*\)"$/\1/p' app/core.py)
    [[ $product =~ ^atlas-[a-z0-9-]+$ ]] || fail '未能核对本仓产品标识。'
    env_file=.env
    # 以本仓目录为锁，避免并行初始化、备份、重启或账号变更互相干扰。
    exec 9< .
    flock -n 9 || fail '本仓已有维护命令运行中。'
    private_directory .atlas
    scratch=$(mktemp -d .atlas/work.XXXXXXXX)
    trap 'rm -rf -- "$scratch"' EXIT
    case $action in
        init) initialize "$@"; return ;;
        restore) restore_stack "$@"; return ;;
        test) test_stack; return ;;
        up)
            if [[ ! -e .env && ! -e runtime.env ]]; then
                initialize "$@"
            elif (($#)); then
                fail '已有配置，首次初始化选项不会覆盖文件。请编辑配置后直接执行 up。'
            fi ;;
    esac
    load_project
    case $action in
        config) printf '配置通过，项目 %s，回环端口 %s，模型模式 %s。\n' "$project" "$port" "$mode" ;;
        up) start_stack ;;
        seed) seed_demo "$@" ;;
        admin) create_admin "$@" ;;
        account) manage_account "$@" ;;
        model-pull) pull_model "$@" ;;
        status) compose ps -a ;;
        logs) compose logs --since 15m --tail 150 "$@" ;;
        backup) backup_stack ;;
        down) compose down ;;
    esac
}

main "$@"
