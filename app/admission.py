"""将训练快照、产物、同题回放、人工盲评和知识实验绑定为同店发布门禁。"""

import os

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ranking, reviews, workflow
from .adapter_assets import BASE_NAME
from .alignment_store import Evaluation, Run, Snapshot, Study, load_model, owned, version_name
from .core import Actor
from .corpus import fingerprint
from .provenance import demo_enabled, product_id
from .style import MODEL, render


def validate_proof(session: Session, run: Run, data: Snapshot) -> None:
    """按 session 会话、run 作业和 data 快照重验 P03 版本、样本和事实，成功无返回，证据缺失或错版抛 HTTPException。"""
    proof = session.get(Evaluation, (run.shop_id, run.id))
    if run.stage != "dpo" or not run.parent_id or not proof or proof.status != "submitted" or not proof.case_id:
        raise HTTPException(409, "发布必须通过 P03 三阶段对照")
    parent = owned(session, Run, run.shop_id, run.parent_id)
    base = BASE_NAME if run.backend == "llamafactory" else f"{MODEL}/base"
    expected = [("base", base), ("sft", version_name(parent)), ("dpo", version_name(run))]
    diagnostic = proof.diagnostic
    items = diagnostic.get("items") if isinstance(diagnostic, dict) else None
    sample = next((row for row in data.rows if row["split"] == "validation"), None)
    if not sample:
        raise HTTPException(409, "缺少独立验证样本")
    question, fact = sample["messages"][-2]["content"], sample["fact"]
    if (not isinstance(items, list) or len(items) != 3 or diagnostic.get("passed") is not True
            or not diagnostic.get("id") or diagnostic.get("input_digest") != fingerprint([run.id, question, fact])
            or not isinstance(proof.comparison, list) or len(proof.comparison) != 3):
        raise HTTPException(409, "正式模型与 P03 对照证据不一致")
    for pair, remote, local in zip(expected, items, proof.comparison, strict=True):
        if (not all(isinstance(item, dict) and (item.get("stage"), item.get("model")) == pair
                    for item in (remote, local)) or remote.get("fact_retained") is not True
                or remote.get("sensitive_output") is not False or not isinstance(local.get("answer"), str)
                or not local["answer"].endswith(fact)):
            raise HTTPException(409, "正式模型与 P03 对照证据不一致")


def valid_study(result: dict) -> bool:
    """用 result 实验字典复算知识快照、精排顺序与退化判定，返回准入布尔值，损坏记录按拒绝处理，无外抛异常。"""
    try:
        details = result["details"]
        docs = result["documents"]
        labels = [(row["question"], row["expected"]) for row in details]
        if (result["source"] != "custom" or result["mode"] != "tei" or not details or len(docs) < 20
                or result["product_id"] != product_id() or result["queries"] != len(details)
                or result["encoder"] != os.getenv("ATLAS_TEI_EMBED_MODEL")
                or result["reranker"] != os.getenv("ATLAS_TEI_RERANK_MODEL")
                or result["snapshot"] != fingerprint([list(docs.items()), labels])
                or result["decision"] != ranking.decision(details) or not result["decision"]["accepted"]):
            return False
        for row in details:
            recalled = row["recalled"]
            scores = row["scores"]
            if (len(set(recalled)) != 20 or len(recalled) != 20 or len(scores) != 20
                    or not (set(recalled) | set(row["expected"])) <= set(docs)
                    or not all(type(s) in (int, float) and 0 <= s <= 1 for s in scores)
                    or row["before"] != recalled[:5] or row["selected"] != row["after"]
                    or row["after"] != [recalled[i] for i in sorted(range(20), key=scores.__getitem__, reverse=True)[:5]]):
                return False
        return True
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return False


def blind_passed(session: Session, me: Actor, run: Run, data: Snapshot) -> bool:
    """根据 session 会话、me 身份、run 作业和 data 快照复核独立盲评，返回覆盖和非退化布尔值，数据库异常向上传递。"""
    counts = {row["stage"]: row for row in reviews.report(session, me, [run.id])["ratings"]}
    required = sum(row["split"] == "blind" for row in data.rows)
    # 至少两名评审都看过每一道盲题才有分歧口径，禁止只挑一条高分案例。
    return bool(required and set(counts) == {"base", "sft", "dpo"}
                and all(row["paired_samples"] == required for row in counts.values())
                and counts["dpo"]["mean"] >= max(3, counts["base"]["mean"], counts["sft"]["mean"]))


def inspect_run(session: Session, me: Actor, key: str, study_id: str | None, *, online: bool = False) -> dict:
    """按 session 会话、me 身份、key 作业号、study_id 可空实验号及 online 复核开关返回门禁字典，越权或依赖不可用抛 HTTPException。"""
    strict = bool(session.info.get("tuning_strict"))
    if key == "base":
        load_model(session, me.shop_id, key)
        return {"allowed": True, "reasons": [], "strict": strict, "study_id": None}
    run = owned(session, Run, me.shop_id, key)
    gpu = run.backend == "llamafactory"
    strict = strict or gpu
    reasons = []
    study = owned(session, Study, me.shop_id, study_id) if study_id else None
    if strict and not study and not online:
        study = session.scalar(select(Study).where(Study.shop_id == me.shop_id).order_by(Study.created_at.desc()).limit(1))
    try:
        _, weights = load_model(session, me.shop_id, key)
        data = workflow.checked_snapshot(session, me, run.dataset_id)
        if data.digest != run.digest:
            raise HTTPException(409, "模型与训练集版本不一致")
        workflow.parent_weights(session, me.shop_id, data, run.stage, run.parent_id, run.backend)
        flag = os.getenv("ATLAS_TUNING_REQUIRE_P03", "0")
        if flag not in {"0", "1"}:
            raise HTTPException(503, "P03 评测开关配置错误")
        proof = session.get(Evaluation, (me.shop_id, key))
        if strict or not demo_enabled() or data.source == "p02" or flag == "1" or (proof and proof.diagnostic):
            try:
                validate_proof(session, run, data)
            except HTTPException as exc:
                reasons.append(exc.detail)
        if strict:
            if not gpu:
                reasons.append("正式部署仅允许已核验的真实适配器或应急基线")
            if data.source != "p02" or demo_enabled():
                reasons.append("真实适配器发布需要正式 P02 来源")
            if not run.manifest.get("validation"):
                reasons.append("当前作业缺少独立验证损失")
            if not blind_passed(session, me, run, data):
                reasons.append("全部盲测题需双人独立评分，DPO 均分至少 3 分且不得低于对照")
            if not study or not valid_study(study.result):
                reasons.append("需要本店同商品无退化的自有 TEI 精排实验")
            if not online and not reasons:
                # 发布前实际请求候选服务，格式、别名或事实不符时拒绝切换。
                sample = next(row for row in data.rows if row["split"] == "validation")
                render(weights, sample["messages"][-2]["content"], sample["fact"])
        elif study and not ranking.decision(study.result["details"])["accepted"]:
            reasons.append("指定精排实验出现退化或没有命中，不能据此发布")
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        reasons.append(exc.detail)
    return {"allowed": not reasons, "reasons": reasons, "strict": strict, "study_id": study.id if study else None}


def require_admission(session: Session, me: Actor, key: str, study_id: str | None, *, online: bool = False) -> str | None:
    """用 session 会话、me 身份、key 版本、study_id 实验和 online 开关执行准入，返回实验号或空，未通过抛 HTTPException。"""
    result = inspect_run(session, me, key, study_id, online=online)
    if not result["allowed"]:
        raise HTTPException(409, "；".join(result["reasons"]))
    return result["study_id"]
