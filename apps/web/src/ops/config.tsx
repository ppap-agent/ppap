// 配置 (#390 steps 2 and 3): what runs now and what each service has loaded; changing an item, reverting to an earlier
// revision and keeping the operator list. Secrets are written, never read back: only set or not and a fingerprint show.
// A change is the person's own act: a sign-in older than 30 minutes signs in again, a secret is confirmed once more,
// and a change made on an older revision than the current one is refused rather than overwriting it.
import {useEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode} from 'react'
import {apiUrl, request} from '../api'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Checkbox} from '../components/ui/checkbox'
import {Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '../components/ui/dialog'
import {Input} from '../components/ui/input'
import {Label} from '../components/ui/label'
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '../components/ui/select'
import {Switch} from '../components/ui/switch'
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '../components/ui/table'
import {Tabs, TabsContent, TabsList, TabsTrigger} from '../components/ui/tabs'
import {Textarea} from '../components/ui/textarea'
import {Disclosure} from '../components/disclosure'
import {ReadSkeleton} from '../components/read-skeleton'
import {showToast} from '../components/toast'
import {usageTime} from '../audit/usage-contract'
import {Refresh, go, plainClick, useOpsRead, useTab} from './usage'
import {TenantModelChanges, TenantModels} from './tenant-models'

type Config = components['schemas']['OpsConfig']
type Item = components['schemas']['OpsConfigItem']
type Revision = components['schemas']['OpsConfigRevision']
type History = components['schemas']['OpsConfigHistory']
type Operators = components['schemas']['OpsOperators']
type Person = components['schemas']['OpsPerson']
type Saved = components['schemas']['OpsConfigSaved']

const ZONE = 'Asia/Shanghai'
const time = (value: string) => usageTime(value, ZONE)
const signInAgain = () => `${apiUrl}/login/feishu?return_to=${encodeURIComponent(location.href)}`
const modelGroups = new Set(['文本模型', '识图模型', '深度模式模型'])
const ownPage = new Set(['PPAP_OPS_OPERATORS', 'PPAP_INTAKE_PAUSED'])
const reportedLate = '长时间未上报'

type Failure = {code?: string; status?: number; names?: string[]; models?: string[]; paused?: boolean; unfinished?: number; behind?: number; revision?: number}

/** A write to the back office; its refusal keeps the server's detail so the dialog can say what to do. */
async function write(path: string, method: 'PUT' | 'POST', body: unknown): Promise<Saved> {
  const response = await fetch(apiUrl + path, {method, credentials: 'include', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})
  const result = await response.json().catch(() => ({}))
  if (!response.ok) throw Object.assign(new Error(result.error || 'config_write_failed'), {...result, code: result.error, status: response.status})
  return result as Saved
}

function labelOf(items: Item[] | undefined, name: string) {
  const item = items?.find(row => row.name === name)
  if (!item) return name === 'PPAP_OPS_OPERATORS' ? '运营人员' : name === 'PPAP_INTAKE_PAUSED' ? '暂停受理' : name
  return modelGroups.has(item.group) ? `${item.group}${item.label}` : item.label
}

function failureText(failure: Failure, items?: Item[]): ReactNode {
  const names = (failure.names || []).map(name => labelOf(items, name)).join('、')
  switch (failure.code) {
    case 'reauthentication_required': return '修改配置要在 30 分钟内登录过。请重新登录后再保存，重新登录后需要重新填写。'
    case 'config_revision_conflict': return `配置刚被修改过（现在是修订 ${failure.revision ?? ''}），这次没有保存。请刷新后在最新配置上重新修改。`
    case 'config_unchanged': return '和当前配置相同，没有需要保存的改动。'
    case 'config_invalid': return `这些配置的值不能用：${names}。没有保存。`
    case 'config_name_unknown': return `后台不管理这些配置：${names}。`
    case 'model_check_failed': return `用新配置调用${(failure.models || []).map(model => ({text: '文本模型', vision: '识图模型', coding: '深度模式模型'} as Record<string, string>)[model] || model).join('、')}没有成功，没有保存。请核对端点、模型和密钥。`
    case 'execution_switch_not_ready': return <>改模型、端点或推理强度会改变已受理审核的执行环境，需要先暂停受理、等已受理的审核和文件检查处理完、各服务都加载了当前修订。现在：{failure.paused ? '已暂停受理' : '还在受理'}，未处理完的审核和文件检查 {failure.unfinished ?? 0} 项{failure.unfinished ? <>（<a href="/ops/running" className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go('/ops/running')}}}>查看</a>）</> : null}，未加载当前修订的服务 {failure.behind ?? 0} 个。</>
    case 'instances_not_current': return `还有 ${failure.behind ?? 0} 个服务没加载当前修订。各服务约 1 分钟内会加载，加载后再恢复受理。`
    case 'secret_confirmation_required': return '替换密钥需要再确认一次。'
    case 'web_session_required': case 'platform_operator_required': return '只有平台运营人员在网页登录后可以修改配置。'
    default: return failure.status && failure.status >= 500 ? '服务暂时不可用，配置没有保存。请稍后重试。' : '配置没有保存，请刷新后重试。'
  }
}

