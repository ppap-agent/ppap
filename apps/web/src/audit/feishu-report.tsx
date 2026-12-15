// The audit as a report document in the person's own Feishu space (#348): a signing moment, so the document written is
// exactly the one confirmed here (`if_match`); a report that changed meanwhile is shown as changed, not sent. The same
// delivery sets it read-only for others and attaches the frozen report PDFs (#359); a step that failed says so, and the
// person retries it here.
import {useRef, useState} from 'react'
import type {components} from '../generated/openapi'
import {apiUrl, request} from '../api'
import {Button} from '../components/ui/button'
import {Alert, AlertDescription} from '../components/ui/alert'
import {Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '../components/ui/dialog'

type Envelope = components['schemas']['ReportEnvelope']
type Export = components['schemas']['ReportExport']
type Step = NonNullable<Export['retry']>[number]

const readOnlyText: Record<components['schemas']['ReportReadOnly']['state'], string> = {
  set: '已设为只读：企业内的人凭链接可以阅读，不能编辑，也不对外分享。',
  working: '正在设为只读…',
  failed: '未能设为只读。',
  unknown: '未能确认是否已设为只读。',
}
const attachmentText: Record<components['schemas']['ReportAttachment']['state'], string> = {attached: '已附上', working: '正在附上', failed: '未能附上', unknown: '未能确认是否已附上'}

/** Signing in again asks for every scope the report's steps need (#359); the person comes back to this page. */
const SignInForReport = () => <Button asChild size="sm" variant="outline"><a href={`${apiUrl}/login/feishu?${new URLSearchParams({return_to: location.href})}`}>重新登录飞书</a></Button>

function Delivery({report, busy, onRetry}: {report: Export; busy: boolean; onRetry: (step: Step) => void}) {
  const retry = report.retry ?? []
  return <div className="space-y-3 text-sm">
    {retry.includes('body') && <Button size="sm" disabled={busy} onClick={() => onRetry('body')}>核对并续写原文档</Button>}
    {report.read_only && <div className="flex flex-wrap items-center gap-2"><p className={['failed', 'unknown'].includes(report.read_only.state) ? 'text-destructive' : 'text-muted-foreground'}>{readOnlyText[report.read_only.state]}</p>{retry.includes('read_only') && <Button size="sm" variant="outline" disabled={busy} onClick={() => onRetry('read_only')}>重试设置只读</Button>}</div>}
    {report.status === 'ready' && report.attachments && report.attachments.length > 0 && <div className="space-y-1">
      <p className="text-muted-foreground">报告 PDF 附件状态及文件指纹</p>
      <ul className="space-y-1">{report.attachments.map(item => <li key={item.fingerprint + item.filename} className="flex flex-wrap gap-x-2"><span className="[overflow-wrap:anywhere]">{item.filename}</span><span className="tabular-nums text-muted-foreground">指纹 {item.fingerprint}</span><span className={['failed', 'unknown'].includes(item.state) ? 'text-destructive' : 'text-muted-foreground'}>{attachmentText[item.state]}</span></li>)}</ul>
      {report.attachments.some(item => item.error_code === 'feishu_report_upload_unknown') && <p>没有收到上传回执。请先在飞书核对附件，系统已暂停上传。</p>}
      {retry.includes('attachments') && <Button size="sm" variant="outline" disabled={busy} onClick={() => onRetry('attachments')}>重试附上报告 PDF</Button>}
    </div>}
  </div>
}

export function FeishuReportDocument({roundId}: {roundId: string}) {
  const path = `/integrations/feishu/rounds/${encodeURIComponent(roundId)}/report`
  const [current, setCurrent] = useState<Envelope | null>(null)
  const [open, setOpen] = useState(false), [busy, setBusy] = useState(false), [problem, setProblem] = useState(''), [signIn, setSignIn] = useState(false)
  // Closing stops this client's wait. Reopening always reads the original delivery first.
  const pendingRequest = useRef<AbortController | null>(null)
  function close() {
    pendingRequest.current?.abort()
    setOpen(false); setBusy(false)
  }
  function failed(cause: unknown, fallback: string) {
    setProblem(cause instanceof Error && !(cause instanceof TypeError) ? cause.message : fallback)
    setSignIn(['feishu_user_token_missing', 'reauthentication_required'].includes((cause as {code?: string}).code ?? ''))
  }
  async function deliver(action: 'read' | 'create' | Step) {
    if (action === 'create' && !current?.content_fingerprint || action !== 'read' && action !== 'create' && !current?.report?.id) return
    const controller = new AbortController()
    pendingRequest.current = controller
    const {signal} = controller
    setBusy(true); setProblem(''); setSignIn(false)
    try {
      if (action !== 'read') {
        try {
          const result = action === 'create'
            ? await request<Envelope>(path, 'POST', {if_match: current?.content_fingerprint}, signal)
            : await request<Envelope>(path + '/retry', 'POST', {report_id: current?.report?.id, step: action}, signal)
          if (!signal.aborted) setCurrent({...current, ...result})
          return
        } catch (cause) {
          if (signal.aborted) return
          failed(cause, '未收到交付回执，请核对原交付。')
        }
      }
      const result = await request<Envelope>(path, 'GET', undefined, signal)
      if (!signal.aborted) {
        setCurrent(result)
        if (result.report && action === 'create') setProblem('')
      }
    } catch (cause) {
      if (!signal.aborted) {setCurrent(null); failed(cause, '暂时无法读取报告文档状态，请刷新交付状态。')}
    } finally {
      if (!signal.aborted) setBusy(false)
    }
  }
  const report = current?.report
  const documentUrl = report?.document_id && ['ready', 'unknown'].includes(report.status) ? `https://feishu.cn/docx/${encodeURIComponent(report.document_id)}` : ''
  const pending = report && ['creating', 'writing'].includes(report.status)
  const inProgress = report?.read_only?.state === 'working' || report?.attachments?.some(item => item.state === 'working')
  return <>
    <Button size="sm" variant="outline" disabled={busy} onClick={() => {setCurrent(null); setOpen(true); void deliver('read')}}>在飞书里生成报告文档</Button>
    <Dialog open={open} onOpenChange={value => {if (!value) close()}}>
      <DialogContent className="sm:max-h-[90dvh] sm:overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{report && report.status !== 'failed' ? '飞书报告文档' : '在飞书里生成报告文档'}</DialogTitle>
          <DialogDescription>{!current ? '核对本轮审核的报告文档和交付记录。'
            : report && report.status !== 'failed' ? '以下是本轮审核的交付记录，续写和补传都使用原文档。'
            : '在你的飞书云空间新建一份文档，写入本次审核的结论和逐项结果，并附上报告 PDF。企业内同事凭链接可读，不能编辑，不能对外分享。'}</DialogDescription>
        </DialogHeader>
        {report?.status === 'ready' && documentUrl ? <p className="text-sm">报告文档已在你的飞书云空间里。<a className="text-primary underline-offset-4 hover:underline" href={documentUrl} target="_blank" rel="noreferrer">在飞书里打开</a></p>
          : report?.status === 'unknown' ? <p role="status" className="text-sm text-muted-foreground">
            {!documentUrl ? '还不能确认文档是否已创建。请在飞书云空间核对，系统不会重复创建。'
              : report.error_code === 'feishu_report_body_conflict' ? '原文档与本次报告不一致，已停止续写。请打开原文档核对。'
              : report.retry?.includes('body') ? '正文可能未写完。核对后只补写缺少的内容，并继续附上报告。'
              : '正文是否写完尚未确认，请在飞书中核对。'}
            {documentUrl && <a className="ml-1 text-primary underline-offset-4 hover:underline" href={documentUrl} target="_blank" rel="noreferrer">在飞书里打开</a>}</p>
          : report?.status === 'failed' ? <p role="status" className="text-sm text-destructive">飞书未接受文档创建请求，请核对权限后重新生成。</p>
          : pending ? <p className="text-sm text-muted-foreground">报告文档正在生成，请稍后再看。</p> : null}
        {busy && <p role="status" className="text-sm text-muted-foreground">正在处理，请稍候…</p>}
        {report && documentUrl && <Delivery report={report} busy={busy} onRetry={step => void deliver(step)}/>}
        {report?.reauthorize && <div className="flex flex-wrap items-center gap-2 text-sm"><p className="text-muted-foreground">飞书授权不足：重新登录飞书并同意报告文档所需的权限后，再重试。</p><SignInForReport/></div>}
        {problem && <Alert variant="destructive"><AlertDescription><p>{problem}</p>{signIn && <SignInForReport/>}</AlertDescription></Alert>}
        <DialogFooter>
          <Button variant="outline" onClick={close}>{busy || report ? '关闭' : '取消'}</Button>
          {pending || inProgress || report?.status === 'unknown' || !current
            ? <Button variant="outline" disabled={busy} onClick={() => void deliver('read')}>刷新交付状态</Button>
            : !documentUrl && <Button disabled={busy || !current.content_fingerprint} onClick={() => void deliver('create')}>生成</Button>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </>
}
