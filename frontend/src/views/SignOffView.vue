<template>
  <section class="page signoff-page" data-module="signoff">
    <header class="page-head">
      <div>
        <h2>收购签认清单</h2>
        <p class="page-desc">
          按出塘批次与收购商导出可回填的码头签收凭据（纸单）；码头现场签认后回办公室上传回单，
          按导出行号幂等签收并同步销售合同签收台账；改约只转移未实装份额，已装车重量锁定。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="signoff-export" type="button" :disabled="busy"
                @click="submitIssue(true)">
          {{ busy ? '处理中…' : '生成并下载签认清单' }}
        </button>
        <button class="btn" data-testid="signoff-create" type="button" :disabled="busy"
                @click="submitIssue(false)">仅生成凭据</button>
        <button class="btn ghost" type="button" @click="reloadAll">刷新台账</button>
      </div>
    </header>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">签认清单（纸单）</span>
        <strong class="stat-value">{{ sheets.length }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已签收行数</span>
        <strong class="stat-value">{{ signedLineCount }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">台账累计核销 kg</span>
        <strong class="stat-value">{{ ledgerWrittenKg }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">对账未决问题</span>
        <strong class="stat-value" :class="{ 'warn-value': openIssueCount > 0 }">{{ openIssueCount }}</strong>
      </article>
    </div>

    <p v-if="errorMessage" class="error-text signoff-banner" data-testid="signoff-error">{{ errorMessage }}</p>
    <p v-if="noticeMessage" class="signoff-notice" data-testid="signoff-notice">{{ noticeMessage }}</p>

    <!-- 导出条件 -->
    <form class="filter-bar signoff-form" data-testid="signoff-issue-form" @submit.prevent="submitIssue(true)">
      <label class="filter-item">
        <span>纸单编号（如 H6，重复导出幂等）</span>
        <input v-model="issueForm.paper_no" data-testid="issue-paper-no" placeholder="H6" />
      </label>
      <label class="filter-item">
        <span>批次编号（如 H6）</span>
        <input v-model="issueForm.batch" data-testid="issue-batch" placeholder="H6" />
      </label>
      <label class="filter-item">
        <span>关联收获批次（可选）</span>
        <select v-model="issueForm.harvest_id" data-testid="issue-harvest" @change="onHarvestPick">
          <option value="">不关联</option>
          <option v-for="h in harvestRows" :key="String(h.id)" :value="String(h.id)">
            #{{ h.id }} {{ h['收获日期'] }} {{ h['养殖区'] }} {{ h['出塘规格'] }} {{ h['收购商'] }}
          </option>
        </select>
      </label>
      <label class="filter-item">
        <span>收购商（清单绑定）</span>
        <input v-model="issueForm.buyer" data-testid="issue-buyer" placeholder="厦门水产集团" />
      </label>
      <label class="filter-item">
        <span>这次委托重量 kg</span>
        <input v-model="issueForm.weight" data-testid="issue-weight" inputmode="decimal" placeholder="1200" />
      </label>
      <label class="filter-item">
        <span>批次总重量 kg（可选）</span>
        <input v-model="issueForm.total_weight_kg" data-testid="issue-total" inputmode="decimal" placeholder="1200" />
      </label>
      <label class="filter-item">
        <span>约定规格（留空取收获原表）</span>
        <input v-model="issueForm.spec" data-testid="issue-spec" placeholder="520g/尾" />
      </label>
      <label class="filter-item">
        <span>合同编号（可选）</span>
        <input v-model="issueForm.contract_no" data-testid="issue-contract" placeholder="SALE-..." />
      </label>
      <label class="filter-item">
        <span>合同员/操作员</span>
        <input v-model="issueForm.operator" data-testid="issue-operator" placeholder="合同员小陈" />
      </label>
      <button class="btn primary" type="submit" data-testid="issue-submit">导出凭据</button>
    </form>

    <!-- 对账 -->
    <section class="signoff-card" data-testid="reconcile-panel">
      <h3>批次对账（改约与回填同时到达时核对实际可确认重量）</h3>
      <form class="filter-bar" @submit.prevent="runReconcile(false)">
        <label class="filter-item">
          <span>批次编号 / 纸单编号</span>
          <input v-model="reconKey" data-testid="recon-key" placeholder="H6" />
        </label>
        <button class="btn primary" type="submit" data-testid="recon-query">查询对账</button>
      </form>
      <div v-if="recon" class="recon-grid">
        <div class="recon-item"><span>批次</span><strong>{{ recon.batch_label }}</strong></div>
        <div class="recon-item"><span>批次总重量 kg</span><strong>{{ fmt(recon.total_kg) }}</strong></div>
        <div class="recon-item"><span>实际可确认 kg</span><strong class="good">{{ fmt(recon['实际可确认重量kg'] ?? recon.confirmed_kg) }}</strong></div>
        <div class="recon-item"><span>已委托 kg</span><strong>{{ fmt(recon['委托重量kg'] ?? recon.entrusted_kg) }}</strong></div>
        <div class="recon-item"><span>待签认 kg</span><strong class="warn">{{ fmt(recon['待签认重量kg'] ?? recon.pending_kg) }}</strong></div>
        <div class="recon-item"><span>可用余量 kg</span><strong>{{ fmt(recon['可用余量kg'] ?? recon.available_kg) }}</strong></div>
        <div class="recon-item wide"><span>剩余问题负责人</span><strong>{{ recon['问题负责人'] || '无未决问题' }}</strong></div>
      </div>
      <div v-if="recon && recon.remaining_issues && recon.remaining_issues.length" class="table-scroll">
        <table class="data-table">
          <thead>
            <tr><th>类型</th><th>导出行</th><th>收购商/责任方</th><th>涉及重量kg</th><th>问题说明</th><th>负责人</th></tr>
          </thead>
          <tbody>
            <tr v-for="(issue, idx) in recon.remaining_issues" :key="idx" data-testid="recon-issue-row">
              <td>{{ issue['类型'] }}</td>
              <td>{{ issue['导出行号'] || issue['行代码'] || '—' }}</td>
              <td>{{ issue['收购商'] || '—' }}</td>
              <td>{{ fmt(issue['涉及重量kg'] ?? issue['重量kg']) }}</td>
              <td class="issue-desc">{{ issue['问题'] || issue['问题描述'] }}</td>
              <td>{{ issue['负责人'] || issue.owner || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 清单列表 -->
    <section class="signoff-card">
      <h3>收购签认清单 / 码头纸单</h3>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>清单/纸单编号</th><th>出塘批次</th><th>收购商</th><th>合同</th>
              <th>委托合计 kg</th><th>已签认 kg</th><th>状态</th><th>导出时间</th><th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="sheet in sheets" :key="String(sheet.id)" :data-testid="`sheet-row-${sheet.id}`">
              <td>{{ sheet['纸单编号'] || sheet['清单编号'] }}</td>
              <td>{{ sheet['出塘批次'] }}</td>
              <td>{{ sheet['收购商'] }}</td>
              <td>{{ sheet['合同编号'] || '待匹配' }}</td>
              <td>{{ fmt(sheet['委托重量kg']) }}</td>
              <td>{{ fmt(sheet['已签认重量kg']) }}</td>
              <td><span class="sign-status" :class="`sign-status-${sheet['状态']}`">{{ sheet['状态'] }}</span></td>
              <td>{{ sheet['导出时间'] }}</td>
              <td class="row-actions">
                <button class="link" type="button" :data-testid="`sheet-detail-${sheet.id}`" @click="openDetail(sheet)">明细/回填</button>
                <button class="link" type="button" @click="downloadCopy(sheet)">下载副本</button>
                <button class="link" type="button" :data-testid="`sheet-reassign-${sheet.id}`" @click="openReassign(sheet)">改约</button>
              </td>
            </tr>
            <tr v-if="!sheets.length">
              <td colspan="9" class="empty-state">暂无签认清单，请先按批次与收购商导出</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 合同签收台账 -->
    <section class="signoff-card">
      <h3>合同签收台账（码头凭据回填自动同步）</h3>
      <form class="filter-bar" @submit.prevent="contractSign">
        <label class="filter-item">
          <span>销售合同 id 或编号</span>
          <input v-model="contractRef" data-testid="contract-ref" placeholder="1 或 SALE-20260901" />
        </label>
        <label class="filter-item grow">
          <span>按导出行号正式签收（逗号分隔，可留空）</span>
          <input v-model="contractLines" data-testid="contract-lines" placeholder="H6-1,H6-R1-1" />
        </label>
        <button class="btn" type="submit" data-testid="contract-sign-submit">合同办理签收</button>
      </form>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>台账编号</th><th>合同编号</th><th>收购商</th><th>批次</th><th>导出行号</th>
              <th>约定规格</th><th>委托 kg</th><th>核销实装 kg</th><th>签收人</th><th>签认时间</th><th>回单</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="entry in ledger" :key="String(entry.id)" data-testid="ledger-row">
              <td>{{ entry['台账编号'] }}</td>
              <td>{{ entry['合同编号'] || '待匹配合同' }}</td>
              <td>{{ entry['收购商'] }}</td>
              <td>{{ entry['出塘批次'] }}</td>
              <td>{{ entry['行代码'] || entry['导出行号'] }}</td>
              <td>{{ entry['约定规格'] }}</td>
              <td>{{ fmt(entry['委托重量kg']) }}</td>
              <td><strong>{{ fmt(entry['核销重量kg']) }}</strong></td>
              <td>{{ entry['签收人'] }}</td>
              <td>{{ entry['签认时间'] }}</td>
              <td>{{ entry['回单编号'] }}</td>
            </tr>
            <tr v-if="!ledger.length">
              <td colspan="11" class="empty-state">回填码头回单后，这里生成合同签收台账记录</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 明细 / 回填弹窗 -->
    <div v-if="detailSheet" class="modal-backdrop" data-testid="detail-modal" @click.self="closeDetail">
      <div class="modal signoff-modal">
        <h3>签认清单 {{ detailSheet['清单编号'] }}（{{ detailSheet['收购商'] }} · {{ detailSheet['出塘批次'] }}）</h3>
        <p class="modal-meta">
          纸单编号：{{ detailSheet['纸单编号'] }}｜约定规格：{{ detailSheet['约定规格'] || '—' }}｜
          状态：{{ detailSheet['状态'] }}｜操作员：{{ detailSheet['操作员'] || '—' }}
        </p>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>导出行号</th><th>收购商</th><th>约定规格</th><th>委托 kg</th><th>实装 kg</th>
                <th>签收人</th><th>签认时间</th><th>状态</th><th>本次回填实装</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="line in detailSheet['明细']" :key="line['行代码']">
                <td>{{ line['行代码'] }}<br /><small>行号 {{ line['行号'] }}</small></td>
                <td>{{ line['收购商'] }}</td>
                <td>{{ line['约定规格'] || '—' }}</td>
                <td>{{ fmt(line['委托重量kg']) }}</td>
                <td>{{ fmt(line['实装重量kg']) }}</td>
                <td>{{ line['签收人'] || '—' }}</td>
                <td>{{ line['签认时间'] || '—' }}</td>
                <td>{{ line['状态'] }}</td>
                <td>
                  <input v-if="line['状态'] !== '已签认'" class="inline-input"
                         :data-testid="`bf-weight-${line['行代码']}`"
                         v-model="bfWeights[line['行代码']]" inputmode="decimal"
                         :placeholder="String(line['委托重量kg'] ?? '')" />
                  <span v-else class="good">已核销</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="bf-bar">
          <label class="filter-item">
            <span>签收人</span>
            <input v-model="bfSigner" data-testid="bf-signer" placeholder="码头签收人" />
          </label>
          <label class="filter-item">
            <span>回单编号</span>
            <input v-model="bfReceipt" data-testid="bf-receipt" placeholder="HD-..." />
          </label>
          <button class="btn ghost" type="button" @click="fillEntrustWeights">按委托重量填</button>
          <button class="btn primary" type="button" data-testid="bf-submit" :disabled="busy" @click="submitBackfill">
            {{ busy ? '提交中…' : '上传回单并办理签收' }}
          </button>
        </div>
        <div v-if="detailResult" class="signoff-result" :class="{ bad: !detailResult.ok }" data-testid="bf-result">
          {{ detailResult.message }}
        </div>
        <div class="page-actions modal-actions">
          <button class="btn" type="button" @click="closeDetail">关闭</button>
        </div>
      </div>
    </div>

    <!-- 改约弹窗 -->
    <div v-if="reassignSheet" class="modal-backdrop" data-testid="reassign-modal" @click.self="closeReassign">
      <form class="modal signoff-modal" @submit.prevent="submitReassign">
        <h3>改约：{{ reassignSheet['纸单编号'] }} / {{ reassignSheet['收购商'] }}</h3>
        <p class="modal-meta">只能改约该行尚未实装确认的重量；已实际装车的重量锁定，不会回到可用余量。</p>
        <label class="create-field">
          <span>源导出行</span>
          <select v-model="raForm.lineCode" data-testid="ra-line">
            <option v-for="line in reassignSheet['明细']" :key="line['行代码']" :value="line['行代码']">
              {{ line['行代码'] }}｜委托 {{ fmt(line['委托重量kg']) }}kg｜
              已实装 {{ fmt(line['实装重量kg']) }}kg｜{{ line['状态'] }}
            </option>
          </select>
        </label>
        <div class="ra-grid">
          <label class="create-field">
            <span>改约重量 kg（200）</span>
            <input v-model="raForm.amount" data-testid="ra-amount" inputmode="decimal" placeholder="200" required />
          </label>
          <label class="create-field">
            <span>接收另一车收购商</span>
            <input v-model="raForm.target_buyer" data-testid="ra-buyer" placeholder="福州远洋渔业" required />
          </label>
          <label class="create-field">
            <span>另一车车牌/车号</span>
            <input v-model="raForm.target_truck_no" data-testid="ra-truck" placeholder="闽渔-888" />
          </label>
          <label class="create-field">
            <span>目标纸单编号（可选）</span>
            <input v-model="raForm.target_paper_no" data-testid="ra-paper" placeholder="默认 H6-R1" />
          </label>
        </div>
        <label class="create-field">
          <span>改约原因</span>
          <input v-model="raForm.reason" data-testid="ra-reason" placeholder="品质核实后改约另一车" />
        </label>
        <div v-if="raResult" class="signoff-result" :class="{ bad: !raResult.ok }" data-testid="ra-result">
          {{ raResult.message }}
        </div>
        <div class="page-actions modal-actions">
          <button class="btn" type="button" @click="closeReassign">取消</button>
          <button class="btn primary" type="submit" data-testid="ra-submit" :disabled="busy">确认改约</button>
        </div>
      </form>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'

import { listEntries } from '@/api/backend-service'
import {
  backfillReceipt,
  contractSignOff,
  downloadSheetCopy,
  downloadSignSheetCsv,
  getSignSheet,
  issueSignSheet,
  listLedger,
  listSignSheets,
  reassignWeight,
  reconcile,
  type SignSheet,
} from '@/api/signoff'
import type { EntryRow } from '@/data/types'

const route = useRoute()

const busy = ref(false)
const errorMessage = ref('')
const noticeMessage = ref('')

const sheets = ref<SignSheet[]>([])
const ledger = ref<any[]>([])
const harvestRows = ref<EntryRow[]>([])
const reconKey = ref('H6')
const recon = ref<any>(null)
const contractRef = ref('')
const contractLines = ref('')

const issueForm = ref({
  paper_no: '',
  batch: '',
  harvest_id: '',
  buyer: '',
  weight: '',
  total_weight_kg: '',
  spec: '',
  contract_no: '',
  operator: '合同办',
  truck_no: '',
})

const detailSheet = ref<SignSheet | null>(null)
const bfWeights = ref<Record<string, string>>({})
const bfSigner = ref('')
const bfReceipt = ref('')
const detailResult = ref<{ ok: boolean; message: string } | null>(null)

const reassignSheet = ref<SignSheet | null>(null)
const raForm = ref({ lineCode: '', amount: '200', target_buyer: '', target_truck_no: '', target_paper_no: '', reason: '' })
const raResult = ref<{ ok: boolean; message: string } | null>(null)

const signedLineCount = computed(() =>
  sheets.value.reduce((sum, sheet) => sum + sheet['明细'].filter((line) => line['状态'] === '已签认').length, 0),
)
const ledgerWrittenKg = computed(() =>
  ledger.value.reduce((sum, entry) => sum + Number(entry['核销重量kg'] || 0), 0),
)
const openIssueCount = computed(() => (recon.value?.remaining_issues?.length ?? 0))

function fmt(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  const num = Number(value)
  if (Number.isFinite(num)) {
    return Number.isInteger(num) ? String(num) : num.toFixed(2).replace(/\.?0+$/, '')
  }
  return String(value)
}

function flash(message: string) {
  noticeMessage.value = message
  window.setTimeout(() => {
    if (noticeMessage.value === message) noticeMessage.value = ''
  }, 6000)
}

async function reloadSheets(): Promise<void> {
  const result = await listSignSheets()
  sheets.value = result.items ?? []
}

async function reloadLedger(): Promise<void> {
  const result = await listLedger()
  ledger.value = result.items ?? []
}

async function loadHarvests(): Promise<void> {
  try {
    const page = await listEntries('harvest', {})
    harvestRows.value = page.items
  } catch {
    harvestRows.value = []
  }
}

function onHarvestPick(): void {
  const id = issueForm.value.harvest_id
  const row = harvestRows.value.find((h) => String(h.id) === id)
  if (!row) return
  issueForm.value.spec = String(row['出塘规格'] ?? '')
  issueForm.value.buyer = String(row['收购商'] ?? '')
  const total = String(row['总重量'] ?? '').replace(/[^0-9.]/g, '')
  issueForm.value.total_weight_kg = total
  if (!issueForm.value.batch) issueForm.value.batch = `H${row.id}`
  if (!reconKey.value || reconKey.value === 'H6') reconKey.value = `H${row.id}`
}

function issueParams(): Record<string, string> {
  const f = issueForm.value
  const params: Record<string, string> = {}
  for (const [key, value] of Object.entries(f)) {
    if (value !== '' && value !== null && value !== undefined) params[key] = String(value)
  }
  return params
}

async function submitIssue(download: boolean): Promise<void> {
  errorMessage.value = ''
  const params = issueParams()
  if (!params.buyer) {
    errorMessage.value = '请填写收购商（清单按收购商绑定）'
    return
  }
  if (!params.batch && !params.harvest_id) {
    errorMessage.value = '请填写批次编号或选择关联收获批次'
    return
  }
  if (!params.weight || Number(params.weight) <= 0) {
    errorMessage.value = '请填写大于 0 的这次委托重量（kg）'
    return
  }
  busy.value = true
  try {
    if (download) {
      const code = params.paper_no || params.batch || 'sign-sheet'
      await downloadSignSheetCsv(params, `收购签认清单-${code}.csv`)
      flash('签认清单 CSV 已生成并下载，可打印供码头签认')
    } else {
      const result = await issueSignSheet(params)
      if (!result.ok) throw new Error(result.message)
      flash(result.message || '签认清单已生成')
    }
    await Promise.all([reloadSheets(), reloadLedger()])
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '生成签认清单失败'
  } finally {
    busy.value = false
  }
}

async function downloadCopy(sheet: SignSheet): Promise<void> {
  try {
    await downloadSheetCopy(sheet.id, String(sheet['纸单编号'] || sheet['清单编号']))
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '副本下载失败'
  }
}

async function openDetail(sheet: SignSheet): Promise<void> {
  errorMessage.value = ''
  detailResult.value = null
  try {
    const result = await getSignSheet(sheet.id)
    if (!result.ok || !result.sheet) throw new Error(result.message || '清单读取失败')
    detailSheet.value = result.sheet
    const weights: Record<string, string> = {}
    for (const line of result.sheet['明细']) {
      if (line['状态'] !== '已签认') weights[line['行代码']] = String(line['委托重量kg'] ?? '')
    }
    bfWeights.value = weights
    bfSigner.value = ''
    bfReceipt.value = ''
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '明细读取失败'
  }
}

function closeDetail(): void {
  detailSheet.value = null
  detailResult.value = null
}

function fillEntrustWeights(): void {
  if (!detailSheet.value) return
  for (const line of detailSheet.value['明细']) {
    if (line['状态'] !== '已签认') bfWeights.value[line['行代码']] = String(line['委托重量kg'] ?? '')
  }
}

async function submitBackfill(): Promise<void> {
  const sheet = detailSheet.value
  if (!sheet) return
  const lines = sheet['明细']
    .filter((line) => line['状态'] !== '已签认')
    .map((line) => ({
      line_code: line['行代码'],
      actual_weight_kg: Number(bfWeights.value[line['行代码']] || 0),
      signer: bfSigner.value || '码头签收人',
    }))
    .filter((line) => line.actual_weight_kg > 0)
  if (!lines.length) {
    detailResult.value = { ok: false, message: '请至少为一行填写大于 0 的实装重量' }
    return
  }
  busy.value = true
  try {
    const result = await backfillReceipt({
      paper_no: sheet['纸单编号'],
      receipt_no: bfReceipt.value || undefined,
      lines,
    })
    detailResult.value = { ok: result.ok, message: result.message }
    if (!result.ok) return
    flash(result.message)
    await Promise.all([reloadSheets(), reloadLedger(), runReconcile(true)])
    await openDetail(sheet)
  } catch (error) {
    detailResult.value = { ok: false, message: error instanceof Error ? error.message : '回填失败' }
  } finally {
    busy.value = false
  }
}

function openReassign(sheet: SignSheet): void {
  raResult.value = null
  reassignSheet.value = sheet
  const pending = sheet['明细'].find((line) => line['状态'] !== '已签认') ?? sheet['明细'][0]
  raForm.value = {
    lineCode: pending ? String(pending['行代码']) : '',
    amount: '200',
    target_buyer: '',
    target_truck_no: '',
    target_paper_no: '',
    reason: '',
  }
}

function closeReassign(): void {
  reassignSheet.value = null
  raResult.value = null
}

async function submitReassign(): Promise<void> {
  const sheet = reassignSheet.value
  if (!sheet) return
  if (!raForm.value.target_buyer.trim()) {
    raResult.value = { ok: false, message: '请填写接收的另一车收购商' }
    return
  }
  if (!Number(raForm.value.amount) || Number(raForm.value.amount) <= 0) {
    raResult.value = { ok: false, message: '改约重量必须大于 0' }
    return
  }
  busy.value = true
  try {
    const result = await reassignWeight({
      paper_no: sheet['纸单编号'],
      line_code: raForm.value.lineCode,
      amount_kg: Number(raForm.value.amount),
      target_buyer: raForm.value.target_buyer,
      target_truck_no: raForm.value.target_truck_no || undefined,
      target_paper_no: raForm.value.target_paper_no || undefined,
      reason: raForm.value.reason || undefined,
      operator: issueForm.value.operator || '合同办',
    })
    raResult.value = { ok: result.ok, message: result.message }
    if (!result.ok) return
    flash(result.message)
    closeReassign()
    await Promise.all([reloadSheets(), reloadLedger(), runReconcile(true)])
  } catch (error) {
    raResult.value = { ok: false, message: error instanceof Error ? error.message : '改约失败' }
  } finally {
    busy.value = false
  }
}

async function runReconcile(silent = false): Promise<void> {
  const key = reconKey.value.trim()
  if (!key) {
    recon.value = null
    return
  }
  try {
    const result = await reconcile({ batch: key })
    if (!result.ok && !result.batch_label) {
      // 可能传入的是纸单编号：服务端会自行解析；无批次时返回全量 batches。
      recon.value = result
    } else {
      recon.value = result
    }
  } catch (error) {
    if (!silent) errorMessage.value = error instanceof Error ? error.message : '对账查询失败'
  }
}

async function contractSign(): Promise<void> {
  errorMessage.value = ''
  if (!contractRef.value.trim()) {
    errorMessage.value = '请填写销售合同 id 或编号'
    return
  }
  const lineCodes = contractLines.value.split(/[,，\s]+/).filter(Boolean)
  try {
    const result = await contractSignOff(contractRef.value.trim(), {
      line_codes: lineCodes,
      operator: issueForm.value.operator || '合同办',
    })
    if (!result.ok) throw new Error(result.message)
    flash(result.message)
    await reloadLedger()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '合同签收失败'
  }
}

async function reloadAll(): Promise<void> {
  await Promise.all([reloadSheets(), reloadLedger(), loadHarvests()])
  if (reconKey.value) await runReconcile(true)
}

onMounted(async () => {
  const queryHarvest = route.query.harvest
  if (typeof queryHarvest === 'string' && queryHarvest) {
    issueForm.value.harvest_id = queryHarvest
  }
  await reloadAll()
  if (issueForm.value.harvest_id) {
    await loadHarvests()
    onHarvestPick()
  }
})
</script>

<style scoped>
.signoff-banner { margin: 8px 0; }
.signoff-notice {
  background: #e7f4ec; border: 1px solid #b7dcc4; color: #1d5c3a;
  border-radius: 8px; padding: 8px 12px; font-size: 13px; margin: 8px 0;
}
.signoff-form { align-items: flex-end; }
.signoff-form .filter-item { min-width: 150px; flex: 1 1 170px; }
.signoff-card {
  background: #fff; border: 1px solid var(--border); border-radius: 10px;
  padding: 14px 16px; margin-bottom: 14px;
}
.signoff-card h3 { margin: 0 0 12px; font-size: 16px; color: #344e40; }
.recon-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px; margin: 12px 0;
}
.recon-item {
  background: #f6f8f5; border: 1px solid var(--border); border-radius: 8px;
  padding: 10px 12px; display: flex; flex-direction: column; gap: 4px;
}
.recon-item span { font-size: 12px; color: var(--muted); }
.recon-item strong { font-size: 18px; font-family: 'IBM Plex Mono', monospace; }
.recon-item.wide { grid-column: 1 / -1; }
.good { color: #15803d; }
.warn, .warn-value { color: #b45309; }
.sign-status { padding: 2px 8px; border-radius: 999px; font-size: 12px; background: #eef2f0; }
.sign-status-已发出 { background: #fff3cd; color: #856404; }
.sign-status-部分签认 { background: #ffe8cc; color: #9a3412; }
.sign-status-已签认 { background: #d4edda; color: #155724; }
.issue-desc { min-width: 260px; color: #475569; font-size: 12px; }
.signoff-modal { width: min(960px, 100%); }
.modal-meta { font-size: 13px; color: var(--muted); margin: 4px 0 12px; }
.inline-input { width: 110px; border: 1px solid #9eafa4; border-radius: 6px; padding: 6px 8px; font: inherit; }
.bf-bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; margin-top: 14px; }
.bf-bar .filter-item { min-width: 160px; }
.signoff-result {
  margin-top: 12px; padding: 8px 12px; border-radius: 8px; font-size: 13px;
  background: #e7f4ec; border: 1px solid #b7dcc4; color: #1d5c3a;
}
.signoff-result.bad { background: #fdecec; border-color: #f3b6b6; color: #b42318; }
.modal-actions { justify-content: flex-end; margin-top: 14px; }
.ra-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0 12px; }
.filter-item.grow { flex: 1 1 260px; }
@media (max-width: 720px) {
  .ra-grid { grid-template-columns: 1fr; }
}
</style>
