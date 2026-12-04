/** 金额迁移对账凭单相关接口封装：十进制分协议、凭单、到账核查、实支台账、年报资金页。 */
import { request } from './client'

export type VoucherStatus = '已核对' | '待核'

export interface ArrivalReceipt {
  receipt_no: string
  funding_id: number | null
  approval_no: string | null
  project: string | null
  arrived_fen: number
  arrived_yuan: string | null
  arrived_date: string | null
  payer: string | null
  note: string | null
  created_at: string
}

export interface Voucher {
  voucher_no: string
  idempotency_key: string
  funding_id: number
  project: string | null
  registration_no: string | null
  approval_no: string | null
  source_status: string
  disburse_date: string | null
  raw_value: unknown
  raw_type: string
  representation: string
  source_unit: string | null
  migrated_fen: number | null
  canonical_fen: number | null
  canonical_yuan: string | null
  canonical_yuan_display: string
  amount_status: VoucherStatus | string
  pending_reason: string | null
  pending_message: string | null
  parse_detail_json: {
    normalized?: string | null
    candidate_fen?: number | null
    reason_message?: string
    protocol?: Record<string, unknown>
  } | null
  reconcile_status: string
  arrival_receipt_no: string | null
  arrived_fen: number | null
  conflict_note: string | null
  replay_count: number
  batch_id: string | null
  verified_by: string | null
  verified_at: string | null
  verify_note: string | null
  created_at: string
  updated_at: string
  arrival_receipt?: ArrivalReceipt | null
  report_links?: { annual_report_id: number; voucher_no: string; linked_at?: string }[]
  pending?: boolean
}

export interface LedgerItem {
  funding_id: number
  project: string | null
  registration_no: string | null
  approval_no: string
  status: string
  approved: boolean
  disburse_date: string | null
  raw_amount: unknown
  representation: string
  parse_status: string
  reason: string | null
  message: string
  fen: number | null
  yuan: string | null
  yuan_display: string
  voucher_no: string | null
  reconcile_status: string | null
  arrival_receipt_no: string | null
  conflict: boolean
  counted: boolean
  count_key: string
}

export interface PendingGrant {
  funding_id: number
  project: string | null
  registration_no: string | null
  approval_no: string
  status: string
  approved: boolean
  disburse_date: string | null
  raw_amount: unknown
  representation: string
  reason: string | null
  message: string
  voucher_no: string | null
}

export interface Expenditure {
  ok: boolean
  year: string | null
  rule: string
  counted_fen: number
  counted_yuan: string
  counted_total: number
  counted_disbursements: number
  items: LedgerItem[]
  duplicate_replays: { count_key: string; funding_id: number; project: string | null; voucher_no: string | null; message: string }[]
  pending_items: PendingGrant[]
  pending_count: number
  pending_approved_count: number
  conflicts: Record<string, unknown>[]
  unapproved_items: LedgerItem[]
  by_project: { project: string; count: number; fen: number; yuan: string }[]
}

export interface VoucherPage {
  items: Voucher[]
  total: number
  page: number
  size: number
}

export interface FundPage {
  ok: boolean
  report_id: number
  report_year: string
  report: Record<string, unknown>
  read_mode: string
  linked: Voucher[]
  linked_count: number
  linked_verified_fen: number
  linked_verified_yuan: string
  candidates: Voucher[]
  expenditure: Expenditure
  workflow_hint: string
}

export interface RunResult {
  ok: boolean
  batch_id?: string
  scanned?: number
  /** 批量迁移时为新建凭单数量；单笔迁移时为是否新建的布尔值 */
  created?: number | boolean
  replayed?: number
  total_vouchers?: number
  verified?: number
  pending?: number
  vouchers?: Voucher[]
  pending_items?: Voucher[]
  action?: string
  voucher?: Voucher
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await request(path, init)
  let body: unknown = null
  try {
    body = await response.json()
  } catch {
    body = null
  }
  if (!response.ok) {
    const detail = (body as { detail?: unknown; message?: string } | null)?.detail
      ?? (body as { message?: string } | null)?.message
      ?? `接口返回 ${response.status}`
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail))
  }
  return body as T
}

function postJson<T>(path: string, body: unknown): Promise<T> {
  return call<T>(path, { method: 'POST', body: JSON.stringify(body ?? {}) })
}

