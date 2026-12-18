import { expect, test } from 'claude-code/testing'

import type { BatchDetail, Cell, RunRow, Runs, Status, View } from '../types'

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
  name: 'trial',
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

const FULL = '全量 · UAES 基准 HEAD · 审核开头附原件内容'
const NEW: Runs['new'] = { total: 664, seconds: 30_000 }

function row(name: string, state: Status['state'], more: Partial<RunRow> = {}): RunRow {
  return {
    name,
    state,
    total: 30,
    done: 20,
    concurrency: 2,
    what: FULL,
    uaes: true,
    full: true,
    outdated: false,
    begun: SINCE,
    updated: NOW,
    ...more,
  }
}

function seeded(runs: RunRow[], statuses: Record<string, Status>, more: Partial<View> = {}) {
  const value: View = {
    runs: { runs, new: NEW },
    statuses,
    busy: '',
    error: '',
    trouble: '',
    toggled: {},
    focus: '',
    history: false,
    confirming: false,
    ...more,
  }
  return { value: { value: { shape: 'view-4', value }, version: 1 } }
}

/** One run, the only one there is. */
function single(state: Status['state'], more: Partial<Status> = {}, outdated = false, view: Partial<View> = {}) {
  return seeded([row('trial', state, { outdated })], { trial: { ...base, state, ...more } }, view)
}

test('at work: what it audits, both ways to stop, a finishing time, and what is being audited', async ($, on) => {
  on('state.get', () => single('running'))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Text', text: FULL })).toBeTruthy()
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
  // It already audits the mainline as it stands: nothing to offer, nothing earlier.
  expect(await ui.find({ type: 'Button', text: /新一轮/ })).toBeFalsy()
  expect(await ui.find({ type: 'Button', text: /以前的评测/ })).toBeFalsy()
  await ui.unmount()
})

test('batches: the one under way opens with its heatmap, the others wait folded', async ($, on) => {
  on('state.get', () => single('running'))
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
  on('state.get', () => single('running', {}, false, { toggled: { 'trial\u0000F01R20V040_磁性罩': true } }))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /▾ 磁性罩/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /^MSA\.xls$/ })).toBeTruthy()
  await ui.unmount()
})

test('winding down: only the hard stop is left', async ($, on) => {
  on('state.get', () => single('winding_down'))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /审完手上的再停/ })).toBeFalsy()
  expect(await ui.find({ type: 'Button', text: /立即停止/ })).toBeTruthy()
  await ui.unmount()
})

test('paused: it can be taken up again, and says how much is left', async ($, on) => {
  on('state.get', () => single('paused'))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /继续/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /立即停止/ })).toBeFalsy()
  expect(await ui.find({ type: 'Text', text: /还没有结论的 10 条/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /继续后约需/ })).toBeTruthy()
  await ui.unmount()
})

test('paused on a previous benchmark: no 继续, a new round is offered instead', async ($, on) => {
  on('state.get', () => single('paused', {}, true))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /继续/ })).toBeFalsy()
  expect(await ui.find({ type: 'Text', text: /这一轮不能接着跑/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /^当前 HEAD 还没有全量评测$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /^开始新一轮评测$/ })).toBeTruthy()
  await ui.unmount()
})

test('running when HEAD changes: flags the outdated run', async ($, on) => {
  on('state.get', () => single('running', {}, true))
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Text', text: /规则或基准与当前 HEAD 不同/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /已有 1 轮在跑，同时开始会互相拖慢/ })).toBeTruthy()
  await ui.unmount()
})

test('ended on a previous benchmark: no active run, no new score', async ($, on) => {
  on('state.get', () => single('ended', {}, true))
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /不按当前基准重新计分/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /已有 .*轮在跑|正在收日志/ })).toBeFalsy()
  expect(await ui.find({ type: 'Button', text: /继续/ })).toBeFalsy()
  await ui.unmount()
})

