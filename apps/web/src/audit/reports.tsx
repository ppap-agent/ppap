// Stitch: projects/13261964020862199279/screens/ad9a81d6958e49eea105a9ea887cc3cf
import {useEffect, useId, useRef, useState} from 'react'
import {createPortal} from 'react-dom'
import {iconArrowsRotate, iconBoxArchive, iconDownload, iconShareNodes} from '../components/icons'
import {Icon} from '../components/ui/icon'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Checkbox} from '../components/ui/checkbox'
import {ResizableHandle, ResizablePanel, ResizablePanelGroup} from '../components/ui/resizable'
import {auditReportFilename, resultConsistencyError, reportReady, reportReference, shareContentFor, sameSnapshot, taskPackageScopeError, taskReportItems, packageOutcomeError, isPackageReference, packageReportListed, packageReportReference, packageReportReady, packageReportFilename, type AnyReportReference} from './result-projection'
import {readReportPdf, readReportZip, type AuditReportAdapter} from './report-contract'
import {usePackageReportBackfill, useReportActions, type SavePackageReport} from './report-actions'
import {ReportPackage, LinkedReportPackage, reportPackageAddress} from './report-package'
import {ReportGeneration, ReportPreview} from './report-preview'
import {ReportShareDialog} from './report-share'
import {useShareActions} from './share-actions'
import {FeishuReportDocument} from './feishu-report'
import {deepReviewNotice} from './deep-mode'
import {conclusionLabel, fileReportLabel, reportShortLabel as labels, resultTone} from './status-labels'
import {useDocumentTypeLabel} from './review-content'
import type {AuditSharingAdapter} from './sharing-contract'
import {displayTime} from '../helpers'
import {host} from '../host'

type Task = components['schemas']['AuditTask']

const packageName = '整包审核报告'
/** The report the address names: the package report by default (`report` empty, `1` or `package`), else a file version. */
const namesPackage = (report: string) => !report || report === '1' || report === 'package'

