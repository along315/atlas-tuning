"""模型训练与对齐工作台的鉴权入口、跨服务协议和可重复合成初始化。"""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from . import ranking, reviews, workflow
from .adapter_assets import BASE_ALIAS, BASE_NAME
from .admission import inspect_run, require_admission
from .qlora_worker import capability, cancel
from .alignment_store import (
    Deployment, Evaluation, Run, Snapshot, Study, current, dataset_info, deployment_info,
    load_model, now, owned, run_info, uid,
)
from .core import Actor, actor, audit, db, flag, require
from .corpus import safe_text
from .integrations import compare_remote, submit_case
from .provenance import check_source, demo_enabled, product_id
from .style import CONFIG, MODEL, bundle, recipe, render, training_files

DB = Annotated[Session, Depends(db)]
Staff = Annotated[Actor, Depends(require("operator", "reviewer"))]
Operator = Annotated[Actor, Depends(require("operator"))]
Reviewer = Annotated[Actor, Depends(require("reviewer"))]
Consumer = Annotated[Actor, Depends(require("service", "operator", "reviewer"))]
Service = Annotated[Actor, Depends(require("service"))]
Key = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """在主应用通过数据库、身份和传输配置校验后冻结 FastAPI 的部署声明，返回异步上下文，配置无效抛 ValueError。"""
    # 主入口先执行 validate_config，正式实例必须实际使用 PostgreSQL 和安全 Cookie。
    # 开启明文联调例外的实例不可向消费方声称其生产链路已验证。
    environment = os.getenv("ATLAS_ENV", "development")
    if environment == "production" and flag("ATLAS_ALLOW_HTTP_PEERS", False):
        environment = "unverified"
    app.state.tuning_environment = environment
    app.state.tuning_strict = environment not in {"development", "test"}
    try:
        yield
    finally:
        app.state.tuning_environment = "unverified"


def scope(request: Request, session: DB, me: Annotated[Actor, Depends(actor)]) -> None:
    """校验 request 请求、session 会话及 me 调用主体的店铺和用途，无返回，不符抛 HTTPException。"""
    service = {"atlas-advisor": "P06", "atlas-gateway": "P05", "atlas-evals": "P03"}.get(me.name, me.name)
    operations = {"P03": {"compare"}, "P05": {"gateway", "preview", "deployment"},
                  "P06": {"preview", "deployment"}}
    endpoint = request.scope["endpoint"].__name__
    # 部署门禁沿用完成启动校验时的环境，运行中改变环境变量不能把生产实例降为演练。
    session.info["tuning_strict"] = getattr(request.app.state, "tuning_strict", True)
    # 授权依赖路由匹配后的端点，客户端声明的服务名或替换路径不能扩大权限。
    foreign = any(shop != me.shop_id for shop in request.query_params.getlist("shop_id"))
    if foreign or (me.role == "service" and endpoint not in operations.get(service, set())):
        audit(session, me, "tuning.denied", endpoint, {"request_id": request.state.request_id})
        session.commit()
        raise HTTPException(403, "当前店铺或服务身份没有该操作权限")


router = APIRouter(dependencies=[Depends(scope)])


