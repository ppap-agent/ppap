// 用量与扣费 (#390 step 1): every enterprise over all history, then one enterprise's initiators, files and legacy records.
// Each figure is what that enterprise's own usage page states; words and badges follow that page.
import {useCallback, useEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode} from 'react'
import {request} from '../api'
import type {components} from '../generated/openapi'
import {iconArrowsRotate, iconChevronDown, iconChevronUp, iconCircleInfo, iconMagnifyingGlass, iconXmark} from '../components/icons'
import {Icon} from '../components/ui/icon'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Input} from '../components/ui/input'
import {Progress} from '../components/ui/progress'
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '../components/ui/select'
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '../components/ui/table'
import {Tooltip, TooltipContent, TooltipTrigger} from '../components/ui/tooltip'
import {Segmented} from '../components/segmented'
import {Pager} from '../components/pager'
import {Disclosure} from '../components/disclosure'
import {ReadSkeleton} from '../components/read-skeleton'
import {FileName} from '../journey/file-name'
import {cn} from '../lib/utils'
import {settlementLabels, settlementStates, settlementTones, usageTime} from '../audit/usage-contract'

type Overview = components['schemas']['OpsUsageOverview']
type Tenant = components['schemas']['OpsTenantUsage']
type Detail = components['schemas']['OpsTenantUsageDetail']
type State = (typeof settlementStates)[number]

const number = (value: number) => value.toLocaleString('zh-CN')
const zoneLabel = (zone: string) => ({'Asia/Shanghai': '北京时间'} as Record<string, string>)[zone] || zone
const channelLabels = {meego: '飞书项目', other: '其他'} as const
const plainClick = (event: MouseEvent) => event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey

function go(url: string, replace = false) {
  history[replace ? 'replaceState' : 'pushState'](null, '', url)
  window.dispatchEvent(new PopStateEvent('popstate'))
}
const tenantAddress = (key: string) => `/ops/${encodeURIComponent(key)}`
function readTenant() {
  const match = /^\/ops\/([^/]+)\/?$/.exec(location.pathname)
  return match ? decodeURIComponent(match[1]) : null
}
function writeParams(update: Record<string, string>) {
  const url = new URL(location.href)
  for (const [key, value] of Object.entries(update)) {if (value) url.searchParams.set(key, value); else url.searchParams.delete(key)}
  go(url.pathname + url.search, true)
}

/** One read of the back office: the last good answer stays on screen while a refresh runs or fails. */
function useOpsRead<T>(path: string, onDenied: () => void) {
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
      else if (status !== 401) setError(cause instanceof Error ? cause.message : '用量读取未完成。')
    }).finally(() => {if (epoch.current === run) setLoading(false)})
    return () => {epoch.current += 1}
  }, [path, revision])
  return {data, loading, error, missing, reload: useCallback(() => setRevision(value => value + 1), [])}
}

export function OpsUsage({onDenied}: {onDenied: () => void}) {
  const [tenant, setTenant] = useState(readTenant), [address, setAddress] = useState(() => location.search)
  useEffect(() => {
    const changed = () => {setTenant(readTenant()); setAddress(location.search)}
    window.addEventListener('popstate', changed); return () => window.removeEventListener('popstate', changed)
  }, [])
  useEffect(() => {document.title = 'PPAP 运营后台'}, [])
  return tenant ? <TenantUsage key={tenant} tenantKey={tenant} address={address} onDenied={onDenied}/> : <UsageOverview address={address} onDenied={onDenied}/>
}

function Refresh({loading, onClick, label}: {loading: boolean; onClick: () => void; label: string}) {
  return <Button variant="outline" type="button" size="icon-sm" aria-label={label} disabled={loading} onClick={onClick}><Icon icon={iconArrowsRotate} className={cn(loading && 'animate-spin motion-reduce:animate-none')}/></Button>
}

function AsOf({value, timezone, children}: {value: string; timezone: string; children?: ReactNode}) {
  return <p className="text-xs text-muted-foreground">全部历史 · {zoneLabel(timezone)} · <time dateTime={value}>更新于 {usageTime(value, timezone)}</time>{children}</p>
}

