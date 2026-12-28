"""训练工作流的快照一致性、幂等受理、租约恢复和最终写入保护。"""

import time

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .alignment_store import (
    Run, Snapshot, SplitBook, artifact_id, load_model, owned, run_info, uid,
)
from .core import Actor, audit
from .corpus import fingerprint, partition, synthetic
from .integrations import approved_rows, verify_exports
from .provenance import check_source, demo_enabled
from .style import fit, observations


LEASE_SECONDS = 180


def persist_snapshot(session: Session, me: Actor, source: str, name: str) -> Snapshot:
    """按 session 会话、me 身份、source 来源和 name 名称插入快照并返回对象，导出失效或并发冲突抛 HTTPException。"""
    if source == "synthetic" and not demo_enabled():
        raise HTTPException(403, "正式环境不允许创建合成快照")
    incoming, exports = (synthetic(me.shop_id), {}) if source == "synthetic" else approved_rows(me)
    check_source(source, incoming, exports)
    verify_exports(me, exports)
    book = session.get(SplitBook, me.shop_id)
    rows, stats, registry = partition(incoming, book.assignments if book else {})
    if book:
        result = session.execute(update(SplitBook).where(
            SplitBook.shop_id == me.shop_id, SplitBook.revision == book.revision,
        ).values(revision=book.revision + 1, assignments=registry))
        if result.rowcount != 1:
            raise HTTPException(409, "其他导入已改变拆分历史，请重新导入")
    else:
        session.add(SplitBook(shop_id=me.shop_id, revision=1, assignments=registry))
    dataset = Snapshot(shop_id=me.shop_id, name=name, source=source, exports=exports,
                       digest=fingerprint(rows), rows=rows, stats=stats)
    session.add(dataset)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(409, "拆分登记发生并发冲突，请重试") from exc
    audit(session, me, "tuning.import", dataset.id, {"source": source, "digest": dataset.digest,
                                               "count": stats["total"], "blocked": stats["blocked"]})
    return dataset


def checked_snapshot(session: Session, me: Actor, dataset_id: str) -> Snapshot:
    """根据 session 会话、me 身份和 dataset_id 字符串复核快照，返回可用对象；缺失、撤回或损坏抛 HTTPException。"""
    data = owned(session, Snapshot, me.shop_id, dataset_id)
    check_source(data.source, data.rows, data.exports)
    if fingerprint(data.rows) != data.digest or (data.source == "p02" and set(data.exports) != {"sharegpt", "dpo"}):
        raise HTTPException(409, "训练快照完整性校验失败，请重新导入")
    verify_exports(me, data.exports)
    return data


def parent_weights(session: Session, shop: str, dataset: Snapshot, stage: str, parent_id: str | None) -> list | None:
    """用 session、shop 字符串、dataset 快照、stage 和可空 parent_id 核对依赖，返回父矩阵或空值，冲突抛 HTTPException。"""
    if stage == "sft":
        if parent_id is not None:
            raise HTTPException(422, "SFT 必须从基线开始")
        return None
    if not parent_id:
        raise HTTPException(422, "DPO 需要一个已完成的 SFT 父版本")
    parent = owned(session, Run, shop, parent_id)
    if parent.stage != "sft" or parent.parent_id is not None or parent.dataset_id != dataset.id or parent.digest != dataset.digest:
        raise HTTPException(409, "DPO 父版本必须使用相同数据快照且阶段为 SFT")
    return load_model(session, shop, parent_id)[1]


def finish_fields(run: Run, rows: list, parent: list | None) -> dict:
    """按 run 参数、rows 样本列表及 parent 可空权重训练，返回终态字段字典；数据或数值错误抛 ValueError。"""
    weights, metrics, logs = fit(rows, run.stage, run.epochs, parent)
    return {"status": "succeeded", "metrics": metrics, "weights": weights, "error": None,
            "logs": [*run.logs, *logs], "safety_passed": True, "artifact": artifact_id(run, weights),
            "lease_until": 0.0}


