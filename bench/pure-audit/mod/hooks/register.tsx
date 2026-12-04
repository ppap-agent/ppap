import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { BatchDetail, Cell, FileDetail, Status, View } from '../types'

// The run this panel steers, and how it is started the first time. Taken up
// again, a run uses the options it was started with (`eval.py resume`): a
// change here does not reach a run already begun.
const RUN = 'm6'
const PLAN = { revision: '6', concurrency: '8' }
const FIRST_START = [
  'run',
  '--revision',
  `m${PLAN.revision}`,
  '--all',
  '--name',
  RUN,
  '--concurrency',
  PLAN.concurrency,
  '--build',
  '--detach',
]

const PANE = 'pure-audit'
const TITLE = '纯审核代理评测'
const initial: View = { status: null, busy: '', error: '', trouble: '', toggled: {} }
const view = atom({ plugin: 'pure-audit', key: 'view' } as const, initial, {
  shape: 'view-2',
})

const STATE: Record<Status['state'], string> = {
  absent: '还没有开始',
  running: '正在审',
  winding_down: '收尾中',
  ended: '正在整理结果',
  paused: '已暂停',
  finished: '已跑完',
}

// The dot beside the state: at work, winding down, at rest.
const TONE: Record<Status['state'], 'success' | 'warning' | 'inactive'> = {
  absent: 'inactive',
  running: 'success',
  winding_down: 'warning',
  ended: 'warning',
  paused: 'inactive',
  finished: 'success',
}

// Pictures take no theme colour: these read on a dark and on a light pane alike.
const INK = {
  success: '#10b981',
  warning: '#f59e0b',
  inactive: '#8b949e',
  error: '#ef4444',
}

const VERDICT: Record<string, string> = {
  PASS: '通过',
  NG: '不通过',
  NA: '不适用',
  UNABLE: '待确认',
}

// A clause whose log has not grown for this long is worth a look.
const QUIET = 300

function clock(seconds: number): string {
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  return hours > 0 ? `${hours} 小时 ${minutes} 分` : `${minutes} 分`
}

function short(seconds: number): string {
  const s = Math.max(0, Math.round(seconds))
  const minutes = Math.floor(s / 60)
  return minutes > 0 ? `${minutes} 分 ${s % 60} 秒` : `${s} 秒`
}

function hhmm(epoch: number): string {
  const at = new Date(epoch * 1000)
  return `${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`
}

/** When a moment falls, said as a person would: 今天 23:40, 明天 01:10. */
function when(epoch: number, now: number): string {
  const day = (t: number) => {
    const d = new Date(t * 1000)
    return Math.floor((d.getTime() - d.getTimezoneOffset() * 60_000) / 86_400_000)
  }
  const gap = day(epoch) - day(now)
  const prefix = gap === 0 ? '今天' : gap === 1 ? '明天' : gap === 2 ? '后天' : `${gap} 天后`
  return `${prefix} ${hhmm(epoch)}`
}

function base(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1)
}

// Roughly how wide a text draws at 11px: a CJK glyph is square, the rest about half.
function fit(text: string, room: number): string {
  let used = 0
  let out = ''
  for (const ch of text) {
    const w = ch.charCodeAt(0) > 0x2e80 ? 11 : 6.3
    if (used + w > room - 8) return `${out}…`
    used += w
    out += ch
  }
  return out
}

/** A batch's name in two parts: what it is, and where it sits. */
function naming(batch: string): { title: string; parent: string } {
  const parts = batch.split('/')
  if (parts.length > 1) {
    return { title: parts[parts.length - 1] ?? batch, parent: parts.slice(0, -1).join(' / ') }
  }
  const cut = batch.indexOf('_')
  return cut > 0 ? { title: batch.slice(cut + 1), parent: batch.slice(0, cut) } : { title: batch, parent: '' }
}

