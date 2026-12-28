"""业务就绪探针。公共端点只返回布尔值，管理员才能看本店脱敏检查项。"""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from . import core, llm, schema_check
from .core import Account, Actor, SessionLocal, require

router = APIRouter()
_PUBLIC_LOCK = threading.Lock()
_PUBLIC_TTL = 10.0


def storage_writable(directory: Path) -> bool:
    """在 directory（Path）创建自动删除的临时文件，返回写入并读回是否一致的 bool，卷故障抛 OSError。"""
    # 只看权限位不能发现只读挂载、配额用尽或延迟到刷盘时才出现的错误。
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".atlas-ready-") as probe:
        sample = os.urandom(16)
        probe.write(sample)
        probe.flush()
        os.fsync(probe.fileno())
        probe.seek(0)
        return probe.read() == sample


def capacity(directory: Path) -> bool:
    """检查 directory（Path）是否满足部署的剩余空间下限，返回 bool，参数非法或卷不可访问抛 ValueError、OSError。"""
    reserve = int(os.getenv("ATLAS_READY_MIN_FREE_MIB", "64"))
    return reserve > 0 and shutil.disk_usage(directory).free >= reserve * 1024 * 1024


def validate_startup() -> bool:
    """无参数，复用应用的身份、数据库、部署与来源校验，成功返回 True，非法配置抛 ValueError。"""
    core.validate_config()
    llm.mode()
    return True


