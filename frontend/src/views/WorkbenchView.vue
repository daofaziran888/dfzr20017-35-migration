<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ displayCell(column, row[column]) }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table></div>

    <FundingMigrationPanel v-if="meta.key === 'funding'" />
    <AnnualFundPanel v-if="meta.key === 'annual_report'" :tick="annualPanelTick" />

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <p v-if="meta.key === 'funding'" class="amount-hint" data-testid="funding-amount-hint">
          拨付金额支持旧表单文本（如 120000元、12.5万元、￥12,345.67）与新版分协议；
          单位不明或换算到元后超过两位小数的存量会识别为「待核」，不会把无意义文本解释成零元。
        </p>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <template v-if="meta.key === 'funding' && field === '拨付金额'">
            <div class="amount-mode" data-testid="funding-amount-mode">
              <label class="amount-mode-option">
                <input v-model="fundingAmountMode" type="radio" value="text" data-testid="amount-mode-text" />
                旧表单文本（如 120000元、12.5万元）
              </label>
              <label class="amount-mode-option">
                <input v-model="fundingAmountMode" type="radio" value="fen" data-testid="amount-mode-fen" />
                新版分协议（按元录入，精确到分）
              </label>
            </div>
            <input
              v-if="fundingAmountMode === 'text'"
              v-model="createValues[field]"
              :data-testid="`create-${field}`"
              required
              placeholder="支持元/万元、千分位与货币符号；单位不明将进入待核"
            />
            <input
              v-else
              v-model="fundingNewYuan"
              type="number"
              min="0"
              step="0.01"
              required
              data-testid="create-拨付金额-fen"
              placeholder="规范金额（元），如 150000.00"
            />
          </template>
          <input
            v-else
            v-model="createValues[field]"
            :data-testid="`create-${field}`"
            :required="meta.fields.slice(0, 3).includes(field)"
          />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'
import FundingMigrationPanel from '@/components/FundingMigrationPanel.vue'
import AnnualFundPanel from '@/components/AnnualFundPanel.vue'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
// 专项经费新建表单：旧文本模式 / 新版分协议（按元录入）模式
const fundingAmountMode = ref<'text' | 'fen'>('text')
const fundingNewYuan = ref('')
// 年报新建后通知资金页面板刷新报告下拉
const annualPanelTick = ref(0)
const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === (meta.statuses.includes('已确认') ? '已确认' : meta.statuses[meta.statuses.length - 1])).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

/** 表格单元格渲染：新版金额协议对象在「拨付金额」列显示为可读的分/元文本。 */
function displayCell(column: string, value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  if (column === '拨付金额' && typeof value === 'object') {
    const record = value as Record<string, unknown>
    if (typeof record.amount_fen === 'number') {
      return `${(record.amount_fen / 100).toFixed(2)} 元（新协议 ${record.amount_fen} 分）`
    }
    return JSON.stringify(value)
  }
  return String(value)
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  fundingAmountMode.value = 'text'
  fundingNewYuan.value = ''
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const payloadValues: Record<string, unknown> = { ...createValues.value }
    if (meta.key === 'funding' && fundingAmountMode.value === 'fen') {
      const yuan = Number(fundingNewYuan.value)
      if (!Number.isFinite(yuan) || yuan < 0) {
        throw new Error('请输入合法的新版金额（元，非负）')
      }
      // 按十进制分四舍五入到整数分（输入框 step=0.01，正常无需舍入）
      payloadValues['拨付金额'] = {
        protocol: 'decimal-fen-v1',
        amount_fen: Math.round(yuan * 100),
      }
    }
    const result = await createEntry(meta.key, payloadValues)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    annualPanelTick.value += 1
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

let requestNumber = 0
async function reload() {
  const current = ++requestNumber
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    if (current !== requestNumber) return
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    if (current === requestNumber) errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>

<style scoped>
.amount-hint {
  margin: 0 0 12px;
  padding: 8px 10px;
  background: #f1f6f3;
  border: 1px solid #cfdbd5;
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.7;
  color: #50665e;
}
.amount-mode {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 4px 0 8px;
  font-size: 12px;
  color: #50665e;
}
.amount-mode-option {
  display: flex;
  align-items: center;
  gap: 6px;
}
.amount-mode-option input {
  width: auto;
  min-height: auto;
}
</style>
