"""固定知识快照上的语义召回、问答联合编码和同一最终 K 的对照测量。"""

from collections import Counter
from functools import lru_cache
import math
import os
from time import perf_counter
from urllib.parse import urlsplit

from fastapi import HTTPException
import httpx

from .corpus import fingerprint, plain, safe_text
from .provenance import demo_enabled, product_id


# 语义词表在训练与推理间共享。词表仅编码同义概念，不包含知识编号或目标排名。
CONCEPTS = (
    ("手册", "指南", "说明书"), ("视频", "播放", "讲解", "演示"), ("字幕", "文字版"),
    ("下载", "保存", "存到", "缓存"), ("离线", "没网", "无网络", "断网"),
    ("预约", "约好", "预订"), ("时区", "当地时间", "北京时间"),
    ("出发", "行前", "动身"), ("资料", "材料", "文件"), ("打印", "纸质"),
    ("售后", "工单", "客服", "反馈", "投诉"), ("人工", "真人", "顾问"),
    ("发票", "开票", "票据"), ("修改", "变更", "更新", "改动"),
    ("邮箱", "邮件", "电子信箱"), ("地图", "路线", "导航"), ("放大", "缩放"),
    ("同行", "家人", "同伴"), ("分享", "邀请", "转发"), ("英语", "英文", "外语"),
    ("服务包", "套餐"), ("过期", "有效期", "期限"), ("平板", "移动端", "手机"),
    ("日期", "日程", "改期"), ("领取", "激活", "开通"), ("取消", "撤销"),
    ("字幕开关", "开启字幕"), ("订单", "订单页"), ("介绍", "简介"), ("问题", "疑问"),
)
DOCUMENTS = (
    "行前手册离线阅读需提前下载文件。", "介绍视频的字幕开关位于播放器右下方。",
    "预约答疑按当地时间显示，时区见日程顶部。", "纸质指南请在资料详情页选择打印。",
    "申请发票请打开订单页的开票入口。", "订单的电子信箱可在交付设置中修改。",
    "路线地图在详情页可以放大和缩小。", "同行人使用分享链接查看获授权的日程。",
    "人工客服入口位于帮助中心底部。", "英文说明书在资料页语言选项中。",
    "服务包激活期限见订单详情。", "支持平板及手机浏览器播放讲解。",
    "订单页会保留历史开票记录。", "日程变更请先联系行程顾问。",
    "票据可下载为电子文件。", "资料库提供行前材料核对清单。",
    "预约答疑支持在确认前取消。", "指南内容修改后重新发布最新版。",
    "演示视频可选择不同清晰度。", "客服工单可以补充问题截图。",
    "套餐简介视频可用英文字幕。", "地图导航需要网络连接。",
    "分享链接到期后需要重新邀请。", "预订提醒将通过邮件发送。",
    "行前建议在出发前复核日期。", "服务包领取后可在订单页查看资料。",
    "资料下载问题可以转交客服反馈。", "手机更换后登录原账号查看手册。",
    "预约确认单可另存为纸质文件。", "讲解视频播放问题可提交工单。",
    "断网时无法播放演示视频。", "电子发票下载无需打印手册。",
)
LABELS = (
    ("没网的时候如何看指南？", (0,)), ("讲解的文字版从哪里打开？", (1,)),
    ("预订行前答疑是按什么时区？", (2,)), ("纸质说明书怎么获取？", (3,)),
    ("在哪里申请票据？", (4,)), ("怎样变更收件邮箱？", (5,)),
    ("如何把行程路线缩放？", (6,)), ("怎样让家人看到我的日程？", (7,)),
    ("我想转真人帮我处理疑问。", (8,)), ("有英语指南吗？", (9,)),
    ("套餐何时过期？", (10,)), ("移动端能看演示吗？", (11,)),
    ("播放出问题时怎么反馈？", (19, 29)), ("我想确认订单和开票记录。", (4, 12)),
    ("我下载了发票和行前材料，怎么把电子指南变成纸质版？", (3,)),
    ("出发前想把路线发给同伴一起看，怎么操作？", (7,)),
    ("订单页显示预订成功，行前换了邮箱能修改吗？", (5,)),
    ("讲解有英文字幕，我想看英文的纸质指南，哪能换语言？", (9,)),
    ("平板在飞机上没信号还能播讲解吗？", (30,)),
    ("开票的电子文件拿到了，要把说明书一起印出来吗？", (31,)),
    ("电子资料已经保存了，新的说明书发布后会怎么更新？", (17,)),
    ("我不想找人工客服，能在手机上查看换设备前的资料吗？", (27,)),
)
DIM = 128