class Report:
    """收集单次探测结果，只保存固定状态、必需程度和受控说明，禁止把驱动异常或配置值放进响应。"""

    def __init__(self, shop: str | None):
        """接收可选店铺字符串 shop，初始化检查集合，无返回或预期异常。"""
        self.shop = shop
        self.production = os.getenv("ATLAS_ENV") == "production"
        self.shops: set[str] = set()
        self.peers: dict = {}
        self.checks: dict[str, dict] = {}

    def record(self, key: str, status: str, note: str, required: bool = False) -> None:
        """按 key、status、note 字符串与 required 布尔值记录一项结果，无返回或预期异常。"""
        self.checks[key] = {"status": status, "required": required, "note": note}

    def check(self, key: str, probe: Callable[[], bool], note: str, required: bool = True) -> bool:
        """运行无参布尔函数 probe，用字符串 key、note 和必选标记 required 记账，返回 bool，探测异常收敛为失败。"""
        try:
            passed = probe() is True
        except Exception:
            # 不回显或记录原始异常，网络、数据库和配置异常中都可能带有凭据。
            passed = False
        self.record(key, "ok" if passed else "failed", note, required)
        return passed

    def store(self) -> bool:
        """无参数，核验正式库来源并获取本次依赖检查的店铺集合，返回是否有启用管理员，数据库或配置错误向上抛出。"""
        with SessionLocal() as session:
            core.validate_store(session)
            query = select(Account.shop_id).where(Account.enabled.is_(True), Account.role == "admin")
            if self.shop is not None:
                query = query.where(Account.shop_id == self.shop)
            self.shops = set(session.scalars(query.distinct()))
        return bool(self.shops)

    def peer(self, name: str, required: bool = True) -> None:
        """核对服务名 name（str）对检查范围内店铺的授权，required（bool）限定是否必需，无返回或预期异常。"""
        configured = self.peers.get(name, {})
        if not required and not any(shop in configured for shop in self.shops):
            self.record(name, "disabled", "未启用这项跨服务能力")
            return
        self.check(name, lambda: bool(self.shops) and self.shops.issubset(configured), "逐店检查出站授权配置", required)
        if configured:
            self.record(name + "_remote", "unknown", "未发起外部请求，目标服务可用性待联调")

    def business(self, request: Request) -> bool:
        """按 Request 的应用状态检查本仓特有依赖，返回配置解析成功标记 bool，配置异常由上层检查收敛。"""
        from .provenance import product_id

        self.check("product", lambda: bool(product_id()) and (not self.production or bool(os.getenv("ATLAS_TUNING_PRODUCT_ID"))),
                   "核对训练商品格式，正式实例须显式指定自有商品")
        self.peer("atlas-conversations", required=self.production)
        self.peer("atlas-evals", required=self.production or os.getenv("ATLAS_TUNING_REQUIRE_P03") == "1")
        for key in ("EMBED", "RERANK"):
            prefix = "ATLAS_TEI_" + key
            if os.getenv(prefix + "_URL") or os.getenv(prefix + "_MODEL"):
                url = urlsplit(os.getenv(prefix + "_URL", ""))
                valid = bool(url.hostname and (url.scheme == "https" or (
                    url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost"}))
                    and not (url.username or url.password or url.fragment or url.query) and os.getenv(prefix + "_MODEL"))
                self.check("tei_" + key.lower(), lambda: valid, "TEI 服务地址与模型版本", False)
                self.record("tei_inference", "unknown", "未发起嵌入或精排推理")
            else:
                self.record("tei_" + key.lower(), "disabled", "未启用这条 TEI 通道")
        if os.getenv("ATLAS_TUNING_GPU") == "1":
            trainer = Path(os.getenv("ATLAS_TUNING_TRAINER_PYTHON", ""))
            cache = Path(os.getenv("ATLAS_TUNING_HUB_CACHE", str(core.DATA_DIR / "hub")))
            # GPU 工作者可以与 Web 分离。只报告本实例能观察到的文件，不把队列开关当作设备就绪。
            self.check("trainer_files", lambda: trainer.is_absolute() and trainer.is_file() and os.access(trainer, os.X_OK)
                       and cache.is_absolute() and cache.is_dir(), "本实例可读取训练解释器和模型缓存目录", False)
            self.record("training_worker", "unknown", "已开放队列，未探测 GPU、工作者心跳或训练结果")
            url = urlsplit(os.getenv("ATLAS_TUNING_INFERENCE_URL", ""))
            local = url.hostname in {"localhost", "127.0.0.1", "::1"}
            valid = bool(url.hostname and not (url.username or url.password or url.query or url.fragment)
                         and url.scheme in {"http", "https"} and (local or (
                             url.scheme == "https" and os.getenv("ATLAS_TUNING_INFERENCE_TOKEN"))))
            self.check("adapter_endpoint", lambda: valid, "适配器推理地址与令牌配置，未验证产物加载", False)
        else:
            self.record("training_worker", "disabled", "未启用 GPU 队列，CPU 策略和配方导出不代表基座微调")
        return True

    def collect(self, request: Request) -> dict:
        """接收 FastAPI Request，返回必选项目汇总结论和明细字典，单项异常由 check 收敛。"""
        self.check("configuration", validate_startup, "环境、数据库类型、实例、Cookie 与双向认证配置")
        self.check("schema", lambda: not schema_check.differences(), "实际表、列、空值约束、主键与 PostgreSQL 字段类型")
        self.check("store", self.store, "来源校验通过且存在启用的管理员")
        self.check("storage", lambda: storage_writable(core.DATA_DIR), "数据卷可创建临时文件、刷盘、回读并删除")
        self.check("capacity", lambda: capacity(core.DATA_DIR), "数据卷剩余空间达到部署设置的下限")
        if self.checks["configuration"]["status"] == "ok":
            self.peers = core.configuration("ATLAS_PEERS_JSON", "{}")
            self.check("business", lambda: self.business(request), "业务模式与专用配置可解析")
        else:
            self.record("business", "unknown", "先修复启动配置再检查业务依赖", True)
        ready = all(entry["status"] == "ok" for entry in self.checks.values() if entry["required"])
        return {"ready": ready, "checks": self.checks}


def public_status(request: Request) -> bool:
    """接收 Request，在实例内缓存公共结论并限制并发探测，返回 bool，异常或冷启动竞争时保守返回 False。"""
    # 只缓存公共布尔值，不复用管理员诊断或任一店铺的配置。避免公开轮询重复刷盘或反射全库。
    state = request.app.state
    valid_until, value = getattr(state, "readiness_result", (0.0, False))
    if time.monotonic() < valid_until:
        return value
    if not _PUBLIC_LOCK.acquire(blocking=False):
        return False
    try:
        value = Report(None).collect(request)["ready"]
        state.readiness_result = (time.monotonic() + _PUBLIC_TTL, value)
        return value
    except Exception:
        return False
    finally:
        _PUBLIC_LOCK.release()


@router.get("/ready")
def ready(request: Request) -> JSONResponse:
    """接收 Request，仅返回包含 ready 布尔值的 JSONResponse，未就绪为 503，无预期异常。"""
    value = public_status(request)
    return JSONResponse({"ready": value}, status_code=200 if value else 503, headers={"Cache-Control": "no-store"})


@router.get("/api/admin/readiness")
def diagnostics(request: Request, me: Actor = Depends(require("admin"))) -> dict:
    """按 Request 与已认证管理员 me（Actor）实时核验本店，返回字典，未登录或越权由依赖抛 HTTPException。"""
    return Report(me.shop_id).collect(request)
