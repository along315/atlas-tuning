"""集中校验训练商品、上游部署和逐行来源，避免演练语料进入正式模型。"""

import os
import re

from fastapi import HTTPException


def demo_enabled() -> bool:
    """无参数，返回是否允许使用合成数据的布尔值，无业务异常。"""
    return os.getenv("ATLAS_ENV", "development") in {"test", "development"}


def product_id(*, required: bool = True) -> str:
    """按 required 布尔开关读取 P02 商品编号，返回编号字符串或管理视图的空串，必填时缺少或非法抛 HTTPException。"""
    # 仅演练库允许默认示例商品。正式管理页要能展示缺配置状态，任何业务取数都需显式绑定。
    value = os.getenv("ATLAS_TUNING_PRODUCT_ID", "TRAVEL-01" if demo_enabled() else "")
    if not re.fullmatch(r"[A-Za-z0-9_:-]{1,80}", value):
        if not required:
            return ""
        raise HTTPException(503, "请先设置有效的训练商品编号 ATLAS_TUNING_PRODUCT_ID")
    return value


def check_source(source: str, rows: list[dict], exports: dict) -> None:
    """验证来源字符串、语料字典列表和导出凭据映射，成功返回空，来源冲突或证据不足抛 HTTPException。"""
    if demo_enabled():
        return
    # 导入时检查上游批次，加载时重新检查被冻结的凭据。旧快照不能靠更改部署环境获得正式资格。
    if source != "p02" or not isinstance(exports, dict) or set(exports) not in ({"sharegpt", "dpo"}, {"sharegpt", "dpo", "openai"}):
        raise HTTPException(409, "正式环境仅接受 P02 已批准的训练快照")
    sku = product_id()
    for proof in exports.values():
        if (not isinstance(proof, dict) or proof.get("environment") != "production"
                or proof.get("product_id") != sku or not proof.get("id")
                or not isinstance(proof.get("digest"), str) or not re.fullmatch(r"[0-9a-f]{64}", proof["digest"])
                or type(proof.get("count")) is not int or proof["count"] < 0):
            raise HTTPException(409, "缺少本商品正式 P02 导出凭据，请核对两端部署并重新导入")
    if len({v["id"] for v in exports.values()}) != len(exports):
        raise HTTPException(409, "每种训练导出必须来自独立清单")
    # 演示偏好也可能来自 P02 的预置库。先整批检查，再清洗或去重，避免错误标注被静默掩盖。
    for row in rows:
        preference = row.get("preference") if isinstance(row, dict) else None
        if (not isinstance(row, dict) or not isinstance(row.get("source"), str)
                or not re.fullmatch(r"p02/[A-Za-z0-9_-]{1,80}@[1-9][0-9]*", row["source"])
                or (preference is not None and (
                    not isinstance(preference, dict) or preference.get("label") != "human"))):
            raise HTTPException(409, "正式环境拒绝混有演示来源或非人工偏好的训练批次")
