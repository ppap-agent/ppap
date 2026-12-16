import {lazy, Suspense, useEffect, useState} from 'react'
import {iconCircleNotch, iconDownload, iconEye} from '../components/icons'
import {Icon} from '../components/ui/icon'
import type {components} from '../generated/openapi'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle} from '../components/ui/dialog'
import {ReadSkeleton} from '../components/read-skeleton'
import {precheckRating, visiblePrecheckNotes} from './precheck-notes'
import {precheckReportChapters} from './report-chapters'
import {host} from '../host'

const ReportReader = lazy(() => import('./report-reader').then(module => ({default: module.ReportReader})))

export type Precheck = components['schemas']['AuditTaskPrecheck']
type Task = components['schemas']['AuditTask']
type Progress = components['schemas']['PrecheckProgress']
export type PrecheckTarget = Pick<Task, 'id' | 'input_revision'> & Partial<Pick<Task, 'confirmation_basis_digest' | 'state'>>
export type PrecheckRead = {retryAttempt?: number; jobId?: string}
export type PrecheckAdapter = {
  read: (task: PrecheckTarget, signal: AbortSignal, options: PrecheckRead) => Promise<Precheck | Progress>
  report: (task: PrecheckTarget, signal: AbortSignal) => Promise<File | Progress>
}

type View = {
  key: string
  result?: Precheck
  progress?: Progress
  retryAttempt?: number
  error?: string
  refresh?: boolean
  offline?: boolean
  action?: number | 'download'
  pdf?: {url: string; name: string}
  preview?: {index: number; nonce: number}
}

const reasons: Record<NonNullable<Progress['error']>, string> = {
  resource_exhausted: '预检所需的计算资源不足，请稍后重试。',
  timeout: '检查文件用时过长，预检已停止。',
  worker_lost: '预检意外中断，文件仍保留。',
  checker_failed: '检查程序异常，未能完成预检。',
  source_unavailable: '无法读取原件，请核对原件是否可用。',
}

function readFailure(error: unknown, report: boolean) {
  const status = (error as {status?: number})?.status
  if (status === 409) return {error: '文件或审核依据已更新，请读取当前任务。', refresh: true}
  if (status === 401) return {error: '登录已失效，请重新登录。'}
  if (status === 403) return {error: '当前账号无权读取这份预检。'}
  if (!navigator.onLine) return {error: '网络已断开，联网后会重新读取预检。', offline: true}
  const subject = report ? '预检报告' : '预检进度'
  if ((error instanceof Error && error.name === 'TimeoutError') || status === 504) return {error: `读取${subject}超时，请重新读取。`}
  if (!status && error instanceof TypeError) return {error: `网络连接异常，未能读取${subject}。`}
  return {error: `${subject}暂时无法读取，请稍后重试。`}
}

function download(pdf: NonNullable<View['pdf']>) {
  const link = document.createElement('a')
  link.href = pdf.url; link.download = pdf.name; link.click()
}

/** One in-flight read for the visible revision. History waits until a person requests the frozen PDF. */
export function usePrecheck(adapter: PrecheckAdapter | undefined, task: PrecheckTarget | null | undefined, mode: 'task' | 'history' = 'task') {
  const [stored, set] = useState<View>()
  const history = mode === 'history'
  const key = adapter && task ? JSON.stringify([task.id, task.input_revision, task.confirmation_basis_digest, task.state]) : ''
  const view = stored?.key === key ? stored : undefined
  const {progress, action, error, pdf, preview} = view ?? {}
  const result = view?.result ?? null
  const failed = progress?.state === 'failed'
  const busy = Boolean(key && (!history || action != null) && (!result || action != null) && !error && !failed)

  useEffect(() => () => {if (pdf) URL.revokeObjectURL(pdf.url)}, [pdf])
  useEffect(() => {
    if (stored && !view) set(undefined)
    if (!adapter || !key || !task) return
    if (view?.offline) {
      const online = () => set({key, action})
      window.addEventListener('online', online)
      return () => window.removeEventListener('online', online)
    }
    if (!busy) return
    const controller = new AbortController()
    const {signal} = controller
    let reading = false
    const read = async () => {
      if (reading || document.hidden) return
      reading = true
      try {
        // Another tab can have changed a draft since the preview. Reauthorize the same
        // revision and reuse the PDF only if its full precheck is still current.
        const reply = result && !pdf
          ? await adapter.report(task, signal)
          : await adapter.read(task, signal, {retryAttempt: view?.retryAttempt, jobId: progress?.job_id})
        if (signal.aborted) return
        if ('state' in reply) {
          // A PDF request may also observe a pending job. Don't keep an obsolete result actionable.
          set({key, progress: reply, action})
        } else if (reply instanceof File) {
          present({url: URL.createObjectURL(reply), name: reply.name}, action)
        } else if (pdf && JSON.stringify(reply) === JSON.stringify(result)) {
          present(pdf, action)
        } else set({key, result: reply, action})
      } catch (failure) {
        if (signal.aborted) return
        const issue = readFailure(failure, Boolean(result))
        set({key, ...issue, result: issue.refresh || pdf ? undefined : result ?? undefined, action})
      }
    }
    const timer = progress ? setTimeout(read, 2000) : undefined
    if (!progress) void read()
    document.addEventListener('visibilitychange', read)
    return () => {controller.abort(); clearTimeout(timer); document.removeEventListener('visibilitychange', read)}
  }, [adapter, key, view, busy]) // The key binds task identity, input revision, rule basis and phase.

  function present(file: NonNullable<View['pdf']>, next: View['action']) {
    set({key, result: result ?? undefined, pdf: file, preview: typeof next === 'number' ? {index: next, nonce: Date.now()} : undefined})
    if (next === 'download') download(file)
  }

  function show(next: NonNullable<View['action']>) {
    if (pdf && (history || task?.state === 'completed')) present(pdf, next)
    else set({key, action: next, result: result ?? undefined, pdf})
  }
  return {
    result, progress, busy, pdf, preview, show,
    close: () => {if (view) set({...view, preview: undefined})},
    error: failed ? reasons[progress.error ?? 'checker_failed'] : error,
    refresh: view?.refresh,
    retry: () => set({key, action, retryAttempt: failed ? progress.attempt : undefined, result: result ?? undefined}),
  }
}

