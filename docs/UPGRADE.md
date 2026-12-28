# 模型训练与对齐升级与回退

适用源版本为 [`7e201b5b7f`](https://github.com/along315/atlas-tuning/commit/7e201b5b7fd98b8a4fcbe8b2c56453aad89a223b)。其他来源先比对实际结构，不能把以下脚本套在未知版本上。新实例按[启动手册](QUICKSTART.md)创建，手工建库只在空库使用 [ddl.sql](../versions/f-261228-atlas-tuning/ddl.sql)。

## 变更和依赖

保留 CPU 小模型实验，增加独立训练任务与权重核对，精排对照可用自己的文档和标注。下游使用前检查训练、评估和发布依据。未执行完整 GPU QLoRA。需要受控训练机、授权底模、同店 P02 语料和 P03 验收。配方、单个权重文件与可部署服务分别核验。

旧库只执行一次[业务增量脚本](../versions/f-261228-atlas-tuning/upgrade-business.sql)。 本次更新按实例隔离 Cookie 和登录会话，原账号保留，旧浏览器须重新登录。确认代理清理传入的转发头。核对[账号与代理](DEPLOYMENT_REVIEW.md)和[依赖就绪条件](READINESS.md)，保留原 `.env` 中的项目名与数据卷映射。模型目录、外置存储、外部数据库和供应商凭据独立备份。

## 在空闲主机复验

使用包含完整 Git 历史的工作副本。下面两条命令构建正式镜像，在一次性内部网络启动 PostgreSQL 17，使用非超级用户，关闭自动建表。升级用例从上述提交提取原始结构，写入一条停用账号并检查迁移后仍为停用。测试不挂载营业卷，不验证历史大表的耗时、上游凭据或线上请求。

```bash
./scripts/verify-release.sh fresh
./scripts/verify-release.sh upgrade
```

## 在已有 Compose 实例实施

1. 先在独立恢复副本演练。核对磁盘空间、未完成任务及外部回执，设置维护窗口，暂停入口、计划任务和所有其他写入者。确认工作区无未提交更改、当前版本与上方一致。以下使用仓库根目录的 Bash、脚本生成的配置和原 Compose 项目名，先在旧版备份，保留一份经验证的异机副本。
2. 更新到已审核的发布提交，在继续前核对提交号与增量脚本。删除外部 Shell 里会覆盖当前项目的 Compose 变量，在仅加载本仓配置的干净终端运行。任何命令失败立即停下查证，禁止重放不明确的迁移或删除现有卷。

```bash
set -euo pipefail
test "$(git rev-parse HEAD)" = "7e201b5b7fd98b8a4fcbe8b2c56453aad89a223b"
test -z "$(git status --porcelain)"
./scripts/atlas.sh status
./scripts/atlas.sh backup
./scripts/atlas.sh down
git fetch origin f-261228-atlas-tuning
git merge --ff-only FETCH_HEAD
./scripts/atlas.sh config
docker compose -f compose.yaml -f compose.cli.yaml up -d --wait db
docker compose -f compose.yaml -f compose.cli.yaml exec -T db sh -ec \
  'PGPASSWORD="$ATLAS_DB_PASSWORD" exec psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U atlas_app -d atlas' \
  < versions/f-261228-atlas-tuning/upgrade-business.sql
./scripts/atlas.sh up
./scripts/atlas.sh status
```

3. `up` 会运行结构检查。用原账号登录，核对店铺、权限、最新业务记录和文件，检查旧会话失效。通过配置的 HTTPS 来源检查 `/ready`，管理员核对 `/api/admin/readiness`。未验证的可选能力不可对外承诺。核对任务和交易没有重复执行后才恢复入口。
4. 回退时继续停写，按[独立恢复步骤](QUICKSTART.md)使用备份对应的旧代码、原配置和新卷恢复，隔离外部写操作。核对数据库与文件一致性，逐笔处理备份之后的变化，保留异常库供排查。切换前先在隔离域名复验，禁止对已迁移库强行运行旧代码。
