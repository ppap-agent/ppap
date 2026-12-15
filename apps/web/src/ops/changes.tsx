// 修改记录 (#390, #430): one timeline of what operators changed, newest first, in business words: platform revisions
// (admission, free points, people, settings), Feishu Project space registrations and enterprises' own models. Secrets
// show only as fingerprints. Only a platform revision can be reverted: the configuration becomes what it was then,
// saved as a new revision. On an enterprise's page the same timeline shows only what changed for that enterprise.
import {useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode} from 'react'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '../components/ui/dialog'
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '../components/ui/select'
import {ReadSkeleton} from '../components/read-skeleton'
import {showToast} from '../components/toast'
import {Refresh, TenantName, go, number, plainClick, tenantAddress, time, unnamedHint, useOpsRead} from './usage'
import {Refusal, SecretConfirm, isOn, useSave, type Saved} from './config'
import {ChangeLines, actions as modelActions} from './tenant-models'
import {SpaceTypes} from './spaces'

type Changes = components['schemas']['OpsChanges']
type Change = components['schemas']['OpsChange']
type Entry = components['schemas']['OpsChangeItem']
type Config = components['schemas']['OpsConfig']

const categories = {
  admission: '准入', quota: '免费额度', spaces: '飞书项目空间', models: '企业自带模型', people: '人员', platform: '平台配置',
} as const
type Category = keyof typeof categories
const modelGroups = new Set(['文本模型', '识图模型', '深度模式模型', '模型共用'])

function categoriesOf(change: Change): Set<Category> {
  if (change.kind === 'space') return new Set(['spaces'])
  if (change.kind === 'model') return new Set(['models'])
  return new Set((change.items || []).map(item => item.type === 'admission' ? 'admission' : item.type === 'quota' ? 'quota' : item.type === 'people' ? 'people' : 'platform'))
}

/** A value shows four lines; when that cuts it off, a button opens the rest. */
function LongValue({value}: {value: string}) {
  const [open, setOpen] = useState(false), [clipped, setClipped] = useState(false)
  const text = useRef<HTMLSpanElement>(null)
  useLayoutEffect(() => {
    const node = text.current
    if (!node || open) return
    const measure = () => setClipped(node.scrollHeight > node.clientHeight + 1)
    measure()
    const observer = new ResizeObserver(measure); observer.observe(node)
    return () => observer.disconnect()
  }, [open, value])
  return <span className="grid justify-items-start gap-1">
    <span ref={text} className={`text-xs break-all whitespace-pre-wrap ${open ? '' : 'line-clamp-4'}`}>{value}</span>
    {(clipped || open) && <Button size="inline" variant="link" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? '收起' : '展开全文'}</Button>}
  </span>
}

const unset = <span className="text-muted-foreground">未设置</span>

/** A platform value as the person reads it: a switch as on or off, a list one per line, never stored syntax. */
function Value({value, kind}: {value: unknown; kind?: string}) {
  if (value === null || value === undefined) return unset
  const text = String(value)
  if (kind === 'bool') return <span>{isOn(text) ? '开' : '关'}</span>
  if (text === '') return <span className="text-muted-foreground">空</span>
  if (kind === 'list') return <LongValue value={text.split(',').map(part => part.trim()).filter(Boolean).join('\n')}/>
  return <LongValue value={text}/>
}

function Line({label, children}: {label: ReactNode; children: ReactNode}) {
  return <li className="grid gap-x-4 gap-y-0.5 text-sm sm:grid-cols-[14rem_1fr]"><span className="min-w-0">{label}</span><span className="min-w-0">{children}</span></li>
}
const BeforeAfter = ({before, after}: {before: ReactNode; after: ReactNode}) => <span className="flex flex-wrap items-baseline gap-x-1.5">{before}<span className="text-muted-foreground">→</span>{after}</span>

function Tenants({keys, data}: {keys: string[]; data: Changes}) {
  return <span className="inline-flex flex-wrap gap-x-3 gap-y-1">{keys.map(key => <TenantName key={key} tenant={{tenant_key: key, name: data.tenants[key] ?? null}} hint={data.hints[key]} href={tenantAddress(key)}/>)}</span>
}

