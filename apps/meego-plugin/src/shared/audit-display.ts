// Host-independent product vocabulary. Kept inside the remotely built LPM source;
// the web workbench and document add-on import this same module.
export type ResultStatus = 'PASS' | 'NG' | 'UNABLE' | 'ERR' | 'NA'
export const resultLabel: Record<ResultStatus, string> = {PASS: '符合', NG: '不符合', UNABLE: '待审核', ERR: '技术错误', NA: '不适用'}
export const uncoveredLabel = '未覆盖'
export const conclusionLabel = {PASS: '符合', NG: '不符合', UNKNOWN: '待审核', ERROR: '审核异常'} as const
export const executionLabel = {queued: '排队中', running: '审核中', completed: '审核完成', review_failed: '审核异常'} as const
export const noRoundLabel = '未审核'
export const noConclusionLabel = '结果未知'
export const judgmentLabels = {
  pending: '尚未判断', confirm: '确认机器结果', disagree: '不同意机器结果', unknown: '仍待审核',
  'manual-satisfied': '人工确认满足要求', 'manual-unsatisfied': '人工确认不满足要求',
} as const

type Clause = {outcome?: string | null; execution: string; coverage: string; finding?: {status: string} | null}
type FileAudit = {checks: readonly Clause[]; counts: {unknown_count: number; not_covered_count: number}}
type Reasons = {execution: string; verification_scope?: string | null; scope_notice?: string | null; finding?: {suggestions?: string | null; classification?: string | null} | null}

/** A file's pending clauses are not the work item's count of clauses needing action. */
export function pendingCount(audit: FileAudit, machine = false): number {
  if (machine) return audit.counts.unknown_count + audit.counts.not_covered_count
  return audit.checks.filter(check => check.outcome ? check.outcome === 'UNABLE' || check.outcome === 'uncovered' : check.execution === 'completed' && (check.coverage === 'executed' ? check.finding?.status === 'UNABLE' : !check.finding)).length
}
export function pendingNote(audit: FileAudit & {conclusion?: string | null; confirmed_conclusion?: string | null}, machine = false): string {
  const count = pendingCount(audit, machine)
  const conclusion = machine ? audit.conclusion : audit.confirmed_conclusion ?? audit.conclusion
  return count && (conclusion === 'PASS' || conclusion === 'NG') ? `另 ${count} 项待审核` : ''
}
export function programNotice(check: Pick<Reasons, 'verification_scope' | 'scope_notice'>): string | null {
  return check.verification_scope === 'checker_execution' && check.scope_notice ? check.scope_notice : null
}
export function clauseObservation(check: Reasons): string {
  if (check.execution === 'queued' || check.execution === 'running') return '本项审核中…'
  const notice = programNotice(check) ? null : check.scope_notice === 'manual-only' || check.scope_notice === 'unsupported' ? '本条要求未完成自动检查，请核对原件并记录人工复核。' : check.scope_notice
  return [...new Set([check.finding?.suggestions || check.finding?.classification, notice].filter(Boolean))].join('；') || '未取得判定理由。'
}
