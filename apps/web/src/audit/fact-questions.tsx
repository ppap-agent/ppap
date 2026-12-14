import {displayTime} from '../helpers'
import {useCallback, useEffect, useMemo, useRef, useState} from 'react'
import {iconArrowsRotate} from '../components/icons'
import {Icon} from '../components/ui/icon'
import {apiUrl} from '../api'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Input} from '../components/ui/input'
import {RadioGroup, RadioGroupItem} from '../components/ui/radio-group'
import {ReadSkeleton} from '../components/read-skeleton'
import {FileName} from '../journey/file-name'
import {RemoteSourcePane} from '../journey/remote-source'
import {checkedFactAnswer, definiteFactAnswerRejection, factValueLabel, groupFactQuestions, nativeFactAnswersAdapter, type FactAnswerReceipt, type FactAnswersView, type FactQuestion} from './fact-answers-contract'
import {resultLabel, resultTone} from './status-labels'
import {writeAuditAddress} from './routes'
import {signoffChanged} from './signoff-contract'
import {Disclosure} from '../components/disclosure'
import {host} from '../host'

type FileVersion = components['schemas']['FileVersion']
type MachineFinding = Pick<components['schemas']['Finding'], 'item_key' | 'item' | 'status'>
const message = (cause: unknown) => cause instanceof Error ? cause.message : '暂时无法读取，请稍后核对。'
const inaccessible = (cause: unknown) => [401, 403, 404].includes((cause as {status?: number})?.status || 0)

function pendingOperation(roundId: string) {
  const url = new URL(location.href)
  return url.searchParams.get('factRound') === roundId ? url.searchParams.get('factAnswer') : null
}
function keepOperation(roundId: string, operationId: string | null) {
  const url = new URL(location.href)
  if (operationId) {url.searchParams.set('factRound', roundId); url.searchParams.set('factAnswer', operationId)}
  else if (url.searchParams.get('factRound') === roundId) {url.searchParams.delete('factRound'); url.searchParams.delete('factAnswer')}
  writeAuditAddress(url)
}
/** Answers apply only to this frozen original and round. Machine findings stay untouched. */
/** `editable` is the reviewer's (the task's `can_review`): everyone in the enterprise reads the answers, only a reviewer gives them.
 * `onAnswered` runs once an answer is saved, so the page can read the recomputed clause results.
 * `lock` says why answering is closed now (a signed round, #357); the answers stay readable. */
