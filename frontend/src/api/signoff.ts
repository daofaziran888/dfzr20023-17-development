/** 收购签认清单（码头签收凭据）接口封装。 */
import { request } from './client'

export type SignLine = {
  行号: number
  行代码: string
  批次键?: string
  出塘批次?: string
  收获批次id?: number | null
  收购商: string
  合同编号?: string | null
  约定规格?: string
  质量等级?: string
  委托重量kg: number
  原始委托重量kg?: number
  改约转出kg?: number
  改约转入kg?: number
  状态: string
  实装重量kg?: number | null
  签认重量kg?: number | null
  签收人?: string | null
  签认时间?: string | null
  回单编号?: string | null
  回填次数?: number
  改约来源行?: string | null
  车牌号?: string | null
  品质结果?: string | null
  事件?: Array<{ 时间: string; 类型: string; 说明: string; 操作人?: string }>
  [key: string]: unknown
}

export type SignSheet = {
  id: number
  清单编号: string
  纸单编号: string
  幂等键?: string | null
  批次键: string
  出塘批次: string
  收获批次id?: number | null
  批次总重量kg?: number | null
  收购商: string
  合同编号?: string | null
  约定规格?: string
  质量等级?: string
  操作员?: string
  车牌号?: string | null
  状态: string
  导出时间: string
  更新时间?: string
  委托重量kg?: number
  已签认重量kg?: number
  明细: SignLine[]
  事件?: Array<{ 时间: string; 类型: string; 说明: string; 操作人?: string }>
  [key: string]: unknown
}

export type SignOffEnvelope = {
  ok: boolean
  message: string
  code?: string
  sheet?: SignSheet
  sheets?: SignSheet[]
  items?: any[]
  total?: number
  signoffs?: any[]
  duplicated?: boolean
  duplicate_lines?: string[]
  newly_written_off_kg?: number
  target_sheet?: SignSheet
  target_line?: SignLine
  source_line?: SignLine
  account?: Record<string, unknown>
  remaining_issues?: any[]
  问题负责人?: string | null
  [key: string]: unknown
}

async function readJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await request(path, init)
  return (await response.json()) as T
}

function postJson<T>(path: string, body: Record<string, unknown>): Promise<T> {
  return readJson<T>(path, { method: 'POST', body: JSON.stringify(body) })
}

/** 生成签认清单（JSON 回执）。 */
export function issueSignSheet(payload: Record<string, unknown>): Promise<SignOffEnvelope> {
  return postJson('/api/signoff/sheets', payload)
}

/** 下载签认清单 CSV（GET 导出，带纸单号时重复导出取回同一凭据）。 */
export async function downloadSignSheetCsv(
  params: Record<string, string>,
  filename: string,
): Promise<void> {
  const query = new URLSearchParams(params).toString()
  const response = await request(`/api/signoff/export?${query}`)
  if (!response.ok) {
    let detail = '签认清单导出失败'
    try {
      const data = await response.json()
      if (data?.message) detail = data.message
    } catch {
      /* 非 JSON 错误响应 */
    }
    throw new Error(detail)
  }
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

/** 下载已签发纸单的副本（纯读取）。 */
export async function downloadSheetCopy(sheetRef: string | number, code: string): Promise<void> {
  const response = await request(`/api/signoff/sheets/${encodeURIComponent(String(sheetRef))}/export`)
  if (!response.ok) throw new Error('清单副本下载失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `收购签认清单-${code}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export function listSignSheets(params: Record<string, string> = {}): Promise<SignOffEnvelope> {
  const query = new URLSearchParams(params).toString()
  return readJson(`/api/signoff/sheets${query ? `?${query}` : ''}`)
}

export function getSignSheet(ref: string | number): Promise<{ ok: boolean; sheet: SignSheet; message?: string }> {
  return readJson(`/api/signoff/sheets/${encodeURIComponent(String(ref))}`)
}

export function backfillReceipt(payload: Record<string, unknown>): Promise<SignOffEnvelope> {
  return postJson('/api/signoff/backfill', payload)
}

export function reassignWeight(payload: Record<string, unknown>): Promise<SignOffEnvelope> {
  return postJson('/api/signoff/reassign', payload)
}

export function listLedger(params: Record<string, string> = {}): Promise<{ ok: boolean; items: any[]; total: number }> {
  const query = new URLSearchParams(params).toString()
  return readJson(`/api/signoff/ledger${query ? `?${query}` : ''}`)
}

export function reconcile(params: Record<string, string>): Promise<SignOffEnvelope> {
  const query = new URLSearchParams(params).toString()
  return readJson(`/api/signoff/reconcile?${query}`)
}

export function listBatchAccounts(): Promise<{ ok: boolean; batches: any[] }> {
  return readJson('/api/signoff/batches')
}

export function contractSignOff(contractRef: string | number, payload: Record<string, unknown>): Promise<SignOffEnvelope> {
  return postJson(`/api/sale_contract/${encodeURIComponent(String(contractRef))}/sign-off`, payload)
}
