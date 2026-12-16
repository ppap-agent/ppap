// One vocabulary for machine results across the workbench, task workspace, clause review and the document add-on.
import type {components} from '../generated/openapi'

import {conclusionLabel as conclusionWords, executionLabel, resultLabel, uncoveredLabel, type ResultStatus} from '../../../meego-plugin/src/shared/audit-display.ts'
export {executionLabel, noRoundLabel, noConclusionLabel, resultLabel, uncoveredLabel, type ResultStatus} from '../../../meego-plugin/src/shared/audit-display.ts'
// A package report's conclusion may also be 审核未完成: the round failed, so no file set was fully audited.
export const conclusionLabel: Record<string, string> = {...conclusionWords, INCOMPLETE: '审核未完成'}
export type ResultTone = 'destructive' | 'warning' | 'success' | 'outline'

export function resultTone(status: ResultStatus | 'uncovered' | 'UNKNOWN' | 'INCOMPLETE' | null | undefined): ResultTone {
  if (status === 'NG' || status === 'INCOMPLETE') return 'destructive'
  if (status === 'PASS') return 'success'
  if (status === 'UNABLE' || status === 'ERR' || status === 'uncovered' || status === 'UNKNOWN') return 'warning'
  return 'outline'
}
type Evaluation = components['schemas']['AuditClauseEvaluation']
/** One count per machine finding. An interrupted read cannot erase an already proven violation. */
export function machineOutcome(check: Pick<Evaluation, 'execution' | 'coverage' | 'finding'>): NonNullable<Evaluation['outcome']> {
  if (check.execution === 'queued' || check.execution === 'running') return 'running'
  if (check.coverage === 'executed' && check.finding?.status === 'NG') return 'NG'
  if (check.execution === 'failed' || check.finding?.status === 'ERR') return 'ERR'
  return check.coverage === 'executed' ? check.finding?.status ?? 'UNABLE' : 'uncovered'
}
/** A clause's standing as the server reads it: the machine result, or the conclusion settled by confirmed original facts. */
export function effectiveOutcome(check: Pick<Evaluation, 'outcome' | 'confirmation' | 'execution' | 'coverage' | 'finding'>): NonNullable<Evaluation['outcome']> {
  const machine = machineOutcome(check)
  return check.execution === 'completed' && check.coverage === 'executed' ? check.outcome ?? check.confirmation?.status ?? machine : machine
}
/** One clause's state in words; a clause without a result is 待审核, never a guess. */
export function checkStatusLabel(check: Pick<Evaluation, 'execution' | 'coverage' | 'finding'> & Partial<Pick<Evaluation, 'outcome' | 'confirmation'>>): string {
  if (check.execution === 'queued') return executionLabel.queued
  if (check.execution === 'running') return executionLabel.running
  const outcome = effectiveOutcome(check)
  if (outcome === 'uncovered') return uncoveredLabel
  return outcome in resultLabel ? resultLabel[outcome as ResultStatus] : resultLabel.UNABLE
}
export const reportLabel = {not_eligible: '无正式报告', pending: '报告待生成', generating: '报告生成中', ready: '报告已就绪', failed: '报告生成失败'}
export const reportShortLabel = {not_eligible: '无正式报告', pending: '待生成', generating: '生成中', ready: '就绪', failed: '生成失败'}
/** A file still running is not ineligible for a report; its report simply waits for the audit to finish. */
export function fileReportLabel(audit: Pick<NonNullable<components['schemas']['AuditTask']['files'][number]['audit']>, 'execution' | 'report'>, short = false): string {
  const labels = short ? reportShortLabel : reportLabel
  if (audit.report.state === 'not_eligible' && !['completed', 'review_failed'].includes(audit.execution)) return labels.pending
  return labels[audit.report.state]
}

