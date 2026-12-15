// 企业 (#430): the list of enterprises, and one enterprise's page in four tabs: its usage, its entrances (the Feishu app
// and Feishu Project), its settings (admission, free points, its own model) and what was changed for it. Admission and
// free points are platform revisions: a change saves the whole configuration with this one value changed, against the
// revision the dialog was opened on, so a change made meanwhile by someone else is never overwritten.
import {useEffect, useState} from 'react'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '../components/ui/dialog'
import {Input} from '../components/ui/input'
import {Checkbox} from '../components/ui/checkbox'
import {Label} from '../components/ui/label'
import {RadioGroup, RadioGroupItem} from '../components/ui/radio-group'
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '../components/ui/table'
import {Tabs, TabsContent, TabsList, TabsTrigger} from '../components/ui/tabs'
import {ReadSkeleton} from '../components/read-skeleton'
import {showToast} from '../components/toast'
import {cn} from '../lib/utils'
import {Bleed, Refresh, TenantKey, TenantUsage, UsageOverview, go, number, overviewQuery, plainClick, readTenant, tenantAddress, tenantName, time, unnamedHint, useOpsRead, useTab} from './usage'
import {ALLOWLIST, OVERRIDES, Refusal, WHITELIST, listed, overridesOf, useSave, type Saved} from './config'
import {TenantEntries} from './spaces'
import {TenantOwnModel} from './tenant-models'
import {Timeline} from './changes'

type Settings = components['schemas']['OpsTenantSettings']
type Config = components['schemas']['OpsConfig']
type Request = components['schemas']['OpsUsageOverview']['access_requests'][number]

const TENANT_KEY = /^[A-Za-z0-9_-]{1,128}$/

/** The enterprises list at /ops, an enterprise's page at /ops/<enterprise>. */
export function OpsEnterprises({onDenied}: {onDenied: () => void}) {
  const [tenant, setTenant] = useState(readTenant), [address, setAddress] = useState(() => location.search)
  const [admitting, setAdmitting] = useState<Request[] | null>(null), [round, setRound] = useState(0)
  useEffect(() => {
    const changed = () => {setTenant(readTenant()); setAddress(location.search)}
    window.addEventListener('popstate', changed); return () => window.removeEventListener('popstate', changed)
  }, [])
  useEffect(() => {if (!tenant) document.title = '企业 · PPAP 运营后台'}, [tenant])
  return <>
    {tenant ? <TenantPage key={tenant} tenantKey={tenant} address={address} onDenied={onDenied}/> : <UsageOverview key={round} address={address} onDenied={onDenied} onAdmit={setAdmitting}/>}
    {admitting && <AdmitDialog requests={admitting} onDenied={onDenied} onClose={() => setAdmitting(null)} onSaved={(key, saved) => {setAdmitting(null); showToast(`已开通，保存为修订 ${saved.revision.id}，各服务约 1 分钟内生效。`); setRound(value => value + 1); go(tenantAddress(key, 'settings'))}}/>}
  </>
}

const tenantTabs = ['usage', 'entries', 'settings', 'changes'] as const