function ConfigItem({item, data}: {item: Entry; data: Changes}) {
  switch (item.type) {
    case 'admission': return <>
      {item.opened?.length ? <Line label="开通准入"><Tenants keys={item.opened} data={data}/></Line> : null}
      {item.closed?.length ? <Line label="关闭准入"><Tenants keys={item.closed} data={data}/></Line> : null}
    </>
    case 'quota': return <Line label="免费额度">
      <span className="inline-flex flex-wrap items-baseline gap-x-2"><Tenants keys={[item.tenant_key || '']} data={data}/><BeforeAfter before={item.before === null || item.before === undefined ? <span>共享额度</span> : <span className="tabular-nums">{number(Number(item.before))}{item.after === null || item.after === undefined ? ' 点' : ''}</span>} after={item.after === null || item.after === undefined ? <span>共享额度</span> : <span className="tabular-nums">{number(Number(item.after))} 点</span>}/></span>
    </Line>
    case 'people': {
      const who = (identities: string[]) => identities.map(identity => {const person = data.people[identity]; return person ? `${person.name}${person.enterprise ? ` · ${person.enterprise}` : ''}` : '未登录过 PPAP 的人员'}).join('、')
      const list = item.list === 'reviewers' ? '条文审阅人' : '运营人员'
      return <>
        {item.added?.length ? <Line label={`添加${list}`}>{who(item.added)}</Line> : null}
        {item.removed?.length ? <Line label={`移除${list}`}>{who(item.removed)}</Line> : null}
        {!item.added?.length && !item.removed?.length && <Line label={list}>名单没有变化</Line>}
      </>
    }
    case 'plugin': {
      const print = (value: unknown) => value ? <span className="font-mono text-xs">指纹 {String(value)}</span> : unset
      if (item.part === 'default') return <Line label={<>飞书项目插件 <span className="font-mono text-xs">{item.plugin_id}</span></>}>{item.after ? '改为默认插件' : '不再是默认插件'}</Line>
      return <Line label={<>插件 <span className="font-mono text-xs">{item.plugin_id}</span> 的{item.part === 'event_token' ? '事件验签' : '密钥'}</>}>
        <BeforeAfter before={print(item.before)} after={item.after ? print(item.after) : <span>{item.before ? '移除' : '未设置'}</span>}/>
      </Line>
    }
    case 'secret': return <Line label={label(item)}>
      <BeforeAfter before={item.before ? <span className="font-mono text-xs">指纹 {String(item.before)}</span> : unset} after={item.after ? <span className="font-mono text-xs">指纹 {String(item.after)}</span> : <span>清除</span>}/>
    </Line>
    default: return <Line label={label(item)}><span className="grid gap-0.5"><Value value={item.before} kind={item.kind}/><span className="flex items-baseline gap-1.5 text-muted-foreground">改为 <Value value={item.after} kind={item.kind}/></span></span></Line>
  }
}
const label = (item: Entry) => item.group && modelGroups.has(item.group) && item.group !== '模型共用' ? `${item.group}${item.label}` : item.label || ''

function SpaceChange({change, data}: {change: Change; data: Changes}) {
  const space = <span>{change.project_name || <span className="text-muted-foreground">未取得名称</span>}<span className="text-xs text-muted-foreground"> · {change.meego_tenant_name || '飞书项目企业未取得名称'}</span></span>
  return <ul className="grid gap-2">
    <Line label={change.action === 'registered' ? '登记空间' : change.action === 'uninstalled' ? '插件已卸载' : '停用空间'}>{space}</Line>
    <Line label="付费企业"><Tenants keys={[change.tenant_key || '']} data={data}/></Line>
    {change.action === 'registered' && <Line label="工作项类型"><SpaceTypes keys={change.work_item_type_keys} names={change.work_item_type_names}/></Line>}
  </ul>
}

function Header({change, current, revertable, onRevert}: {change: Change; current: number | null; revertable: boolean; onRevert: (change: Change) => void}) {
  const author = change.kind === 'space' && change.action === 'uninstalled' ? '飞书项目' : change.imported ? '导入' : change.author || '运营人员'
  const kinds = [...categoriesOf(change)].map(key => categories[key])
  return <div className="flex flex-wrap items-center justify-between gap-2">
    <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
      <time dateTime={change.created_at} className="tabular-nums">{time(change.created_at || '')}</time>
      <span className="text-muted-foreground">{author}</span>
      {kinds.map(kind => <Badge key={kind} variant="secondary">{kind}</Badge>)}
      {change.kind === 'model' && change.action && <Badge variant="outline">{modelActions[change.action as keyof typeof modelActions] || change.action}</Badge>}
      {change.kind === 'config' && <span className="text-xs text-muted-foreground tabular-nums">修订 {change.revision}{change.reverted_to ? ` · 撤回到修订 ${change.reverted_to}` : ''}</span>}
      {change.kind === 'config' && change.revision === current && <Badge variant="info">当前</Badge>}
    </p>
    {revertable && change.kind === 'config' && current !== null && change.revision !== current && <Button size="sm" variant="outline" aria-label={`撤回到修订 ${change.revision}`} onClick={() => onRevert(change)}>撤回到这一修订</Button>}
  </div>
}

