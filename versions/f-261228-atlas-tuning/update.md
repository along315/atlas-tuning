# f-261228-atlas-tuning · 模型训练与对齐

冻结审核语料，按会话和相似组拆分训练与盲测。跟踪基础版本、SFT、DPO 的父子关系，把同题比较、盲评和回退放在一个工作台。

## 首次部署

使用 [Compose 脚本](../../docs/QUICKSTART.md) 时空库可自动建表。需要分离建表权限的正式环境可先由数据库管理员准备独立 PostgreSQL 17、vector 扩展和应用角色。再由目标表所有者在空库执行下列 SQL 文件。命令通过本机 libpq 的 PGHOST、PGDATABASE、PGUSER 和受限凭据文件选择目标。

```bash
psql -X -v ON_ERROR_STOP=1 -f versions/f-261228-atlas-tuning/ddl.sql
python -m app.schema_check
```

运行检查前将 `DATABASE_URL` 设置为同一数据库的 SQLAlchemy 连接地址。核对成功后设置 `ATLAS_BOOTSTRAP_SCHEMA=0`。SQL 文件与自动建表二选一。脚本以事务执行，遇到已存在的表会停止，不能用于覆盖旧库。应用首次启动时第三方组件可另行维护自身的检查点结构。

## 业务初始化与升级

保留 CPU 小模型实验，增加独立训练任务与权重核对，精排对照可用自己的文档和标注。下游使用前检查训练、评估和发布依据。未执行完整 GPU QLoRA。需要受控训练机、授权底模、同店 P02 语料和 P03 验收。配方、单个权重文件与可部署服务分别核验。

从 `7e201b5b7f` 更新时，先在隔离副本执行 `./scripts/verify-release.sh upgrade`。具体见[数据迁移与回退](../../docs/UPGRADE.md)。更新后需重新登录。首次运行自己的商品请按 [README](../../README.md) 操作，合成样本只允许独立演练空库。

[接口结构](../../docs/API.md) · [业务复核](../../docs/BUSINESS_REVIEW.md) · [页面复核](../../docs/FRONTEND_REVIEW.md) · [实测与限制](../../docs/VERIFICATION.md)