test('a full manual corpus run does not cover the UAES benchmark', async ($, on) => {
  const manual = row('nio', 'finished', { uaes: false, what: '全量 · nio 人工判定' })
  on('state.get', () => seeded([manual], { nio: { ...base, name: 'nio', state: 'finished' } }))
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /UAES 基准 HEAD 共 664 条/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /^开始新一轮评测$/ })).toBeTruthy()
  await ui.unmount()
})

test('no run yet: one start, and a second press to confirm', async ($, on) => {
  on('state.get', () => seeded([], {}))
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /^还没有评测$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /UAES 基准 HEAD 共 664 条/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /^开始新一轮评测$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /确认开始/ })).toBeFalsy()
  await ui.unmount()
})

test('confirming: start or cancel, and what happens next', async ($, on) => {
  on('state.get', () => seeded([], {}, { confirming: true }))
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Button', text: /^确认开始$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /^取消$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /先重建镜像/ })).toBeTruthy()
  await ui.unmount()
})

test('through: no button but the batch toggles, and the agreement with the reference', async ($, on) => {
  const all = DETAIL.map(b => ({ ...b, files: b.files.map(f => ({ ...f, clauses: f.clauses.map(c => done(c.id, 1)) })) }))
  on('state.get', () =>
    single('finished', { detail: all, done: 30, rows: 30, agree: 28, batches: BATCHES.map(b => ({ ...b, closed: true })) }),
  )
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Button', text: /审完|停止|继续|开始/ })).toBeFalsy()
  expect(await ui.find({ type: 'Text', text: /28 \/ 30 行与参考一致/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /预计/ })).toBeFalsy()
  await ui.unmount()
})

test('two in flight: each a line, the newest unfolded, the other one press away', async ($, on) => {
  const other = row('trial-cp', 'running', { what: '指定 9 行 · UAES 基准 HEAD', full: false, begun: SINCE - 600, total: 9, done: 3 })
  on('state.get', () =>
    seeded([row('trial', 'running'), other], {
      trial: { ...base, state: 'running' },
      'trial-cp': { ...base, name: 'trial-cp', state: 'running' },
    }),
  )
  const ui = await $.ui.mount(PANE)

  expect(await ui.find({ type: 'Text', text: /^2 轮在跑$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /合计同时审 4 条/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /^▸ 指定 9 行 · UAES 基准 HEAD$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /^3\/9$/ })).toBeTruthy()
  // Only the one unfolded has its buttons.
  expect(await ui.findAll({ type: 'Button', text: /立即停止/ })).toHaveLength(1)
  await ui.unmount()
})

test('earlier runs: folded under one line, and one picked shows with a way back', async ($, on) => {
  const old = row('past', 'finished', { what: '全量 · UAES 历史基准', outdated: true, begun: SINCE - 86_400, rows: 600, agree: 500 })
  on('state.get', () =>
    seeded([row('trial', 'running'), old], { trial: { ...base, state: 'running' } }, { history: true }),
  )
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Button', text: /▾ 以前的评测（1 次）/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /^全量 · UAES 历史基准$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /^500\/600 一致$/ })).toBeTruthy()
  expect(await ui.find({ type: 'Button', text: /回到/ })).toBeFalsy()
  await ui.unmount()
})

test('a past run picked: shown in full, with the way back to the run in flight', async ($, on) => {
  const old = row('past', 'finished', { what: '全量 · UAES 历史基准', outdated: true, rows: 30, agree: 28 })
  on('state.get', () =>
    seeded(
      [row('trial', 'running'), old],
      { trial: { ...base, state: 'running' }, past: { ...base, name: 'past', state: 'finished', rows: 30, agree: 28 } },
      { focus: 'past' },
    ),
  )
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Button', text: /← 回到在跑的评测/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /28 \/ 30 行与参考一致/ })).toBeTruthy()
  expect(await ui.find({ type: 'Text', text: /规则或基准与当前 HEAD 不同/ })).toBeTruthy()
  await ui.unmount()
})
