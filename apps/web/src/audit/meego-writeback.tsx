import {useCallback, useEffect, useRef, useState} from 'react'
import {request} from '../api'
import {Button} from '../components/ui/button'

type Receipt = {
  round_id: string
  can_write: boolean
  node_pending?: boolean
  work_item_url: string
  comment: 'present' | 'not_observed' | 'unknown'
  field: 'matches' | 'different_or_empty' | 'not_configured' | 'unknown'
  reports: {state: 'observed' | 'legacy_unattributed' | 'not_configured' | 'unknown'; found: number | null; total: number}
}
const comment = {present: '已读到本轮评论', not_observed: '暂未看到本轮评论', unknown: '暂无法核对评论'}
const field = {matches: '当前字段与本轮结论一致', different_or_empty: '当前字段为空或与本轮不同', not_configured: '未配置结论选项', unknown: '暂无法核对结论字段'}
type WriteReply = {round_id: string; state: 'written' | 'already_written'; node: string}

export function MeegoWriteback({roundId}: {roundId: string}) {
  const [receipt, setReceipt] = useState<Receipt>()
  const [notice, setNotice] = useState('')
  const [reading, setReading] = useState(false)
  const [sending, setSending] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const busyRef = useRef(false)
  const epoch = useRef(0)
  const path = `/integrations/meego/rounds/${encodeURIComponent(roundId)}/web-writeback`
  const read = useCallback(async (signal?: AbortSignal) => {
    const seq = ++epoch.current
    setReading(true)
    try {
      const result = await request<Receipt>(path, 'GET', undefined, signal)
      if (epoch.current !== seq || signal?.aborted) return
      if (result.round_id !== roundId) throw new Error('wrong round')
      setReceipt(result)
      setUnknown(false)
    } catch {
      if (epoch.current === seq && !signal?.aborted) {
        setReceipt(undefined)
        setUnknown(true)
      }
    } finally {
      if (epoch.current === seq && !signal?.aborted) setReading(false)
    }
  }, [path, roundId])
  useEffect(() => {
    const abort = new AbortController()
    void read(abort.signal)
    return () => {epoch.current++; abort.abort()}
  }, [read])

  async function write() {
    if (busyRef.current || reading || receipt?.round_id !== roundId || !receipt.can_write) return
    busyRef.current = true
    setSending(true); setNotice('')
    const seq = epoch.current
    try {
      const result = await request<WriteReply>(path, 'POST', {})
      if (epoch.current === seq) setNotice(result.round_id === roundId && (result.state === 'written' || result.state === 'already_written')
        ? result.node === 'completed' ? '已核实本轮评论，飞书流程节点已完成。' : '已核实本轮评论。其他结果见下方读回。'
        : '未取得本轮写回回执，正在核对。')
    } catch {
      if (epoch.current === seq) setNotice('写回结果未确认，正在读取本轮状态，不会自动重发。')
    } finally {
      if (epoch.current === seq) await read()
      busyRef.current = false
      setSending(false)
    }
  }

  const current = receipt?.round_id === roundId ? receipt : undefined
  const reports = current?.reports
  const complete = current?.comment === 'present' && (current.field === 'matches' || current.field === 'not_configured')
    && (reports?.state === 'not_configured' || reports?.state === 'observed' && reports.found === reports.total)
  const readbackUncertain = current?.comment === 'unknown' || current?.field === 'unknown' || reports?.state === 'unknown'
  return <section aria-label="飞书工作项写回" className="min-w-0 space-y-2 rounded-lg border bg-card p-3">
    <div className="flex flex-wrap items-center justify-between gap-2"><h2 className="text-sm font-semibold">飞书工作项写回</h2>
      <div className="flex flex-wrap items-center gap-2">
        {current?.can_write && (!complete || current.node_pending) && <Button size="sm" disabled={sending || reading || readbackUncertain} onClick={() => void write()}>{sending ? '正在写回…' : complete && current.node_pending ? '补齐飞书节点' : '写回此轮结果'}</Button>}
        <Button size="sm" variant="outline" disabled={reading || sending} onClick={() => void read()}>核对回执</Button>
        {current?.work_item_url && <a href={current.work_item_url} className="text-sm underline">返回飞书工作项</a>}
      </div>
    </div>
    {notice && <p role="status" className="text-sm">{notice}</p>}
    {reading ? <p role="status" className="text-sm text-muted-foreground">正在核对本轮回执…</p> : unknown ? <p className="text-sm text-muted-foreground">暂无法核对写回。请确认工作项权限或重新读取。</p> : current && reports && <ul className="grid gap-1 text-sm text-muted-foreground sm:grid-cols-3">
      <li>评论：{comment[current.comment]}</li>
      <li>结论字段：{field[current.field]}</li>
      <li>报告：{reports.state === 'observed' ? `已按轮次确认 ${reports.found}/${reports.total} 份`
        : reports.state === 'legacy_unattributed' ? `已确认 ${reports.found}/${reports.total} 份；另有旧附件无法确认轮次`
        : reports.state === 'not_configured' ? '未配置报告字段' : '暂无法核对报告'}</li>
    </ul>}
  </section>
}