function TenantPage({tenantKey, address, onDenied}: {tenantKey: string; address: string; onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Settings>(`/ops/tenants/${encodeURIComponent(tenantKey)}`, onDenied, '企业设置读取未完成。')
  const [tab, setTab] = useTab(tenantTabs)
  const [round, setRound] = useState(0)
  const name = data ? tenantName(data) : ''
  const hint = data && !data.name ? unnamedHint(data.tenant_key, data.hint) : ''
  useEffect(() => {if (data) document.title = `${name}${hint ? `（${hint}）` : ''} · PPAP 运营后台`}, [data, name, hint])
  const overview = `/ops${overviewQuery}`
  const changed = () => {reload(); setRound(value => value + 1)}
  return <section aria-labelledby="ops-tenant-title" className="min-w-0 space-y-4 rounded-lg bg-card p-5 max-xl:p-4">
    <header className="flex items-start justify-between gap-3">
      <div className="min-w-0 space-y-1">
        <nav aria-label="当前位置" className="min-w-0"><ol className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
          <li><a href={overview} className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go(overview)}}}>企业</a></li>
          <li aria-hidden="true" className="text-muted-foreground">/</li>
          <li aria-current="page" className="flex min-w-0 items-center gap-1"><h1 id="ops-tenant-title" className={cn('min-w-0 text-xl font-medium', !data?.name && 'text-muted-foreground')}>{data ? name : loading ? '正在读取…' : '这家企业'}</h1>{hint && <span className="text-xs text-muted-foreground">{hint}</span>}{data && <TenantKey tenant={data}/>}{data && (data.admitted ? <Badge variant="success">已开通</Badge> : <Badge variant="outline">未开通</Badge>)}</li>
        </ol></nav>
        {data && !data.name && data.space_names.length > 0 && <p className="text-xs text-muted-foreground">付费的飞书项目空间：{data.space_names.join('、')}</p>}
      </div>
      <Refresh loading={loading} onClick={changed} label="刷新企业"/>
    </header>
    {error && <Alert variant="destructive"><AlertTitle>企业设置读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    <Tabs value={tab} onValueChange={setTab}>
      <div className="pb-1"><TabsList variant="line" aria-label="企业页" className="flex-wrap justify-start group-data-horizontal/tabs:h-auto [&>[role=tab]]:flex-none">
        <TabsTrigger value="usage">用量</TabsTrigger><TabsTrigger value="entries">入口</TabsTrigger><TabsTrigger value="settings">设置</TabsTrigger><TabsTrigger value="changes">修改记录</TabsTrigger>
      </TabsList></div>
      <TabsContent value="usage" className="mt-1"><TenantUsage key={round} tenantKey={tenantKey} address={address} onDenied={onDenied}/></TabsContent>
      <TabsContent value="entries" className="mt-1">{data ? <TenantEntries key={round} tenantKey={tenantKey} admitted={data.admitted} onDenied={onDenied}/> : loading && <ReadSkeleton label="正在读取入口…" kind="table"/>}</TabsContent>
      <TabsContent value="settings" className="mt-1">{data ? <TenantSettings key={round} settings={data} onDenied={onDenied} onChanged={changed}/> : loading && <ReadSkeleton label="正在读取企业设置…" kind="detail"/>}</TabsContent>
      <TabsContent value="changes" className="mt-1"><div className="space-y-2"><p className="text-xs text-muted-foreground">这家企业的准入、免费额度、飞书项目空间和自带模型改过什么。撤回平台修订在<a href={`/ops/changes?tenant=${encodeURIComponent(tenantKey)}`} className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go(`/ops/changes?tenant=${encodeURIComponent(tenantKey)}`)}}}>修改记录页</a>。</p><Timeline tenantKey={tenantKey} onDenied={onDenied} round={round}/></div></TabsContent>
    </Tabs>
  </section>
}