def tokens(text: str) -> list[int]:
    """把 text 字符串分解为语义词与低权重字特征编号列表，不依赖评测标注，无业务异常。"""
    cleaned = plain(text)
    concepts = [i for i, variants in enumerate(CONCEPTS) if any(term in cleaned for term in variants)]
    return concepts + [len(CONCEPTS) + ord(ch) % (DIM - len(CONCEPTS)) for ch in cleaned]


def normalize(vector: list[float]) -> list[float]:
    """校验 vector 浮点数组并返回单位向量，空值、非数或无效范数抛 ValueError。"""
    if not vector or not all(type(v) in (float, int) and abs(v) < 1e10 for v in vector):
        raise ValueError("向量数值无效")
    norm = math.sqrt(sum(value ** 2 for value in vector))
    if not norm:
        raise ValueError("向量长度为零")
    return [value / norm for value in vector]


def embedding(text: str) -> list[float]:
    """将 text 字符串转成固定维语义向量列表，空输入抛 ValueError。"""
    vector = [0.0] * DIM
    for token, count in Counter(tokens(text)).items():
        vector[token] = count * (1.0 if token < len(CONCEPTS) else 0.25)
    return normalize(vector)


def joint_features(query: str, document: str) -> tuple[float, ...]:
    """对 query 和 document 两字符串执行单层联合注意力，返回定长池化特征元组，无业务异常。"""
    left, right = tokens(query), tokens(document)
    pair = left + right
    # 自有长文档可能让逐词遍历全文的成本呈平方增长，先按词频聚合相同注意力项。
    pair_counts = Counter(pair)
    fractions = []
    for side, start in ((left, len(left)), (right, 0)):
        pooled = [[], []]
        opposite = right if start else left
        opposite_counts = Counter(opposite)
        for token in side:
            # 同一个联合序列内用概念独热向量作 Q/K，段标志作 V。按相等项数合并指数项，
            # 与逐个计算 softmax 等价，能保留另一段对于当前词的注意力份额。
            same = pair_counts[token]
            match = opposite_counts[token]
            boost = math.exp(5) - 1
            attention = (len(opposite) + match * boost) / (len(pair) + same * boost)
            pooled[int(token >= len(CONCEPTS))].append(attention)
        fractions.extend(sum(values) / len(values) if values else 0.0 for values in pooled)
    return (1.0, *fractions, float("无法" in document or "无需" in document))


@lru_cache(maxsize=1)
def train_head() -> tuple[float, ...]:
    """无参数，用独立合成正负对训练二分类读出层并返回只读权重元组，无业务异常。"""
    # 每个训练主题只使用抽象短语，正负例均不读取 LABELS 或快照正文。
    pairs = []
    for i, concept in enumerate(CONCEPTS):
        related = CONCEPTS[(i + 3) % len(CONCEPTS)]
        other = CONCEPTS[(i + 7) % len(CONCEPTS)]
        question = f"怎么{concept[0]}{related[0]}"
        for text, target in ((f"可选择{concept[-1]}{related[-1]}", 1),
                             (f"{other[-1]}可选择{related[-1]}", 0),
                             (f"无法{other[0]}{concept[-1]}", 0)):
            pairs.append((joint_features(question, text), target))
    weights = [0.0] * len(pairs[0][0])
    for _ in range(60):
        for vec, target in pairs:
            prob = 1 / (1 + math.exp(-sum(w * v for w, v in zip(weights, vec))))
            for index, value in enumerate(vec):
                weights[index] += 0.1 * (target - prob) * value
    return tuple(weights)


def local_scores(query: str, texts: list[str]) -> list[float]:
    """将 query 字符串与 texts 候选字符串列表逐对联合编码，返回相关性分数列表，无业务异常。"""
    weights = train_head()
    return [sum(w * v for w, v in zip(weights, joint_features(query, text))) for text in texts]


