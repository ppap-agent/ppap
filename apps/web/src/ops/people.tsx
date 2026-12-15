// 人员 (#390, #430): the two lists of people the platform keeps. Operators may open the back office; clause reviewers may
// review clauses. Only someone who signed in to PPAP with Feishu may be added, and each person shows by name and
// enterprise. The fallback operators of the deployment Secret cannot be removed here, and the operator list never empties.
import {useEffect, useRef, useState} from 'react'
import {request} from '../api'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '../components/ui/dialog'
import {Input} from '../components/ui/input'
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '../components/ui/table'
import {ReadSkeleton} from '../components/read-skeleton'
import {showToast} from '../components/toast'
import {Bleed, Refresh, go, plainClick, tenantAddress, unnamedHint, useOpsRead, writeParams} from './usage'
import {OPERATORS, REVIEWERS, Refusal, useSave, type Saved} from './config'

type Operators = components['schemas']['OpsOperators']
type Person = components['schemas']['OpsPerson']
type List = 'operators' | 'reviewers'

const lists: Record<List, {title: string; role: string; added: (name: string) => string; removed: (name: string) => string}> = {
  operators: {title: '运营人员', role: '能进运营后台，查看各企业的用量、修改配置和企业设置。', added: name => `${name}可以进运营后台、查看用量和修改配置。`, removed: name => `${name}不能再进运营后台。`},
  reviewers: {title: '条文审阅人', role: '能用条文审阅：读取并审阅客户规则的条文。', added: name => `${name}可以用条文审阅。`, removed: name => `${name}不能再用条文审阅。`},
}

/** The person's enterprise by name; without one, by a space it pays for or someone else who signed in from it, else the
 * end of its identifier (that the person themself signed in from it tells nothing). */
const enterpriseOf = (person: Person) => person.enterprise
  || `未取得名称 · ${unnamedHint(person.identity.split(':', 1)[0], person.enterprise_hint)}`

