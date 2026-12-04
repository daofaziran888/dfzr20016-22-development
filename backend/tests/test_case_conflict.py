"""案例冲突复核单的端到端领域测试。

覆盖需求要点：
- 只检索已确认证据，草稿/已撤回不混入；可按来源（咨询记录/正式案例）过滤。
- 同文出自不同咨询或正式案例时按各自编号呈现，咨询登记编号不被当成参考分类。
- 相似度同分排序与换页时，已选依据按稳定 result_key 绑定，不错绑到另一条。
- 同一对选择重复提交返回同一份复核单，不随相似度排名自动替换。
- 一笔依据从参考库撤回后，历史复核单保留提交时快照，并能识别该来源已不可继续。
- 人工重选记录具体状态，历史可追溯；人工受理核对两个主题与实际可继续来源。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def isolated_store():
    with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tf:
        db_path = tf.name
    os.environ["WORKBENCH_DB"] = db_path
    for mod in [k for k in list(sys.modules) if k.startswith("app")]:
        del sys.modules[mod]
    yield
    for path in (db_path, os.path.join(os.path.dirname(db_path), "triage.sqlite3")):
        try:
            os.unlink(path)
        except OSError:
            pass


TEXT = "登录后提示验证码过期无法进入"


def _seed(module: str, **fields) -> int:
    from app.store import store
    with store.edit(module):
        rows = store.rows(module)
        nid = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        entry = {"id": nid, "pending": False, "abnormal": False}
        entry.update(fields)
        rows.append(entry)
    return nid


def _confirmed_inquiry(serial: str, topic: str, *, version: str = "v1.0", text: str = TEXT) -> int:
    """登记一条已确认咨询，并挂一条通过备注显式关联的已确认预测主题。"""
    inq_id = _seed(
        "inquiry",
        用户编号=f"U-{serial}", 咨询内容=text, 咨询渠道="在线客服",
        登记时间="2026-12-01", 登记编号=serial, 负责人="客服甲",
        生效版本=version, 备注说明="", status="已确认",
    )
    _seed(
        "intent_predict",
        原始咨询=text, 预测分类=topic, 置信度分数="0.8", 预测时间="2026-12-01",
        登记编号=f"INTE-{inq_id:04d}", 负责人="客服甲", 生效版本=version,
        备注说明=f"自动触发预测 咨询INQU-{inq_id:04d}", status="已确认",
    )
    return inq_id


def _confirmed_case(serial: str, topic: str, *, version: str = "v2.0", text: str = TEXT) -> int:
    return _seed(
        "similar_case",
        参考咨询=text, 参考分类=topic, 相似度分值="0.9", 匹配日期="2026-12-01",
        登记编号=serial, 负责人="客服甲", 生效版本=version, 备注说明="",
        status="已确认",
    )


class TestConflictSearch:

    def test_only_confirmed_evidence_and_source_filter(self):
        from app.services.case_conflict import CaseConflictService
        _confirmed_inquiry("INQU-A001", "账户登录")
        _confirmed_case("SIMI-C001", "内容检索")
        # 草稿与已撤回的咨询不得进入候选
        _seed("inquiry", 用户编号="U3", 咨询内容=TEXT, 咨询渠道="在线",
              登记时间="2026-12-03", 登记编号="INQU-DRAFT", 负责人="t",
              生效版本="v1.0", 备注说明="", status="草稿")
        _seed("inquiry", 用户编号="U4", 咨询内容=TEXT, 咨询渠道="在线",
              登记时间="2026-12-04", 登记编号="INQU-CANCEL", 负责人="t",
              生效版本="v1.0", 备注说明="", status="已撤回")

        svc = CaseConflictService()
        all_hits = svc.search_conflicts(TEXT)
        assert all_hits["total"] == 2
        serials = {item["来源编号"] for item in all_hits["items"]}
        assert serials == {"INQU-A001", "SIMI-C001"}
        assert "INQU-DRAFT" not in serials and "INQU-CANCEL" not in serials

        only_inquiry = svc.search_conflicts(TEXT, source_types=["咨询记录"])
        assert only_inquiry["total"] == 1
        assert only_inquiry["items"][0]["来源类型"] == "咨询记录"

        only_case = svc.search_conflicts(TEXT, source_types=["正式案例"])
        assert only_case["total"] == 1
        assert only_case["items"][0]["来源编号"] == "SIMI-C001"

    def test_same_text_distinct_serials_and_inquiry_serial_not_treated_as_category(self):
        from app.services.case_conflict import CaseConflictService
        _confirmed_inquiry("INQU-A001", "账户登录", version="v1.0")
        _confirmed_inquiry("INQU-A002", "账户安全", version="v1.1")

        hits = CaseConflictService().search_conflicts(TEXT)["items"]
        inquiries = [item for item in hits if item["来源类型"] == "咨询记录"]
        assert len(inquiries) == 2
        by_serial = {item["来源编号"]: item for item in inquiries}
        # 同文不同咨询各自呈现，主题互不串用
        assert by_serial["INQU-A001"]["主题"] == "账户登录"
        assert by_serial["INQU-A002"]["主题"] == "账户安全"
        # 同文但属于不同版本的证据，按各自编号与版本分别呈现
        assert by_serial["INQU-A001"]["生效版本"] == "v1.0"
        assert by_serial["INQU-A002"]["生效版本"] == "v1.1"
        # 咨询登记编号绝不能被放进参考分类/主题字段
        for item in inquiries:
            assert item["主题"] != item["来源编号"]
            assert item["result_key"] == f"inq:{item['来源编号']}"

    def test_tie_score_pagination_keeps_selection_binding_stable(self):
        from app.services.similar_case import SimilarCaseService
        # 四条同文已确认咨询，相似度全部为 1.0（同分）
        for idx in range(4):
            _confirmed_inquiry(f"INQU-T{idx}", f"主题{idx}")

        svc = SimilarCaseService()
        page1 = svc.search_candidates(TEXT, page=1, size=2)["items"]
        page2 = svc.search_candidates(TEXT, page=2, size=2)["items"]
        assert len(page1) == 2 and len(page2) == 2
        # 确定性排序：同分按 result_key 升序，两页不重不漏
        p1_keys = [item["result_key"] for item in page1]
        p2_keys = [item["result_key"] for item in page2]
        assert not set(p1_keys) & set(p2_keys)
        assert p1_keys == sorted(p1_keys) and p2_keys == sorted(p2_keys)

        # 在第 2 页选中一条，再按其 result_key 取回，必须精确命中而非同分另一条
        chosen_key = page2[0]["result_key"]
        chosen = svc.get_candidate(chosen_key)
        assert chosen is not None
        assert chosen["result_key"] == chosen_key
        assert chosen["来源编号"] == page2[0]["来源编号"]


class TestSubmitConflict:

    def test_submit_returns_serial_and_rejects_same_topic(self):
        from app.services.case_conflict import CaseConflictService
        _confirmed_inquiry("INQU-A001", "账户登录")
        _confirmed_inquiry("INQU-A002", "账户安全")
        svc = CaseConflictService()
        entry, message = svc.submit_conflict(
            TEXT, ["inq:INQU-A001", "inq:INQU-A002"], owner="客服甲")
        assert entry is not None
        assert entry["受理编号"] == entry["登记编号"]
        assert entry["status"] == "待复核"
        assert entry["依据甲主题"] == "账户登录"
        assert entry["依据乙主题"] == "账户安全"

        # 主题相同不构成冲突
        _confirmed_inquiry("INQU-A003", "账户登录")
        bad, msg = svc.submit_conflict(TEXT, ["inq:INQU-A001", "inq:INQU-A003"])
        assert bad is None and "主题相同" in msg

        # 非已确认依据（草稿编号）不能提交
        bad2, msg2 = svc.submit_conflict(TEXT, ["inq:INQU-A001", "inq:INQU-DRAFT"])
        assert bad2 is None and "已确认" in msg2

    def test_duplicate_submit_returns_same_conflict_ignoring_ranking(self):
        from app.services.case_conflict import CaseConflictService
        from app.services.similar_case import SimilarCaseService
        _confirmed_inquiry("INQU-A001", "账户登录")
        _confirmed_inquiry("INQU-A002", "账户安全")
        svc = CaseConflictService()
        first, _ = svc.submit_conflict(TEXT, ["inq:INQU-A001", "inq:INQU-A002"])
        # 反向顺序、排名变化后再提交，仍是同一份
        second, message = svc.submit_conflict(TEXT, ["inq:INQU-A002", "inq:INQU-A001"])
        assert second["id"] == first["id"]
        assert "返回原复核单" in message

        # 新增一条更靠前的证据改变排名，原选择再次提交仍返回原单
        _confirmed_case("SIMI-C009", "内容检索")
        ranking = [item["result_key"] for item in SimilarCaseService().search_candidates(TEXT)["items"]]
        assert ranking[0] == "case:SIMI-C009"
        third, _ = svc.submit_conflict(TEXT, ["inq:INQU-A001", "inq:INQU-A002"])
        assert third["id"] == first["id"]


class TestWithdrawSnapshotAndReselect:

    def test_withdrawn_source_keeps_snapshot_and_marks_not_continuable(self):
        from app.services.case_conflict import CaseConflictService
        from app.store import store
        inq_a = _confirmed_inquiry("INQU-A001", "账户登录", version="v1.0")
        _confirmed_inquiry("INQU-A002", "账户安全", version="v1.1")
        svc = CaseConflictService()
        entry, _ = svc.submit_conflict(TEXT, ["inq:INQU-A001", "inq:INQU-A002"])
        conflict_id = entry["id"]

        # 提交后第一笔依据从参考库（咨询登记）撤回
        with store.edit("inquiry"):
            withdrawn = next(r for r in store.rows("inquiry") if r["id"] == inq_a)
            withdrawn["status"] = "已撤回"

        # 另一人对相同原文继续搜索：撤回项已不在候选，剩下的仍可被选择
        fresh = svc.search_conflicts(TEXT)["items"]
        assert all(item["来源编号"] != "INQU-A001" for item in fresh)
        assert any(item["来源编号"] == "INQU-A002" for item in fresh)

        # 历史复核单仍保留提交时快照（版本、主题、编号），并标记该槽位不可继续
        detail = svc.get_conflict(conflict_id)
        assert detail["依据甲"]["来源编号"] == "INQU-A001"
        assert detail["依据甲"]["生效版本"] == "v1.0"
        check = detail["来源核验"]
        assert check["待判断主题"] == ["账户登录", "账户安全"]
        slot_a = next(s for s in check["slots"] if s["槽位"] == "依据甲")
        slot_b = next(s for s in check["slots"] if s["槽位"] == "依据乙")
        assert slot_a["可继续"] is False and slot_a["当前状态"] == "已撤回"
        assert slot_b["可继续"] is True
        assert check["continuable"] == 1 and check["blocked"] == 1

    def test_reselect_records_history_and_is_not_replaced_by_ranking(self):
        from app.services.case_conflict import CaseConflictService
        _confirmed_inquiry("INQU-A001", "账户登录")
        _confirmed_inquiry("INQU-A002", "账户安全")
        _confirmed_case("SIMI-C010", "内容检索")
        svc = CaseConflictService()
        entry, _ = svc.submit_conflict(TEXT, ["inq:INQU-A001", "inq:INQU-A002"])
        conflict_id = entry["id"]

        updated, message = svc.reselect_source(conflict_id, "依据甲", "case:SIMI-C010")
        assert updated is not None
        assert updated["依据甲"]["来源编号"] == "SIMI-C010"
        # 重选历史保留旧选择，可追溯具体重选状态
        history = updated["重选记录"]
        assert len(history) == 1
        assert history[0]["旧来源编号"] == "INQU-A001"
        assert history[0]["新来源编号"] == "SIMI-C010"
        # 另一槽位未被最新排名自动替换
        assert updated["依据乙"]["来源编号"] == "INQU-A002"

        # 不能重选为另一槽位已占用的同一条
        bad, msg = svc.reselect_source(conflict_id, "依据乙", "case:SIMI-C010")
        assert bad is None and "同一条" in msg


class TestManualAccept:

    def test_accept_review_verifies_topics_and_continuable_sources(self):
        from app.services.case_conflict import CaseConflictService
        _confirmed_inquiry("INQU-A001", "账户登录")
        _confirmed_inquiry("INQU-A002", "账户安全")
        svc = CaseConflictService()
        entry, _ = svc.submit_conflict(TEXT, ["inq:INQU-A001", "inq:INQU-A002"])

        done, message = svc.accept_manual_review(entry["id"], "维持账户登录主题")
        assert done is not None
        assert done["status"] == "已复核"
        assert done["复核结论"] == "维持账户登录主题"
        assert done["来源核验"]["待判断主题"] == ["账户登录", "账户安全"]
        assert done["来源核验"]["continuable"] == 2

        # 空结论被拒绝
        bad, msg = svc.accept_manual_review(entry["id"], "   ")
        assert bad is None

    def test_accept_after_withdraw_still_uses_selected_snapshot(self):
        from app.services.case_conflict import CaseConflictService
        from app.store import store
        inq_a = _confirmed_inquiry("INQU-A001", "账户登录")
        _confirmed_inquiry("INQU-A002", "账户安全")
        svc = CaseConflictService()
        entry, _ = svc.submit_conflict(TEXT, ["inq:INQU-A001", "inq:INQU-A002"])

        with store.edit("inquiry"):
            next(r for r in store.rows("inquiry") if r["id"] == inq_a)["status"] = "已撤回"

        done, message = svc.accept_manual_review(entry["id"], "按剩余有效依据判定为账户安全")
        assert done is not None
        # 结论里仍核对得到两份待判断主题（含已撤回那份的快照主题）
        assert done["来源核验"]["待判断主题"] == ["账户登录", "账户安全"]
        assert done["来源核验"]["blocked"] == 1
        # 撤回项的选中快照没有被最新排名条目顶替
        assert done["依据甲"]["来源编号"] == "INQU-A001"
