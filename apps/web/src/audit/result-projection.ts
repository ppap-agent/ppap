import type {components} from '../generated/openapi'

type Task = components['schemas']['AuditTask']
export function reconcileTaskNotification(previous: Task | null | undefined, next: Task): Task {
  if (previous?.id !== next.id || typeof previous.notification_enabled !== 'boolean' || typeof next.notification_enabled !== 'boolean' || !Number.isSafeInteger(previous.notification_revision) || !Number.isSafeInteger(next.notification_revision)) return next
  if (previous.notification_revision! > next.notification_revision!) return {...next, notification_enabled: previous.notification_enabled, notification_revision: previous.notification_revision}
  if (previous.notification_revision === next.notification_revision && previous.notification_enabled !== next.notification_enabled) return {...next, notification_enabled: undefined, notification_revision: undefined}
  return next
}
type TaskFile = components['schemas']['AuditTaskFile']
type FileReportReference = components['schemas']['AuditReportReference']
type PackageReportReference = components['schemas']['AuditPackageReportReference']
/** A file's report keeps its five-key reference; the round's package report is the only one with a scope. */
export type AnyReportReference = FileReportReference | PackageReportReference
export const isPackageReference = (reference: AnyReportReference): reference is PackageReportReference => 'scope' in reference && reference.scope === 'package'
export type ReviewFile = Pick<TaskFile, 'file' | 'audit' | 'display_info'> & Partial<Pick<TaskFile, 'match'>>

/** Each clause's standing as the server defines it (machine, or settled by confirmed original facts) and the total it adds to. */
const outcomeCount = {PASS: 'pass_count', NG: 'ng_count', UNABLE: 'unknown_count', uncovered: 'not_covered_count', ERR: 'error_count'} as const

/** Display totals count each clause where it stands now, the same standing the Feishu Project tab shows; references excluded. */
export function taskResultCounts(task: Task) {
  const targets = task.files.filter(row => row.selection === 'selected' && row.match?.state !== 'reference')
  if (taskProgressError(task) || !targets.length || targets.some(row => !row.audit || resultConsistencyError(task, row))) return null
  return targets.reduce((total, row) => {
    const audit = row.audit!
    total.items += audit.progress.total
    for (const check of audit.checks) {
      const key = check.outcome && check.outcome in outcomeCount ? outcomeCount[check.outcome as keyof typeof outcomeCount] : null
      if (key) total[key] += 1
    }
    return total
  }, {items: 0, pass_count: 0, ng_count: 0, unknown_count: 0, not_covered_count: 0, error_count: 0})
}
export {pendingCount, pendingNote, programNotice, clauseObservation} from '../../../meego-plugin/src/shared/audit-display.ts'
/** People know a clause by its place in the rule and its name; the source id stays in a tooltip. */
export function clauseLabel(clauses: readonly {id: string; category: string}[], id: string): string {
  const index = clauses.findIndex(row => row.id === id)
  return index < 0 ? id : `第 ${index + 1} 条 · ${clauses[index].category}`
}

/** Wire property order is irrelevant; array order and all snapshot values are not. */
export function sameSnapshot(left: unknown, right: unknown): boolean {
  if (left === right) return true
  if (!left || !right || typeof left !== 'object' || typeof right !== 'object') return false
  if (Array.isArray(left) || Array.isArray(right)) return Array.isArray(left) && Array.isArray(right) && left.length === right.length && left.every((value, index) => sameSnapshot(value, right[index]))
  const a = Object.entries(left), b = Object.entries(right)
  return a.length === b.length && a.every(([key, value]) => Object.hasOwn(right, key) && sameSnapshot(value, (right as Record<string, unknown>)[key]))
}

export function sameFrozenFileInfo(before: TaskFile, after: TaskFile): boolean {
  return sameSnapshot(before.file, after.file) && sameSnapshot(before.match?.metadata, after.match?.metadata) && before.match?.document_type === after.match?.document_type
}

export function sameFrozenInputs(before: Task, after: Task): boolean {
  return before.id === after.id && before.round_id === after.round_id && before.files.length === after.files.length && before.files.every(file => after.files.some(next => sameFrozenFileInfo(file, next) && file.selection === next.selection && file.removal_reason === next.removal_reason && file.match?.state === next.match?.state && sameSnapshot(file.match?.rule, next.match?.rule)))
}