export const migrationApi = {
  run(fundingId?: number): Promise<RunResult> {
    return postJson<RunResult>('/api/funding-migration/run', fundingId ? { funding_id: fundingId } : {})
  },

  listVouchers(params: Record<string, string | number | undefined> = {}): Promise<VoucherPage> {
    const query = new URLSearchParams()
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined && value !== '') query.set(key, String(value))
    }
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return call<VoucherPage>(`/api/funding-migration/vouchers${suffix}`)
  },

  getVoucher(voucherNo: string): Promise<Voucher> {
    return call<Voucher>(`/api/funding-migration/vouchers/${encodeURIComponent(voucherNo)}`)
  },

  verifyVoucher(voucherNo: string, body: { fen?: number; yuan?: string; unit?: string; note?: string; operator?: string }) {
    return postJson<{ ok: boolean; message: string; voucher: Voucher }>(
      `/api/funding-migration/vouchers/${encodeURIComponent(voucherNo)}/verify`, body,
    )
  },

  reconcileVoucher(voucherNo: string, body: { basis?: 'arrival' | 'manual'; fen?: number; yuan?: string; note?: string }) {
    return postJson<{ ok: boolean; message: string; voucher: Voucher }>(
      `/api/funding-migration/vouchers/${encodeURIComponent(voucherNo)}/reconcile`,
      { basis: 'arrival', ...body },
    )
  },

  registerArrival(body: {
    receipt_no?: string
    funding_id?: number
    approval_no?: string
    arrived_fen?: number
    arrived_yuan?: string
    arrived_date?: string
    payer?: string
    note?: string
    resolve_conflict?: boolean
  }) {
    return postJson<{
      ok: boolean
      created: boolean
      idempotent: boolean
      receipt: ArrivalReceipt
      conflict?: boolean
      resolved_by_arrival?: boolean
      voucher_no?: string | null
      message: string
    }>('/api/funding-migration/arrivals', body)
  },

  expenditure(year?: string): Promise<Expenditure> {
    return call<Expenditure>(`/api/funding-migration/expenditure${year ? `?year=${encodeURIComponent(year)}` : ''}`)
  },

  pending(year?: string) {
    return call<{ ok: boolean; year: string | null; pending_count: number; pending_approved_count: number; items: PendingGrant[]; conflicts: unknown[] }>(
      `/api/funding-migration/pending${year ? `?year=${encodeURIComponent(year)}` : ''}`,
    )
  },

  getReadMode(): Promise<{ ok: boolean; mode: string; message: string }> {
    return call('/api/funding-migration/read-mode')
  },

  setReadMode(mode: 'canonical' | 'legacy') {
    return postJson<{ ok: boolean; mode: string; message: string }>('/api/funding-migration/read-mode', { mode })
  },

  rollback() {
    return postJson<{ ok: boolean; mode: string; rolled_back: boolean; preserved: Record<string, unknown>; message: string }>(
      '/api/funding-migration/rollback', {},
    )
  },

  restoreRead() {
    return postJson<{ ok: boolean; mode: string; message: string }>('/api/funding-migration/restore-read', {})
  },

  fundPage(reportId: number): Promise<FundPage> {
    return call<FundPage>(`/api/annual_report/${reportId}/fund-page`)
  },

  associate(reportId: number, voucherNos: string[]) {
    return postJson<{ ok: boolean; report_id: number; added: string[]; linked: string[] }>(
      `/api/annual_report/${reportId}/vouchers`, { voucher_nos: voucherNos },
    )
  },

  unassociate(reportId: number, voucherNo: string) {
    return call<{ ok: boolean; report_id: number; voucher_no: string; message: string }>(
      `/api/annual_report/${reportId}/vouchers/${encodeURIComponent(voucherNo)}`,
      { method: 'DELETE' },
    )
  },
}

/** 把任意原始金额值格式化为可读文本（凭单原提交值复阅）。 */
export function formatRawAmount(raw: unknown): string {
  if (raw === null || raw === undefined || raw === '') return '（空）'
  if (typeof raw === 'object') {
    const record = raw as Record<string, unknown>
    if (typeof record.amount_fen === 'number') {
      return `新协议 ${(record.amount_fen / 100).toFixed(2)} 元（${record.amount_fen} 分）`
    }
    return JSON.stringify(raw)
  }
  return String(raw)
}
