// 企业 (#390 step 1, #430): every enterprise over all history with what is set for it, then one enterprise's usage:
// initiators, files and legacy records. Each figure and badge is what that enterprise's own usage page states. The
// shared pieces of the back office (reads, writes, addresses, names, times) live here too.
import {useCallback, useEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode} from 'react'
import {apiUrl, request} from '../api'
import type {components} from '../generated/openapi'
import {iconArrowDown, iconArrowUp, iconArrowsRotate, iconCircleInfo, iconCopy, iconXmark} from '../components/icons'
import {Icon} from '../components/ui/icon'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Input} from '../components/ui/input'
import {Progress} from '../components/ui/progress'
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '../components/ui/select'
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '../components/ui/table'
import {Tooltip, TooltipContent, TooltipTrigger} from '../components/ui/tooltip'
import {Popover, PopoverContent, PopoverTrigger} from '../components/ui/popover'
import {Tabs, TabsContent, TabsList, TabsTrigger} from '../components/ui/tabs'
import {Pager} from '../components/pager'
import {Disclosure} from '../components/disclosure'
import {ReadSkeleton} from '../components/read-skeleton'
import {FileName} from '../journey/file-name'
import {cn} from '../lib/utils'
import {settlementLabels, settlementStates, settlementTones, usageTime} from '../audit/usage-contract'

type Overview = components['schemas']['OpsUsageOverview']
type Tenant = components['schemas']['OpsTenantUsage']
type Row = components['schemas']['OpsTenantRow']
type Detail = components['schemas']['OpsTenantUsageDetail']
type State = (typeof settlementStates)[number]

export const number = (value: number) => value.toLocaleString('zh-CN')
const zoneLabel = (zone: string) => ({'Asia/Shanghai': '北京时间'} as Record<string, string>)[zone] || zone
// Feishu Project is one entrance; everything else (web, Docs add-on, MCP, cards) comes through the Feishu app.
export const channelLabels = {meego: '飞书项目', other: '飞书应用'} as const
/** The back office shows times in Beijing time, to the minute. */
export const time = (value: string) => usageTime(value, 'Asia/Shanghai')
export const signInAgain = () => `${apiUrl}/login/feishu?return_to=${encodeURIComponent(location.href)}`

/** A write to the back office; its refusal keeps the server's detail so the dialog can say what to do. */
export async function write<T = unknown>(path: string, method: 'PUT' | 'POST', body: unknown): Promise<T> {
  const response = await fetch(apiUrl + path, {method, credentials: 'include', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})
  const result = await response.json().catch(() => ({}))
  if (!response.ok) throw Object.assign(new Error(result.error || 'write_failed'), {...result, code: result.error, status: response.status})
  return result as T
}

/** A table that bleeds to the card's edges on wide screens. */
export const Bleed = ({children}: {children: ReactNode}) => <div className="-mx-5 border-t max-xl:-mx-4 max-md:mx-0 max-md:border-t-0">{children}</div>

export const plainClick = (event: MouseEvent) => event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey

export function go(url: string, replace = false) {
  history[replace ? 'replaceState' : 'pushState'](null, '', url)
  window.dispatchEvent(new PopStateEvent('popstate'))
}
// Back-office pages whose address would otherwise read as an enterprise.
const reserved = new Set(['config', 'changes', 'operators', 'people', 'running'])
/** An enterprise's page, on one of its tabs (usage when none is named). */
export const tenantAddress = (key: string, tab?: 'entries' | 'settings' | 'changes') => `/ops/${encodeURIComponent(key)}${tab ? `?tab=${tab}` : ''}`
export function readTenant() {
  const match = /^\/ops\/([^/]+)\/?$/.exec(location.pathname)
  return match && !reserved.has(match[1]) ? decodeURIComponent(match[1]) : null
}
export function writeParams(update: Record<string, string>) {
  const url = new URL(location.href)
  for (const [key, value] of Object.entries(update)) {if (value) url.searchParams.set(key, value); else url.searchParams.delete(key)}
  go(url.pathname + url.search, true)
}

/** The page's open tab, kept in the address (?tab=) so a reload or a link opens the same one; the first is the default. */
export function useTab<T extends string>(tabs: readonly T[]): [T, (tab: string) => void] {
  const read = useCallback(() => new URLSearchParams(location.search).get('tab') || '', [])
  const [value, setValue] = useState(read)
  useEffect(() => {
    const changed = () => setValue(read())
    window.addEventListener('popstate', changed); return () => window.removeEventListener('popstate', changed)
  }, [read])
  const tab = tabs.find(name => name === value) || tabs[0]
  return [tab, useCallback((next: string) => writeParams({tab: next === tabs[0] ? '' : next}), [tabs])]
}

