-- PostgreSQL 增量升级。先备份数据库与适配器目录，停止接单并等待在途训练退出，在单一发布事务内执行。
-- 原作业全部归档为 CPU，不凭空生成外部训练或精排已通过的证据。
BEGIN;
ALTER TABLE tuning_runs ADD COLUMN IF NOT EXISTS backend VARCHAR(24) NOT NULL DEFAULT 'cpu';
ALTER TABLE tuning_runs ADD COLUMN IF NOT EXISTS manifest JSON NOT NULL DEFAULT '{}';
ALTER TABLE tuning_deployments ADD COLUMN IF NOT EXISTS study_id VARCHAR(32);
COMMENT ON COLUMN tuning_runs.backend IS '训练执行后端，cpu 或 llamafactory';
COMMENT ON COLUMN tuning_runs.manifest IS '已核验的训练环境、版本、适配器摘要和重载结果，历史 CPU 作业为空对象';
COMMENT ON COLUMN tuning_deployments.study_id IS '发布准入采用的同店精排实验证据，基线或历史记录可为空';
-- 全局工作进程按后端、排队状态和创建时间领取，原按店铺筛选的索引无法覆盖此查询。
CREATE INDEX IF NOT EXISTS ix_tuning_pick_job ON tuning_runs (backend, status, created_at);
COMMIT;
-- 回退时先在新版停止训练入队，取消排队并等待运行进程退出，将各店发布指针切回 base。
-- 备份后保留新增列与索引，默认值兼容旧写入。存在新后端作业时不可开放旧版重试或发布接口，
-- 应在只读维护窗口恢复升级前数据库和对应文件副本并单独保留升级后的增量备份，禁止直接删列丢失证据。