function TenantSettings({settings, onDenied, onChanged}: {settings: Settings; onDenied: () => void; onChanged: () => void}) {
  const config = useOpsRead<Config>('/ops/config', onDenied, '配置读取未完成。')
  const [dialog, setDialog] = useState<null | 'admission' | 'quota'>(null)
  // In sentences an enterprise without a Feishu name reads as 「这家企业」 with what tells it apart, never as 「未取得名称」.
  const name = settings.name || `这家企业（${unnamedHint(settings.tenant_key, settings.hint)}）`
  // Came from 人员 to open the enterprise of someone being added: the way back once it is open.
  const back = new URLSearchParams(location.search).get('back') || ''
  const backToPeople = back.startsWith('/ops/people') ? back : null
  const value = (key: string) => config.data?.items.find(item => item.name === key)?.value
  const endpoints = listed(value(WHITELIST))
  const saved = (message: string) => (result: Saved) => {setDialog(null); showToast(`${message}已保存为修订 ${result.revision.id}，各服务约 1 分钟内生效。`); config.reload(); onChanged()}
  const left = settings.unfinished
  return <div className="space-y-6">
    {config.error && <Alert variant="destructive"><AlertDescription><p>{config.error}</p><Button variant="outline" size="sm" disabled={config.loading} onClick={config.reload}>重新读取</Button></AlertDescription></Alert>}
    <section aria-labelledby="ops-tenant-admission" className="space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="ops-tenant-admission" className="text-base font-medium">准入</h2>
        {config.data?.revision && (settings.admitted
          ? <Button size="sm" variant="outline" disabled={settings.operators_enterprise} onClick={() => setDialog('admission')}>关闭准入</Button>
          : <Button size="sm" variant="outline" onClick={() => setDialog('admission')}>开通准入</Button>)}
      </div>
      <p className="flex flex-wrap items-center gap-2 rounded-md bg-muted px-3.5 py-3 text-sm">{settings.admitted ? <Badge variant="success">已开通</Badge> : <Badge variant="outline">未开通</Badge>}<span className="text-muted-foreground">{settings.admitted
        ? settings.operators_enterprise ? '运营人员所在的企业，不能关闭：关掉后运营人员自己也进不来。' : '这家企业的人能用 PPAP 飞书应用（网页、云文档插件、MCP）和飞书项目插件。'
        : '这家企业的人用不了 PPAP：用飞书登录会被拒，飞书项目插件显示还没开通。'}</span></p>
      {backToPeople && settings.admitted && <p className="text-sm"><a href={backToPeople} className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go(backToPeople)}}}>回到人员页继续添加</a></p>}
    </section>
    <section aria-labelledby="ops-tenant-quota" className="space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="ops-tenant-quota" className="text-base font-medium">免费额度</h2>
        {config.data?.revision && <Button size="sm" variant="outline" aria-label={`修改${name}的免费额度`} onClick={() => setDialog('quota')}>修改</Button>}
      </div>
      <p className="flex flex-wrap items-baseline gap-2 rounded-md bg-muted px-3.5 py-3 text-sm">{settings.quota_points === null
        ? <><span>共享额度 <span className="font-medium tabular-nums">{number(settings.shared_quota_points)}</span> 点</span><span className="text-xs text-muted-foreground">和其他没设单独额度的企业一样，在配置页「计费」里改。</span></>
        : <><span>单独额度 <span className="font-medium tabular-nums">{number(settings.quota_points)}</span> 点</span><span className="text-xs text-muted-foreground">只给这家企业；共享额度现在是 {number(settings.shared_quota_points)} 点。</span></>}</p>
      {settings.free_used !== null && <p className="text-sm">已用 <span className="font-medium tabular-nums">{number(settings.free_used)}</span> 点</p>}
      <p className="text-xs text-muted-foreground">改额度不扣点；各服务加载后，这家企业自己的用量页显示新的总额。</p>
    </section>
    <TenantOwnModel tenantKey={settings.tenant_key} label={name} endpoints={endpoints} onDenied={onDenied} onChanged={onChanged}/>
    <section aria-labelledby="ops-tenant-spaces" className="space-y-1.5">
      <h2 id="ops-tenant-spaces" className="text-base font-medium">飞书项目空间</h2>
      <p className="text-sm">{settings.spaces ? <>生效 <span className="tabular-nums">{settings.spaces}</span> 个</> : <span className="text-muted-foreground">没有生效的空间</span>}<span className="text-xs text-muted-foreground"> · 在<a href={tenantAddress(settings.tenant_key, 'entries')} className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go(tenantAddress(settings.tenant_key, 'entries'))}}}>「入口」</a>里登记或停用</span></p>
    </section>
    {dialog === 'admission' && config.data?.revision && <AdmissionDialog name={name} tenantKey={settings.tenant_key} open={!settings.admitted} revision={config.data.revision.id} current={listed(value(ALLOWLIST))} unfinished={left} onClose={() => setDialog(null)} onSaved={saved(settings.admitted ? `已关闭${name}的准入，` : `已开通${name}的准入，`)}/>}
    {dialog === 'quota' && config.data?.revision && <QuotaDialog name={name} tenantKey={settings.tenant_key} shared={settings.shared_quota_points} used={settings.free_used} revision={config.data.revision.id} current={overridesOf(value(OVERRIDES))} onClose={() => setDialog(null)} onSaved={saved(`已修改${name}的免费额度，`)}/>}
  </div>
}