/** The timeline, of all enterprises or of one; reverting is offered on the change log page only. */
export function Timeline({tenantKey, revertable = false, onDenied, round = 0}: {tenantKey?: string; revertable?: boolean; onDenied: () => void; round?: number}) {
  const path = `/ops/changes${tenantKey ? `?tenant=${encodeURIComponent(tenantKey)}` : ''}`
  const {data, loading, error, reload} = useOpsRead<Changes>(path, onDenied, '修改记录读取未完成。')
  const config = useOpsRead<Config>('/ops/config', onDenied, '配置读取未完成。')
  const [category, setCategory] = useState<Category | 'all'>('all'), [target, setTarget] = useState<{change: Change; current: number} | null>(null)
  const first = useRef(true)
  // The page's refresh reads the timeline again, keeping what is on screen meanwhile.
  useEffect(() => {if (first.current) {first.current = false; return} reload(); config.reload()}, [round])
  const current = config.data?.revision?.id ?? null
  const shown = useMemo(() => (data?.entries || []).filter(change => category === 'all' || categoriesOf(change).has(category)), [data, category])
  return <div className="space-y-3">
    <div className="flex flex-wrap items-center gap-2.5">
      <div className="w-40"><Select value={category} onValueChange={value => setCategory(value as Category | 'all')}><SelectTrigger aria-label="类别" className="w-full"><SelectValue/></SelectTrigger><SelectContent><SelectItem value="all">全部类别</SelectItem>{(Object.keys(categories) as Category[]).map(key => <SelectItem key={key} value={key}>{categories[key]}</SelectItem>)}</SelectContent></Select></div>
      {data && <span className="text-xs text-muted-foreground">{shown.length} 条 · 北京时间</span>}
    </div>
    {error && <Alert variant="destructive"><AlertTitle>修改记录读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取修改记录…" kind="table"/>}
    {data && !shown.length && <p className="py-12 text-center text-sm text-muted-foreground">{data.entries.length ? '这个类别下没有修改记录。' : tenantKey ? '还没有改过这家企业的设置。' : '还没有修改记录。'}</p>}
    {shown.length > 0 && <ol className="divide-y border-y">{shown.map(change => <li key={change.id} className="space-y-2 py-3.5">
      <Header change={change} current={current} revertable={revertable} onRevert={found => {if (current !== null) setTarget({change: found, current})}}/>
      {change.kind === 'config' && (change.imported ? <p className="text-xs text-muted-foreground">从部署清单和部署 Secret 导入的第一份配置。</p>
        : <ul className="grid gap-2">{change.migrated && <li className="text-xs text-muted-foreground">上线迁移：把部署清单里的准入名单搬进配置。</li>}{(change.items || []).map((item, index) => <ConfigItem key={index} item={item} data={data!}/>)}</ul>)}
      {change.kind === 'space' && <SpaceChange change={change} data={data!}/>}
      {change.kind === 'model' && <div className="space-y-2"><ul className="grid gap-2"><Line label="企业"><Tenants keys={[change.tenant_key || '']} data={data!}/></Line></ul><ChangeLines change={{before: change.before as never, after: change.after as never}}/></div>}
    </li>)}</ol>}
    {target && <RevertDialog target={target.change} current={target.current} items={config.data?.items} onDenied={onDenied} onClose={() => setTarget(null)} onSaved={result => {setTarget(null); showToast(`已撤回到修订 ${target.change.revision}，保存为修订 ${result.revision.id}。`); reload(); config.reload()}}/>}
  </div>
}

function RevertDialog({target, current, items, onDenied, onClose, onSaved}: {target: Change; current: number; items?: Config['items']; onDenied: () => void; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const {busy, failure, confirm, checked, setChecked, save} = useSave(onSaved)
  // Each change after the target, in the timeline's words: what this revert sets back, read from every enterprise's.
  const all = useOpsRead<Changes>('/ops/changes', onDenied, '修改记录读取未完成。')
  const later = (all.data?.entries || []).filter(change => change.kind === 'config' && (change.revision ?? 0) > (target.revision ?? 0) && !change.imported)
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>撤回到修订 {target.revision}</DialogTitle><DialogDescription>平台配置会恢复成修订 {target.revision} 的样子，保存为一份新的修订；各服务约 1 分钟内加载。之后的修订仍留在记录里。企业自带模型和飞书项目空间不受影响。</DialogDescription></DialogHeader>
      <div className="space-y-2">
        <p className="text-sm">修订 {(target.revision ?? 0) + 1}{current > (target.revision ?? 0) + 1 ? ` 到 ${current}` : ''} 的这些修改会被撤回：</p>
        {all.error && <p className="text-sm text-destructive">{all.error}</p>}
        {all.loading && !all.data && <p className="text-sm text-muted-foreground">正在读取要撤回的修改…</p>}
        {all.data && <ol className="max-h-72 space-y-2.5 overflow-y-auto rounded-md bg-muted px-3.5 py-3">{later.map(change => <li key={change.id} className="space-y-1.5">
          <p className="text-xs text-muted-foreground tabular-nums">修订 {change.revision} · {time(change.created_at || '')} · {change.author || '运营人员'}</p>
          <ul className="grid gap-1.5">{(change.items || []).map((item, index) => <ConfigItem key={index} item={item} data={all.data!}/>)}</ul>
        </li>)}</ol>}
      </div>
      {confirm && <SecretConfirm confirm={confirm} items={items} checked={checked} onChecked={setChecked}/>}
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button disabled={busy || Boolean(confirm && !checked)} onClick={() => void save('/ops/config/revert', 'POST', {base_revision: current, target_revision: target.revision})}>{busy ? '正在撤回…' : '撤回'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

/** The change log page: every enterprise's changes and the platform's, with reverting; narrowed to one enterprise on request. */
export function OpsChanges({onDenied}: {onDenied: () => void}) {
  const [round, setRound] = useState(0)
  const [tenant, setTenant] = useState(() => new URLSearchParams(location.search).get('tenant') || '')
  const all = useOpsRead<Changes>('/ops/changes', onDenied, '修改记录读取未完成。')
  useEffect(() => {document.title = '修改记录 · PPAP 运营后台'}, [])
  useEffect(() => {
    const changed = () => setTenant(new URLSearchParams(location.search).get('tenant') || '')
    window.addEventListener('popstate', changed); return () => window.removeEventListener('popstate', changed)
  }, [])
  const choose = (key: string) => {const url = new URL(location.href); if (key) url.searchParams.set('tenant', key); else url.searchParams.delete('tenant'); go(url.pathname + url.search, true)}
  const tenants = Object.entries(all.data?.tenants || {}).sort(([, a], [, b]) => (a || '￿').localeCompare(b || '￿', 'zh-CN'))
  return <section aria-labelledby="ops-changes-title" className="min-w-0 space-y-4 rounded-lg bg-card p-5 max-xl:p-4">
    <header className="flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-64 flex-1 space-y-1"><h1 id="ops-changes-title" className="sr-only">修改记录</h1><p className="text-xs text-muted-foreground">谁在什么时候改了什么，最新的在前。密钥只记指纹。平台配置的每次修改是一份完整的修订，可以撤回到某一修订；企业自带模型和飞书项目空间不撤回，要恢复就重新设置。</p></div>
      <div className="flex items-center gap-2">
        <div className="w-56"><Select value={tenant || 'all'} onValueChange={value => choose(value === 'all' ? '' : value)}><SelectTrigger aria-label="企业" className="w-full"><SelectValue/></SelectTrigger><SelectContent><SelectItem value="all">全部企业和平台</SelectItem>{tenant && !all.data?.tenants[tenant] && !tenants.some(([key]) => key === tenant) && <SelectItem value={tenant}>所选企业</SelectItem>}{tenants.map(([key, name]) => <SelectItem key={key} value={key}>{name || `未取得名称 · ${unnamedHint(key, all.data?.hints[key])}`}</SelectItem>)}</SelectContent></Select></div>
        <Refresh loading={all.loading} onClick={() => {all.reload(); setRound(value => value + 1)}} label="刷新修改记录"/>
      </div>
    </header>
    {tenant && <p className="text-xs text-muted-foreground">只看这家企业的：它的准入、免费额度、飞书项目空间和自带模型。<a href={tenantAddress(tenant)} className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go(tenantAddress(tenant))}}}>打开企业页</a></p>}
    <Timeline key={tenant} tenantKey={tenant || undefined} revertable onDenied={onDenied} round={round}/>
  </section>
}