function cells(detail: readonly BatchDetail[]): { cell: Cell; file: FileDetail; batch: string }[] {
  return detail.flatMap(b => b.files.flatMap(file => file.clauses.map(cell => ({ cell, file, batch: b.batch }))))
}

function took(cell: Cell): number | undefined {
  return cell.start !== undefined && cell.end !== undefined ? cell.end - cell.start : undefined
}

function mean(values: readonly number[]): number {
  return values.reduce((a, b) => a + b, 0) / values.length
}

type Estimate = {
  /** Seconds of work left, at the run's own concurrency and recent use of it. */
  seconds: number
  /** How full the slots were kept over the last hour (or the sitting, when shorter). */
  use: number
  /** Verdicts written in the last hour. */
  lastHour: number
  /** Duration quartiles of the clauses with a verdict, for the heatmap's shades. */
  quartiles: [number, number, number]
}

/**
 * What is left, clause by clause: each clause not yet through is costed at the
 * mean time clauses of its document type took in this run (the run's mean when
 * a type has fewer than three), a running one less what it has already spent.
 * That work, spread over the run's concurrency at the share of it the last hour
 * actually kept busy (batches being read leave slots empty), is the time left.
 */
function estimate(now: Status): Estimate | null {
  if (now.detail === undefined || now.now === undefined) return null
  const at = now.now
  const all = cells(now.detail)
  const byType = new Map<string, number[]>()
  const every: number[] = []
  for (const { cell, file } of all) {
    const d = took(cell)
    if (d === undefined || d <= 0) continue
    every.push(d)
    byType.set(file.type, [...(byType.get(file.type) ?? []), d])
  }
  const lastHour = all.filter(({ cell }) => cell.state === 'done' && (cell.end ?? 0) >= at - 3600).length
  if (every.length < 5) return null
  const overall = mean(every)
  const typical = (type: string) => {
    const seen = byType.get(type) ?? []
    return seen.length >= 3 ? mean(seen) : overall
  }
  let work = 0
  for (const { cell, file } of all) {
    const t = typical(file.type)
    if (cell.state === 'todo' || cell.state === 'again') work += t
    if (cell.state === 'running') work += Math.max(t - (at - (cell.start ?? at)), t * 0.15)
  }
  const slots = Math.max(1, now.concurrency ?? 1)
  const from = Math.max(at - 3600, now.since ?? at - 3600)
  const span = at - from
  let busy = 0
  for (const { cell } of all) {
    if (cell.start === undefined) continue
    const end = cell.state === 'running' ? at : cell.end
    if (end === undefined) continue
    busy += Math.max(0, Math.min(end, at) - Math.max(cell.start, from))
  }
  const live = now.state === 'running' || now.state === 'winding_down'
  const use = live && span >= 900 ? Math.min(1, Math.max(0.3, busy / (slots * span))) : 1
  const sorted = [...every].sort((a, b) => a - b)
  const q = (p: number) => sorted[Math.min(sorted.length - 1, Math.floor(p * sorted.length))] ?? 0
  return { seconds: work / (slots * use), use, lastHour, quartiles: [q(0.25), q(0.5), q(0.75)] }
}

// The heatmap: one row per file, one square per clause, as GitHub draws days.
// Each square is a glyph of the surface's own text, so it sizes with the pane.
const SQUARE = '■'

/** Done clauses shade by how long they took: the run's quartiles, faint to full, as GitHub's four greens. */
const SHADES = ['#10b98159', '#10b9818c', '#10b981c7', INK.success]

function paint(cell: Cell, quartiles: [number, number, number] | undefined): { glyph: string; color: string } {
  switch (cell.state) {
    case 'done': {
      const d = took(cell)
      const level = d === undefined || quartiles === undefined ? 2 : quartiles.filter(q => d > q).length
      return { glyph: SQUARE, color: SHADES[level] ?? INK.success }
    }
    case 'running':
      return { glyph: SQUARE, color: INK.warning }
    case 'again':
      return { glyph: '□', color: INK.warning }
    case 'unaudited':
      return { glyph: SQUARE, color: INK.error }
    default:
      return { glyph: SQUARE, color: '#8b949e47' }
  }
}

