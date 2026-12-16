import {lazy, Suspense, useId} from 'react'
import {iconChevronDown, iconCircleNotch, iconDownload, iconEye} from '../components/icons'
import {Icon} from '../components/ui/icon'
import {Button} from '../components/ui/button'
import {DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger} from '../components/ui/dropdown-menu'
import {Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle} from '../components/ui/dialog'
import {ReadSkeleton} from '../components/read-skeleton'
import {PrecheckStatus, usePrecheck, type PrecheckAdapter} from './precheck'

const ReportReader = lazy(() => import('./report-reader').then(module => ({default: module.ReportReader})))

/** P10: the precheck report of one historical audit, read from the precheck frozen with that task's acceptance (IX-10). */
export function HistoryPrecheck({adapter, taskId, label}: {adapter?: PrecheckAdapter; taskId: string; label: string}) {
  const describedBy = useId()
  const reading = usePrecheck(adapter, {id: taskId}, 'history')
  const {busy, show, pdf, preview, close, result} = reading
  // IX-10.05: with no precheck report to trace, the entries stay greyed with the reason on hover.
  const missing = adapter ? undefined : '暂无可追溯预检报告'
  return <div className="grid gap-1">
    <span id={describedBy} className="sr-only">{label}</span>
    <DropdownMenu><DropdownMenuTrigger asChild><Button variant="link" size="xs" className="w-fit -ml-2" aria-describedby={describedBy} disabled={!adapter || busy} title={missing}>{busy ? <Icon icon={iconCircleNotch} className="animate-spin motion-reduce:animate-none"/> : null}预检报告<Icon icon={iconChevronDown} aria-hidden="true"/></Button></DropdownMenuTrigger>
      <DropdownMenuContent align="start"><DropdownMenuItem onSelect={() => show(0)}><Icon icon={iconEye}/>预览</DropdownMenuItem><DropdownMenuItem onSelect={() => show('download')}><Icon icon={iconDownload}/>下载 PDF</DropdownMenuItem></DropdownMenuContent></DropdownMenu>
    <PrecheckStatus reading={reading}/>
    <Dialog open={Boolean(preview && pdf)} onOpenChange={open => {if (!open) close()}}>
      <DialogContent className="flex h-[88dvh] flex-col overflow-hidden sm:max-w-6xl">
        <div className="flex flex-wrap items-end justify-between gap-2 pr-8"><DialogHeader><DialogTitle>{pdf?.name || '预检报告.pdf'}</DialogTitle><DialogDescription>预检报告 · {label}{result?.generated_at ? ` · 生成时间 ${result.generated_at}` : ''}</DialogDescription></DialogHeader><Button size="sm" variant="outline" onClick={() => show('download')}><Icon icon={iconDownload}/>下载报告</Button></div>
        <div className="min-h-0 flex-1 overflow-hidden rounded-sm border">{pdf && <Suspense fallback={<ReadSkeleton label="正在加载报告阅读器…" kind="document"/>}><ReportReader url={pdf.url} name={pdf.name} kind="预检报告"/></Suspense>}</div>
      </DialogContent>
    </Dialog>
  </div>
}
