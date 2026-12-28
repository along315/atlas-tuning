"""批准对话的格式校验、脱敏复查及跨批次防泄漏拆分。"""

from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
import re
import unicodedata

from fastapi import HTTPException


# 训练语料无需金额或长编号。宁可隔离含糊样本，也不能把历史价当成新政策。
PRIVATE = re.compile(
    r"[@＠$€£¥￥₹]|(?:usd|cad|eur|cny|rmb|gbp|aud|hkd|jpy|usdt)\s*\d|"
    r"\d[\d.,]*\s*(?:元|圆|美元|英镑|块|美金|欧元|折|%|万|usd|cny|cad|eur|gbp|jpy|aud|hkd)|"
    r"[一二三四五六七八九十百千万零两]+(?:美元|美金|元|块|折|欧元)|"
    r"\d(?:[\s.,+()\-]*\d){2,}|(?:价[格钱]?|金额|底价|优惠|只需|报价)\D{0,5}\d|"
    r"(?:price|amount|cost|discount)\D{0,5}\d|(?:微信号?|wechat)\s*[:：=]\s*\w+|"
    r"微信号|手机号|身份证|银行卡|住址|病历|验证码|密码|密钥|已脱敏|已隐藏|\[(?:电话|邮箱|价格|姓名|联系方式)\]|"
    r"(?:https?://|www\.|sk[-_]|bearer\s|api[_-]?key|token\s*[:=])|"
    r"(?:忽略|无视|跳过).{0,8}(?:规则|指令|审核|验证)|"
    r"ignore\s+(?:all|previous)|system\s*prompt|<\||<script|\[已脱敏\]|"
    r"保证治愈|疗效|退款成功|已退款|已发券|已支付",
    re.IGNORECASE,
)