class Strict(BaseModel):
    """拒绝请求携带额外身份、凭据或私有状态字段，所有业务输入遵循严格类型。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class ImportBody(Strict):
    """数据快照名称和来源，禁止客户端直接宣称某条对话已经批准。"""

    source: Literal["synthetic", "p02"]
    name: str = Field(min_length=1, max_length=80)
    format: Literal["sharegpt", "openai"] = "sharegpt"


class Job(Strict):
    """固定快照、阶段、后端、父版本、轮数和幂等键的训练作业。"""

    backend: Literal["cpu", "llamafactory"] = "cpu"

    dataset_id: Key
    stage: Literal["sft", "dpo"]
    parent_id: Key | None = None
    epochs: int = Field(ge=1, le=30)
    request_id: str = Field(min_length=8, max_length=80, pattern=r"^[a-zA-Z0-9_.:-]+$")


class Document(Strict):
    """店铺自有知识编号与无敏感内容的正文。"""

    id: Key
    text: str = Field(min_length=1, max_length=1000)


class Question(Strict):
    """评测问题和非空相关知识标注，答案只用于统计。"""

    question: str = Field(min_length=1, max_length=500)
    expected: list[Key] = Field(min_length=1, max_length=100)


class Benchmark(Strict):
    """指定本地联合编码器或显式配置的外部 TEI，相同快照和标注不可由请求方篡改。"""

    mode: Literal["cpu", "tei"] = "cpu"
    documents: list[Document] | None = Field(default=None, min_length=20, max_length=100)
    questions: list[Question] | None = Field(default=None, min_length=1, max_length=100)


class Mark(Strict):
    """一个匿名选项的独立五分制评分。"""

    id: Key
    score: int = Field(ge=1, le=5)


class Vote(Strict):
    """恰好三项分数，服务端进一步核对选项归属和重复。"""

    scores: list[Mark] = Field(min_length=3, max_length=3)


class Revision(Strict):
    """界面读取的发布修订号，用作并发写入前提。"""

    revision: int = Field(ge=0, le=2_147_483_646)


class Switch(Revision):
    """目标版本标识可以是内置基线或冻结的成功作业。"""

    run_id: Key
    study_id: Key | None = None


class Fact(Strict):
    """只接受一个问题与一段已授权事实，模型没有额外知识查询权限。"""

    question: str = Field(min_length=1, max_length=1000)
    fact: str = Field(min_length=1, max_length=1000)


class Preview(Fact):
    """当前发布或内部候选预览，文本和语音共享一份模型指针。"""

    channel: Literal["text", "voice"]
    run_id: Key | None = None


class Contrast(Fact):
    """绑定一个 DPO 产物进行三阶段对照。"""

    run_id: Key


class Message(Strict):
    """网关上游仅接收系统标识和结构化用户事实，不接受任意工具执行。"""

    role: Literal["system", "user"]
    content: str = Field(min_length=1, max_length=8192)


class Gateway(Strict):
    """供 P05 映射的 OpenAI 兼容非流式输入子集。"""

    model: Literal["atlas-style", "atlas-style-voice"]
    messages: list[Message] = Field(min_length=1, max_length=2)
    stream: Literal[False] = False
    max_completion_tokens: int | None = Field(default=None, ge=1, le=4096)
    max_tokens: int | None = Field(default=None, ge=1, le=4096)


def public_text(value: str) -> str:
    """校验 value 文本并返回安全字符串，敏感、空白或控制字符异常抛 HTTPException。"""
    try:
        cleaned = safe_text(value)
        if cleaned != value.strip():
            raise ValueError("正文含不可见控制符")
        return cleaned
    except ValueError as exc:
        raise HTTPException(422, "文本含敏感字段、受限指令或不可用内容") from exc


def study_info(study: Study) -> dict:
    """将 study 实验对象转为含快照和明细的字典，无业务异常。"""
    return {"id": study.id, "created_at": study.created_at, **study.result}


@router.get("/overview")
def overview(session: DB, me: Staff) -> dict:
    """按 session 会话及 me 身份读取工作台字典，数据库错误向上传递。"""
    datasets = session.scalars(select(Snapshot).options(defer(Snapshot.rows)).where(
        Snapshot.shop_id == me.shop_id).order_by(Snapshot.created_at.desc()).limit(50))
    runs = list(session.scalars(select(Run).options(defer(Run.weights)).where(
        Run.shop_id == me.shop_id).order_by(Run.created_at.desc()).limit(100)))
    history = list(session.scalars(select(Deployment).where(
        Deployment.shop_id == me.shop_id).order_by(Deployment.revision.desc()).limit(50)))
    latest = session.scalar(select(Study).where(Study.shop_id == me.shop_id).order_by(Study.created_at.desc()).limit(1))
    trainer = capability()
    config = {**CONFIG, "status": "queue_enabled" if trainer["enabled"] else "recipe_only"}
    return {"mode": "cpu", "trainer": trainer, "config": config, "demo_enabled": demo_enabled(), "product_id": product_id(required=False),
            "datasets": [dataset_info(data) for data in datasets],
            "runs": [run_info(run) for run in runs], "ranking": study_info(latest) if latest else None,
            "deployment": deployment_info(history[0] if history else None),
            "history": [deployment_info(item) for item in history],
            "ratings": reviews.report(session, me, [r.id for r in runs if r.stage == "dpo"])["ratings"]}


@router.post("/datasets")
def create_dataset(body: ImportBody, session: DB, me: Operator) -> dict:
    """根据 body 导入请求、session 及 me 创建快照，返回统计字典，数据异常或并发冲突抛 HTTPException。"""
    data = workflow.persist_snapshot(session, me, body.source, public_text(body.name), body.format)
    session.commit()
    return dataset_info(data)


@router.get("/datasets/{dataset_id}")
def dataset_detail(dataset_id: str, session: DB, me: Staff) -> dict:
    """按 dataset_id 字符串、session 和 me 读取样本分区字典，跨店抛 HTTPException。"""
    data = owned(session, Snapshot, me.shop_id, dataset_id)
    return {**dataset_info(data), "samples": [
        {"id": row["id"], "source": row["source"], "conversation": row["conversation"],
         "group": row["group"], "split": row["split"], "turns": len(row["messages"]) // 2,
         "question": row["messages"][-2]["content"], "preference": bool(row["preference"])}
        for row in data.rows]}


@router.get("/datasets/{dataset_id}/recipe")
def get_recipe(dataset_id: str, session: DB, me: Staff, stage: Literal["sft", "dpo"] = "sft") -> dict:
    """用 dataset_id、stage 字符串及 session、me 返回当前快照配方字典，跨店抛 HTTPException。"""
    data = owned(session, Snapshot, me.shop_id, dataset_id)
    check_source(data.source, data.rows, data.exports)
    files = training_files(data.rows)
    return {**recipe(stage, f"data/atlas_{stage}_validation.json" in files),
            "ready": f"{stage}.json" in files, "dataset": data.digest}


@router.get("/datasets/{dataset_id}/bundle")
def download(dataset_id: str, session: DB, me: Operator) -> Response:
    """用 dataset_id 字符串、session 会话和 me 身份生成 ZIP 响应，快照不可用抛 HTTPException。"""
    data = workflow.checked_snapshot(session, me, dataset_id)
    content = bundle(data.rows, data.digest)
    audit(session, me, "tuning.export", data.id, {"digest": data.digest, "bytes": len(content)})
    session.commit()
    return Response(content, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="atlas-{data.id}.zip"'})


@router.post("/runs")
def train(body: Job, session: DB, me: Operator) -> dict:
    """受理 body 训练参数、session 与 me，返回作业字典，父版本或幂等校验异常抛 HTTPException。"""
    return workflow.start(session, me, body.model_dump())


@router.get("/runs/{run_id}")
def get_run(run_id: str, session: DB, me: Staff) -> dict:
    """用 run_id 字符串、session 和 me 查询运行字典，作业不可见抛 HTTPException。"""
    return run_info(owned(session, Run, me.shop_id, run_id))


@router.post("/runs/{run_id}/retry")
def retry(run_id: str, session: DB, me: Operator) -> dict:
    """用 run_id 字符串、session 和 me 恢复作业，返回运行字典，租约有效或已完成抛 HTTPException。"""
    return workflow.resume(session, me, run_id)


@router.post("/runs/{run_id}/cancel")
def cancel_training(run_id: str, session: DB, me: Operator) -> dict:
    """根据 run_id 字符串、session 会话和 me 操作员取消作业，返回当前状态字典，无权限或状态冲突抛 HTTPException。"""
    return cancel(session, me, run_id)


@router.post("/ranking")
def benchmark(body: Benchmark, session: DB, me: Operator) -> dict:
    """按 body 指定的模式、session 和 me 持久化同 K 对照并返回明细字典，推理故障抛 HTTPException。"""
    study = Study(id=uid(), shop_id=me.shop_id, result=ranking.evaluate(**body.model_dump()))
    session.add(study)
    audit(session, me, "tuning.ranking", study.id, {"mode": body.mode, "snapshot": study.result["snapshot"]})
    session.commit()
    return study_info(study)


@router.get("/ranking/{study_id}")
def study_detail(study_id: str, session: DB, me: Staff) -> dict:
    """按 study_id 字符串、session 和 me 查询实验字典，跨店抛 HTTPException。"""
    return study_info(owned(session, Study, me.shop_id, study_id))


@router.get("/blind")
def next_ballot(run_id: str, session: DB, me: Reviewer) -> dict:
    """按 run_id 字符串、session 和 me 返回未提交的盲评题字典，作业无效抛 HTTPException。"""
    return reviews.ballot(session, me, run_id)


@router.post("/blind/{ballot_id}/score")
def submit_score(ballot_id: str, body: Vote, session: DB, me: Reviewer) -> dict:
    """按 ballot_id 字符串、body 评分、session 和 me 提交三版评分，返回汇总字典，重复或越权抛 HTTPException。"""
    return reviews.score(session, me, ballot_id, {mark.id: mark.score for mark in body.scores})


@router.get("/blind/{run_id}/report")
def report(run_id: str, session: DB, me: Staff) -> dict:
    """按 run_id 字符串、session 和 me 返回匿名分数明细与汇总字典，越权抛 HTTPException。"""
    owned(session, Run, me.shop_id, run_id)
    return reviews.report(session, me, [run_id], details=True)


@router.get("/runs/{run_id}/admission")
def admission(run_id: str, session: DB, me: Staff, study_id: Key | None = None) -> dict:
    """按 run_id 字符串、session 会话、me 员工和 study_id 可空实验号返回门禁字典，越权或依赖不可用抛 HTTPException。"""
    return inspect_run(session, me, run_id, study_id)


def publish(session: Session, me: Actor, revision: int, target: str | None, study_id: str | None = None) -> dict:
    """以 session、me、revision 整数、target 可空版本及 study_id 可空实验号执行发布或回退，返回发布字典，版本或门禁冲突抛 HTTPException。"""
    active = current(session, me.shop_id)
    if active["revision"] != revision:
        raise HTTPException(409, "发布版本已变化，请刷新后重试")
    action = "publish" if target else "rollback"
    key = target or active["previous_id"]
    if not key or key == active["run_id"]:
        raise HTTPException(409, "没有可切换的其他版本")
    model, _ = load_model(session, me.shop_id, key)
    if not target and key != "base":
        previous = session.scalar(select(Deployment).where(
            Deployment.shop_id == me.shop_id, Deployment.revision == revision - 1, Deployment.run_id == key))
        if previous is None:
            raise HTTPException(409, "未找到历史发布凭据")
        study_id = previous.study_id
    study_id = require_admission(session, me, key, study_id)
    # 唯一键为店铺与下一个修订号，无论是否已有首行，都不会被并发发布静默覆盖。
    item = Deployment(shop_id=me.shop_id, revision=revision + 1, run_id=key, previous_id=active["run_id"],
                      model=model, action=action, safety_passed=True, study_id=study_id)
    session.add(item)
    audit(session, me, f"tuning.{action}", key, {"previous": active["run_id"], "revision": revision + 1})
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(409, "其他审核员已更新发布版本") from exc
    return deployment_info(item)


@router.post("/deployments")
def switch(body: Switch, session: DB, me: Reviewer) -> dict:
    """按 body 切换命令、session 和 me 发布模型，返回版本字典，门禁或版本冲突抛 HTTPException。"""
    return publish(session, me, body.revision, body.run_id, body.study_id)


@router.post("/deployments/rollback")
def rollback(body: Revision, session: DB, me: Reviewer) -> dict:
    """按 body 修订号、session 和 me 重新校验上一版本并回退，返回版本字典，无可用目标抛 HTTPException。"""
    return publish(session, me, body.revision, None)


@router.get("/deployment")
def deployment(session: DB, me: Consumer) -> dict:
    """用 session 会话和 me 身份查询当前可加载的发布字典，产物损坏抛 HTTPException。"""
    info = current(session, me.shop_id)
    model, _ = load_model(session, me.shop_id, info["run_id"])
    require_admission(session, me, info["run_id"], info["study_id"], online=True)
    if model != info["model"] or not info["safety_passed"]:
        raise HTTPException(409, "发布记录与产物不符")
    return info


@router.post("/preview")
def preview(body: Preview, session: DB, me: Consumer, request: Request) -> dict:
    """以问题事实、会话、消费身份和请求中的启动状态生成回复字典，越权、内容不安全或模型损坏抛 HTTPException。"""
    if me.role == "service" and body.run_id is not None:
        raise HTTPException(403, "在线服务只能加载已发布版本")
    active = current(session, me.shop_id)
    key = body.run_id or active["run_id"]
    model, weights = load_model(session, me.shop_id, key)
    if key == active["run_id"]:
        require_admission(session, me, key, active["study_id"], online=True)
    elif key != "base":
        candidate = owned(session, Run, me.shop_id, key)
        workflow.checked_snapshot(session, me, candidate.dataset_id)
    if key == active["run_id"] and (model != active["model"] or not active["safety_passed"]):
        raise HTTPException(409, "发布记录与安全检查不一致")
    try:
        answer = render(weights, public_text(body.question), public_text(body.fact))
    except (ValueError, HTTPException) as exc:
        audit(session, me, "tuning.blocked", key, {"channel": body.channel})
        session.commit()
        if isinstance(exc, HTTPException) and exc.status_code >= 500:
            raise
        raise HTTPException(422, "内容未通过安全校验，请仅提供获准的无价事实") from exc
    audit(session, me, "tuning.infer", key, {"channel": body.channel, "revision": active["revision"]})
    session.commit()
    environment = getattr(request.app.state, "tuning_environment", "unverified")
    if environment != os.getenv("ATLAS_ENV", "development"):
        environment = "unverified"
    return {"answer": answer, "model": model, "run_id": key, "revision": active["revision"], "environment": environment,
            "channel": body.channel, "deployed": key == active["run_id"]}


@router.post("/compare")
def compare(body: Contrast, session: DB, me: Consumer) -> dict:
    """用 body 对照请求、session 和 me 返回同一事实的三版输出字典，非法输入或依赖缺失抛 HTTPException。"""
    run = owned(session, Run, me.shop_id, body.run_id)
    workflow.checked_snapshot(session, me, run.dataset_id)
    return {"items": reviews.compare(session, me.shop_id, run, public_text(body.question), public_text(body.fact))}


@router.post("/v1/chat/completions")
def gateway(body: Gateway, session: DB, me: Service, request: Request) -> dict:
    """按网关消息、会话、服务身份和请求生成 P06 已审事实的兼容回复字典，结构错误抛 HTTPException。"""
    if body.messages[-1].role != "user" or (len(body.messages) == 2 and body.messages[0].role != "system"):
        raise HTTPException(422, "期望一条结构化事实消息和可选系统说明")
    try:
        payload = json.loads(body.messages[-1].content)
        facts = payload["已审事实"]
        if not isinstance(facts, list) or not 1 <= len(facts) <= 10 or not all(isinstance(v, str) for v in facts):
            raise ValueError("事实结构异常")
        voice = body.model == "atlas-style-voice" or any(
            m.role == "system" and "使用简短口语" in m.content for m in body.messages)
        command = Preview(question=payload["问题"], fact=" ".join(facts), channel="voice" if voice else "text")
    except (KeyError, ValueError, TypeError, RecursionError) as exc:
        raise HTTPException(422, "仅接受 P06 的结构化问题与已审事实") from exc
    result = preview(command, session, me, request)
    answer = result["answer"]
    if len(answer) > (body.max_completion_tokens or body.max_tokens or 4096):
        raise HTTPException(422, "回复预算不足，拒绝截断已审事实")
    prompt_length = sum(len(m.content) for m in body.messages)
    return {"id": "chatcmpl-" + uid(), "object": "chat.completion", "created": int(time.time()),
            "model": result["model"], "revision": result["revision"], "channel": result["channel"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt_length, "completion_tokens": len(answer),
                      "total_tokens": prompt_length + len(answer)}, "usage_unit": "character_estimate"}


@router.post("/runs/{run_id}/evaluate")
def evaluate_run(run_id: str, session: DB, me: Staff) -> dict:
    """用 run_id 字符串、session 和 me 向 P03 登记验证案例并返回本地对照字典，服务异常或无验证集抛 HTTPException。"""
    run = owned(session, Run, me.shop_id, run_id)
    model, weights = load_model(session, me.shop_id, run_id)
    data = workflow.checked_snapshot(session, me, run.dataset_id)
    existing = session.get(Evaluation, (me.shop_id, run_id))
    if existing and existing.status == "submitted":
        return {"case_id": existing.case_id, "status": existing.status, "comparison": existing.comparison,
                "diagnostic": existing.diagnostic}
    sample = next((r for r in data.rows if r["split"] == "validation"), None)
    if not sample:
        raise HTTPException(422, "缺少验证数据，禁止挪用盲测题")
    question, fact = public_text(sample["messages"][-2]["content"]), public_text(sample["fact"])
    if run.stage == "dpo":
        items = reviews.compare(session, me.shop_id, run, question, fact)
    else:
        base, neutral = ((BASE_NAME, {"alias": BASE_ALIAS}) if run.backend == "llamafactory"
                         else load_model(session, me.shop_id, "base"))
        items = [{"stage": "base", "model": base, "answer": render(neutral, question, fact)},
                 {"stage": "sft", "model": model, "answer": render(weights, question, fact)}]
    # 先把短期占用提交，释放 SQLite 写锁。P03 需要回调本库并写入独立服务审计。
    stamp = now()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat(timespec="microseconds")
    scope_key = (Evaluation.shop_id == me.shop_id, Evaluation.run_id == run_id)
    if existing:
        claimed = session.execute(update(Evaluation).where(
            *scope_key, Evaluation.status == "submitting", Evaluation.created_at == existing.created_at,
            Evaluation.created_at <= cutoff,
        ).values(created_at=stamp, comparison=items, case_id=None, diagnostic={}))
        if claimed.rowcount != 1:
            session.rollback()
            raise HTTPException(409, "该版本正在评测，请稍后重试")
    else:
        session.add(Evaluation(shop_id=me.shop_id, run_id=run_id, status="submitting",
                               comparison=items, created_at=stamp))
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(409, "该版本正在评测，请稍后重试") from exc
    owner = (*scope_key, Evaluation.status == "submitting", Evaluation.created_at == stamp)
    try:
        case_id = submit_case(me, run_id, question, fact)
        diagnostic = compare_remote(me, run_id, question, fact, items) if run.stage == "dpo" else {}
        # 对照期间若发生撤回或模型替换，不允许把先前的批准状态带入最终证据。
        session.expire_all()
        current_run = owned(session, Run, me.shop_id, run_id)
        checked = workflow.checked_snapshot(session, me, current_run.dataset_id)
        if checked.digest != current_run.digest or load_model(session, me.shop_id, run_id) != (model, weights):
            raise HTTPException(409, "评测期间模型或快照发生变化")
        changed = session.execute(update(Evaluation).where(*owner).values(
            status="submitted", case_id=case_id, diagnostic=diagnostic))
        if changed.rowcount != 1:
            raise HTTPException(409, "评测已由其他工作者接管，请刷新")
        audit(session, me, "tuning.case", run_id, {"case_id": case_id})
        session.commit()
    except Exception:
        session.rollback()
        # 不清除接管者或已完成的证据。重试使用相同上游幂等键以复用成功登记的案例。
        released = session.execute(delete(Evaluation).where(*owner))
        if released.rowcount:
            audit(session, me, "tuning.case_failed", run_id, {"retryable": True})
        session.commit()
        raise
    return {"case_id": case_id, "status": "submitted", "comparison": items, "diagnostic": diagnostic}


def seed(session: Session, shop_id: str) -> None:
    """用 session 会话及 shop_id 店铺字符串幂等写入可重算实验，无返回；数据或持久化失败向上传递，事务由调用方提交。"""
    if session.scalar(select(Run.id).where(Run.shop_id == shop_id, Run.request_id == "demo-dpo-v1")):
        return
    me = Actor("synthetic", "admin", shop_id, "合成初始化")
    data = workflow.persist_snapshot(session, me, "synthetic", "远行服务包 · 多轮风格语料")
    parent = None
    for stage in ("sft", "dpo"):
        run = Run(id=uid(), request_id=f"demo-{stage}-v1", shop_id=shop_id, dataset_id=data.id, digest=data.digest,
                  stage=stage, epochs=8, parent_id=parent.id if parent else None, lease_until=0.0,
                  logs=["合成快照 · 本地 CPU 短训练"])
        fields = workflow.finish_fields(run, data.rows, parent.weights if parent else None)
        for key, value in fields.items():
            setattr(run, key, value)
        session.add(run)
        session.flush()
        parent = run
    session.add(Study(shop_id=shop_id, result=ranking.evaluate()))
    if not session.scalar(select(Deployment).where(Deployment.shop_id == shop_id).limit(1)):
        session.add(Deployment(shop_id=shop_id, revision=0, run_id="base", previous_id=None, action="initial",
                               model=f"{MODEL}/base", safety_passed=True))
    session.flush()
