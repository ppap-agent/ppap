import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { BatchDetail, Cell, FileDetail, RunRow, Runs, Status, View } from '../types'

const PANE = 'pure-audit'
const TITLE = '纯审核代理评测'
const initial: View = {
  runs: null,
  statuses: {},
  busy: '',
  error: '',
  trouble: '',
  toggled: {},
  focus: '',
  history: false,
  confirming: false,
}
const view = atom({ plugin: 'pure-audit', key: 'view' } as const, initial, {
  shape: 'view-3',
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

/** A command that changes a run. */
async function bench($: Engine, args: readonly string[], timeoutMs = 60_000) {
  return $.process.run(['uv', 'run', '--no-sync', 'python', 'bench/pure-audit/eval.py', ...args], {
    cwd: await top($),
    timeoutMs,
  })
}

/** A reading: `runs` or `status --detail`. Docker can be slow while a container starts: give it time rather than fail. */
async function query<T>($: Engine, args: readonly string[]): Promise<T> {
  const ran = await $.process.run(['uv', 'run', '--no-sync', 'python', 'bench/pure-audit/eval.py', ...args], {
    cwd: await top($),
    timeoutMs: 180_000,
  })
  if (ran.exitCode !== 0) throw new Error(ran.stderr.trim().slice(-200))
  return JSON.parse(ran.stdout) as T
}

function isLive(state: Status['state']): boolean {
  return state === 'running' || state === 'winding_down'
}

/** The runs in flight, the newest begun first. */
function inFlight(list: Runs): RunRow[] {
  return list.runs.filter(r => isLive(r.state) || r.state === 'ended').sort((a, b) => b.begun - a.begun)
}

/** What the panel shows when nobody picked: the newest run in flight, else the run touched last. */
function automatic(list: Runs): RunRow | undefined {
  return inFlight(list)[0] ?? list.runs[0]
}

/** The run the panel shows: the one the person picked, else the automatic one. */
function shown(list: Runs, focus: string): RunRow | undefined {
  return (focus !== '' ? list.runs.find(r => r.name === focus) : undefined) ?? automatic(list)
}

/** A new full run is worth offering when none audits the newest revision by the mainline as it stands. */
function offered(list: Runs): Runs['new'] {
  const fresh = list.new
  if (fresh === null) return null
  return list.runs.some(r => r.full && !r.outdated && r.revision === fresh.revision) ? null : fresh
}

/** The next free name for a run of a revision: m6, m6-2, m6-3… */
function nextName(list: Runs, revision: string): string {
  let last = 0
  for (const r of list.runs) {
    if (r.name === revision) last = Math.max(last, 1)
    const tail = r.name.startsWith(`${revision}-`) ? r.name.slice(revision.length + 1) : ''
    if (/^\d+$/.test(tail)) last = Math.max(last, Number(tail))
  }
  return last === 0 ? revision : `${revision}-${last + 1}`
}

// One refresh at a time: the timer does not pile calls up behind a slow one.
let refreshing = false

async function refresh($: Engine) {
  if (refreshing) return
  refreshing = true
  try {
    let list = await query<Runs>($, ['runs'])
    // A container that ended on its own (through, or wound down): keep its log
    // and write the report, once, whoever is watching.
    const ended = list.runs.filter(r => r.state === 'ended')
    for (const r of ended) await bench($, ['finish', r.name], 300_000)
    if (ended.length > 0) list = await query<Runs>($, ['runs'])
    const { focus } = await read($, view)
    const wanted = new Set(inFlight(list).map(r => r.name))
    const picked = shown(list, focus)
    if (picked !== undefined) wanted.add(picked.name)
    const statuses: Record<string, Status> = {}
    for (const name of wanted) statuses[name] = await query<Status>($, ['status', '--detail', name])
    await update($, view, old => ({ ...old, runs: list, statuses, trouble: '' }))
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

function day(epoch: number): string {
  const at = new Date(epoch * 1000)
  return `${String(at.getMonth() + 1).padStart(2, '0')}-${String(at.getDate()).padStart(2, '0')} ${hhmm(epoch)}`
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
    // A terminal has no pictures: there the small bars are left out.
    const Svg = 'Svg' in elements ? elements.Svg : null
    const state = await read($, view)
    const { runs: list, statuses, busy, toggled, focus, history, confirming } = state
    const error = [state.error, state.trouble].filter(x => x !== '').join('\n')
    const idle = busy === ''

    const failure = error !== '' && (
      <Box padding="sm" borderStyle="round" borderColor="error">
        <Text color="error">{error}</Text>
      </Box>
    )

    if (list === null) {
      return (
        <Box flexDirection="column" padding="md" gap="sm">
          <Text dimColor>正在读取状态…</Text>
          {failure}
        </Box>
      )
    }

    const flight = inFlight(list)
    const current = shown(list, focus)
    const auto = automatic(list)
    const offer = offered(list)
    const past = list.runs.filter(r => !flight.includes(r))

    const pick = (name: string) => {
      void update($, view, old => ({ ...old, focus: name === auto?.name ? '' : name })).then(() => refresh($))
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

    const small = (done: number, total: number, tone: keyof typeof INK) =>
      Svg !== null && <Svg source={bar(done, total, tone)} alt={`${done} / ${total}`} width={72} height={4} />

    // Hover groups tie a square to its line of text: short names, fresh each drawing.
    let scopes = 0

    /** One run in full: its figures, what can be done with it, what is being audited, and its batches. */
    const body = (row: RunRow) => {
      const now = statuses[row.name]
      if (now === undefined) return <Text dimColor>正在读取…</Text>
      const detail = now.detail ?? []
      const all = cells(detail)
      // Counted from the clauses themselves when they are at hand, so the squares and the figures agree.
      const total = detail.length > 0 ? all.length : (now.total ?? 0)
      const done = detail.length > 0 ? all.filter(x => x.cell.state === 'done').length : (now.done ?? 0)
      const unaudited = detail.length > 0 ? all.filter(x => x.cell.state === 'unaudited').length : (now.unaudited ?? 0)
      const running = all
        .filter(x => x.cell.state === 'running')
        .sort((a, b) => (a.cell.start ?? 0) - (b.cell.start ?? 0))
      const left = total - done
      const workers = now.concurrency ?? 0
      // Fewer than planned: the run eased off when the model service strained.
      const lowered = (now.concurrency_planned ?? workers) > workers ? `（服务吃紧，从 ${now.concurrency_planned} 降下）` : ''
      const at = now.now ?? 0
      const live = isLive(now.state)
      const guess = estimate(now)
      const tone = idle ? TONE[now.state] : 'warning'
      // A run begun by another wording of the clauses cannot be taken up again (eval.py refuses).
      const stale = row.outdated

      const forecast =
        guess !== null && left > 0 && now.state !== 'finished'
          ? live
            ? `预计${when(at + guess.seconds, at)} 跑完`
            : stale
              ? ''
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

      const hint: Record<Status['state'], string> = {
        absent: '',
        running: `「审完手上的再停」不浪费已花的费用，最长约等 10 分钟。「立即停止」会让正在审的最多 ${workers} 条下次重审。`,
        winding_down: '正在审的条款审完后自动停下。等不及可以立即停止。',
        ended: '正在收日志、出汇总。',
        paused: stale
          ? '规则主线在这一轮开跑后改过，这一轮不能接着跑：前后会是两套条文审出来的。'
          : `继续后只审还没有结论的 ${left} 条，已有结论的不重审。`,
        finished: '',
      }

      const groups = detail
        .map(b => ({ b, t: tally(b), closed: (now.batches ?? []).find(x => x.batch === b.batch)?.closed ?? false }))
        .filter(g => g.t.total > 0)
      const through = groups.filter(g => g.closed || g.t.done === g.t.total)
      const underway = groups.filter(g => !through.includes(g) && g.t.touched)
      const waiting = groups.filter(g => !through.includes(g) && !g.t.touched)
      const key = (batch: string) => `${row.name}\u0000${batch}`
      const isOpen = (batch: string, byDefault: boolean) => toggled[key(batch)] ?? byDefault
      const toggle = (batch: string, byDefault: boolean) =>
        update($, view, old => ({ ...old, toggled: { ...old.toggled, [key(batch)]: !(old.toggled[key(batch)] ?? byDefault) } }))
      const throughOpen = isOpen('\u0000through', false)

      const file = (batch: string, f: FileDetail) => {
        const squares = f.clauses.map(cell => ({ cell, scope: `pa${scopes++}`, ...paint(cell, guess?.quartiles) }))
        return (
          <Box key={`file:${row.name}:${batch}:${f.file}`} flexDirection="row" alignItems="center" gap="sm">
            <Box position="relative" flexDirection="row" gap="sm" flexGrow={1} flexShrink={1} minWidth={0}>
              <Box minWidth={6}>
                <Text size="caption" weight="semibold" dimColor>
                  {f.type}
                </Text>
              </Box>
              <Box flexGrow={1} flexShrink={1} minWidth={0}>
                <Text size="caption" dimColor wrap="truncate-end">
                  {base(f.file)}
                </Text>
              </Box>
              {squares.map(({ cell, scope }) => (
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
              {squares.map(({ scope, glyph, color }) => (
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
          <Box key={`batch:${row.name}:${g.b.batch}`} flexDirection="column" gap="xs">
            <Box flexDirection="row" alignItems="center" gap="sm">
              <Box flexGrow={1} flexShrink={1} minWidth={0}>
                <Button
                  key={`toggle:${row.name}:${g.b.batch}`}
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
              {small(g.t.done, g.t.total, through.includes(g) ? 'success' : tone)}
              <Box minWidth={7} justifyContent="flex-end">
                <Text mono tabular dimColor={quiet}>
                  {g.t.done}/{g.t.total}
                </Text>
              </Box>
            </Box>
            {open && (
              <Box flexDirection="column" paddingLeft="md">
                {g.b.files.map(f => file(g.b.batch, f))}
              </Box>
            )}
          </Box>
        )
      }

      return (
        <Box flexDirection="column" gap="md">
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
                {stat('已用', clock(now.seconds ?? 0))}
                {stat('近一小时', guess !== null ? `${guess.lastHour} 条` : '—')}
              </Box>
              <Box flexDirection="row">
                {stat('正在审', live ? `${running.length} / ${workers} 条${lowered}` : '0 条', live ? tone : undefined)}
                {stat('没审出结论', `${unaudited} 条`, unaudited > 0 ? 'error' : undefined)}
              </Box>
            </Box>
          </Box>

          {stale && (live || now.state === 'finished') && (
            <Text size="caption" color="warning">
              {live ? '规则主线在这一轮开跑后改过：这一轮的结论按的是旧规则。' : '这一轮按的是旧版规则主线。'}
            </Text>
          )}

          <Box flexDirection="column" gap="sm">
            {idle && (
              <Box flexDirection="row" gap="sm">
                {now.state === 'paused' && !stale && (
                  <Button
                    key={`resume:${row.name}`}
                    variant="primary"
                    onPress={() => command($, '正在继续…', ['resume', row.name], 600_000)}
                  >
                    继续
                  </Button>
                )}
                {now.state === 'running' && (
                  <Button
                    key={`pause:${row.name}`}
                    variant="primary"
                    onPress={() => command($, '正在请求收尾…', ['pause', row.name], 60_000)}
                  >
                    审完手上的再停
                  </Button>
                )}
                {live && (
                  <Button
                    key={`stop:${row.name}`}
                    variant="secondary"
                    onPress={() => command($, '正在停止…', ['stop', row.name], 300_000)}
                  >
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
              {running.map(({ cell, file: f }) => {
                const silent = at - (cell.touched ?? at)
                return (
                  <Box key={`running:${row.name}:${f.file}:${cell.id}`} flexDirection="row" alignItems="center" gap="sm">
                    <Box minWidth={9}>
                      <Text mono>{cell.id}</Text>
                    </Box>
                    <Box flexGrow={1} flexShrink={1} minWidth={0}>
                      <Text dimColor wrap="truncate-end">
                        {base(f.file)}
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

          {groups.length > 0 && (
            <Box flexDirection="column" gap="sm">
              <Text size="caption" dimColor>
                批次 · 已跑完 {through.length} / {groups.length}
              </Text>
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
                <Button key={`toggle:${row.name}:through`} plain dimColor onPress={() => toggle('\u0000through', false)}>
                  {`${throughOpen ? '▾' : '▸'} 已跑完的 ${through.length} 批`}
                </Button>
              )}
              {throughOpen && through.map(g => block(g, false))}
            </Box>
          )}
        </Box>
      )
    }

    /** A run's name line: its state, what it audits, and its name aside. */
    const head = (row: RunRow) => {
      const tone = idle ? TONE[row.state] : 'warning'
      return (
        <Box flexDirection="column" gap="xs">
          <Box flexDirection="row" justifyContent="space-between" alignItems="center">
            <Box flexDirection="row" gap="sm" alignItems="center">
              <Text color={tone}>{row.state === 'finished' && idle ? '✓' : '●'}</Text>
              <Text size="heading" weight="bold" color={tone === 'inactive' ? undefined : tone}>
                {idle ? STATE[row.state] : busy}
              </Text>
            </Box>
            <Text size="caption" mono dimColor>
              {row.name}
            </Text>
          </Box>
          <Text dimColor>{row.what}</Text>
        </Box>
      )
    }

    /** A run in flight, folded to one line: what it audits, how far, and when it should be through. */
    const card = (row: RunRow) => {
      const now = statuses[row.name]
      const guess = now !== undefined ? estimate(now) : null
      const done = row.done ?? 0
      const total = row.total ?? 0
      const at = now?.now ?? 0
      const eta = guess !== null && isLive(row.state) && done < total ? `预计${when(at + guess.seconds, at)}` : STATE[row.state]
      return (
        <Box key={`card:${row.name}`} flexDirection="row" alignItems="center" gap="sm">
          <Box flexGrow={1} flexShrink={1} minWidth={0}>
            <Button key={`pick:${row.name}`} label={row.name} plain onPress={() => pick(row.name)}>
              {`▸ ${row.what}`}
            </Button>
          </Box>
          {small(done, total, TONE[row.state])}
          <Box minWidth={9} justifyContent="flex-end">
            <Text mono tabular>
              {done}/{total}
            </Text>
          </Box>
          <Text size="caption" dimColor tabular>
            {eta}
          </Text>
        </Box>
      )
    }

    // Several in flight: each a line, the one shown unfolded where it stands.
    const many = flight.length >= 2 && current !== undefined && flight.includes(current)
    const together = flight.reduce(
      (sum, r) => sum + cells(statuses[r.name]?.detail ?? []).filter(x => x.cell.state === 'running').length,
      0,
    )

    const start = () => {
      if (offer === null) return
      const concurrency = list.runs.find(r => r.full)?.concurrency ?? 8
      const name = nextName(list, offer.revision)
      void update($, view, old => ({ ...old, confirming: false, focus: '' })).then(() =>
        command(
          $,
          '正在准备并启动…',
          ['run', '--revision', offer.revision, '--all', '--name', name, '--concurrency', String(concurrency), '--build', '--detach'],
          600_000,
        ),
      )
    }

    const proposal = offer !== null && (
      <Box flexDirection="column" gap="sm" padding="md" borderStyle="round" borderDimColor>
        <Text weight="semibold">
          {list.runs.length === 0
            ? '还没有评测'
            : list.runs.some(r => r.full && r.revision === offer.revision)
              ? '规则主线在上次评测之后改过'
              : `修订 ${offer.revision.slice(1)} 的基准还没评测过`}
        </Text>
        <Text size="caption" dimColor>
          审规则主线 · 修订 {offer.revision.slice(1)} 基准 {offer.total} 条 ·{' '}
          {offer.seconds !== null ? `约 ${clock(offer.seconds)}` : '约 5 到 10 小时'}
          {flight.length > 0 ? ` · 已有 ${flight.length} 轮在跑，同时开始会互相拖慢` : ''}
        </Text>
        {idle &&
          (confirming ? (
            <Box flexDirection="row" gap="sm">
              <Button key="confirm" variant="primary" onPress={start}>
                确认开始
              </Button>
              <Button key="cancel" variant="secondary" onPress={() => update($, view, old => ({ ...old, confirming: false }))}>
                取消
              </Button>
            </Box>
          ) : (
            <Box flexDirection="row">
              <Button
                key="new"
                variant={flight.length > 0 ? 'secondary' : 'primary'}
                onPress={() => update($, view, old => ({ ...old, confirming: true }))}
              >
                开始新一轮评测
              </Button>
            </Box>
          ))}
        {confirming && (
          <Text size="caption" dimColor>
            先重建镜像、准备各批次，几分钟后才开始审。开始后可以关掉这个会话，运行不受影响。
          </Text>
        )}
      </Box>
    )

    const earlier = past.length > 0 && (
      <Box flexDirection="column" gap="xs">
        <Button key="history" plain dimColor onPress={() => update($, view, old => ({ ...old, history: !old.history }))}>
          {`${history ? '▾' : '▸'} 以前的评测（${past.length} 次）`}
        </Button>
        {history &&
          past.map(r => (
            <Box key={`past:${r.name}`} flexDirection="row" alignItems="center" gap="sm" paddingLeft="md">
              <Box flexGrow={1} flexShrink={1} minWidth={0}>
                <Button key={`see:${r.name}`} label={r.name} plain dimColor={r.name !== current?.name} onPress={() => pick(r.name)}>
                  {r.what}
                </Button>
              </Box>
              <Text size="caption" dimColor tabular>
                {r.state === 'finished' && r.rows !== undefined ? `${r.agree}/${r.rows} 一致` : STATE[r.state]}
              </Text>
              <Text size="caption" mono dimColor>
                {day(r.begun)}
              </Text>
            </Box>
          ))}
      </Box>
    )

    return (
      <Box flexDirection="column" padding="md" gap="md">
        {focus !== '' && current !== undefined && current.name !== auto?.name && (
          <Button key="back" plain dimColor onPress={() => pick('')}>
            {flight.length > 0 ? `← 回到在跑的评测` : '← 回到最近的评测'}
          </Button>
        )}

        {many ? (
          <Box flexDirection="column" gap="md">
            <Box flexDirection="column" gap="xs">
              <Box flexDirection="row" gap="sm" alignItems="center">
                <Text color="success">●</Text>
                <Text size="heading" weight="bold" color="success">
                  {idle ? `${flight.length} 轮在跑` : busy}
                </Text>
              </Box>
              <Text size="caption" dimColor>
                合计同时审 {together} 条
              </Text>
            </Box>
            {flight.map(r =>
              r.name === current.name ? (
                <Box key={`open:${r.name}`} flexDirection="column" gap="md">
                  {head(r)}
                  {body(r)}
                </Box>
              ) : (
                card(r)
              ),
            )}
          </Box>
        ) : current !== undefined ? (
          <Box flexDirection="column" gap="md">
            {head(current)}
            {body(current)}
          </Box>
        ) : (
          <Box flexDirection="row" gap="sm" alignItems="center">
            <Text color="inactive">●</Text>
            <Text size="heading" weight="bold">
              {idle ? '还没有评测' : busy}
            </Text>
          </Box>
        )}

        {proposal}
        {earlier}
        {failure}
      </Box>
    )
  })
}
