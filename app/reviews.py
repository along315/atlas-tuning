"""基础、SFT、DPO 三版本匿名对照和独立人工评分。"""

from collections import defaultdict
import secrets
from statistics import mean

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .adapter_assets import BASE_ALIAS, BASE_NAME
from .alignment_store import Ballot, Run, load_model, now, owned, uid
from .core import Actor, audit
from .corpus import fingerprint
from .style import render
from .workflow import checked_snapshot


RUBRIC = [
    "1 分 · 语气不当，难以理解或扭曲事实。",
    "2 分 · 生硬或明显冗余，需要较多改写。",
    "3 分 · 清楚准确，表达基本合适。",
    "4 分 · 自然简洁，能回应当前需要。",
    "5 分 · 准确、自然、贴合语境，可直接采用。",
]


def compare(session: Session, shop: str, run: Run, question: str, fact: str) -> list[dict]:
    """按 session、shop 店铺、run 对齐作业、question 问题及 fact 事实生成三版列表，缺少依赖抛 HTTPException。"""
    if run.shop_id != shop or run.stage != "dpo" or not run.parent_id:
        raise HTTPException(409, "三版对照需使用已完成的 DPO 作业")
    parent = owned(session, Run, shop, run.parent_id)
    if (parent.dataset_id != run.dataset_id or parent.stage != "sft" or parent.digest != run.digest
            or parent.backend != run.backend):
        raise HTTPException(409, "对齐作业与父版本的数据快照不一致")
    result = []
    for stage, key in (("base", "base"), ("sft", run.parent_id), ("dpo", run.id)):
        if stage == "base" and run.backend == "llamafactory":
            model, weights = BASE_NAME, {"alias": BASE_ALIAS}
        else:
            model, weights = load_model(session, shop, key)
        result.append({"stage": stage, "answer": render(weights, question, fact), "model": model})
    return result


def ballot(session: Session, me: Actor, run_id: str) -> dict:
    """从 session 会话、me 评审身份和 run_id 作业号取得下一张匿名题卡字典，不合规作业抛 HTTPException。"""
    run = owned(session, Run, me.shop_id, run_id)
    if run.stage != "dpo" or run.status != "succeeded":
        raise HTTPException(409, "请先完成 DPO 训练")
    data = checked_snapshot(session, me, run.dataset_id)
    existing = {item.sample_id: item for item in session.scalars(select(Ballot).where(
        Ballot.shop_id == me.shop_id, Ballot.run_id == run_id, Ballot.reviewer == me.user_id))}
    todo = [row for row in data.rows if row["split"] == "blind"
            and (row["id"] not in existing or not existing[row["id"]].submitted)]
    public = {"id": None, "question": "", "variants": [], "remaining": len(todo), "rubric": RUBRIC}
    if not todo:
        return public
    row = todo[0]
    question = row["messages"][-2]["content"]
    vote = existing.get(row["id"])
    if not vote:
        variants = [{"id": uid(), "stage": v["stage"], "answer": v["answer"]}
                    for v in compare(session, me.shop_id, run, question, row["fact"])]
        # 顺序只随机一次并持久化，避免刷新页面后旧选项对应到其他模型。
        secrets.SystemRandom().shuffle(variants)
        vote = Ballot(shop_id=me.shop_id, run_id=run_id, reviewer=me.user_id, sample_id=row["id"], variants=variants)
        session.add(vote)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            vote = session.scalar(select(Ballot).where(
                Ballot.shop_id == me.shop_id, Ballot.run_id == run_id, Ballot.reviewer == me.user_id,
                Ballot.sample_id == row["id"], Ballot.submitted.is_(None)))
            if not vote:
                raise HTTPException(409, "该题已被提交，请重新领取")
    return {**public, "id": vote.id, "question": question,
            "variants": [{"id": obj["id"], "answer": obj["answer"]} for obj in vote.variants]}


def report(session: Session, me: Actor, run_ids: list[str], details: bool = False) -> dict:
    """按 session、me、run_ids 作业号列表及 details 明细开关汇总，返回统计字典，数据库异常透传。"""
    groups, records = defaultdict(list), []
    if not run_ids:
        return {"ratings": [], "details": []}
    statement = select(Ballot).where(Ballot.shop_id == me.shop_id, Ballot.run_id.in_(run_ids),
                                     Ballot.submitted.is_not(None)).order_by(Ballot.submitted)
    for vote in session.scalars(statement):
        for variant in vote.variants:
            stage, value = variant["stage"], vote.scores[variant["id"]]
            groups[(vote.run_id, stage)].append((vote.sample_id, vote.reviewer, value))
            if details:
                records.append({"run_id": vote.run_id, "sample_id": vote.sample_id, "stage": stage,
                                "reviewer": fingerprint([vote.shop_id, vote.run_id, vote.reviewer])[:12],
                                "score": value, "submitted": vote.submitted})
    ratings = []
    for (run_id, stage), values in sorted(groups.items()):
        per_question = defaultdict(list)
        for sample, _, score in values:
            per_question[sample].append(score)
        # 仅同题有两名以上评分者时才有可比极差。额外返回分母以区分零分歧和无人复核。
        ranges = [max(scores) - min(scores) for scores in per_question.values() if len(scores) > 1]
        ratings.append({"run_id": run_id, "stage": stage, "mean": round(mean(v[2] for v in values), 3),
                        "reviewers": len({v[1] for v in values}), "samples": len(per_question),
                        "ratings": len(values), "disagreement": round(mean(ranges), 3) if ranges else 0,
                        "paired_samples": len(ranges)})
    return {"ratings": ratings, "details": records}


def score(session: Session, me: Actor, ballot_id: str, scores: dict[str, int]) -> dict:
    """用 session 会话、me 身份、ballot_id 字符串和 scores 评分字典原子提交，返回统计字典，越权或重复抛 HTTPException。"""
    vote = owned(session, Ballot, me.shop_id, ballot_id)
    if vote.reviewer != me.user_id:
        raise HTTPException(404, "当前账号没有对应题卡")
    run = owned(session, Run, me.shop_id, vote.run_id)
    checked_snapshot(session, me, run.dataset_id)
    if set(scores) != {v["id"] for v in vote.variants} or len(scores) != 3:
        raise HTTPException(422, "需要为本题的三个不同选项各评分一次")
    changed = session.execute(update(Ballot).where(
        Ballot.shop_id == me.shop_id, Ballot.id == ballot_id, Ballot.reviewer == me.user_id,
        Ballot.submitted.is_(None),
    ).values(scores=scores, submitted=now()))
    if changed.rowcount != 1:
        raise HTTPException(409, "本题已评分，不能覆盖")
    audit(session, me, "tuning.score", vote.run_id, {"sample": vote.sample_id})
    session.commit()
    return report(session, me, [vote.run_id])
