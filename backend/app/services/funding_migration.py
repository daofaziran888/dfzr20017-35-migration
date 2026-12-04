"""兼容入口：金额迁移对账领域逻辑的规范位置在 ``app.funding_migration``。

保留 ``app.services.funding_migration`` 路径，便于按既有
``app/services/<key>.py`` 布局编写的调用方/测试导入。
"""
from __future__ import annotations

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