/** Reject a regressive snapshot rather than mixing old counters with new checks. */
export function progressRegressed(before: Task, after: Task): boolean {
  if (!before.round_id || before.round_id !== after.round_id) return false
  if (before.progress && (!after.progress || after.progress.completed < before.progress.completed)) return true
  return before.files.some(row => {
    if (row.selection !== 'selected' || !row.audit) return false
    const next = after.files.find(file => file.file.id === row.file.id)?.audit
    if (!next || next.progress.completed < row.audit.progress.completed || ['completed', 'review_failed'].includes(row.audit.execution) && next.execution !== row.audit.execution) return true
    return row.audit.checks.some(check => {
      const item = next.checks.find(item => item.rule_item.id === check.rule_item.id)
      return ['completed', 'failed'].includes(check.execution) && (!item || !['completed', 'failed'].includes(item.execution)) || reviewRegressed(check.review ?? check.finding?.review, item?.review ?? item?.finding?.review)
    }) || row.audit.unmapped_findings?.some(finding => reviewRegressed(finding.review, next.unmapped_findings?.find(item => item.item_key === finding.item_key)?.review)) || false
  })
}
function reviewRegressed(before: components['schemas']['Review'] | null | undefined, after: components['schemas']['Review'] | null | undefined) {
  return Boolean(before && (!after || after.version < before.version || after.version === before.version && !sameSnapshot(before, after)))
}

export function reportReference(task: Task, row: TaskFile): FileReportReference | null {
  if (!task.files.some(file => sameSnapshot(file, row))) return null
  const audit = row.audit
  return row.selection === 'selected' && !resultConsistencyError(task, row) && audit?.report.report_id && audit.result_attempt !== null && task.round_id === audit.round_id ? {task_id: task.id, round_id: audit.round_id, file_version_id: row.file.id, result_attempt: audit.result_attempt, report_id: audit.report.report_id} : null
}
export function reportReady(task: Task, row: TaskFile): boolean {
  const report = row.audit?.report
  return Boolean(reportReference(task, row) && report?.state === 'ready' && report.generated_at && report.artifact?.artifact_id && report.artifact.content_type === 'application/pdf' && report.artifact.byte_size > 0 && report.artifact.filename === auditReportFilename(row.file.original_filename))
}
export function auditReportFilename(source: string): string {
  const suffix = '-审核报告.pdf'
  return Array.from(source).slice(0, 255 - suffix.length).join('') + suffix
}
/** The round's package report, named only once it exists for this task's current round. */
export function packageReportReference(task: Task): PackageReportReference | null {
  const reference = task.package_report?.reference
  return reference && reference.scope === 'package' && reference.task_id === task.id && task.round_id && reference.round_id === task.round_id && reference.report_id === task.package_report!.report_id && Number.isSafeInteger(reference.result_attempt) ? {task_id: reference.task_id, round_id: reference.round_id, result_attempt: reference.result_attempt, report_id: reference.report_id, scope: 'package'} : null
}
export const packageReportFilename = (task: Pick<Task, 'number'>) => `${task.number}-整包审核报告.pdf`
/** Whether the report page lists the round's package report: an ended round from before task fingerprinting can never have
 * one (as MCP's `listed` hides it); a running round will make one when it ends, and a backfillable round makes one on open. */