/** Save a change; asks once more before replacing a secret and tells how a refusal can be resolved. */
function useSave(onSaved: (saved: Saved) => void) {
  const [busy, setBusy] = useState(false), [failure, setFailure] = useState<Failure | null>(null), [confirm, setConfirm] = useState<string[] | null>(null)
  async function save(path: string, method: 'PUT' | 'POST', body: Record<string, unknown>, confirmed: string[] = []) {
    setBusy(true); setFailure(null)
    try {
      const saved = await write(path, method, {...body, confirm_secrets: confirmed})
      setConfirm(null); onSaved(saved)
    } catch (cause) {
      const refusal = cause as Failure
      if (refusal.code === 'secret_confirmation_required' && !confirmed.length && refusal.names?.length) setConfirm(refusal.names)
      else setFailure(refusal)
    } finally {setBusy(false)}
  }
  return {busy, failure, confirm, save, reset: () => {setFailure(null); setConfirm(null)}}
}

function Refusal({failure, items}: {failure: Failure; items?: Item[]}) {
  return <Alert variant="destructive"><AlertDescription><p>{failureText(failure, items)}</p>{failure.code === 'reauthentication_required' && <Button asChild size="sm" variant="outline"><a href={signInAgain()}>重新登录</a></Button>}</AlertDescription></Alert>
}

function SecretConfirm({names, items, checked, onChecked}: {names: string[]; items?: Item[]; checked: boolean; onChecked: (value: boolean) => void}) {
  return <Alert><AlertTitle>确认替换密钥</AlertTitle><AlertDescription>
    <p>这次会替换或清除：{names.map(name => labelOf(items, name)).join('、')}。保存后各服务约 1 分钟内改用新值；页面之后只显示新值的指纹，看不到原文。</p>
    <Label><Checkbox checked={checked} onCheckedChange={value => onChecked(value === true)}/>我确认替换这些密钥</Label>
  </AlertDescription></Alert>
}

/** A switch as the services read it (pydantic's truthy words). */
const isOn = (value?: string | null) => ['true', '1', 'yes', 'on'].includes((value ?? '').trim().toLowerCase())

/** The value as the page shows it: a secret only as set or not and its fingerprint. */
function Shown({item}: {item: Item}) {
  if (item.secret) return item.set ? <span className="inline-flex flex-wrap items-center gap-1.5"><Badge variant="secondary">已设置</Badge><span className="font-mono text-xs text-muted-foreground">指纹 {item.fingerprint}</span></span> : <Badge variant="outline">未设置</Badge>
  if (!item.set) return <span className="text-muted-foreground">未设置</span>
  if (item.kind === 'bool') return <span>{isOn(item.value) ? '开' : '关'}</span>
  if (item.value === '') return <span className="text-muted-foreground">空</span>
  return <span className="font-mono text-xs break-all whitespace-pre-wrap">{item.value}</span>
}

const fieldValue = (item: Item) => item.secret ? '' : item.value ?? ''
const efforts = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']

function Field({item, value, clear, onValue, onClear}: {item: Item; value: string; clear: boolean; onValue: (value: string) => void; onClear: (value: boolean) => void}) {
  const id = `ops-${item.name}`
  const label = <Label htmlFor={id}>{item.label}<span className="font-mono text-xs font-normal text-muted-foreground">{item.name}</span></Label>
  if (item.kind === 'bool') return <div className="flex items-center justify-between gap-3">{label}<Switch id={id} checked={isOn(value)} onCheckedChange={next => onValue(next ? 'true' : 'false')}/></div>
  if (item.secret) return <div className="grid gap-1.5">{label}
    <Input id={id} type="password" autoComplete="new-password" spellCheck={false} disabled={clear} placeholder={item.set ? `已设置（指纹 ${item.fingerprint}），留空不改` : '未设置，留空不改'} value={value} onChange={event => onValue(event.target.value)}/>
    {item.set && <Label><Checkbox checked={clear} onCheckedChange={next => onClear(next === true)}/>清除这项密钥</Label>}
  </div>
  // Reasoning effort: one of the values the model service accepts, or left to the model.
  if (item.kind === 'effort') return <div className="grid gap-1.5">{label}
    <Select value={value || 'model'} onValueChange={next => onValue(next === 'model' ? '' : next)}>
      <SelectTrigger id={id} className="w-full"><SelectValue/></SelectTrigger>
      <SelectContent><SelectItem value="model">由模型决定</SelectItem>{efforts.map(effort => <SelectItem key={effort} value={effort}>{effort}</SelectItem>)}</SelectContent>
    </Select>
  </div>
  const multiline = item.kind === 'json' || item.kind === 'list'
  return <div className="grid gap-1.5">{label}{multiline
    ? <Textarea id={id} className="min-h-28" spellCheck={false} value={value} onChange={event => onValue(event.target.value)}/>
    : <Input id={id} spellCheck={false} inputMode={item.kind === 'int' ? 'numeric' : undefined} value={value} onChange={event => onValue(event.target.value)}/>}
    {item.kind === 'list' && <p className="text-xs text-muted-foreground">多个地址用英文逗号分隔。平台模型和企业自带模型的端点都只能用这里列出的地址；删掉地址会让用它的企业模型不可用，删之前先暂停受理。</p>}
  </div>
}

