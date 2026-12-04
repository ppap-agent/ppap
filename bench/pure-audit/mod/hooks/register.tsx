import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Status, View } from '../types'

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
const initial: View = { status: null, busy: '', error: '' }
const view = atom({ plugin: 'pure-audit', key: 'view' } as const, initial, {
  shape: 'view-1',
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
const TONE: Record<Status['state'], keyof typeof BAR> = {
  absent: 'inactive',
  running: 'success',
  winding_down: 'warning',
  ended: 'warning',
  paused: 'inactive',
  finished: 'success',
}

// The small bar of a batch row is a picture, and a picture takes no theme
// colour: these read on a dark and on a light pane alike.
const BAR: Record<'success' | 'warning' | 'inactive', string> = {
  success: '#10b981',
  warning: '#f59e0b',
  inactive: '#8b949e',
}

function bar(done: number, total: number, tone: keyof typeof BAR): string {
  const width = 72
  const filled = total > 0 ? Math.round((Math.min(done, total) / total) * width) : 0
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="4" viewBox="0 0 ${width} 4">` +
    `<rect width="${width}" height="4" rx="2" fill="#8b949e" fill-opacity="0.28"/>` +
    (filled > 0 ? `<rect width="${Math.max(4, filled)}" height="4" rx="2" fill="${BAR[tone]}"/>` : '') +
    `</svg>`
  )
}

function clock(seconds: number): string {
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  return hours > 0 ? `${hours} 小时 ${minutes} 分` : `${minutes} 分`
}

type Engine = EngineInterface

// The bench lives in the repository the session is in; the mod only calls it.
let root = ''

async function bench($: Engine, args: readonly string[], timeoutMs = 60_000) {
  if (root === '') {
    const top = await $.process.run(['git', 'rev-parse', '--show-toplevel'])
    root = top.stdout.trim()
  }
  return $.process.run(
    ['uv', 'run', '--no-sync', 'python', 'bench/pure-audit/eval.py', ...args],
    { cwd: root, timeoutMs },
  )
}

async function status($: Engine): Promise<Status> {
  // Docker can be slow while a container starts: give it time rather than fail.
  const ran = await bench($, ['status', RUN], 180_000)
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
    await update($, view, old => ({ ...old, status: now }))
    // The container ended on its own (through, or wound down): keep its log
    // and write the report, once, whoever is watching.
    if (now.state === 'ended') {
      await bench($, ['finish', RUN], 300_000)
      now = await status($)
      await update($, view, old => ({ ...old, status: now }))
    }
  } catch (error) {
    await update($, view, old => ({ ...old, error: String(error) }))
  } finally {
    refreshing = false
  }
}

async function command(
  $: Engine,
  label: string,
  args: readonly string[],
  timeoutMs: number,
) {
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
    // A terminal has no pictures: there a batch row goes without its small bar.
    const Svg = 'Svg' in elements ? elements.Svg : null
    const { status: now, busy, error } = await read($, view)

    if (now === null) {
      return (
        <Box flexDirection="column" padding="md" gap="sm">
          <Text dimColor>正在读取状态…</Text>
          {error !== '' && <Text color="error">{error}</Text>}
        </Box>
      )
    }

    const total = now.total ?? 0
    const done = now.done ?? 0
    const left = total - done
    const seconds = now.seconds ?? 0
    const workers = now.concurrency ?? 0
    const live = now.state === 'running' || now.state === 'winding_down'
    const idle = busy === ''
    const batches = (now.batches ?? []).filter(b => b.total > 0)
    const through = batches.filter(b => b.closed).length
    // Under way first, then not begun; the ones through are only counted.
    const open = batches
      .filter(b => !b.closed)
      .sort((a, b) => Number(b.done > 0) - Number(a.done > 0))
    // A pace is only worth showing once enough clauses stand behind it.
    const remaining =
      now.state === 'running' && done >= 8 && left > 0
        ? clock(Math.round((seconds / done) * left))
        : ''

    const hint: Record<Status['state'], string> = {
      absent:
        '按下后先重建镜像、准备各批次，几分钟后才开始审。开始后可以关掉这个会话，运行不受影响。',
      running: `「审完手上的再停」不浪费已花的费用，最长约等 10 分钟。「立即停止」会让正在审的最多 ${workers} 条下次重审。`,
      winding_down: '正在审的条款审完后自动停下。等不及可以立即停止。',
      ended: '正在收日志、出汇总。',
      paused: `继续后只审还没有结论的 ${left} 条，已有结论的不重审。`,
      finished: '',
    }

    const tone = idle ? TONE[now.state] : 'warning'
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
          <Box
            flexDirection="column"
            gap="md"
            padding="md"
            borderStyle="round"
            borderDimColor
          >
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
          <Box
            flexDirection="column"
            gap="md"
            padding="md"
            borderStyle="round"
            borderDimColor
          >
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
            <Box flexDirection="column" gap="sm">
              <Box flexDirection="row">
                {stat('已用', clock(seconds))}
                {stat('按目前速度还需', remaining !== '' ? remaining : '—')}
              </Box>
              <Box flexDirection="row">
                {stat('同时审', `${live ? workers : 0} 条`, live ? tone : undefined)}
                {stat('没审出结论', `${now.unaudited ?? 0} 条`)}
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
                <Button
                  key="pause"
                  variant="primary"
                  onPress={() => command($, '正在请求收尾…', ['pause', RUN], 60_000)}
                >
                  审完手上的再停
                </Button>
              )}
              {live && (
                <Button
                  key="stop"
                  variant="secondary"
                  onPress={() => command($, '正在停止…', ['stop', RUN], 300_000)}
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

        {now.state !== 'absent' && now.state !== 'finished' && batches.length > 0 && (
          <Box flexDirection="column" gap="xs">
            <Text size="caption" dimColor>
              批次 · 已跑完 {through} / {batches.length}
            </Text>
            {open.slice(0, 10).map(b => (
              <Box flexDirection="row" alignItems="center" gap="md">
                <Box flexGrow={1} flexShrink={1} minWidth={0}>
                  <Text wrap="truncate-end" dimColor={b.done === 0}>
                    {b.batch}
                  </Text>
                </Box>
                {Svg !== null && (
                  <Svg
                    source={bar(b.done, b.total, tone)}
                    alt={`${b.done} / ${b.total}`}
                    width={72}
                    height={4}
                  />
                )}
                <Box minWidth={6} justifyContent="flex-end">
                  <Text mono tabular dimColor={b.done === 0}>
                    {b.done}/{b.total}
                  </Text>
                </Box>
              </Box>
            ))}
            {open.length > 10 && (
              <Text size="caption" dimColor>
                还有 {open.length - 10} 批没开始
              </Text>
            )}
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
