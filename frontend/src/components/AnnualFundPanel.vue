<template>
  <section class="annual-fund-panel" data-testid="annual-fund-panel">
    <header class="panel-head">
      <div>
        <h3>年度报告资金页 · 关联金额迁移对账凭单</h3>
        <p class="panel-hint">{{ page?.workflow_hint ?? '经办人先在「专项经费」提交旧表单或新版金额表单并完成核拨，再回到本页关联对账凭单。' }}</p>
      </div>
      <label class="report-field">
        <span>选择年度报告</span>
        <select v-model="selectedReportId" data-testid="report-select" @change="loadPage">
          <option v-for="report in reports" :key="String(report.id)" :value="Number(report.id)">
            #{{ report.id }} ｜ {{ String(report['报告年度'] ?? '未填年度') }} ｜ {{ String(report.status) }}
          </option>
        </select>
      </label>
    </header>

    <p v-if="errorMessage" class="error-text" role="alert" data-testid="annual-fund-error">{{ errorMessage }}</p>
    <p v-if="infoMessage" class="info-text" data-testid="annual-fund-info">{{ infoMessage }}</p>

    <div v-if="loading" class="muted">正在打开该年度资金录入…</div>

    <template v-else-if="page">
      <div class="stat-row">
        <article class="stat-card">
          <span class="stat-label">已关联凭单</span>
          <strong class="stat-value">{{ page.linked_count }}</strong>
        </article>
        <article class="stat-card">
          <span class="stat-label">关联凭单规范金额合计</span>
          <strong class="stat-value">{{ page.linked_verified_yuan }} 元</strong>
        </article>
        <article class="stat-card">
          <span class="stat-label">该年度实支（去重后）</span>
          <strong class="stat-value">{{ page.expenditure.counted_yuan }} 元</strong>
        </article>
        <article class="stat-card">
          <span class="stat-label">待核具体拨款</span>
          <strong class="stat-value pending-value">{{ page.expenditure.pending_count }}</strong>
        </article>
      </div>

      <div v-if="page.expenditure.pending_items.length" class="pending-box" data-testid="annual-pending-box">
        <h4>以下待核拨款暂不进入年报规范资金，需经办人在专项经费页跟进</h4>
        <ul>
          <li v-for="item in page.expenditure.pending_items" :key="item.funding_id">
            <strong>{{ item.project || '未命名拨款项目' }}</strong>
            ｜{{ item.approval_no }} ｜原录入 <code>{{ formatRawAmount(item.raw_amount) }}</code>
            <span class="reason-tag">{{ reasonLabel(item.reason) }}</span>
          </li>
        </ul>
      </div>

      <h4 class="section-title">已关联的金额迁移对账凭单（用于年报规范金额）</h4>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>凭单号</th>
              <th>拨款项目</th>
              <th>核拨号</th>
              <th>原提交值</th>
              <th>规范金额</th>
              <th>状态</th>
              <th>到账凭证</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="voucher in page.linked" :key="voucher.voucher_no" :data-testid="`linked-${voucher.voucher_no}`">
              <td class="nowrap">{{ voucher.voucher_no }}</td>
              <td>{{ voucher.project || '—' }}</td>
              <td class="nowrap">{{ voucher.approval_no || '—' }}</td>
              <td><code class="raw-code">{{ formatRawAmount(voucher.raw_value) }}</code></td>
              <td class="nowrap">{{ voucher.canonical_yuan_display }}</td>
              <td>
                <span :class="['badge', voucher.amount_status === '已核对' ? 'badge-ok' : 'badge-pending']">
                  {{ voucher.amount_status }}
                </span>
              </td>
              <td class="nowrap">{{ voucher.arrival_receipt_no || '—' }}</td>
              <td>
                <button
                  type="button"
                  class="link"
                  :data-testid="`unlink-${voucher.voucher_no}`"
                  @click="unlink(voucher)"
                >取消关联</button>
              </td>
            </tr>
            <tr v-if="!page.linked.length">
              <td colspan="8" class="empty-state">尚未关联凭单，请从下方候选凭单中选择并关联</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="candidate-head">
        <h4 class="section-title">可关联的{{ page.report_year || '该' }}年度对账凭单</h4>
        <button
          type="button"
          class="btn primary"
          data-testid="associate-selected"
          :disabled="associating || selectedCount === 0"
          @click="associateSelected"
        >
          {{ associating ? '关联中…' : `关联选中凭单（${selectedCount}）` }}
        </button>
      </div>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th class="check-col">选择</th>
              <th>凭单号</th>
              <th>拨款项目</th>
              <th>核拨号</th>
              <th>原提交值</th>
              <th>规范金额</th>
              <th>状态</th>
              <th>核查状态</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="voucher in page.candidates" :key="voucher.voucher_no" :data-testid="`candidate-${voucher.voucher_no}`">
              <td>
                <input
                  type="checkbox"
                  :checked="selected.has(voucher.voucher_no)"
                  :data-testid="`select-${voucher.voucher_no}`"
                  @change="onToggle(voucher.voucher_no, $event)"
                />
              </td>
              <td class="nowrap">{{ voucher.voucher_no }}</td>
              <td>{{ voucher.project || '—' }}</td>
              <td class="nowrap">{{ voucher.approval_no || '—' }}</td>
              <td><code class="raw-code">{{ formatRawAmount(voucher.raw_value) }}</code></td>
              <td class="nowrap">{{ voucher.canonical_yuan_display }}</td>
              <td>
                <span :class="['badge', voucher.amount_status === '已核对' ? 'badge-ok' : 'badge-pending']">
                  {{ voucher.amount_status }}
                </span>
              </td>
              <td class="nowrap">{{ voucher.reconcile_status }}</td>
            </tr>
            <tr v-if="!page.candidates.length">
              <td colspan="8" class="empty-state">没有可关联的候选凭单（可能已全部关联，或该年度尚无迁移凭单）</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <p v-else class="muted">暂无可打开的年度报告，请先在年度报告模块登记年报档案。</p>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'

