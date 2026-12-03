import assert from 'node:assert/strict'
import test from 'node:test'
import {initialSelection, planRequest, toggle} from './plan-selection.ts'

const plan = [
  {id: 'revision', external: false, depends_on: [], body: {r: 1}},
  {id: 'clarified', external: false, depends_on: ['revision'], body: {c: 1}},
]
// Withdrawing a card the customer sees comes before marking the version clarified (#375).
const withdrawing = [
  {id: 'revision', external: false, depends_on: [], body: {r: 1}},
  {id: 'withdraw', external: true, depends_on: [], body: {w: 1}},
  {id: 'clarified', external: false, depends_on: ['revision', 'withdraw'], body: {c: 1}},
]
const asking = [{id: 'revision', external: false, depends_on: [], body: {}}, {id: 'cards', external: true, depends_on: ['revision'], body: {}}]

test('internal steps start checked and a step the customer sees does not', () => {
  assert.deepEqual([...initialSelection(plan)], ['revision', 'clarified'])
  assert.deepEqual([...initialSelection(asking)], ['revision'])
  assert.deepEqual([...initialSelection(withdrawing)], ['revision'])
})

test('the selection stays closed under the steps it depends on', () => {
  const all = initialSelection(plan)
  assert.deepEqual([...toggle(plan, all, 'revision', false)], [])
  assert.deepEqual([...toggle(plan, all, 'clarified', false)], ['revision'])
  assert.deepEqual([...toggle(withdrawing, new Set(), 'clarified', true)].sort(), ['clarified', 'revision', 'withdraw'])
  assert.deepEqual([...toggle(withdrawing, new Set(['revision', 'withdraw', 'clarified']), 'withdraw', false)], ['revision'])
})

test('the request carries the checked steps in order, and the rest with the reason', () => {
  const chosen = toggle(plan, initialSelection(plan), 'clarified', false)
  assert.deepEqual(planRequest(plan, chosen, ' 再看看 '), {
    steps: [{step: 'revision', body: {r: 1}}],
    unselected: ['clarified'],
    reason: '再看看',
  })
  assert.deepEqual(planRequest(plan, initialSelection(plan), 'ignored'), {steps: plan.map(step => ({step: step.id, body: step.body})), unselected: []})
})