export function packageReportListed(task: Task): boolean {
  const report = task.package_report
  return Boolean(report && (task.state !== 'completed' || report.state !== 'not_eligible' || report.backfill_allowed))
}
export function packageReportReady(task: Task): boolean {
  const report = task.package_report
  return Boolean(packageReportReference(task) && report?.state === 'ready' && report.generated_at && report.artifact?.artifact_id && report.artifact.content_type === 'application/pdf' && report.artifact.byte_size > 0 && report.artifact.filename === packageReportFilename(task))
}
/** The attempt a missing package report is asked for: the one it names, else the one every file result of the round carries. */
export function packageReportAttempt(task: Task): number | null {
  const named = task.package_report?.reference?.result_attempt ?? task.package_report?.result_attempt
  if (named !== undefined && named !== null) return named
  const attempts = new Set(task.files.flatMap(row => row.audit && row.audit.round_id === task.round_id && row.audit.result_attempt !== null ? [row.audit.result_attempt] : []))
  return attempts.size === 1 ? [...attempts][0] : null
}
export type TaskReportItem = {key: string; reference: AnyReportReference; report: components['schemas']['AuditFileReport']; ready: boolean}
/** Every report of the task's frozen round that can be read, packed or shared: the package report first, then each file's. */
export function taskReportItems(task: Task): TaskReportItem[] {
  const whole = packageReportReference(task)
  return [...(whole && task.package_report ? [{key: 'package', reference: whole, report: task.package_report, ready: packageReportReady(task)}] : []), ...task.files.flatMap(row => {
    const reference = reportReference(task, row)
    return reference && row.audit ? [{key: row.file.id, reference, report: row.audit.report, ready: reportReady(task, row)}] : []
  })]
}
/** A report as listed by name: a file's carries its source name; the package report's name is its own. */
export const reportTitle = (reference: AnyReportReference, name: string) => isPackageReference(reference) ? name : `${name}-审核报告`
export function multipleDistinctReports(reports: AnyReportReference[]): boolean {
  return reports.length >= 2 && reports.every((reference, index) => reports.findIndex(row => sameSnapshot(row, reference)) === index)
}
export function packageOutcomeError(job: components['schemas']['AuditReportPackage']): string {
  const outcomes = job.outcomes
  if (outcomes === undefined) return ''
  if (!Array.isArray(outcomes) || outcomes.length !== job.reports.length || job.receipt.state !== 'accepted' || outcomes.some(row => !row || !['pending', 'prepared', 'failed'].includes(row.state) || row.reason !== null && typeof row.reason !== 'string' || row.state === 'failed' && !row.reason?.trim())) return '部分报告的状态读取不完整，请刷新。'
  if (outcomes.some(row => job.reports.filter(reference => sameSnapshot(reference, row.reference)).length !== 1) || job.reports.some(reference => outcomes.filter(row => sameSnapshot(reference, row.reference)).length !== 1)) return '打包内容与报告列表不一致，请刷新。'
  return job.state === 'ready' && outcomes.some(row => row.state !== 'prepared') ? '压缩包显示已就绪，但还有报告没有生成完，请刷新。' : ''
}

/** A task package may use an earlier selection, never another frozen result. */
export function taskPackageScopeError(task: Task): string {
  const job = task.report_package
  const items = taskReportItems(task)
  return job && (!multipleDistinctReports(job.reports) || job.reports.some(reference => !items.some(item => sameSnapshot(item.reference, reference)))) ? '压缩包与本次审核结果不一致，请刷新。' : ''
}

/** Build a send payload only for the selected frozen, ready artifacts. */
export function shareContentFor(task: Task, reports: AnyReportReference[], mode: 'link' | 'file'): components['schemas']['AuditShareContent'] | null {
  const ready = taskReportItems(task).filter(item => item.ready)
  if (!reports.length || new Set(reports.map(reference => isPackageReference(reference) ? 'package' : reference.file_version_id)).size !== reports.length || reports.some(reference => !ready.some(item => sameSnapshot(item.reference, reference)))) return null
  if (mode === 'link') return {kind: 'link', artifact: null, package_id: null}
  if (reports.length === 1) {
    const artifact = ready.find(item => sameSnapshot(item.reference, reports[0]))?.report.artifact
    return artifact ? {kind: 'pdf', artifact: structuredClone(artifact), package_id: null} : null
  }
  const job = task.report_package
  if (job?.state === 'ready' && !packageOutcomeError(job) && job.receipt.state === 'accepted' && job.package_id && job.artifact?.artifact_id && job.artifact.content_type === 'application/zip' && job.artifact.byte_size > 0 && sameSnapshot(job.reports, reports)) return {kind: 'zip', artifact: structuredClone(job.artifact), package_id: job.package_id}
  return null
}

/** Fail closed on contradictory projections; this does not replace server validation. */
export function resultConsistencyError(task: Task, row: TaskFile): string {
  return frozenResultError(task.round_id, row, task.files.filter(file => file.selection === 'selected').map(file => file.file.id))
}

/** Task totals do not decide the validity of another file's evidence or report. */
export function taskProgressError(task: Task): string {
  if (!task.round_id) return ''
  const selected = task.files.filter(row => row.selection === 'selected' && row.match?.state !== 'reference')
  // A file can finish execution before the round publishes its findings. Only a
  // published result counts once the task itself says it has completed.
  const ended = selected.filter(row => task.state === 'reviewing' && row.run_state === 'done'
    || row.audit?.execution === 'review_failed'
    || row.audit?.execution === 'completed' && row.audit.checks.every(item => ['completed', 'failed'].includes(item.execution))).length
  if (task.state === 'completed' && ended !== selected.length) return '任务显示已结束，但还有文件没审完，请刷新。'
  if (task.state === 'completed' && selected.some(row => {
    const report = row.audit?.report, request = report?.generation_request
    return report && ['pending', 'generating'].includes(report.state) && !(request?.request_id && ['pending', 'accepted'].includes(request.state))
  })) return '任务显示已结束，但还有报告在生成，请刷新。'
  if (task.progress && (task.progress.total !== selected.length || task.progress.completed !== ended)) return '任务进度与文件状态不一致，请刷新。'
  return ''
}

