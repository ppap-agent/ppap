import type {components} from '../generated/openapi'
import {effectiveOutcome} from './status-labels.ts'

type Check = components['schemas']['AuditClauseEvaluation']
type TaskFile = components['schemas']['AuditTaskFile']
export type PreviousFile = components['schemas']['AuditRoundReadFile']

export type ReconciliationFilter = 'resolved' | 'persisted' | 'added' | 'ruleChanged'
export const reconciliationKeys: readonly ReconciliationFilter[] = ['resolved', 'persisted', 'added', 'ruleChanged']
export const reconciliationLabel: Record<ReconciliationFilter, string> = {resolved: '已解决', persisted: '仍为不符合', added: '新增问题', ruleChanged: '条文已变更'}
export const isReconciliationFilter = (value: string): value is ReconciliationFilter => (reconciliationKeys as readonly string[]).includes(value)

export type RoundDiff = {
  /** Same clause and rule text: not conforming before, conforming now. */
  resolved: Check[]
  /** Same clause and rule text: not conforming before and now. */
  persisted: Check[]
  /** Same clause and rule text: conforming or not applicable before, not conforming now. */
  added: Check[]
  /** The rule text was revised, or the clause is new in this round. */
  ruleChanged: Check[]
  /** No current clause has this prior id. These rows cannot be filtered as current checks. */
  previousOnly: Check[]
  /** Same clause and rule text, but a side without a definite result. */
  uncomparable: number
}

/** A definite result, whether the machine's or the one confirmed original facts settled; anything else is not a result. */
function settled(check: Check): 'PASS' | 'NG' | 'NA' | null {
  if (check.outcome ? ['running', 'uncovered', 'ERR', 'UNABLE'].includes(check.outcome) : !(check.execution === 'completed' && check.coverage === 'executed')) return null
  const outcome = effectiveOutcome(check)
  return outcome === 'PASS' || outcome === 'NG' || outcome === 'NA' ? outcome : null
}

/** Only definite results on the same clause and the same rule text count as a change; anything unknown stays uncomparable. */
export function diffRounds(current: Check[], previous: Check[]): RoundDiff {
  const earlier = new Map(previous.map(check => [check.rule_item.id, check]))
  const diff: RoundDiff = {resolved: [], persisted: [], added: [], ruleChanged: [], previousOnly: [], uncomparable: 0}
  for (const check of current) {
    const before = earlier.get(check.rule_item.id)
    earlier.delete(check.rule_item.id)
    if (!before || before.rule_item.rule_to_check !== check.rule_item.rule_to_check) {diff.ruleChanged.push(check); continue}
    const [was, now] = [settled(before), settled(check)]
    if (was === 'NG' && now === 'PASS') diff.resolved.push(check)
    else if (was === 'NG' && now === 'NG') diff.persisted.push(check)
    else if ((was === 'PASS' || was === 'NA') && now === 'NG') diff.added.push(check)
    else if (!(was === 'PASS' && now === 'PASS') && !(was === 'NA' && now === 'NA')) diff.uncomparable++
  }
  diff.previousOnly = [...earlier.values()]
  return diff
}

export type TargetPairing = {file: TaskFile; previous: PreviousFile | null; diff: RoundDiff | null; unmapped: boolean}
export type Reconciliation = {
  pairs: TargetPairing[]
  resolved: number; persisted: number; added: number; ruleChanged: number; previousOnly: number
  /** The first file holding each non-empty category, where an overview count leads. */
  first: Partial<Record<ReconciliationFilter | 'previousOnly', string>>
  /** Target files with no recorded link to a file of the previous round. */
  newFiles: TaskFile[]
}

/** The previous round's target file this one replaces: the same file version, or the one it names as replaced. Never a name, type or position. */
function previousTarget(row: Pick<TaskFile, 'file' | 'replacement_of_file_version_id'>, previousFiles: PreviousFile[]): PreviousFile | undefined {
  return previousFiles.find(prev => prev.role === 'target' && (prev.file.id === row.file.id || Boolean(row.replacement_of_file_version_id) && prev.file.id === row.replacement_of_file_version_id))
}

/** Pairs each target file of a re-audit with its recorded predecessor and counts the round's clause changes.
 * `invalid` names a file whose current result cannot be trusted; it is paired but not compared. */
export function pairReauditTargets(targets: TaskFile[], previousFiles: PreviousFile[], invalid: (row: TaskFile) => boolean = () => false): Reconciliation {
  const result: Reconciliation = {pairs: [], resolved: 0, persisted: 0, added: 0, ruleChanged: 0, previousOnly: 0, first: {}, newFiles: []}
  for (const row of targets) {
    if (row.match?.state === 'reference') continue
    const previous = previousTarget(row, previousFiles) ?? null
    const unmapped = previousFiles.length > 0 && !previous
    const diff = previous?.audit && row.audit?.execution === 'completed' && previous.audit.execution === 'completed' && !invalid(row) ? diffRounds(row.audit.checks, previous.audit.checks) : null
    result.pairs.push({file: row, previous, diff, unmapped})
    if (unmapped) result.newFiles.push(row)
    if (!diff) continue
    for (const key of [...reconciliationKeys, 'previousOnly'] as const) {
      result[key] += diff[key].length
      if (diff[key].length && !result.first[key]) result.first[key] = row.file.id
    }
  }
  return result
}
