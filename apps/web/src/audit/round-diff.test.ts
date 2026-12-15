import assert from 'node:assert/strict'
import test from 'node:test'
import type {components} from '../generated/openapi'
import {diffRounds, pairReauditTargets, type PreviousFile} from './round-diff.ts'

type Check = components['schemas']['AuditClauseEvaluation']
type TaskFile = components['schemas']['AuditTaskFile']
const check = (id: string, status: string | null, text = '要求', execution = 'completed', coverage = 'executed', outcome?: string, confirmation?: string) => ({rule_item: {id, category: id, rule_to_check: text}, execution, coverage, finding: status ? {status} : null, ...(outcome ? {outcome} : {}), ...(confirmation ? {confirmation: {status: confirmation, suggestions: '已确认'}} : {})}) as unknown as Check
const ids = (rows: Check[]) => rows.map(row => row.rule_item.id)
const shape = (diff: ReturnType<typeof diffRounds>) => [ids(diff.resolved), ids(diff.persisted), ids(diff.added), ids(diff.ruleChanged), diff.uncomparable]

test('separates resolved, persisting and new issues on the same rule text', () => {
  const diff = diffRounds([check('a', 'NG'), check('b', 'PASS'), check('c', 'NG'), check('d', 'PASS'), check('e', 'NG'), check('f', 'NA')], [check('a', 'PASS'), check('b', 'NG'), check('c', 'NG'), check('d', 'PASS'), check('e', 'NA'), check('f', 'NA')])
  assert.deepEqual(shape(diff), [['b'], ['c'], ['a', 'e'], [], 0])
})

test('a previous nonconformity omitted this round stays separate even when all remaining clauses pass', () => {
  const prior = [check('kept', 'PASS'), check('omitted', 'NG')]
  const diff = diffRounds([check('kept', 'PASS')], prior)
  assert.deepEqual(ids(diff.previousOnly), ['omitted'])
  assert.deepEqual(shape(diff), [[], [], [], [], 0])
  assert.deepEqual(diffRounds(prior, prior).previousOnly, [])
})

test('never reads an unknown result as a change', () => {
  const diff = diffRounds([check('unable', 'PASS'), check('now-unable', 'UNABLE'), check('failed', 'PASS', '要求', 'failed'), check('uncovered', 'NG', '要求', 'completed', 'unsupported'), check('ng-na', 'NA'), check('err', 'ERR')], [check('unable', 'UNABLE'), check('now-unable', 'NG'), check('failed', 'NG'), check('uncovered', 'PASS'), check('ng-na', 'NG'), check('err', 'NG')])
  assert.deepEqual(shape(diff), [[], [], [], [], 6])
})

test('a revised rule text or a new clause is a rule change, never a result change', () => {
  const diff = diffRounds([check('rewritten', 'NG', '新要求'), check('new', 'NG'), check('trimmed', 'NG', ' 要求 ')], [check('rewritten', 'PASS'), check('trimmed', 'NG')])
  assert.deepEqual(shape(diff), [[], [], [], ['rewritten', 'new', 'trimmed'], 0])
  assert.deepEqual(diff.previousOnly, [])
})

test('clauses settled by confirmed original facts count on either round', () => {
  const settledPass = (id: string) => check(id, 'UNABLE', '要求', 'completed', 'executed', 'PASS', 'PASS')
  const settledNg = (id: string) => check(id, 'UNABLE', '要求', 'completed', 'executed', 'NG', 'NG')
  const diff = diffRounds([settledPass('a'), settledNg('b'), settledNg('c'), check('d', 'UNABLE')], [settledNg('a'), settledNg('b'), settledPass('c'), settledNg('d')])
  assert.deepEqual(shape(diff), [['a'], ['b'], ['c'], [], 1])
})

const file = (id: string, replaces?: string, extra: Record<string, unknown> = {}) => ({file: {id, file_id: 'same', original_filename: '同名.pdf'}, match: {state: 'matched', document_type: 'same'}, replacement_of_file_version_id: replaces, audit: {execution: 'completed', checks: [check('a', 'NG')]}, ...extra}) as unknown as TaskFile
const before = (id: string, role = 'target', status = 'PASS') => ({file: {id, file_id: 'same', original_filename: '同名.pdf'}, role, audit: {execution: 'completed', checks: [check('a', status)]}}) as unknown as PreviousFile

test('pairs a target with its predecessor only by the same version or its recorded replacement', () => {
  const result = pairReauditTargets([file('same-version'), file('new-version', 'old-version'), file('stranger')], [before('same-version'), before('old-version'), before('other')])
  assert.deepEqual(result.pairs.map(pair => [pair.file.file.id, pair.previous?.file.id ?? null, pair.unmapped]), [['same-version', 'same-version', false], ['new-version', 'old-version', false], ['stranger', null, true]])
  assert.deepEqual(result.newFiles.map(row => row.file.id), ['stranger'])
  assert.deepEqual([result.added, result.first.added], [2, 'same-version'])
})

test('counts earlier clauses only in completed file pairs and leads to the first affected file', () => {
  const prior = (id: string) => {
    const row = before(id)
    row.audit!.checks.push(check('old', 'NG'), check('pending', 'UNABLE'))
    return row
  }
  const files = [file('unrelated'), file('replacement', 'linked'), file('kept'), file('invalid')]
  const result = pairReauditTargets(files, [prior('linked'), prior('kept'), prior('unrelated-old'), prior('invalid')], row => row.file.id === 'invalid')
  assert.deepEqual(result.pairs.map(pair => pair.diff && ids(pair.diff.previousOnly)), [null, ['old', 'pending'], ['old', 'pending'], null])
  assert.deepEqual([result.previousOnly, result.first.previousOnly], [4, 'replacement'])
  assert.deepEqual([result.resolved, result.persisted, result.added, result.ruleChanged], [0, 0, 2, 0])
})

test('never pairs by file id, name or type, nor with a reference original', () => {
  const result = pairReauditTargets([file('v2')], [before('v1'), before('ref', 'reference')])
  assert.deepEqual([result.pairs[0].previous, result.pairs[0].unmapped, result.newFiles.length], [null, true, 1])
  assert.equal(pairReauditTargets([file('v2', 'ref')], [before('ref', 'reference')]).pairs[0].unmapped, true)
})

test('has nothing to pair against, and nothing to compare, without a finished comparable audit', () => {
  assert.deepEqual(pairReauditTargets([file('v2')], []).pairs.map(pair => [pair.unmapped, pair.diff]), [[false, null]])
  const running = file('v2', undefined, {audit: {execution: 'running', checks: []}})
  assert.equal(pairReauditTargets([running], [before('v2')]).pairs[0].diff, null)
  assert.equal(pairReauditTargets([file('v2')], [before('v2')], () => true).pairs[0].diff, null)
})

test('sums the round and names the first file of each non-empty category', () => {
  const files = [file('a1'), file('a2')]
  const result = pairReauditTargets(files, [before('a1', 'target', 'NG'), before('a2', 'target', 'PASS')])
  assert.deepEqual([result.persisted, result.added, result.resolved, result.ruleChanged, result.first], [1, 1, 0, 0, {persisted: 'a1', added: 'a2'}])
})
