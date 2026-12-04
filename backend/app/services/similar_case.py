"""相似案例领域服务：基于 TF-IDF 相似度查找历史案例，辅助客服判断分类参考。

检索候选只允许来自「已确认」的咨询登记或正式案例，草稿、待确认、已撤回
一律不进入候选池。每条候选携带与当前排名解耦的稳定 result_key，客服选中
的依据始终按 result_key / 登记编号绑定，同分换页不会错绑到另一条结果。
"""
from __future__ import annotations

from collections import Counter
from math import log, sqrt
import re
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


def _sim_tokenize(text: str) -> Counter:
    chunks = re.findall(r"[㐀-鿿]+|[a-z0-9]+", text.lower())
    tokens: Counter = Counter()
    for chunk in chunks:
        if chunk.isascii() or len(chunk) == 1:
            tokens[chunk] += 1
        else:
            for i in range(len(chunk) - 1):
                tokens[chunk[i : i + 2]] += 1
    return tokens


def _sim_score(a: str, b: str) -> float:
    """计算两段文本的 TF-IDF 余弦相似度。"""
    ta = _sim_tokenize(a)
    tb = _sim_tokenize(b)
    # Document frequency: how many docs each term appears in
    df = Counter()
    for term in set(ta):
        df[term] += 1
    for term in set(tb):
        df[term] += 1
    n = 2
    idf = {t: log((n + 1) / max(c, 1)) for t, c in df.items()}
    va = {t: (1 + log(c)) * idf[t] for t, c in ta.items()}
    vb = {t: (1 + log(c)) * idf[t] for t, c in tb.items()}
    dot = sum(v * vb.get(t, 0) for t, v in va.items())
    na = sqrt(sum(v * v for v in va.values()))
    nb = sqrt(sum(v * v for v in vb.values()))
    return dot / (na * nb) if na and nb else 0.0


# 来源类型常量：咨询登记与正式案例必须显式区分，
# 不得把咨询的「登记编号」塞进参考分类字段。
SOURCE_INQUIRY = "咨询记录"
SOURCE_CASE = "正式案例"
CONFIRMED_STATUS = "已确认"
# 同文/近义候选的最低门槛；完全同文（相似度 1.0）天然通过。
SIMILARITY_THRESHOLD = 0.1


def inquiry_topic(inquiry: dict[str, Any]) -> str:
    """取一条咨询登记当前的主题。

    优先用预测记录备注里的显式关联「咨询INQU-{id}」，这样同文出自不同咨询时
    各取各的主题；没有显式关联时才回退到按咨询内容匹配最新一条未撤回预测。
    """
    content = str(inquiry.get("咨询内容", ""))
    try:
        ref = f"咨询INQU-{int(inquiry.get('id', 0)):04d}"
    except (TypeError, ValueError):
        ref = ""

    if ref:
        linked = [
            row for row in store.rows("intent_predict")
            if row.get("status") != "已撤回" and ref in str(row.get("备注说明", ""))
        ]
        if linked:
            latest = max(linked, key=lambda row: int(row.get("id", 0)))
            label = str(latest.get("预测分类", "")).strip()
            if label:
                return label

    predictions = [
        row for row in store.rows("intent_predict")
        if row.get("原始咨询") == content and row.get("status") != "已撤回"
    ]
    if predictions:
        latest = max(predictions, key=lambda row: int(row.get("id", 0)))
        label = str(latest.get("预测分类", "")).strip()
        if label:
            return label
    return ""


def make_result_key(source_type: str, serial: str) -> str:
    """稳定检索键：只依赖来源类型与来源编号，不随相似度排名变化。"""
    prefix = "inq" if source_type == SOURCE_INQUIRY else "case"
    return f"{prefix}:{serial}"