import { listEntries } from '@/api/backend-service'
import {
  formatRawAmount,
  migrationApi,
  type FundPage,
  type Voucher,
} from '@/api/migration'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ tick?: number }>()

const reports = ref<EntryRow[]>([])
const selectedReportId = ref<number | null>(null)
const page = ref<FundPage | null>(null)
const loading = ref(false)
const associating = ref(false)
const errorMessage = ref('')
const infoMessage = ref('')
const selected = ref<Set<string>>(new Set())

const selectedCount = computed(() => selected.value.size)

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

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : '操作失败，请稍后重试'
}

async function loadReports() {
  try {
    const result = await listEntries('annual_report')
    reports.value = result.items
    if (reports.value.length) {
      const latest = [...reports.value].sort((a, b) => Number(b.id) - Number(a.id))[0]
      selectedReportId.value = Number(latest.id)
      await loadPage()
    }
  } catch (error) {
    errorMessage.value = errorText(error)
  }
}

async function loadPage() {
  if (selectedReportId.value === null) return
  loading.value = true
  errorMessage.value = ''
  infoMessage.value = ''
  selected.value = new Set()
  try {
    page.value = await migrationApi.fundPage(selectedReportId.value)
  } catch (error) {
    errorMessage.value = errorText(error)
    page.value = null
  } finally {
    loading.value = false
  }
}

function onToggle(voucherNo: string, event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  const next = new Set(selected.value)
  if (checked) next.add(voucherNo)
  else next.delete(voucherNo)
  selected.value = next
}

async function associateSelected() {
  if (selectedReportId.value === null || selected.value.size === 0) return
  associating.value = true
  errorMessage.value = ''
  try {
    const result = await migrationApi.associate(selectedReportId.value, [...selected.value])
    infoMessage.value = `已关联 ${result.added.length} 张凭单（重复关联自动幂等）`
    await loadPage()
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    associating.value = false
  }
}

async function unlink(voucher: Voucher) {
  if (selectedReportId.value === null) return
  errorMessage.value = ''
  try {
    await migrationApi.unassociate(selectedReportId.value, voucher.voucher_no)
    infoMessage.value = `已取消关联 ${voucher.voucher_no}（凭单本身保留）`
    await loadPage()
  } catch (error) {
    errorMessage.value = errorText(error)
  }
}

onMounted(loadReports)

// 父页面新建年报后递增 tick：刷新报告下拉并打开最新报告的资金页
watch(() => props.tick, (tick) => {
  if (tick) void loadReports()
})
</script>

<style scoped>
.annual-fund-panel {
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
.report-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--muted, #50665e);
}
.report-field select {
  min-width: 260px;
  padding: 8px;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  font: inherit;
}
.info-text {
  color: #175849;
  font-size: 13px;
  background: #eef6ef;
  border: 1px solid #cfe3d4;
  padding: 8px 12px;
  border-radius: 8px;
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
.pending-box ul {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
  line-height: 1.7;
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
.section-title {
  margin: 18px 0 8px;
  font-size: 15px;
}
.candidate-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.check-col {
  width: 40px;
  text-align: center;
}
.raw-code {
  background: #f1f4f2;
  padding: 1px 6px;
  border-radius: 4px;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 12px;
  word-break: break-all;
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
.nowrap {
  white-space: nowrap;
}
.pending-value {
  color: #b42318;
}
.muted {
  color: var(--muted, #50665e);
  font-size: 13px;
}
</style>