export function FactQuestions({roundId, files, findings = [], fileVersionId, editable = true, lock, onAnswered}: {roundId: string; files: FileVersion[]; findings?: MachineFinding[]; fileVersionId?: string; editable?: boolean; lock?: string; onAnswered?: () => void}) {
  const [view, setView] = useState<FactAnswersView | null>(null)
  const [error, setError] = useState(''), [notice, setNotice] = useState('')
  const [loading, setLoading] = useState(true), [saving, setSaving] = useState(false)
  const [pending, setPending] = useState(() => pendingOperation(roundId))
  const [expanded, setExpanded] = useState(() => Boolean(pendingOperation(roundId)))
  const generation = useRef(0), busy = useRef(false), mounted = useRef(true)
  const read = useCallback(async () => {
    const token = ++generation.current
    setLoading(true)
    try {
      const next = await nativeFactAnswersAdapter.read(roundId)
      if (token !== generation.current || !mounted.current) return
      if (next.round_id !== roundId || next.model_calls !== 0) throw new Error('事实问题不属于本次审核，请重新读取。')
      setView(current => current && current.revision > next.revision ? current : next)
      setError('')
    } catch (cause) {
      if (token === generation.current && mounted.current) {setError(message(cause)); if (inaccessible(cause)) setView(null)}
    } finally {if (token === generation.current && mounted.current) setLoading(false)}
  }, [roundId])
  useEffect(() => {
    mounted.current = true; void read()
    return () => {mounted.current = false; generation.current++}
  }, [read])

  async function accepted(receipt: FactAnswerReceipt) {
    if (!mounted.current) return
    setPending(null); keepOperation(roundId, null)
    setNotice(receipt.answer.value === null ? '已记录“看不清”。相关条款仍为待审核。' : '回答已保存，只重算相关条款。原机器结果保留。')
    await read()
    // The clauses it settled change standing everywhere on the page: the task is read again, not left for a manual refresh.
    if (mounted.current) onAnswered?.()
  }
  async function apply(question: FactQuestion, value: boolean | string | null) {
    if (!view || loading || pending || busy.current) return
    busy.current = true; setSaving(true); setError(''); setNotice('')
    const input = {operation_id: crypto.randomUUID(), expected_revision: view.revision, file_version_id: question.file_version_id, field: question.field, expected_question_fingerprint: question.fingerprint, value}
    setPending(input.operation_id); keepOperation(roundId, input.operation_id)
    try {await accepted(checkedFactAnswer(await nativeFactAnswersAdapter.apply(roundId, input), roundId, input.operation_id, input))}
    catch (cause) {
      if (!mounted.current) return
      if (definiteFactAnswerRejection(cause)) {
        setPending(null); keepOperation(roundId, null)
        if ((cause as {code?: string})?.code === 'round_signed') {
          // Signed meanwhile: nothing was saved, and the page holding the signoff learns it.
          setNotice('这一轮已经签发，这次回答没有保存。撤回签发后才能确认原件事实。')
          window.dispatchEvent(new CustomEvent(signoffChanged, {detail: roundId}))
        } else if ((cause as {status?: number})?.status === 409) {
          setView(null)
          await read()
          setNotice('问题或回答已更新，已重新读取。请核对当前内容后再明确提交。')
        } else {if (inaccessible(cause)) setView(null); setError(`${message(cause)} 本次回答未保存。`)}
      } else setError('回答的保存结果尚未确定。请查看原操作，不要重复提交。')
    } finally {busy.current = false; if (mounted.current) setSaving(false)}
  }
  async function recover() {
    if (!pending || busy.current) return
    busy.current = true; setSaving(true)
    try {
      const receipt = await nativeFactAnswersAdapter.readOperation(roundId, pending)
      if (!mounted.current) return
      if (receipt) await accepted(checkedFactAnswer(receipt, roundId, pending))
      else setError('尚未读到原操作结果，请稍后继续读取。不会自动重交回答。')
    } catch (cause) {if (mounted.current) {if (inaccessible(cause)) setView(null); setError(`${message(cause)} 原操作仍待确认。`)}}
    finally {busy.current = false; if (mounted.current) setSaving(false)}
  }

  const questions = view?.questions.filter(row => !fileVersionId || row.file_version_id === fileVersionId) ?? []
  const groups = groupFactQuestions(questions)
  const answers = view?.answers.filter(row => !fileVersionId || row.file_version_id === fileVersionId) ?? []
  const results = view?.results.filter(row => !fileVersionId || row.sources.some(source => source.file_version_id === fileVersionId)) ?? []
  // Nothing to answer means nothing to show; a first read in progress does not claim a row either.
  if (!pending && !error && (!view || !questions.length && !answers.length && !results.length)) return null
  const filename = (id: string) => files.find(file => file.id === id)?.original_filename || '本轮原件'
  // An answer is about its question's place; without the question the place is not shown.
  const place = (row: {file_version_id: string; field: string}) => {
    const label = view?.questions.find(question => question.file_version_id === row.file_version_id && question.field === row.field)?.label
    return label ? ' · ' + label : ''
  }
  return <section aria-label="原件事实确认" className="min-w-0 border-b px-6 py-2" data-fact-answer-state={saving ? 'saving' : pending ? 'unknown' : 'ready'}>
    <Disclosure open={expanded || Boolean(error)} onOpenChange={setExpanded} summary={<><span className="font-medium">原件事实确认</span><span className="ml-3 text-muted-foreground">{pending ? '回答结果待确认' : error ? '读取失败' : loading && !view ? '读取中…' : `待确认 ${questions.filter(question => !question.answered).length} 项 · 人工确认结果 ${results.length} 项`}</span></>}>
    <div className="max-h-[56vh] space-y-3 overflow-y-auto py-3 max-xl:max-h-none max-xl:overflow-visible">
    <div className="flex flex-wrap items-center justify-between gap-2 empty:hidden">
      <div className="min-w-0 flex-1 space-y-1">
        {notice && <p role="status" className="text-sm">{notice}</p>}
        {!editable && questions.some(question => !question.answered) && <p className="text-sm text-muted-foreground">这些事实由任务发起人确认；从飞书项目工作项发起的审核，由本企业成员确认。</p>}
        {editable && lock && questions.some(question => !question.answered) && <p className="text-sm text-muted-foreground">{lock}。</p>}
      </div>
      <div className="ml-auto flex items-center gap-2">
        {answers.length > 0 && host.browserDownload && <Button variant="outline" size="sm" asChild><a href={`${apiUrl}/audit-rounds/${encodeURIComponent(roundId)}/fact-answers/report`} download="original-fact-confirmations.pdf">下载人工确认报告</a></Button>}
        <Button variant="ghost" size="icon-sm" aria-label="读取最新事实问题" title="读取最新事实问题" disabled={loading || saving} onClick={() => void read()}><Icon icon={iconArrowsRotate} className={loading ? 'animate-spin motion-reduce:animate-none' : ''}/></Button>
      </div>
    </div>
    {loading && !view && <ReadSkeleton label="正在读取可确认的问题…" rows={2}/>}
    {error && <Alert variant="destructive"><AlertTitle>{pending ? '回答结果待确认' : '事实确认暂不可用'}</AlertTitle><AlertDescription>{error}</AlertDescription></Alert>}
    {pending && <div className="flex flex-wrap items-center gap-3 text-sm"><p role="status">{saving ? '正在保存并核对回答…' : '有一次回答等待确认，当前不能再次提交。'}</p><Button variant="outline" disabled={saving} onClick={() => void recover()}>查看原回答操作</Button></div>}
    {results.length > 0 && <section aria-label="人工确认结果" className="space-y-3 border-t pt-3"><h3 className="font-medium">人工确认结果</h3>{results.map(result => {
      const machine = findings.find(row => row.item_key === result.item_key)
      const clause = questions.find(row => row.item_keys.includes(result.item_key))?.clause_ids.join('、')
      return <article key={result.item_key} className="space-y-1.5 border-l-2 pl-3 text-sm"><div className="flex flex-wrap items-center gap-2"><h4 className="font-medium">{machine?.item || clause || '未命名条款'}</h4><Badge variant="outline">人工确认</Badge><Badge variant={resultTone(result.status)}>{resultLabel[result.status]}</Badge><span className="text-xs text-muted-foreground">原机器结果：{machine ? resultLabel[machine.status] : '请在原审核记录中查看'}</span></div><p className="whitespace-pre-wrap">{result.suggestions}</p><p className="text-xs text-muted-foreground">回答人：{result.confirmed_by.join('、')} · <time dateTime={result.confirmed_at}>{displayTime(result.confirmed_at)}</time>{result.sources.map(source => <span key={`${source.file_version_id}:${source.field}`}> · 依据：{filename(source.file_version_id)}{place(source)}（{answers.find(answer => answer.field === source.field && answer.file_version_id === source.file_version_id)?.prompt || '未命名事实'}：{factValueLabel(source.value)}）</span>)}</p></article>
    })}</section>}
    {editable && !lock && groups.map(group => {
      const question = (row: FactQuestion) => <FactQuestionForm key={`${row.file_version_id}:${row.field}:${row.fingerprint}`} question={row} file={files.find(file => file.id === row.file_version_id)} roundId={roundId} disabled={loading || saving || Boolean(pending)} onAnswer={value => void apply(row, value)}/>
      return <section key={group.fileVersionId} aria-label={`${filename(group.fileVersionId)}的事实问题`} className="space-y-3 border-t pt-3"><h3 className="font-medium"><FileName name={filename(group.fileVersionId)}/></h3>{group.visible.map(question)}{group.folded.length > 0 && <Disclosure  summary={<>更多待确认事实（{group.folded.length}）</>}><div className="space-y-3">{group.folded.map(question)}</div></Disclosure>}</section>
    })}
    {answers.length > 0 && <Disclosure className="border-t pt-3 text-sm" summary={<>已记录的原件回答（{answers.length}）</>}><div className="space-y-3">{answers.map(answer => <article key={answer.operation_id} className="space-y-1"><p>{answer.prompt}：{factValueLabel(answer.value)}</p><p className="text-xs text-muted-foreground">{filename(answer.file_version_id)}{place(answer)} · {answer.answered_by} · <time dateTime={answer.answered_at}>{displayTime(answer.answered_at)}</time></p></article>)}</div></Disclosure>}
    </div>
    </Disclosure>
  </section>
}

