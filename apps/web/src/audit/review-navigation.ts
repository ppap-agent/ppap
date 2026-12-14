import type {components} from '../generated/openapi'
import {clauseObservation} from './result-projection.ts'
import {effectiveOutcome} from './status-labels.ts'
type Check = components['schemas']['AuditClauseEvaluation']
export const reviewable = (check: Check) => check.finding?.status !== 'NA'
export function reviewed(check: Check) {
  const review = check.review ?? check.finding?.review
  return Boolean(reviewable(check) && review?.rationale.trim() && ['confirm', 'disagree', 'unknown', 'manual-satisfied', 'manual-unsatisfied'].includes(review.judgment)
    && (!review.judgment.startsWith('manual-') || review.citations?.length && review.citations.every(cite => cite.file_version_id && cite.location.trim() && cite.excerpt.trim())))
}
/** The server's own attention flag when it sends one; otherwise anything not settled as PASS or NA, by effective standing. */
export const needsAttention = (check: Check) => typeof check.attention === 'boolean' ? check.attention : !(check.execution === 'completed' && check.coverage === 'executed' && ['PASS', 'NA'].includes(effectiveOutcome(check)))
const statusFilters: Record<string, string> = {ng: 'NG', unable: 'UNABLE', pass: 'PASS', na: 'NA'}
export function filterChecks(checks: Check[], query: string, filter: string) {
  return checks.filter(row => (row.rule_item.id + ' ' + row.rule_item.category + ' ' + row.rule_item.rule_to_check + ' ' + clauseObservation(row) + ' ' + (row.confirmation?.suggestions || '')).toLowerCase().includes(query.toLowerCase()) && (
    filter === 'all' || filter === 'suggested' && Boolean(row.finding?.review_hint) || filter === 'unreviewed' && reviewable(row) && !reviewed(row)
    || filter === 'attention' && needsAttention(row)
    || filter === 'error' && (row.execution === 'failed' || effectiveOutcome(row) === 'ERR' || row.finding?.status === 'ERR' && !row.confirmation)
    || filter === 'uncovered' && row.execution === 'completed' && row.coverage !== 'executed' && row.finding?.status !== 'ERR'
    || row.execution === 'completed' && row.coverage === 'executed' && effectiveOutcome(row) === statusFilters[filter]
  ))
}
export function nextUnreviewed(checks: Check[], current: string) {
  const index = checks.findIndex(row => row.rule_item.id === current)
  return [...checks.slice(index + 1), ...checks.slice(0, Math.max(0, index))].find(row => reviewable(row) && !reviewed(row))
}