/** One read of the back office: the last good answer stays on screen while a refresh runs or fails. */
export function useOpsRead<T>(path: string, onDenied: () => void, failure = '用量读取未完成。') {
  const denied = useRef(onDenied)
  useEffect(() => {denied.current = onDenied}, [onDenied])
  const [data, setData] = useState<T | null>(null), [loading, setLoading] = useState(true), [error, setError] = useState(''), [missing, setMissing] = useState<'' | 'absent' | 'legacy'>(''), [revision, setRevision] = useState(0)
  const epoch = useRef(0)
  useEffect(() => {
    const run = ++epoch.current
    setLoading(true); setError('')
    void request<T>(path).then(next => {if (epoch.current === run) {setData(next); setMissing('')}}).catch(cause => {
      if (epoch.current !== run) return
      const status = (cause as {status?: number}).status
      if (status === 403) denied.current()
      else if (status === 404) {setMissing((cause as {code?: string}).code === 'legacy_unavailable' ? 'legacy' : 'absent'); setData(null)}
      else if (status !== 401) setError(cause instanceof Error ? cause.message : failure)
    }).finally(() => {if (epoch.current === run) setLoading(false)})
    return () => {epoch.current += 1}
  }, [path, revision, failure])
  return {data, loading, error, missing, reload: useCallback(() => setRevision(value => value + 1), [])}
}

export function Refresh({loading, onClick, label}: {loading: boolean; onClick: () => void; label: string}) {
  // Busy, not disabled: a read in the background must not take the keyboard focus away from it.
  return <Button variant="outline" type="button" size="icon-sm" aria-label={label} aria-disabled={loading || undefined} onClick={() => {if (!loading) onClick()}}><Icon icon={iconArrowsRotate} className={cn(loading && 'animate-spin motion-reduce:animate-none')}/></Button>
}

function AsOf({value, timezone, children}: {value: string; timezone: string; children?: ReactNode}) {
  return <p className="text-xs text-muted-foreground">全部历史 · {zoneLabel(timezone)} · <time dateTime={value}>更新于 {usageTime(value, timezone)}</time>{children}</p>
}

export const tenantName = (tenant: Pick<Tenant, 'name'>) => tenant.name || '未取得名称'

const effortWords: Record<string, string> = {none: '不推理', minimal: '最少', low: '低', medium: '中', high: '高', xhigh: '最高'}
/** A reasoning effort in words, with the value the model service is sent. */
/** Reasoning efforts a direct model call accepts; the deep mode takes only the last four and defaults to medium. */
export const directEfforts = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']
export const deepEfforts = ['low', 'medium', 'high', 'xhigh']
export const effortName = (effort: string) => effortWords[effort] ? `${effortWords[effort]}（${effort}）` : effort

/** Identifiers to check a name against with a customer: behind a button next to the name, selectable and copyable. */
export function Identifiers({label, rows}: {label: string; rows: {name: string; value: string}[]}) {
  const [copied, setCopied] = useState('')
  async function copy(value: string) {
    try {await navigator.clipboard.writeText(value); setCopied(value)} catch {setCopied('')}
  }
  return <Popover onOpenChange={() => setCopied('')}>
    <PopoverTrigger asChild><Button type="button" variant="ghost" size="icon-xs" aria-label={label}><Icon icon={iconCircleInfo} className="text-muted-foreground"/></Button></PopoverTrigger>
    <PopoverContent><div className="grid gap-2.5">{rows.map(row => <div key={row.name} className="grid gap-0.5">
      <span className="text-xs text-muted-foreground">{row.name}</span>
      <span className="flex items-center gap-1"><span className="min-w-0 flex-1 font-mono text-xs break-all select-all">{row.value}</span><Button type="button" variant="ghost" size="icon-xs" aria-label={`复制${row.name}`} onClick={() => void copy(row.value)}><Icon icon={iconCopy}/></Button></span>
      {copied === row.value && <span role="status" className="text-xs text-success">已复制</span>}
    </div>)}</div></PopoverContent>
  </Popover>
}

/** The enterprise's Feishu key: supplementary, behind a button next to its name. */
export function TenantKey({tenant}: {tenant: Pick<Tenant, 'tenant_key' | 'name'>}) {
  return <Identifiers label={`${tenantName(tenant)}的飞书企业标识`} rows={[{name: '飞书企业标识', value: tenant.tenant_key}]}/>
}

/** What tells apart enterprises without a Feishu name: a space it pays for or who signed in from it, else the end of its identifier. */
export const unnamedHint = (key: string, hint?: string | null) => hint || `标识尾号 ${key.slice(-4)}`