/** Edit one item, or every item of one model use together so the model is checked as a whole. */
function EditDialog({items, revision, title, onClose, onSaved}: {items: Item[]; revision: number; title: string; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const [values, setValues] = useState(() => Object.fromEntries(items.map(item => [item.name, fieldValue(item)])))
  const [cleared, setCleared] = useState<Record<string, boolean>>({}), [checked, setChecked] = useState(false)
  const {busy, failure, confirm, save, reset} = useSave(onSaved)
  const execution = items.some(item => item.execution)
  const model = items.some(item => modelGroups.has(item.group))
  function body() {
    const changedValues: Record<string, string | null> = {}, changedSecrets: Record<string, string | null> = {}
    for (const item of items) {
      const value = values[item.name]
      if (item.secret) {if (cleared[item.name]) changedSecrets[item.name] = null; else if (value) changedSecrets[item.name] = value}
      // Reasoning effort left to the model is no value at all, not an empty one.
      else if (value !== fieldValue(item) || !item.set && value !== '') changedValues[item.name] = item.kind === 'effort' && value === '' ? null : value
    }
    return {base_revision: revision, values: changedValues, secrets: changedSecrets}
  }
  const submit = () => void save('/ops/config', 'PUT', body(), confirm && checked ? confirm : [])
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent className="sm:max-w-xl">
      <DialogHeader><DialogTitle>{title}</DialogTitle><DialogDescription>保存后成为新的修订，各服务约 1 分钟内加载，不用重启。{model && ' 保存前会用新配置各调用一次文本和识图模型，调用失败就不保存。'}</DialogDescription></DialogHeader>
      {execution && <Alert><AlertDescription>改端点、模型或推理强度前，先点页面上方的「暂停受理」，等已受理的审核处理完；改完、各服务加载后再恢复受理。</AlertDescription></Alert>}
      <form id="ops-edit" className="grid gap-4" onSubmit={event => {event.preventDefault(); submit()}} onChange={() => {if (failure) reset()}}>
        {items.map(item => <Field key={item.name} item={item} value={values[item.name]} clear={Boolean(cleared[item.name])} onValue={value => {setValues(current => ({...current, [item.name]: value})); if (failure) reset()}} onClear={value => setCleared(current => ({...current, [item.name]: value}))}/>)}
      </form>
      {confirm && <SecretConfirm names={confirm} items={items} checked={checked} onChecked={setChecked}/>}
      {failure && <Refusal failure={failure} items={items}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button type="submit" form="ops-edit" disabled={busy || Boolean(confirm && !checked)}>{busy ? (model ? '正在检查模型并保存…' : '正在保存…') : confirm ? '确认替换并保存' : '保存'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

function IntakeDialog({paused, revision, onClose, onSaved}: {paused: boolean; revision: number; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const {busy, failure, save} = useSave(onSaved)
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>{paused ? '恢复受理' : '暂停受理'}</DialogTitle><DialogDescription>{paused
        ? '恢复后各企业可以再发起审核、检查文件和开始识别。只有各服务都加载了当前修订才能恢复。'
        : '暂停后各企业发起审核、检查文件和开始识别都会被告知平台正在切换模型、请稍后再试；已受理的审核照常处理完。'}</DialogDescription></DialogHeader>
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button variant={paused ? 'default' : 'destructive'} disabled={busy} onClick={() => void save('/ops/config', 'PUT', {base_revision: revision, values: {PPAP_INTAKE_PAUSED: paused ? 'false' : 'true'}, secrets: {}})}>{busy ? '正在保存…' : paused ? '恢复受理' : '暂停受理'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

function RevisionLine({revision}: {revision: Revision}) {
  return <p className="text-xs text-muted-foreground">当前修订 <span className="font-medium text-foreground tabular-nums">{revision.id}</span> · {revision.imported ? '导入' : revision.author} · <time dateTime={revision.created_at}>{time(revision.created_at)}</time>{revision.reverted_to ? ` · 撤回到修订 ${revision.reverted_to}` : ''}</p>
}

function instanceState(row: Config['instances'][number], current: number) {
  if (row.failure) return <Badge variant="destructive">新修订加载失败</Badge>
  return row.revision === current ? <Badge variant="success">已是当前修订</Badge> : <Badge variant="warning">还在旧修订</Badge>
}

/** A table that bleeds to the card's edges on wide screens. */
const Bleed = ({children}: {children: ReactNode}) => <div className="-mx-5 border-t max-xl:-mx-4 max-md:mx-0 max-md:border-t-0">{children}</div>

/** The items of one group, each with its value and a change of its own. */
function Items({label, items, revision, onEdit}: {label: string; items: Item[]; revision?: Revision | null; onEdit: (title: string, items: Item[]) => void}) {
  return <Bleed><Table stack="phone" bleed aria-label={label} className="md:table-fixed">
    <TableHeader variant="muted"><TableRow interactive={false}><TableHead className="w-80">配置</TableHead><TableHead>当前值</TableHead><TableHead className="w-20 text-right">操作</TableHead></TableRow></TableHeader>
    <TableBody>{items.map(item => <TableRow key={item.name}>
      <TableCell lead className="align-top whitespace-normal"><span className="block">{item.label}</span><span className="block font-mono text-xs break-all text-muted-foreground">{item.name}</span></TableCell>
      <TableCell label="当前值" className="align-top whitespace-normal"><Shown item={item}/></TableCell>
      <TableCell className="align-top text-right">{revision && <Button size="sm" variant="ghost" aria-label={`修改${item.label}`} onClick={() => onEdit(`修改${item.label}`, [item])}>修改</Button>}</TableCell>
    </TableRow>)}</TableBody>
  </Table></Bleed>
}

// The three model uses side by side, one row each: endpoint, model, key and effort are read across and changed together.
const modelColumns = [['_BASE_URL', '端点'], ['_MODEL', '模型'], ['_API_KEY', '密钥'], ['_REASONING_EFFORT', '推理强度']] as const

function Models({groups, revision, onEdit}: {groups: [string, Item[]][]; revision?: Revision | null; onEdit: (title: string, items: Item[]) => void}) {
  return <Bleed><Table stack="phone" bleed aria-label="平台模型">
    <TableHeader variant="muted"><TableRow interactive={false}><TableHead className="w-32">用途</TableHead>{modelColumns.map(([, label]) => <TableHead key={label}>{label}</TableHead>)}<TableHead className="w-20 text-right">操作</TableHead></TableRow></TableHeader>
    <TableBody>{groups.map(([group, items]) => <TableRow key={group}>
      <TableCell lead className="align-top">{group}</TableCell>
      {modelColumns.map(([suffix, label]) => {
        const item = items.find(row => row.name.endsWith(suffix))
        return <TableCell key={suffix} label={label} className="align-top whitespace-normal">{item ? <Shown item={item}/> : <span className="text-muted-foreground">—</span>}</TableCell>
      })}
      <TableCell className="align-top text-right">{revision && <Button size="sm" variant="ghost" aria-label={`修改${group}`} onClick={() => onEdit(`修改${group}`, items)}>修改</Button>}</TableCell>
    </TableRow>)}</TableBody>
  </Table></Bleed>
}

// Tabs of the configuration page: the model uses, the enterprises' own models, each other group, and what each service loaded.
const groupTabs: Record<string, string> = {计费与额度: 'billing', 飞书: 'feishu', 人员: 'people'}
const tabOf = (group: string) => groupTabs[group] || group

export function OpsConfig({onDenied}: {onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Config>('/ops/config', onDenied, '配置读取未完成。')
  // A dialog saves against the revision it was opened on, whatever a later read brings.
  const [editing, setEditing] = useState<{title: string; items: Item[]; revision: number} | null>(null), [intake, setIntake] = useState<{paused: boolean; revision: number} | null>(null), [lateOpen, setLateOpen] = useState(false)
  const [round, setRound] = useState(0)
  const refresh = () => {reload(); setRound(value => value + 1)}
  useEffect(() => {document.title = '配置 · PPAP 运营后台'}, [])
  const {models, shared, others, tabs} = useMemo(() => {
    const out = new Map<string, Item[]>()
    for (const item of data?.items || []) if (!ownPage.has(item.name)) out.set(item.group, [...out.get(item.group) || [], item])
    const groups = [...out], others = groups.filter(([group]) => !modelGroups.has(group) && group !== '模型共用')
    return {models: groups.filter(([group]) => modelGroups.has(group)), shared: groups.filter(([group]) => group === '模型共用'), others, tabs: ['models', 'tenant-models', ...others.map(([group]) => tabOf(group)), 'services']}
  }, [data])
  const [tab, setTab] = useTab(tabs)
  const saved = (result: Saved) => {setEditing(null); setIntake(null); showToast(`已保存为修订 ${result.revision.id}，各服务约 1 分钟内加载。`); reload()}
  const edit = (title: string, items: Item[]) => {if (data?.revision) setEditing({title, items, revision: data.revision.id})}
  const stale = data?.may_change_until ? new Date(data.may_change_until).getTime() < Date.now() : true
  const revision = data?.revision
  const live = data?.instances.filter(row => row.reporting) || [], late = data?.instances.filter(row => !row.reporting) || []
  const loaded = live.filter(row => row.revision === revision?.id && !row.failure).length
  const endpoints = (data?.items.find(item => item.name === 'PPAP_TENANT_MODEL_ALLOWED_BASE_URLS')?.value || '').split(',').map(url => url.trim()).filter(Boolean)
  const [toWhitelist, setToWhitelist] = useState(false)
  const showWhitelist = () => {setTab('models'); setToWhitelist(true)}
  useEffect(() => {
    if (!toWhitelist || tab !== 'models') return
    setToWhitelist(false)
    // The tab's panel mounts its content a render later.
    requestAnimationFrame(() => document.querySelector<HTMLElement>('#ops-model-whitelist button')?.focus())
  }, [toWhitelist, tab])
  const showServices = (event: MouseEvent) => {if (plainClick(event)) {event.preventDefault(); setTab('services')}}
  // While intake is paused or a service has not loaded the current revision, the bar reads itself again every 15 seconds.
  const settling = !!data && (data.intake.paused || loaded < live.length)
  useEffect(() => {
    if (!settling) return
    const timer = setInterval(() => {if (document.visibilityState === 'visible') reload()}, 15000)
    return () => clearInterval(timer)
  }, [settling, reload])
  return <section aria-labelledby="ops-config-title" className="min-w-0 space-y-5 rounded-lg bg-card p-5 max-xl:p-4">
    <header className="flex items-start justify-between gap-3">
      <div className="min-w-0 flex-1 space-y-1"><h1 id="ops-config-title" className="sr-only">配置</h1>{revision ? <RevisionLine revision={revision}/> : data && <p className="text-xs text-muted-foreground">还没有配置修订：API 启动时会把部署里的配置导入为第一份修订。</p>}</div>
      <Refresh loading={loading} onClick={refresh} label="刷新配置"/>
    </header>
    {error && <Alert variant="destructive"><AlertTitle>配置读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取配置…" kind="detail"/>}
    {data && <>
      {stale && <Alert><AlertDescription><p>修改配置要在 30 分钟内登录过，你这次登录已超过 30 分钟。查看不受影响；要修改时先重新登录。</p><Button asChild size="sm" variant="outline"><a href={signInAgain()}>重新登录</a></Button></AlertDescription></Alert>}
      {/* Intake and what the services loaded stay in view on every tab: a model change waits on both. */}
      <section aria-label="受理" className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-md bg-muted px-3.5 py-3 text-sm">
        {data.intake.paused ? <Badge variant="warning">已暂停受理</Badge> : <Badge variant="success">正常受理</Badge>}
        <span>已受理还没处理完的审核和文件检查 <span className="font-medium tabular-nums">{data.intake.unfinished}</span> 项{data.intake.unfinished > 0 && <> · <a href="/ops/running" className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go('/ops/running')}}}>查看进行中</a></>}</span>
        <span>{live.length ? <>各服务 <span className="font-medium tabular-nums">{loaded} / {live.length}</span> 已加载当前修订</> : '还没有服务上报'} · <a href="?tab=services" className="text-primary hover:underline" onClick={showServices}>查看各服务</a></span>
        {revision && <Button size="sm" variant="outline" className="ml-auto" onClick={() => setIntake({paused: data.intake.paused, revision: revision.id})}>{data.intake.paused ? '恢复受理' : '暂停受理'}</Button>}
        <p className="basis-full text-xs text-muted-foreground">改平台模型的端点、模型或推理强度前先暂停受理，等没处理完的变成 0；改完、各服务加载后再恢复。企业自带模型不用暂停受理。</p>
      </section>
      <Tabs value={tab} onValueChange={setTab}>
        <div className="pb-1"><TabsList variant="line" aria-label="配置分类" className="flex-wrap justify-start group-data-horizontal/tabs:h-auto [&>[role=tab]]:flex-none">
          <TabsTrigger value="models">模型</TabsTrigger><TabsTrigger value="tenant-models">企业自带模型</TabsTrigger>
          {others.map(([group]) => <TabsTrigger key={group} value={tabOf(group)}>{group}</TabsTrigger>)}
          <TabsTrigger value="services">服务与部署</TabsTrigger>
        </TabsList></div>
        <TabsContent value="models" className="mt-1"><div className="space-y-5">
          <Models groups={models} revision={revision} onEdit={edit}/>
          <p className="text-xs text-muted-foreground">深度模式模型的端点、模型和密钥都未设置时用文本模型；要单独设置时，端点和模型须一起设置。改一个用途时，它的端点、模型、密钥和推理强度一起保存，保存前会试调。</p>
          {shared.map(([group, items]) => <section key={group} id="ops-model-whitelist" aria-label={group} className="space-y-2.5"><h2 className="text-base font-medium">{group}</h2><Items label={group} items={items} revision={revision} onEdit={edit}/></section>)}
        </div></TabsContent>
        <TabsContent value="tenant-models" className="mt-1"><TenantModels key={round} endpoints={endpoints} onWhitelist={showWhitelist} onDenied={onDenied}/></TabsContent>
        {others.map(([group, items]) => <TabsContent key={group} value={tabOf(group)} className="mt-1"><div className="space-y-3">
          <Items label={group} items={items} revision={revision} onEdit={edit}/>
          {group === '人员' && <p className="text-xs text-muted-foreground">运营人员在<a href="/ops/operators" className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go('/ops/operators')}}}>「运营人员」页</a>管理。</p>}
        </div></TabsContent>)}
        <TabsContent value="services" className="mt-1"><div className="space-y-4">
          <p className="text-xs text-muted-foreground">每个读配置的容器约每分钟检查一次新修订并上报。</p>
          {live.length ? <Bleed><Table stack="phone" bleed aria-label="各服务已加载的修订">
            <TableHeader variant="muted"><TableRow interactive={false}><TableHead>Pod</TableHead><TableHead>容器</TableHead><TableHead className="text-right">已加载修订</TableHead><TableHead>状态</TableHead><TableHead>最近上报</TableHead></TableRow></TableHeader>
            <TableBody>{live.map(row => <TableRow key={`${row.pod}/${row.container}`}>
              <TableCell lead><span className="font-mono text-xs">{row.pod}</span></TableCell>
              <TableCell label="容器">{row.container}</TableCell>
              <TableCell label="已加载修订" className="text-right"><span className="tabular-nums">{row.revision}</span></TableCell>
              <TableCell label="状态">{revision && instanceState(row, revision.id)}</TableCell>
              <TableCell label="最近上报"><time dateTime={row.reported_at}>{time(row.reported_at)}</time></TableCell>
            </TableRow>)}</TableBody>
          </Table></Bleed> : <p className="text-sm text-muted-foreground">还没有服务上报。</p>}
          {late.length > 0 && <Disclosure open={lateOpen} onOpenChange={setLateOpen} summary={`${reportedLate}的容器（${late.length}）`}>
            <p className="text-xs text-muted-foreground">超过 3 分钟没上报，不计入上方的加载数。</p>
            <ul className="grid gap-1 text-xs sm:grid-cols-2">{late.map(row => <li key={`${row.pod}/${row.container}`} className="flex flex-wrap items-baseline gap-2"><span className="font-mono">{row.pod}</span><span className="text-muted-foreground">{row.container} · 修订 {row.revision} · <time dateTime={row.reported_at}>{time(row.reported_at)}</time></span></li>)}</ul>
          </Disclosure>}
          <Disclosure summary={`部署里的引导项（${data.bootstrap.length}）`}>
            <p className="text-xs text-muted-foreground">后台不能查看或修改。登录后台本身和别的服务要用到它们，所以留在部署清单或部署 Secret 里，后台只列名称和位置。</p>
            <ul className="grid gap-1 text-sm sm:grid-cols-2">{data.bootstrap.map(row => <li key={row.name} className="flex flex-wrap items-baseline gap-2"><span className="font-mono text-xs">{row.name}</span><span className="text-xs text-muted-foreground">{row.location}</span></li>)}</ul>
          </Disclosure>
        </div></TabsContent>
      </Tabs>
    </>}
    {editing && <EditDialog key={editing.title} title={editing.title} items={editing.items} revision={editing.revision} onClose={() => setEditing(null)} onSaved={saved}/>}
    {intake && <IntakeDialog paused={intake.paused} revision={intake.revision} onClose={() => setIntake(null)} onSaved={saved}/>}
  </section>
}

/** A value shows four lines; when that cuts it off (a JSON list, say), a button opens the rest. */
function LongValue({value}: {value: string}) {
  const [open, setOpen] = useState(false), [clipped, setClipped] = useState(false)
  const text = useRef<HTMLSpanElement>(null)
  useEffect(() => {
    const node = text.current
    if (!node || open) return
    const measure = () => setClipped(node.scrollHeight > node.clientHeight + 1)
    measure()
    const observer = new ResizeObserver(measure); observer.observe(node)
    return () => observer.disconnect()
  }, [open, value])
  return <span className="grid justify-items-start gap-1">
    <span ref={text} className={`font-mono text-xs break-all whitespace-pre-wrap ${open ? '' : 'line-clamp-4'}`}>{value}</span>
    {(clipped || open) && <Button size="inline" variant="link" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? '收起' : '展开全文'}</Button>}
  </span>
}

function ChangeValue({change, kind, people}: {change: Revision['changes'][number]; kind?: string; people: Record<string, string>}) {
  const show = (value: string | null | undefined) => {
    if (value === null || value === undefined) return <span className="text-muted-foreground">未设置</span>
    if (change.secret) return <span className="font-mono text-xs">指纹 {value}</span>
    if (kind === 'bool') return <span>{isOn(value) ? '开' : '关'}</span>
    if (change.name === 'PPAP_OPS_OPERATORS') return value ? <span>{value.split(',').filter(Boolean).map(identity => people[identity] || '未登录过 PPAP 的人员').join('、')}</span> : <span className="text-muted-foreground">无</span>
    return value === '' ? <span className="text-muted-foreground">空</span> : <LongValue value={value}/>
  }
  return <span className="grid gap-0.5"><span>{show(change.before)}</span><span className="text-muted-foreground">改为 {show(change.after)}</span></span>
}

const changeTabs = ['platform', 'tenant-models'] as const

export function OpsChanges({onDenied}: {onDenied: () => void}) {
  const history = useOpsRead<History>('/ops/config/revisions', onDenied, '修改记录读取未完成。')
  const config = useOpsRead<Config>('/ops/config', onDenied, '配置读取未完成。')
  const [target, setTarget] = useState<Revision | null>(null)
  const [tab, setTab] = useTab(changeTabs)
  useEffect(() => {document.title = '修改记录 · PPAP 运营后台'}, [])
  const revisions = history.data?.revisions || [], current = revisions[0]
  const items = config.data?.items
  // One refresh for the page: the platform's revisions, and the enterprises' changes read again on their tab.
  const [round, setRound] = useState(0)
  const reload = () => {history.reload(); config.reload(); setRound(value => value + 1)}
  return <section aria-labelledby="ops-changes-title" className="min-w-0 space-y-5 rounded-lg bg-card p-5 max-xl:p-4">
    <header className="flex items-start justify-between gap-3"><div className="min-w-0 flex-1 space-y-1"><h1 id="ops-changes-title" className="sr-only">修改记录</h1><p className="text-xs text-muted-foreground">谁在什么时候改了什么。密钥只记指纹。</p></div><Refresh loading={history.loading} onClick={reload} label="刷新修改记录"/></header>
    <Tabs value={tab} onValueChange={setTab}>
    <TabsList variant="line" aria-label="修改记录分类"><TabsTrigger value="platform">平台配置</TabsTrigger><TabsTrigger value="tenant-models">企业自带模型</TabsTrigger></TabsList>
    <TabsContent value="platform" className="mt-1"><div className="space-y-3">
    <p className="text-xs text-muted-foreground">每次修改都是一份完整的修订；撤回会把配置恢复成所选修订的样子，并留下一条新的修订。</p>
    {history.error && <Alert variant="destructive"><AlertTitle>修改记录读取未完成</AlertTitle><AlertDescription><p>{history.error}</p><Button variant="outline" size="sm" onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {history.loading && !history.data && <ReadSkeleton label="正在读取修改记录…" kind="table"/>}
    {history.data && !revisions.length && <p className="py-12 text-center text-sm text-muted-foreground">还没有配置修订。</p>}
    <ol className="divide-y border-y">{revisions.map(revision => <li key={revision.id} className="space-y-2 py-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm"><span className="font-medium tabular-nums">修订 {revision.id}</span>{revision.id === current?.id && <Badge variant="info" className="ml-2">当前</Badge>}<span className="text-muted-foreground"> · {revision.imported ? '导入' : revision.author} · <time dateTime={revision.created_at}>{time(revision.created_at)}</time>{revision.reverted_to ? ` · 撤回到修订 ${revision.reverted_to}` : ''}</span></p>
        {current && revision.id !== current.id && <Button size="sm" variant="outline" onClick={() => setTarget(revision)}>撤回到这一修订</Button>}
      </div>
      {revision.imported ? <p className="text-xs text-muted-foreground">从部署清单和部署 Secret 导入的第一份配置。</p> : <ul className="grid gap-2">{revision.changes.map(change => <li key={change.name} className="grid gap-x-4 gap-y-0.5 text-sm sm:grid-cols-[14rem_1fr]">
        <span className="min-w-0">{labelOf(items, change.name)}<span className="block font-mono text-xs break-all text-muted-foreground">{change.name}</span></span>
        <ChangeValue change={change} kind={items?.find(item => item.name === change.name)?.kind} people={history.data?.people || {}}/>
      </li>)}</ul>}
    </li>)}</ol>
    </div></TabsContent>
    <TabsContent value="tenant-models" className="mt-1"><TenantModelChanges key={round} onDenied={onDenied}/></TabsContent>
    </Tabs>
    {target && current && <RevertDialog target={target} current={current.id} later={revisions.filter(revision => revision.id > target.id)} items={items} onClose={() => setTarget(null)} onSaved={result => {setTarget(null); showToast(`已撤回到修订 ${target.id}，保存为修订 ${result.revision.id}。`); reload()}}/>}
  </section>
}

function RevertDialog({target, current, later, items, onClose, onSaved}: {target: Revision; current: number; later: Revision[]; items?: Item[]; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const {busy, failure, confirm, save} = useSave(onSaved)
  // What the revisions after the target changed: the items this revert may set back.
  const undone = [...new Set(later.flatMap(revision => revision.changes.map(change => change.name)))].map(name => labelOf(items, name))
  const [checked, setChecked] = useState(false)
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>撤回到修订 {target.id}</DialogTitle><DialogDescription>配置会恢复成修订 {target.id} 的样子，保存为一份新的修订；各服务约 1 分钟内加载。之后的修订仍留在记录里。</DialogDescription></DialogHeader>
      {undone.length > 0 && <p className="text-sm">修订 {later.map(revision => revision.id).reverse().join('、')} 改过的这些项会恢复成修订 {target.id} 的值：{undone.join('、')}。</p>}
      {confirm && <SecretConfirm names={confirm} items={items} checked={checked} onChecked={setChecked}/>}
      {failure && <Refusal failure={failure} items={items}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button disabled={busy || Boolean(confirm && !checked)} onClick={() => void save('/ops/config/revert', 'POST', {base_revision: current, target_revision: target.id}, confirm && checked ? confirm : [])}>{busy ? '正在撤回…' : '撤回'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

export function OpsOperators({onDenied}: {onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Operators>('/ops/operators', onDenied, '运营人员读取未完成。')
  const [query, setQuery] = useState(''), [found, setFound] = useState<Person[] | null>(null), [searching, setSearching] = useState(false)
  const [pending, setPending] = useState<{person: Person; add: boolean} | null>(null)
  useEffect(() => {document.title = '运营人员 · PPAP 运营后台'}, [])
  const managed = (data?.operators || []).filter(person => !person.fallback).map(person => person.identity)
  async function search() {
    if (!query.trim()) return
    setSearching(true)
    try {setFound((await request<{people: Person[]}>(`/ops/operators/candidates?q=${encodeURIComponent(query.trim())}`)).people)}
    catch {setFound([])}
    finally {setSearching(false)}
  }
  return <section aria-labelledby="ops-operators-title" className="min-w-0 space-y-5 rounded-lg bg-card p-5 max-xl:p-4">
    <header className="flex items-start justify-between gap-3"><div className="min-w-0 flex-1 space-y-1"><h1 id="ops-operators-title" className="sr-only">运营人员</h1><p className="text-xs text-muted-foreground">运营人员能进运营后台，查看用量、修改配置。部署 Secret 里的兜底运营人员在这里删不掉；名单至少留一位。</p></div><Refresh loading={loading} onClick={reload} label="刷新运营人员"/></header>
    {error && <Alert variant="destructive"><AlertTitle>运营人员读取未完成</AlertTitle><AlertDescription><p>{error}</p><Button variant="outline" size="sm" onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取运营人员…" kind="table"/>}
    {data && <div className="-mx-5 border-t max-xl:-mx-4 max-md:mx-0 max-md:border-t-0"><Table stack="phone" bleed aria-label="运营人员">
      <TableHeader variant="muted"><TableRow interactive={false}><TableHead>姓名</TableHead><TableHead>企业</TableHead><TableHead>来源</TableHead><TableHead className="w-20 text-right">操作</TableHead></TableRow></TableHeader>
      <TableBody>{data.operators.map(person => <TableRow key={person.identity}>
        <TableCell lead>{person.name}</TableCell>
        <TableCell label="企业">{person.enterprise || <span className="text-muted-foreground">未取得名称</span>}</TableCell>
        <TableCell label="来源">{person.fallback ? <Badge variant="secondary">兜底（部署 Secret）</Badge> : <Badge variant="outline">后台添加</Badge>}</TableCell>
        <TableCell className="text-right">{!person.fallback && <Button size="sm" variant="ghost" disabled={data.operators.length <= 1} onClick={() => setPending({person, add: false})}>移除</Button>}</TableCell>
      </TableRow>)}</TableBody>
    </Table></div>}
    {data && <section aria-label="添加运营人员" className="space-y-2.5">
      <h2 className="text-base font-medium">添加运营人员</h2>
      <p className="text-xs text-muted-foreground">只能添加用飞书登录过 PPAP 的人。按姓名搜索：</p>
      <form role="search" className="flex flex-wrap gap-2" onSubmit={event => {event.preventDefault(); void search()}}>
        <Input type="search" aria-label="按姓名搜索登录过 PPAP 的人" placeholder="姓名" className="w-60 max-md:w-full" value={query} maxLength={50} onChange={event => {setQuery(event.target.value); setFound(null)}}/>
        <Button type="submit" variant="outline" disabled={searching || !query.trim()}>{searching ? '正在搜索…' : '搜索'}</Button>
      </form>
      {found && (found.length ? <ul className="grid gap-1.5">{found.map(person => <li key={person.identity} className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2 text-sm"><span>{person.name}<span className="text-muted-foreground"> · {person.enterprise || '未取得企业名称'}</span></span><Button size="sm" variant="outline" onClick={() => setPending({person, add: true})}>添加</Button></li>)}</ul> : <p className="text-sm text-muted-foreground">没有找到登录过 PPAP 的同名人员。</p>)}
    </section>}
    {pending && data && <OperatorDialog pending={pending} revision={data.revision} managed={managed} onClose={() => setPending(null)} onSaved={result => {setPending(null); setFound(null); showToast(`已保存为修订 ${result.revision.id}，各服务约 1 分钟内生效。`); reload()}}/>}
  </section>
}

function OperatorDialog({pending, revision, managed, onClose, onSaved}: {pending: {person: Person; add: boolean}; revision: number | null; managed: string[]; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const {busy, failure, save} = useSave(onSaved)
  const {person, add} = pending
  const next = add ? [...managed, person.identity] : managed.filter(identity => identity !== person.identity)
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>{add ? '添加运营人员' : '移除运营人员'}</DialogTitle><DialogDescription>{add ? `${person.name}（${person.enterprise || '未取得企业名称'}）可以进运营后台、查看用量和修改配置。` : `${person.name} 不能再进运营后台。`}各服务约 1 分钟内生效。</DialogDescription></DialogHeader>
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button variant={add ? 'default' : 'destructive'} disabled={busy || revision === null} onClick={() => void save('/ops/config', 'PUT', {base_revision: revision, values: {PPAP_OPS_OPERATORS: next.join(',') || null}, secrets: {}})}>{busy ? '正在保存…' : add ? '添加' : '移除'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}