def tei_post(kind: str, payload: dict) -> list:
    """用 kind 字符串选择部署侧固定 TEI 端点，发送 payload 字典并返回列表，配置或网络异常抛 HTTPException。"""
    root = os.getenv(f"ATLAS_TEI_{kind.upper()}_URL", "").rstrip("/")
    try:
        url = urlsplit(root)
        if (not url.hostname or url.scheme not in ("http", "https") or url.username or url.query
                or url.fragment or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))):
            raise HTTPException(503, "请配置 HTTPS 或本机 TEI 推理端点")
        with httpx.Client(timeout=httpx.Timeout(5, connect=2), follow_redirects=False, trust_env=False) as client:
            res = client.post(f"{root}/{kind}", json=payload)
            res.raise_for_status()
            if len(res.content) > 8_000_000:
                raise ValueError("推理响应过大")
            result = res.json()
            if not isinstance(result, list):
                raise ValueError("非数组响应")
            return result
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise HTTPException(502, f"TEI {kind} 调用失败，请核对模型类型和服务状态") from exc


def tei_embed(texts: list[str]) -> list[list[float]]:
    """为 texts 字符串列表批量取向量，返回归一化矩阵，维度或数量错误抛 HTTPException。"""
    result = tei_post("embed", {"inputs": texts})
    try:
        if (len(result) != len(texts) or any(not isinstance(row, list) for row in result)
                or len({len(row) for row in result}) != 1 or len(result[0]) > 8192):
            raise ValueError("向量维度不一致")
        return [normalize(v) for v in result]
    except (ValueError, IndexError) as exc:
        raise HTTPException(502, "TEI 召回向量缺失、不可比或含非有限值") from exc


def tei_scores(query: str, texts: list[str]) -> list[float]:
    """请求 TEI 对 query 字符串和 texts 候选列表精排，返回按原顺序对齐的分数列表，索引或数值异常抛 HTTPException。"""
    result = tei_post("rerank", {"query": query, "texts": texts, "raw_scores": False})
    try:
        scores = {}
        for item in result:
            index, score = item["index"], item["score"]
            if type(index) is not int or type(score) not in (int, float) or not 0 <= score <= 1:
                raise ValueError("结果值无效")
            scores[index] = score
        if len(result) != len(texts) or set(scores) != set(range(len(texts))):
            raise ValueError("结果缺少候选")
        return [scores[i] for i in range(len(texts))]
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(502, "TEI 精排分数或候选索引无效") from exc


def inputs(documents: list[dict] | None, questions: list[dict] | None) -> tuple[dict, list, str, str]:
    """将 documents 可空文档列表与 questions 可空题库列表转为文档映射、题目、来源和摘要，非法输入抛 HTTPException。"""
    if documents is None and questions is None:
        if not demo_enabled():
            raise HTTPException(422, "正式精排实验需要提交本店文档和标注问题")
        docs = {f"K{i:02d}": text for i, text in enumerate(DOCUMENTS)}
        labels = [(q, [f"K{i:02d}" for i in ids]) for q, ids in LABELS]
        return docs, labels, "synthetic", fingerprint([DOCUMENTS, LABELS])
    if not documents or not questions:
        raise HTTPException(422, "文档与问题必须同时提交")
    try:
        docs = {item["id"]: safe_text(item["text"]) for item in documents}
        labels = [(item["question"], item["expected"]) for item in questions]
        if (len(docs) != len(documents) or len(set(map(plain, docs.values()))) != len(docs)
                or any(not plain(row["text"]) or docs[row["id"]] != row["text"] for row in documents)):
            raise ValueError("知识库存在重复编号、重复正文或空白内容")
        if len({plain(q) for q, _ in labels}) != len(questions):
            raise ValueError("题目重复，拒绝重复加权")
        for question, expected in labels:
            if (safe_text(question) != question or not plain(question)
                    or not set(expected) <= set(docs) or len(set(expected)) != len(expected)):
                raise ValueError("标注含未知或重复知识编号，或问题无效")
    except ValueError as exc:
        raise HTTPException(422, "请检查敏感内容、重复问题、文档与标注编号") from exc
    # 文档顺序决定同分时的排名，必须作为快照的一部分冻结。
    return docs, labels, "custom", fingerprint([list(docs.items()), labels])


