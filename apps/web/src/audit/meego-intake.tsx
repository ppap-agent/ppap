import {useEffect, useRef, useState} from 'react'
import {request} from '../api'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Button} from '../components/ui/button'
import {Input} from '../components/ui/input'
import {meegoWebIntakePath, type MeegoIntakeAddress} from '../../../meego-plugin/src/shared/meego-intake-address'
import {taskAddress} from './routes'

type FileVersion = components['schemas']['FileVersion']
type Attachment = {uid: string; name: string; size: string}
type Package = {name: string; work_item_url: string; files: Attachment[]; task_id: string | null; saved_versions?: Record<string, string>}
type View = {kind: 'loading'} | {kind: 'error'; message: string} | {kind: 'ready'; item: Package}
function failureText(error: unknown) {
  if (error instanceof Error && 'code' in error) {
    if (error.code === 'meego_connection_required') return '还不能核实你的飞书项目身份。请使用有该工作项权限的飞书企业账号重新登录，或请管理员核对 PPAP 连接。'
    if (error.code === 'meego_access_denied') return '你当前无权读取这个工作项的资料。'
    if (error.code === 'meego_file_not_found') return '附件已变更。请重新读取工作项资料。'
  }
  return error instanceof Error ? error.message : '暂时无法读取工作项资料。'
}

export type MeegoSelection = {saved: Record<string, string>; available: string[]; replaceAll?: boolean}
type SavedSelection = {id: string; files: {file: FileVersion; selection: string}[]}
function sourceSelection(value: Package, rows: SavedSelection['files'] | undefined, imported: Record<string, string>, isReaudit: boolean) {
  const saved = {...value.saved_versions, ...imported}
  const previous = new Map(rows?.flatMap(row => saved[row.file.id] ? [[saved[row.file.id], row.selection] as const] : []))
  return value.files.filter(file => previous.get(file.uid) === 'selected' || !isReaudit && !previous.has(file.uid)).map(file => file.uid)
}
type ItemContext = {item: MeegoIntakeAddress; task?: never; round?: never} |
  {item?: never; task: SavedSelection; round?: never} |
  {item?: never; task?: never; round: SavedSelection}
