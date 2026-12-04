"""金额迁移对账接口：迁移执行、对账凭单、待核跟进、到账核查、实支台账、
旧读取回滚以及年度报告资金页的凭单关联。

路由前缀统一为 ``/api``，路径与通用资源路由（``/api/{module}/{entry_id}``）
不冲突：本路由的多段路径不会被 ``int`` 类型的 entry_id 匹配。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.funding_migration import (
    MigrationError,
    VoucherNotFound,
    migration_service,
)

router = APIRouter(prefix="/api", tags=["金额迁移对账"])


class RunMigrationPayload(BaseModel):
    funding_id: int | None = None
    record_replay: bool = True


class VerifyVoucherPayload(BaseModel):
    fen: int | None = None
    yuan: str | float | int | None = None
    unit: str | None = None
    note: str | None = None
    operator: str | None = "经办人"


class ReconcilePayload(BaseModel):
    basis: str = "arrival"
    fen: int | None = None
    yuan: str | float | int | None = None
    note: str | None = None
    operator: str | None = "经办人"


class ArrivalPayload(BaseModel):
    receipt_no: str | None = None
    funding_id: int | None = None
    approval_no: str | None = None
    arrived_fen: int | None = None
    arrived_yuan: str | float | int | None = None
    amount: str | float | int | None = None
    arrived_date: str | None = None
    payer: str | None = None
    note: str | None = None
    resolve_conflict: bool = True


class ReadModePayload(BaseModel):
    mode: str


class AssociatePayload(BaseModel):
    voucher_nos: list[str] = Field(default_factory=list)
    voucher_no: str | None = None
    operator: str | None = "经办人"


def _error(exc: Exception, status_code: int = 400) -> HTTPException:
    if isinstance(exc, VoucherNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=status_code, detail=str(exc))


@router.post("/funding-migration/run")
def run_migration(payload: RunMigrationPayload | None = None) -> dict[str, Any]:
    """执行金额迁移对账：全量扫描或单笔迁移，幂等可重放。空请求体视为全量。"""
    payload = payload or RunMigrationPayload()
    try:
        if payload.funding_id is not None:
            voucher, created, action = migration_service.migrate_one(
                payload.funding_id, record_replay=payload.record_replay
            )
            return {"ok": True, "created": created, "action": action, "voucher": voucher}
        return migration_service.migrate_all(record_replay=payload.record_replay)
    except MigrationError as exc:
        raise _error(exc) from exc


@router.get("/funding-migration/vouchers")
def list_vouchers(
    status: str | None = Query(default=None),
    project: str | None = Query(default=None),
    year: str | None = Query(default=None),
    approval_no: str | None = Query(default=None),
    report_id: int | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    """金额迁移对账凭单清单。"""
    migration_service.ensure_migrated()
    return migration_service.list_vouchers(
        status=status, project=project, year=year, approval_no=approval_no,
        report_id=report_id, page=page, size=size,
    )


@router.get("/funding-migration/vouchers/{voucher_no}")
def get_voucher(voucher_no: str) -> dict[str, Any]:
    """凭单详情：原始提交值、规范分额、待核原因、核查轨迹、到账凭证与年报关联。"""
    try:
        return migration_service.get_voucher(voucher_no)
    except VoucherNotFound as exc:
        raise _error(exc) from exc


@router.post("/funding-migration/vouchers/{voucher_no}/verify")
def verify_voucher(voucher_no: str, payload: VerifyVoucherPayload) -> dict[str, Any]:
    """经办人跟进待核凭单：确认单位或直接给出规范金额（分/元）。"""
    try:
        voucher = migration_service.verify_voucher(
            voucher_no, fen=payload.fen, yuan=payload.yuan, unit=payload.unit,
            note=payload.note, operator=payload.operator or "经办人",
        )
        return {"ok": True, "message": "待核金额已由经办人核对并落入十进制分协议", "voucher": voucher}
    except (VoucherNotFound, MigrationError) as exc:
        raise _error(exc) from exc


@router.post("/funding-migration/vouchers/{voucher_no}/reconcile")
def reconcile_voucher(voucher_no: str, payload: ReconcilePayload) -> dict[str, Any]:
    """完成新旧口径冲突核查：默认以实际到账凭证金额为准。"""
    try:
        voucher = migration_service.reconcile_voucher(
            voucher_no, basis=payload.basis, fen=payload.fen, yuan=payload.yuan,
            note=payload.note, operator=payload.operator or "经办人",
        )
        return {"ok": True, "message": "已按核查依据完成金额核对", "voucher": voucher}
    except (VoucherNotFound, MigrationError) as exc:
        raise _error(exc) from exc


@router.post("/funding-migration/arrivals")
def register_arrival(payload: ArrivalPayload) -> dict[str, Any]:
    """登记实际到账凭证；同一 receipt_no 重放幂等，不会被当作第二笔到账。"""
    try:
        return migration_service.register_arrival(payload.model_dump(exclude_none=True))
    except MigrationError as exc:
        raise _error(exc) from exc


@router.get("/funding-migration/arrivals")
def list_arrivals() -> dict[str, Any]:
    return {"ok": True, "items": migration_service.list_arrivals()}


@router.get("/funding-migration/pending")
def pending_items(year: str | None = Query(default=None)) -> dict[str, Any]:
    """待核拨款清单：逐条说明具体拨款、原始值与待核原因，供经办人跟进。"""
    ledger = migration_service.expenditure(year)
    return {
        "ok": True,
        "year": ledger["year"],
        "pending_count": ledger["pending_count"],
        "pending_approved_count": ledger["pending_approved_count"],
        "items": ledger["pending_items"],
        "conflicts": ledger["conflicts"],
    }


@router.get("/funding-migration/expenditure")
def expenditure(year: str | None = Query(default=None)) -> dict[str, Any]:
    """实支计算：同一已核拨号重放只计一次；待核具体拨款逐条说明。"""
    return migration_service.expenditure(year)


@router.get("/funding-migration/read-mode")
def get_read_mode() -> dict[str, Any]:
    mode = migration_service.get_read_mode()
    return {"ok": True, "mode": mode,
            "message": "canonical=十进制分协议读取；legacy=旧格式读取适配器"}


@router.post("/funding-migration/read-mode")
def set_read_mode(payload: ReadModePayload) -> dict[str, Any]:
    try:
        return migration_service.set_read_mode(payload.mode)
    except MigrationError as exc:
        raise _error(exc) from exc


@router.post("/funding-migration/rollback")
def rollback_read() -> dict[str, Any]:
    """回滚旧读取：只切换读取模式，凭单/到账/核拨全部保留。"""
    return migration_service.rollback_read()


@router.post("/funding-migration/restore-read")
def restore_read() -> dict[str, Any]:
    """从旧格式读取恢复到十进制分协议读取。"""
    return migration_service.restore_read()


@router.get("/funding-migration/amount-view")
def amount_view(mode: str | None = Query(default=None),
                year: str | None = Query(default=None)) -> dict[str, Any]:
    """按当前/指定读取模式投影每笔拨款金额（旧运行环境兼容读取）。"""
    return migration_service.amount_view(mode=mode, year=year)


@router.get("/annual_report/{report_id}/fund-page")
def annual_fund_page(report_id: int) -> dict[str, Any]:
    """年度报告资金页：已关联凭单、可关联候选凭单与同规则实支台账。"""
    try:
        return migration_service.fund_page(report_id)
    except VoucherNotFound as exc:
        raise _error(exc, status_code=404) from exc


@router.post("/annual_report/{report_id}/vouchers")
def associate_report_vouchers(report_id: int, payload: AssociatePayload) -> dict[str, Any]:
    """年度报告资金页关联金额迁移对账凭单（幂等，可重复提交同一凭单）。"""
    nos = list(payload.voucher_nos or [])
    if payload.voucher_no:
        nos.append(payload.voucher_no)
    try:
        return migration_service.associate_vouchers(
            report_id, nos, operator=payload.operator or "经办人"
        )
    except MigrationError as exc:
        raise _error(exc) from exc


@router.delete("/annual_report/{report_id}/vouchers/{voucher_no}")
def unassociate_report_voucher(report_id: int, voucher_no: str) -> dict[str, Any]:
    """取消年度报告与凭单的关联（不删除凭单本身）。"""
    return migration_service.unassociate_voucher(report_id, voucher_no)