/** The enterprise's Feishu name, or that none was found; its Feishu key is supplementary, behind the info button. */
function TenantName({tenant, href}: {tenant: Pick<Tenant, 'tenant_key' | 'name'>; href?: string}) {
  const name = tenant.name || '未取得名称'
  return <span className="inline-flex min-w-0 items-center gap-1">
    {href ? <a href={href} title={name} className={cn('min-w-0 truncate font-medium text-primary hover:underline', !tenant.name && 'text-muted-foreground')} onClick={event => {if (plainClick(event)) {event.preventDefault(); go(href)}}}>{name}</a> : <span title={name} className={cn('min-w-0 truncate', !tenant.name && 'text-muted-foreground')}>{name}</span>}
    <Tooltip><TooltipTrigger asChild><button type="button" className="inline-flex size-5 shrink-0 items-center justify-center rounded-sm text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none" aria-label={`${name}的飞书企业标识`}><Icon icon={iconCircleInfo} className="size-3.5"/></button></TooltipTrigger><TooltipContent>飞书企业标识：<span className="font-mono">{tenant.tenant_key}</span></TooltipContent></Tooltip>
  </span>
}

/** Points still owed or unconfirmed read as a warning, as the usage page's pending points do. */
const owed = (state: string, points: number) => points > 0 && (state === 'pending' || state === 'unknown') ? 'text-warning' : undefined

function Amount({points, count, unit = '份', tone}: {points: number; count?: number; unit?: string; tone?: string}) {
  if (!points && !count) return <span className="text-muted-foreground tabular-nums">0</span>
  return <span className="tabular-nums max-xl:inline-flex max-xl:gap-2"><span className={cn('block', tone)}>{number(points)} 点</span>{count !== undefined && <span className="block text-xs text-muted-foreground">{number(count)} {unit}</span>}</span>
}

function FreeQuota({free}: {free: Tenant['free']}) {
  if (!free) return <span className="text-muted-foreground">未取得</span>
  if (!free.total) return <span className="text-muted-foreground">无免费额度</span>
  return <span className="grid min-w-32 gap-1 max-xl:min-w-0 max-xl:flex-1">
    <span className="tabular-nums">{number(free.used)} / {number(free.total)}</span>
    <Progress className="h-1.5" aria-label="免费额度已用比例" value={Math.min(100, free.used / free.total * 100)}/>
    {free.used >= free.total && <span className="text-xs text-warning">已用完</span>}
  </span>
}

function Channels({tenant}: {tenant: Tenant}) {
  if (!tenant.current) return <span className="text-muted-foreground">—</span>
  return <span className="grid gap-0.5 text-xs tabular-nums max-xl:flex max-xl:gap-3">{(['meego', 'other'] as const).map(key => <span key={key}><span className="text-muted-foreground">{channelLabels[key]}</span> {tenant.channels[key] ? `${number(tenant.channels[key])} 点` : '0'}</span>)}</span>
}

function LegacyPaid({legacy}: {legacy: Tenant['legacy']}) {
  if (legacy.paid_count === null || legacy.paid_points === null) return <span className="text-xs text-muted-foreground">暂时读不到</span>
  return <Amount points={legacy.paid_points} count={legacy.paid_count} unit="条"/>
}

const views = ['all', 'unsettled', 'exhausted'] as const
type View = (typeof views)[number]
const sortKeys = ['charged', 'pending', 'processing', 'unknown', 'free', 'legacy'] as const
type SortKey = (typeof sortKeys)[number]
const unsettled = (tenant: Tenant) => tenant.states.pending.count + tenant.states.processing.count + tenant.states.unknown.count > 0 || tenant.unattributed_points > 0
const exhausted = (tenant: Tenant) => Boolean(tenant.free && tenant.free.total > 0 && tenant.free.used >= tenant.free.total)
const sortValue = (tenant: Tenant, key: SortKey) => key === 'free' ? tenant.free?.used ?? -1 : key === 'legacy' ? tenant.legacy.paid_points ?? -1 : tenant.states[key].points