/** The enterprise's Feishu name, or that none was found, linking to its page when it has one. */
export function TenantName({tenant, href, hint}: {tenant: Pick<Tenant, 'tenant_key' | 'name'>; href?: string; hint?: string | null}) {
  const name = tenantName(tenant)
  return <span className="inline-flex min-w-0 flex-wrap items-center gap-0.5">
    {href ? <a href={href} title={name} className="min-w-0 whitespace-normal [overflow-wrap:anywhere] text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go(href)}}}>{name}</a> : <span title={name} className="min-w-0 whitespace-normal [overflow-wrap:anywhere]">{name}</span>}
    <TenantKey tenant={tenant}/>
    {!tenant.name && <span className="text-xs text-muted-foreground">{unnamedHint(tenant.tenant_key, hint)}</span>}
  </span>
}

/** Points not yet settled (to charge, being charged, unconfirmed) read as a warning. */
const owed = (state: string, points: number) => points > 0 && (state === 'pending' || state === 'processing' || state === 'unknown') ? 'text-warning' : undefined

function Amount({points, count, unit = '份', tone}: {points: number; count?: number; unit?: string; tone?: string}) {
  if (!points && !count) return <span className="text-muted-foreground tabular-nums">0</span>
  return <span className="tabular-nums max-md:inline-flex max-md:gap-2"><span className={cn('block', tone)}>{number(points)} 点</span>{count !== undefined && <span className="block text-xs text-muted-foreground">{number(count)} {unit}</span>}</span>
}

function FreeQuota({free}: {free: Tenant['free']}) {
  if (!free) return <span className="text-muted-foreground">未取得</span>
  if (!free.total) return <span className="text-muted-foreground">无免费额度</span>
  return <span className="grid min-w-32 gap-1.5 max-md:min-w-0 max-md:flex-1">
    <span className="tabular-nums">{number(free.used)} / {number(free.total)}{free.used >= free.total && <span className="ml-1 text-xs text-warning">已用完</span>}</span>
    <Progress aria-label="免费额度已用比例" value={Math.min(100, free.used / free.total * 100)}/>
  </span>
}

function Channels({tenant}: {tenant: Tenant}) {
  if (!tenant.current) return <span className="text-xs text-muted-foreground">0</span>
  const text = (key: keyof typeof channelLabels) => `${channelLabels[key]} ${tenant.channels[key] ? `${number(tenant.channels[key])} 点` : '0'}`
  return <span className="grid gap-0.5 text-xs tabular-nums max-md:flex max-md:gap-3"><span>{text('meego')}</span><span className="text-muted-foreground">{text('other')}</span></span>
}

function LegacyPaid({legacy}: {legacy: Tenant['legacy']}) {
  if (legacy.paid_count === null || legacy.paid_points === null) return <span className="text-xs text-muted-foreground">暂时读不到</span>
  return <Amount points={legacy.paid_points} count={legacy.paid_count} unit="条"/>
}

const pageSize = 10
const views = ['all', 'unsettled', 'exhausted'] as const
type View = (typeof views)[number]
const sortKeys = ['charged', 'pending', 'processing', 'unknown', 'free', 'legacy'] as const
type SortKey = (typeof sortKeys)[number]
const unsettled = (tenant: Tenant) => tenant.states.pending.count + tenant.states.processing.count + tenant.states.unknown.count > 0 || tenant.unattributed_points > 0
const exhausted = (tenant: Tenant) => Boolean(tenant.free && tenant.free.total > 0 && tenant.free.used >= tenant.free.total)
const sortValue = (tenant: Tenant, key: SortKey) => key === 'free' ? tenant.free?.used ?? -1 : key === 'legacy' ? tenant.legacy.paid_points ?? -1 : tenant.states[key].points

/** What is set for an enterprise, in a few words: admitted or not, then only what differs from the default. */
function SettingsCell({settings}: {settings: Row['settings']}) {
  return <span className="grid gap-1 text-xs max-md:flex max-md:flex-wrap max-md:gap-2">
    <span>{settings.admitted ? <Badge variant="success">已开通</Badge> : <Badge variant="outline">未开通</Badge>}</span>
    {settings.quota_points !== null && <span>单独额度 <span className="tabular-nums">{number(settings.quota_points)}</span> 点</span>}
    {settings.own_model && <span>自带模型</span>}
    {settings.spaces > 0 && <span>飞书项目空间 <span className="tabular-nums">{settings.spaces}</span> 个</span>}
  </span>
}

export let overviewQuery = ''
export function UsageOverview({address, onDenied, onAdmit}: {address: string; onDenied: () => void; onAdmit: (requests: Overview['access_requests']) => void}) {
  useEffect(() => {overviewQuery = address}, [address])
  const {data, loading, error, reload} = useOpsRead<Overview>('/ops/usage', onDenied)
  const params = new URLSearchParams(address)
  const view: View = views.find(value => value === params.get('view')) || 'all'
  const sort: SortKey = sortKeys.find(value => value === params.get('sort')) || 'charged'
  const ascending = params.get('order') === 'asc'
  const [search, setSearch] = useState(() => params.get('q') || '')
  const query = (params.get('q') || '').trim().toLocaleLowerCase()
  const rows = useMemo(() => {
    if (!data) return []
    const matching = data.tenants.filter(tenant => (view === 'all' || view === 'unsettled' && unsettled(tenant) || view === 'exhausted' && exhausted(tenant)) && (!query || `${tenant.name || ''} ${tenant.tenant_key} ${tenant.name ? '' : unnamedHint(tenant.tenant_key, tenant.hint)}`.toLocaleLowerCase().includes(query)))
    return matching.sort((a, b) => (ascending ? 1 : -1) * (sortValue(a, sort) - sortValue(b, sort)) || b.points - a.points || (b.legacy.paid_points ?? 0) - (a.legacy.paid_points ?? 0))
  }, [data, view, query, sort, ascending])
  const counts = data ? {all: data.tenants.length, unsettled: data.tenants.filter(unsettled).length, exhausted: data.tenants.filter(exhausted).length} : null
  const pages = Math.max(1, Math.ceil(rows.length / pageSize))
  const page = Math.min(pages, Math.max(1, Number(params.get('page')) || 1))
  const filter = (update: Record<string, string>) => writeParams({...update, page: ''})
  const head = (key: SortKey, label: string, numeric = true) => <TableHead className={cn(numeric ? 'text-right' : 'min-w-36')} aria-sort={sort === key ? ascending ? 'ascending' : 'descending' : undefined}>
    <Button type="button" variant="quiet" size="inline" onClick={() => filter({sort: key === 'charged' ? '' : key, order: sort === key && !ascending ? 'asc' : ''})}><span className={cn(sort === key && 'text-foreground')}>{label}</span>{sort === key && <Icon icon={ascending ? iconArrowUp : iconArrowDown} className="text-foreground"/>}</Button>
  </TableHead>
  return <section aria-labelledby="ops-usage-title" className="min-w-0 space-y-3.5 rounded-lg bg-card p-5 max-xl:p-4">
    <h1 id="ops-usage-title" className="sr-only">企业</h1>
    {data && data.access_requests.length > 0 && <Alert><AlertTitle>{data.access_requests.length} 家企业登录被拒：还没开通准入</AlertTitle><AlertDescription><p>这些企业的人用飞书登录 PPAP 时被拒。核对后可以为它们开通。</p><Button variant="outline" size="sm" onClick={() => onAdmit(data.access_requests)}>查看并开通</Button></AlertDescription></Alert>}
    {data && !data.legacy.available && <Alert><AlertTitle>旧版记录暂时读不到</AlertTitle><AlertDescription><p>旧版付费暂缺；只有旧版付费记录的企业暂未列出。新版的用量不受影响。</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {error && <Alert variant="destructive"><AlertTitle>用量读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取用量</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取各企业用量…" kind="table"/>}
    {data && counts && <Tabs value={view} onValueChange={value => filter({view: value === 'all' ? '' : value})}>
      <form role="search" aria-label="筛选企业" className="flex flex-wrap items-center gap-2.5" onSubmit={event => {event.preventDefault(); filter({q: search.trim()})}}>
        <TabsList aria-label="企业范围"><TabsTrigger value="all">全部企业 {counts.all}</TabsTrigger><TabsTrigger value="unsettled">有未结清 {counts.unsettled}</TabsTrigger><TabsTrigger value="exhausted">免费额度已用完 {counts.exhausted}</TabsTrigger></TabsList>
        <Input type="search" aria-label="搜索企业名称" placeholder="搜索企业名称" className="w-60 max-md:w-full" value={search} onChange={event => {setSearch(event.target.value); if (!event.target.value) filter({q: ''})}}/>
        <div className="ml-auto flex items-center gap-2"><AsOf value={data.as_of} timezone={data.timezone}/><Button type="button" size="sm" variant="outline" onClick={() => onAdmit(data.access_requests)}>开通企业</Button><Refresh loading={loading} onClick={reload} label="刷新企业"/></div>
      </form>
      <TabsContent value={view} tabIndex={-1} className="mt-1.5"><div className="space-y-3.5">
      <div className="-mx-5 overflow-hidden border-t max-xl:-mx-4 max-md:mx-0 max-md:border-t-0">{rows.length ? <Table stack="phone" bleed aria-label="各企业用量" className="min-w-[64rem] max-md:min-w-0">
      <TableHeader variant="muted"><TableRow interactive={false}><TableHead className="min-w-48">企业</TableHead>{head('charged', '已扣费')}{head('pending', '待扣费')}{head('processing', '扣费处理中')}{head('unknown', '待确认')}{head('free', '免费额度 已用 / 总额', false)}<TableHead>入口</TableHead>{head('legacy', '旧版付费')}<TableHead className="min-w-32">设置</TableHead></TableRow></TableHeader>
      <TableBody>{rows.slice((page - 1) * pageSize, page * pageSize).map(tenant => <TableRow key={tenant.tenant_key}>
        <TableCell lead className="align-top max-w-64 whitespace-normal"><TenantName tenant={tenant} hint={tenant.hint} href={tenantAddress(tenant.tenant_key)}/>{!tenant.current && <p className="text-xs text-muted-foreground">{tenant.legacy.paid_count || tenant.legacy.trial_points ? '没用过新版' : '还没有用量'}</p>}</TableCell>
        {(['charged', 'pending', 'processing', 'unknown'] as const).map(state => <TableCell key={state} label={settlementLabels[state]} className="align-top text-right"><Amount points={tenant.states[state].points} count={tenant.states[state].count} tone={owed(state, tenant.states[state].points)}/>{state === 'unknown' && tenant.unattributed_points > 0 && <span className="block text-xs text-warning">另 {number(tenant.unattributed_points)} 点未对应到文件</span>}</TableCell>)}
        <TableCell className="align-top" label="免费额度 已用 / 总额"><FreeQuota free={tenant.free}/></TableCell>
        <TableCell className="align-top" label="入口"><Channels tenant={tenant}/></TableCell>
        <TableCell label="旧版付费" className="align-top text-right"><LegacyPaid legacy={tenant.legacy}/></TableCell>
        <TableCell label="设置" className="align-top"><SettingsCell settings={tenant.settings}/></TableCell>
      </TableRow>)}</TableBody>
    </Table> : <p className="py-12 text-center text-sm text-muted-foreground">{data.tenants.length ? '当前筛选下没有企业。' : '还没有企业。'}</p>}</div>
      {rows.length > 0 && <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-muted-foreground">点企业名称查看用量、入口、设置和修改记录。列出有用量或有设置的企业；关闭了准入、又没有用量的企业不在列表里，要重新开通就点「开通企业」：在登录被拒的企业里选，或填它的飞书企业标识{data.legacy.unassigned_count ? `。旧版另有 ${number(data.legacy.unassigned_count)} 条付费记录没有企业标识，未计入任何企业。` : ''}</p>
        {rows.length > pageSize && <Pager total={rows.length} page={page} onPage={value => writeParams({page: value === 1 ? '' : String(value)})}/>}
      </div>}
      </div></TabsContent>
    </Tabs>}
  </section>
}

function Metric({title, wide = false, children, note}: {title: string; wide?: boolean; children: ReactNode; note?: ReactNode}) {
  return <div role="group" aria-label={title} className={cn('flex min-w-0 flex-1 flex-col gap-1 rounded-md bg-muted px-3.5 py-3', wide ? 'basis-55' : 'basis-36')}><p className="text-xs text-muted-foreground">{title}</p>{children}{note && <p className="text-xs text-muted-foreground">{note}</p>}</div>
}
/** 3,120 点 · 78 份; nothing owed reads as a bare 0. */
const Big = ({points, count, tone}: {points: number; count: number; tone?: string}) => <p className={cn('text-2xl leading-tight font-semibold tabular-nums', tone)}>{number(points)}{(points > 0 || count > 0) && <span className="text-xs font-normal text-muted-foreground"> 点{count > 0 && ` · ${number(count)} 份`}</span>}</p>

function FreeMetric({tenant}: {tenant: Tenant}) {
  const {free} = tenant
  const trial = tenant.legacy.trial_points
  // Used never passes the total; when legacy and current trial use together would, say the total is what counts.
  const capped = free && free.total > 0 && trial + tenant.states.trial.points > free.total
  const legacy = trial ? `含旧版试用 ${number(trial)} 点${capped ? `，已用按总额计 ${number(free.total)} 点` : ''}` : null
  if (!free || !free.total) return <Metric title="免费额度" wide note={legacy}><p className="text-sm text-muted-foreground">{free ? '无免费额度' : '未取得'}</p></Metric>
  const used = free.used >= free.total
  return <Metric title="免费额度 已用 / 总额" wide note={[used ? '已用完' : null, legacy].filter(Boolean).join(' · ') || null}>
    <p className="text-2xl leading-tight font-semibold tabular-nums">{number(free.used)} / {number(free.total)}<span className="text-xs font-normal text-muted-foreground"> 点</span></p>
    <Progress aria-label="免费额度已用比例" value={Math.min(100, free.used / free.total * 100)}/>
  </Metric>
}

/** An enterprise's usage tab: its states and free points, its initiators and files, and its legacy records. */
export function TenantUsage({tenantKey, address, onDenied}: {tenantKey: string; address: string; onDenied: () => void}) {
  const {data, loading, error, missing, reload} = useOpsRead<Detail>(`/ops/usage/${encodeURIComponent(tenantKey)}`, onDenied)
  const tenant = data?.tenant
  return <div className="space-y-5">
    {error && <Alert variant="destructive"><AlertTitle>用量读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取用量</Button></AlertDescription></Alert>}
    {missing === 'absent' && <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">这家企业在新版和旧版都还没有用量记录。</p>}
    {missing === 'legacy' && <Alert><AlertDescription><p>新版没有这家企业的用量记录，旧版记录暂时读不到。</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && !missing && <ReadSkeleton label="正在读取企业用量…" kind="detail"/>}
    {tenant && data && <>
      <div className="space-y-2.5">
        <AsOf value={data.as_of} timezone={data.timezone}>{tenant.current && <> · 入口：飞书项目 {number(tenant.channels.meego)} 点，飞书应用 {number(tenant.channels.other)} 点</>}</AsOf>
        <div className="flex flex-wrap gap-2.5">
          {tenant.current ? <>
            {(['charged', 'pending', 'processing', 'unknown', 'trial'] as const).map(state => <Metric key={state} title={settlementLabels[state]}><Big points={tenant.states[state].points} count={tenant.states[state].count} tone={owed(state, tenant.states[state].points)}/></Metric>)}
            <FreeMetric tenant={tenant}/>
          </> : <><FreeMetric tenant={tenant}/><p className="flex-2 basis-80 self-center text-sm text-muted-foreground">这家企业没用过新版，只有旧版记录和免费额度。</p></>}
        </div>
      </div>
      {tenant.unattributed_points > 0 && <Alert><AlertTitle>另有 {number(tenant.unattributed_points)} 点历史费用待确认</AlertTitle><AlertDescription>这部分费用没有关联到单份文件，已保留在原账本；上方各状态只统计能对应到文件的费用。</AlertDescription></Alert>}
      {tenant.current && <Files detail={data} address={address}/>}
      <LegacyRecords detail={data} loading={loading} onReload={reload}/>
    </>}
  </div>
}

/** A column's explanation, said once in its header instead of on every row. */
function HeadNote({label, children}: {label: string; children: ReactNode}) {
  return <span className="inline-flex items-center gap-0.5">{label}<Popover><PopoverTrigger asChild><Button type="button" variant="ghost" size="icon-xs" aria-label={`${label}的说明`}><Icon icon={iconCircleInfo} className="text-muted-foreground"/></Button></PopoverTrigger><PopoverContent className="w-80">{children}</PopoverContent></Popover></span>
}

function Files({detail, address}: {detail: Detail; address: string}) {
  const params = new URLSearchParams(address)
  const initiator = params.get('initiator') || ''
  const settlement = settlementStates.find(state => state === params.get('settlement')) || ''
  const channel = params.get('channel') === 'meego' || params.get('channel') === 'other' ? params.get('channel') as 'meego' | 'other' : ''
  const query = (params.get('q') || '').trim().toLocaleLowerCase()
  const [search, setSearch] = useState(() => params.get('q') || '')
  const files = useMemo(() => detail.files.filter(row => (!initiator || row.initiator === initiator) && (!settlement || row.settlement.state === settlement) && (!channel || row.channel === channel) && (!query || row.filename.toLocaleLowerCase().includes(query))).sort((a, b) => b.occurred_at.localeCompare(a.occurred_at) || a.usage_id.localeCompare(b.usage_id)), [detail.files, initiator, settlement, channel, query])
  const pages = Math.max(1, Math.ceil(files.length / pageSize)), requested = Number(params.get('page')) || 1
  const page = Math.min(pages, Math.max(1, requested))
  const filesRef = useRef<HTMLElement>(null), filesHeading = useRef<HTMLHeadingElement>(null)
  const filter = (update: Record<string, string>) => writeParams({...update, page: ''})
  // Choosing an initiator shows that person's files; reading and the keyboard both continue there.
  function choose(name: string) {
    filter({initiator: initiator === name ? '' : name})
    filesRef.current?.scrollIntoView({block: 'start'})
    filesHeading.current?.focus({preventScroll: true})
  }
  const zone = detail.timezone
  return <>
    <section aria-labelledby="ops-initiators" className="min-w-0 space-y-3">
      <h2 id="ops-initiators" className="text-lg font-medium">发起人 <span className="text-sm font-normal text-muted-foreground">{detail.initiators.length}</span></h2>
      {detail.initiators.length ? <div className="-mx-5 overflow-hidden border-t max-xl:-mx-4 max-md:mx-0 max-md:border-t-0"><Table stack="phone" bleed aria-label="按发起人的用量" className="min-w-[56rem] max-md:min-w-0">
        <TableHeader variant="muted"><TableRow interactive={false}><TableHead>发起人</TableHead><TableHead className="text-right">份数</TableHead>{settlementStates.map(state => <TableHead key={state} className="text-right">{settlementLabels[state]}</TableHead>)}<TableHead className="text-right">合计</TableHead></TableRow></TableHeader>
        <TableBody>{detail.initiators.map(person => <TableRow key={person.name} data-state={initiator === person.name ? 'selected' : undefined}>
          <TableCell className="align-top" lead><Button type="button" variant="link" size="inline" aria-pressed={initiator === person.name} onClick={() => choose(person.name)}><span className={cn(initiator === person.name && 'font-medium')}>{person.name}{initiator === person.name && <span aria-hidden="true"> · 已选</span>}</span></Button></TableCell>
          <TableCell label="份数" className="align-top text-right"><span className="tabular-nums">{number(person.file_count)}</span></TableCell>
          {settlementStates.map(state => <TableCell key={state} label={settlementLabels[state]} className="align-top text-right"><Amount points={person.states[state].points} tone={owed(state, person.states[state].points)}/></TableCell>)}
          <TableCell label="合计" className="align-top text-right"><span className="tabular-nums">{number(person.points)} 点</span></TableCell>
        </TableRow>)}</TableBody>
      </Table></div> : <p className="text-sm text-muted-foreground">还没有能对应到文件的审核用量。</p>}
    </section>
    <section ref={filesRef} aria-labelledby="ops-files" className="min-w-0 scroll-mt-16 space-y-3">
      <div className="flex flex-wrap items-center gap-2.5">
      <h2 id="ops-files" ref={filesHeading} tabIndex={-1} className="rounded-sm text-lg font-medium focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none">逐份文件 <span className="text-sm font-normal text-muted-foreground">{files.length}</span></h2>
      <form role="search" aria-label="筛选文件" className="flex flex-wrap items-center gap-2.5" onSubmit={event => {event.preventDefault(); filter({q: search.trim()})}}>
        {initiator && <Button type="button" variant="soft" size="xs" aria-label={`发起人：${initiator}，清除这个筛选`} onClick={() => filter({initiator: ''})}>发起人：{initiator}<Icon icon={iconXmark}/></Button>}
        <div className="w-36"><Select value={settlement || 'all'} onValueChange={value => filter({settlement: value === 'all' ? '' : value})}><SelectTrigger aria-label="扣费状态" className="w-full"><SelectValue/></SelectTrigger><SelectContent><SelectItem value="all">全部扣费状态</SelectItem>{settlementStates.map(state => <SelectItem key={state} value={state}>{settlementLabels[state]}</SelectItem>)}</SelectContent></Select></div>
        <div className="w-32"><Select value={channel || 'all'} onValueChange={value => filter({channel: value === 'all' ? '' : value})}><SelectTrigger aria-label="入口" className="w-full"><SelectValue/></SelectTrigger><SelectContent><SelectItem value="all">全部入口</SelectItem><SelectItem value="meego">飞书项目</SelectItem><SelectItem value="other">飞书应用</SelectItem></SelectContent></Select></div>
        <Input type="search" aria-label="搜索文件名" placeholder="搜索文件名" className="w-50 max-md:w-full" value={search} onChange={event => {setSearch(event.target.value); if (!event.target.value) filter({q: ''})}}/>
      </form>
      </div>
      <div className="-mx-5 overflow-hidden border-t max-xl:-mx-4 max-md:mx-0 max-md:border-t-0">{files.length ? <Table stack="phone" bleed aria-label="逐份文件用量" className="min-w-[60rem] max-md:min-w-0">
        <TableHeader variant="muted"><TableRow interactive={false}><TableHead className="w-40">时间</TableHead><TableHead>文件名称</TableHead>{!initiator && <TableHead>发起人</TableHead>}<TableHead>入口</TableHead><TableHead><HeadNote label="扣费状态">待扣费：付费部分还没上报飞书。扣费处理中：在等飞书的用量回执。待确认：实际扣了多少还没核实（飞书已接收上报、PPAP 拿不到扣费凭据，或凭据不完整），PPAP 不能自动对账，以飞书那边的扣费记录为准核对。</HeadNote></TableHead><TableHead className="text-right">扣费点数</TableHead><TableHead><HeadNote label="飞书订单号">全部用免费额度的文件没有飞书订单；还没扣费或待确认的文件，取得可核对的订单号后才显示。</HeadNote></TableHead></TableRow></TableHeader>
        <TableBody>{files.slice((page - 1) * pageSize, page * pageSize).map(row => <TableRow key={row.usage_id}>
          <TableCell label="时间" className="align-top whitespace-nowrap"><span className="text-muted-foreground tabular-nums md:block"><time dateTime={row.occurred_at}>{usageTime(row.occurred_at, zone)}</time>{row.debited_at && <span className="mt-1 block text-xs">扣费 <time dateTime={row.debited_at}>{debitTime(row.occurred_at, row.debited_at, zone)}</time></span>}</span></TableCell>
          <TableCell lead className="align-top min-w-48 max-w-72 whitespace-normal"><FileName name={row.filename} colored/>{row.audit_sequence !== null && <p className="mt-1 text-xs text-muted-foreground">第 {row.audit_sequence} 次审核</p>}</TableCell>
          {!initiator && <TableCell className="align-top" label="发起人">{row.initiator}</TableCell>}
          <TableCell className="align-top" label="入口">{channelLabels[row.channel]}</TableCell>
          <TableCell label="扣费状态" className="align-top max-w-56 whitespace-normal"><Badge variant={settlementTones[row.settlement.state as State]}>{settlementLabels[row.settlement.state as State]}</Badge>{row.settlement.reason && <p className="mt-1 text-xs text-muted-foreground">{row.settlement.reason}</p>}</TableCell>
          <TableCell label="扣费点数" className="align-top whitespace-normal text-right"><p className="tabular-nums max-md:inline">{row.points}</p><p className="text-xs text-muted-foreground">{split(row)}</p></TableCell>
          <TableCell label="飞书订单号" className="align-top max-w-48 whitespace-normal">{row.orders.length ? <span className="grid gap-0.5 font-mono text-xs">{row.orders.map(order => <span key={order.order_id} className="break-all">{order.order_id}</span>)}</span> : <span className="text-xs text-muted-foreground">{row.order_reason || '—'}</span>}</TableCell>
        </TableRow>)}</TableBody>
      </Table> : <p className="py-12 text-center text-sm text-muted-foreground">当前筛选下没有文件。</p>}</div>
      {files.length > pageSize && <Pager total={files.length} page={page} onPage={value => writeParams({page: value === 1 ? '' : String(value)})}/>}
    </section>
  </>
}

/** The charge time, written as a time alone when it falls on the day the file was accepted. */
function debitTime(occurred: string, debited: string, zone: string) {
  const at = usageTime(debited, zone)
  return at.slice(0, 10) === usageTime(occurred, zone).slice(0, 10) ? at.slice(11) : at
}

/** 免费 40 / 付费 40: the pools a file drew on; a charge not yet settled says nothing beyond its status. */
function split(row: Detail['files'][number]) {
  const {free_points: free, paid_points: paid, reason} = row.allocation
  if (free === null || paid === null) return reason
  if (!free && row.settlement.state !== 'charged') return null
  return [free ? `免费 ${free}` : '', paid ? `付费 ${paid}` : ''].filter(Boolean).join(' · ')
}

function LegacyRecords({detail, loading, onReload}: {detail: Detail; loading: boolean; onReload: () => void}) {
  const {legacy} = detail.tenant, records = detail.legacy_records
  const [page, setPage] = useState(1)
  return <section aria-labelledby="ops-legacy" className="min-w-0 space-y-2.5 border-t pt-5">
    <h2 id="ops-legacy" className="text-lg font-medium">旧版 PPAP</h2>
    {records === null || legacy.paid_count === null || legacy.paid_points === null ? <Alert><AlertTitle>旧版记录暂时读不到</AlertTitle><AlertDescription><p>旧版付费暂缺，新版的用量不受影响。</p><Button variant="outline" size="sm" disabled={loading} onClick={onReload}>重新读取</Button></AlertDescription></Alert> : <>
      <dl className="flex flex-wrap gap-x-8 gap-y-2 text-sm">
        <div className="flex items-baseline gap-3"><dt className="text-muted-foreground">旧版付费</dt><dd className="tabular-nums"><b className="font-semibold">{number(legacy.paid_points)} 点</b> · {number(legacy.paid_count)} 条</dd></div>
        <div className="flex items-baseline gap-3"><dt className="text-muted-foreground">旧版试用</dt><dd className="tabular-nums"><b className="font-semibold">{number(legacy.trial_points)} 点</b>{legacy.trial_points > 0 && <span className="text-xs text-muted-foreground"> 已计入上方免费额度已用，已用不超过总额</span>}</dd></div>
      </dl>
      {records.length > 0 && <Disclosure summary={`展开旧版付费记录（${number(records.length)} 条）`}>
        <div className="max-w-md overflow-hidden rounded-md border"><Table aria-label="旧版付费记录"><TableHeader variant="muted"><TableRow interactive={false}><TableHead>操作时间</TableHead><TableHead className="text-right">点数</TableHead></TableRow></TableHeader>
          <TableBody>{records.slice((page - 1) * pageSize, page * pageSize).map((row, index) => <TableRow key={`${row.occurred_at}-${index}`}><TableCell className="align-top">{row.occurred_at ? <time className="tabular-nums" dateTime={row.occurred_at}>{usageTime(row.occurred_at, detail.timezone)}</time> : <span className="text-muted-foreground">时间未记录</span>}</TableCell><TableCell className="align-top text-right"><span className="tabular-nums">{row.points === null ? '—' : number(row.points)}</span></TableCell></TableRow>)}</TableBody>
        </Table></div>
        {records.length > pageSize && <Pager className="max-w-md" total={records.length} page={page} onPage={setPage}/>}
      </Disclosure>}
      {records.length > 0 && <p className="text-xs text-muted-foreground">逐条只有时间（北京时间）和点数，旧版没有使用人和文件名。</p>}
    </>}
  </section>
}