function AdmissionDialog({name, tenantKey, open, revision, current, unfinished, onClose, onSaved}: {name: string; tenantKey: string; open: boolean; revision: number; current: string[]; unfinished: Settings['unfinished']; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const {busy, failure, save} = useSave(onSaved)
  const next = open ? [...current.filter(key => key !== tenantKey), tenantKey] : current.filter(key => key !== tenantKey)
  const left = [['已受理还没处理完的审核、文件检查和资料识别', unfinished.work, '项'], ['飞书项目里没结束的提交', unfinished.submissions, '项'], ['没完成的写回', unfinished.writebacks, '项'], ['待发的通知', unfinished.notifications, '条']] as const
  const pending = left.filter(([, count]) => count > 0)
  return <Dialog open onOpenChange={value => {if (!value && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>{open ? `开通${name}的准入` : `关闭${name}的准入`}</DialogTitle><DialogDescription>{open
        ? '开通后这家企业的人能用飞书登录 PPAP 的网页、云文档插件和 MCP，飞书项目插件在它登记的空间里可用。各服务约 1 分钟内生效。'
        : '关闭后这家企业的人马上用不了 PPAP：已登录的网页和云文档插件会话失效，MCP、飞书卡片和飞书项目插件被拒。各服务约 1 分钟内生效；可以再开通，或在修改记录里撤回。'}</DialogDescription></DialogHeader>
      {!open && (pending.length ? <Alert><AlertTitle>这家企业还有没处理完的事</AlertTitle><AlertDescription><ul className="list-disc pl-4">{pending.map(([label, count, unit]) => <li key={label}>{label} {count} {unit}</li>)}</ul><p>关闭后它们照常处理完，但这家企业的人看不到结果，直到再开通。</p></AlertDescription></Alert> : <p className="text-sm text-muted-foreground">这家企业现在没有没处理完的审核、提交、写回和通知。</p>)}
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button variant={open ? 'default' : 'destructive'} disabled={busy} onClick={() => void save('/ops/config', 'PUT', {base_revision: revision, values: {[ALLOWLIST]: next.join(',')}, secrets: {}})}>{busy ? '正在保存…' : open ? '开通' : '关闭准入'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

function QuotaDialog({name, tenantKey, shared, used, revision, current, onClose, onSaved}: {name: string; tenantKey: string; shared: number; used: number | null; revision: number; current: Record<string, number>; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const before = current[tenantKey] ?? null
  const [own, setOwn] = useState(before !== null), [points, setPoints] = useState(before === null ? '' : String(before))
  const {busy, failure, save, reset} = useSave(onSaved)
  const parsed = /^\d{1,9}$/.test(points.trim()) ? Number(points.trim()) : null
  const after = own ? parsed : null
  const unchanged = after === before
  const valid = !own || parsed !== null
  function submit() {
    const next = {...current}
    if (after === null) delete next[tenantKey]; else next[tenantKey] = after
    void save('/ops/config', 'PUT', {base_revision: revision, values: {[OVERRIDES]: Object.keys(next).length ? JSON.stringify(next) : null}, secrets: {}})
  }
  const show = (value: number | null) => value === null ? `共享额度（${number(shared)} 点）` : `单独额度 ${number(value)} 点`
  return <Dialog open onOpenChange={value => {if (!value && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>修改{name}的免费额度</DialogTitle><DialogDescription>只改这家企业，其他企业不变；不扣点。各服务约 1 分钟内生效。</DialogDescription></DialogHeader>
      <form id="ops-quota" className="grid gap-3" onSubmit={event => {event.preventDefault(); if (valid && !unchanged) submit()}}>
        <RadioGroup aria-label="免费额度" value={own ? 'own' : 'shared'} onValueChange={value => {setOwn(value === 'own'); reset()}}>
          <label className="flex items-center gap-2 text-sm"><RadioGroupItem value="shared"/>用共享额度（现在 {number(shared)} 点）</label>
          <label className="flex items-center gap-2 text-sm"><RadioGroupItem value="own"/>单独额度</label>
        </RadioGroup>
        {own && <div className="grid gap-1.5 pl-6"><Label htmlFor="ops-quota-points">单独额度（点）</Label><Input id="ops-quota-points" inputMode="numeric" className="w-40" value={points} aria-invalid={points !== '' && parsed === null} onChange={event => {setPoints(event.target.value); reset()}}/>{points !== '' && parsed === null && <p className="text-xs text-destructive">请填写不带小数的点数。</p>}</div>}
      </form>
      {used !== null && <p className="text-sm">已用免费额度 <span className="tabular-nums">{number(used)}</span> 点，现在共 <span className="tabular-nums">{number(before ?? shared)}</span> 点。</p>}
      {valid && !unchanged && <p className="rounded-md bg-muted px-3.5 py-2.5 text-sm">保存后：{name}的免费额度由{show(before)}改为{show(after)}。{used !== null && (after ?? shared) <= used ? ` 新额度不超过已用的 ${number(used)} 点：这家企业之后的审核不再用免费额度，全部按付费扣点。` : ''}</p>}
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button type="submit" form="ops-quota" disabled={busy || !valid || unchanged}>{busy ? '正在保存…' : '保存'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

/** Admit an enterprise: one whose sign-in was refused, or one named by its Feishu enterprise key. */
function AdmitDialog({requests, onDenied, onClose, onSaved}: {requests: Request[]; onDenied: () => void; onClose: () => void; onSaved: (key: string, saved: Saved) => void}) {
  const config = useOpsRead<Config>('/ops/config', onDenied, '配置读取未完成。')
  // Saved against the revision first read in this dialog.
  const [revision, setRevision] = useState<number | null>(null), [chosen, setChosen] = useState(''), [typed, setTyped] = useState('')
  useEffect(() => {if (revision === null && config.data?.revision) setRevision(config.data.revision.id)}, [config.data, revision])
  const current = listed(config.data?.items.find(item => item.name === ALLOWLIST)?.value)
  const key = chosen || typed.trim()
  const {busy, failure, save} = useSave(saved => onSaved(key, saved))
  const known = current.includes(key)
  // A key typed by hand that no refused sign-in shows is checked once more: a typo admits another enterprise.
  const [checked, setChecked] = useState(false)
  const unseen = Boolean(typed.trim()) && !requests.some(row => row.tenant_key === typed.trim())
  const ready = !busy && revision !== null && Boolean(key) && TENANT_KEY.test(key) && !known && (!unseen || checked)
  const submit = () => {if (ready) void save('/ops/config', 'PUT', {base_revision: revision, values: {[ALLOWLIST]: [...current, key].join(',')}, secrets: {}})}
  return <Dialog open onOpenChange={value => {if (!value && !busy) onClose()}}>
    <DialogContent className="sm:max-w-xl">
      <DialogHeader><DialogTitle>开通企业</DialogTitle><DialogDescription>开通后这家企业的人能用飞书登录 PPAP。下面是登录被拒、还没开通的企业；不在其中的，填它的飞书企业标识。</DialogDescription></DialogHeader>
      {config.loading && !config.data && <ReadSkeleton label="正在读取当前配置…" kind="inline"/>}
      {config.error && <Alert variant="destructive"><AlertDescription>{config.error}</AlertDescription></Alert>}
      {requests.length > 0 ? <Bleed><Table aria-label="登录被拒的企业"><TableHeader variant="muted"><TableRow interactive={false}><TableHead>企业</TableHead><TableHead className="text-right">被拒次数</TableHead><TableHead>最近一次</TableHead><TableHead className="w-20 text-right">选择</TableHead></TableRow></TableHeader>
        <TableBody>{requests.map(row => <TableRow key={row.tenant_key} data-state={chosen === row.tenant_key ? 'selected' : undefined}>
          <TableCell><span className={cn(!row.name && 'text-muted-foreground')}>{row.name || '未取得名称'}</span></TableCell>
          <TableCell className="text-right"><span className="tabular-nums">{number(row.attempts)}</span></TableCell>
          <TableCell><time dateTime={row.last_at} className="tabular-nums">{time(row.last_at)}</time></TableCell>
          <TableCell className="text-right"><Button size="sm" variant={chosen === row.tenant_key ? 'default' : 'ghost'} aria-pressed={chosen === row.tenant_key} onClick={() => {setChosen(chosen === row.tenant_key ? '' : row.tenant_key); setTyped('')}}>{chosen === row.tenant_key ? '已选' : '选择'}</Button></TableCell>
        </TableRow>)}</TableBody>
      </Table></Bleed> : <p className="text-sm text-muted-foreground">现在没有登录被拒、还没开通的企业。</p>}
      <form id="ops-admit" className="grid gap-1.5" onSubmit={event => {event.preventDefault(); submit()}}>
        <Label htmlFor="ops-admit-key">或者填飞书企业标识</Label>
        <p className="text-xs text-muted-foreground">最稳妥的是请这家企业的人先用飞书登录一次 PPAP：登录被拒后它会出现在上面的列表里，直接选它。</p>
        <Input id="ops-admit-key" spellCheck={false} value={typed} aria-invalid={typed !== '' && !TENANT_KEY.test(typed.trim())} onChange={event => {setTyped(event.target.value); setChosen(''); setChecked(false)}}/>
        {typed !== '' && !TENANT_KEY.test(typed.trim()) && <p className="text-xs text-destructive">企业标识只含字母、数字、下划线和连字符。</p>}
        {key && known && <p className="text-xs text-muted-foreground">这家企业已经开通了。</p>}
        {unseen && TENANT_KEY.test(typed.trim()) && !known && <Label className="mt-1 items-start"><Checkbox checked={checked} onCheckedChange={value => setChecked(value === true)} className="mt-0.5"/><span>这个标识不在登录被拒的企业里，页面核对不了它是哪家企业。我已向这家企业核对过标识：填错一个字会开通别的企业，要开的那家仍然登录不了。</span></Label>}
      </form>
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button type="submit" form="ops-admit" disabled={!ready}>{busy ? '正在保存…' : '开通'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}