function FactQuestionForm({question, file, roundId, disabled, onAnswer}: {question: FactQuestion; file?: FileVersion; roundId: string; disabled: boolean; onAnswer: (value: boolean | string | null) => void}) {
  const [choice, setChoice] = useState(''), [text, setText] = useState(''), [open, setOpen] = useState(false)
  const focus = useMemo(() => ({locator: question.locator, label: question.label}), [question.locator, question.label])
  const id = `fact-${question.fingerprint}`
  const ready = choice === 'unknown' || question.answer_type === 'boolean' && ['yes', 'no'].includes(choice) || question.answer_type === 'text' && choice === 'text' && Boolean(text.trim())
  return <article className={`rounded-lg border bg-card p-4 ${open && file ? 'grid gap-4 xl:grid-cols-[minmax(0,22rem)_minmax(0,1fr)] xl:items-start' : 'space-y-3'}`} aria-label={question.prompt}>
    <div className="min-w-0 space-y-3">
      <div className="space-y-1"><h4 className="font-medium">{question.prompt}</h4><p className="text-xs text-muted-foreground">{question.label} · 关联条款：{question.clause_ids.join('、')}（{question.item_keys.length} 项结果）</p></div>
      {file && <Button type="button" variant="outline" size="sm" aria-expanded={open} onClick={() => setOpen(value => !value)}>{open ? '收起原件' : '对照原件'}</Button>}
      <form onSubmit={event => {event.preventDefault(); if (ready && !disabled) onAnswer(choice === 'unknown' ? null : question.answer_type === 'boolean' ? choice === 'yes' : text.trim())}}>
        <fieldset disabled={disabled} className="space-y-3"><legend className="sr-only">{question.prompt}</legend><RadioGroup aria-label={question.prompt} name={id} className="flex flex-wrap" value={choice} onValueChange={setChoice} disabled={disabled}>
          {question.answer_type === 'boolean' ? [['yes', '是'], ['no', '否']].map(([value, label]) => <label key={value} className="mr-6 flex items-center gap-2 text-sm"><RadioGroupItem value={value}/>{label}</label>) : <label className="mr-6 flex items-center gap-2 text-sm"><RadioGroupItem value="text"/>填写原件内容</label>}
          <label className="flex items-center gap-2 text-sm"><RadioGroupItem value="unknown"/>看不清</label>
        </RadioGroup>{question.answer_type === 'text' && choice === 'text' && <Input aria-label="原件内容" value={text} onChange={event => setText(event.target.value)} maxLength={2000}/>}
        <Button type="submit" size="sm" disabled={!ready || disabled}>保存回答</Button></fieldset>
      </form>
    </div>
    {open && file && <div className="flex h-[25rem] min-h-96 min-w-0 overflow-hidden"><RemoteSourcePane nativeOffice file={{file_id: file.file_id, file_version_id: file.id, original_filename: file.original_filename, role: 'target', rule_version_id: null}} roundId={roundId} focus={focus}/></div>}
  </article>
}
