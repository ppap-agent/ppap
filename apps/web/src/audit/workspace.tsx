// Stitch: projects/13261964020862199279/screens/fae9ff65452e4d899ded37b452347e17
import {useContext, useEffect, useId, useRef, useState} from 'react'
import {createPortal} from 'react-dom'
import {iconAnglesLeft, iconAnglesRight, iconArrowsRotate, iconArrowTrendDown, iconArrowTrendUp, iconFileLines, iconTableList, iconChevronLeft} from '../components/icons'
import {Icon} from '../components/ui/icon'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Button} from '../components/ui/button'
import {Badge} from '../components/ui/badge'
import {auditAddressChanged, readAuditRoute, taskAddress, writeAuditAddress} from './routes'
import {filterChecks, reviewed as hasReview, reviewable} from './review-navigation'
import {pairReauditTargets, reconciliationKeys, reconciliationLabel, type ReconciliationFilter} from './round-diff'
import {Progress} from '../components/ui/progress'
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '../components/ui/table'
import {CompletionNotification, type AuditNotificationAdapter} from './completion-notification'
import {Item, ItemContent, ItemDescription, ItemGroup} from '../components/ui/item'
import {FileName} from '../journey/file-name'
import {Tooltip, TooltipContent, TooltipTrigger} from '../components/ui/tooltip'
import {clauseObservation, pendingCount, pendingNote, resultConsistencyError, taskProgressError, taskReportItems, taskResultCounts} from './result-projection'
import {AuditReports} from './reports'
import {AuditReviewContent, type OriginalRenderer} from './review-content'
import type {AuditReportAdapter} from './report-contract'
import type {SavePackageReport} from './report-actions'
import type {AuditSharingAdapter} from './sharing-contract'
import {AuditTaskEstimate} from './task-estimate'
import {SupportEntryContext} from './support'
import {hasExecutionError, subjectLabel, summarizeTask, taskSubject} from './task-summary'
import {displayTime} from '../helpers'
import {FactQuestions} from './fact-questions'
import {factMachineFindings} from './fact-answers-contract'
import {checkStatusLabel, conclusionLabel, effectiveOutcome, executionLabel, fileReportLabel, noConclusionLabel, resultLabel, resultTone, uncoveredLabel, type ResultTone} from './status-labels'
import {deepReviewNotice} from './deep-mode'
import {AuditBasis} from './audit-basis'
import {RoundSignoffStrip, useRoundSignoff} from './signoff'
import {factLockOf, reviewLockOf} from './signoff-contract'
import {RunFinished, RunStatus} from './run-status'
import {LiveProgress} from './live-progress'
import type {LiveSteps} from './live-steps'

type Task = components['schemas']['AuditTask']
type Round = components['schemas']['Round']

export function AuditExcludedFiles({files}: {files: Task['files']}) {
  return <div className="space-y-5">{(['unselected', 'removed'] as const).map(selection => {
    const rows = files.filter(row => row.selection === selection)
    const title = selection === 'unselected' ? '未选择文件' : '已移除文件'
    return rows.length > 0 && <section key={selection} aria-label={title} className="space-y-2 border-t pt-4"><h2 className="text-sm font-semibold">{title}</h2><ItemGroup>{rows.map(row => <Item role="listitem" key={row.file.id} size="xs"><ItemContent className="min-w-0"><FileName name={row.file.original_filename}/><ItemDescription>{selection === 'unselected' ? '本次未选择，不进入审核' : row.removal_reason || '移除原因未提供'}</ItemDescription></ItemContent></Item>)}</ItemGroup></section>
  })}</div>
}

/** Reads the original Round of a re-audit, for showing which files changed. */
export type ReadRound = (id: string, signal: AbortSignal) => Promise<components['schemas']['Round']>

