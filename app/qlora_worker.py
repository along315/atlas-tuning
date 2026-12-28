"""本地单卡 LLaMA-Factory 工作者。只消费显式开启的数据库队列，不接收远程命令。"""

import argparse
from collections.abc import Callable
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .adapter_assets import (
    FILES, artifact_digest, file_manifest, location, numeric, read_json, training_metrics,
)
from .alignment_store import Run, Snapshot, owned, run_info
from .core import Actor, DATA_DIR, SessionLocal, audit, validate_config, validate_store
from .corpus import fingerprint, partition, synthetic
from .style import CONFIG, QWEN_REVISION, TRAIN_ENV, training_files
from .workflow import checked_snapshot

LEASE = 120
TIMEOUT = 24 * 60 * 60


class LeaseLost(Exception):
    """当前尝试已经取消、过期或被新尝试接管，旧执行者必须终止子进程并放弃结果。"""


def capability() -> dict:
    """无参数，返回本地队列开关和说明字典，无业务异常。"""
    enabled = os.getenv("ATLAS_TUNING_GPU") == "1"
    return {"backend": "llamafactory", "enabled": enabled,
            "reason": "已开放队列，实际运行依赖独立 GPU 工作者" if enabled else "本地 GPU 队列尚未启用"}


def cancel(session: Session, me: Actor, run_id: str) -> dict:
    """按 session 会话、me 操作者、run_id 字符串撤销未完成的适配器作业，返回状态字典，冲突抛 HTTPException。"""
    run = owned(session, Run, me.shop_id, run_id)
    changed = session.execute(update(Run).where(
        Run.shop_id == me.shop_id, Run.id == run.id, Run.attempt == run.attempt,
        Run.backend == "llamafactory", Run.status.in_(("queued", "running")),
    ).values(status="cancelled", lease_until=0.0, logs=[*run.logs[-20:], "已取消，禁止接纳本次产物"]))
    if changed.rowcount != 1:
        raise HTTPException(409, "仅能取消排队中或运行中的适配器作业")
    audit(session, me, "tuning.cancel", run.id, {"attempt": run.attempt})
    session.commit()
    session.refresh(run)
    return run_info(run)


def claim(session: Session) -> Run | None:
    """从 session 会话原子领取队首并返回作业或空值，数据库异常向上传递。"""
    run = session.scalar(select(Run).where(Run.backend == "llamafactory", Run.status == "queued")
                         .order_by(Run.created_at, Run.id).limit(1).with_for_update(skip_locked=True))
    if run is None:
        session.rollback()
        return None
    changed = session.execute(update(Run).where(
        Run.shop_id == run.shop_id, Run.id == run.id, Run.backend == "llamafactory", Run.status == "queued",
        Run.attempt == run.attempt, Run.digest == run.digest,
    ).values(status="running", lease_until=time.time() + LEASE, logs=[*run.logs[-20:], "工作者已领取，开始环境与数据复核"]))
    if changed.rowcount != 1:
        session.rollback()
        return None
    session.commit()
    return run