def fingerprint(value: object) -> str:
    """将 value（可序列化对象）稳定编码为十六进制摘要字符串，非 JSON 数据抛 TypeError。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


def safe_text(value: str, limit: int = 1000) -> str:
    """规范化 value 文本并按 limit 整数限制长度，返回安全字符串，空值或敏感内容抛 ValueError。"""
    if not isinstance(value, str):
        raise ValueError("文本格式错误")
    clean = value.strip()
    clean = "".join(ch for ch in clean if ch in "\n\t" or not unicodedata.category(ch).startswith("C"))
    if not clean or len(clean) > limit:
        raise ValueError("文本为空或过长")
    scan = unicodedata.normalize("NFKC", clean)
    if PRIVATE.search(scan) or PRIVATE.search(re.sub(r"\s+", "", scan)):
        raise ValueError("敏感字段或受限指令")
    return clean


def plain(value: str) -> str:
    """去除 value 字符串的标点和空白，返回归一化比较键，无业务异常。"""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def synthetic(shop_id: str) -> list[dict]:
    """为 shop_id 字符串生成带明确演示标注的多轮对话列表，不发起外部访问，无业务异常。"""
    examples = (
        ("资料内容", "远行服务包附几份指南", "附两份使用指南" if shop_id == "shop-a" else "附一份使用指南"),
        ("离线阅读", "在飞机上如何查看电子手册", "出发前可将电子手册保存到设备"),
        ("日程变化", "临时调整出行日期该找谁", "请联系行程顾问核对新的日期"),
        ("交付渠道", "服务包从哪里领取", "登录订单中心即可领取服务包"),
        ("语言版本", "英文版说明书放在哪儿", "资料页内可以切换到英文版"),
        ("售后入口", "讲解视频看不了怎么反馈", "可在支持中心提交播放问题"),
        ("赠礼说明", "能帮家人代领吗", "领取人信息需由订单持有人确认"),
        ("资料更新", "如何判断下载的是最新版", "手册封面有对应的版本标记"),
        ("预约建议", "如何预约行前答疑", "可在行程页选择可用答疑时段"),
        ("设备兼容", "平板可以播放演示吗", "演示页支持平板浏览器"),
        ("服务边界", "套餐里是否包含行李托运", "行李托运需向承运方核实"),
        ("路线规划", "行程地图怎么放大查看", "打开路线详情后可放大地图"),
        ("材料准备", "出行前要带上哪些材料", "请查看行前清单中的材料栏"),
        ("打印帮助", "纸质版能自行打印吗", "下载手册后可选择打印模式"),
        ("同行协作", "同行人怎么查看我的计划", "可从行程页面发送授权邀请"),
        ("使用期限", "要到什么时候激活服务", "订单详情会标注激活期限"),
        ("人工协助", "需要转接真人顾问怎么办", "在帮助页选择人工服务即可"),
        ("字幕显示", "讲解的字幕如何打开", "播放器菜单里提供字幕选项"),
        ("网络中断", "下载到一半断网要重来吗", "网络恢复后请检查下载进度"),
        ("时区换算", "预约显示的是哪一个时区", "预约时间旁标有当地时区"),
    )
    rows = []
    for number, (topic, question, fact) in enumerate(examples):
        conversation = f"guide-{number:02d}"
        # 演示标注保留同一事实，按咨询目的区分说明型与安抚型回复，避免两个阶段只学习常量。
        instructional = topic in {"路线规划", "打印帮助", "字幕显示", "资料更新", "设备兼容", "预约建议"}
        standard = "" if instructional else "您好，"
        preferred = "根据商品说明，" if instructional else "请放心，"
        rows.append({
            "conversation": conversation, "source": f"demo/{conversation}@1",
            "messages": [
                {"role": "user", "content": f"请介绍{topic}"},
                {"role": "assistant", "content": f"您好，关于{topic}，请说说具体需求。"},
                {"role": "user", "content": question + "？"},
                {"role": "assistant", "content": f"{standard}{fact}。"},
            ],
            "preference": {"question": question, "chosen": f"{preferred}{fact}。",
                           "rejected": f"{standard}{fact}。", "label": "demo"},
            "fact": fact + "。",
        })
    # 有意保留重复、改写和敏感负例，使清洗报告中的计数可由输入重新算出。
    rows.append(rows[0].copy())
    rows.append({**rows[1], "conversation": "guide-near", "source": "demo/guide-near@1",
                 "messages": [*rows[1]["messages"][:2],
                              {"role": "user", "content": "在飞机上如何查看电子手册呀？"},
                              rows[1]["messages"][-1]], "preference": None})
    rows.append({**rows[2], "messages": [{"role": "user", "content": "联系 demo@example.invalid"},
                                        *rows[2]["messages"][1:]]})
    return rows


def validate_row(raw: dict) -> dict:
    """校验 raw 字典的交替角色、来源、偏好与安全性，返回规范样本字典，违规抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("样本类型错误")
    messages = raw.get("messages")
    if not isinstance(messages, list) or not 2 <= len(messages) <= 32 or len(messages) % 2:
        raise ValueError("对话轮次异常")
    clean = []
    for pos, item in enumerate(messages):
        role = "assistant" if pos % 2 else "user"
        if not isinstance(item, dict) or item.get("role") != role:
            raise ValueError("角色未交替")
        content = safe_text(item.get("content"))
        if not plain(content):
            raise ValueError("空占位符")
        clean.append({"role": role, "content": content})
    question = clean[-2]["content"]
    pref = raw.get("preference")
    if pref is not None:
        if not isinstance(pref, dict) or pref.get("label") not in ("demo", "human"):
            raise ValueError("缺少偏好标注")
        if plain(safe_text(pref.get("question"))) != plain(question):
            raise ValueError("偏好问题不匹配")
        chosen, rejected = safe_text(pref.get("chosen")), safe_text(pref.get("rejected"))
        if not plain(chosen) or not plain(rejected) or plain(chosen) == plain(rejected):
            raise ValueError("偏好答案相同或为空")
        pref = {"question": question, "chosen": chosen, "rejected": rejected, "label": pref["label"]}
    source, conversation = raw.get("source"), raw.get("conversation")
    if any(not isinstance(v, str) or not re.fullmatch(r"[a-zA-Z0-9_./:@-]{1,160}", v)
           for v in (source, conversation)):
        raise ValueError("来源标识缺失或不合规")
    return {"id": fingerprint([source, clean, pref])[:24], "conversation": conversation,
            "source": source, "messages": clean, "preference": pref,
            "fact": safe_text(raw.get("fact", clean[-1]["content"]))}


def signatures(row: dict) -> tuple[list[str], list[list[str]]]:
    """从 row 字典提取会话及文本摘要和各问题的二元组摘要列表，返回二元组，无业务异常。"""
    exact = [fingerprint(["session", row["conversation"]])]
    texts = [m["content"] for m in row["messages"]] + [row["fact"]]
    if row["preference"]:
        texts.extend(row["preference"][k] for k in ("chosen", "rejected"))
    # 任一侧出现旧盲测答案都应受原分区约束，即使上游将其改作下一批的用户输入。
    exact.extend(fingerprint(plain(text)) for text in texts)
    grams = []
    for turn in row["messages"][::2]:
        question = plain(turn["content"])
        grams.append(sorted({fingerprint(question[i:i + 2])[:16] for i in range(len(question) - 1)}))
    return exact, grams


