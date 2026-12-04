"""案例冲突复核单领域服务。

客服在相似案例检索中选中两份「文本接近但主题不同」的依据后发起人工复核。
复核单保存的是客服选中那一刻的证据快照（来源编号、来源类型、版本、主题），
后续无论检索排名如何变化、其中一条依据是否被撤回，都不能用最新排名替换
客服选中的条目。重复提交同一对选择时返回同一份复核单（幂等）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.services.base import BaseModuleService
from app.services.similar_case import (
    CONFIRMED_STATUS,
    SOURCE_CASE,
    SOURCE_INQUIRY,
    SimilarCaseService,
    make_result_key,
)
from app.store import store


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")


class CaseConflictService(BaseModuleService):
    MODULE = "case_conflict"
    ENTITY = "案例冲突复核单"
    OPERATION_TERM = "提交复核"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "咨询原文", "依据甲主题", "依据乙主题", "受理编号", "复核结论",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["咨询原文", "依据甲主题", "依据乙主题"]
    # 待复核：客服刚提交；已受理：人工复核已接单核验；已复核：出结论；已撤回：单据作废。
    STATUS_ORDER = ["待复核", "已受理", "已复核", "已撤回"]
    ACTION_RULES = {"受理复核": "已受理", "完成复核": "已复核", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---- 通用资源接口（列表/登记/动作）所需的最小骨架 ----

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["登记编号"] = entry.get("登记编号") or f"CONF-{entry['id']:04d}"
        entry["受理编号"] = entry["登记编号"]
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "受理复核":
            # 人工受理时核对两个待判断主题与实际还能继续的选中来源。
            check = self.verify_sources(entry)
            entry["status"] = "已受理"
            entry["pending"] = False
            entry["受理时间"] = _now()
            entry["来源核验"] = check
            return entry, (
                f"{self.ENTITY}已受理；"
                f"可继续依据 {check['continuable']} 份，不可继续 {check['blocked']} 份"
            )

        entry["status"] = target
        # 待复核之外的状态（已受理/已复核/已撤回）都不再是待处理。
        entry["pending"] = target == "待复核"
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    # ---- 冲突检索与复核单主流程 ----

    def search_conflicts(
        self,
        inquiry_text: str,
        *,
        source_types: list[str] | None = None,
        page: int = 1,
        size: int = 10,
    ) -> dict[str, Any]:
        """检索当前咨询的相似参考，只含已确认证据，按确定性顺序分页。"""
        return SimilarCaseService().search_candidates(
            inquiry_text, source_types=source_types, page=page, size=size,
        )

    @staticmethod
    def _selection_key(slot_a: dict[str, Any], slot_b: dict[str, Any]) -> str:
        """幂等键只取决于客服选中的两份来源编号，与排名/相似度无关。"""
        keys = sorted([slot_a["result_key"], slot_b["result_key"]])
        return "|".join(keys)

    def submit_conflict(
        self,
        inquiry_text: str,
        selected_keys: list[str],
        *,
        owner: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        """按客服选中的两个 result_key 发起冲突复核；同选择重复提交返回同一单。"""
        inquiry_text = (inquiry_text or "").strip()
        if len(inquiry_text) < 2:
            return None, "咨询原文至少需要两个字符"
        if len(selected_keys) != 2:
            return None, "必须选择两份依据才能发起案例冲突复核"
        if selected_keys[0] == selected_keys[1]:
            return None, "两份依据不能是同一条记录"

        finder = SimilarCaseService()
        evidence: list[dict[str, Any]] = []
        for key in selected_keys:
            candidate = finder.get_candidate(key)
            if candidate is None:
                return None, f"依据 {key} 不存在或不是已确认证据，请重新选择"
            evidence.append(candidate)

        topic_a = str(evidence[0].get("主题", "")).strip()
        topic_b = str(evidence[1].get("主题", "")).strip()
        if not topic_a or not topic_b:
            return None, "两份依据都必须带有可判断的主题，缺少主题的记录不能发起冲突复核"
        if topic_a == topic_b:
            return None, "两份依据主题相同，不构成主题冲突；请选择主题不同的相似案例"

        slot_a, slot_b = evidence[0], evidence[1]
        selection_key = self._selection_key(slot_a, slot_b)

        with store.edit(self.MODULE):
            # 幂等：同一对选中来源（即便排名已变、相似度变化）返回同一份复核单。
            for existing in store.rows(self.MODULE):
                if existing.get("选择键") == selection_key:
                    return existing, "该选择已提交过案例冲突复核，返回原复核单"

            rows = store.rows(self.MODULE)
            entry_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
            serial = f"CONF-{entry_id:04d}"
            entry = {
                "id": entry_id,
                "咨询原文": inquiry_text,
                "受理编号": serial,
                "登记编号": serial,
                "依据甲": self._snapshot(slot_a),
                "依据乙": self._snapshot(slot_b),
                "依据甲主题": topic_a,
                "依据乙主题": topic_b,
                "选择键": selection_key,
                "重选记录": [],
                "复核结论": "",
                "负责人": owner,
                "生效版本": "v1.0",
                "备注说明": "客服选中两份依据发起人工复核",
                "status": "待复核",
                "pending": True,
                "abnormal": False,
            }
            rows.append(entry)
        return store.find(self.MODULE, entry_id), "案例冲突复核单已提交，等待人工复核"

    @staticmethod
    def _snapshot(candidate: dict[str, Any]) -> dict[str, Any]:
        """固化客服选中那一刻的证据；之后排名变化不影响这份快照。"""
        return {
            "result_key": candidate["result_key"],
            "来源类型": candidate["来源类型"],
            "来源编号": candidate["来源编号"],
            "来源记录id": candidate.get("来源记录id"),
            "证据文本": candidate.get("证据文本", ""),
            "主题": candidate.get("主题", ""),
            "生效版本": candidate.get("生效版本", ""),
            # 提交时该证据的当前状态；后续撤回会在核验时动态识别。
            "提交时状态": candidate.get("当前状态", CONFIRMED_STATUS),
        }

    def get_conflict(self, conflict_id: int) -> dict[str, Any] | None:
        """取已受理/历史冲突，附带当时依据快照与最新可继续状态。"""
        entry = store.find(self.MODULE, conflict_id)
        if entry is None:
            return None
        detail = dict(entry)
        detail["来源核验"] = self.verify_sources(entry)
        return detail

    def verify_sources(self, entry: dict[str, Any]) -> dict[str, Any]:
        """核对两个待判断主题与实际还能继续的选中来源（不替换、不补位）。"""
        finder = SimilarCaseService()
        slots = []
        for name in ("依据甲", "依据乙"):
            snapshot = entry.get(name, {})
            key = snapshot.get("result_key", "")
            current = finder.get_candidate(key)
            # get_candidate 仅返回仍已确认的证据；返回 None 即该来源已撤回/失效。
            slots.append({
                "槽位": name,
                "result_key": key,
                "来源类型": snapshot.get("来源类型", ""),
                "来源编号": snapshot.get("来源编号", ""),
                "快照主题": snapshot.get("主题", ""),
                "快照版本": snapshot.get("生效版本", ""),
                "可继续": current is not None,
                "当前状态": current["当前状态"] if current else "已撤回",
                "当前主题": current.get("主题", "") if current else "",
            })
        return {
            "待判断主题": [entry.get("依据甲主题", ""), entry.get("依据乙主题", "")],
            "slots": slots,
            "continuable": sum(1 for slot in slots if slot["可继续"]),
            "blocked": sum(1 for slot in slots if not slot["可继续"]),
        }

    def reselect_source(
        self,
        conflict_id: int,
        slot: str,
        new_result_key: str,
    ) -> tuple[dict[str, Any] | None, str]:
        """对某一槽位人工重选来源；记录重选历史，旧快照保留，绝不按排名自动替换。"""
        if slot not in ("依据甲", "依据乙"):
            return None, "槽位只能是「依据甲」或「依据乙」"
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, conflict_id)
            if entry is None:
                return None, f"{self.ENTITY} {conflict_id} 不存在或已归档"
            if entry.get("status") == "已撤回":
                return None, "复核单已撤回，不能再重选依据"

            candidate = SimilarCaseService().get_candidate(new_result_key)
            if candidate is None:
                return None, f"依据 {new_result_key} 不存在或不是已确认证据，请重新选择"

            other = entry.get("依据乙" if slot == "依据甲" else "依据甲", {})
            if other.get("result_key") == new_result_key:
                return None, "不能与另一槽位选择同一条依据"

            old_snapshot = entry.get(slot, {})
            history = entry.setdefault("重选记录", [])
            history.append({
                "时间": _now(),
                "槽位": slot,
                "旧result_key": old_snapshot.get("result_key", ""),
                "旧来源编号": old_snapshot.get("来源编号", ""),
                "新result_key": new_result_key,
                "新来源编号": candidate.get("来源编号", ""),
            })
            entry[slot] = self._snapshot(candidate)
            entry[f"{slot}主题"] = candidate.get("主题", "")
            entry["pending"] = entry.get("status") == "待复核"
        return store.find(self.MODULE, conflict_id), f"{slot}已按客服选择重选，未使用最新排名自动替换"

    def accept_manual_review(
        self,
        conflict_id: int,
        conclusion: str,
    ) -> tuple[dict[str, Any] | None, str]:
        """人工复核凭受理编号接单：核对主题与可继续来源后给出结论。"""
        conclusion = (conclusion or "").strip()
        if not conclusion:
            return None, "复核结论不能为空"
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, conflict_id)
            if entry is None:
                return None, f"受理编号 {conflict_id} 对应的复核单不存在"
            if entry.get("status") == "已撤回":
                return None, "该复核单已撤回，不能再受理"
            check = self.verify_sources(entry)
            entry["来源核验"] = check
            entry["复核结论"] = conclusion
            entry["完成时间"] = _now()
            entry["status"] = "已复核"
            entry["pending"] = False
        return store.find(self.MODULE, conflict_id), (
            f"已核对两份待判断主题与 {check['continuable']} 份可继续来源，复核结论已记录"
        )
