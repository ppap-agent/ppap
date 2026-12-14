import assert from 'node:assert/strict'
import test from 'node:test'
import {filterChecks, nextUnreviewed, reviewed} from './review-navigation.ts'
import {checkStatusLabel, effectiveOutcome} from './status-labels.ts'
import type {components} from '../generated/openapi.ts'

type Check = components['schemas']['AuditClauseEvaluation']
const check = (id: string, status = 'NG', judgment?: string) => ({rule_item: {id, category: id, rule_to_check: '要求'}, execution: 'completed', coverage: 'executed', finding: {status}, review: judgment ? {judgment, rationale: '已核对'} : null}) as Check
test('filters retain rule order and distinguish machine outcome from optional review', () => {
  const rows = [check('10', 'PASS'), check('2', 'NG', 'confirm'), check('3', 'UNABLE'), check('4', 'NG', 'pending')]
  assert.deepEqual(filterChecks(rows, '', 'ng').map(row => row.rule_item.id), ['2', '4'])
  assert.deepEqual(filterChecks(rows, '', 'unable').map(row => row.rule_item.id), ['3'])
  assert.deepEqual(filterChecks(rows, '', 'unreviewed').map(row => row.rule_item.id), ['10', '3', '4'])
  assert.equal(reviewed(rows[3]), false)
})
test('next unreviewed follows rule order, wraps, and excludes the just-saved clause', () => {
  const rows = [check('10', 'PASS'), check('2', 'NG', 'confirm'), check('3', 'NG')]
  assert.equal(nextUnreviewed(rows, '10')?.rule_item.id, '3')
  assert.equal(nextUnreviewed(rows, '3')?.rule_item.id, '10')
  assert.equal(nextUnreviewed([check('1')], '1'), undefined)
})
test('NA is outside optional review progress and navigation, even with a saved record', () => {
  const rows = [check('1', 'NA'), check('2', 'NA', 'confirm'), check('3', 'NG')]
  assert.deepEqual(filterChecks(rows, '', 'unreviewed').map(row => row.rule_item.id), ['3'])
  assert.equal(nextUnreviewed(rows, '3'), undefined)
  assert.equal(reviewed(rows[1]), false)
})
test('a clause settled by confirmed original facts filters and needs attention by its effective standing', () => {
  const settled = (id: string, outcome: string) => ({...check(id, 'UNABLE'), outcome, confirmation: {status: outcome, suggestions: outcome === 'NG' ? '签字栏缺失' : '签字栏齐全'}}) as Check
  const rows = [settled('1', 'PASS'), settled('2', 'NG'), check('3', 'UNABLE')]
  assert.deepEqual(filterChecks(rows, '', 'pass').map(row => row.rule_item.id), ['1'])
  assert.deepEqual(filterChecks(rows, '', 'ng').map(row => row.rule_item.id), ['2'])
  assert.deepEqual(filterChecks(rows, '', 'unable').map(row => row.rule_item.id), ['3'])
  assert.deepEqual(filterChecks(rows, '', 'attention').map(row => row.rule_item.id), ['2', '3'])
  assert.deepEqual(filterChecks(rows, '缺失', 'all').map(row => row.rule_item.id), ['2'])
  assert.equal(rows[0].finding?.status, 'UNABLE')
})
test('the server attention flag decides when it is sent', () => {
  assert.deepEqual(filterChecks([{...check('1', 'PASS'), attention: true} as Check, {...check('2', 'NG'), attention: false} as Check], '', 'attention').map(row => row.rule_item.id), ['1'])
})
test('effective outcome follows execution, coverage, confirmation and finding', () => {
  const base = check('1', 'UNABLE')
  assert.equal(effectiveOutcome({...base, outcome: 'NG'}), 'NG')
  assert.equal(effectiveOutcome({...base, execution: 'running'}), 'running')
  assert.equal(effectiveOutcome({...base, execution: 'failed'}), 'ERR')
  assert.equal(effectiveOutcome({...base, coverage: 'unsupported'}), 'uncovered')
  assert.equal(effectiveOutcome({...base, confirmation: {status: 'PASS'}} as Check), 'PASS')
  assert.equal(effectiveOutcome({...base, finding: null}), 'UNABLE')
  assert.equal(checkStatusLabel({...base, outcome: 'PASS', confirmation: {status: 'PASS'}} as Check), '符合')
})