/** What hovering a square says, on one line. */
function tip(cell: Cell, at: number): string {
  switch (cell.state) {
    case 'done': {
      const d = took(cell)
      const verdict = VERDICT[cell.verdict ?? ''] ?? cell.verdict ?? ''
      return [cell.id, verdict, d !== undefined ? `用时 ${short(d)}` : '', cell.end !== undefined ? `${hhmm(cell.end)} 出结论` : '']
        .filter(x => x !== '')
        .join(' · ')
    }
    case 'running':
      return `${cell.id} · 正在审 · 已 ${short(at - (cell.start ?? at))}`
    case 'again':
      return `${cell.id} · 上次中断，待重审`
    case 'unaudited':
      return `${cell.id} · 没审出结论`
    default:
      return `${cell.id} · 待审`
  }
}

const LEGEND: { label: string; glyph: string; color: string }[] = [
  { label: '待审', glyph: SQUARE, color: '#8b949e47' },
  { label: '正在审', glyph: SQUARE, color: INK.warning },
  { label: '待重审', glyph: '□', color: INK.warning },
  { label: '没审出结论', glyph: SQUARE, color: INK.error },
]

function bar(done: number, total: number, tone: keyof typeof INK): string {
  const width = 72
  const filled = total > 0 ? Math.round((Math.min(done, total) / total) * width) : 0
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="4" viewBox="0 0 ${width} 4">` +
    `<rect width="${width}" height="4" rx="2" fill="#8b949e" fill-opacity="0.28"/>` +
    (filled > 0 ? `<rect width="${Math.max(4, filled)}" height="4" rx="2" fill="${INK[tone]}"/>` : '') +
    `</svg>`
  )
}

type Engine = EngineInterface

// The bench lives in the repository the session is in; the mod only calls it.
let root = ''

async function top($: Engine): Promise<string> {
  if (root === '') {
    const found = await $.process.run(['git', 'rev-parse', '--show-toplevel'])
    root = found.stdout.trim()
  }
  return root
}

async function bench($: Engine, args: readonly string[], timeoutMs = 60_000) {
  return $.process.run(['uv', 'run', '--no-sync', 'python', 'bench/pure-audit/eval.py', ...args], {
    cwd: await top($),
    timeoutMs,
  })
}

async function status($: Engine): Promise<Status> {
  // Docker can be slow while a container starts: give it time rather than fail.
  const ran = await $.process.run(
    ['uv', 'run', '--no-sync', 'python', `${$.plugin.root}/scripts/progress.py`, 'bench/pure-audit/eval.py', RUN],
    { cwd: await top($), timeoutMs: 180_000 },
  )
  if (ran.exitCode !== 0) throw new Error(ran.stderr.trim().slice(-200))
  return JSON.parse(ran.stdout) as Status
}

// One refresh at a time: the timer does not pile calls up behind a slow one.
let refreshing = false

async function refresh($: Engine) {
  if (refreshing) return
  refreshing = true
  try {
    let now = await status($)
    await update($, view, old => ({ ...old, status: now, trouble: '' }))
    // The container ended on its own (through, or wound down): keep its log
    // and write the report, once, whoever is watching.
    if (now.state === 'ended') {
      await bench($, ['finish', RUN], 300_000)
      now = await status($)
      await update($, view, old => ({ ...old, status: now }))
    }
  } catch (error) {
    await update($, view, old => ({ ...old, trouble: String(error) }))
  } finally {
    refreshing = false
  }
}

async function command($: Engine, label: string, args: readonly string[], timeoutMs: number) {
  const now = await read($, view)
  if (now.busy !== '') return
  await update($, view, old => ({ ...old, busy: label, error: '' }))
  try {
    const ran = await bench($, args, timeoutMs)
    if (ran.exitCode !== 0) {
      const said = (ran.stderr.trim() || ran.stdout.trim()).slice(-300)
      await update($, view, old => ({ ...old, error: said }))
    }
  } catch (error) {
    await update($, view, old => ({ ...old, error: String(error) }))
  }
  await update($, view, old => ({ ...old, busy: '' }))
  await refresh($)
}

/** A batch's counts, from its clauses. */
function tally(b: BatchDetail) {
  const all = b.files.flatMap(f => f.clauses)
  return {
    total: all.length,
    done: all.filter(c => c.state === 'done').length,
    running: all.filter(c => c.state === 'running').length,
    touched: all.some(c => c.state !== 'todo'),
  }
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'pure-audit',
      description: '打开纯审核代理评测的进度面板',
    })
    // No surface may be attached yet when the session (or a reload) starts:
    // the pane then opens on `/pure-audit`, and that is not a failure.
    void $.ui.open({ id: PANE, title: TITLE }).catch(() => undefined)
    void refresh($)
    $.clock.every(5000, () => void refresh($))

    return next(e)
  })

  on('command.run', { command: 'pure-audit' }, async $ => {
    await $.ui.open({ id: PANE, title: TITLE })

    return { text: '进度面板已打开。' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const elements = $.ui.resolve(e)
    const { Box, Text, Button, Progress } = elements
    // A terminal has no pictures: there the heatmaps and small bars are left out.
    const Svg = 'Svg' in elements ? elements.Svg : null
    const { status: now, busy, error: said, trouble, toggled } = await read($, view)
    const error = [said, trouble].filter(x => x !== '').join('\n')

    if (now === null) {
      return (
        <Box flexDirection="column" padding="md" gap="sm">
          <Text dimColor>正在读取状态…</Text>
          {error !== '' && <Text color="error">{error}</Text>}
        </Box>
      )
    }

    const detail = now.detail ?? []
    const all = cells(detail)
    // Counted from the clauses themselves when they are at hand, so the heatmap and the figures agree.
    const total = detail.length > 0 ? all.length : (now.total ?? 0)
    const done = detail.length > 0 ? all.filter(x => x.cell.state === 'done').length : (now.done ?? 0)
    const unaudited = detail.length > 0 ? all.filter(x => x.cell.state === 'unaudited').length : (now.unaudited ?? 0)
    const running = all
      .filter(x => x.cell.state === 'running')
      .sort((a, b) => (a.cell.start ?? 0) - (b.cell.start ?? 0))
    const left = total - done
    const seconds = now.seconds ?? 0
    const workers = now.concurrency ?? 0
    const at = now.now ?? 0
    const live = now.state === 'running' || now.state === 'winding_down'
    const idle = busy === ''
    const guess = estimate(now)
    const tone = idle ? TONE[now.state] : 'warning'

    const hint: Record<Status['state'], string> = {
      absent: '按下后先重建镜像、准备各批次，几分钟后才开始审。开始后可以关掉这个会话，运行不受影响。',
      running: `「审完手上的再停」不浪费已花的费用，最长约等 10 分钟。「立即停止」会让正在审的最多 ${workers} 条下次重审。`,
      winding_down: '正在审的条款审完后自动停下。等不及可以立即停止。',
      ended: '正在收日志、出汇总。',
      paused: `继续后只审还没有结论的 ${left} 条，已有结论的不重审。`,
      finished: '',
    }

    const stat = (label: string, value: string, color?: string) => (
      <Box flexDirection="column" width="50%">
        <Text size="caption" dimColor>
          {label}
        </Text>
        <Text tabular color={color}>
          {value}
        </Text>
      </Box>
    )

    // The one line that answers "when": a clock time; under it the span and what it rests on.
    const forecast =
      guess !== null && left > 0 && now.state !== 'finished'
        ? live
          ? `预计${when(at + guess.seconds, at)} 跑完`
          : `继续后约需 ${clock(guess.seconds)}`
        : ''
    const basis =
      guess === null || forecast === ''
        ? ''
        : [
            live ? `还需约 ${clock(guess.seconds)}` : '',
            `按本轮各类条款实测用时，剩 ${left} 条，并发 ${workers}`,
            live && guess.use < 1 ? `近一小时用满 ${Math.round(guess.use * 100)}%` : '',
          ]
            .filter(x => x !== '')
            .join(' · ')

    // Batches under way first, then those not begun, then those through.
    const groups = detail
      .map(b => ({ b, t: tally(b), closed: (now.batches ?? []).find(x => x.batch === b.batch)?.closed ?? false }))
      .filter(g => g.t.total > 0)
    const through = groups.filter(g => g.closed || g.t.done === g.t.total)
    const underway = groups.filter(g => !through.includes(g) && g.t.touched)
    const waiting = groups.filter(g => !through.includes(g) && !g.t.touched)
    const isOpen = (batch: string, byDefault: boolean) => toggled[batch] ?? byDefault
    const toggle = (batch: string, byDefault: boolean) =>
      update($, view, old => ({ ...old, toggled: { ...old.toggled, [batch]: !(old.toggled[batch] ?? byDefault) } }))
    const throughOpen = isOpen('\u0000through', false)

    // Hover groups tie a square to its line of text: short names, fresh each drawing.
    let scopes = 0

    const row = (batch: string, file: FileDetail) => {
      const cells = file.clauses.map(cell => ({ cell, scope: `pa${scopes++}`, ...paint(cell, guess?.quartiles) }))
      return (
        <Box key={`file:${batch}:${file.file}`} flexDirection="row" alignItems="center" gap="sm">
          <Box position="relative" flexDirection="row" gap="sm" flexGrow={1} flexShrink={1} minWidth={0}>
            <Box minWidth={6}>
              <Text size="caption" weight="semibold" dimColor>
                {file.type}
              </Text>
            </Box>
            <Box flexGrow={1} flexShrink={1} minWidth={0}>
              <Text size="caption" dimColor wrap="truncate-end">
                {base(file.file)}
              </Text>
            </Box>
            {cells.map(({ cell, scope }) => (
              // Over the file's name while its square is hovered: what that clause is doing.
              <Box
                position="absolute"
                top={0}
                left={0}
                right={0}
                display="none"
                hover={{ scope, display: 'flex' }}
                backgroundColor="text"
                paddingX={1}
              >
                <Text size="caption" color="inverseText" wrap="truncate-end">
                  {tip(cell, at)}
                </Text>
              </Box>
            ))}
          </Box>
          <Box flexDirection="row" flexWrap="wrap" flexShrink={0}>
            {cells.map(({ scope, glyph, color }) => (
              <Box hover={{ scope }}>
                <Text color={color}>{glyph}</Text>
              </Box>
            ))}
          </Box>
        </Box>
      )
    }

    const block = (g: (typeof groups)[number], byDefault: boolean) => {
      const open = isOpen(g.b.batch, byDefault)
      const { title, parent } = naming(g.b.batch)
      const code = /^[A-Za-z0-9]+_/.test(parent) ? (parent.split('_')[0] ?? parent) : parent
      const quiet = g.t.done === 0 && g.t.running === 0
      return (
        <Box key={`batch:${g.b.batch}`} flexDirection="column" gap="xs">
          <Box flexDirection="row" alignItems="center" gap="sm">
            <Box flexGrow={1} flexShrink={1} minWidth={0}>
              <Button
                key={`toggle:${g.b.batch}`}
                label={g.b.batch}
                plain
                dimColor={quiet}
                onPress={() => toggle(g.b.batch, byDefault)}
              >
                {`${open ? '▾' : '▸'} ${fit(title, 190)} `}
                <Text size="caption" mono dimColor>
                  {code}
                </Text>
              </Button>
            </Box>
            {g.t.running > 0 && (
              <Text size="caption" color="warning" tabular>
                {g.t.running} 条在审
              </Text>
            )}
            {Svg !== null && (
              <Svg
                source={bar(g.t.done, g.t.total, through.includes(g) ? 'success' : tone)}
                alt={`${g.t.done} / ${g.t.total}`}
                width={72}
                height={4}
              />
            )}
            <Box minWidth={7} justifyContent="flex-end">
              <Text mono tabular dimColor={quiet}>
                {g.t.done}/{g.t.total}
              </Text>
            </Box>
          </Box>
          {open && (
            <Box flexDirection="column" paddingLeft="md">
              {g.b.files.map(file => row(g.b.batch, file))}
            </Box>
          )}
        </Box>
      )
    }

    return (
      <Box flexDirection="column" padding="md" gap="md">
        <Box flexDirection="row" justifyContent="space-between" alignItems="center">
          <Box flexDirection="row" gap="sm" alignItems="center">
            <Text color={tone}>{now.state === 'finished' && idle ? '✓' : '●'}</Text>
            <Text size="heading" weight="bold" color={tone === 'inactive' ? undefined : tone}>
              {idle ? STATE[now.state] : busy}
            </Text>
          </Box>
          <Text size="caption" mono dimColor>
            {now.name}
          </Text>
        </Box>

        {now.state === 'absent' && (
          // Nothing to count yet: say what a press of the button will run.
          <Box flexDirection="column" gap="md" padding="md" borderStyle="round" borderDimColor>
            <Box flexDirection="row" gap="sm" alignItems="flex-end">
              <Text size="title" weight="bold">
                全量评测
              </Text>
              <Text dimColor>尚未开始</Text>
            </Box>
            <Progress label="已有结论的条款" value={0} max={1} valueText="0" color="inactive" />
            <Box flexDirection="column" gap="sm">
              <Box flexDirection="row">
                {stat('审什么', '基准的全部批次')}
                {stat('对照', `修订 ${PLAN.revision} 基准 · 规则主线`)}
              </Box>
              <Box flexDirection="row">
                {stat('同时审', `${PLAN.concurrency} 条`)}
                {stat('大约要', '5 到 10 小时')}
              </Box>
            </Box>
          </Box>
        )}

        {now.state !== 'absent' && (
          <Box flexDirection="column" gap="md" padding="md" borderStyle="round" borderDimColor>
            <Box flexDirection="column" gap="xs">
              <Box flexDirection="row" gap="sm" alignItems="flex-end">
                <Text size="title" weight="bold" tabular>
                  {String(done)}
                </Text>
                <Text dimColor tabular>
                  / {total} 条已有结论
                </Text>
              </Box>
              <Progress
                label="已有结论的条款"
                value={done}
                max={Math.max(1, total)}
                valueText={`${done} / ${total}`}
                color={tone}
              />
              {forecast !== '' && (
                <Text size="heading" weight="semibold" color={live ? tone : undefined} tabular>
                  {forecast}
                </Text>
              )}
              {basis !== '' && (
                <Text size="caption" dimColor>
                  {basis}
                </Text>
              )}
            </Box>
            <Box flexDirection="column" gap="sm">
              <Box flexDirection="row">
                {stat('已用', clock(seconds))}
                {stat('近一小时', guess !== null ? `${guess.lastHour} 条` : '—')}
              </Box>
              <Box flexDirection="row">
                {stat('正在审', live ? `${running.length} / ${workers} 条` : '0 条', live ? tone : undefined)}
                {stat('没审出结论', `${unaudited} 条`, unaudited > 0 ? 'error' : undefined)}
              </Box>
            </Box>
          </Box>
        )}

        <Box flexDirection="column" gap="sm">
          {idle && (
            <Box flexDirection="row" gap="sm">
              {(now.state === 'absent' || now.state === 'paused') && (
                <Button
                  key="start"
                  variant="primary"
                  onPress={() =>
                    command(
                      $,
                      now.state === 'absent' ? '正在准备并启动…' : '正在继续…',
                      now.state === 'absent' ? FIRST_START : ['resume', RUN],
                      600_000,
                    )
                  }
                >
                  {now.state === 'absent' ? '开始' : '继续'}
                </Button>
              )}
              {now.state === 'running' && (
                <Button key="pause" variant="primary" onPress={() => command($, '正在请求收尾…', ['pause', RUN], 60_000)}>
                  审完手上的再停
                </Button>
              )}
              {live && (
                <Button key="stop" variant="secondary" onPress={() => command($, '正在停止…', ['stop', RUN], 300_000)}>
                  立即停止
                </Button>
              )}
            </Box>
          )}
          {now.state === 'finished' && now.rows !== undefined ? (
            <Box flexDirection="column" gap="xs" padding="md" borderStyle="round" borderDimColor>
              <Box flexDirection="row" gap="sm" alignItems="center">
                <Text color="success">●</Text>
                <Text color="success" tabular>
                  {now.agree} / {now.rows} 行与参考一致
                </Text>
              </Box>
              <Text size="caption" mono dimColor wrap="truncate-end">
                runs/{now.name}/summary.md
              </Text>
            </Box>
          ) : (
            hint[now.state] !== '' && (
              <Text size="caption" dimColor>
                {hint[now.state]}
              </Text>
            )
          )}
        </Box>

        {live && running.length > 0 && (
          <Box flexDirection="column" gap="xs">
            <Text size="caption" dimColor>
              正在审
            </Text>
            {running.map(({ cell, file }) => {
              const silent = at - (cell.touched ?? at)
              return (
                <Box key={`run:${file.file}:${cell.id}`} flexDirection="row" alignItems="center" gap="sm">
                  <Box minWidth={9}>
                    <Text mono>{cell.id}</Text>
                  </Box>
                  <Box flexGrow={1} flexShrink={1} minWidth={0}>
                    <Text dimColor wrap="truncate-end">
                      {base(file.file)}
                    </Text>
                  </Box>
                  {silent >= QUIET && (
                    <Text size="caption" color="warning">
                      {Math.floor(silent / 60)} 分钟没动静
                    </Text>
                  )}
                  <Text tabular>{short(at - (cell.start ?? at))}</Text>
                </Box>
              )
            })}
          </Box>
        )}

        {now.state !== 'absent' && groups.length > 0 && (
          <Box flexDirection="column" gap="sm">
            <Box flexDirection="row" justifyContent="space-between" alignItems="center">
              <Text size="caption" dimColor>
                批次 · 已跑完 {through.length} / {groups.length}
              </Text>
            </Box>
            <Box flexDirection="row" flexWrap="wrap" columnGap="md">
              {LEGEND.map(l => (
                <Text size="caption">
                  <Text color={l.color}>{l.glyph}</Text>
                  <Text dimColor> {l.label}</Text>
                </Text>
              ))}
              <Text size="caption">
                <Text dimColor>已出结论 用时短 </Text>
                {SHADES.map(color => (
                  <Text color={color}>{SQUARE}</Text>
                ))}
                <Text dimColor> 长</Text>
              </Text>
            </Box>
            {underway.map(g => block(g, true))}
            {waiting.map(g => block(g, false))}
            {through.length > 0 && (
              <Button key="toggle:through" plain dimColor onPress={() => toggle('\u0000through', false)}>
                {`${throughOpen ? '▾' : '▸'} 已跑完的 ${through.length} 批`}
              </Button>
            )}
            {throughOpen && through.map(g => block(g, false))}
          </Box>
        )}

        {error !== '' && (
          <Box padding="sm" borderStyle="round" borderColor="error">
            <Text color="error">{error}</Text>
          </Box>
        )}
      </Box>
    )
  })
}
