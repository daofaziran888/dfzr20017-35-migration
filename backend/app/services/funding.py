"""专项经费领域服务：核拨经费，依赖濒危评估等级确定优先级。

金额处理走 ``app.amounts`` 十进制分协议：原始 ``拨付金额``（JSON 数字或表单
文本）原样保留，解析结果以 ``金额协议`` 侧边栏挂到记录上；无法精确核对的存量
识别为「待核」，绝不把无意义文本当成 0 元。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from app import amounts
from app.funding_migration import migration_service
from app.services.base import BaseModuleService
from app.business import get_endangerment_level, ENDANGER_FUNDING_MULTIPLIER, BASE_FUNDING, get_heritage_item_names


class FundingService(BaseModuleService):
    MODULE = "funding"
    ENTITY = "经费拨付"
    OPERATION_TERM = "核拨经费"
    ACTION_HOLD = None
    LIST_FIELDS = ["拨款项目", "拨付金额", "用途说明", "拨付日期", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["拨款项目", "拨付金额", "用途说明"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"核拨经费": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def list_entries(self, **kwargs: Any):
        """读取经费清单前幂等补齐金额迁移凭单与分协议字段（不增加重放计数）。"""
        try:
            migration_service.ensure_migrated()
        except Exception:
            # 迁移是旁路能力，读取主流程不能因迁移异常而失败
            pass
        return super().list_entries(**kwargs)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        """读取单笔经费前确保该笔已迁移落账（原始金额保持不变）。"""
        try:
            migration_service.migrate_one(int(entry_id))
        except Exception:
            pass
        return super().get_entry(entry_id)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        project = values.get("拨款项目", "")
        if project and project not in get_heritage_item_names():
            values["备注说明"] = (values.get("备注说明", "") +
                                   f"[提醒：「{project}」未在已确认非遗项目中找到]").strip()

        # 金额协议解析：任何旧表示/新协议都安全解析，待核不参与数值合理性比较
        raw_amount = values.get("拨付金额")
        parsed = amounts.parse_amount(raw_amount)

        # 根据濒危等级评估拨款合理性（仅对可精确核对到分的金额做比较）
        level = get_endangerment_level(project)
        if level and parsed.verified and parsed.yuan is not None:
            multiplier = ENDANGER_FUNDING_MULTIPLIER.get(level, 1.0)
            recommended = BASE_FUNDING * multiplier
            actual = float(parsed.yuan)
            if actual > 0:
                if actual < recommended * 0.8:
                    values["备注说明"] = (values.get("备注说明", "") +
                                           f"[注意：拨款{amounts.format_yuan(parsed.fen)}元低于建议金额{recommended:.0f}元({level}级)]").strip()
                elif actual > recommended * 1.5:
                    values["备注说明"] = (values.get("备注说明", "") +
                                           f"[注意：拨款{amounts.format_yuan(parsed.fen)}元超出建议金额{recommended:.0f}元]").strip()
        elif parsed.status == amounts.PENDING:
            values["备注说明"] = (values.get("备注说明", "") +
                                   f"[金额待核：{parsed.message}]").strip()

        entry, missing = super()._create_entry(values)
        if entry is not None:
            # 规范协议侧边栏：原始拨付金额字段保持提交时的原表示不变
            entry["金额协议"] = parsed.to_protocol()
            entry["金额状态"] = parsed.status
            # 同时在记录顶层给出十进制分字段，方便旧/新读取方直接核对
            entry["金额分"] = parsed.fen
            entry["amount_fen"] = parsed.fen
            if parsed.reason:
                entry["金额待核原因"] = parsed.reason
        return entry, missing

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super()._run_action(entry_id, action)
        if entry is not None and action == "核拨经费" and entry.get("status") == "已确认":
            # 核拨时固化核拨号，作为兼容期重放/实支去重的稳定标识；已有则沿用
            if not entry.get("核拨号"):
                entry["核拨号"] = self._next_approval_no(entry)
                entry["核拨日期"] = date.today().isoformat()
                entry["核拨人"] = entry.get("负责人") or "经办人"
                message = f"{message}，核拨号{entry['核拨号']}"
        return entry, message

    @staticmethod
    def _next_approval_no(entry: dict[str, Any]) -> str:
        year = date.today().year
        existing = []
        rows = None
        # 从当前仓库读取同模块记录，计算年度序号；失败时退化为记录 id
        try:
            from app.store import store
            rows = store.rows("funding")
            for row in rows:
                no = str(row.get("核拨号") or "")
                prefix = f"HB-{year}-"
                if no.startswith(prefix):
                    try:
                        existing.append(int(no[len(prefix):]))
                    except ValueError:
                        continue
        except Exception:
            rows = None
        seq = (max(existing) + 1) if existing else int(entry.get("id", 0))
        return f"HB-{year}-{seq:04d}"