export function MeegoIntake({item, task, round, disabled, prepared, onFiles}: ItemContext & {
  disabled: boolean; prepared: boolean; onFiles: (files: FileVersion[], selection?: MeegoSelection) => void
}) {
  const [view, setView] = useState<View>({kind: 'loading'})
  const [selected, setSelected] = useState<string[]>([])
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [attempt, refresh] = useState(0)
  const [sourceOpen, setSourceOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [offset, setOffset] = useState(0)
  const pageSize = 12
  const inFlight = useRef(false)
  const current = useRef(0)
  const scoped = task || round
  const isReaudit = Boolean(round)
  const path = item ? meegoWebIntakePath(item) : `/integrations/meego/${round ? 'rounds' : 'tasks'}/${encodeURIComponent(scoped!.id)}/web-materials`
  const savedFiles = useRef(scoped?.files)
  savedFiles.current = scoped?.files
  const importedVersions = useRef<Record<string, string>>({})
  useEffect(() => {
    const abort = new AbortController()
    const epoch = ++current.current
    void request<Package>(path, 'GET', undefined, abort.signal).then(value => {
      if (current.current !== epoch) return
      setView({kind: 'ready', item: value})
      setSelected(sourceSelection(value, savedFiles.current, importedVersions.current, isReaudit))
    }).catch(error => {
      if (current.current === epoch) setView({kind: 'error', message: failureText(error)})
    })
    return () => {current.current += 1; abort.abort()}
  }, [path, attempt, isReaudit])
  function readAgain() {
    setView({kind: 'loading'}); setNotice(''); setOffset(0); setQuery(''); refresh(n => n + 1)
  }
  async function importFiles() {
    if (view.kind !== 'ready' || disabled || inFlight.current || !selected.length || !scoped && view.item.task_id) return
    inFlight.current = true
    setBusy(true); setNotice('')
    const epoch = current.current
    const files = view.item.files.filter(file => selected.includes(file.uid))
    const saved = {...view.item.saved_versions, ...importedVersions.current}
    const results = await Promise.allSettled(files.map(async file => {
      const reused = scoped?.files.find(row => saved[row.file.id] === file.uid)?.file
      if (reused) return reused
      const imported = await request<FileVersion>(path, 'POST', {uid: file.uid})
      if (imported.status !== 'ready' || !imported.id || !imported.file_id) throw new Error('附件接收尚未确认')
      return imported
    }))
    inFlight.current = false
    if (current.current !== epoch) return
    setBusy(false)
    const imported = results.flatMap(result => result.status === 'fulfilled' ? [result.value] : [])
    const unresolved = files.filter((_, i) => results[i].status === 'rejected')
    if (scoped && unresolved.length) {
      setNotice(`以下附件未接收：${unresolved.map(file => file.name).join('、')}。原送审范围未变，请重试本次选择。`)
      return
    }
    if (isReaudit) results.forEach((result, index) => {
      if (result.status === 'fulfilled') importedVersions.current[result.value.id] = files[index].uid
    })
    if (imported.length) onFiles(imported, scoped ? {saved: {...saved, ...importedVersions.current}, available: view.item.files.map(file => file.uid), replaceAll: isReaudit} : undefined)
    setSelected(unresolved.map(file => file.uid))
    if (!unresolved.length) setSourceOpen(false)
    setNotice(unresolved.length ? `接收了 ${imported.length} 份；以下 ${unresolved.length} 份未确认：${unresolved.map(file => file.name).join('、')}。已接收的会保留，可以重试同一批未确认资料。`
      : `已接收 ${imported.length} 份。请在下方核对再开始识别，尚未开始审核。`)
  }
  const needle = query.trim().toLocaleLowerCase()
  const filtered = view.kind === 'ready' ? view.item.files.filter(file => file.name.toLocaleLowerCase().includes(needle)) : []
  return <section className="space-y-3 rounded-lg border p-4" aria-label="飞书工作项资料">
    <header><h2 className="font-semibold">{view.kind === 'ready' ? view.item.name || '飞书工作项资料' : '飞书工作项资料'}</h2>
      <p className="text-sm text-muted-foreground">{round ? '本次重审只使用原工作项当前的附件。需要换件时，请先在飞书工作项替换，再重新读取并选择。' : '从这个工作项接收附件，不用重新上传。核对并确认后才开始审核。'}</p></header>
    {view.kind === 'loading' && <p role="status">正在读取工作项附件…</p>}
    {view.kind === 'error' && <Alert variant="destructive"><AlertTitle>无法打开工作项资料</AlertTitle><AlertDescription><p>{view.message}</p><Button variant="outline" size="sm" onClick={readAgain}>重新读取</Button></AlertDescription></Alert>}
    {view.kind === 'ready' && (!scoped && view.item.task_id ? <div className="flex flex-wrap items-center gap-3">
      <Button asChild><a href={taskAddress(view.item.task_id)}>继续这次审核</a></Button><span className="text-sm text-muted-foreground">这份工作项已有审核，不再新建。</span>
    </div> : view.item.files.length ? (prepared && !sourceOpen && !selected.length ? <Button variant="ghost" size="sm" onClick={() => {
      if (isReaudit) setSelected(sourceSelection(view.item, scoped?.files, importedVersions.current, true))
      setSourceOpen(true)
    }}>调整工作项附件</Button> : <>
      {view.item.files.length > pageSize && <Input aria-label="搜索工作项附件" placeholder="搜索全部附件" value={query} onChange={event => {setQuery(event.target.value); setOffset(0)}}/>}
      <fieldset disabled={disabled || busy} className="space-y-1"><legend className="text-sm font-medium">选择工作项附件</legend>
        {filtered.slice(offset, offset + pageSize).map(file => <label key={file.uid} className="flex min-h-9 items-center gap-2 text-sm">
          <input type="checkbox" checked={selected.includes(file.uid)} onChange={event => setSelected(previous => event.target.checked ? [...previous, file.uid] : previous.filter(id => id !== file.uid))}/>
          <span className="break-all">{file.name}</span>{file.size && <span className="shrink-0 text-muted-foreground">{file.size}</span>}
        </label>)}
      </fieldset>
      {!filtered.length && <p role="status" className="text-sm">没有符合筛选的附件。</p>}
      {(offset > 0 || filtered.length > pageSize) && <nav aria-label="工作项附件分页" className="flex flex-wrap items-center gap-2 text-sm">
        <Button size="sm" variant="outline" disabled={!offset} onClick={() => setOffset(n => n - pageSize)}>上一页</Button>
        <span>第 {offset + 1}–{Math.min(offset + pageSize, filtered.length)} 项</span>
        <Button size="sm" variant="outline" disabled={offset + pageSize >= filtered.length} onClick={() => setOffset(n => n + pageSize)}>下一页</Button>
      </nav>}
      <div className="flex flex-wrap items-center gap-2"><Button disabled={disabled || busy || !selected.length} onClick={() => void importFiles()}>{busy ? '正在接收…' : `使用所选 ${selected.length} 份资料`}</Button>
        <Button variant="ghost" disabled={busy} onClick={readAgain}>重新读取附件</Button></div>
    </>) : <p className="text-sm">工作项还没有审核附件。请在飞书项目添加后重新读取。 <Button variant="ghost" size="sm" onClick={readAgain}>重新读取附件</Button></p>)}
    {notice && <p role="status" className="break-words text-sm">{notice}</p>}
    {view.kind === 'ready' && <a className="text-sm underline" href={view.item.work_item_url}>返回飞书工作项</a>}
  </section>
}