export function OpsPeople({onDenied}: {onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Operators>('/ops/operators', onDenied, '人员读取未完成。')
  // A dialog saves against the revision it was opened on, whatever a later read brings.
  const [pending, setPending] = useState<{list: List; person: Person; add: boolean; revision: number | null; current: string[]} | null>(null)
  useEffect(() => {document.title = '人员 · PPAP 运营后台'}, [])
  const managed = (list: List) => (data?.[list] || []).filter(person => !person.fallback).map(person => person.identity)
  const ask = (list: List, person: Person, add: boolean) => {if (data) setPending({list, person, add, revision: data.revision, current: managed(list)})}
  return <section aria-labelledby="ops-people-title" className="min-w-0 space-y-6 rounded-lg bg-card p-5 max-xl:p-4">
    <header className="flex items-start justify-between gap-3"><div className="min-w-0 flex-1 space-y-1"><h1 id="ops-people-title" className="sr-only">人员</h1><p className="text-xs text-muted-foreground">只能添加用飞书登录过 PPAP 的人。每次增删都是一份配置修订，留在修改记录里，可以撤回；各服务约 1 分钟内生效。</p></div><Refresh loading={loading} onClick={reload} label="刷新人员"/></header>
    {error && <Alert variant="destructive"><AlertTitle>人员读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取人员…" kind="table"/>}
    {data && (['operators', 'reviewers'] as const).map(list => <PeopleList key={list} list={list} people={data[list]} onAdd={person => ask(list, person, true)} onRemove={person => ask(list, person, false)}/>)}
    {pending && <PersonDialog {...pending} onClose={() => setPending(null)} onSaved={result => {setPending(null); showToast(`已保存为修订 ${result.revision.id}，各服务约 1 分钟内生效。`); reload()}}/>}
  </section>
}

function PeopleList({list, people, onAdd, onRemove}: {list: List; people: Person[]; onAdd: (person: Person) => void; onRemove: (person: Person) => void}) {
  const {title, role} = lists[list]
  // The search stays in the address (?operators= / ?reviewers=), so coming back from opening an enterprise finds it again.
  const [query, setQuery] = useState(() => new URLSearchParams(location.search).get(list) || ''), [found, setFound] = useState<Person[] | null>(null), [searching, setSearching] = useState(false), [failed, setFailed] = useState(false)
  const removable = people.filter(person => !person.fallback).length
  async function search(text = query) {
    if (!text.trim()) return
    writeParams({[list]: text.trim()})
    setSearching(true); setFailed(false)
    try {setFound((await request<{people: Person[]}>(`/ops/operators/candidates?list=${list}&q=${encodeURIComponent(text.trim())}`)).people)}
    catch {setFound(null); setFailed(true)}
    finally {setSearching(false)}
  }
  const searched = useRef(false)
  useEffect(() => {if (!searched.current) {searched.current = true; if (query.trim()) void search()}}, [])
  // Someone already listed (just added, say) is not offered again.
  const listed = new Set(people.map(person => person.identity))
  const shown = found && found.filter(person => !listed.has(person.identity))
  // Operators: the list may not empty, so the last one stays.
  const lastOperator = list === 'operators' && people.length <= 1
  return <section aria-labelledby={`ops-${list}`} className="space-y-2.5">
    <h2 id={`ops-${list}`} className="text-base font-medium">{title} <span className="text-sm font-normal text-muted-foreground">{people.length}</span></h2>
    <p className="text-xs text-muted-foreground">{role}{list === 'operators' && ' 部署时设定的兜底运营人员在这里删不掉；名单至少留一位。'}</p>
    {people.length ? <Bleed><Table stack="phone" bleed aria-label={title}>
      <TableHeader variant="muted"><TableRow interactive={false}><TableHead>姓名</TableHead><TableHead>企业</TableHead>{list === 'operators' && <TableHead>来源</TableHead>}<TableHead className="w-20 text-right">操作</TableHead></TableRow></TableHeader>
      <TableBody>{people.map(person => <TableRow key={person.identity}>
        <TableCell lead>{person.name}</TableCell>
        <TableCell label="企业"><span className={person.enterprise ? '' : 'text-muted-foreground'}>{enterpriseOf(person)}</span>{!person.admitted && <span className="block text-xs text-muted-foreground">所在企业未开通，开通前用不了</span>}</TableCell>
        {list === 'operators' && <TableCell label="来源">{person.fallback ? <Badge variant="secondary">兜底（部署时设定），删不掉</Badge> : <Badge variant="outline">后台添加</Badge>}</TableCell>}
        <TableCell className="text-right">{!person.fallback && <Button size="sm" variant="ghost" disabled={lastOperator} aria-label={`从${title}移除${person.name}`} onClick={() => onRemove(person)}>移除</Button>}</TableCell>
      </TableRow>)}</TableBody>
    </Table></Bleed> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">还没有{title}。</p>}
    <form role="search" aria-label={`添加${title}`} className="flex flex-wrap items-center gap-2" onSubmit={event => {event.preventDefault(); void search()}}>
      <Input type="search" aria-label={`按姓名搜索要添加为${title}的人`} placeholder={`添加${title}：输入姓名`} className="w-64 max-md:w-full" value={query} maxLength={50} onChange={event => {setQuery(event.target.value); setFound(null); setFailed(false); if (!event.target.value) writeParams({[list]: ''})}}/>
      <Button type="submit" variant="outline" disabled={searching || !query.trim()}>{searching ? '正在搜索…' : '搜索'}</Button>
      {removable === 0 && list === 'reviewers' && <span className="text-xs text-muted-foreground">没有条文审阅人时，谁都不能用条文审阅。</span>}
    </form>
    {failed && <p className="text-sm text-destructive">搜索没有完成，请重试。</p>}
    {shown && (shown.length ? <ul className="grid gap-1.5">{shown.map(person => <li key={person.identity} className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2 text-sm">
      <span className="min-w-0">{person.name}<span className="text-muted-foreground"> · {enterpriseOf(person)}</span>{!person.admitted && <span className="block text-xs text-muted-foreground">{list === 'operators' ? '所在企业还没开通准入：运营人员的企业要先开通，开通后再添加。' : '所在企业还没开通准入，开通前进不了 PPAP。'}</span>}</span>
      {list === 'operators' && !person.admitted ? <OpenEnterprise tenantKey={person.identity.split(':', 1)[0]}/> : <Button size="sm" variant="outline" onClick={() => onAdd(person)}>添加</Button>}
    </li>)}</ul> : <p className="text-sm text-muted-foreground">没有找到可以添加的同名人员：要先用飞书登录过 PPAP，已在名单里的不再列出。</p>)}
  </section>
}

/** Where an enterprise's admission is opened: its page, 「设置」. */
function OpenEnterprise({tenantKey}: {tenantKey: string}) {
  // The enterprise page offers the way back to this search once the enterprise is open.
  const address = `${tenantAddress(tenantKey, 'settings')}&back=${encodeURIComponent(location.pathname + location.search)}`
  return <Button asChild size="sm" variant="outline"><a href={address} onClick={event => {if (plainClick(event)) {event.preventDefault(); go(address)}}}>去开通所在企业</a></Button>
}

function PersonDialog({list, person, add, revision, current, onClose, onSaved}: {list: List; person: Person; add: boolean; revision: number | null; current: string[]; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const {busy, failure, save} = useSave(onSaved)
  const {title, added, removed} = lists[list]
  const next = add ? [...new Set([...current, person.identity])] : current.filter(identity => identity !== person.identity)
  const value = next.join(',') || null
  // Operators are a plain list; reviewers are stored sealed, as a secret that needs no second confirmation.
  const body = list === 'operators' ? {values: {[OPERATORS]: value}, secrets: {}} : {values: {}, secrets: {[REVIEWERS]: value}}
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>{add ? `添加${title}` : `移除${title}`}</DialogTitle><DialogDescription>{add ? added(`${person.name} · ${enterpriseOf(person)}，`) : removed(person.name)}各服务约 1 分钟内生效。{add && !person.admitted && ' 所在企业还没开通准入，开通前这个人用不了。'}</DialogDescription></DialogHeader>
      {failure && (failure.code === 'admission_protected' && failure.reason === 'operators_enterprise' && add
        ? <Alert variant="destructive"><AlertDescription><p>{person.name}所在的企业还没开通准入：运营人员的企业必须开通，否则这个人进不了运营后台。先开通这家企业，再添加。这次没有保存。</p><OpenEnterprise tenantKey={person.identity.split(':', 1)[0]}/></AlertDescription></Alert>
        : <Refusal failure={failure}/>)}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button variant={add ? 'default' : 'destructive'} disabled={busy || revision === null} onClick={() => void save('/ops/config', 'PUT', {base_revision: revision, ...body})}>{busy ? '正在保存…' : add ? '添加' : '移除'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}
