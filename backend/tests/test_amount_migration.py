"""金额迁移对账凭单专项测试。

覆盖任务规约中的全部关键不变量：

* JSON 数字 / 表单文本两种旧表示迁移到十进制分协议；
* 单位不明、超过两位小数、无意义文本 -> 待核，且绝不解释成 0 元；
* 原始提交值与历史核拨可复阅，迁移不覆盖原值；
* 迁移/重放按核拨号幂等，同一已核拨号只计一次；
* 到账凭证幂等，迁移重放不会把已到账凭单算成第二笔；
* 新旧口径冲突以实际到账凭证完成核查；
* 回滚旧读取只切适配器，不覆盖迁移后真实到账与此前核拨；
* 经办人先提交表单、再在年度报告资金页关联凭单的完整流程；
* 实支计算逐条说明待核的具体拨款，年报按同一金额规则读取。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.amounts import (
    PENDING,
    VERIFIED,
    parse_amount,
)


# ---------------------------------------------------------------------------
# 协议解析单元测试
# ---------------------------------------------------------------------------

class TestAmountProtocol:
    def test_json_integer_is_yuan_precise_to_fen(self):
        result = parse_amount(200000)
        assert result.status == VERIFIED
        assert result.fen == 20_000_000
        assert result.representation == "json_number"

    def test_json_float_with_one_decimal_converts_exactly(self):
        assert parse_amount(12.5).fen == 1250
        assert parse_amount(37.5).fen == 3750
        assert parse_amount(25.0).fen == 2500

    def test_json_number_with_more_than_two_decimals_is_pending(self):
        result = parse_amount(12.345)
        assert result.status == PENDING
        assert result.fen is None
        assert result.reason == "TOO_MANY_DECIMALS"

    def test_form_text_with_symbol_commas_and_yuan(self):
        result = parse_amount("￥12,345.67元")
        assert result.status == VERIFIED
        assert result.fen == 1_234_567

    def test_form_text_wan_unit(self):
        result = parse_amount("12.5万元")
        assert result.status == VERIFIED
        assert result.fen == 12_500_000

    def test_form_text_wan_with_extra_precision_still_exact(self):
        # 1.234567 万元 = 12345.67 元 = 1234567 分，可精确核对
        result = parse_amount("1.234567万元")
        assert result.status == VERIFIED
        assert result.fen == 1_234_567

    def test_form_text_more_than_two_yuan_decimals_pending(self):
        result = parse_amount("100.123元")
        assert result.status == PENDING
        assert result.fen is None
        assert result.reason == "TOO_MANY_DECIMALS"

    @pytest.mark.parametrize("garbage", ["待定", "暂估", "abc", "", "   ", "金额待补", "---"])
    def test_meaningless_text_is_pending_never_zero(self, garbage):
        result = parse_amount(garbage)
        assert result.status == PENDING
        assert result.fen is None, "无意义旧文本绝不能解释成零元"
        assert result.fen != 0

    def test_bare_numeric_text_has_unclear_unit(self):
        result = parse_amount("50000")
        assert result.status == PENDING
        assert result.reason == "UNIT_UNCLEAR"
        assert result.fen is None
        # 保留候选分额供经办人参考，但不进入规范金额
        assert result.candidate_fen == 5_000_000

    def test_chinese_uppercase_amount(self):
        result = parse_amount("壹拾贰万伍仟元整")
        assert result.status == VERIFIED
        assert result.fen == 12_500_000

    def test_chinese_mixed_units(self):
        assert parse_amount("十二万三千元").fen == 12_300_000
        assert parse_amount("12万3千").fen == 12_300_000
        assert parse_amount("一元二角三分").fen == 123

    def test_new_protocol_fen_object(self):
        result = parse_amount({"protocol": "decimal-fen-v1", "amount_fen": 15_000_000})
        assert result.status == VERIFIED
        assert result.fen == 15_000_000
        assert result.representation == "new_protocol"
        protocol = result.to_protocol()
        assert protocol["amount_yuan"] == "150000.00"

    def test_new_protocol_yuan_object(self):
        result = parse_amount({"amount_yuan": "1200.50"})
        assert result.status == VERIFIED
        assert result.fen == 120_050

    def test_new_protocol_invalid_object_pending(self):
        result = parse_amount({"foo": "bar"})
        assert result.status == PENDING
        assert result.fen is None

    def test_negative_amount_pending(self):
        assert parse_amount(-100).status == PENDING
        assert parse_amount("-100元").status == PENDING

    def test_handler_assumed_unit_resolves_bare_text(self):
        result = parse_amount("8888", assumed_unit="元")
        assert result.status == VERIFIED
        assert result.fen == 888_800

    def test_legacy_projection_preserves_original_shapes(self):
        from app.amounts import legacy_projection
        text = parse_amount("120000元")
        assert legacy_projection(text) == "120000元"
        number = parse_amount(200000)
        assert legacy_projection(number) == 200000
        new = parse_amount({"amount_fen": 12_500_000})
        assert legacy_projection(new) == 125000


# ---------------------------------------------------------------------------
# 领域服务与完整场景
# ---------------------------------------------------------------------------

@pytest.fixture
def services():
    from app.services.heritage_item import HeritageItemService
    from app.services.funding import FundingService
    from app.services.annual_report import AnnualReportService
    from app.funding_migration import MigrationService
    return {
        "heritage": HeritageItemService(),
        "funding": FundingService(),
        "annual": AnnualReportService(),
        "migration": MigrationService(),
    }


def _confirmed_project(services, name="同一拨款项目", year="2031"):
    entry, missing = services["heritage"].create_entry({
        "项目名称": name, "所属类别": "传统音乐", "申报地区": "浙江省",
        "登记编号": f"HERI-{year}-1", "负责人": "项目经办人",
    })
    assert missing == []
    result, msg = services["heritage"].run_action(entry["id"], "录入项目")
    assert result["status"] == "已确认", msg
    return name


def _create_funding(services, *, project, amount, date="2031-03-01",
                   reg_no="FUND-X", action=None, extra=None):
    values = {
        "拨款项目": project, "拨付金额": amount,
        "用途说明": "跨版本专项拨款", "拨付日期": date,
        "登记编号": reg_no, "负责人": "王经办",
    }
    if extra:
        values.update(extra)
    entry, missing = services["funding"].create_entry(values)
    assert missing == [], missing
    if action:
        result, msg = services["funding"].run_action(entry["id"], action)
        assert result is not None, msg
        return result
    return entry


class TestMigrationScenario:
    def test_cross_version_two_grants_migrate_to_vouchers(self, services):
        project = _confirmed_project(services)
        # 第一笔：旧版本表单录入的金额文本，已核拨
        grant_a = _create_funding(
            services, project=project, amount="120000元",
            reg_no="FUND-LEGACY-001", action="核拨经费", date="2031-03-01",
        )
        assert grant_a["status"] == "已确认"
        # 核拨号按核拨操作日期（当前年度）编号，与拨付日期年份无关
        assert grant_a["核拨号"].startswith("HB-2026-")
        assert grant_a["核拨号"][-4:].isdigit()

        # 第二笔：新版协议金额，正在确认（待确认）
        grant_b = _create_funding(
            services, project=project,
            amount={"protocol": "decimal-fen-v1", "amount_fen": 15_000_000},
            reg_no="FUND-NEW-002", action="提交确认", date="2031-12-01",
        )
        assert grant_b["status"] == "待确认"
        assert grant_b["金额协议"]["amount_fen"] == 15_000_000

        summary = services["migration"].migrate_all()
        assert summary["ok"] is True
        assert summary["scanned"] >= 5  # 3 条种子 + 本场景 2 笔

        vouchers = {v["funding_id"]: v for v in summary["vouchers"]}
        va = vouchers[grant_a["id"]]
        vb = vouchers[grant_b["id"]]
        assert va["amount_status"] == VERIFIED
        assert va["canonical_fen"] == 12_000_000
        assert va["representation"] == "form_text"
        assert va["approval_no"] == grant_a["核拨号"]
        assert vb["amount_status"] == VERIFIED
        assert vb["canonical_fen"] == 15_000_000
        assert vb["representation"] == "new_protocol"

        # 原始提交值未被迁移覆盖
        assert services["funding"].get_entry(grant_a["id"])["拨付金额"] == "120000元"
        assert services["funding"].get_entry(grant_b["id"])["拨付金额"] == \
            {"protocol": "decimal-fen-v1", "amount_fen": 15_000_000}

    def test_funding_record_carries_canonical_fen_after_migration(self, services):
        project = _confirmed_project(services, "记录落账项目")
        grant = _create_funding(
            services, project=project, amount="120000元",
            reg_no="FUND-STAMP-1", action="核拨经费", date="2031-12-01",
        )
        services["migration"].migrate_all()

        fresh = services["funding"].get_entry(grant["id"])
        # 原始提交值与旧字段不变
        assert fresh["拨付金额"] == "120000元"
        # 规范分协议同时落在记录顶层与侧边栏，并回写凭单号
        assert fresh["amount_fen"] == 12_000_000
        assert fresh["金额分"] == 12_000_000
        assert fresh["金额状态"] == VERIFIED
        assert fresh["金额协议"]["amount_fen"] == 12_000_000
        assert fresh["迁移凭单号"].startswith("AMV-")

    def test_module_level_entry_points(self, services):
        import app.migration as migration_mod
        project = _confirmed_project(services, "模块入口项目")
        grant = _create_funding(
            services, project=project, amount="88000元",
            reg_no="FUND-MOD-1", action="核拨经费", date="2031-12-02",
        )
        summary = migration_mod.migrate_all()
        assert summary["ok"] is True
        voucher, created, action = migration_mod.migrate_one(grant["id"])
        assert voucher["funding_id"] == grant["id"]
        ledger = migration_mod.expenditure("2031")
        assert any(it["funding_id"] == grant["id"] and it["fen"] == 8_800_000
                   for it in ledger["items"])
        assert migration_mod.get_voucher(voucher["voucher_no"])["voucher_no"] == voucher["voucher_no"]

    def test_replay_same_approval_creates_no_second_voucher_or_count(self, services):
        project = _confirmed_project(services, "重放项目")
        grant_a = _create_funding(
            services, project=project, amount="120000元",
            reg_no="FUND-REPLAY-1", action="核拨经费", date="2031-04-01",
        )
        svc = services["migration"]
        first = svc.migrate_all()
        total_after_first = first["total_vouchers"]
        va_no = next(v["voucher_no"] for v in first["vouchers"] if v["funding_id"] == grant_a["id"])

        # 兼容期多次重放同一已核拨号
        svc.migrate_one(grant_a["id"], record_replay=True)
        svc.migrate_one(grant_a["id"], record_replay=True)
        second = svc.migrate_all(record_replay=True)
        assert second["total_vouchers"] == total_after_first
        voucher = svc.get_voucher(va_no)
        assert voucher["replay_count"] >= 3

        ledger = svc.expenditure("2031")
        a_items = [it for it in ledger["items"] if it["funding_id"] == grant_a["id"]]
        assert len(a_items) == 1
        assert a_items[0]["fen"] == 12_000_000
        assert ledger["counted_disbursements"] >= 1
        # 该项目只有这一笔已核拨计入
        project_bucket = next(b for b in ledger["by_project"] if b["project"] == project)
        assert project_bucket["count"] == 1
        assert project_bucket["fen"] == 12_000_000

    def test_ledger_dedupes_duplicate_rows_sharing_approval_no(self, services):
        from app.store import store
        project = _confirmed_project(services, "同号重放项目")
        grant = _create_funding(
            services, project=project, amount="100000元",
            reg_no="FUND-DUP-1", action="核拨经费", date="2031-05-01",
        )
        # 模拟兼容期重放写入了第二条同核拨号记录
        with store.edit("funding"):
            rows = store.rows("funding")
            dup = dict(grant)
            dup["id"] = max(int(r["id"]) for r in rows) + 1
            dup["登记编号"] = "FUND-DUP-1-REPLAY"
            rows.append(dup)
        services["migration"].ensure_migrated()
        ledger = services["migration"].build_ledger("2031")
        key = grant["核拨号"]
        counted = [it for it in ledger["items"] if it["count_key"] == key and it["counted"]]
        assert len(counted) == 1
        assert any(d["count_key"] == key for d in ledger["duplicate_replays"])
        bucket = next(b for b in ledger["by_project"] if b["project"] == project)
        assert bucket["fen"] == 10_000_000  # 只计一次

    def test_pending_grants_are_named_and_excluded_from_expenditure(self, services):
        project = _confirmed_project(services, "待核项目")
        # 已核拨但单位不明的旧文本
        pending_approved = _create_funding(
            services, project=project, amount="50000",
            reg_no="FUND-PEND-1", action="核拨经费", date="2031-06-01",
        )
        # 无意义文本
        _create_funding(services, project=project, amount="待定",
                       reg_no="FUND-PEND-2", date="2031-06-02")
        # 超过两位小数
        _create_funding(services, project=project, amount="100.123元",
                        reg_no="FUND-PEND-3", date="2031-06-03")
        # JSON 数字超过两位小数
        _create_funding(services, project=project, amount=12.345,
                        reg_no="FUND-PEND-4", date="2031-06-04")
        # 一笔干净的已核拨文本，用于对照
        clean = _create_funding(
            services, project=project, amount="80000元",
            reg_no="FUND-CLEAN-1", action="核拨经费", date="2031-06-05",
        )
        services["migration"].migrate_all()
        ledger = services["migration"].expenditure("2031")

        pending_ids = {p["funding_id"] for p in ledger["pending_items"]}
        assert pending_approved["id"] in pending_ids
        assert ledger["pending_count"] >= 4
        assert ledger["pending_approved_count"] >= 1
        named = next(p for p in ledger["pending_items"] if p["funding_id"] == pending_approved["id"])
        assert named["reason"] == "UNIT_UNCLEAR"
        assert named["approved"] is True
        assert named["raw_amount"] == "50000"

        counted_ids = {it["funding_id"] for it in ledger["items"]}
        assert clean["id"] in counted_ids
        assert pending_approved["id"] not in counted_ids
        bucket = next(b for b in ledger["by_project"] if b["project"] == project)
        assert bucket["fen"] == 8_000_000  # 待核的 50000 未被算成 50000 元或 0 元

    def test_handler_follows_up_unit_then_grant_counts(self, services):
        project = _confirmed_project(services, "跟进项目")
        grant = _create_funding(
            services, project=project, amount="50000",
            reg_no="FUND-FOLLOW-1", action="核拨经费", date="2031-07-01",
        )
        summary = services["migration"].migrate_all()
        vno = next(v["voucher_no"] for v in summary["vouchers"] if v["funding_id"] == grant["id"])
        voucher = services["migration"].get_voucher(vno)
        assert voucher["amount_status"] == PENDING

        updated = services["migration"].verify_voucher(vno, unit="元", operator="李经办")
        assert updated["amount_status"] == VERIFIED
        assert updated["canonical_fen"] == 5_000_000
        assert updated["reconcile_status"] == "经办人核实"

        ledger = services["migration"].expenditure("2031")
        item = next(it for it in ledger["items"] if it["funding_id"] == grant["id"])
        assert item["counted"] is True
        assert item["fen"] == 5_000_000

    def test_arrival_receipt_is_idempotent_and_counts_once(self, services):
        project = _confirmed_project(services, "到账项目")
        grant = _create_funding(
            services, project=project, amount="120000元",
            reg_no="FUND-ARR-1", action="核拨经费", date="2031-08-01",
        )
        svc = services["migration"]
        svc.migrate_all()
        payload = {"receipt_no": "ARR-2031-0001", "funding_id": grant["id"],
                   "arrived_yuan": "120000元", "arrived_date": "2031-08-05",
                   "payer": "省财政厅"}
        first = svc.register_arrival(payload)
        assert first["created"] is True
        second = svc.register_arrival(payload)
        assert second["created"] is False
        assert second["idempotent"] is True
        assert len(svc.list_arrivals()) == 1 or sum(1 for r in svc.list_arrivals() if r["receipt_no"] == "ARR-2031-0001") == 1

        voucher = svc.get_voucher(next(v["voucher_no"] for v in svc.list_vouchers()["items"]
                                       if v["funding_id"] == grant["id"]))
        assert voucher["arrival_receipt_no"] == "ARR-2031-0001"
        assert voucher["reconcile_status"] == "已按到账凭证核查"

        ledger = svc.expenditure("2031")
        a = next(it for it in ledger["items"] if it["funding_id"] == grant["id"])
        assert a["fen"] == 12_000_000
        # 到账凭单重放没有产生第二笔
        assert ledger["counted_disbursements"] == 1 or all(
            it["count_key"] != grant["核拨号"] for it in ledger["items"][1:])

    def test_conflict_between_old_and_new_amount_resolved_by_arrival(self, services):
        project = _confirmed_project(services, "口径冲突项目")
        grant = _create_funding(
            services, project=project, amount="120000元",
            reg_no="FUND-CONF-1", action="核拨经费", date="2031-09-01",
        )
        svc = services["migration"]
        summary = svc.migrate_all()
        vno = next(v["voucher_no"] for v in summary["vouchers"] if v["funding_id"] == grant["id"])

        # 实际到账 119800.00 元，与旧文本口径 120000 元不一致，先挂冲突
        result = svc.register_arrival({
            "receipt_no": "ARR-CONF-1", "funding_id": grant["id"],
            "arrived_fen": 11_980_000, "resolve_conflict": False,
        })
        assert result["conflict"] is True
        voucher = svc.get_voucher(vno)
        assert voucher["reconcile_status"] == "冲突待处理"

        ledger = svc.build_ledger("2031")
        assert any(c["funding_id"] == grant["id"] for c in ledger["conflicts"])
        assert not any(it["funding_id"] == grant["id"] and it["counted"] for it in ledger["items"])

        # 以实际到账凭证完成核查
        resolved = svc.reconcile_voucher(vno, basis="arrival")
        assert resolved["canonical_fen"] == 11_980_000
        assert resolved["reconcile_status"] == "已按到账凭证核查"
        ledger2 = svc.expenditure("2031")
        item = next(it for it in ledger2["items"] if it["funding_id"] == grant["id"])
        assert item["counted"] is True
        assert item["fen"] == 11_980_000
        assert ledger2["conflicts"] == []

    def test_conflict_auto_adopts_receipt_when_confirm(self, services):
        project = _confirmed_project(services, "自动核查项目")
        grant = _create_funding(
            services, project=project, amount="100000元",
            reg_no="FUND-CONF-2", action="核拨经费", date="2031-10-01",
        )
        svc = services["migration"]
        svc.migrate_all()
        result = svc.register_arrival({
            "receipt_no": "ARR-CONF-2", "funding_id": grant["id"],
            "arrived_fen": 9_990_000,  # 99900 元
        })
        assert result["conflict"] is False
        assert result["resolved_by_arrival"] is True
        ledger = svc.expenditure("2031")
        item = next(it for it in ledger["items"] if it["funding_id"] == grant["id"])
        assert item["fen"] == 9_990_000

    def test_rollback_read_keeps_arrivals_approvals_and_links(self, services):
        project = _confirmed_project(services, "回滚安全项目")
        grant = _create_funding(
            services, project=project, amount="120000元",
            reg_no="FUND-ROLL-1", action="核拨经费", date="2031-11-01",
        )
        svc = services["migration"]
        svc.migrate_all()
        svc.register_arrival({"receipt_no": "ARR-ROLL-1", "funding_id": grant["id"],
                              "arrived_yuan": "120000元"})
        report, _ = services["annual"].create_entry({
            "报告年度": "2031", "完成事项": "资金页测试", "资金使用": "见凭单",
        })
        vno = next(v["voucher_no"] for v in svc.list_vouchers()["items"]
                   if v["funding_id"] == grant["id"])
        svc.associate_vouchers(report["id"], [vno])

        rollback = svc.rollback_read()
        assert rollback["mode"] == "legacy"
        preserved = rollback["preserved"]
        assert preserved["vouchers"] >= 1
        assert preserved["arrival_receipts"] >= 1
        assert preserved["report_links"] >= 1
        assert grant["核拨号"] in preserved["approval_numbers"]

        # 旧读取适配器按原格式返回文本
        view = svc.amount_view(mode="legacy")
        row = next(r for r in view["items"] if r["funding_id"] == grant["id"])
        assert row["legacy_amount"] == "120000元"
        assert row["raw_amount"] == "120000元"

        # 核拨状态与核拨号未被回滚隐去
        fresh = services["funding"].get_entry(grant["id"])
        assert fresh["status"] == "已确认"
        assert fresh["核拨号"] == grant["核拨号"]
        assert svc.get_voucher(vno)["arrival_receipt_no"] == "ARR-ROLL-1"

        # 恢复规范读取
        assert svc.restore_read()["mode"] == "canonical"

    def test_annual_report_fund_page_associates_vouchers(self, services):
        project = _confirmed_project(services, "年报关联项目")
        a = _create_funding(services, project=project, amount="120000元",
                            reg_no="FUND-AR-1", action="核拨经费", date="2031-12-01")
        b = _create_funding(services, project=project,
                            amount={"amount_fen": 15_000_000},
                            reg_no="FUND-AR-2", action="提交确认", date="2031-12-02")
        svc = services["migration"]
        svc.migrate_all()
        report, missing = services["annual"].create_entry({
            "报告年度": "2031", "完成事项": "完成资金核查", "资金使用": "凭单关联",
        })
        assert missing == []
        page = svc.fund_page(report["id"])
        assert page["report_year"] == "2031"
        vnos = {v["funding_id"]: v["voucher_no"] for v in page["candidates"] + page["linked"]}
        assert a["id"] in vnos and b["id"] in vnos

        va, vb = vnos[a["id"]], vnos[b["id"]]
        assoc = svc.associate_vouchers(report["id"], [va, vb])
        assert set(assoc["added"]) == {va, vb}
        page2 = svc.fund_page(report["id"])
        assert page2["linked_count"] == 2
        assert page2["linked_verified_fen"] == 27_000_000

        # 重复关联幂等
        again = svc.associate_vouchers(report["id"], [va, vb])
        assert again["added"] == []
        assert svc.fund_page(report["id"])["linked_count"] == 2

        # 取消关联不删凭单
        svc.unassociate_voucher(report["id"], vb)
        page3 = svc.fund_page(report["id"])
        assert page3["linked_count"] == 1
        assert svc.get_voucher(vb)["voucher_no"] == vb

    def test_aggregate_annual_data_reads_canonical_rule(self, services):
        from app.business import aggregate_annual_data
        _confirmed_project(services, "聚合项目")
        grant = _create_funding(
            services, project="聚合项目", amount="12万元",
            reg_no="FUND-AGG-1", action="核拨经费", date="2031-01-15",
        )
        summary = aggregate_annual_data("2031")
        assert summary["total_funding"] == pytest.approx(120000.0)
        ledger_summary = summary["funding_ledger"]
        assert ledger_summary["counted_fen"] == 12_000_000
        assert ledger_summary["pending_count"] == 0
        assert grant["核拨号"]  # 核拨留痕


# ---------------------------------------------------------------------------
# HTTP 接口端到端
# ---------------------------------------------------------------------------

@pytest.fixture
def client(reset_store):
    from app.main import app
    return TestClient(app)


def _create_confirmed_project(client, name="HTTP跨版本项目"):
    resp = client.post("/api/heritage_item", json={
        "values": {"项目名称": name, "所属类别": "传统美术", "申报地区": "江苏省"}
    })
    assert resp.json()["ok"] is True
    pid = resp.json()["entry"]["id"]
    action = client.post(f"/api/heritage_item/{pid}/actions", json={"action": "录入项目"})
    assert action.json()["ok"] is True
    return pid


class TestMigrationRoutes:
    def test_health_still_reports_modules(self, client):
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert resp.json()["modules"] == 18

    def test_full_cross_version_workflow_over_http(self, client):
        _create_confirmed_project(client)

        # 旧表单文本、已核拨的第一笔
        r1 = client.post("/api/funding", json={"values": {
            "拨款项目": "HTTP跨版本项目", "拨付金额": "120000元",
            "用途说明": "旧版本核拨", "拨付日期": "2026-03-01",
            "登记编号": "FUND-HTTP-A",
        }})
        assert r1.json()["ok"] is True
        aid = r1.json()["entry"]["id"]
        act = client.post(f"/api/funding/{aid}/actions", json={"action": "核拨经费"})
        assert act.json()["ok"] is True
        approval_no = act.json()["entry"]["核拨号"]
        assert approval_no.startswith("HB-2026-")

        # 新版协议、正在确认的第二笔
        r2 = client.post("/api/funding", json={"values": {
            "拨款项目": "HTTP跨版本项目",
            "拨付金额": {"protocol": "decimal-fen-v1", "amount_fen": 15_000_000},
            "用途说明": "新版确认中", "拨付日期": "2026-12-01",
            "登记编号": "FUND-HTTP-B",
        }})
        assert r2.json()["ok"] is True
        bid = r2.json()["entry"]["id"]
        client.post(f"/api/funding/{bid}/actions", json={"action": "提交确认"})

        # 执行迁移对账
        run = client.post("/api/funding-migration/run", json={})
        assert run.status_code == 200
        body = run.json()
        assert body["ok"] is True
        assert body["created"] >= 2
        va = next(v for v in body["vouchers"] if v["funding_id"] == aid)
        vb = next(v for v in body["vouchers"] if v["funding_id"] == bid)
        assert va["canonical_fen"] == 12_000_000
        assert vb["canonical_fen"] == 15_000_000

        # 凭单列表与详情
        listing = client.get("/api/funding-migration/vouchers?year=2026").json()
        assert listing["total"] >= 5
        detail = client.get(f"/api/funding-migration/vouchers/{va['voucher_no']}").json()
        assert detail["raw_value"] == "120000元"

        # 实支：只计已核拨的 A（含种子已确认的 37.5 元），B 待确认不计
        exp = client.get("/api/funding-migration/expenditure?year=2026").json()
        a_item = next(it for it in exp["items"] if it["funding_id"] == aid)
        assert a_item["fen"] == 12_000_000
        assert not any(it["funding_id"] == bid for it in exp["items"])

        # 到账凭证登记（幂等）
        arr = client.post("/api/funding-migration/arrivals", json={
            "receipt_no": "ARR-HTTP-1", "funding_id": aid,
            "arrived_yuan": "120000元", "arrived_date": "2026-03-05",
        }).json()
        assert arr["created"] is True
        arr2 = client.post("/api/funding-migration/arrivals", json={
            "receipt_no": "ARR-HTTP-1", "funding_id": aid, "arrived_yuan": "120000元",
        }).json()
        assert arr2["created"] is False

        # 回滚旧读取：安全保留
        rb = client.post("/api/funding-migration/rollback").json()
        assert rb["mode"] == "legacy"
        assert rb["preserved"]["vouchers"] >= 1
        assert rb["preserved"]["arrival_receipts"] >= 1
        assert approval_no in rb["preserved"]["approval_numbers"]
        mode = client.get("/api/funding-migration/read-mode").json()
        assert mode["mode"] == "legacy"
        raw_entry = client.get(f"/api/funding/{aid}").json()
        assert raw_entry["拨付金额"] == "120000元"
        assert raw_entry["status"] == "已确认"

        # 年度报告资金页关联凭单
        report = client.post("/api/annual_report", json={"values": {
            "报告年度": "2026", "完成事项": "年度资金录入", "资金使用": "专项经费",
        }}).json()
        rid = report["entry"]["id"]
        page = client.get(f"/api/annual_report/{rid}/fund-page").json()
        assert page["report_year"] == "2026"
        assoc = client.post(f"/api/annual_report/{rid}/vouchers", json={
            "voucher_nos": [va["voucher_no"]],
        }).json()
        assert assoc["ok"] is True
        page2 = client.get(f"/api/annual_report/{rid}/fund-page").json()
        assert any(v["voucher_no"] == va["voucher_no"] for v in page2["linked"])

        # 再次重放迁移：凭单数量不增加
        before = client.get("/api/funding-migration/vouchers").json()["total"]
        client.post("/api/funding-migration/run", json={})
        after = client.get("/api/funding-migration/vouchers").json()["total"]
        assert before == after

        # 年报聚合接口按同一金额规则返回台账
        agg = client.get("/api/business/aggregate/2026").json()
        assert "funding_ledger" in agg
        assert agg["funding_ledger"]["counted_fen"] >= 12_000_000

        # 恢复规范读取
        assert client.post("/api/funding-migration/restore-read").json()["mode"] == "canonical"

    def test_pending_verify_over_http(self, client):
        _create_confirmed_project(client, "HTTP待核项目")
        resp = client.post("/api/funding", json={"values": {
            "拨款项目": "HTTP待核项目", "拨付金额": "60000",
            "用途说明": "单位不明", "拨付日期": "2026-07-01",
            "登记编号": "FUND-HTTP-P",
        }}).json()
        pid = resp["entry"]["id"]
        client.post(f"/api/funding/{pid}/actions", json={"action": "核拨经费"})
        run = client.post("/api/funding-migration/run", json={}).json()
        vno = next(v["voucher_no"] for v in run["vouchers"] if v["funding_id"] == pid)
        pend = client.get("/api/funding-migration/pending?year=2026").json()
        assert any(p["funding_id"] == pid for p in pend["items"])

        verified = client.post(f"/api/funding-migration/vouchers/{vno}/verify", json={
            "unit": "元", "operator": "李经办",
        }).json()
        assert verified["ok"] is True
        assert verified["voucher"]["canonical_fen"] == 6_000_000

        exp = client.get("/api/funding-migration/expenditure?year=2026").json()
        item = next(it for it in exp["items"] if it["funding_id"] == pid)
        assert item["counted"] is True

    def test_conflict_reconcile_over_http(self, client):
        _create_confirmed_project(client, "HTTP冲突项目")
        resp = client.post("/api/funding", json={"values": {
            "拨款项目": "HTTP冲突项目", "拨付金额": "100000元",
            "用途说明": "口径冲突", "拨付日期": "2026-09-01",
            "登记编号": "FUND-HTTP-C",
        }}).json()
        pid = resp["entry"]["id"]
        client.post(f"/api/funding/{pid}/actions", json={"action": "核拨经费"})
        run = client.post("/api/funding-migration/run", json={}).json()
        vno = next(v["voucher_no"] for v in run["vouchers"] if v["funding_id"] == pid)

        arr = client.post("/api/funding-migration/arrivals", json={
            "receipt_no": "ARR-HTTP-C", "funding_id": pid,
            "arrived_fen": 9_990_000, "resolve_conflict": False,
        }).json()
        assert arr["conflict"] is True
        rec = client.post(f"/api/funding-migration/vouchers/{vno}/reconcile",
                          json={"basis": "arrival"}).json()
        assert rec["voucher"]["canonical_fen"] == 9_990_000

        exp = client.get("/api/funding-migration/expenditure?year=2026").json()
        item = next(it for it in exp["items"] if it["funding_id"] == pid)
        assert item["fen"] == 9_990_000

    def test_unknown_voucher_returns_404(self, client):
        resp = client.get("/api/funding-migration/vouchers/AMV-NOPE")
        assert resp.status_code == 404

    def test_bad_read_mode_returns_400(self, client):
        resp = client.post("/api/funding-migration/read-mode", json={"mode": "matrix"})
        assert resp.status_code == 400

    def test_generic_funding_endpoints_expose_canonical_protocol(self, client):
        """不调用迁移专用接口，仅走通用 /api/funding 读取也能拿到分协议结果。"""
        # 干净的旧文本金额并核拨
        resp = client.post("/api/funding", json={"values": {
            "拨款项目": "通用接口兼容项目", "拨付金额": "120000元",
            "用途说明": "通用读取", "拨付日期": "2026-05-01",
            "登记编号": "FUND-GENERIC-1",
        }}).json()
        aid = resp["entry"]["id"]
        client.post(f"/api/funding/{aid}/actions", json={"action": "核拨经费"})

        listing = client.get("/api/funding?size=200").json()
        row = next(item for item in listing["items"] if item["id"] == aid)
        assert row["拨付金额"] == "120000元"  # 原提交值不变
        assert row["amount_fen"] == 12_000_000
        assert row["金额分"] == 12_000_000
        assert row["金额状态"] == VERIFIED
        assert row["迁移凭单号"].startswith("AMV-")

        detail = client.get(f"/api/funding/{aid}").json()
        assert detail["amount_fen"] == 12_000_000
        assert detail["迁移凭单号"] == row["迁移凭单号"]

        # 无意义文本：通用接口不会把它变成 0 元，而是待核
        bad = client.post("/api/funding", json={"values": {
            "拨款项目": "通用接口兼容项目", "拨付金额": "待定",
            "用途说明": "无意义文本", "拨付日期": "2026-05-02",
            "登记编号": "FUND-GENERIC-2",
        }}).json()
        bid = bad["entry"]["id"]
        bad_detail = client.get(f"/api/funding/{bid}").json()
        assert bad_detail["金额状态"] == PENDING
        assert bad_detail["amount_fen"] is None
        assert bad_detail["金额分"] is None
        assert bad_detail["金额待核原因"] == "UNPARSEABLE_TEXT"

        agg = client.get("/api/business/aggregate/2026").json()
        assert agg["funding_ledger"]["counted_fen"] >= 12_000_000
        assert any(p["funding_id"] == bid for p in agg["funding_ledger"]["pending_items"])

    def test_funding_export_keeps_original_text(self, client):
        _create_confirmed_project(client, "导出项目")
        client.post("/api/funding", json={"values": {
            "拨款项目": "导出项目", "拨付金额": "999元",
            "用途说明": "导出核对", "拨付日期": "2026-08-01",
        }})
        resp = client.get("/api/funding/export")
        assert resp.status_code == 200
        assert "999元" in resp.text
