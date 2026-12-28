"""模型工作台各租户的不可变快照、训练租约、评审票和发布记录。"""

from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import JSON, Index, String, UniqueConstraint, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from .core import Base
from .corpus import fingerprint
from .provenance import check_source, demo_enabled
from .style import MODEL, base_weights, safety_gate


def uid() -> str:
    """无参数，返回全新随机标识字符串，系统随机源故障抛 OSError。"""
    return uuid4().hex


def now() -> str:
    """无参数，返回当前 UTC 时间的固定精度 ISO 字符串，无业务异常。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class SplitBook(Base):
    """按店铺保存历次拆分的摘要索引和并发修订号，避免盲测样本在新版本倒流。"""

    __tablename__ = "tuning_splits"
    shop_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    revision: Mapped[int]
    assignments: Mapped[dict] = mapped_column("registry", JSON)


class Snapshot(Base):
    """分区与来源冻结后的数据集。仅持久化清洗通过的内容和拒绝原因统计。"""

    __tablename__ = "tuning_snapshots"
    __table_args__ = (Index("ix_tuning_snapshots_recent", "shop_id", "created_at"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    shop_id: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    name: Mapped[str]
    source: Mapped[str]
    digest: Mapped[str] = mapped_column(String(64))
    stats: Mapped[dict] = mapped_column(JSON)
    exports: Mapped[dict] = mapped_column(JSON)
    rows: Mapped[list] = mapped_column(JSON)


class Run(Base):
    """租户内幂等的训练作业，保存阶段依赖、租约、诊断、安全校验和可加载权重。"""

    __tablename__ = "tuning_runs"
    __table_args__ = (
        UniqueConstraint("shop_id", "request_id", name="uq_tuning_request"),
        Index("ix_tuning_runs_recent", "shop_id", "created_at"),
        Index("ix_tuning_pick_job", "backend", "status", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    shop_id: Mapped[str] = mapped_column(String(100))
    request_id: Mapped[str] = mapped_column(String(80))
    dataset_id: Mapped[str] = mapped_column(String(32))
    digest: Mapped[str] = mapped_column(String(64))
    stage: Mapped[str]
    backend: Mapped[str] = mapped_column(String(24), default="cpu", server_default="cpu")
    manifest: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    parent_id: Mapped[str | None] = mapped_column(String(32))
    epochs: Mapped[int]
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    status: Mapped[str] = mapped_column(default="running")
    attempt: Mapped[int] = mapped_column(default=1)
    lease_until: Mapped[float]
    metrics: Mapped[list] = mapped_column(JSON, default=list)
    logs: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[str | None]
    artifact: Mapped[str | None]
    weights: Mapped[list] = mapped_column(JSON, default=list)
    safety_passed: Mapped[bool] = mapped_column(default=False)


class Study(Base):
    """固定候选快照和问题集的精排实验，保留每题预测与时间便于复算。"""

    __tablename__ = "tuning_studies"
    __table_args__ = (Index("ix_tuning_study_latest", "shop_id", "created_at"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    shop_id: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    result: Mapped[dict] = mapped_column(JSON)


class Ballot(Base):
    """冻结每名评审在一个三版本盲测题上的随机顺序，提交后不可覆盖分数。"""

    __tablename__ = "tuning_ballots"
    __table_args__ = (UniqueConstraint("shop_id", "run_id", "reviewer", "sample_id", name="uq_tuning_vote"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    shop_id: Mapped[str] = mapped_column(String(100))
    run_id: Mapped[str] = mapped_column(String(32))
    reviewer: Mapped[str] = mapped_column(String(128))
    sample_id: Mapped[str] = mapped_column(String(32))
    variants: Mapped[list] = mapped_column(JSON)
    scores: Mapped[dict] = mapped_column(JSON, default=dict)
    submitted: Mapped[str | None]


class Deployment(Base):
    """每店追加式发布记录，复合主键使同一修订号只能有一名发布者胜出。"""

    __tablename__ = "tuning_deployments"
    shop_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str]
    previous_id: Mapped[str | None]
    study_id: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str]
    action: Mapped[str]
    safety_passed: Mapped[bool]
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class Evaluation(Base):
    """保存某训练版本提交给 P03 的去标识回放案例与实际返回标识，不代替 P03 的门禁结果。"""

    __tablename__ = "tuning_evaluations"
    shop_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    case_id: Mapped[str | None]
    status: Mapped[str]
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    comparison: Mapped[list] = mapped_column(JSON)
    diagnostic: Mapped[dict] = mapped_column(JSON, default=dict)


def owned(session: Session, cls: type, shop: str, key: str):
    """按 session 会话、cls 模型、shop 店铺与 key 字符串查单条业务对象，缺失或跨店抛 HTTPException。"""
    item = session.scalar(select(cls).where(cls.shop_id == shop, cls.id == key))
    if item is None:
        raise HTTPException(404, "此店铺没有对应记录")
    return item


def artifact_id(run: Run, weights: list) -> str:
    """将 run 版本依赖和 weights 权重列表绑定为摘要字符串，非法数值抛 ValueError。"""
    return fingerprint([MODEL, run.shop_id, run.id, run.stage, run.digest, run.parent_id, weights])


def version_name(run: Run) -> str:
    """将 run 作业转换成防止数字串被上游误作电话的分段版本字符串，无业务异常。"""
    suffix = ".".join(run.id[i:i + 4] for i in range(0, len(run.id), 4))
    engine = "atlas-qwen-qlora-v1" if run.backend == "llamafactory" else MODEL
    return f"{engine}/{run.stage}/{suffix}"


def load_model(session: Session, shop: str, run_id: str) -> tuple[str, list | dict]:
    """使用 session 会话、shop 字符串和 run_id 字符串加载模型名及权重列表或适配器字典元组，未成功或损坏抛 HTTPException。"""
    if run_id == "base":
        weights = base_weights()
        if not safety_gate(weights):
            raise HTTPException(409, "基线安全检查失败")
        return f"{MODEL}/base", weights
    run = owned(session, Run, shop, run_id)
    if not demo_enabled() or run.backend == "llamafactory":
        # 线上读取不能仅信任历史发布时的安全位。候选预览、三版对照和在线推理共用此处的来源检查。
        data = owned(session, Snapshot, shop, run.dataset_id)
        check_source(data.source, data.rows, data.exports)
        if data.digest != run.digest or fingerprint(data.rows) != data.digest:
            raise HTTPException(409, "正式模型与训练快照的摘要不符")
        if run.stage == "dpo" and run.parent_id:
            parent = owned(session, Run, shop, run.parent_id)
            # 只允许一层 SFT 父作业，避免沿错误或循环引用递归加载。
            if (parent.stage != "sft" or parent.backend != run.backend or parent.parent_id is not None or parent.dataset_id != data.id
                    or parent.digest != data.digest):
                raise HTTPException(409, "正式模型父版本来源不一致")
            load_model(session, shop, parent.id)
        elif run.stage != "sft" or run.parent_id is not None:
            raise HTTPException(409, "正式模型的训练阶段或父版本不完整")
    if run.backend == "llamafactory":
        from .adapter_assets import verify_artifact
        return version_name(run), verify_artifact(run, parent.artifact if run.parent_id else None)
    if (run.backend != "cpu" or run.status != "succeeded" or not run.safety_passed or not safety_gate(run.weights)
            or artifact_id(run, run.weights) != run.artifact):
        raise HTTPException(409, "训练尚未成功，或产物完整性与安全检查失败")
    return version_name(run), run.weights


def dataset_info(data: Snapshot) -> dict:
    """从 data 快照对象生成无答案的统计字典，无业务异常。"""
    return {"id": data.id, "name": data.name, "source": data.source, "digest": data.digest,
            "created_at": data.created_at, "exports": data.exports, **data.stats}


def run_info(run: Run) -> dict:
    """从 run 作业对象构建脱敏运行明细字典，无业务异常。"""
    return {"id": run.id, "dataset_id": run.dataset_id, "digest": run.digest, "stage": run.stage,
            "parent_id": run.parent_id, "epochs": run.epochs, "status": run.status, "created_at": run.created_at,
            "backend": run.backend, "manifest": run.manifest,
            "model": version_name(run), "metrics": run.metrics, "logs": run.logs, "error": run.error,
            "loss": run.metrics[-1]["loss"] if run.metrics else None, "artifact": run.artifact,
            "safety_passed": run.safety_passed, "attempt": run.attempt, "lease_until": run.lease_until}


def deployment_info(record: Deployment | None) -> dict:
    """从 record 可空发布对象生成双通道版本字典，空历史使用内置基线，无业务异常。"""
    return {"revision": record.revision if record else 0, "run_id": record.run_id if record else "base",
            "study_id": record.study_id if record else None,
            "model": record.model if record else f"{MODEL}/base", "previous_id": record.previous_id if record else None,
            "created_at": record.created_at if record else None, "channels": ["text", "voice"],
            "action": record.action if record else "initial",
            "safety_passed": record.safety_passed if record else safety_gate(base_weights())}


def current(session: Session, shop: str) -> dict:
    """用 session 会话和 shop 店铺字符串查询最新发布字典，数据库故障向上传递。"""
    record = session.scalar(select(Deployment).where(Deployment.shop_id == shop)
                            .order_by(Deployment.revision.desc()).limit(1))
    return deployment_info(record)
