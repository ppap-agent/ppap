import type {components} from '../generated/openapi'
import {sameSnapshot} from './result-projection.ts'

export type UsageQuery = components['schemas']['AuditUsageQuery']
export type UsagePage = components['schemas']['AuditUsagePage']
export type UsageEntry = components['schemas']['AuditUsageEntry']
export type UsageMetric = components['schemas']['AuditUsageMetric']
/** Read projection only. No reporting, charging, quota reset or local ledger. */
export type AuditUsageAdapter = {
  readUsage: (query: UsageQuery) => Promise<UsagePage>
  /** Every entry matching range, search and settlement as a UTF-8 CSV, not only the visible page. */
  exportUsage?: (query: UsageQuery) => Promise<Blob>
  /** Feishu partner AI points balance; null when Feishu could not be read. */
  readBalance?: () => Promise<number | null>
}
export const settlementStates = ['charged', 'pending', 'processing', 'unknown', 'trial'] as const
/** How a charge stands, in the words the usage page, the result page and receipts all use. */
export const settlementLabels = {charged: '已扣费', pending: '待扣费', processing: '扣费处理中', unknown: '待确认', trial: '免费额度已扣'} as const
/** The badge each settlement shows with, wherever a charge is listed. */
export const settlementTones = {charged: 'success', pending: 'warning', processing: 'info', unknown: 'warning', trial: 'outline'} as const
/** 2026-11-09 14:32 in the ledger's own time zone. */
export function usageTime(value: string, timezone: string) {
  const parts = new Intl.DateTimeFormat('en', {timeZone: timezone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'}).formatToParts(new Date(value))
  const part = (type: string) => parts.find(row => row.type === type)?.value ?? ''
  return `${part('year')}-${part('month')}-${part('day')} ${part('hour')}:${part('minute')}`
}
export const usageNotices = {
  ai_disabled: '飞书AI包开关已关闭，请联系管理员在飞书管理后台启用或联系我们获取免费额度',
  no_package: '提示：试用额度不足，且未采购飞书AI包，请联系管理员在飞书管理后台进行充值或联系我们获取免费额度',
  paid_insufficient: '提示：飞书AI包额度不足，本次消耗将于充值后自动扣费，请联系管理员或联系我们获取免费额度',
}
const count = (value: number) => Number.isSafeInteger(value) && value >= 0
const metricValid = (metric: UsageMetric) => metric.value === null ? Boolean(metric.reason) : count(metric.value)
const validTime = (value: string) => /(?:Z|[+-]\d{2}:\d{2})$/.test(value) && Number.isFinite(Date.parse(value))
function localDate(value: string, timezone: string) {
  if (!validTime(value)) return ''
  const parts = new Intl.DateTimeFormat('en', {timeZone: timezone, year: 'numeric', month: '2-digit', day: '2-digit'}).formatToParts(new Date(value))
  return ['year', 'month', 'day'].map(type => parts.find(part => part.type === type)?.value).join('-')
}
export function validUsagePage(page: UsagePage, query: UsageQuery, organization?: string) {
  if (!page.organization_id || !page.organization_name || organization && page.organization_id !== organization || !sameSnapshot(page.query, query) || !count(page.total) || page.entries.length !== Math.min(10, Math.max(0, page.total - (query.page - 1) * 10))) return false
  const summary = page.summary
  try {
    const parts = new Intl.DateTimeFormat('en', {timeZone: summary.timezone, year: 'numeric', month: '2-digit'}).formatToParts(new Date(summary.as_of))
    if (summary.month !== `${parts.find(row => row.type === 'year')?.value}-${parts.find(row => row.type === 'month')?.value}`) return false
  } catch {return false}
  if (![summary.consumption_count, summary.previous_consumption_count, summary.charged_points, summary.pending_points, summary.free_remaining, summary.free_total].every(metricValid) || summary.free_remaining.value !== null && summary.free_total.value !== null && summary.free_remaining.value > summary.free_total.value) return false
  if (page.unattributed && (!count(page.unattributed.slice_count) || !count(page.unattributed.points) || page.unattributed.slice_count > 0 && !page.unattributed.reason)) return false
  if (!/^\d{4}-\d{2}-\d{2}$/.test(page.through_date) || page.from_date !== null && (!/^\d{4}-\d{2}-\d{2}$/.test(page.from_date) || page.from_date > page.through_date) || page.notices.some(notice => !(notice in usageNotices))) return false
  if (new Set(page.entries.map(row => row.usage_id)).size !== page.entries.length || new Set(page.entries.map(row => JSON.stringify([row.reference.round_id, row.reference.file_version_id]))).size !== page.entries.length) return false
  return page.entries.every(row => {
    const reference = row.reference, allocation = row.allocation
    const date = localDate(row.occurred_at, summary.timezone)
    if (!date || date > page.through_date || page.from_date && date < page.from_date || query.settlement && row.settlement.state !== query.settlement || !['charged', 'pending', 'processing', 'unknown', 'trial'].includes(row.settlement.state)) return false
    if (row.settlement.state === 'trial' && (allocation.free_points !== row.points || allocation.paid_points !== 0)) return false
    if (row.settlement.state === 'charged') {
      if (!row.debited_at || !validTime(row.debited_at) || Date.parse(row.debited_at) < Date.parse(row.occurred_at) || Date.parse(row.debited_at) > Date.parse(summary.as_of) || !row.orders.length || !allocation.paid_points) return false
      if (row.orders.some(order => !validTime(order.confirmed_at) || Date.parse(order.confirmed_at) < Date.parse(row.occurred_at) || Date.parse(order.confirmed_at) > Date.parse(row.debited_at!)) || !row.orders.some(order => Date.parse(order.confirmed_at) === Date.parse(row.debited_at!))) return false
    } else if (row.debited_at !== null) return false
    return row.usage_id && row.filename && row.initiator && validTime(row.occurred_at) && (row.audit_sequence === null || count(row.audit_sequence) && row.audit_sequence > 0) && count(row.points) && row.points > 0 && reference.task_id && reference.round_id && reference.file_version_id && (reference.result_attempt === null || count(reference.result_attempt) && reference.result_attempt > 0) && (allocation.free_points === null || count(allocation.free_points)) && (allocation.paid_points === null || count(allocation.paid_points)) && (allocation.free_points === null || allocation.paid_points === null ? Boolean(allocation.reason) : allocation.free_points + allocation.paid_points === row.points) && new Set(row.orders.map(order => order.order_id)).size === row.orders.length && row.orders.every(order => order.order_id && validTime(order.confirmed_at)) && (row.orders.length || row.order_reason) && (row.settlement.state !== 'unknown' || row.settlement.reason)
  })
}
export function readUsageQuery(search: string): UsageQuery {
  const params = new URLSearchParams(search), range = params.get('usageRange'), page = Number(params.get('usagePage')), state = params.get('usageState')
  return {range: range === '7d' || range === '90d' || range === 'all' ? range : '30d', search: params.get('usageSearch') || '', settlement: settlementStates.find(value => value === state) || '', page: Number.isSafeInteger(page) && page > 0 ? page : 1, page_size: 10}
}
export function writeUsageQuery(query: UsageQuery) {
  const url = new URL(location.href)
  url.searchParams.set('usageRange', query.range); url.searchParams.set('usageSearch', query.search); url.searchParams.set('usagePage', String(query.page))
  if (query.settlement) url.searchParams.set('usageState', query.settlement); else url.searchParams.delete('usageState')
  history.replaceState(history.state, '', url)
}
