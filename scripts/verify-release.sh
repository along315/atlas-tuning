#!/usr/bin/env bash
# 从当前工作树构建镜像。每次独占一次性数据库，不读取部署配置、不挂载业务卷。
set -Eeuo pipefail
set +x
unset CDPATH
umask 077
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
product="atlas-tuning"
version="versions/f-261228-atlas-tuning"
prior="7e201b5b7fd98b8a4fcbe8b2c56453aad89a223b"
mode=${1:-fresh}
[[ $# -le 1 && ( $mode == fresh || $mode == upgrade ) ]] || {
    echo "用法为 ./scripts/verify-release.sh [fresh|upgrade]" >&2
    exit 2
}
if [[ $mode == upgrade ]]; then
    # 从已记录的发布提交取结构。不能在缺少原始结构时悄悄改用当前版本。
    git cat-file -e "$prior:$version/ddl.sql" 2>/dev/null || {
        echo "缺少历史提交。请使用含完整历史的克隆或 Git 备份。" >&2
        exit 2
    }
fi
tag=$(openssl rand -hex 10)
project="check-$product-$tag"
tmp=$(mktemp -d)
network_id=''
db_id=''
image=''
# 清理本进程实际创建的临时资源。无参数，无返回值，清理失败时报告具体资源。
finish_check() {
    local status=$?
    trap - EXIT
    if [[ -n "$db_id" ]]; then docker rm -fv "$db_id" >/dev/null || echo "请复核临时数据库 $db_id" >&2; fi
    if [[ -n "$network_id" ]]; then docker network rm "$network_id" >/dev/null || echo "请复核临时网络 $network_id" >&2; fi
    if [[ -n "$image" ]]; then docker image rm "$image" >/dev/null || echo "请复核临时镜像 $image" >&2; fi
    rm -f -- "$tmp/db.env" "$tmp/app.env" "$tmp/base.sql"
    rmdir -- "$tmp"
    exit "$status"
}
trap finish_check EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ $mode == upgrade ]]; then
    git show "$prior:$version/ddl.sql" >"$tmp/base.sql"
else
    cp -- "$version/ddl.sql" "$tmp/base.sql"
fi
docker build --target runtime -t "$project:verify" .
image="$project:verify"
network_id=$(docker network create --internal "$project")
user_secret=$(openssl rand -hex 32)
cat >"$tmp/db.env" <<ENV
POSTGRES_PASSWORD=$(openssl rand -hex 32)
POSTGRES_DB=check_$tag
ATLAS_CHECK_PASSWORD=$user_secret
ENV
cat >"$tmp/app.env" <<ENV
DATABASE_URL=postgresql+psycopg://check_user:$user_secret@isolated-db:5432/check_$tag
ATLAS_VERIFY_RUN=$tag
ATLAS_ENV=production
ATLAS_SECURE_COOKIE=1
ATLAS_ALLOW_HTTP_PEERS=0
ATLAS_BOOTSTRAP_SCHEMA=0
ATLAS_ORIGINS=https://release.example.invalid
ATLAS_LLM_MODE=cli
OLLAMA_HOST=http://127.0.0.1:11434
ATLAS_LLM_MODEL=qwen2.5:3b
ENV
unset user_secret
db_id=$(docker run -d --name "$project-db" --network "$project" --network-alias isolated-db \
    --env-file "$tmp/db.env" --tmpfs /var/lib/postgresql/data:rw,size=768m \
    pgvector/pgvector:0.8.5-pg17)
# 初始化进程也会临时监听 Unix 套接字，等 TCP 正式就绪再使用真实角色建表。
for ((i=0;i<90;i++)); do
    if docker exec "$db_id" pg_isready -h 127.0.0.1 -U postgres -d "check_$tag" >/dev/null; then break; fi
    sleep 1
done
docker exec -i "$db_id" psql -qX -v ON_ERROR_STOP=1 -U postgres -d "check_$tag" <<'SQL'
\getenv app_password ATLAS_CHECK_PASSWORD
CREATE EXTENSION vector;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE ROLE check_user LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD :'app_password';
GRANT USAGE, CREATE ON SCHEMA public TO check_user;
SQL
# 以受限角色从标准输入执行受版本管理的脚本。无参数，返回 psql 退出码，SQL 出错时终止。
check_sql() {
    docker exec -i "$db_id" sh -ec 'PGPASSWORD="$ATLAS_CHECK_PASSWORD" exec psql -qX -v ON_ERROR_STOP=1 -h 127.0.0.1 -U check_user -d "$POSTGRES_DB"'
}
check_sql <"$tmp/base.sql"
if [[ $mode == upgrade ]]; then
    # 真实插入旧数据，避免只在空表上验证迁移。
    check_sql <<'SQL'
INSERT INTO atlas_accounts (id,username,password_hash,name,role,shop_id,enabled)
VALUES ('prior-account','old-disabled','disabled-check-only','历史停用账号','visitor','prior-store',false);
SQL
    if [[ -s "$version/upgrade-business.sql" ]]; then check_sql <"$version/upgrade-business.sql"; fi
    printf "SELECT username FROM atlas_accounts WHERE id='prior-account' AND enabled=false;\n" | check_sql | grep -q old-disabled
fi
# 无外部网络、无真实凭据、无宿主机权限。脚本在与部署完全相同的应用镜像里运行。
docker run --rm -i --network "$project" --env-file "$tmp/app.env" --cap-drop ALL \
    --security-opt=no-new-privileges --read-only --tmpfs /tmp:rw,nosuid,nodev,size=384m \
    --tmpfs /data:rw,nosuid,nodev,uid=10001,gid=10001,size=256m "$image" python - < acceptance/verify_release.py
echo "$product 的 $mode 校验完成。"