type Reading = ReturnType<typeof usePrecheck>

export function PrecheckStatus({reading, onRefresh}: {reading: Reading; onRefresh?: () => void}) {
  const {busy, progress, error, refresh, retry, result} = reading
  if (error) return <div role="alert" className="flex flex-wrap items-center gap-2 text-sm">
    <span className="text-destructive">{error}</span>
    <Button size="sm" variant="outline" onClick={refresh && onRefresh ? onRefresh : retry}>{refresh && onRefresh ? '读取当前任务' : progress?.state === 'failed' ? '重新预检' : result ? '重新读取报告' : '重新读取预检'}</Button>
  </div>
  if (!busy) return null
  const status = result ? '正在读取预检报告…' : !progress ? '正在读取预检进度…' : progress.state === 'queued' ? '预检排队中' :
    progress.total > 0 ? `预检中，已处理 ${progress.completed} / ${progress.total} 份送审文件` : '正在汇总预检结果'
  return <p role="status" className="text-sm text-muted-foreground">{status}{progress && '。可离开此页，稍后打开同一任务查看。'}</p>
}

/** What the precheck found for one file, under its name in the matching list. */
export function PrecheckNotes({result, fileVersionId}: {result: Precheck | null; fileVersionId: string}) {
  if (!result) return null
  // A warning never holds the start; a block is file-level and holds it until the file is removed.
  const items = visiblePrecheckNotes(result, fileVersionId)
  const deferred = result.files.find(row => row.file_version_id === fileVersionId)?.criteria?.filter(item => item.unread).length ?? 0
  return <>{items.length > 0 && <ul aria-label="预检发现" className="space-y-1.5 text-xs">{items.map(item => <li key={item.number} className="flex items-start gap-2"><Badge variant={item.level === 'block' ? 'destructive' : 'warning'}>{item.level === 'block' ? '阻断' : item.scope === 'content' ? '预审提示' : '文件提示'}</Badge><span className="min-w-0 leading-5"><span className="font-medium">{item.code} {item.title}</span>：{item.problem}<span className="text-muted-foreground"> 整改：{item.action}</span></span></li>)}</ul>}
    {deferred > 0 && <p className="text-xs text-muted-foreground">{deferred} 条待正式审核核实</p>}
  </>
}

/** Preview and download the free precheck report shown on this task. */
export function PrecheckReport({reading}: {reading: Reading}) {
  const {result, pdf, preview: target, busy, show, close} = reading
  if (!result) return null
  const conclusion = precheckRating(result)
  // A card after the file sections: the conclusion with preview and download, then the chapters, each opening the reader at its page.
  return <section aria-label="预检报告" className="space-y-3 rounded-lg bg-card p-4">
    <div className="flex flex-wrap items-center justify-between gap-3"><h2 className={`text-sm font-semibold ${result.conclusion === 'fail' ? 'text-destructive' : ''}`}>预检报告 · {conclusion}</h2>
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" size="sm" disabled={busy} onClick={() => show(0)}>{busy ? <Icon icon={iconCircleNotch} className="animate-spin motion-reduce:animate-none"/> : <Icon icon={iconEye}/>}预览预检报告</Button>
        {host.browserDownload && <Button variant="outline" size="sm" disabled={busy} onClick={() => show('download')}><Icon icon={iconDownload}/>下载预检报告(PDF)</Button>}
      </div></div>
    {result.unreviewed > 0 && <p className="text-xs text-muted-foreground">待正式审核核实 {result.unreviewed} 条</p>}
    <ol aria-label="预检报告目录" className="flex flex-wrap gap-1.5">{precheckReportChapters.map((title, index) => <li key={title} className="min-w-0"><button type="button" disabled={busy} title={title} className="max-w-full whitespace-normal [overflow-wrap:anywhere] rounded-md border bg-header px-2 py-1 text-xs text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-ring disabled:opacity-60" onClick={() => show(index)}>{title}</button></li>)}</ol>
    <PrecheckStatus reading={reading}/>
    <p className="text-xs text-muted-foreground">预览和下载不会开始审核，也不收费。</p>
    <Dialog open={Boolean(target && pdf)} onOpenChange={value => {if (!value) close()}}>
      <DialogContent className="flex h-[88dvh] flex-col overflow-hidden sm:max-w-6xl">
        <DialogHeader><DialogTitle>{pdf?.name || '预检报告.pdf'}</DialogTitle><DialogDescription>预检报告 · 生成时间 {result.generated_at} · {conclusion}</DialogDescription></DialogHeader>
        <div className="min-h-0 flex-1 overflow-hidden rounded-sm border">{pdf && <Suspense fallback={<ReadSkeleton label="正在加载报告阅读器…" kind="document"/>}><ReportReader url={pdf.url} name={pdf.name} kind="预检报告" target={target}/></Suspense>}</div>
      </DialogContent>
    </Dialog>
  </section>
}