/** Validate a single authorized historical result without inventing a whole task. */
export function frozenResultError(roundId: string | null, row: ReviewFile, frozenFileVersionIds: string[], frozenRule = row.match?.rule): string {
  const audit = row.audit
  if (!audit) return ''
  if (audit.file_version_id !== row.file.id || audit.round_id !== roundId || !sameSnapshot(audit.rule, frozenRule)) return '审核结果与本次文件或规则不一致，请刷新。'
  const rules = audit.rule.body.kind === 'engine' ? audit.rule.body.rules : []
  if (!rules.length && audit.rule.body.kind === 'engine' || new Set(audit.checks.map(item => item.rule_item.id)).size !== audit.checks.length || audit.checks.length !== rules.length || audit.checks.some(item => !rules.some(rule => sameSnapshot(rule, item.rule_item)) || item.finding && item.finding.item_key !== item.rule_item.id) || audit.progress.total !== rules.length) return '审核项与本次规则不一致，请刷新。'
  if (audit.execution === 'completed' && audit.checks.some(item => ['queued', 'running'].includes(item.execution))) return '文件显示已审完，但还有审核项没结束，请刷新。'
  const frozen = new Set(frozenFileVersionIds)
  if (audit.checks.some(item => item.evidence.some(source => !frozen.has(source.file_version_id)))) return '部分证据不在本次审核的文件中。'
  const valid = audit.checks.filter(item => item.execution === 'completed' && item.coverage === 'executed' && item.finding)
  const counts = {pass_count: 0, ng_count: 0, unknown_count: 0, not_covered_count: 0, error_count: 0}
  let notApplicable = 0
  for (const item of audit.checks) {
    if (['queued', 'running'].includes(item.execution)) continue
    if (item.execution === 'failed' || item.finding?.status === 'ERR') counts.error_count += 1
    else if (item.coverage !== 'executed') counts.not_covered_count += 1
    else if (!item.finding || item.finding.status === 'UNABLE') counts.unknown_count += 1
    else if (item.finding.status === 'PASS') counts.pass_count += 1
    else if (item.finding.status === 'NG') counts.ng_count += 1
    else if (item.finding.status === 'NA') notApplicable += 1
  }
  const {na_count, ...observedCounts} = audit.counts
  if (!sameSnapshot(counts, observedCounts) || na_count !== undefined && na_count !== notApplicable) return '审核项数量与明细不一致，请刷新。'
  // Every clause ended without a technical error and one has a result; a clause without a verdict (无法判断 / 未覆盖) stays 待审核 in the report.
  const ended = audit.checks.every(item => item.execution === 'completed' && (item.coverage === 'executed' ? item.finding && ['PASS', 'NG', 'NA', 'UNABLE'].includes(item.finding.status) : !item.finding))
  const reportable = rules.length > 0 && audit.execution === 'completed' && valid.length > 0 && ended
  if (audit.progress.completed !== audit.checks.filter(item => ['completed', 'failed'].includes(item.execution)).length) return '审核进度与审核项状态不一致，请刷新。'
  // The file label aggregates the reviewed clauses (PRD IL-12.08): PASS needs a reviewed PASS and no NG; 待审核 clauses are named beside it.
  if (audit.conclusion === 'PASS' && (!reportable || !valid.some(item => item.finding?.status === 'PASS') || valid.some(item => item.finding?.status === 'NG'))) return '结论为“符合”，但审核项结果不完整，请刷新。'
  if (audit.conclusion === 'NG' && !valid.some(item => item.finding?.status === 'NG')) return '结论为“不符合”，但找不到不符合的审核项，请刷新。'
  if (audit.report.state !== 'not_eligible' && (!reportable || !['PASS', 'NG', 'UNKNOWN'].includes(audit.conclusion || ''))) return '还有审核项没有结果，暂不生成正式报告。'
  return ''
}