def decision(details: list[dict]) -> dict:
    """从 details 逐题结果列表计算非退化选择并返回原因字典，缺少必要字段抛 KeyError。"""
    regressions = sum(bool((set(row["expected"]) & set(row["before"])) - set(row["after"])) for row in details)
    has_hit = any(set(row["expected"]) & set(row["after"]) for row in details)
    # 整体均值上升也可能掩盖一条重要知识消失，保留逐题证据并整批退回原序。
    accepted = not regressions and has_hit
    return {"accepted": accepted, "regressions": regressions,
            "selected": "reranked" if accepted else "baseline",
            "reason": ("精排未丢失原有相关文档" if accepted else
                       "精排丢失原有相关文档，保留粗召回前五" if regressions else "没有命中标注，保留粗召回前五")}


def evaluate(mode: str = "cpu", documents: list[dict] | None = None, questions: list[dict] | None = None) -> dict:
    """按 mode 字符串、documents 和 questions 可空列表运行同快照对照，返回明细与统计字典，数据或推理异常抛 HTTPException。"""
    docs, labels, source, snapshot = inputs(documents, questions)
    # 先核对部署商品，再允许用户提交的文档进入外部向量服务。
    sku = product_id()
    ids = list(docs)
    external = mode == "tei"
    if external and not all(os.getenv(f"ATLAS_TEI_{kind}_MODEL") for kind in ("EMBED", "RERANK")):
        raise HTTPException(503, "请配置 TEI 嵌入与精排模型的精确版本")
    index_start = perf_counter()
    vectors = tei_embed(list(docs.values())) if external else [embedding(text) for text in docs.values()]
    index_ms = (perf_counter() - index_start) * 1000
    details = []
    for question, expected in labels:
        start = perf_counter()
        vector = tei_embed([question])[0] if external else embedding(question)
        if len(vector) != len(vectors[0]):
            raise HTTPException(502, "索引与查询向量维度不同，停止对照")
        similarities = [sum(a * b for a, b in zip(vector, doc)) for doc in vectors]
        recalled = sorted(range(len(ids)), key=similarities.__getitem__, reverse=True)[:20]
        baseline_ms = (perf_counter() - start) * 1000
        texts = [docs[ids[i]] for i in recalled]
        scores = tei_scores(question, texts) if external else local_scores(question, texts)
        after = [recalled[i] for i in sorted(range(len(recalled)), key=scores.__getitem__, reverse=True)[:5]]
        elapsed_ms = (perf_counter() - start) * 1000
        details.append({
            "question": question, "expected": expected,
            "recalled": [ids[i] for i in recalled], "before": [ids[i] for i in recalled[:5]],
            "after": [ids[i] for i in after], "baseline_ms": baseline_ms, "reranked_ms": elapsed_ms,
            "similarities": [similarities[i] for i in recalled], "scores": scores,
        })

    def summary(key: str, timing: str) -> dict:
        """按 key 排名列和 timing 毫秒列聚合，返回同标注微平均召回及问题命中字典，无业务异常。"""
        counts = [len(set(row["expected"]) & set(row[key])) for row in details]
        total = len(details)
        hits = sum(bool(count) for count in counts)
        return {"hits": hits, "total": total, "hit_rate": hits / total,
                "recall": sum(counts) / sum(len(row["expected"]) for row in details),
                "latency_ms": sum(row[timing] for row in details) / total}

    verdict = decision(details)
    for detail in details:
        detail["selected"] = detail["after"] if verdict["accepted"] else detail["before"]
    return {"source": source, "product_id": sku, "snapshot": snapshot, "decision": verdict,
            "queries": len(details), "k": 5, "recall_k": 20,
            "encoder": os.environ["ATLAS_TEI_EMBED_MODEL"] if external else "中文同义概念向量 v1",
            "reranker": os.environ["ATLAS_TEI_RERANK_MODEL"] if external else "单层联合注意力 CPU v1",
            "dimension": len(vectors[0]), "metric": "cosine", "mode": mode, "index_ms": index_ms,
            "baseline": summary("before", "baseline_ms"), "reranked": summary("after", "reranked_ms"),
            "retrieval": summary("recalled", "baseline_ms"), "details": details,
            "documents": docs}