def guarded_update(session: Session, run: Run, fields: dict) -> None:
    """以 session 会话、run 冻结作业和 fields 字典更新心跳或终态，无返回，失去租约抛 LeaseLost。"""
    # 取消、恢复与提交可以在不同节点发生，最后一条写语句仍须重验阶段、父链、尝试和时限。
    result = session.execute(update(Run).where(
        Run.shop_id == run.shop_id, Run.id == run.id, Run.attempt == run.attempt,
        Run.backend == "llamafactory", Run.stage == run.stage, Run.epochs == run.epochs,
        Run.digest == run.digest, Run.dataset_id == run.dataset_id, Run.parent_id == run.parent_id,
        Run.status == "running", Run.lease_until >= time.time(),
    ).values(**fields).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        session.rollback()
        raise LeaseLost()


def write_inputs(folder: Path, rows: list, stage: str, epochs: int) -> dict:
    """根据 folder 训练目录、rows 样本列表、stage 阶段和 epochs 轮数落盘，返回实际配方，缺数据或写入失败抛异常。"""
    files = training_files(rows)
    config = files[f"{stage}.json"]
    config.update(num_train_epochs=float(epochs), save_total_limit=1, save_only_model=True)
    required = {config["dataset"], config.get("eval_dataset")}
    definitions = {name: value for name, value in files["data/dataset_info.json"].items() if name in required}
    # 工作目录仅存本阶段必需记录和固定配方，另一阶段数据、盲测集及导出清单均不交给框架。
    payload = {f"{stage}.json": config, "versions.json": TRAIN_ENV, "data/dataset_info.json": definitions}
    payload.update({f"data/{name}.json": files[f"data/{name}.json"] for name in definitions})
    for name, value in payload.items():
        path = folder / name
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    return config


def launch(folder: Path, stage: str, heartbeat: Callable[[], None], smoke: bool = False) -> dict:
    """在 folder 目录按 stage 字符串执行隔离解释器，调用 heartbeat 无参心跳，smoke 仅用于自检，返回重载报告，失败抛异常。"""
    executable = Path(os.getenv("ATLAS_TUNING_TRAINER_PYTHON", ""))
    if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError("请配置独立训练环境的绝对解释器路径")
    cache = Path(os.getenv("ATLAS_TUNING_HUB_CACHE", str(DATA_DIR / "hub")))
    if not smoke and (not cache.is_absolute() or not cache.is_dir()):
        raise ValueError("本地模型缓存尚未就绪")
    env = {key: os.environ[key] for key in ("PATH", "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES") if key in os.environ}
    # 禁止继承业务凭据和用户级配置。缓存、临时文件、训练日志只在此次隔离目录内可读。
    env.update(HOME=str(folder), TMPDIR=str(folder), HF_HOME=str(folder / "hf"),
               HF_HUB_CACHE=str(folder / "hub" if smoke else cache), HF_HUB_OFFLINE="1",
               TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
               WANDB_DISABLED="true", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1",
               TOKENIZERS_PARALLELISM="false", CUDA_DEVICE_ORDER="PCI_BUS_ID", PYTHONUTF8="1")
    if smoke:
        env["CUDA_VISIBLE_DEVICES"] = ""
    runtime = Path(__file__).with_name("adapter_runtime.py").resolve()
    command = [str(executable), "-I", str(runtime), stage, "smoke" if smoke else "train"]
    (folder / "phase").write_text("preflight", encoding="utf-8")
    (folder / "verification.json").unlink(missing_ok=True)
    deadline = time.monotonic() + TIMEOUT
    with subprocess.Popen(command, cwd=folder, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            while process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    heartbeat()
                    if time.monotonic() > deadline:
                        raise TimeoutError("已超过训练时限")
            if process.returncode:
                phase = (folder / "phase").read_text(encoding="utf-8")
                reason = {"preflight": "依赖、CUDA 或本地缓存预检失败", "training": "训练失败，请核对显存、配方或模型缓存",
                          "reload": "适配器张量或重新装载校验失败"}.get(phase, "训练进程失败")
                raise RuntimeError(f"{reason}（退出码 {process.returncode}）")
        finally:
            # 取消和失租时停止整个作业进程组，避免子进程继续占用显卡。
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    return read_json(folder / "verification.json")


def check_parent(session: Session, run: Run, data: Snapshot) -> Run | None:
    """用 session 会话、run 作业和 data 快照复核父链，返回父作业或空，错版或撤回抛 HTTPException。"""
    from .workflow import parent_weights
    if data.digest != run.digest:
        raise HTTPException(409, "队列与训练集版本不符")
    parent_weights(session, run.shop_id, data, run.stage, run.parent_id, run.backend)
    return owned(session, Run, run.shop_id, run.parent_id) if run.parent_id else None


def train(session: Session, me: Actor, run: Run, folder: Path) -> dict:
    """按 session 会话、me 工作者、run 冻结作业和 folder 临时目录训练，返回成功字段字典，失败、撤回或失租抛异常。"""
    data = checked_snapshot(session, me, run.dataset_id)
    parent = check_parent(session, run, data)
    parent_digest = parent.artifact if parent else None
    config = write_inputs(folder, data.rows, run.stage, run.epochs)
    if parent:
        reference = folder / "artifacts/sft"
        reference.mkdir(parents=True)
        for name in FILES:
            shutil.copyfile(location(parent) / name, reference / name)
        if file_manifest(reference) != parent.manifest["files"]:
            raise ValueError("父权重复制后不一致")
    session.commit()
    next_check = time.monotonic() + 60

    def heartbeat() -> None:
        """无参数，按期复核上游并续租，无返回，撤回抛 HTTPException，取消或过期抛 LeaseLost。"""
        nonlocal next_check
        if time.monotonic() >= next_check:
            checked_snapshot(session, me, run.dataset_id)
            next_check = time.monotonic() + 60
        guarded_update(session, run, {"lease_until": time.time() + LEASE})
        session.commit()

    evidence = launch(folder, run.stage, heartbeat)
    if (evidence.get("device") != "cuda" or evidence.get("reloaded") is not True
            or evidence.get("tensors") != 504 or not numeric(evidence.get("max_logit_delta"))
            or evidence["max_logit_delta"] <= 0):
        raise ValueError("GPU 重加载证据无效")
    output = folder / "artifacts" / run.stage
    state = read_json(output / "trainer_state.json", 32 * 1024 * 1024)
    metrics = training_metrics(state, "eval_dataset" in config)
    if state.get("num_train_epochs") != run.epochs:
        raise ValueError("训练轮次不符")
    files = file_manifest(output)
    if parent and (file_manifest(reference) != parent.manifest["files"]
                   or files[FILES[1]] == parent.manifest["files"][FILES[1]]):
        raise ValueError("DPO 未产生独立权重或父适配器被修改")
    manifest = {"base": CONFIG["model"], "revision": QWEN_REVISION, "parent": parent_digest,
                "versions": TRAIN_ENV, "config": fingerprint(config), "files": files,
                "reload": {k: evidence[k] for k in ("device", "reloaded", "tensors", "max_logit_delta")},
                "steps": len(metrics), "metrics": fingerprint(metrics), "validation": "eval_dataset" in config}
    # 产物仅保留安全的两个推理文件，绝不加载或对外发布训练框架产生的任意序列化对象。
    target = location(run)
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name in FILES:
        (output / name).replace(target / name)
    if file_manifest(target) != files:
        raise ValueError("持久化校验失败")
    with SessionLocal() as fresh:
        final = check_parent(fresh, run, checked_snapshot(fresh, me, run.dataset_id))
        if (final.artifact if final else None) != parent_digest:
            raise ValueError("父链发生变化")
    return {"status": "succeeded", "manifest": manifest, "metrics": metrics, "safety_passed": True,
            "artifact": artifact_digest(run, manifest), "lease_until": 0.0,
            "logs": [*run.logs[-20:], f"完成 {len(metrics)} 步，已重载并验证适配器增量"]}


def work_once() -> bool:
    """无参数，消费至多一个训练任务并返回是否领取，配置无效抛 ValueError，数据库故障向上传递。"""
    if not capability()["enabled"]:
        raise ValueError("GPU 队列未开启")
    with SessionLocal() as session:
        run = claim(session)
        if run is None:
            return False
        me = Actor("qlora-worker", "service", run.shop_id, "本地训练工作者")
        session.expunge(run)
        try:
            try:
                with tempfile.TemporaryDirectory(dir=DATA_DIR, prefix=".training-") as temporary:
                    fields = train(session, me, run, Path(temporary))
            except LeaseLost:
                raise
            except Exception as exc:
                session.rollback()
                # 不转发框架原始错误、模型提示、路径和令牌，只持久化可审计的固定类别。
                reason = "训练环境、数据或产物校验失败"
                if isinstance(exc, HTTPException):
                    reason = f"数据批准或父版本复核失败（{exc.status_code}）"
                elif isinstance(exc, TimeoutError):
                    reason = "训练超时"
                elif type(exc) is RuntimeError and "（退出码 " in str(exc):
                    reason = str(exc)
                elif isinstance(exc, ValueError) and str(exc).startswith(("请配置独立", "本地模型缓存")):
                    reason = str(exc)
                fields = {"status": "failed", "error": reason, "safety_passed": False, "lease_until": 0.0,
                          "logs": [*run.logs[-20:], f"{type(exc).__name__} · {reason}"]}
            guarded_update(session, run, fields)
            audit(session, me, "tuning." + fields["status"], run.id, {"attempt": run.attempt, "backend": run.backend})
            session.commit()
        except LeaseLost:
            session.rollback()
            # 迟到的尝试使用独立目录，不得删除新尝试的文件。
            shutil.rmtree(location(run), ignore_errors=True)
            return True
        if fields["status"] != "succeeded":
            shutil.rmtree(location(run), ignore_errors=True)
        return True


def cpu_smoke() -> list[dict]:
    """无参数，使用合成快照及微型随机 Qwen2 做两阶段真实 CPU 自检，返回指标列表，训练或重载失败向上抛出。"""
    rows = partition(synthetic("cpu-smoke"), {})[0]
    results = []
    with tempfile.TemporaryDirectory(dir=DATA_DIR, prefix=".smoke-") as temporary:
        folder = Path(temporary)
        previous = None
        for stage in ("sft", "dpo"):
            write_inputs(folder, rows, stage, 1)
            report = launch(folder, stage, skip_heartbeat, smoke=True)
            output = folder / "artifacts" / stage
            metrics = training_metrics(read_json(output / "trainer_state.json"), True)
            files = file_manifest(output)
            if previous and (previous != file_manifest(folder / "artifacts/sft") or previous[FILES[1]] == files[FILES[1]]):
                raise ValueError("父权重改变或 DPO 没有更新")
            previous = files
            results.append({"stage": stage, "model": "随机微型 Qwen2", "metrics": metrics, **report})
    return results


def skip_heartbeat() -> None:
    """无参数，本地自检无持久作业且无需续租，返回空值，无异常。"""
    return None


def main() -> None:
    """无参数，解析进程命令并执行自检、一次消费或持续工作，无返回，部署或依赖错误向上传递。"""
    parser = argparse.ArgumentParser(description="本地适配器训练工作者")
    options = parser.add_mutually_exclusive_group(required=True)
    options.add_argument("--once", action="store_true")
    options.add_argument("--serve", action="store_true")
    options.add_argument("--cpu-smoke", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if args.cpu_smoke:
        print(json.dumps(cpu_smoke(), ensure_ascii=False))
        return
    validate_config()
    with SessionLocal() as session:
        validate_store(session)
    if args.once:
        work_once()
    else:
        while True:
            if not work_once():
                time.sleep(3)


if __name__ == "__main__":
    main()