export function AuditReports({task, initialReport, onChoose, onRead, busy, readError, onReadSupport, adapter, onChange, onPackageReport, sharingAdapter, headerActions}: {task: Task; initialReport: string; onChoose: (report: string) => void; onRead: () => void; busy: boolean; readError: string; onReadSupport: () => void; adapter: AuditReportAdapter; onChange: (task: Task) => void; onPackageReport: SavePackageReport; sharingAdapter: AuditSharingAdapter; headerActions?: HTMLElement | null}) {
  const rows = task.files.filter(file => file.selection === 'selected' && file.match?.state !== 'reference'), documentTypeLabel = useDocumentTypeLabel()
  function statusFor(row: Task['files'][number]) {
    const report = row.audit?.report
    if (resultConsistencyError(task, row)) return '结果待确认'
    if (!report || !row.audit) return '尚未取得结果'
    if (report.state === 'ready' && !reportReady(task, row)) return '产物待确认'
    return fileReportLabel(row.audit, true)
  }
  // The round's package report leads the list; without one (no round yet, a pre-fingerprint round that can never have one,
  // or an older service) the first file's report opens.
  const wholeReport = packageReportListed(task) ? task.package_report! : null, wholeReference = packageReportReference(task), wholeReady = packageReportReady(task)
  // Only while the task does not name its package report yet: the request to have it made, and what became of it.
  const backfill = usePackageReportBackfill(task, onPackageReport, adapter)
  const backfillStarting = Boolean(!backfill && wholeReport?.backfill_allowed && !wholeReport.reference && adapter.requestPackageReport)
  const wholeStatus = backfill?.phase === 'requesting' || backfillStarting ? '生成中' : backfill?.phase === 'refused' ? '未生成' : backfill || !wholeReport ? '尚未取得结果' : wholeReport.backfill_allowed && !wholeReport.reference || wholeReport.state === 'not_eligible' ? labels.pending : wholeReport.state === 'ready' && !wholeReady ? '产物待确认' : labels[wholeReport.state]
  const wholeConclusion = wholeReport?.conclusion ? conclusionLabel[wholeReport.conclusion] ?? '结论待确认' : '结论待确认'
  const [packageRequest, setPackageRequest] = useState(() => new URL(location.href).searchParams.get('packageRequest'))
  function leaveLinkedPackage() {setPackageRequest(null); setZipDownloadError(''); reportPackageAddress(task.id, null)}
  // Checked reports by key: 'package' for the package report, otherwise the file version.
  const [checked, setChecked] = useState<string[]>([])
  const wholeChosen = Boolean(wholeReport) && namesPackage(initialReport)
  const file = wholeChosen ? undefined : rows.find(row => row.file.id === initialReport) ?? (namesPackage(initialReport) ? rows[0] : undefined)
  const report = wholeChosen ? wholeReport : file?.audit?.report
  const issue = file ? resultConsistencyError(task, file) : ''
  const ready = wholeChosen ? wholeReady : Boolean(file && reportReady(task, file))
  const reference: AnyReportReference | null = wholeChosen ? wholeReference : file ? reportReference(task, file) : null
  const packageScopeIssue = taskPackageScopeError(task)
  const actions = useReportActions(task, onChange, adapter)
  const currentTask = useRef(task); currentTask.current = task
  const contentFor = (reports: AnyReportReference[], mode: 'link' | 'file') => shareContentFor(currentTask.current, reports, mode)
  const sharing = useShareActions(task.report_share, job => {const next = {...currentTask.current, report_share: job}; currentTask.current = next; onChange(next)}, input => sameSnapshot(contentFor(input.reports, input.content.kind === 'link' ? 'link' : 'file'), input.content), sharingAdapter)
  const describe = (reference: AnyReportReference) => {
    if (isPackageReference(reference)) return sameSnapshot(reference, wholeReference) ? {name: packageName, conclusion: wholeConclusion, status: wholeReport?.conclusion} : {name: packageName, conclusion: '结论待确认'}
    const row = task.files.find(row => sameSnapshot(reportReference(task, row), reference)); return {name: row?.file.original_filename || '历史文件', conclusion: row?.audit?.conclusion ? conclusionLabel[row.audit.conclusion] ?? '结论待确认' : '结论待确认', status: row?.audit?.conclusion}
  }
  const [shareScope, setShareScope] = useState<AnyReportReference[] | null>(null)
  const [sharingOpen, setSharingOpen] = useState(false)
  const shareTrigger = useRef<HTMLButtonElement | null>(null)
  const downloads = useRef<string[]>([]), alive = useRef(true)
  const [pdfDownloadError, setPdfDownloadError] = useState(''), [zipDownloadError, setZipDownloadError] = useState(''), [downloading, setDownloading] = useState(false)
  useEffect(() => {alive.current = true; return () => {alive.current = false; downloads.current.forEach(url => URL.revokeObjectURL(url))}}, [])
  // Reports that can be checked, in list order: the package report first, then each file's.
  const readyReports = taskReportItems(task).filter(item => item.ready)
  const selectedReports = readyReports.filter(item => checked.includes(item.key))
  const selectedReferences = selectedReports.map(item => item.reference)
  const job = task.report_package
  const selectedZip = !packageScopeIssue && job?.state === 'ready' && job.receipt.state === 'accepted' && !packageOutcomeError(job) && job.artifact && job.reports.length === selectedReferences.length && job.reports.every(reference => selectedReferences.some(selected => sameSnapshot(reference, selected)))
  function openShare(trigger: HTMLButtonElement, references: AnyReportReference[]) {shareTrigger.current = trigger; setShareScope(references); setSharingOpen(true)}
  function saveBlob(blob: Blob, name: string) {
    if (!alive.current) return
    const url = URL.createObjectURL(blob); downloads.current.push(url)
    const link = document.createElement('a'); link.href = url; link.download = name; link.click()
  }
  async function downloadSelected() {
    const item = selectedReports[0], ref = item?.reference, artifact = item?.report.artifact
    if (!ref || !artifact || downloading) return
    setDownloading(true); setPdfDownloadError('')
    try {saveBlob(await readReportPdf(adapter, ref, artifact), artifact.filename)}
    catch {if (alive.current) setPdfDownloadError('所选 PDF 读取失败；报告生成状态未改变，可以重试下载。')}
    finally {if (alive.current) setDownloading(false)}
  }
  async function downloadZip(job = task.report_package) {
    const artifact = job?.artifact
    if (taskPackageScopeError({...task, report_package: job}) || !job || !artifact || job.state !== 'ready' || downloading) return
    setDownloading(true); setZipDownloadError('')
    try {
      const blob = await readReportZip(adapter, job)
      saveBlob(blob, artifact.filename)
    } catch {if (alive.current) setZipDownloadError('ZIP 暂时无法下载。已就绪 PDF 保留，只需重试下载。')}
    finally {if (alive.current) setDownloading(false)}
  }
  // Each report button is named by its file; status and duplicate position describe it.
  const listId = useId()
  const readyKeys = readyReports.map(item => item.key)
  const check = (key: string, value: boolean) => setChecked(keys => value ? [...keys, key] : keys.filter(item => item !== key))
  const outcomeFor = (reference: AnyReportReference | null) => !packageScopeIssue && job && !packageOutcomeError(job) && reference ? job.outcomes?.find(item => sameSnapshot(item.reference, reference)) : undefined
  // Each report is a card; reports without a ready PDF stay visible but greyed and cannot be selected.
  const card = 'flex items-start gap-2 rounded-md border bg-muted/40 px-3 py-2.5 text-muted-foreground transition-colors hover:border-primary-line data-ready:bg-card data-ready:text-foreground data-selected:border-primary data-selected:bg-primary-soft'
  const wholeOutcome = outcomeFor(wholeReference), wholeGenerated = wholeReport?.generated_at ? displayTime(wholeReport.generated_at) : ''
  // The package report's card: its conclusion once its PDF is ready, otherwise where its generation stands.
  const wholeCard = wholeReport && <div data-ready={wholeReady || undefined} data-selected={wholeChosen || undefined} className={card}>
    <div className="flex h-5.5 shrink-0 items-center"><Checkbox aria-label={`选择报告 ${packageName}`} disabled={!wholeReady} checked={checked.includes('package')} onCheckedChange={value => check('package', value === true)}/></div>
    <div className="min-w-0 flex-1"><span id={`${listId}-package`} hidden>{wholeStatus}</span><button type="button" aria-label={packageName} aria-describedby={`${listId}-package`} aria-pressed={wholeChosen} className="flex w-full items-start gap-2 rounded-sm text-left focus-visible:outline-ring" onClick={() => onChoose('package')}>
      <span className="min-w-0 flex-1 space-y-1"><span className={`block text-sm leading-5.5 ${wholeReady ? 'text-primary' : ''}`}>{packageName}</span>{wholeGenerated && <span className="block text-xs text-muted-foreground">{wholeGenerated}</span>}</span>
      {wholeReady ? <Badge shape="square" variant={resultTone(wholeReport.conclusion)}>{wholeConclusion}</Badge> : <Badge shape="square" variant="outline">{wholeStatus}</Badge>}
    </button>{wholeOutcome?.state === 'failed' && <p className="pt-1 text-xs text-destructive">上次打包：{wholeOutcome.reason}</p>}</div>
  </div>
  const list = <div className="space-y-2"><div className="flex items-center gap-2 px-1 text-xs text-muted-foreground">{/* Select all reports that can be packed or shared together. */}<Checkbox aria-label="全选可下载报告" title="勾选报告后可打包下载或分享" disabled={!readyKeys.length} checked={readyKeys.length > 0 && readyKeys.every(key => checked.includes(key)) ? true : checked.length ? 'indeterminate' : false} onCheckedChange={value => setChecked(value === true ? readyKeys : [])}/>全选<span className="ml-auto tabular-nums">共 {rows.length + (wholeReport ? 1 : 0)} 份</span></div>{wholeCard}<ul aria-label="逐文件报告清单" className="grid gap-2">{rows.map(row => {
    const ready = reportReady(task, row)
    const status = statusFor(row)
    const notice = deepReviewNotice(row.deep_review, row.audit?.checks)
    const statusId = `${listId}-${row.file.id}`
    const duplicates = rows.filter(file => file.file.original_filename === row.file.original_filename)
    const suffix = duplicates.length > 1 ? ` · 同名文件 ${duplicates.findIndex(file => file.file.id === row.file.id) + 1}/${duplicates.length}` : ''
    const outcome = outcomeFor(reportReference(task, row))
    const choose = () => onChoose(row.file.id)
    const type = row.match?.document_type ? documentTypeLabel(row.match.document_type) : '', generated = row.audit?.report.generated_at ? displayTime(row.audit.report.generated_at) : ''
    return <li key={row.file.id} data-ready={ready || undefined} data-selected={file?.file.id === row.file.id || undefined} className={card}>
      <div className="flex h-5.5 shrink-0 items-center"><Checkbox aria-label={`选择报告 ${row.file.original_filename}${suffix}`} disabled={!ready} checked={checked.includes(row.file.id)} onCheckedChange={value => check(row.file.id, value === true)}/></div>
      <div className="min-w-0 flex-1"><span id={statusId} hidden>{status}{suffix}</span><button type="button" aria-label={row.file.original_filename} aria-describedby={notice ? `${statusId} ${statusId}-notice` : statusId} aria-pressed={file?.file.id === row.file.id} className="flex w-full items-start gap-2 rounded-sm text-left focus-visible:outline-ring" onClick={choose}>
        <span className="min-w-0 flex-1 space-y-1"><span className={`block text-sm leading-5.5 [overflow-wrap:anywhere] ${ready ? 'text-primary' : ''}`}>{row.audit?.report.artifact?.filename || auditReportFilename(row.file.original_filename)}</span><span className="block text-xs text-muted-foreground">{[type || '类型未定', generated, suffix.slice(3)].filter(Boolean).join(' · ')}</span></span>
        {ready ? <Badge shape="square" variant={resultTone(row.audit?.conclusion)}>{row.audit?.conclusion ? conclusionLabel[row.audit.conclusion] ?? '结果未知' : '结果未知'}</Badge> : <Badge shape="square" variant="outline">{status}</Badge>}
      </button>
      {notice && <p id={`${statusId}-notice`} className="pt-1 text-xs text-warning">{notice}</p>}
      {outcome?.state === 'failed' && <p className="pt-1 text-xs text-destructive">上次打包：{outcome.reason}</p>}</div>
    </li>
  })}</ul></div>
  const packages = packageRequest ? <LinkedReportPackage key={packageRequest} task={task} requestId={packageRequest} adapter={adapter} nameFor={reference => describe(reference).name} busy={downloading} onDownload={job => void downloadZip(job)} onExit={leaveLinkedPackage} downloadError={zipDownloadError}/> : packageScopeIssue ? <Alert variant="destructive"><AlertTitle>ZIP 不属于当前任务</AlertTitle><AlertDescription><p>{packageScopeIssue} 未读取或下载该包，已有 PDF 不受影响。</p><Button variant="outline" size="sm" disabled={busy} onClick={onRead}>重新读取报告状态</Button></AlertDescription></Alert> : <ReportPackage job={job} nameFor={reference => describe(reference).name} busy={actions.packageBusy || downloading} onRead={() => void actions.readPackage()} onDownload={() => void downloadZip()} onRetry={() => {if (job?.state === 'failed' && job.retry_allowed) void actions.createPackage(job.reports)}} downloadError={zipDownloadError}/>
  const count = selectedReports.length
  // The left column acts only on the checked reports; the report being read is shared and downloaded from its own header.
  const current = ready && reference ? [reference] : []
  const share = {disabled: !current.length && !task.report_share, onOpen: (trigger: HTMLButtonElement) => openShare(trigger, current)}
  const generation = reference && report && <ReportGeneration report={report} busy={actions.busy.includes(reference.report_id)} onRead={() => void actions.read(reference)} onRegenerate={() => void actions.regenerate(reference)}/>
  const download = !host.browserDownload ? null : count > 1 ? selectedZip ? <Button size="sm" variant="outline" disabled={downloading} onClick={() => void downloadZip()}><Icon icon={iconDownload}/>下载<span className="sr-only">所选</span>报告<span className="sr-only"> ZIP</span></Button> : <Button size="sm" variant="outline" disabled={!actions.canCreatePackage(selectedReferences)} onClick={() => {if (packageRequest) leaveLinkedPackage(); void actions.createPackage(selectedReferences)}}><Icon icon={iconBoxArchive}/>打包<span className="sr-only">所选 {count} 份</span>报告</Button>
    : <Button size="sm" variant="outline" disabled={downloading} onClick={() => void downloadSelected()}><Icon icon={iconDownload}/>下载<span className="sr-only">所选</span>报告</Button>
  const batch = count > 0 ? <div role="group" aria-label="所选报告操作" className="flex flex-wrap items-center gap-2"><span className="text-xs text-muted-foreground">已选 {count} 份</span><Button size="sm" disabled={!sharingAdapter} onClick={event => openShare(event.currentTarget, selectedReferences)}><Icon icon={iconShareNodes}/>分享<span className="sr-only">所选</span></Button>{download}<Button variant="ghost" size="xs" onClick={() => setChecked([])}>清空选择</Button></div>
    : <p className="px-1 text-xs text-muted-foreground">{host.browserDownload ? '勾选报告后可批量下载或分享。' : '勾选报告后可分享。'}</p>
  const files = <div className="space-y-3">{batch}{!packageRequest && packages}{list}</div>
  // The Feishu report document carries the package report and every file's report, so it waits for all of them.
  const controls = <div className="flex items-center gap-2">{task.round_id && rows.length > 0 && wholeReady && rows.every(row => reportReady(task, row)) && <FeishuReportDocument key={task.round_id} roundId={task.round_id}/>}<Button variant="ghost" size="icon-sm" aria-label="读取报告状态" title="刷新报告状态" disabled={busy} onClick={onRead}><Icon icon={iconArrowsRotate} className={busy ? 'animate-spin motion-reduce:animate-none' : ''}/></Button></div>
  return <section className="space-y-4" aria-label="逐文件审核报告">{headerActions ? createPortal(controls, headerActions) : controls}
    {packageRequest && packages}
    {readError && <Alert variant="destructive"><AlertTitle>报告状态暂时无法读取</AlertTitle><AlertDescription><p>{readError}</p><Button variant="outline" size="sm" onClick={onReadSupport}>联系支持</Button></AlertDescription></Alert>}
    {pdfDownloadError && <Alert variant="destructive"><AlertTitle>PDF 下载未完成</AlertTitle><AlertDescription>{pdfDownloadError}</AlertDescription></Alert>}
    <div className="h-full min-h-[32rem]"><ResizablePanelGroup orientation="horizontal" aria-label="报告选择与阅读"><ResizablePanel defaultSize="30%" minSize="260px" maxSize="45%" className="min-w-0"><div className="h-full xl:pr-2"><aside className="h-full min-w-0 overflow-y-auto rounded-lg border bg-card p-4">{files}</aside></div></ResizablePanel><ResizableHandle withHandle/><ResizablePanel defaultSize="70%" minSize="360px" className="min-w-0"><div className="h-full min-w-0 xl:pl-2">{wholeChosen ? <ReportPreview name={packageName} filename={packageReportFilename(task)} status={wholeStatus} reference={wholeReference} report={backfill || backfillStarting ? null : wholeReport} ready={wholeReady} issue="" adapter={adapter} share={share}>{backfill?.phase === 'requesting' || backfillStarting ? <p role="status" className="text-sm">正在生成整包审核报告…</p> : backfill?.phase === 'refused' ? <Alert><AlertTitle>整包审核报告未生成</AlertTitle><AlertDescription><p>{backfill.reason}</p><Button variant="outline" size="sm" disabled={busy} onClick={onRead}>读取最新状态</Button></AlertDescription></Alert> : backfill ? <div className="space-y-2"><p role="status" className="text-sm">整包审核报告的生成结果暂未确认。重新读取后，如果还没有生成，会再请求生成一次。</p><Button variant="outline" disabled={busy} onClick={onRead}>重新读取</Button></div> : wholeReport && ['pending', 'generating'].includes(wholeReport.state) && wholeReport.generation_request?.state !== 'pending' ? <Button variant="outline" disabled={busy} onClick={onRead}>读取生成结果</Button> : generation}</ReportPreview>
      : file ? <ReportPreview name={file.file.original_filename} source={file.file.original_filename} rule={file.audit?.rule.title || '—'} status={statusFor(file)} reference={reference} report={report} ready={ready} issue={issue} adapter={adapter} share={share}>{generation}</ReportPreview> : <p className="text-sm text-muted-foreground">{rows.length ? '所选报告不可用，请从清单中重新选择。' : '没有进入审核的文件，未开始审核，也没有报告。'}</p>}</div></ResizablePanel></ResizablePanelGroup></div>
    {shareScope !== null && <ReportShareDialog key={JSON.stringify(shareScope)} open={sharingOpen} share={task.report_share} contentFor={contentFor} describe={describe} reports={shareScope} adapter={sharingAdapter} actions={sharing} trigger={shareTrigger.current} onClose={() => setSharingOpen(false)}/>}
  </section>
}
