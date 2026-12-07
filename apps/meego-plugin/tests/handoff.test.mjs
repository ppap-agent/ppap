import assert from 'node:assert/strict'
import test from 'node:test'
import {webTaskLink} from '../src/features/ppap_tab/handoff-link.ts'
import {canonicalAddress, readAuditRoute, unavailableTaskTarget} from '../../web/src/audit/routes.ts'

test('Meego handoff opens only the addressed frozen task, round, file and clause after login', () => {
  const origin = 'https://ppap.test', clause = 'CP:8 & 9'
  const entry = new URL(webTaskLink(origin, 'task-1', {roundId: 'r1', fileId: 'x1', clauseId: clause})), target = new URL(entry.searchParams.get('return_to'))
  assert.equal(entry.pathname, '/enter-current')
  assert.equal(target.origin, origin)
  assert.deepEqual(readAuditRoute(target), {surface: 'audit', taskId: 'task-1'})
  assert.equal(canonicalAddress(target), target.pathname + target.search)
  assert.deepEqual(Object.fromEntries(target.searchParams), {expectedRound: 'r1', file: 'x1', clause, focus: 'review'})

  const task = {round_id: 'r1', files: [
    {selection: 'selected', file: {id: 'x1'}, audit: {round_id: 'r1', file_version_id: 'x1', checks: [{rule_item: {id: clause}}]}},
    {selection: 'selected', file: {id: 'x2'}, audit: {round_id: 'r1', file_version_id: 'x2', checks: [{rule_item: {id: 'CP:2'}}]}},
    {selection: 'removed', file: {id: 'x3'}},
  ]}
  assert.equal(unavailableTaskTarget(task, target.searchParams), null)
  for (const [key, invalid] of [['expectedRound', 'wrong-round'], ['file', 'x2'], ['file', 'x3'], ['clause', 'CP:2']]) {
    const copy = new URL(target); copy.searchParams.set(key, invalid)
    assert.ok(unavailableTaskTarget(task, copy.searchParams), key)
  }
  assert.ok(unavailableTaskTarget(task, new URLSearchParams({clause})))
  assert.ok(unavailableTaskTarget({...task, round_id: null}, target.searchParams))
  for (const audit of [{...task.files[0].audit, round_id: 'r2'}, {...task.files[0].audit, file_version_id: 'x2'}]) {
    assert.ok(unavailableTaskTarget({...task, files: [{...task.files[0], audit}]}, target.searchParams))
  }
  const draft = new URL(webTaskLink(origin, 'draft'))
  assert.equal(draft.searchParams.get('return_to'), origin + '/tasks/draft')
})
