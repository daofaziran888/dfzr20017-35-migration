"""金额迁移对账凭单领域服务。

职责：

* 扫描 ``funding`` 存量的两种旧金额表示（JSON 数字 / 表单文本），用
  :mod:`app.amounts` 的十进制分协议解析，生成**金额迁移对账凭单**；
* 凭单单独保存规范金额（``canonical_fen``），业务记录的原始 ``拨付金额``
  永不覆盖，旧表单与历史核拨随时可复阅原提交值；
* 迁移/重放按 ``资金记录 + 核拨号/登记编号 + 原始值指纹`` 幂等 upsert，
  兼容期重复重放同一已核拨号不会产生第二张凭单、不会重复计实支；
* 登记实际到账凭证、处理新旧口径冲突（以到账凭证完成核查）、经办人跟进待核；
* 年度报告资金页按报告关联凭单，并按同一金额规则计算实支（逐条列示待核拨款）；
* 读取模式回滚只切换读取适配器，绝不删除/覆盖迁移后生成的凭单、到账款项与核拨。

持久化复用 :class:`app.store.Store` 的 SQLite 文件，凭单等表独立建表，
不改动 ``modules`` 里的业务记录。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from typing import Any

from app import amounts
from app.store import store

VOUCHER_TABLE = "amount_migration_vouchers"
RECEIPT_TABLE = "amount_arrival_receipts"
LINK_TABLE = "annual_report_voucher_links"
EVENT_TABLE = "migration_events"
SETTING_TABLE = "migration_settings"

SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS {VOUCHER_TABLE} (
    voucher_no TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    funding_id INTEGER NOT NULL,
    project TEXT,
    registration_no TEXT,
    approval_no TEXT,
    source_status TEXT,
    disburse_date TEXT,
    raw_amount TEXT NOT NULL,
    raw_type TEXT,
    representation TEXT,
    source_unit TEXT,
    migrated_fen INTEGER,
    canonical_fen INTEGER,
    canonical_yuan TEXT,
    amount_status TEXT NOT NULL,
    pending_reason TEXT,
    pending_message TEXT,
    parse_detail TEXT,
    reconcile_status TEXT DEFAULT '未核查',
    arrival_receipt_no TEXT,
    arrived_fen INTEGER,
    conflict_note TEXT,
    annual_report_id INTEGER,
    replay_count INTEGER DEFAULT 0,
    batch_id TEXT,
    verified_by TEXT,
    verified_at TEXT,
    verify_note TEXT,
    created_at TEXT,
    updated_at TEXT,
    last_replayed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_voucher_funding ON {VOUCHER_TABLE}(funding_id);
CREATE INDEX IF NOT EXISTS idx_voucher_approval ON {VOUCHER_TABLE}(approval_no);
CREATE INDEX IF NOT EXISTS idx_voucher_status ON {VOUCHER_TABLE}(amount_status);
CREATE TABLE IF NOT EXISTS {RECEIPT_TABLE} (
    receipt_no TEXT PRIMARY KEY,
    funding_id INTEGER,
    approval_no TEXT,
    project TEXT,
    arrived_fen INTEGER NOT NULL,
    arrived_yuan TEXT,
    arrived_date TEXT,
    payer TEXT,
    note TEXT,
    raw_amount TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS {LINK_TABLE} (
    annual_report_id INTEGER NOT NULL,
    voucher_no TEXT NOT NULL,
    linked_at TEXT NOT NULL,
    linked_by TEXT,
    PRIMARY KEY (annual_report_id, voucher_no)
);
CREATE TABLE IF NOT EXISTS {EVENT_TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT,
    batch_id TEXT,
    detail TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS {SETTING_TABLE} (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

VOUCHER_COLUMNS = [
    "voucher_no", "idempotency_key", "funding_id", "project", "registration_no",
    "approval_no", "source_status", "disburse_date", "raw_amount", "raw_type",
    "representation", "source_unit", "migrated_fen", "canonical_fen",
    "canonical_yuan", "amount_status", "pending_reason", "pending_message",
    "parse_detail", "reconcile_status", "arrival_receipt_no", "arrived_fen",
    "conflict_note", "annual_report_id", "replay_count", "batch_id",
    "verified_by", "verified_at", "verify_note", "created_at", "updated_at",
    "last_replayed_at",
]


class VoucherNotFound(LookupError):
    """对账凭单不存在。"""


class MigrationError(ValueError):
    """迁移对账业务校验失败。"""


def now_text() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


class MigrationService:
    """金额迁移、凭单核查、到账凭证、年报关联与实支台账。"""

    # ---- 基础设施 -------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        db = store.connect()
        db.row_factory = sqlite3.Row
        return db

    def _ensure_schema(self, db: sqlite3.Connection) -> None:
        db.executescript(SCHEMA_SQL)
        db.commit()

    def _setting_get(self, db: sqlite3.Connection, key: str, default: str) -> str:
        try:
            row = db.execute(f"SELECT value FROM {SETTING_TABLE} WHERE key=?", (key,)).fetchone()
        except sqlite3.OperationalError:
            return default
        return row["value"] if row else default

    def _setting_set(self, db: sqlite3.Connection, key: str, value: str) -> None:
        self._ensure_schema(db)
        db.execute(
            f"INSERT INTO {SETTING_TABLE}(key, value) VALUES(?, ?) "
            f"ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        db.commit()

    def record_event(self, event_type: str, detail: dict[str, Any] | None = None,
                     batch_id: str | None = None) -> None:
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            db.execute(
                f"INSERT INTO {EVENT_TABLE}(event_type, batch_id, detail, created_at) "
                f"VALUES(?, ?, ?, ?)",
                (event_type, batch_id, _json_dumps(detail or {}), now_text()),
            )
            db.commit()

    # ---- 读取模式（旧运行环境兼容） ------------------------------------

    def get_read_mode(self) -> str:
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            return self._setting_get(db, "amount_read_mode", "canonical")

    def set_read_mode(self, mode: str) -> dict[str, Any]:
        if mode not in ("canonical", "legacy"):
            raise MigrationError("读取模式只支持 canonical（十进制分协议）或 legacy（旧格式）")
        with closing(self._connect()) as db:
            self._setting_set(db, "amount_read_mode", mode)
        self.record_event("read_mode_change", {"mode": mode})
        return {"ok": True, "mode": mode, "message": "金额读取模式已切换"}

    def rollback_read(self, operator: str = "经办人") -> dict[str, Any]:
        """回滚为旧格式读取。

        这是**只读适配器回滚**：不删除凭单/到账凭证/关联，不修改任何 funding
        记录，因此迁移后真实到账的款项与此前的核拨都不会被隐去。
        """
        counts = self.preservation_snapshot()
        with closing(self._connect()) as db:
            self._setting_set(db, "amount_read_mode", "legacy")
        self.record_event("read_rollback", {"operator": operator, "preserved": counts})
        return {
            "ok": True,
            "mode": "legacy",
            "rolled_back": True,
            "preserved": counts,
            "message": "已回滚为旧格式读取：历史核拨、迁移对账凭单与迁移后到账款项全部保留，未被覆盖",
        }

    def restore_read(self) -> dict[str, Any]:
        with closing(self._connect()) as db:
            self._setting_set(db, "amount_read_mode", "canonical")
        self.record_event("read_restore", {})
        return {"ok": True, "mode": "canonical", "message": "已恢复十进制分协议读取"}

    def preservation_snapshot(self) -> dict[str, Any]:
        funding_rows = store.rows("funding")
        approved = [r for r in funding_rows if r.get("status") == "已确认"]
        snapshot: dict[str, Any] = {
            "funding_total": len(funding_rows),
            "funding_approved": len(approved),
            "approval_numbers": sorted({
                str(r.get("核拨号") or r.get("登记编号") or f"funding-{r.get('id')}")
                for r in approved
            }),
            "vouchers": 0,
            "arrival_receipts": 0,
            "report_links": 0,
        }
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            for table, key in ((VOUCHER_TABLE, "vouchers"),
                               (RECEIPT_TABLE, "arrival_receipts"),
                               (LINK_TABLE, "report_links")):
                snapshot[key] = db.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
        return snapshot

    # ---- 幂等键与凭单编号 ----------------------------------------------

    @staticmethod
    def identity_key(row: dict[str, Any]) -> str:
        approval = row.get("核拨号") or row.get("登记编号") or f"funding-{row.get('id')}"
        raw = row.get("拨付金额")
        fingerprint = hashlib.sha1(
            _json_dumps(raw).encode("utf-8")
        ).hexdigest()[:16]
        return f"funding:{row.get('id')}:{approval}:{fingerprint}"

    def _next_voucher_no(self, db: sqlite3.Connection) -> str:
        year = datetime.now().year
        count = db.execute(f"SELECT COUNT(*) AS c FROM {VOUCHER_TABLE}").fetchone()["c"]
        return f"AMV-{year}-{count + 1:04d}"

    def _stamp_funding_amount(self, voucher: dict[str, Any]) -> None:
        """把凭单的规范金额以侧边栏/顶层分字段回写到 funding 记录（只增字段，不改原值）。

        这样旧读取方走通用资源接口也能读到十进制分协议结果；原始 ``拨付金额``
        始终保留。任何异常都不得阻断凭单迁移主流程。
        """
        fid = voucher.get("funding_id")
        if fid is None:
            return
        try:
            protocol = {
                "protocol": amounts.PROTOCOL_NAME,
                "version": amounts.PROTOCOL_VERSION,
                "status": voucher.get("amount_status"),
                "amount_fen": voucher.get("canonical_fen"),
                "amount_yuan": voucher.get("canonical_yuan"),
                "representation": voucher.get("representation"),
                "unit": voucher.get("source_unit"),
                "reason": voucher.get("pending_reason"),
                "message": voucher.get("pending_message"),
                "voucher_no": voucher.get("voucher_no"),
            }
            with store.edit("funding"):
                row = store.find("funding", int(fid))
                if row is None:
                    return
                row["金额协议"] = protocol
                row["金额状态"] = voucher.get("amount_status")
                row["金额分"] = voucher.get("canonical_fen")
                row["amount_fen"] = voucher.get("canonical_fen")
                row["金额待核原因"] = voucher.get("pending_reason")
                row["迁移凭单号"] = voucher.get("voucher_no")
        except Exception:
            pass

    # ---- 迁移 -----------------------------------------------------------

    def migrate_one(self, funding_id: int, *, record_replay: bool = False) -> tuple[dict[str, Any], bool, str]:
        """迁移单笔 funding 金额，返回 (凭单, 是否新建, 动作)。

        同一幂等键已存在时不新建凭单；``record_replay=True`` 时记录一次重放。
        """
        row = store.find("funding", funding_id)
        if row is None:
            raise MigrationError(f"经费拨付记录 {funding_id} 不存在")
        parsed = amounts.parse_amount(row.get("拨付金额"))
        key = self.identity_key(row)
        ts = now_text()

        with closing(self._connect()) as db:
            self._ensure_schema(db)
            existing = db.execute(
                f"SELECT * FROM {VOUCHER_TABLE} WHERE idempotency_key=?", (key,)
            ).fetchone()
            if existing is not None:
                if record_replay:
                    db.execute(
                        f"UPDATE {VOUCHER_TABLE} SET replay_count=replay_count+1, "
                        f"last_replayed_at=?, updated_at=? WHERE voucher_no=?",
                        (ts, ts, existing["voucher_no"]),
                    )
                    db.commit()
                    existing = db.execute(
                        f"SELECT * FROM {VOUCHER_TABLE} WHERE voucher_no=?",
                        (existing["voucher_no"],),
                    ).fetchone()
                existing_dict = self._voucher_to_dict(existing)
                self._stamp_funding_amount(existing_dict)
                return existing_dict, False, "replayed" if record_replay else "exists"

            voucher_no = self._next_voucher_no(db)
            approval_no = row.get("核拨号") or row.get("登记编号")
            detail = {
                "normalized": parsed.normalized,
                "candidate_fen": parsed.candidate_fen,
                "reason_message": parsed.message,
                "protocol": parsed.to_protocol(),
            }
            reconcile_status = "迁移已核对" if parsed.verified else "待经办人核查"
            voucher = {
                "voucher_no": voucher_no,
                "idempotency_key": key,
                "funding_id": int(row["id"]),
                "project": row.get("拨款项目"),
                "registration_no": row.get("登记编号"),
                "approval_no": approval_no,
                "source_status": row.get("status"),
                "disburse_date": row.get("拨付日期"),
                "raw_amount": _json_dumps(row.get("拨付金额")),
                "raw_type": type(row.get("拨付金额")).__name__,
                "representation": parsed.representation,
                "source_unit": parsed.unit,
                "migrated_fen": parsed.fen,
                "canonical_fen": parsed.fen,
                "canonical_yuan": amounts.format_yuan(parsed.fen),
                "amount_status": parsed.status,
                "pending_reason": parsed.reason,
                "pending_message": parsed.message or None,
                "parse_detail": _json_dumps(detail),
                "reconcile_status": reconcile_status,
                "arrival_receipt_no": None,
                "arrived_fen": None,
                "conflict_note": None,
                "annual_report_id": None,
                "replay_count": 0,
                "batch_id": None,
                "verified_by": None,
                "verified_at": None,
                "verify_note": None,
                "created_at": ts,
                "updated_at": ts,
                "last_replayed_at": None,
            }
            db.execute(
                f"INSERT INTO {VOUCHER_TABLE} ({', '.join(VOUCHER_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in VOUCHER_COLUMNS)})",
                [voucher[c] for c in VOUCHER_COLUMNS],
            )
            db.commit()
            created = db.execute(
                f"SELECT * FROM {VOUCHER_TABLE} WHERE voucher_no=?", (voucher_no,)
            ).fetchone()

        # 若该笔核拨已有到账凭证（重放/补登场景），自动建立关联
        self._sync_receipt_for_voucher(voucher["funding_id"], voucher["approval_no"])
        voucher_dict = self._voucher_to_dict(created)
        self._stamp_funding_amount(voucher_dict)
        return voucher_dict, True, "created"

    def migrate_all(self, *, record_replay: bool = True) -> dict[str, Any]:
        """扫描全部 funding 存量执行迁移对账（幂等，可反复重放）。"""
        batch_id = f"BATCH-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        rows = list(store.rows("funding"))
        created = 0
        replayed = 0
        for row in rows:
            _, is_created, action = self.migrate_one(int(row["id"]), record_replay=record_replay)
            if is_created:
                created += 1
            elif action == "replayed":
                replayed += 1
        self._sync_all_receipt_links()
        vouchers = self.list_vouchers()
        pending = [v for v in vouchers["items"] if v["amount_status"] == amounts.PENDING]
        summary = {
            "ok": True,
            "batch_id": batch_id,
            "scanned": len(rows),
            "created": created,
            "replayed": replayed,
            "total_vouchers": vouchers["total"],
            "verified": sum(1 for v in vouchers["items"] if v["amount_status"] == amounts.VERIFIED),
            "pending": len(pending),
            "vouchers": vouchers["items"],
            "pending_items": pending,
        }
        self.record_event("migration_run", {
            "batch_id": batch_id, "scanned": len(rows),
            "created": created, "replayed": replayed, "pending": len(pending),
        }, batch_id=batch_id)
        return summary

    def ensure_migrated(self) -> int:
        """读路径用：只补齐缺失凭单，不增加重放计数。返回凭单总数。"""
        for row in store.rows("funding"):
            self.migrate_one(int(row["id"]), record_replay=False)
        self._sync_all_receipt_links()
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            return db.execute(f"SELECT COUNT(*) AS c FROM {VOUCHER_TABLE}").fetchone()["c"]

    # ---- 查询 -----------------------------------------------------------

    @staticmethod
    def _voucher_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = {col: row[col] for col in VOUCHER_COLUMNS}
        for json_col in ("raw_amount", "parse_detail"):
            try:
                data[json_col + "_json"] = json.loads(data.pop(json_col)) if data[json_col] else None
            except (json.JSONDecodeError, TypeError):
                data[json_col + "_json"] = None
        # raw_amount 保留为可直接阅读的原始值
        raw = data.get("raw_amount_json")
        data["raw_value"] = raw
        data["canonical_yuan_display"] = amounts.format_yuan_display(data.get("canonical_fen"))
        data["pending"] = data["amount_status"] == amounts.PENDING
        return data

    def list_vouchers(self, *, status: str | None = None, project: str | None = None,
                      year: str | None = None, approval_no: str | None = None,
                      report_id: int | None = None, page: int = 1,
                      size: int = 200) -> dict[str, Any]:
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            where, params = [], []
            if status:
                where.append("amount_status = ?")
                params.append(status)
            if project:
                where.append("project LIKE ?")
                params.append(f"%{project}%")
            if year and str(year).isdigit() and len(str(year)) == 4:
                where.append("substr(COALESCE(disburse_date,''),1,4) = ?")
                params.append(str(year))
            if approval_no:
                where.append("approval_no = ?")
                params.append(approval_no)
            if report_id is not None:
                where.append("annual_report_id = ?")
                params.append(report_id)
            clause = f"WHERE {' AND '.join(where)}" if where else ""
            total = db.execute(f"SELECT COUNT(*) AS c FROM {VOUCHER_TABLE} {clause}", params).fetchone()["c"]
            rows = db.execute(
                f"SELECT * FROM {VOUCHER_TABLE} {clause} "
                f"ORDER BY created_at, voucher_no LIMIT ? OFFSET ?",
                [*params, size, (page - 1) * size],
            ).fetchall()
            items = [self._voucher_to_dict(r) for r in rows]
        return {"items": items, "total": total, "page": page, "size": size}

    def get_voucher(self, voucher_no: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            row = db.execute(
                f"SELECT * FROM {VOUCHER_TABLE} WHERE voucher_no=?", (voucher_no,)
            ).fetchone()
            if row is None:
                raise VoucherNotFound(f"金额迁移对账凭单 {voucher_no} 不存在")
            voucher = self._voucher_to_dict(row)
            receipt = None
            if voucher.get("arrival_receipt_no"):
                rrow = db.execute(
                    f"SELECT * FROM {RECEIPT_TABLE} WHERE receipt_no=?",
                    (voucher["arrival_receipt_no"],),
                ).fetchone()
                receipt = dict(rrow) if rrow else None
            links = [dict(r) for r in db.execute(
                f"SELECT * FROM {LINK_TABLE} WHERE voucher_no=?", (voucher_no,)
            ).fetchall()]
        voucher["arrival_receipt"] = receipt
        voucher["report_links"] = links
        return voucher

    def list_arrivals(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            rows = db.execute(f"SELECT * FROM {RECEIPT_TABLE} ORDER BY created_at").fetchall()
            return [dict(r) for r in rows]

    # ---- 经办人跟进：待核核对 ------------------------------------------

    def verify_voucher(self, voucher_no: str, *, fen: int | None = None,
                       yuan: str | int | float | None = None,
                       unit: str | None = None, note: str | None = None,
                       operator: str = "经办人") -> dict[str, Any]:
        """经办人对「待核」凭单完成单位/金额确认，规范金额以分落账。"""
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            row = db.execute(
                f"SELECT * FROM {VOUCHER_TABLE} WHERE voucher_no=?", (voucher_no,)
            ).fetchone()
            if row is None:
                raise VoucherNotFound(f"金额迁移对账凭单 {voucher_no} 不存在")
            voucher = self._voucher_to_dict(row)

            new_fen: int | None = None
            if fen is not None:
                coerced = amounts._coerce_fen(fen)
                if coerced is None:
                    raise MigrationError(f"规范分金额 {fen!r} 非法（需非负整数分）")
                new_fen = coerced
            elif yuan is not None:
                parsed = amounts.parse_amount(yuan)
                if not parsed.verified:
                    raise MigrationError(f"确认金额「{yuan}」仍无法精确核对到分：{parsed.message}")
                new_fen = parsed.fen
            elif unit is not None:
                # 对单位不明的原始文本按经办人确认的单位重新解析
                raw = voucher.get("raw_value")
                if not isinstance(raw, str):
                    raise MigrationError("该凭单原始值不是文本，不能仅靠确认单位完成核对，请直接给出规范金额")
                parsed = amounts.parse_form_text(raw, assumed_unit=unit)
                if not parsed.verified:
                    raise MigrationError(f"按单位「{unit}」核对后仍无法精确到分：{parsed.message}")
                new_fen = parsed.fen
            else:
                raise MigrationError("跟进核对需要提供 fen、yuan 或确认 unit 之一")

            ts = now_text()
            db.execute(
                f"UPDATE {VOUCHER_TABLE} SET canonical_fen=?, canonical_yuan=?, "
                f"amount_status=?, pending_reason=NULL, pending_message=NULL, "
                f"reconcile_status=?, verified_by=?, verified_at=?, verify_note=?, updated_at=? "
                f"WHERE voucher_no=?",
                (new_fen, amounts.format_yuan(new_fen), amounts.VERIFIED,
                 "经办人核实", operator, ts, note or "经办人跟进确认", ts, voucher_no),
            )
            db.commit()
            row = db.execute(f"SELECT * FROM {VOUCHER_TABLE} WHERE voucher_no=?", (voucher_no,)).fetchone()
        self.record_event("voucher_verify", {"voucher_no": voucher_no, "fen": new_fen, "operator": operator})
        updated = self.get_voucher(voucher_no)
        self._stamp_funding_amount(updated)
        return updated

    # ---- 实际到账凭证与冲突核查 -----------------------------------------

    def register_arrival(self, payload: dict[str, Any]) -> dict[str, Any]:
        """登记一笔实际到账凭证（按 receipt_no 幂等，重放不产生第二笔）。"""
        receipt_no = payload.get("receipt_no") or f"ARR-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        funding_id = payload.get("funding_id")
        approval_no = payload.get("approval_no")
        arrived_fen = payload.get("arrived_fen")
        arrived_yuan = payload.get("arrived_yuan", payload.get("amount"))

        if arrived_fen is not None:
            fen = amounts._coerce_fen(arrived_fen)
            if fen is None:
                raise MigrationError(f"到账分金额 {arrived_fen!r} 非法")
        elif arrived_yuan is not None:
            parsed = amounts.parse_amount(arrived_yuan)
            if not parsed.verified:
                raise MigrationError(f"到账金额「{arrived_yuan}」无法精确核对到分：{parsed.message}")
            fen = parsed.fen
        else:
            raise MigrationError("到账凭证必须提供 arrived_fen 或 arrived_yuan/amount")

        ts = now_text()
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            existing = db.execute(
                f"SELECT * FROM {RECEIPT_TABLE} WHERE receipt_no=?", (receipt_no,)
            ).fetchone()
            if existing is not None:
                # 同一到账凭单重放：原样返回，绝不新增第二笔
                return {"ok": True, "created": False, "idempotent": True,
                        "receipt": dict(existing), "message": f"到账凭证 {receipt_no} 已登记，重放只计一次"}

            project = payload.get("project")
            if funding_id is not None and project is None:
                frow = store.find("funding", int(funding_id))
                if frow:
                    project = frow.get("拨款项目")
                    approval_no = approval_no or frow.get("核拨号") or frow.get("登记编号")
            receipt = {
                "receipt_no": receipt_no,
                "funding_id": int(funding_id) if funding_id is not None else None,
                "approval_no": approval_no,
                "project": project,
                "arrived_fen": fen,
                "arrived_yuan": amounts.format_yuan(fen),
                "arrived_date": payload.get("arrived_date"),
                "payer": payload.get("payer"),
                "note": payload.get("note"),
                "raw_amount": _json_dumps(arrived_yuan if arrived_yuan is not None else arrived_fen),
                "created_at": ts,
            }
            db.execute(
                f"INSERT INTO {RECEIPT_TABLE} ({', '.join(receipt.keys())}) "
                f"VALUES ({', '.join('?' for _ in receipt)})", list(receipt.values()),
            )
            db.commit()

            voucher_row = self._find_voucher(db, funding_id=funding_id, approval_no=approval_no)
            conflict = False
            resolved_by_receipt = False
            if voucher_row is not None:
                voucher_no = voucher_row["voucher_no"]
                canonical = voucher_row["canonical_fen"]
                if canonical is None:
                    # 原存量待核：实际到账凭证直接完成核查
                    db.execute(
                        f"UPDATE {VOUCHER_TABLE} SET arrival_receipt_no=?, arrived_fen=?, "
                        f"canonical_fen=?, canonical_yuan=?, amount_status=?, "
                        f"reconcile_status='已按到账凭证核查', conflict_note=NULL, updated_at=? "
                        f"WHERE voucher_no=?",
                        (receipt_no, fen, fen, amounts.format_yuan(fen), amounts.VERIFIED, ts, voucher_no),
                    )
                    resolved_by_receipt = True
                elif int(canonical) == fen:
                    db.execute(
                        f"UPDATE {VOUCHER_TABLE} SET arrival_receipt_no=?, arrived_fen=?, "
                        f"reconcile_status='已按到账凭证核查', conflict_note=NULL, updated_at=? "
                        f"WHERE voucher_no=?",
                        (receipt_no, fen, ts, voucher_no),
                    )
                    resolved_by_receipt = True
                else:
                    conflict = True
                    note = f"迁移规范金额 {amounts.format_yuan(canonical)} 元与实际到账 {amounts.format_yuan(fen)} 元不一致"
                    if payload.get("resolve_conflict", True):
                        # 新旧口径冲突时，以实际到账凭证完成核查
                        db.execute(
                            f"UPDATE {VOUCHER_TABLE} SET arrival_receipt_no=?, arrived_fen=?, "
                            f"canonical_fen=?, canonical_yuan=?, amount_status=?, "
                            f"reconcile_status='已按到账凭证核查', conflict_note=NULL, updated_at=? "
                            f"WHERE voucher_no=?",
                            (receipt_no, fen, fen, amounts.format_yuan(fen), amounts.VERIFIED, ts, voucher_no),
                        )
                        resolved_by_receipt = True
                        conflict = False
                    else:
                        db.execute(
                            f"UPDATE {VOUCHER_TABLE} SET arrival_receipt_no=?, arrived_fen=?, "
                            f"reconcile_status='冲突待处理', conflict_note=?, updated_at=? WHERE voucher_no=?",
                            (receipt_no, fen, note, ts, voucher_no),
                        )
                db.commit()
        self.record_event("arrival_register", {
            "receipt_no": receipt_no, "fen": fen, "conflict": conflict,
            "resolved": resolved_by_receipt,
        })
        if voucher_row is not None:
            self._stamp_funding_amount(self.get_voucher(voucher_row["voucher_no"]))
        return {
            "ok": True, "created": True, "idempotent": False, "receipt": receipt,
            "conflict": conflict, "resolved_by_arrival": resolved_by_receipt,
            "voucher_no": voucher_row["voucher_no"] if voucher_row is not None else None,
            "message": ("到账凭证已登记，新旧金额口径冲突，待按到账凭证完成核查" if conflict
                        else "到账凭证已登记并与对账凭单核对一致"),
        }

    def reconcile_voucher(self, voucher_no: str, *, basis: str = "arrival",
                          fen: int | None = None, yuan: str | int | float | None = None,
                          note: str | None = None, operator: str = "经办人") -> dict[str, Any]:
        """完成冲突核查：默认以关联的实际到账凭证金额为准。"""
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            row = db.execute(
                f"SELECT * FROM {VOUCHER_TABLE} WHERE voucher_no=?", (voucher_no,)
            ).fetchone()
            if row is None:
                raise VoucherNotFound(f"金额迁移对账凭单 {voucher_no} 不存在")
            voucher = self._voucher_to_dict(row)
            ts = now_text()
            if basis == "arrival":
                if not voucher.get("arrival_receipt_no") or voucher.get("arrived_fen") is None:
                    raise MigrationError("该凭单尚未关联实际到账凭证，无法按到账凭证核查")
                new_fen = int(voucher["arrived_fen"])
                status_text = "已按到账凭证核查"
            elif basis == "manual":
                if fen is not None:
                    coerced = amounts._coerce_fen(fen)
                    if coerced is None:
                        raise MigrationError(f"规范分金额 {fen!r} 非法")
                    new_fen = coerced
                elif yuan is not None:
                    parsed = amounts.parse_amount(yuan)
                    if not parsed.verified:
                        raise MigrationError(f"核查金额「{yuan}」无法精确到分：{parsed.message}")
                    new_fen = parsed.fen
                else:
                    raise MigrationError("人工核查需要提供 fen 或 yuan")
                status_text = "经办人核实"
            else:
                raise MigrationError("核查依据 basis 只支持 arrival 或 manual")
            db.execute(
                f"UPDATE {VOUCHER_TABLE} SET canonical_fen=?, canonical_yuan=?, amount_status=?, "
                f"reconcile_status=?, conflict_note=NULL, verified_by=?, verified_at=?, "
                f"verify_note=?, updated_at=? WHERE voucher_no=?",
                (new_fen, amounts.format_yuan(new_fen), amounts.VERIFIED, status_text,
                 operator, ts, note or "完成核查", ts, voucher_no),
            )
            db.commit()
        self.record_event("voucher_reconcile", {"voucher_no": voucher_no, "basis": basis, "fen": new_fen})
        updated = self.get_voucher(voucher_no)
        self._stamp_funding_amount(updated)
        return updated

    def _find_voucher(self, db: sqlite3.Connection, *, funding_id: int | None,
                      approval_no: str | None) -> sqlite3.Row | None:
        if funding_id is not None:
            row = db.execute(
                f"SELECT * FROM {VOUCHER_TABLE} WHERE funding_id=? ORDER BY created_at DESC LIMIT 1",
                (int(funding_id),),
            ).fetchone()
            if row:
                return row
        if approval_no:
            return db.execute(
                f"SELECT * FROM {VOUCHER_TABLE} WHERE approval_no=? ORDER BY created_at DESC LIMIT 1",
                (approval_no,),
            ).fetchone()
        return None

    def _sync_receipt_for_voucher(self, funding_id: int | None, approval_no: str | None) -> None:
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            receipt = None
            if funding_id is not None:
                receipt = db.execute(
                    f"SELECT * FROM {RECEIPT_TABLE} WHERE funding_id=? ORDER BY created_at DESC LIMIT 1",
                    (int(funding_id),),
                ).fetchone()
            if receipt is None and approval_no:
                receipt = db.execute(
                    f"SELECT * FROM {RECEIPT_TABLE} WHERE approval_no=? ORDER BY created_at DESC LIMIT 1",
                    (approval_no,),
                ).fetchone()
            if receipt is None:
                return
            voucher = self._find_voucher(db, funding_id=funding_id, approval_no=approval_no)
            if voucher is None:
                return
            if voucher["arrival_receipt_no"] == receipt["receipt_no"]:
                return
            if voucher["canonical_fen"] is None:
                db.execute(
                    f"UPDATE {VOUCHER_TABLE} SET arrival_receipt_no=?, arrived_fen=?, "
                    f"canonical_fen=?, canonical_yuan=?, amount_status=?, "
                    f"reconcile_status='已按到账凭证核查', updated_at=? WHERE voucher_no=?",
                    (receipt["receipt_no"], receipt["arrived_fen"], receipt["arrived_fen"],
                     amounts.format_yuan(receipt["arrived_fen"]), amounts.VERIFIED,
                     now_text(), voucher["voucher_no"]),
                )
            else:
                db.execute(
                    f"UPDATE {VOUCHER_TABLE} SET arrival_receipt_no=?, arrived_fen=?, updated_at=? "
                    f"WHERE voucher_no=?",
                    (receipt["receipt_no"], receipt["arrived_fen"], now_text(), voucher["voucher_no"]),
                )
            db.commit()

    def _sync_all_receipt_links(self) -> None:
        for receipt in self.list_arrivals():
            self._sync_receipt_for_voucher(receipt.get("funding_id"), receipt.get("approval_no"))

    # ---- 实支台账（年报同一金额规则） -----------------------------------

    def _voucher_overlays(self) -> dict[int, dict[str, Any]]:
        """只读读取凭单覆盖层；在业务事务内调用时也不写库、不抢锁。"""
        overlays: dict[int, dict[str, Any]] = {}
        try:
            with closing(self._connect()) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute(f"SELECT * FROM {VOUCHER_TABLE}").fetchall()
                for row in rows:
                    voucher = self._voucher_to_dict(row)
                    overlays[int(voucher["funding_id"])] = voucher
        except sqlite3.Error:
            return {}
        return overlays

    def build_ledger(self, year: str | None = None) -> dict[str, Any]:
        """从 funding 存量 + 凭单覆盖层构建实支台账（纯读取规则，与年报共用）。"""
        overlays = self._voucher_overlays()
        year_norm = str(year).strip() if year is not None else ""
        year_filter = year_norm if (year_norm.isdigit() and len(year_norm) == 4) else None

        items: list[dict[str, Any]] = []
        for row in store.rows("funding"):
            fid = int(row["id"])
            parsed = amounts.parse_amount(row.get("拨付金额"))
            voucher = overlays.get(fid)

            effective_fen = parsed.fen if parsed.verified else None
            effective_status = parsed.status
            reason = parsed.reason
            message = parsed.message
            reconcile_status = None
            conflict = False
            voucher_no = voucher["voucher_no"] if voucher else None

            if voucher is not None:
                reconcile_status = voucher.get("reconcile_status")
                if voucher.get("amount_status") == amounts.VERIFIED and voucher.get("canonical_fen") is not None:
                    effective_fen = int(voucher["canonical_fen"])
                    effective_status = amounts.VERIFIED
                    reason = None
                    message = voucher.get("verify_note") or message
                elif voucher.get("amount_status") == amounts.PENDING:
                    effective_fen = None
                    effective_status = amounts.PENDING
                    reason = voucher.get("pending_reason") or reason
                    message = voucher.get("pending_message") or message
                if reconcile_status == "冲突待处理":
                    conflict = True

            disburse_date = str(row.get("拨付日期") or "")
            if year_filter and not disburse_date.startswith(year_filter):
                continue

            approval_no = str(row.get("核拨号") or row.get("登记编号") or f"FUND-{fid}")
            approved = row.get("status") == "已确认"
            counted = bool(approved and effective_status == amounts.VERIFIED
                           and effective_fen is not None and not conflict)
            items.append({
                "funding_id": fid,
                "project": row.get("拨款项目"),
                "registration_no": row.get("登记编号"),
                "approval_no": approval_no,
                "status": row.get("status"),
                "approved": approved,
                "disburse_date": row.get("拨付日期"),
                "raw_amount": row.get("拨付金额"),
                "representation": parsed.representation,
                "parse_status": effective_status,
                "reason": reason,
                "message": message,
                "fen": effective_fen,
                "yuan": amounts.format_yuan(effective_fen),
                "yuan_display": amounts.format_yuan_display(effective_fen),
                "voucher_no": voucher_no,
                "reconcile_status": reconcile_status,
                "arrival_receipt_no": voucher.get("arrival_receipt_no") if voucher else None,
                "conflict": conflict,
                "counted": counted,
                "count_key": approval_no,
            })

        # 同一已核拨号（核拨号/登记编号）兼容期重放只计一次
        counted_items: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        duplicates: list[dict[str, Any]] = []
        for item in items:
            if not item["counted"]:
                continue
            if item["count_key"] in seen_keys:
                duplicates.append({
                    "count_key": item["count_key"],
                    "funding_id": item["funding_id"],
                    "project": item["project"],
                    "voucher_no": item["voucher_no"],
                    "message": "同一已核拨号重放，已去重，不计第二笔",
                })
                continue
            seen_keys.add(item["count_key"])
            counted_items.append(item)

        pending_items = [
            {k: it[k] for k in ("funding_id", "project", "registration_no", "approval_no",
                                "status", "approved", "disburse_date", "raw_amount",
                                "representation", "reason", "message", "voucher_no")}
            for it in items if it["parse_status"] == amounts.PENDING
        ]
        conflicts = [
            {k: it[k] for k in ("funding_id", "project", "approval_no", "raw_amount",
                                "fen", "yuan", "voucher_no", "reconcile_status",
                                "arrival_receipt_no")}
            for it in items if it["conflict"]
        ]
        unapproved = [
            {k: it[k] for k in ("funding_id", "project", "approval_no", "status",
                                 "disburse_date", "raw_amount", "fen", "yuan",
                                 "parse_status", "voucher_no")}
            for it in items if not it["approved"] and it["parse_status"] == amounts.VERIFIED
        ]

        total_fen = sum(it["fen"] or 0 for it in counted_items)
        by_project: dict[str, dict[str, Any]] = {}
        for it in counted_items:
            bucket = by_project.setdefault(str(it["project"] or "未命名拨款项目"),
                                            {"project": it["project"], "count": 0, "fen": 0})
            bucket["count"] += 1
            bucket["fen"] += it["fen"] or 0
        for bucket in by_project.values():
            bucket["yuan"] = amounts.format_yuan(bucket["fen"])

        return {
            "ok": True,
            "year": year_filter,
            "rule": "实支仅统计已核拨(状态已确认)、金额已按十进制分核对且口径冲突已核查的拨款；"
                    "同一已核拨号在兼容期重放只计一次；待核拨款逐条列示且不计入总额；"
                    "新旧口径冲突以实际到账凭证核查结果为准",
            "counted_fen": total_fen,
            "counted_yuan": amounts.format_yuan(total_fen),
            "counted_total": float(amounts.fen_to_yuan(total_fen)),
            "counted_disbursements": len(counted_items),
            "items": counted_items,
            "duplicate_replays": duplicates,
            "pending_items": pending_items,
            "pending_count": len(pending_items),
            "pending_approved_count": sum(1 for p in pending_items if p["approved"]),
            "conflicts": conflicts,
            "unapproved_items": unapproved,
            "by_project": list(by_project.values()),
        }

    def expenditure(self, year: str | None = None) -> dict[str, Any]:
        self.ensure_migrated()
        return self.build_ledger(year)

    # ---- 年度报告资金页：关联凭单 ---------------------------------------

    def get_report(self, report_id: int) -> dict[str, Any] | None:
        return store.find("annual_report", report_id)

    def associate_vouchers(self, report_id: int, voucher_nos: list[str],
                            operator: str = "经办人") -> dict[str, Any]:
        report = self.get_report(report_id)
        if report is None:
            raise MigrationError(f"年度报告 {report_id} 不存在")
        if not voucher_nos:
            raise MigrationError("请至少选择一张金额迁移对账凭单")
        added: list[str] = []
        ts = now_text()
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            for voucher_no in voucher_nos:
                row = db.execute(
                    f"SELECT voucher_no FROM {VOUCHER_TABLE} WHERE voucher_no=?", (voucher_no,)
                ).fetchone()
                if row is None:
                    raise MigrationError(f"对账凭单 {voucher_no} 不存在，无法关联")
                cursor = db.execute(
                    f"INSERT OR IGNORE INTO {LINK_TABLE}(annual_report_id, voucher_no, linked_at, linked_by) "
                    f"VALUES(?, ?, ?, ?)",
                    (report_id, voucher_no, ts, operator),
                )
                if cursor.rowcount > 0:
                    added.append(voucher_no)
                db.execute(
                    f"UPDATE {VOUCHER_TABLE} SET annual_report_id=?, updated_at=? WHERE voucher_no=?",
                    (report_id, ts, voucher_no),
                )
            db.commit()
        self.record_event("report_associate", {"report_id": report_id, "vouchers": voucher_nos, "added": added})
        return {"ok": True, "report_id": report_id, "added": added,
                "linked": [v["voucher_no"] for v in self.fund_page(report_id)["linked"]]}

    def unassociate_voucher(self, report_id: int, voucher_no: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            self._ensure_schema(db)
            db.execute(
                f"DELETE FROM {LINK_TABLE} WHERE annual_report_id=? AND voucher_no=?",
                (report_id, voucher_no),
            )
            db.execute(
                f"UPDATE {VOUCHER_TABLE} SET annual_report_id=NULL, updated_at=? WHERE voucher_no=? "
                f"AND annual_report_id=?",
                (now_text(), voucher_no, report_id),
            )
            db.commit()
        return {"ok": True, "report_id": report_id, "voucher_no": voucher_no, "message": "已取消关联"}

    def fund_page(self, report_id: int) -> dict[str, Any]:
        """年度报告的资金录入页：报告信息 + 已关联凭单 + 候选凭单 + 同规则实支台账。"""
        report = self.get_report(report_id)
        if report is None:
            raise VoucherNotFound(f"年度报告 {report_id} 不存在")
        self.ensure_migrated()
        year_raw = str(report.get("报告年度") or "").strip()
        year = year_raw if (year_raw.isdigit() and len(year_raw) == 4) else None

        with closing(self._connect()) as db:
            self._ensure_schema(db)
            link_rows = db.execute(
                f"SELECT voucher_no FROM {LINK_TABLE} WHERE annual_report_id=? ORDER BY linked_at",
                (report_id,),
            ).fetchall()
            linked_nos = [r["voucher_no"] for r in link_rows]
            linked: list[dict[str, Any]] = []
            for no in linked_nos:
                row = db.execute(f"SELECT * FROM {VOUCHER_TABLE} WHERE voucher_no=?", (no,)).fetchone()
                if row is not None:
                    linked.append(self._voucher_to_dict(row))
            if year:
                candidate_rows = db.execute(
                    f"SELECT * FROM {VOUCHER_TABLE} WHERE substr(COALESCE(disburse_date,''),1,4)=? "
                    f"ORDER BY created_at", (year,),
                ).fetchall()
            else:
                candidate_rows = db.execute(
                    f"SELECT * FROM {VOUCHER_TABLE} ORDER BY created_at"
                ).fetchall()
            candidates = [self._voucher_to_dict(r) for r in candidate_rows
                          if r["voucher_no"] not in linked_nos]

        linked_fen = sum(v["canonical_fen"] or 0 for v in linked if v["amount_status"] == amounts.VERIFIED)
        ledger = self.build_ledger(year)
        return {
            "ok": True,
            "report_id": report_id,
            "report_year": year_raw,
            "report": report,
            "read_mode": self.get_read_mode(),
            "linked": linked,
            "linked_count": len(linked),
            "linked_verified_fen": linked_fen,
            "linked_verified_yuan": amounts.format_yuan(linked_fen),
            "candidates": candidates,
            "expenditure": ledger,
            "workflow_hint": "请先在「专项经费」提交旧表单或新版金额表单并完成核拨，再回到本页关联金额迁移对账凭单；"
                             "待核金额需经办人跟进单位/金额后才计入年报规范资金",
        }

    # ---- 旧读取视图 -----------------------------------------------------

    def amount_view(self, mode: str | None = None, year: str | None = None) -> dict[str, Any]:
        """按读取模式投影每笔 funding 的金额：canonical 给分协议，legacy 还原旧格式。"""
        mode = mode or self.get_read_mode()
        ledger = self.build_ledger(year)
        by_id = {it["funding_id"]: it for it in ledger["items"]}
        rows = []
        for row in store.rows("funding"):
            fid = int(row["id"])
            parsed = amounts.parse_amount(row.get("拨付金额"))
            item = by_id.get(fid)
            rows.append({
                "funding_id": fid,
                "project": row.get("拨款项目"),
                "registration_no": row.get("登记编号"),
                "approval_no": row.get("核拨号") or row.get("登记编号"),
                "status": row.get("status"),
                "mode": mode,
                "raw_amount": row.get("拨付金额"),
                "legacy_amount": amounts.legacy_projection(parsed),
                "protocol": parsed.to_protocol(),
                "ledger": item,
            })
        return {"ok": True, "mode": mode, "items": rows}


migration_service = MigrationService()


def build_funding_ledger(year: str | None = None) -> dict[str, Any]:
    """供年度报告聚合复用的同一金额规则台账（纯读取，不触发迁移写入）。"""
    return migration_service.build_ledger(year)


# ---- 模块级便捷入口（便于直接 import 使用） ----

def migrate_all(*, record_replay: bool = True) -> dict[str, Any]:
    """全量迁移对账（幂等）。"""
    return migration_service.migrate_all(record_replay=record_replay)


def migrate_one(funding_id: int, *, record_replay: bool = False) -> tuple[dict[str, Any], bool, str]:
    """迁移单笔经费拨付金额。"""
    return migration_service.migrate_one(funding_id, record_replay=record_replay)


def expenditure(year: str | None = None) -> dict[str, Any]:
    """按同一金额规则计算实支台账。"""
    return migration_service.expenditure(year)


def get_voucher(voucher_no: str) -> dict[str, Any]:
    return migration_service.get_voucher(voucher_no)