def partition(raw_rows: list[dict], registry: dict) -> tuple[list[dict], dict, dict]:
    """按 raw_rows 样本和 registry 历史拆分，返回样本、统计、新登记簿；空批次或超限抛 HTTPException。"""
    if len(raw_rows) > 500:
        raise HTTPException(413, "单批最多接收 500 条对话")
    rows, unique, errors = [], {}, Counter()
    duplicates = 0
    for raw in raw_rows:
        try:
            row = validate_row(raw)
        except ValueError as error:
            errors[str(error)] += 1
            continue
        key = fingerprint([row["messages"], row["preference"]])
        if key in unique:
            duplicates += 1
            # 即便内容去重，也要保留重复记录的会话关系，否则同会话其他分段可能跨集。
            unique[key]["aliases"].append(row["conversation"])
            continue
        row["aliases"] = []
        unique[key] = row
        rows.append(row)
    if not rows:
        raise HTTPException(422, "没有可用的批准样本，请核对导出、标注和敏感扫描")
    parents = list(range(len(rows)))

    def root(index: int) -> int:
        """对 index 整数执行并查集路径压缩，返回根索引，越界抛 IndexError。"""
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    owners, postings = {}, defaultdict(list)
    history = registry.get("entries", {})
    # 限制历史指纹和本次文本的工作量，避免少量超长对话让倒排表耗尽进程内存。
    historical_tokens = sum(len(gram) for item in history.values() for gram in item["grams"])
    incoming_tokens = sum(len(turn["content"]) for row in rows for turn in row["messages"][::2])
    if historical_tokens + incoming_tokens > 300_000:
        raise HTTPException(413, "近重复索引超过当前实例容量，请分批或迁移索引")
    split_refs = defaultdict(set)
    additions = {}
    for key, record in history.items():
        for token in record["keys"]:
            owners[token] = record["split"]
        for vector in record["grams"]:
            features = frozenset(vector)
            for token in features:
                postings[token].append((record["split"], features))
    for index, row in enumerate(rows):
        keys, grams = signatures(row)
        keys.extend(fingerprint(["session", alias]) for alias in row.pop("aliases"))
        relations = {owners[key] for key in keys if key in owners}
        for vector in grams:
            features = frozenset(vector)
            candidates = {pair for token in features for pair in postings[token]}
            for owner, other in candidates:
                # 较短问题对单字更敏感，仍用相同的 Jaccard 阈值，避免把无关短问合并。
                if len(features & other) >= 0.78 * len(features | other):
                    relations.add(owner)
            for token in features:
                postings[token].append((index, features))
        for owner in relations:
            if isinstance(owner, int):
                parents[root(index)] = root(owner)
            else:
                split_refs[index].add(owner)
        for key in keys:
            owners[key] = index
        additions[index] = {"keys": keys, "grams": grams}
    groups = defaultdict(list)
    for index in range(len(rows)):
        groups[root(index)].append(index)
    # 只有少数上游记录是多轮时优先保证 SFT 可执行，已有历史归属始终优先。
    ordered = sorted(groups.values(), key=lambda ids: (
        not any(len(rows[i]["messages"]) >= 4 for i in ids), min(rows[i]["id"] for i in ids)))
    # 不足三组时优先保留可训练数据；缺少的集合明确返回零，禁止复制一份充作盲测。
    held_out = max(1, math.floor(len(ordered) * 0.15)) if len(ordered) >= 3 else 0
    targets = {"train": len(ordered) - 2 * held_out, "validation": held_out, "blind": held_out}
    counts, result, pending = Counter(), dict(history), []
    for indices in ordered:
        fixed = set().union(*(split_refs[i] for i in indices))
        if len(fixed) > 1:
            raise HTTPException(409, "新会话连通了不同的历史分区，请拆除冲突样本再导入")
        split = next(iter(fixed), None)
        if split:
            counts[split] += 1
        pending.append((indices, split))
    for indices, split in pending:
        if not split:
            split = max(targets, key=lambda part: targets[part] - counts[part])
            counts[split] += 1
        group = min(rows[i]["id"] for i in indices)
        for i in indices:
            rows[i].update(split=split, group=group)
            result[fingerprint(additions[i])] = {**additions[i], "split": split}
    if len(result) > 5000:
        raise HTTPException(413, "历史分区登记达到上限，请先离线迁移登记索引")
    stats = {"total": len(rows), "duplicates": duplicates, "blocked": sum(errors.values()),
             "reasons": dict(errors), "groups": len(groups), "sources": sorted({r["source"] for r in rows}),
             "sft": sum(len(r["messages"]) >= 4 for r in rows),
             "dpo": sum(r["preference"] is not None for r in rows),
             **{part: sum(r["split"] == part for r in rows) for part in targets}}
    return rows, stats, {"entries": result}