function UsageOverview({address, onDenied}: {address: string; onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Overview>('/ops/usage', onDenied)
  const params = new URLSearchParams(address)
  const view: View = views.find(value => value === params.get('view')) || 'all'
  const sort: SortKey = sortKeys.find(value => value === params.get('sort')) || 'charged'
  const ascending = params.get('order') === 'asc'
  const [search, setSearch] = useState(() => params.get('q') || '')
  const query = (params.get('q') || '').trim().toLocaleLowerCase()
  const rows = useMemo(() => {
    if (!data) return []
    const matching = data.tenants.filter(tenant => (view === 'all' || view === 'unsettled' && unsettled(tenant) || view === 'exhausted' && exhausted(tenant)) && (!query || `${tenant.name || ''} ${tenant.tenant_key}`.toLocaleLowerCase().includes(query)))
    return matching.sort((a, b) => (ascending ? 1 : -1) * (sortValue(a, sort) - sortValue(b, sort)) || b.points - a.points || (b.legacy.paid_points ?? 0) - (a.legacy.paid_points ?? 0))
  }, [data, view, query, sort, ascending])
  const counts = data ? {all: data.tenants.length, unsettled: data.tenants.filter(unsettled).length, exhausted: data.tenants.filter(exhausted).length} : null
  const head = (key: SortKey, label: ReactNode, numeric = true) => <TableHead className={cn(numeric && 'text-right')} aria-sort={sort === key ? ascending ? 'ascending' : 'descending' : undefined}>
    <button type="button" className="inline-flex items-center gap-1 rounded-sm whitespace-nowrap hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none" onClick={() => writeParams({sort: key === 'charged' ? '' : key, order: sort === key && !ascending ? 'asc' : ''})}>{label}{sort === key && <Icon icon={ascending ? iconChevronUp : iconChevronDown} className="size-3"/>}</button>
  </TableHead>
  return <section aria-labelledby="ops-usage-title" className="min-w-0 space-y-4 rounded-lg bg-card p-5 max-xl:p-4">
    <h1 id="ops-usage-title" className="sr-only">用量与扣费</h1>
    {data && !data.legacy.available && <Alert><AlertTitle>旧版记录暂时读不到</AlertTitle><AlertDescription><p>旧版付费暂缺；只有旧版付费记录的企业暂未列出。新版的用量不受影响。</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {error && <Alert variant="destructive"><AlertTitle>用量读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取用量</Button></AlertDescription></Alert>}
    {counts && <form role="search" aria-label="筛选企业" className="flex flex-wrap items-center gap-2" onSubmit={event => {event.preventDefault(); writeParams({q: search.trim()})}}>
      <Segmented label="企业范围" value={view} options={[['all', `全部企业 ${counts.all}`], ['unsettled', `有未结清 ${counts.unsettled}`], ['exhausted', `免费额度已用完 ${counts.exhausted}`]]} onChange={value => writeParams({view: value === 'all' ? '' : value})}/>
      <div className="relative w-56 min-w-0 max-xl:w-full"><span className="pointer-events-none absolute inset-y-0 left-3 flex items-center text-muted-foreground"><Icon icon={iconMagnifyingGlass} aria-hidden="true" className="size-3.5"/></span><Input type="search" aria-label="搜索企业名称或飞书企业标识" placeholder="搜索企业名称或标识" iconStart value={search} onChange={event => {setSearch(event.target.value); if (!event.target.value) writeParams({q: ''})}}/></div>
      {data && <div className="ml-auto flex items-center gap-2"><AsOf value={data.as_of} timezone={data.timezone}/><Refresh loading={loading} onClick={reload} label="刷新用量"/></div>}
    </form>}
    {loading && !data && <ReadSkeleton label="正在读取各企业用量…" kind="table"/>}
    {data && <div className="-mx-5 overflow-hidden border-t max-xl:mx-0 max-xl:border-t-0">{rows.length ? <Table stack aria-label="各企业用量" className="min-w-[64rem] max-xl:min-w-0">
      <TableHeader variant="muted"><TableRow><TableHead className="min-w-48">企业</TableHead>{head('charged', '已扣费')}{head('pending', '待扣费')}{head('processing', '扣费处理中')}{head('unknown', '待确认')}{head('free', <span className="min-w-36">免费额度 <span className="font-normal">已用 / 总额</span></span>, false)}<TableHead>入口</TableHead>{head('legacy', '旧版付费')}</TableRow></TableHeader>
      <TableBody>{rows.map(tenant => <TableRow key={tenant.tenant_key}>
        <TableCell lead className="max-w-64 whitespace-normal"><TenantName tenant={tenant} href={tenantAddress(tenant.tenant_key)}/>{!tenant.current && <p className="text-xs text-muted-foreground">未登录过新版</p>}</TableCell>
        {(['charged', 'pending', 'processing', 'unknown'] as const).map(state => <TableCell key={state} label={settlementLabels[state]} className="text-right"><Amount points={tenant.states[state].points} count={tenant.states[state].count} tone={owed(state, tenant.states[state].points)}/>{state === 'unknown' && tenant.unattributed_points > 0 && <span className="block text-xs text-warning">另 {number(tenant.unattributed_points)} 点未对应到文件</span>}</TableCell>)}
        <TableCell label="免费额度 已用 / 总额"><FreeQuota free={tenant.free}/></TableCell>
        <TableCell label="入口"><Channels tenant={tenant}/></TableCell>
        <TableCell label="旧版付费" className="text-right"><LegacyPaid legacy={tenant.legacy}/></TableCell>
      </TableRow>)}</TableBody>
    </Table> : <p className="py-12 text-center text-sm text-muted-foreground">{data.tenants.length ? '当前筛选下没有企业。' : '还没有企业用量记录。'}</p>}</div>}
    {rows.length > 0 && <p className="text-xs text-muted-foreground">点企业名称查看发起人、逐份文件和旧版记录。{data?.legacy.unassigned_count ? ` 旧版另有 ${number(data.legacy.unassigned_count)} 条付费记录没有企业标识，未计入任何企业。` : ''}</p>}
  </section>
}

function Metric({title, children, note}: {title: string; children: ReactNode; note?: ReactNode}) {
  return <div role="group" aria-label={title} className="flex min-w-0 flex-col gap-1.5 rounded-md bg-muted p-4"><p className="text-xs text-muted-foreground">{title}</p>{children}{note && <p className="text-xs text-muted-foreground">{note}</p>}</div>
}
const Big = ({value, unit = '点', tone}: {value: number; unit?: string; tone?: string}) => <p className={cn('text-2xl leading-tight font-semibold tabular-nums', tone)}>{number(value)}<span className="ml-1 text-xs font-normal text-muted-foreground">{unit}</span></p>

function FreeMetric({tenant}: {tenant: Tenant}) {
  const {free} = tenant
  const trial = tenant.legacy.trial_points
  // Used never passes the total; when legacy and current trial use together would, say the total is what counts.
  const capped = free && free.total > 0 && trial + tenant.states.trial.points > free.total
  const legacy = trial ? `含旧版试用 ${number(trial)} 点${capped ? `，已用按总额计 ${number(free.total)} 点` : ''}` : null
  if (!free || !free.total) return <Metric title="免费额度" note={legacy}><p className="text-sm text-muted-foreground">{free ? '无免费额度' : '未取得'}</p></Metric>
  const used = free.used >= free.total
  return <Metric title="免费额度 已用 / 总额" note={[used ? '已用完' : null, legacy].filter(Boolean).join(' · ') || null}>
    <p className="text-2xl leading-tight font-semibold tabular-nums">{number(free.used)}<span className="ml-1 text-xs font-normal text-muted-foreground">/ {number(free.total)} 点</span></p>
    <Progress className="h-1.5" aria-label="免费额度已用比例" value={Math.min(100, free.used / free.total * 100)}/>
  </Metric>
}

function TenantUsage({tenantKey, address, onDenied}: {tenantKey: string; address: string; onDenied: () => void}) {
  const {data, loading, error, missing, reload} = useOpsRead<Detail>(`/ops/usage/${encodeURIComponent(tenantKey)}`, onDenied)
  const tenant = data?.tenant
  const back = <a href="/ops" className="text-muted-foreground hover:text-foreground hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go('/ops')}}}>用量与扣费</a>
  return <section aria-labelledby="ops-tenant-title" className="min-w-0 space-y-5 rounded-lg bg-card p-5 max-xl:p-4">
    <header className="flex flex-wrap items-center justify-between gap-3">
      <nav aria-label="当前位置" className="min-w-0"><ol className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-base"><li>{back}</li><li aria-hidden="true" className="text-muted-foreground">/</li><li aria-current="page" className="min-w-0"><h1 id="ops-tenant-title" className="font-semibold">{tenant ? <TenantName tenant={tenant}/> : missing === 'absent' ? '没有这家企业的用量记录' : missing === 'legacy' ? '暂时无法确认这家企业的用量' : '企业用量'}</h1></li></ol></nav>
      {data && <Refresh loading={loading} onClick={reload} label="刷新这家企业的用量"/>}
    </header>
    {tenant && data && <AsOf value={data.as_of} timezone={data.timezone}>{tenant.current && <> · 入口：飞书项目 {number(tenant.channels.meego)} 点，其他 {number(tenant.channels.other)} 点</>}</AsOf>}
    {error && <Alert variant="destructive"><AlertTitle>用量读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取用量</Button></AlertDescription></Alert>}
    {missing === 'absent' && <Alert><AlertDescription><p>新版和旧版都没有这个飞书企业的记录。</p><Button variant="outline" size="sm" onClick={() => go('/ops')}>返回用量与扣费</Button></AlertDescription></Alert>}
    {missing === 'legacy' && <Alert><AlertDescription><p>新版没有这个飞书企业的记录，旧版记录暂时读不到。</p><div className="flex flex-wrap gap-2"><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button><Button variant="outline" size="sm" onClick={() => go('/ops')}>返回用量与扣费</Button></div></AlertDescription></Alert>}
    {loading && !data && !missing && <ReadSkeleton label="正在读取企业用量…" kind="detail"/>}
    {tenant && data && <>
      {tenant.current ? <div className="grid grid-cols-6 gap-3 max-xl:grid-cols-3 max-md:grid-cols-2 max-xl:gap-2">
        {(['charged', 'pending', 'processing', 'unknown', 'trial'] as const).map(state => <Metric key={state} title={settlementLabels[state]} note={tenant.states[state].count ? `${number(tenant.states[state].count)} 份` : null}><Big value={tenant.states[state].points} tone={owed(state, tenant.states[state].points)}/></Metric>)}
        <FreeMetric tenant={tenant}/>
      </div> : <div className="grid grid-cols-3 gap-3 max-xl:grid-cols-1"><FreeMetric tenant={tenant}/><p className="self-center text-sm text-muted-foreground xl:col-span-2">这家企业未登录过新版，只有旧版记录和免费额度。</p></div>}
      {tenant.unattributed_points > 0 && <Alert><AlertTitle>另有 {number(tenant.unattributed_points)} 点历史费用待确认</AlertTitle><AlertDescription>这部分费用没有关联到单份文件，已保留在原账本；上方各状态只统计能对应到文件的费用。</AlertDescription></Alert>}
      {tenant.current && <Files detail={data} address={address}/>}
      <LegacyRecords detail={data} loading={loading} onReload={reload}/>
    </>}
  </section>
}

const pageSize = 10
function Files({detail, address}: {detail: Detail; address: string}) {
  const params = new URLSearchParams(address)
  const initiator = params.get('initiator') || ''
  const settlement = settlementStates.find(state => state === params.get('settlement')) || ''
  const channel = params.get('channel') === 'meego' || params.get('channel') === 'other' ? params.get('channel') as 'meego' | 'other' : ''
  const query = (params.get('q') || '').trim().toLocaleLowerCase()
  const [search, setSearch] = useState(() => params.get('q') || '')
  const files = useMemo(() => detail.files.filter(row => (!initiator || row.initiator === initiator) && (!settlement || row.settlement.state === settlement) && (!channel || row.channel === channel) && (!query || `${row.filename} ${row.initiator}`.toLocaleLowerCase().includes(query))).sort((a, b) => b.occurred_at.localeCompare(a.occurred_at) || a.usage_id.localeCompare(b.usage_id)), [detail.files, initiator, settlement, channel, query])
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
      <h2 id="ops-initiators" className="text-sm font-semibold">发起人 <span className="font-normal text-muted-foreground">{detail.initiators.length}</span></h2>
      {detail.initiators.length ? <div className="-mx-5 overflow-hidden border-t max-xl:mx-0 max-xl:border-t-0"><Table stack aria-label="按发起人的用量" className="min-w-[56rem] max-xl:min-w-0">
        <TableHeader variant="muted"><TableRow><TableHead>发起人</TableHead><TableHead className="text-right">份数</TableHead>{settlementStates.map(state => <TableHead key={state} className="text-right">{settlementLabels[state]}</TableHead>)}<TableHead className="text-right">合计</TableHead></TableRow></TableHeader>
        <TableBody>{detail.initiators.map(person => <TableRow key={person.name} data-state={initiator === person.name ? 'selected' : undefined}>
          <TableCell lead><button type="button" aria-pressed={initiator === person.name} className="inline-flex items-center gap-2 text-left font-medium text-primary hover:underline" onClick={() => choose(person.name)}>{person.name}{initiator === person.name && <Badge variant="info" aria-hidden="true">已选</Badge>}</button></TableCell>
          <TableCell label="份数" className="text-right"><span className="tabular-nums">{number(person.file_count)}</span></TableCell>
          {settlementStates.map(state => <TableCell key={state} label={settlementLabels[state]} className="text-right"><Amount points={person.states[state].points}/></TableCell>)}
          <TableCell label="合计" className="text-right"><span className="font-medium tabular-nums">{number(person.points)} 点</span></TableCell>
        </TableRow>)}</TableBody>
      </Table></div> : <p className="text-sm text-muted-foreground">还没有能对应到文件的审核用量。</p>}
    </section>
    <section ref={filesRef} aria-labelledby="ops-files" className="min-w-0 scroll-mt-16 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
      <h2 id="ops-files" ref={filesHeading} tabIndex={-1} className="rounded-sm text-sm font-semibold focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none">逐份文件 <span className="font-normal text-muted-foreground">{files.length}</span></h2>
      <form role="search" aria-label="筛选文件" className="flex flex-wrap items-center gap-2" onSubmit={event => {event.preventDefault(); filter({q: search.trim()})}}>
        {initiator && <Button type="button" variant="soft" aria-label={`发起人：${initiator}，清除这个筛选`} onClick={() => filter({initiator: ''})}>发起人：{initiator}<Icon icon={iconXmark}/></Button>}
        <div className="w-36"><Select value={settlement || 'all'} onValueChange={value => filter({settlement: value === 'all' ? '' : value})}><SelectTrigger aria-label="扣费状态" className="w-full"><SelectValue/></SelectTrigger><SelectContent><SelectItem value="all">全部扣费状态</SelectItem>{settlementStates.map(state => <SelectItem key={state} value={state}>{settlementLabels[state]}</SelectItem>)}</SelectContent></Select></div>
        <div className="w-32"><Select value={channel || 'all'} onValueChange={value => filter({channel: value === 'all' ? '' : value})}><SelectTrigger aria-label="入口" className="w-full"><SelectValue/></SelectTrigger><SelectContent><SelectItem value="all">全部入口</SelectItem><SelectItem value="meego">飞书项目</SelectItem><SelectItem value="other">其他</SelectItem></SelectContent></Select></div>
        <div className="relative w-56 min-w-0 max-xl:w-full"><span className="pointer-events-none absolute inset-y-0 left-3 flex items-center text-muted-foreground"><Icon icon={iconMagnifyingGlass} aria-hidden="true" className="size-3.5"/></span><Input type="search" aria-label="搜索文件名或发起人" placeholder="搜索文件名或发起人" iconStart value={search} onChange={event => {setSearch(event.target.value); if (!event.target.value) filter({q: ''})}}/></div>
      </form>
      </div>
      <div className="-mx-5 overflow-hidden border-t max-xl:mx-0 max-xl:border-t-0">{files.length ? <Table stack aria-label="逐份文件用量" className="min-w-[60rem] max-xl:min-w-0">
        <TableHeader variant="muted"><TableRow><TableHead className="w-40">时间</TableHead><TableHead>文档名称</TableHead>{!initiator && <TableHead>发起人</TableHead>}<TableHead>入口</TableHead><TableHead>扣费状态</TableHead><TableHead className="text-right">扣费点数</TableHead><TableHead>飞书订单号</TableHead></TableRow></TableHeader>
        <TableBody>{files.slice((page - 1) * pageSize, page * pageSize).map(row => <TableRow key={row.usage_id}>
          <TableCell label="时间" className="whitespace-nowrap"><span className="text-muted-foreground tabular-nums xl:block"><time dateTime={row.occurred_at}>{usageTime(row.occurred_at, zone)}</time>{row.debited_at && <span className="mt-1 block text-xs">扣费 <time dateTime={row.debited_at}>{usageTime(row.debited_at, zone)}</time></span>}</span></TableCell>
          <TableCell lead className="min-w-48 max-w-72 whitespace-normal"><FileName name={row.filename} colored/>{row.audit_sequence !== null && <p className="mt-1 text-xs text-muted-foreground">第 {row.audit_sequence} 次审核</p>}</TableCell>
          {!initiator && <TableCell label="发起人">{row.initiator}</TableCell>}
          <TableCell label="入口">{channelLabels[row.channel]}</TableCell>
          <TableCell label="扣费状态" className="max-w-56 whitespace-normal"><Badge variant={settlementTones[row.settlement.state as State]}>{settlementLabels[row.settlement.state as State]}</Badge>{row.settlement.reason && <p className="mt-1 text-xs text-muted-foreground">{row.settlement.reason}</p>}</TableCell>
          <TableCell label="扣费点数" className="whitespace-normal text-right"><p className="tabular-nums max-xl:inline">{row.points}</p><p className="text-xs text-muted-foreground">{row.allocation.free_points !== null && row.allocation.paid_points !== null ? `免费 ${row.allocation.free_points} · 付费 ${row.allocation.paid_points}` : row.allocation.reason}</p></TableCell>
          <TableCell label="飞书订单号" className="max-w-48 whitespace-normal">{row.orders.length ? <span className="grid gap-0.5 font-mono text-xs">{row.orders.map(order => <span key={order.order_id} className="break-all">{order.order_id}</span>)}</span> : <span className="text-xs text-muted-foreground">{row.order_reason || '—'}</span>}</TableCell>
        </TableRow>)}</TableBody>
      </Table> : <p className="py-12 text-center text-sm text-muted-foreground">当前筛选下没有文件。</p>}</div>
      {files.length > pageSize && <Pager total={files.length} page={page} onPage={value => writeParams({page: value === 1 ? '' : String(value)})}/>}
    </section>
  </>
}

function LegacyRecords({detail, loading, onReload}: {detail: Detail; loading: boolean; onReload: () => void}) {
  const {legacy} = detail.tenant, records = detail.legacy_records
  const [page, setPage] = useState(1)
  return <section aria-labelledby="ops-legacy" className="min-w-0 space-y-3">
    <h2 id="ops-legacy" className="text-sm font-semibold">旧版 PPAP</h2>
    {records === null || legacy.paid_count === null || legacy.paid_points === null ? <Alert><AlertTitle>旧版记录暂时读不到</AlertTitle><AlertDescription><p>旧版付费暂缺，新版的用量不受影响。</p><Button variant="outline" size="sm" disabled={loading} onClick={onReload}>重新读取</Button></AlertDescription></Alert> : <>
      <dl className="flex flex-wrap gap-x-8 gap-y-2 text-sm">
        <div className="flex items-baseline gap-2"><dt className="text-muted-foreground">旧版付费</dt><dd className="tabular-nums"><b className="font-semibold">{number(legacy.paid_points)}</b> 点 · {number(legacy.paid_count)} 条</dd></div>
        <div className="flex items-baseline gap-2"><dt className="text-muted-foreground">旧版试用</dt><dd className="tabular-nums"><b className="font-semibold">{number(legacy.trial_points)}</b> 点{legacy.trial_points > 0 && <span className="text-xs text-muted-foreground"> · 已计入上方免费额度已用，已用不超过总额</span>}</dd></div>
      </dl>
      {records.length > 0 && <Disclosure summary={`展开旧版付费记录（${number(records.length)} 条）`}>
        <div className="max-w-md overflow-hidden rounded-md border"><Table aria-label="旧版付费记录"><TableHeader variant="muted"><TableRow><TableHead>操作时间</TableHead><TableHead className="text-right">点数</TableHead></TableRow></TableHeader>
          <TableBody>{records.slice((page - 1) * pageSize, page * pageSize).map((row, index) => <TableRow key={`${row.occurred_at}-${index}`}><TableCell>{row.occurred_at ? <time className="tabular-nums" dateTime={row.occurred_at}>{usageTime(row.occurred_at, detail.timezone)}</time> : <span className="text-muted-foreground">时间未记录</span>}</TableCell><TableCell className="text-right"><span className="tabular-nums">{row.points === null ? '—' : number(row.points)}</span></TableCell></TableRow>)}</TableBody>
        </Table></div>
        {records.length > pageSize && <Pager className="max-w-md" total={records.length} page={page} onPage={setPage}/>}
      </Disclosure>}
      {records.length > 0 && <p className="text-xs text-muted-foreground">逐条只有时间（北京时间）和点数，旧版没有使用人和文件名。</p>}
    </>}
  </section>
}