class SimilarCaseService(BaseModuleService):
    MODULE = "similar_case"
    ENTITY = "历史案例"
    OPERATION_TERM = "匹配案例"
    ACTION_HOLD = None
    LIST_FIELDS = ["参考咨询", "参考分类", "相似度分值", "匹配日期", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["参考咨询", "参考分类", "相似度分值"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"匹配案例": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _collect_candidates(
        self,
        inquiry_text: str,
        *,
        source_types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """对已确认证据打分，返回带稳定 result_key 的候选（未排序）。

        只收录已确认的咨询登记与已确认的正式案例；草稿、待确认、已撤回
        的记录在进入相似度计算前就被剔除。
        """
        allowed = set(source_types) if source_types else {SOURCE_INQUIRY, SOURCE_CASE}
        scored: list[dict[str, Any]] = []

        if SOURCE_INQUIRY in allowed:
            for inq in store.rows("inquiry"):
                if inq.get("status") != CONFIRMED_STATUS:
                    continue
                content = str(inq.get("咨询内容", ""))
                if not content:
                    continue
                sim = _sim_score(inquiry_text, content)
                if sim <= SIMILARITY_THRESHOLD:
                    continue
                serial = str(inq.get("登记编号", "")).strip()
                scored.append({
                    "result_key": make_result_key(SOURCE_INQUIRY, serial),
                    "来源类型": SOURCE_INQUIRY,
                    "来源编号": serial,
                    "来源记录id": int(inq.get("id", 0)),
                    "证据文本": content,
                    # 主题来自预测，咨询登记编号不能被当作参考分类。
                    "主题": inquiry_topic(inq),
                    "参考分类": inquiry_topic(inq),
                    "生效版本": inq.get("生效版本", ""),
                    "相似度分值": round(sim, 4),
                })

        if SOURCE_CASE in allowed:
            for case in store.rows(self.MODULE):
                if case.get("status") != CONFIRMED_STATUS:
                    continue
                ref = str(case.get("参考咨询", ""))
                if not ref:
                    continue
                sim = _sim_score(inquiry_text, ref)
                if sim <= SIMILARITY_THRESHOLD:
                    continue
                serial = str(case.get("登记编号", "")).strip()
                scored.append({
                    "result_key": make_result_key(SOURCE_CASE, serial),
                    "来源类型": SOURCE_CASE,
                    "来源编号": serial,
                    "来源记录id": int(case.get("id", 0)),
                    "证据文本": ref,
                    "主题": str(case.get("参考分类", "")).strip(),
                    "参考分类": str(case.get("参考分类", "")).strip(),
                    "生效版本": case.get("生效版本", ""),
                    "相似度分值": round(sim, 4),
                })

        return scored

    @staticmethod
    def _rank(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """确定性排序：相似度降序，同分时按稳定键升序，保证换页不错绑。"""
        ordered = sorted(
            candidates,
            key=lambda item: (-float(item["相似度分值"]), item["result_key"]),
        )
        for index, item in enumerate(ordered, start=1):
            item["排名"] = index
            item["相似度分值"] = str(item["相似度分值"])
        return ordered

    def search_candidates(
        self,
        inquiry_text: str,
        *,
        source_types: list[str] | None = None,
        page: int = 1,
        size: int = 10,
    ) -> dict[str, Any]:
        """按确认状态与来源检索冲突参考，带分页与稳定绑定键。"""
        candidates = self._rank(self._collect_candidates(inquiry_text, source_types=source_types))
        total = len(candidates)
        start = (page - 1) * size
        page_items = candidates[start:start + size]
        return {
            "items": page_items,
            "total": total,
            "page": page,
            "size": size,
        }

    def get_candidate(self, result_key: str) -> dict[str, Any] | None:
        """按稳定 result_key 取回当前证据；已撤回/非确认状态返回 None。"""
        if ":" not in result_key:
            return None
        prefix, serial = result_key.split(":", 1)
        if prefix == "inq":
            rows = [
                row for row in store.rows("inquiry")
                if row.get("status") == CONFIRMED_STATUS
                and str(row.get("登记编号", "")).strip() == serial
            ]
            if not rows:
                return None
            inq = rows[0]
            return {
                "result_key": result_key,
                "来源类型": SOURCE_INQUIRY,
                "来源编号": serial,
                "来源记录id": int(inq.get("id", 0)),
                "证据文本": str(inq.get("咨询内容", "")),
                "主题": inquiry_topic(inq),
                "生效版本": inq.get("生效版本", ""),
                "当前状态": inq.get("status", ""),
            }
        if prefix == "case":
            rows = [
                row for row in store.rows(self.MODULE)
                if row.get("status") == CONFIRMED_STATUS
                and str(row.get("登记编号", "")).strip() == serial
            ]
            if not rows:
                return None
            case = rows[0]
            return {
                "result_key": result_key,
                "来源类型": SOURCE_CASE,
                "来源编号": serial,
                "来源记录id": int(case.get("id", 0)),
                "证据文本": str(case.get("参考咨询", "")),
                "主题": str(case.get("参考分类", "")).strip(),
                "生效版本": case.get("生效版本", ""),
                "当前状态": case.get("status", ""),
            }
        return None

    def find_similar(self, inquiry_text: str, top_k: int = 5) -> list[dict[str, Any]]:
        """查找与咨询文本最相似的已确认历史案例（保留旧接口形状）。"""
        result = self.search_candidates(inquiry_text, page=1, size=top_k)
        legacy: list[dict[str, Any]] = []
        for item in result["items"]:
            legacy.append({
                "参考咨询": item["证据文本"],
                # 旧字段语义保持为「主题/参考分类」，绝不放咨询登记编号。
                "参考分类": item["主题"],
                "相似度分值": item["相似度分值"],
                "source_type": item["来源类型"],
                "result_key": item["result_key"],
                "来源编号": item["来源编号"],
                "主题": item["主题"],
            })
        return legacy