export function AuditWorkspace({task, busy, readError, onReadSupport, onRead, onChange, renderOriginal, reportAdapter, notificationAdapter, onReportChange, onPackageReport, onReportView, sharingAdapter, onEditDisplay, headerActions, headerTitle, onReaudit, readRound, onFileOpen, live = false, steps}: {live?: boolean; steps?: LiveSteps; onFileOpen?: (open: boolean) => void; task: Task; busy: boolean; readError: string; onReadSupport: () => void; onRead: () => void; onChange: (task: Task) => void; renderOriginal?: OriginalRenderer; reportAdapter: AuditReportAdapter; notificationAdapter?: AuditNotificationAdapter; onReportChange: (task: Task) => void; onPackageReport: SavePackageReport; onReportView: (open: boolean) => void; sharingAdapter: AuditSharingAdapter; onEditDisplay?: (file: components['schemas']['AuditTaskFile']) => void; headerTitle?: HTMLElement | null; headerActions?: HTMLElement | null; onReaudit?: () => void; readRound?: ReadRound}) {
  const openSupport = useContext(SupportEntryContext)
  const queue = task.files.filter(row => row.selection === 'selected')
  const fileLabels = new Map(queue.map(row => {
    const name = row.file.original_filename
    const duplicate = task.files.some(other => other !== row && other.file.original_filename === name)
    return [row.file.id, duplicate ? `${name} · 文件清单第 ${task.files.indexOf(row) + 1} 份` : name]
  }))
  const fileLabel = (row: Task['files'][number]) => fileLabels.get(row.file.id) ?? row.file.original_filename
  const progressIssue = taskProgressError(task)
  const executionFailed = hasExecutionError(summarizeTask(task))
  const targets = queue.filter(row => row.match?.state !== 'reference'), references = queue.filter(row => row.match?.state === 'reference')
  // The ready reports the report page lists and can select together: the package report and each file's.
  const counts = taskResultCounts(task), readyReports = taskReportItems(task).filter(item => item.ready).length
  const [selected, setSelected] = useState(() => new URL(location.href).searchParams.get('file') || '')
  const [report, setReport] = useState<string | null>(() => new URL(location.href).searchParams.get('report'))
  const overviewRef = useRef<HTMLElement>(null)
  const summaryButtons = useRef(new Map<string, HTMLButtonElement>())
  const returnSummary = useRef('')
  const returnTarget = useRef<HTMLElement | null>(null)
  useEffect(() => {
    if (selected || report !== null) return
    if (returnSummary.current) {
      summaryButtons.current.get(returnSummary.current)?.focus()
      returnSummary.current = ''
    }
    const target = returnTarget.current
    if (target && overviewRef.current?.contains(target)) {
      target.focus({preventScroll: true})
      target.scrollIntoView({block: 'nearest'})
    }
    returnTarget.current = null
  }, [selected, report])
  const [previousFiles, setPreviousFiles] = useState<NonNullable<Round['read_view']>['files']>([])
  // Where the round's signoff stands; while it is signed, reviews are corrected only after its signer withdraws it.
  // Signing also waits for the package report, which is made and finished without changing the task's state.
  const signoff = useRoundSignoff(task.round_id, `${task.state}:${task.package_report?.report_id ?? ''}:${task.package_report?.state ?? ''}`)
  // A re-audit is read against the round it follows; without that read the page just omits the comparison.
  useEffect(() => {
    setPreviousFiles([])
    if (!task.predecessor_id || !readRound) return
    const controller = new AbortController()
    void readRound(task.predecessor_id, controller.signal).then(round => {if (!controller.signal.aborted) setPreviousFiles(round.read_view?.files ?? [])}).catch(() => {if (!controller.signal.aborted) setPreviousFiles([])})
    return () => controller.abort()
  }, [task.predecessor_id, readRound])
  useEffect(() => {
    const restore = () => {
      const url = new URL(location.href), route = readAuditRoute(url)
      if (route.surface !== 'audit' || route.taskId !== task.id) return
      const params = url.searchParams
      setSelected(params.get('file') || '')
      setReport(params.get('report'))
    }
    window.addEventListener('popstate', restore)
    window.addEventListener(auditAddressChanged, restore)
    return () => {window.removeEventListener('popstate', restore); window.removeEventListener(auditAddressChanged, restore)}
  }, [task.id, task.files])
  function chooseFile(id: string) {
    setSelected(id)
    const url = new URL(location.href), before = url.search
    if (id) url.searchParams.set('file', id); else url.searchParams.delete('file')
    url.searchParams.delete('clause'); url.searchParams.delete('focus'); url.searchParams.delete('checkFilter')
    if (url.search !== before) writeAuditAddress(url, 'push')
  }
  function showReport(id: string | null) {
    setReport(id); onReportView(id !== null)
    const url = new URL(location.href)
    if (id !== null) url.searchParams.set('report', id); else url.searchParams.delete('report')
    if (id === null) url.searchParams.delete('packageRequest')
    writeAuditAddress(url)
    if (window.parent !== window) window.parent.postMessage({type: 'ppap-audit-task', task: task.id, report: id, packageRequest: url.searchParams.get('packageRequest')}, location.origin)
  }
  /** This page with a report open, as a link to it. */
  const reportAddress = (id: string) => {const url = new URL(location.href); url.searchParams.set('report', id); return url.pathname + url.search}
  const file = selected ? queue.find(row => row.file.id === selected) : undefined
  useEffect(() => {onFileOpen?.(Boolean(file)); return () => onFileOpen?.(false)}, [Boolean(file)])
  // The overview leads with what is still running and which finished items need a person.
  const itemsTotal = targets.reduce((sum, row) => sum + (row.audit?.progress.total ?? 0), 0)
  const severity = (check: NonNullable<Task['files'][number]['audit']>['checks'][number]) => effectiveOutcome(check) === 'NG' ? 0 : effectiveOutcome(check) === 'ERR' ? 1 : check.coverage !== 'executed' ? 3 : 2
  const issues = targets.flatMap(row => resultConsistencyError(task, row) ? [] : filterChecks(row.audit?.checks || [], '', 'attention').filter(check => ['completed', 'failed'].includes(check.execution)).map(check => ({row, check}))).sort((a, b) => severity(a.check) - severity(b.check))
  const issueGroups = issues.reduce<{row: (typeof issues)[number]['row']; items: (typeof issues)[number]['check'][]}[]>((groups, {row, check}) => {
    const group = groups.find(item => item.row.file.id === row.file.id)
    if (group) group.items.push(check); else groups.push({row, items: [check]})
    return groups
  }, [])
  function openIssue(fileId: string, clauseId: string, filter = 'attention') {
    setSelected(fileId)
    const url = new URL(location.href)
    url.searchParams.set('file', fileId); url.searchParams.set('clause', clauseId); url.searchParams.delete('focus'); url.searchParams.set('checkFilter', filter)
    writeAuditAddress(url, 'push')
  }
  /** An overview count leads to the first file holding that kind of change, with the matching filter applied. */
  function openReconciled(fileId: string, checkFilter?: ReconciliationFilter) {
    if (document.activeElement instanceof HTMLElement) returnTarget.current = document.activeElement
    setSelected(fileId)
    const url = new URL(location.href)
    url.searchParams.set('file', fileId); url.searchParams.delete('clause'); url.searchParams.delete('focus')
    if (checkFilter) url.searchParams.set('checkFilter', checkFilter); else url.searchParams.delete('checkFilter')
    writeAuditAddress(url, 'push')
  }
  const running = task.state !== 'completed' && !progressIssue && itemsTotal > 0
  const reconciliation = task.predecessor_id && previousFiles.length > 0 ? pairReauditTargets(targets, previousFiles, row => Boolean(resultConsistencyError(task, row))) : null
  const selectedPair = reconciliation?.pairs.find(pair => pair.file === file)
  const previousFile = selectedPair?.diff ? selectedPair.previous : null
  const previousOnlyId = useId()
  const runFile = task.run?.file_version_id ? targets.find(row => row.file.id === task.run?.file_version_id) : undefined
  // A stage can have several files in flight. Count only those with a confirmed stage result.
  const completedInStage = targets.filter(row => row.run_state === (task.run?.stage === 'prepare' ? 'prepared' : 'done')).length
  const [justFinished, setJustFinished] = useState(false)
  const wasRunning = useRef(running)
  useEffect(() => {
    const finished = wasRunning.current && !running && task.state === 'completed' && !executionFailed
    wasRunning.current = running
    if (!finished) return
    setJustFinished(true)
    const timer = window.setTimeout(() => setJustFinished(false), 1200)
    return () => window.clearTimeout(timer)
  }, [running, task.state, executionFailed])
  const firstIssue = useRef<HTMLButtonElement>(null)
  const overview = <section ref={overviewRef} hidden={Boolean(file)} aria-label="全部文件概览" className="min-w-0 space-y-4 p-4 [overflow-wrap:anywhere]">
    {justFinished ? <RunFinished/> : running && (task.run?.stage === 'summary'
      ? <section aria-label="审核进度" className="rounded-lg bg-card p-4"><p role="status">正在汇总审核结果…</p></section>
      : runFile && task.run?.file_version_id && task.run.total
      ? <RunStatus run={{...task.run, file_version_id: task.run.file_version_id, total: task.run.total}} completed={completedInStage} deep={task.deep_mode} name={runFile.file.original_filename} steps={live ? steps : undefined}/>
      : <section aria-label="审核进度" className="rounded-lg bg-card p-4"><LiveProgress label={task.deep_mode ? '正在深度审核' : '正在审核'} since={task.round_started_at} live={live}/></section>)}
    {!running && reconciliation?.pairs.length ? <section aria-label="与上次审核对比" className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5 rounded-lg border bg-card px-4 py-3 text-sm">
      <h2 className="font-medium">与上次审核对比</h2>
      {reconciliationKeys.map(key => reconciliation[key] > 0 && reconciliation.first[key] ? <Button key={key} variant="outline" size="xs" onClick={() => openReconciled(reconciliation.first[key]!, key)}>{key === 'resolved' && <Icon icon={iconArrowTrendDown} aria-hidden="true"/>}{key === 'added' && <Icon icon={iconArrowTrendUp} aria-hidden="true"/>}<span className={`tabular-nums ${key === 'resolved' ? 'text-success' : key === 'ruleChanged' ? 'text-muted-foreground' : 'text-destructive'}`}>{reconciliationLabel[key]} {reconciliation[key]}</span></Button> : <span key={key} className="text-xs tabular-nums text-muted-foreground">{reconciliationLabel[key]} {reconciliation[key]}</span>)}
      {reconciliation.first.previousOnly && <Button variant="outline" size="xs" aria-label="本轮未覆盖的上轮条款" aria-describedby={previousOnlyId} onClick={() => openReconciled(reconciliation.first.previousOnly!)}>
        本轮未覆盖的上轮条款 <span id={previousOnlyId} className="tabular-nums">{reconciliation.previousOnly}</span>
      </Button>}
      {reconciliation.newFiles.length > 0 ? <Button variant="outline" size="xs" onClick={() => openReconciled(reconciliation.newFiles[0].file.id)}><span className="tabular-nums">新增文件 {reconciliation.newFiles.length}</span></Button> : <span className="text-xs tabular-nums text-muted-foreground">新增文件 0</span>}
    </section> : null}
    {issues.length > 0 && <Button variant="link" size="sm" onClick={() => firstIssue.current?.focus()}>跳至需关注项（{issues.length}）</Button>}
    {task.state === 'completed' && task.round_id && <FactQuestions key={`facts:${task.round_id}`} editable={task.can_review ?? task.creator.mine} lock={factLockOf(signoff.value)} onAnswered={onRead} roundId={task.round_id} files={queue.map(row => row.file)} fileLabels={fileLabels} findings={queue.flatMap(row => factMachineFindings(row.audit?.checks))}/>}
    {issues.length > 0 && <div className="space-y-4">{issueGroups.map(group => <section key={group.row.file.id} aria-label={fileLabel(group.row)} className="shrink-0 overflow-hidden rounded-lg border bg-card"><div className="px-4 py-3"><h2 className="min-w-0 font-medium"><FileName name={fileLabel(group.row)}/></h2></div>
        <Table stack aria-label={`${fileLabel(group.row)} 需关注项`}><TableHeader variant="muted"><TableRow><TableHead className="w-24">结果</TableHead><TableHead className="w-20">条款</TableHead><TableHead>审核项</TableHead></TableRow></TableHeader><TableBody>{group.items.map(check => {
          const clauses = group.row.audit?.checks ?? []
          const clauseIndex = clauses.indexOf(check)
          const clauseNo = clauseIndex < 0 ? '—' : `第 ${clauseIndex + 1} 条`
          const clauseName = check.rule_item.category || clauseNo
          const openRow = (target: HTMLElement | null) => {
            returnTarget.current = target
            openIssue(group.row.file.id, check.rule_item.id)
          }
          return <TableRow key={check.rule_item.id} className="cursor-pointer" onClick={event => {if (!(event.target instanceof Element && event.target.closest('button'))) openRow(event.currentTarget.querySelector('button'))}}><TableCell className="align-top"><Badge shape="square" variant={effectiveOutcome(check) === 'NG' ? 'destructive' : 'warning'}>{checkStatusLabel(check)}</Badge></TableCell><TableCell label="条款" className="align-top"><span className="tabular-nums text-muted-foreground">{clauseNo}</span></TableCell><TableCell className="whitespace-normal align-top">{/* The row is a mouse target; this button is the keyboard and screen-reader entry. */}<Button variant="link" size="inline" className="h-auto min-h-8 max-w-full justify-start text-left whitespace-normal [overflow-wrap:anywhere]" ref={check === issues[0].check ? firstIssue : undefined} onClick={event => openRow(event.currentTarget)}>{clauseName}</Button>
            <p className="mt-1 whitespace-pre-wrap leading-relaxed [overflow-wrap:anywhere]">{check.confirmation?.status !== 'UNABLE' && check.confirmation?.suggestions || clauseObservation(check)}</p>
          </TableCell></TableRow>
        })}</TableBody></Table></section>)}
    </div>}
    {!running && issues.length === 0 && <p className="text-sm text-muted-foreground">{task.state === 'completed' && !executionFailed && !progressIssue ? '没有需关注的审核项。从文件列表查看逐项结果和依据。' : '从文件列表查看各文件的状态。'}</p>}
    {Boolean(task.predecessor_id || task.successor_tasks?.length) && <div className="flex flex-wrap items-center gap-3">{task.predecessor_id && <Button variant="link" asChild><a href={task.predecessor_task_id ? taskAddress(task.predecessor_task_id) : `/?round=${encodeURIComponent(task.predecessor_id)}`}>查看前次审核与人工记录</a></Button>}{task.successor_tasks?.map(next => <Button key={next.id} variant="link" asChild><a href={taskAddress(next.id)}>关联重审 {next.number}</a></Button>)}</div>}
  </section>
  // Each card names its customer and rule, as in the task's file list.
  // A file's standing counts clauses settled by confirmed original facts; reports keep the machine conclusion.
  const fileConclusion = (audit: NonNullable<Task['files'][number]['audit']>) => audit.confirmed_conclusion ?? audit.conclusion
  const stateTone = (row: Task['files'][number], invalid: unknown): ResultTone | 'info' => row.match?.state === 'reference' ? 'outline' : invalid ? 'warning' : !row.audit ? 'outline' : row.audit.execution === 'review_failed' ? 'destructive' : row.audit.execution !== 'completed' ? 'info' : fileConclusion(row.audit) ? resultTone(fileConclusion(row.audit)) : 'warning'
  const queueStatusLabel = (state: string) => state === '等待读取结果' ? '待读取' : state
  // While the round runs, a file's place in it: the stage and the file under way are named once, in the status line.
  const runLabel = {pending: '待处理', prepared: '已准备', processing: '处理中', done: '已完成'} as const
  const runTone = {pending: 'outline', prepared: 'outline', processing: 'info', done: 'success'} as const
  const toneRail: Record<ResultTone | 'info', string> = {destructive: 'bg-destructive', warning: 'bg-warning', success: 'bg-success', info: 'bg-info', outline: 'bg-border'}
  // One secondary line: the exception, otherwise the work still open on this file.
  const queueNote = (row: Task['files'][number], invalid: unknown) => {
    const partial = row.audit?.execution === 'review_failed' && !invalid && row.audit.counts.ng_count ? `已发现 ${row.audit.counts.ng_count} 项不符合，审核未完成` : null
    const notice = [partial, deepReviewNotice(row.deep_review, row.audit?.checks)].filter(Boolean).join('。')
    if (notice) return {text: notice, className: 'text-xs text-warning'}
    if (!row.audit || invalid) return null
    if (row.audit.execution !== 'completed') return {text: `已结束 ${row.audit.progress.completed}/${row.audit.progress.total} 项`, className: 'text-xs tabular-nums text-muted-foreground'}
    // What still needs a person is the server's standing, the same the Feishu Project tab counts; review progress follows.
    // 待审核 clauses are named once, beside the file label; 待处理 counts the rest that need a person.
    const waiting = pendingNote(row.audit)
    const pending = row.audit.checks.filter(check => check.attention).length - (waiting ? pendingCount(row.audit) : 0)
    const open = row.audit.checks.filter(reviewable)
    const done = row.audit.checks.filter(hasReview).length
    const parts = [waiting, pending ? `待处理 ${pending}` : '', open.length ? `已复核 ${done}/${open.length}` : ''].filter(Boolean)
    return parts.length ? {text: parts.join(' · '), className: pending || waiting ? 'text-xs font-medium tabular-nums text-foreground' : 'text-xs tabular-nums text-muted-foreground'} : null
  }
  // Each queue button is named by its file; state, progress and report status describe it.
  const queueId = useId()
  const subject = subjectLabel(taskSubject(task))
  const fileGroups = [{title: '审核文件', rows: targets}, {title: '比对资料', rows: references}].filter(group => group.rows.length)
  const rowView = (row: typeof queue[number]) => {
    const invalid = resultConsistencyError(task, row)
    const state = row.match?.state === 'reference' ? '比对资料' : invalid ? '结果待确认' : row.audit ? row.audit.execution === 'completed' ? conclusionLabel[fileConclusion(row.audit) ?? ''] ?? noConclusionLabel : executionLabel[row.audit.execution] : '等待读取结果'
    const place = running && !invalid ? row.run_state : undefined
    const badge = place ? runLabel[place] : queueStatusLabel(state)
    const tone = place ? runTone[place] : stateTone(row, invalid)
    const note = place ? null : queueNote(row, invalid)
    return {invalid, state, place, badge, tone, note, statusId: `${queueId}-${row.file.id}`, current: file?.file.id === row.file.id}
  }
  // Leave all choices identifiable until the reader opts into a wider document.
  const [listFolded, setListFolded] = useState(false)
  const listNarrow = Boolean(file) && listFolded
  const fileStrip = <nav aria-label="文件队列" className="flex flex-col items-center gap-1.5 py-3">
    <Tooltip><TooltipTrigger asChild><Button variant={selected ? 'ghost' : 'soft'} size="icon-sm" aria-label="全部文件概览" aria-pressed={!selected} onClick={() => chooseFile('')}><Icon icon={iconTableList}/></Button></TooltipTrigger><TooltipContent side="right">全部文件概览</TooltipContent></Tooltip>
    <Tooltip><TooltipTrigger asChild><Button variant="quiet" size="icon-sm" className="mt-1" aria-label="展开文件列表" onClick={() => setListFolded(false)}><Icon icon={iconAnglesRight}/></Button></TooltipTrigger><TooltipContent side="right">展开文件列表</TooltipContent></Tooltip>
  </nav>
  const fileQueue = <div className="space-y-3 p-3"><div className="flex items-center justify-between gap-2 px-1"><h2 className="text-base font-semibold">文件列表</h2><div className="flex items-center gap-1"><Button variant={selected ? 'outline' : 'soft'} size="sm" aria-pressed={!selected} onClick={() => chooseFile('')}>全部文件概览</Button>{file && <Button variant="quiet" size="icon-sm" aria-label="收起文件列表" title="收起文件列表" onClick={() => setListFolded(true)}><Icon icon={iconAnglesLeft}/></Button>}</div></div><nav aria-label="文件队列">{fileGroups.map(group => <section key={group.title} className="min-w-0 space-y-2">{fileGroups.length > 1 && <h2 className="px-1 text-xs font-medium text-muted-foreground">{group.title}</h2>}<div className="grid gap-2">{group.rows.map(row => {
    const {invalid, state, place, badge, tone, note, statusId, current} = rowView(row)
    return <div key={row.file.id} className={`relative overflow-hidden rounded-md border transition-colors ${current ? 'border-primary bg-primary-soft' : 'bg-card hover:border-primary-line'}`}><span aria-hidden="true" className={`absolute inset-y-0 left-0 w-0.5 ${toneRail[tone]}`}/><span id={statusId} hidden>{place ? badge : <>{state}{row.audit && !invalid ? ` ${row.audit.progress.completed}/${row.audit.progress.total} 项 · ${fileReportLabel(row.audit)}` : ''}</>}</span><Button size="row" aria-pressed={current} aria-label={fileLabel(row)} aria-describedby={note ? `${statusId} ${statusId}-note` : statusId} variant="ghost" className="min-w-0" onClick={() => chooseFile(row.file.id)}><span className="grid min-w-0 flex-1 gap-1 pl-1"><span className="flex min-w-0 items-center justify-between gap-2"><FileName colored className="min-w-0 text-primary" name={fileLabel(row)}/><Badge shape="square" variant={tone} title={place || badge === state ? undefined : state}>{badge}</Badge></span>{note && <span id={`${statusId}-note`} className={note.className}>{note.text}</span>}</span></Button></div>
  })}</div></section>)}</nav><AuditExcludedFiles files={task.files}/>
    {!!task.excluded_transfers?.length && <section className="space-y-2 border-t pt-4"><h2 className="text-sm font-semibold">已排除的传输</h2>{task.excluded_transfers.map(row => <div key={row.request_id}><FileName name={row.name}/><p className="text-xs text-muted-foreground">{row.reason}</p></div>)}</section>}</div>
  const actions = <div hidden={report !== null}><div className="flex shrink-0 items-center gap-2">{onReaudit && task.state === "completed" && <Button variant="outline" onClick={onReaudit}>发起重审</Button>}<Button variant="outline" aria-label="审核报告" onClick={() => showReport('package')}><Icon icon={iconFileLines}/><span>审核报告</span>{readyReports > 0 && <span>({readyReports})</span>}</Button><Button variant="outline" size="icon" aria-label="读取审核结果" title="刷新审核结果" disabled={busy} onClick={onRead}><Icon icon={iconArrowsRotate} className={busy ? 'animate-spin motion-reduce:animate-none' : ''}/></Button>{task.notification_enabled !== undefined && notificationAdapter && task.creator.mine && <CompletionNotification compact task={task} adapter={notificationAdapter} onChange={preference => onChange({...task, notification_enabled: preference.enabled, notification_revision: preference.revision})}/>}</div></div>
  // The result counts of a finished task; on a page with the frame heading they sit beside the title in the top bar.
  function outcomeCount(outcome: 'NG' | 'PASS' | 'ERR' | 'UNABLE' | 'uncovered', count: number) {
    const label = outcome === 'uncovered' ? uncoveredLabel : resultLabel[outcome]
    if (!count) return outcome === 'PASS' || outcome === 'NG' ? <Badge shape="square" variant="outline">{label} 0</Badge> : null
    const filter = outcome === 'ERR' ? 'error' : outcome.toLowerCase()
    function jump() {
      for (const row of targets) {
        const first = row.audit?.checks.find(check => effectiveOutcome(check) === outcome)
        if (!first) continue
        returnSummary.current = outcome
        openIssue(row.file.id, first.rule_item.id, filter)
        break
      }
    }
    return <Badge shape="square" variant={outcome === 'NG' ? 'destructive' : outcome === 'PASS' ? 'success' : 'warning'} asChild>
      <button type="button" className="min-h-7 cursor-pointer underline-offset-4 hover:underline focus-visible:outline-ring" ref={node => {
        if (node) summaryButtons.current.set(outcome, node)
        else summaryButtons.current.delete(outcome)
      }} onClick={jump}>{label} {count}</button>
    </Badge>
  }
  const resultCounts = counts && <div className="flex flex-wrap items-center gap-1.5">
    <span className="text-xs text-muted-foreground">共 {counts.items} 项</span>
    {outcomeCount('NG', counts.ng_count)}
    {outcomeCount('ERR', counts.error_count)}
    {outcomeCount('UNABLE', counts.unknown_count)}
    {outcomeCount('uncovered', counts.not_covered_count)}
    {outcomeCount('PASS', counts.pass_count)}
  </div>
  return <section className="flex min-h-0 flex-1 flex-col max-xl:overflow-y-auto">
    {headerActions && createPortal(actions, headerActions)}
    {report !== null && <div className="min-h-0 flex-1 overflow-y-auto"><AuditReports headerActions={headerActions} task={task} initialReport={report} onChoose={showReport} onRead={onRead} busy={busy} readError={readError} onReadSupport={onReadSupport} adapter={reportAdapter} onChange={onReportChange} onPackageReport={onPackageReport} sharingAdapter={sharingAdapter}/></div>}
    <div hidden={report !== null} className="flex min-h-0 flex-1 flex-col max-xl:flex-none">{headerTitle ? report === null && createPortal(<div className="flex min-w-0 flex-wrap items-center justify-between gap-x-6 gap-y-1"><div className="min-w-0 space-y-1"><div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1"><h1 className={subject ? 'text-sm font-medium text-muted-foreground' : 'text-lg font-semibold'}>审核结果</h1>{subject && <><span aria-hidden="true" className="text-muted-foreground/60">/</span><p className="text-base font-semibold">{subject}</p></>}<Badge shape="square" variant={progressIssue ? 'warning' : task.state === 'completed' && executionFailed ? 'destructive' : task.state === 'completed' ? 'success' : 'info'}>{progressIssue ? '进度待确认' : task.state === 'completed' ? executionFailed ? '审核异常' : '审核完成' : '审核中'}</Badge><p role="status" className={task.state === 'completed' && !progressIssue ? 'sr-only' : 'text-xs text-muted-foreground'}>{progressIssue ? '任务进度待确认' : task.progress ? <>文件已结束 {task.progress.completed}/{task.progress.total}</> : null}</p></div><div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 text-xs tabular-nums text-muted-foreground"><span>{task.creator.mine ? '' : `${task.creator.name || '同事'} 发起 · `}共 {targets.length} 份 · {displayTime(task.created_at)}</span>{task.source && <a href={task.source.url} target="_blank" rel="noopener noreferrer" className="text-primary underline-offset-4 hover:underline">回到飞书项目工作项</a>}{references.length > 0 && <span>比对资料 {references.length} 份</span>}<AuditTaskEstimate task={task} progressIssue={Boolean(progressIssue)}/></div></div>{counts && !file && task.state === 'completed' && resultCounts}</div>, headerTitle) : <header className="flex shrink-0 flex-wrap items-center justify-between gap-x-6 gap-y-2 border-b bg-card px-6 py-3"><div className="min-w-0 space-y-1"><div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1"><h1 className={subject ? 'text-sm font-medium text-muted-foreground' : 'text-lg font-semibold'}>审核结果</h1>{subject && <><span aria-hidden="true" className="text-muted-foreground/60">/</span><p className="text-base font-semibold">{subject}</p></>}<Badge shape="square" variant={progressIssue ? 'warning' : task.state === 'completed' && executionFailed ? 'destructive' : task.state === 'completed' ? 'success' : 'info'}>{progressIssue ? '进度待确认' : task.state === 'completed' ? executionFailed ? '审核异常' : '审核完成' : '审核中'}</Badge><p role="status" className={task.state === 'completed' && !progressIssue ? 'sr-only' : 'text-xs text-muted-foreground'}>{progressIssue ? '任务进度待确认' : task.progress ? <>文件已结束 {task.progress.completed}/{task.progress.total}</> : null}</p></div><div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 text-xs tabular-nums text-muted-foreground"><span>{task.creator.mine ? '' : `${task.creator.name || '同事'} 发起 · `}共 {targets.length} 份 · {displayTime(task.created_at)}</span>{task.source && <a href={task.source.url} target="_blank" rel="noopener noreferrer" className="text-primary underline-offset-4 hover:underline">回到飞书项目工作项</a>}{references.length > 0 && <span>比对资料 {references.length} 份</span>}<AuditTaskEstimate task={task} progressIssue={Boolean(progressIssue)}/></div></div>{(counts && !file && task.state === 'completed' || !headerActions) && <div className="flex shrink-0 flex-wrap items-center justify-end gap-3">{counts && !file && task.state === 'completed' && resultCounts}{!headerActions && actions}</div>}</header>}
      {/* What this round stands on; its signoff status sits beside it in the same strip. */}
      <div className={file ? 'max-xl:hidden' : ''}>{task.round_id && <RoundSignoffStrip roundId={task.round_id} signoff={signoff} packageReport={{href: reportAddress('package'), open: () => showReport('package')}}><AuditBasis task={task}/></RoundSignoffStrip>}</div>
      <div className="shrink-0 space-y-3 empty:hidden [&:not(:empty)]:border-b [&:not(:empty)]:px-6 [&:not(:empty)]:py-3 max-xl:[&:not(:empty)]:px-4">
      {progressIssue && <Alert variant="destructive"><AlertTitle>任务进度需要核对</AlertTitle><AlertDescription>{progressIssue} 各文件的有效依据仍保留，请重新读取审核结果。</AlertDescription></Alert>}
      {task.usage_notice && <Alert><AlertTitle>用量提示</AlertTitle><AlertDescription><p>{task.usage_notice}</p>{openSupport && <Button variant="outline" size="sm" onClick={() => openSupport({scenario: '审核用量提示', facts: [{label: '任务标识', value: task.id}, {label: '任务编号', value: task.number}, ...(task.round_id ? [{label: '审核轮次', value: task.round_id}] : []), {label: '服务提示', value: task.usage_notice!}]})}>联系支持</Button>}</AlertDescription></Alert>}{readError && <Alert variant="destructive"><AlertTitle>结果暂时无法读取</AlertTitle><AlertDescription><p>{readError} 原有结果与选择仍保留。</p><Button variant="outline" size="sm" onClick={onReadSupport}>联系支持</Button></AlertDescription></Alert>}
      </div>
      {/* Below 1280px one level at a time: the overview lists the files above it; a chosen file takes the whole width and leads back to them. */}
      <div className={`grid min-h-0 min-w-0 flex-1 max-xl:flex-none max-xl:grid-cols-1 max-xl:auto-rows-max max-xl:overflow-visible ${listNarrow ? 'grid-cols-[3.5rem_minmax(0,1fr)]' : 'grid-cols-[20rem_minmax(0,1fr)]'}`}><aside className={`min-w-0 overflow-y-auto border-r bg-card max-xl:overflow-visible max-xl:border-r-0 max-xl:border-b ${file ? 'max-xl:hidden' : ''}`}>{listNarrow ? fileStrip : fileQueue}</aside><div className="min-w-0 overflow-y-auto max-xl:overflow-visible">{file && <div className="border-b bg-card px-4 py-2 xl:hidden"><Button variant="ghost" size="sm" className="-ml-2" onClick={() => chooseFile('')}><Icon icon={iconChevronLeft} aria-hidden="true"/>全部文件</Button></div>}{file && task.round_id ? file.match?.state === 'reference' ? <section className="min-w-0 space-y-4 p-6" aria-label="比对资料原件"><h2 className="font-semibold"><FileName name={file.file.original_filename}/></h2>{renderOriginal?.(file.file, null, task.round_id)}</section> : <AuditReviewContent onOpenIssue={openIssue} editable={task.can_review ?? task.creator.mine} reviewLock={reviewLockOf(signoff.value)} previous={previousFile?.audit ? {label: '上次审核', checks: previousFile.audit.checks} : null} key={`${task.round_id}:${file.file.id}`} file={file} roundId={task.round_id} taskId={task.id} unmappedReauditFile={selectedPair?.unmapped} frozenFileVersionIds={queue.map(row => row.file.id)} originals={queue.map(row => ({file_version_id: row.file.id, file: row.file, access: {state: 'allowed', reason: null}}))} renderOriginal={renderOriginal} onEditDisplay={onEditDisplay && task.creator.mine ? () => onEditDisplay(file) : undefined} facts={[{label: '创建时间', value: displayTime(task.created_at)}]}/> : null}{overview}</div></div>
    </div>
  </section>
}
