import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Status, View } from '../types'

// The run this panel steers, and how it is started the first time. Taken up
// again, a run uses the options it was started with (`eval.py resume`).
const RUN = 'm5-full'
const FIRST_START = [
  'run',
  '--revision',
  'm5',
  '--all',
  '--reading-from',
  'm4-it1',
  '--name',
  RUN,
  '--concurrency',
  '8',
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
  winding_down: '收尾中：正在审的审完就停',
  ended: '已停下，正在整理结果',
  paused: '已暂停',
  finished: '已跑完',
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
  const ran = await bench($, ['status', RUN])
  if (ran.exitCode !== 0) throw new Error(ran.stderr.trim().slice(-200))
  return JSON.parse(ran.stdout) as Status
}

async function refresh($: Engine) {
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
    void $.ui.open({ id: PANE, title: TITLE })
    void refresh($)
    $.clock.every(5000, () => void refresh($))

    return next(e)
  })

  on('command.run', { command: 'pure-audit' }, async $ => {
    await $.ui.open({ id: PANE, title: TITLE })

    return { text: '进度面板已打开。' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button, Progress } = $.ui.resolve(e)
    const { status: now, busy, error } = await read($, view)

    if (now === null) {
      return (
        <Box flexDirection="column">
          <Text dimColor>正在读取状态…</Text>
          {error !== '' && <Text color="red">{error}</Text>}
        </Box>
      )
    }

    const total = now.total ?? 0
    const done = now.done ?? 0
    const live = now.state === 'running' || now.state === 'winding_down'
    const canStart = now.state === 'absent' || now.state === 'paused'
    const open = (now.batches ?? []).filter(b => !b.closed && b.total > 0)

    return (
      <Box flexDirection="column" gap={1}>
        <Box flexDirection="column">
          <Text bold>{now.name}</Text>
          <Text>{busy !== '' ? busy : STATE[now.state]}</Text>
        </Box>

        {now.state !== 'absent' && (
          <Box flexDirection="column">
            <Progress
              label="已有结论"
              value={done}
              max={Math.max(1, total)}
              valueText={`${done} / ${total}`}
            />
            <Text dimColor>
              已用 {clock(now.seconds ?? 0)}
              {(now.unaudited ?? 0) > 0 ? `，${now.unaudited} 条没审出结论` : ''}
            </Text>
          </Box>
        )}

        <Box flexDirection="row" gap={1}>
          {canStart && busy === '' && (
            <Button
              key="start"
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
          {now.state === 'running' && busy === '' && (
            <Button
              key="pause"
              onPress={() => command($, '正在请求收尾…', ['pause', RUN], 60_000)}
            >
              审完手上的再停
            </Button>
          )}
          {live && busy === '' && (
            <Button
              key="stop"
              onPress={() => command($, '正在停止…', ['stop', RUN], 300_000)}
            >
              立即停止
            </Button>
          )}
        </Box>

        {live && open.length > 0 && (
          <Box flexDirection="column">
            <Text dimColor>没跑完的批次</Text>
            {open.slice(0, 12).map(b => (
              <Text>
                {b.done}/{b.total} {b.batch}
              </Text>
            ))}
          </Box>
        )}

        {error !== '' && <Text color="red">{error}</Text>}
      </Box>
    )
  })
}
