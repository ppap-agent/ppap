import { expect, test } from 'claude-code/testing'

import type { BatchDetail, Cell, Status } from '../types'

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

// A fixed "now"; the container at work started an hour and a half before it.
const NOW = 1_800_000_000
const SINCE = NOW - 5400

function done(id: string, minutesAgo: number, took = 300): Cell {
  const end = NOW - minutesAgo * 60
  return { id, state: 'done', verdict: 'PASS', start: end - took, end }
}

// Twenty clauses of CP through in the last hour and a half, two running, eight to go.
const CP: Cell[] = [
  ...Array.from({ length: 20 }, (_, i) => done(`CP:${i + 1}`, 4 * i + 1)),
  { id: 'CP:21', state: 'running', start: NOW - 120, touched: NOW - 10 },
  { id: 'CP:22', state: 'running', start: NOW - 900, touched: NOW - 600 },
  { id: 'CP:23', state: 'again' },
  ...Array.from({ length: 7 }, (_, i): Cell => ({ id: `CP:${i + 24}`, state: 'todo' })),
]

const DETAIL: BatchDetail[] = [
  {
    batch: 'F01RD0YA40_机加工壳体',
    files: [{ file: 'assets/uaes/samples/F01RD0YA40/10 控制计划/控制计划.xlsx', type: 'CP', clauses: CP.slice(0, 10) }],
  },
  {
    batch: 'F01RD0YA40_机加工壳体/控制计划-A40 -test-缺少清洗工序.xlsx',
    files: [{ file: 'assets/uaes/samples/F01RD0YA40/控制计划-A40.xlsx', type: 'CP', clauses: CP.slice(10, 25) }],
  },
  {
    batch: 'F01R20V040_磁性罩',
    files: [{ file: 'assets/uaes/samples/F01R20V040/MSA.xls', type: 'MSA', clauses: CP.slice(25) }],
  },
]

const BATCHES = [
  { batch: 'F01RD0YA40_机加工壳体', total: 10, done: 10, unaudited: 0, closed: true },
  { batch: 'F01RD0YA40_机加工壳体/控制计划-A40 -test-缺少清洗工序.xlsx', total: 15, done: 10, unaudited: 0, closed: false },
  { batch: 'F01R20V040_磁性罩', total: 5, done: 0, unaudited: 0, closed: false },
]

const base = {
  name: 'm6',
  total: 30,
  done: 20,
  unaudited: 0,
  seconds: 5400,
  concurrency: 2,
  batches: BATCHES,
  since: SINCE,
  now: NOW,
  detail: DETAIL,
}

function seeded(status: Status, toggled: Record<string, boolean> = {}) {
  return {
    value: {
      value: { shape: 'view-2', value: { status, busy: '', error: '', trouble: '', toggled } },
      version: 1,
    },
  }
}

test('at work: both ways to stop, a finishing time, and what is being audited', async ($, on) => {
  on('state.get', () => seeded({ ...base, state: 'running' }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /审完手上的再停/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /立即停止/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /继续|开始/ })).toBeFalsy()
  // Eight clauses of five minutes, one partly spent, over two slots.
  expect(await ui.find({ type: 'Text', text: /^预计(今天|明天) \d\d:\d\d 跑完$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /^还需约 .* · 按本轮各类条款实测用时/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /近一小时/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /2 \/ 2 条/ })).toBeTruthy()
  // Each running clause is listed, and the one whose log stood still is flagged.
  expect(await ui.find({ type: 'Text', text: /^CP:21$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /10 分钟没动静/ })).toBeTruthy()
  await ui.unmount()
})

test('batches: the one under way opens with its heatmap, the others wait folded', async ($, on) => {
  on('state.get', () => seeded({ ...base, state: 'running' }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Text', text: /已跑完 1 \/ 3/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /▾ 控制计划-A40/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /▸ 磁性罩/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /▸ 已跑完的 1 批/ })).toBeTruthy()
  // The open batch lists its file, one square per clause, each saying on hover what it is.
  expect(await ui.find({ type: 'Text', text: /^控制计划-A40\.xlsx$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /^MSA\.xls$/ })).toBeFalsy()
  expect(await ui.findAll({ type: 'Text', text: /^[■□]$/ })).toHaveLength(15 + 8)
  expect(await ui.find({ type: 'Text', text: /^CP:21 · 正在审 · 已 2 分 0 秒$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /^CP:23 · 上次中断，待重审$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /^CP:11 · 通过 · 用时 5 分 0 秒/ })).toBeTruthy()
  await ui.unmount()
})

test('a batch the person opened stays open', async ($, on) => {
  on('state.get', () => seeded({ ...base, state: 'running' }, { 'F01R20V040_磁性罩': true }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /▾ 磁性罩/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /^MSA\.xls$/ })).toBeTruthy()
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
  expect(await ui.find({ type: 'Text', text: /还没有结论的 10 条/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /继续后约需/ })).toBeTruthy()
  await ui.unmount()
})

test('not begun: one start button', async ($, on) => {
  on('state.get', () => seeded({ name: 'm6', state: 'absent' }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /开始/ })).toBeTruthy()
  await ui.unmount()
})

test('through: no button but the batch toggles, and the agreement with the reference', async ($, on) => {
  const all = DETAIL.map(b => ({ ...b, files: b.files.map(f => ({ ...f, clauses: f.clauses.map(c => done(c.id, 1)) })) }))
  on('state.get', () =>
    seeded({ ...base, detail: all, done: 30, state: 'finished', rows: 30, agree: 28, batches: BATCHES.map(b => ({ ...b, closed: true })) }),
  )
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /审完|停止|继续|开始/ })).toBeFalsy()
  expect(await ui.find({ type: 'Text', text: /28 \/ 30 行与参考一致/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /预计/ })).toBeFalsy()
  await ui.unmount()
})