def execute(session: Session, me: Actor, run: Run, data: Snapshot, parent: list | None) -> dict:
    """给定 session、me、run、data 和 parent 可空矩阵完成作业，返回运行字典；过期或并发抢占抛 HTTPException。"""
    # 耗时训练在短事务之外完成，进程异常只留下有期限的运行记录。旧进程不得覆盖接管者。
    attempt = run.attempt
    try:
        fields = finish_fields(run, data.rows, parent)
        verify_exports(me, data.exports)
    except Exception as exc:
        # 仅持久化代码侧生成的类别和提示，禁止把训练原文、上游响应或连接凭据落入日志。
        reason = ("批准版本复核失败，请检查 P02 清单" if isinstance(exc, HTTPException)
                  else "训练计算失败，请复核输入、资源和父版本后重试")
        fields = {"status": "failed", "error": reason, "safety_passed": False, "lease_until": 0.0,
                  "logs": [*run.logs, f"尝试 {attempt} 失败 · {type(exc).__name__} · {reason}"]}
    changed = session.execute(update(Run).where(
        Run.id == run.id, Run.shop_id == me.shop_id, Run.status == "running",
        Run.attempt == attempt, Run.lease_until >= time.time(), Run.digest == data.digest,
    ).values(**fields).execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        session.rollback()
        raise HTTPException(409, "作业租约过期或已由其他执行者接管")
    audit(session, me, f"tuning.{fields['status']}", run.id, {"attempt": attempt, "stage": run.stage})
    session.commit()
    session.expire(run)
    return run_info(owned(session, Run, me.shop_id, run.id))


def previous(session: Session, me: Actor, key: str, args: tuple) -> dict | None:
    """根据 session、me、key 幂等键及 args 参数元组查找已有运行字典，无匹配返回空，参数变化抛 HTTPException。"""
    run = session.scalar(select(Run).where(Run.shop_id == me.shop_id, Run.request_id == key))
    if run is None:
        return None
    if (run.dataset_id, run.stage, run.parent_id, run.epochs) != args:
        raise HTTPException(409, "请求编号已被不同训练参数使用")
    return run_info(run)


def start(session: Session, me: Actor, params: dict) -> dict:
    """使用 session 会话、me 身份和 params 参数字典受理训练，返回运行字典，数据不适用或版本冲突抛 HTTPException。"""
    args = (params["dataset_id"], params["stage"], params["parent_id"], params["epochs"])
    key = params["request_id"]
    if existing := previous(session, me, key, args):
        return existing
    data = checked_snapshot(session, me, args[0])
    parent = parent_weights(session, me.shop_id, data, args[1], args[2])
    if not observations(data.rows, "train", args[1]):
        raise HTTPException(422, "当前训练分区缺少多轮样本或可区分语气的偏好对")
    run = Run(id=uid(), shop_id=me.shop_id, digest=data.digest, lease_until=time.time() + LEASE_SECONDS,
              logs=["训练已受理，数据与父版本检查通过"], **params)
    session.add(run)
    audit(session, me, "tuning.start", run.id, {"stage": run.stage, "dataset": data.id, "epochs": run.epochs})
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if existing := previous(session, me, key, args):
            return existing
        raise HTTPException(409, "训练受理冲突，请刷新后重试") from exc
    return execute(session, me, run, data, parent)


def resume(session: Session, me: Actor, run_id: str) -> dict:
    """以 session 会话、me 身份及 run_id 字符串接管失败或超时作业，返回运行字典，不可接管抛 HTTPException。"""
    run = owned(session, Run, me.shop_id, run_id)
    if run.status not in ("failed", "running") or run.lease_until > time.time():
        raise HTTPException(409, "只能重试失败或租约已过期的作业")
    data = checked_snapshot(session, me, run.dataset_id)
    parent = parent_weights(session, me.shop_id, data, run.stage, run.parent_id)
    attempt = run.attempt + 1
    result = session.execute(update(Run).where(
        Run.shop_id == me.shop_id, Run.id == run.id, Run.status.in_(("failed", "running")),
        Run.attempt == run.attempt, Run.lease_until <= time.time(), Run.digest == data.digest,
    ).values(status="running", attempt=attempt, lease_until=time.time() + LEASE_SECONDS, error=None,
             logs=[*run.logs[-20:], f"第 {attempt} 次尝试，从冻结快照重新训练"]))
    if result.rowcount != 1:
        raise HTTPException(409, "训练记录已变化，请刷新")
    audit(session, me, "tuning.retry", run.id, {"attempt": attempt})
    session.commit()
    session.refresh(run)
    return execute(session, me, run, data, parent)
