<template>
  <section class="migration-panel" data-testid="funding-migration-panel">
    <header class="panel-head">
      <div>
        <h3>金额迁移对账凭单</h3>
        <p class="panel-hint">
          两种旧表示（JSON 数字、表单文本）已迁移到「十进制分」协议；原始提交值保持不变，
          凭单单独说明用于年报的规范金额。单位不明或超过两位小数的存量识别为待核。
        </p>
      </div>
      <div class="panel-actions">
        <label class="year-field">
          <span>年度</span>
          <input v-model="year" data-testid="migration-year" @change="reload" />
        </label>
        <button class="btn primary" data-testid="run-migration" type="button" :disabled="running" @click="runMigration">
          {{ running ? '迁移中…' : '执行迁移对账' }}
        </button>
      </div>
    </header>

    <div class="mode-bar">
      <span class="mode-label">旧运行环境读取口径：</span>
      <button
        type="button"
        class="btn"
        :class="{ primary: mode === 'canonical' }"
        data-testid="mode-canonical"
        @click="switchMode('canonical')"
      >新协议（分）</button>
      <button
        type="button"
        class="btn"
        :class="{ primary: mode === 'legacy' }"
        data-testid="mode-legacy"
        @click="switchMode('legacy')"
      >旧格式读取</button>
      <button type="button" class="btn ghost" data-testid="rollback-read" @click="rollbackRead">
        回滚旧读取（保留到账）
      </button>
      <span class="mode-note">回滚只切换读取适配器，不覆盖迁移后真实到账的款项，也不隐去历史核拨</span>
    </div>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">对账凭单</span>
        <strong class="stat-value">{{ total }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已核对（分协议）</span>
        <strong class="stat-value">{{ verifiedCount }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">待核拨款</span>
        <strong class="stat-value pending-value">{{ pendingCount }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">{{ year }} 年实支（已核拨去重）</span>
        <strong class="stat-value">{{ expenditure?.counted_yuan ?? '—' }} 元</strong>
      </article>
    </div>

    <p v-if="errorMessage" class="error-text" role="alert" data-testid="migration-error">{{ errorMessage }}</p>
    <p v-if="infoMessage" class="info-text" data-testid="migration-info">{{ infoMessage }}</p>

    <p class="ledger-rule" data-testid="ledger-rule">{{ expenditure?.rule ?? '正在按同一金额规则计算实支…' }}</p>

    <div v-if="expenditure && expenditure.pending_items.length" class="pending-box" data-testid="pending-grants">
      <h4>计算实支时需说明的待核具体拨款（不计入总额，请经办人跟进）</h4>
      <ul class="pending-list">
        <li v-for="item in expenditure.pending_items" :key="item.funding_id" :data-testid="`pending-grant-${item.funding_id}`">
          <div class="pending-line">
            <strong>{{ item.project || '未命名拨款项目' }}</strong>
            <span class="muted">｜核拨号/登记号：{{ item.approval_no }}</span>
            <span class="muted">｜状态：{{ item.status }}{{ item.approved ? '（已核拨）' : '' }}</span>
          </div>
          <div class="pending-line">
            原提交值：<code>{{ formatRawAmount(item.raw_amount) }}</code>
            <span class="reason-tag">{{ reasonLabel(item.reason) }}</span>
          </div>
          <div class="pending-line muted">{{ item.message }}</div>
          <button type="button" class="link" :data-testid="`follow-${item.funding_id}`" @click="openVerifyByNo(item.voucher_no)">
            经办人跟进核对
          </button>
        </li>
      </ul>
    </div>

    <div class="table-scroll">
      <table class="data-table voucher-table">
        <thead>
          <tr>
            <th>对账凭单号</th>
            <th>拨款项目</th>
            <th>核拨号/登记编号</th>
            <th>原提交值（可复阅）</th>
            <th>旧表示</th>
            <th>规范金额</th>
            <th>核对状态</th>
            <th>核查/到账</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="voucher in vouchers" :key="voucher.voucher_no" :data-testid="`voucher-row-${voucher.voucher_no}`">
            <td class="nowrap">{{ voucher.voucher_no }}</td>
            <td>{{ voucher.project || '—' }}</td>
            <td class="nowrap">{{ voucher.approval_no || '—' }}</td>
            <td><code class="raw-code">{{ formatRawAmount(voucher.raw_value) }}</code></td>
            <td>{{ representationLabel(voucher.representation) }}</td>
            <td class="nowrap">{{ voucher.canonical_yuan_display }}</td>
            <td>
              <span :class="['badge', voucher.amount_status === '已核对' ? 'badge-ok' : 'badge-pending']">
                {{ voucher.amount_status }}
              </span>
            </td>
            <td class="nowrap">
              <div>{{ voucher.reconcile_status }}</div>
              <div v-if="voucher.arrival_receipt_no" class="muted small">到账：{{ voucher.arrival_receipt_no }}</div>
              <div v-if="voucher.reconcile_status === '冲突待处理'" class="conflict-text">
                {{ voucher.conflict_note }}
              </div>
            </td>
            <td class="row-actions voucher-actions">
              <button
                v-if="voucher.amount_status !== '已核对'"
                type="button"
                class="link"
                :data-testid="`verify-${voucher.voucher_no}`"
                @click="openVerify(voucher)"
              >核对金额</button>
              <button
                type="button"
                class="link"
                :data-testid="`arrival-${voucher.voucher_no}`"
                @click="openArrival(voucher)"
              >登记到账凭证</button>
              <button
                v-if="voucher.reconcile_status === '冲突待处理'"
                type="button"
                class="link conflict-link"
                :data-testid="`reconcile-${voucher.voucher_no}`"
                @click="reconcileByArrival(voucher)"
              >按到账凭证核查</button>
            </td>
          </tr>
          <tr v-if="!vouchers.length">
            <td colspan="9" class="empty-state">暂无对账凭单，点击「执行迁移对账」扫描专项经费存量</td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 经办人核对待核金额 -->
    <div v-if="showVerify" class="modal-backdrop" data-testid="verify-modal" @click.self="showVerify = false">
      <form class="modal" @submit.prevent="submitVerify">
        <h3>经办人跟进核对 · {{ verifyTarget?.voucher_no }}</h3>
        <p class="modal-context">
          拨款项目：{{ verifyTarget?.project }}；原提交值：
          <code>{{ verifyTarget ? formatRawAmount(verifyTarget.raw_value) : '' }}</code>
          （{{ reasonLabel(verifyTarget?.pending_reason) }}）
        </p>
        <label class="create-field">
          <span>确认单位（原文本仅数字、单位不明时选择）</span>
          <select v-model="verifyUnit" data-testid="verify-unit">
            <option value="元">元（人民币元）</option>
            <option value="万元">万元</option>
            <option value="fen">分</option>
          </select>
        </label>
        <label class="create-field">
          <span>或直接录入规范金额（元，精确到分，优先于单位确认）</span>
          <input v-model="verifyYuan" inputmode="decimal" placeholder="例如 50000.00" data-testid="verify-yuan" />
        </label>
        <label class="create-field">
          <span>跟进说明</span>
          <input v-model="verifyNote" placeholder="如：与银行回单/拨款文件核对一致" data-testid="verify-note" />
        </label>
        <div class="page-actions">
          <button type="button" class="btn" @click="showVerify = false">取消</button>
          <button type="submit" class="btn primary" data-testid="submit-verify">确认核对并落账到分</button>
        </div>
      </form>
    </div>

    <!-- 登记实际到账凭证 -->
    <div v-if="showArrival" class="modal-backdrop" data-testid="arrival-modal" @click.self="showArrival = false">
      <form class="modal" @submit.prevent="submitArrival">
        <h3>登记实际到账凭证 · {{ arrivalTarget?.voucher_no }}</h3>
        <p class="modal-context">
          同一到账凭证号重复提交只计一次；新旧金额口径冲突时以实际到账凭证完成核查。
        </p>
        <label class="create-field">
          <span>到账凭证号（银行回单/拨款凭证号，留空则自动生成）</span>
          <input v-model="arrivalForm.receipt_no" placeholder="ARR-2026-0001" data-testid="arrival-receipt-no" />
        </label>
        <label class="create-field">
          <span>实际到账金额（元，精确到分）</span>
          <input v-model="arrivalForm.arrived_yuan" inputmode="decimal" required data-testid="arrival-amount" />
        </label>
        <label class="create-field">
          <span>到账日期</span>
          <input v-model="arrivalForm.arrived_date" type="date" data-testid="arrival-date" />
        </label>
        <label class="create-field">
          <span>付款方</span>
          <input v-model="arrivalForm.payer" placeholder="如：省财政厅" data-testid="arrival-payer" />
        </label>
        <label class="create-field checkbox-field">
          <input v-model="arrivalForm.resolve_conflict" type="checkbox" data-testid="arrival-resolve" />
          <span>金额与迁移口径冲突时，直接以到账凭证金额完成核查</span>
        </label>
        <div class="page-actions">
          <button type="button" class="btn" @click="showArrival = false">取消</button>
          <button type="submit" class="btn primary" data-testid="submit-arrival">登记到账凭证</button>
        </div>
      </form>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  migrationApi,
  formatRawAmount,
  type Expenditure,
  type Voucher,
} from '@/api/migration'

const year = ref(String(new Date().getFullYear()))
const mode = ref<'canonical' | 'legacy'>('canonical')
const vouchers = ref<Voucher[]>([])
const total = ref(0)
const expenditure = ref<Expenditure | null>(null)
const loading = ref(false)
const running = ref(false)
const errorMessage = ref('')
const infoMessage = ref('')

const showVerify = ref(false)
const verifyTarget = ref<Voucher | null>(null)
const verifyYuan = ref('')
const verifyUnit = ref('元')
const verifyNote = ref('')

const showArrival = ref(false)
const arrivalTarget = ref<Voucher | null>(null)
const arrivalForm = ref({
  receipt_no: '',
  arrived_yuan: '',
  arrived_date: new Date().toISOString().slice(0, 10),
  payer: '',
  note: '',
  resolve_conflict: true,
})

const verifiedCount = computed(() => vouchers.value.filter((v) => v.amount_status === '已核对').length)
const pendingCount = computed(() => vouchers.value.filter((v) => v.amount_status === '待核').length)

const REASON_LABELS: Record<string, string> = {
  EMPTY_AMOUNT: '金额为空',
  UNPARSEABLE_TEXT: '无法解析的文本',
  UNIT_UNCLEAR: '单位不明',
  TOO_MANY_DECIMALS: '超过两位小数',
  INVALID_AMOUNT: '金额协议非法',
  INVALID: '金额协议非法',
  NEGATIVE_AMOUNT: '负数金额',
}

function reasonLabel(reason: string | null | undefined): string {
  return (reason && REASON_LABELS[reason]) || reason || '待核'
}

function representationLabel(rep: string): string {
  if (rep === 'json_number') return 'JSON 数字'
  if (rep === 'form_text') return '表单文本'
  if (rep === 'new_protocol') return '新版协议'
  return rep
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : '操作失败，请稍后重试'
}

async function reload() {
  loading.value = true
  errorMessage.value = ''
  try {
    const [page, ledger, modeResp] = await Promise.all([
      migrationApi.listVouchers({ year: year.value, size: 200 }),
      migrationApi.expenditure(year.value),
      migrationApi.getReadMode(),
    ])
    vouchers.value = page.items
    total.value = page.total
    expenditure.value = ledger
    mode.value = modeResp.mode === 'legacy' ? 'legacy' : 'canonical'
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    loading.value = false
  }
}

async function runMigration() {
  running.value = true
  errorMessage.value = ''
  infoMessage.value = ''
  try {
    const result = await migrationApi.run()
    infoMessage.value =
      `迁移批次 ${result.batch_id ?? ''}：扫描 ${result.scanned ?? 0} 笔，新建凭单 ${result.created ?? 0} 张，` +
      `重放 ${result.replayed ?? 0} 次，待核 ${result.pending ?? 0} 张；同一核拨号重放只计一次。`
    await reload()
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    running.value = false
  }
}

async function switchMode(next: 'canonical' | 'legacy') {
  errorMessage.value = ''
  try {
    await migrationApi.setReadMode(next)
    mode.value = next
    infoMessage.value = next === 'legacy'
      ? '已切换为旧格式读取适配器：旧运行环境按原格式读取，规范凭单与到账数据不受影响。'
      : '已切换为十进制分协议读取。'
  } catch (error) {
    errorMessage.value = errorText(error)
  }
}

async function rollbackRead() {
  const confirmed = window.confirm(
    '确认回滚为旧格式读取？\n回滚只切换读取口径，不会删除对账凭单、到账凭证或历史核拨，也不会覆盖迁移后真实到账的款项。',
  )
  if (!confirmed) return
  errorMessage.value = ''
  try {
    const result = await migrationApi.rollback()
    mode.value = 'legacy'
    const preserved = result.preserved as { vouchers?: number; arrival_receipts?: number; report_links?: number; funding_approved?: number }
    infoMessage.value =
      `已回滚旧读取。安全保留：核拨 ${preserved.funding_approved ?? 0} 笔、凭单 ${preserved.vouchers ?? 0} 张、` +
      `到账凭证 ${preserved.arrival_receipts ?? 0} 张、年报关联 ${preserved.report_links ?? 0} 条。`
    await reload()
  } catch (error) {
    errorMessage.value = errorText(error)
  }
}

function openVerify(voucher: Voucher) {
  verifyTarget.value = voucher
  verifyYuan.value = voucher.canonical_yuan ?? ''
  verifyUnit.value = voucher.source_unit && ['元', '万元', 'fen'].includes(voucher.source_unit)
    ? voucher.source_unit
    : '元'
  verifyNote.value = ''
  showVerify.value = true
}

async function openVerifyByNo(voucherNo: string | null) {
  if (!voucherNo) {
    errorMessage.value = '该待核拨款尚未生成凭单，请先执行迁移对账'
    return
  }
  try {
    const voucher = vouchers.value.find((v) => v.voucher_no === voucherNo) ?? await migrationApi.getVoucher(voucherNo)
    openVerify(voucher)
  } catch (error) {
    errorMessage.value = errorText(error)
  }
}

async function submitVerify() {
  if (!verifyTarget.value) return
  errorMessage.value = ''
  try {
    const body = verifyYuan.value.trim()
      ? { yuan: verifyYuan.value.trim(), note: verifyNote.value.trim() || undefined }
      : { unit: verifyUnit.value, note: verifyNote.value.trim() || undefined }
    const result = await migrationApi.verifyVoucher(verifyTarget.value.voucher_no, body)
    infoMessage.value = result.message
    showVerify.value = false
    await reload()
  } catch (error) {
    errorMessage.value = errorText(error)
  }
}

function openArrival(voucher: Voucher) {
  arrivalTarget.value = voucher
  arrivalForm.value = {
    receipt_no: '',
    arrived_yuan: voucher.canonical_yuan ?? '',
    arrived_date: new Date().toISOString().slice(0, 10),
    payer: '',
    note: '',
    resolve_conflict: true,
  }
  showArrival.value = true
}

async function submitArrival() {
  if (!arrivalTarget.value) return
  if (!arrivalForm.value.arrived_yuan.trim()) {
    errorMessage.value = '请填写实际到账金额'
    return
  }
  errorMessage.value = ''
  try {
    const result = await migrationApi.registerArrival({
      receipt_no: arrivalForm.value.receipt_no.trim() || undefined,
      funding_id: arrivalTarget.value.funding_id,
      arrived_yuan: arrivalForm.value.arrived_yuan.trim(),
      arrived_date: arrivalForm.value.arrived_date || undefined,
      payer: arrivalForm.value.payer.trim() || undefined,
      note: arrivalForm.value.note.trim() || undefined,
      resolve_conflict: arrivalForm.value.resolve_conflict,
    })
    infoMessage.value = result.message
    showArrival.value = false
    await reload()
  } catch (error) {
    errorMessage.value = errorText(error)
  }
}

async function reconcileByArrival(voucher: Voucher) {
  errorMessage.value = ''
  try {
    const result = await migrationApi.reconcileVoucher(voucher.voucher_no, { basis: 'arrival' })
    infoMessage.value = result.message
    await reload()
  } catch (error) {
    errorMessage.value = errorText(error)
  }
}

onMounted(reload)
</script>

<style scoped>
.migration-panel {
  margin-top: 28px;
  padding: 18px;
  background: #fff;
  border: 1px solid var(--border, #cfdbd5);
  border-radius: 12px;
}
.panel-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  flex-wrap: wrap;
}
.panel-head h3 {
  margin: 0 0 6px;
  font-size: 18px;
}
.panel-hint {
  margin: 0;
  color: var(--muted, #50665e);
  font-size: 13px;
  line-height: 1.7;
  max-width: 760px;
}
.panel-actions {
  display: flex;
  gap: 10px;
  align-items: flex-end;
  flex-wrap: wrap;
}
.year-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--muted, #50665e);
}
.year-field input {
  width: 110px;
  padding: 8px;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  font: inherit;
}
.mode-bar {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
  margin: 14px 0 10px;
}
.mode-label,
.mode-note {
  font-size: 12px;
  color: var(--muted, #50665e);
}
.mode-note {
  flex-basis: 100%;
}
.pending-value {
  color: #b42318;
}
.info-text {
  color: #175849;
  font-size: 13px;
  background: #eef6ef;
  border: 1px solid #cfe3d4;
  padding: 8px 12px;
  border-radius: 8px;
}
.ledger-rule {
  font-size: 12px;
  color: var(--muted, #50665e);
  line-height: 1.7;
  margin: 10px 0;
}
.pending-box {
  background: #fff7ed;
  border: 1px solid #f0c9a0;
  border-radius: 10px;
  padding: 12px 14px;
  margin: 12px 0;
}
.pending-box h4 {
  margin: 0 0 8px;
  font-size: 14px;
  color: #9a4a06;
}
.pending-list {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.pending-line {
  font-size: 13px;
  line-height: 1.7;
}
.muted {
  color: var(--muted, #50665e);
}
.small {
  font-size: 12px;
}
.raw-code,
.pending-line code,
.modal-context code {
  background: #f1f4f2;
  padding: 1px 6px;
  border-radius: 4px;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 12px;
  word-break: break-all;
}
.reason-tag {
  display: inline-block;
  margin-left: 8px;
  padding: 1px 8px;
  border-radius: 999px;
  background: #fdecec;
  color: #b42318;
  font-size: 12px;
}
.badge {
  display: inline-block;
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 12px;
  white-space: nowrap;
}
.badge-ok {
  background: #e6f4ea;
  color: #1e6b3a;
}
.badge-pending {
  background: #fdecec;
  color: #b42318;
}
.conflict-text {
  color: #b54708;
  font-size: 12px;
  margin-top: 2px;
}
.conflict-link {
  color: #b54708;
  font-weight: 700;
}
.nowrap {
  white-space: nowrap;
}
.voucher-actions {
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}
.modal-context {
  font-size: 13px;
  color: var(--muted, #50665e);
  line-height: 1.7;
}
.checkbox-field {
  flex-direction: row !important;
  align-items: center;
  gap: 8px;
}
.checkbox-field input {
  width: auto;
}
</style>
