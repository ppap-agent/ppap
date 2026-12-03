import { expect, test } from 'claude-code/testing'

import type { Status } from '../types'

const PANE = {
  plugin: 'pure-audit',
  component: 'Pane',
  requestId: 'pure-audit',
  surface: 'desktop',
  props: {
    title: '纯审核代理评测',
    isFocused: false,
    bodyColumns: 48,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 },
    view: {},
  },
} as const

const BATCHES = [
  { batch: 'F01RD0YA40_机加工壳体', total: 60, done: 60, unaudited: 0, closed: true },
  { batch: 'F01R10Y776_机加壳体', total: 80, done: 30, unaudited: 1, closed: false },
  { batch: 'F01R20V040_磁性罩', total: 40, done: 0, unaudited: 0, closed: false },
]

function seeded(status: Status) {
  return {
    value: {
      value: { shape: 'view-1', value: { status, busy: '', error: '' } },
      version: 1,
    },
  }
}

const base = { name: 'm6-draft', total: 180, done: 90, unaudited: 1, seconds: 5400, concurrency: 8, batches: BATCHES }

test('at work: both ways to stop are offered, and the pace is shown', async ($, on) => {
  on('state.get', () => seeded({ ...base, state: 'running' }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /审完手上的再停/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /立即停止/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /继续|开始/ })).toBeFalsy()
  expect(await ui.find({ type: 'Text', text: /1 小时 30 分/ })).toBeTruthy()
  // The batch that is through is counted, not listed.
  expect(await ui.find({ type: 'Text', text: /已跑完 1 \/ 3/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /F01RD0YA40/ })).toBeFalsy()
  // Each batch still open carries its small bar.
  expect(await ui.find({ type: 'Svg' })).toBeTruthy()
  await ui.unmount()
})

test('winding down: only the hard stop is left', async ($, on) => {
  on('state.get', () => seeded({ ...base, state: 'winding_down' }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /审完手上的再停/ })).toBeFalsy()
  expect(await ui.find({ type: 'Button', text: /立即停止/ })).toBeTruthy()
  await ui.unmount()
})

test('paused: it can be taken up again, and says how much is left', async ($, on) => {
  on('state.get', () => seeded({ ...base, state: 'paused' }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /继续/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /立即停止/ })).toBeFalsy()
  expect(await ui.find({ type: 'Text', text: /还没有结论的 90 条/ })).toBeTruthy()
  await ui.unmount()
})

test('not begun: one start button', async ($, on) => {
  on('state.get', () => seeded({ name: 'm6-draft', state: 'absent' }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /开始/ })).toBeTruthy()
  await ui.unmount()
})

test('through: no button, and the agreement with the reference', async ($, on) => {
  on('state.get', () => seeded({ ...base, done: 180, state: 'finished', rows: 180, agree: 171 }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button' })).toBeFalsy()
  expect(await ui.find({ type: 'Text', text: /171 \/ 180 行与参考一致/ })).toBeTruthy()
  await ui.unmount()
})
