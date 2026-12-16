import {useRef, useState} from 'react'
import {iconArrowLeft, iconArrowsRotate} from '../components/icons'
import {Icon} from '../components/ui/icon'
import {Button} from '../components/ui/button'
import {historyReportReady, historyReportReference, type HistoryDetail} from './archive-contract'
import {ReportGeneration, ReportPreview} from './report-preview'
import {frozenResultError} from './result-projection'
import type {AuditReportAdapter} from './report-contract'
import type {AuditSharingAdapter} from './sharing-contract'
import {useReportGeneration} from './report-actions'
import {useShareActions, type ShareContentFor} from './share-actions'
import {ReportShareDialog} from './report-share'
import {sameSnapshot} from './result-projection'
import {conclusionLabel} from './status-labels'
import {deepReviewNotice} from './deep-mode'

export function HistoryReport({detail, adapter, sharingAdapter, onChange, onBack, onRead}: {detail: HistoryDetail; adapter: AuditReportAdapter; sharingAdapter: AuditSharingAdapter; onChange: (detail: HistoryDetail) => void; onBack: () => void; onRead: () => void}) {
  const entry = detail.entry
  const notice = deepReviewNotice(detail.file.deep_review, detail.file.audit?.checks)
  const issue = frozenResultError(entry.reference.round_id, detail.file, detail.frozen_file_version_ids)
  const current = useRef(detail); current.current = detail
  const reference = historyReportReference(entry), report = detail.file.audit?.report
  const [sharingOpen, setSharingOpen] = useState(false), trigger = useRef<HTMLButtonElement | null>(null)
  function save(next: HistoryDetail) {current.current = next; onChange(next)}
  const generation = useReportGeneration(reference && report && !issue ? [{reference, report}] : [], (ref, report) => {
    const latest = current.current
    if (!sameSnapshot(historyReportReference(latest.entry), ref) || !latest.file.audit) return
    save({...latest, entry: {...latest.entry, report}, file: {...latest.file, audit: {...latest.file.audit, report}}})
  }, adapter)
  const contentFor: ShareContentFor = (reports, mode) => {
    const latest = current.current, ref = historyReportReference(latest.entry)
    if (!historyReportReady(latest.entry) || frozenResultError(latest.entry.reference.round_id, latest.file, latest.frozen_file_version_ids) || reports.length !== 1 || !sameSnapshot(reports[0], ref)) return null
    return mode === 'link' ? {kind: 'link', artifact: null, package_id: null} : {kind: 'pdf', artifact: structuredClone(latest.entry.report.artifact!), package_id: null}
  }
  const sharing = useShareActions(detail.report_share, share => save({...current.current, report_share: share}), input => sameSnapshot(contentFor(input.reports, input.content.kind === 'link' ? 'link' : 'file'), input.content), sharingAdapter)
  const share = {disabled: !historyReportReady(entry) && !detail.report_share, onOpen: (button: HTMLButtonElement) => {trigger.current = button; setSharingOpen(true)}}
  const backButton = <Button variant="ghost" size="icon" aria-label="返回本次审核" title="返回本次审核" onClick={onBack}><Icon icon={iconArrowLeft} aria-hidden="true"/></Button>
  const readButton = <Button variant="ghost" size="icon" aria-label="读取当次报告状态" title="读取当次报告状态" onClick={onRead}><Icon icon={iconArrowsRotate} aria-hidden="true"/></Button>
  return <section className="flex min-h-0 flex-1 flex-col gap-3" aria-label="历史报告"><h1 className="sr-only">历史报告</h1><ReportPreview name={detail.file.file.original_filename} source={detail.file.file.original_filename} rule={detail.file.audit?.rule.title || '—'} reference={historyReportReference(entry)} report={detail.file.audit?.report} ready={!issue && historyReportReady(entry)} issue={issue} adapter={adapter} navigation={backButton} information={<><div><dt>历史审核</dt><dd>第 {entry.sequence} 次审核</dd></div>{entry.source_revision && <div><dt>原件修订</dt><dd>{entry.source_revision}</dd></div>}</>} actions={readButton} share={share}>
      {notice && <p className="text-sm text-warning">{notice}</p>}
      {reference && report && <ReportGeneration report={report} busy={generation.busy.includes(reference.report_id)} onRead={() => void generation.read(reference)} onRegenerate={() => void generation.regenerate(reference)}/>}
    </ReportPreview>
    <ReportShareDialog key={JSON.stringify(reference)} open={sharingOpen} share={detail.report_share} reports={reference ? [reference] : []} contentFor={contentFor} describe={ref => sameSnapshot(ref, reference) ? {name: detail.file.file.original_filename, conclusion: entry.conclusion ? conclusionLabel[entry.conclusion] ?? '结果未知' : '结果未知', context: `第 ${entry.sequence} 次审核${entry.source_revision ? ` · ${entry.source_revision}` : ''}`} : {name: '原分享中的其他历史文件', conclusion: '范围待确认', context: '这份报告不在当前页面，以原分享为准'}} adapter={sharingAdapter} actions={sharing} trigger={trigger.current} onClose={() => setSharingOpen(false)}/>
  </section>
}
