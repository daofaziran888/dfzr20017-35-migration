"""兼容入口：金额迁移对账与十进制分协议。

规范实现位于 :mod:`app.amounts`（协议解析）与
:mod:`app.funding_migration`（凭单服务）。
"""
from __future__ import annotations

from app.amounts import (
    PROTOCOL_NAME,
    VERIFIED,
    PENDING,
    AmountParse,
    format_yuan,
    format_yuan_display,
    legacy_projection,
    parse_amount,
    parse_form_text,
    parse_json_number,
    parse_protocol_dict,
    fen_to_yuan,
)
from app.funding_migration import (
    MigrationError,
    MigrationService,
    VoucherNotFound,
    build_funding_ledger,
    expenditure,
    get_voucher,
    migrate_all,
    migrate_one,
    migration_service,
)

__all__ = [
    "PROTOCOL_NAME",
    "VERIFIED",
    "PENDING",
    "AmountParse",
    "format_yuan",
    "format_yuan_display",
    "legacy_projection",
    "parse_amount",
    "parse_form_text",
    "parse_json_number",
    "parse_protocol_dict",
    "fen_to_yuan",
    "MigrationError",
    "MigrationService",
    "VoucherNotFound",
    "build_funding_ledger",
    "expenditure",
    "get_voucher",
    "migrate_all",
    "migrate_one",
    "migration_service",
]
