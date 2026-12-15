// 配置 (#390, #430): the platform's own settings in four tabs, what runs now and what each service has loaded. Settings
// of one enterprise (admission, its own free points, its own model, its Feishu Project spaces) are only summed up here and
// changed on that enterprise's page. Secrets are written, never read back: only set or not and a fingerprint show. A
// change is the person's own act: a sign-in older than 30 minutes signs in again, a secret is confirmed once more, and a
// change made on an older revision than the current one is refused rather than overwriting it. Setting names show only
// on the deployment tab, where engineers look for them.
import {useEffect, useMemo, useState, type MouseEvent, type ReactNode} from 'react'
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
import {Bleed, Refresh, TenantName, deepEfforts, directEfforts, effortName, go, number, plainClick, signInAgain, tenantAddress, time, useOpsRead, useTab, write} from './usage'
import {TenantModelsOverview} from './tenant-models'
import {SpaceName, SpaceState, SpaceTypes} from './spaces'

type Config = components['schemas']['OpsConfig']
export type Item = components['schemas']['OpsConfigItem']
type Revision = components['schemas']['OpsConfigRevision']
export type Saved = components['schemas']['OpsConfigSaved']
type Usage = components['schemas']['OpsUsageOverview']
type Spaces = components['schemas']['OpsSpaces']
type Models = components['schemas']['OpsTenantModels']

const modelGroups = new Set(['文本模型', '识图模型', '深度模式模型'])
const reportedLate = '长时间未上报'
export const ALLOWLIST = 'PPAP_CURRENT_TENANT_ALLOWLIST', OVERRIDES = 'FEISHU_TRIAL_QUOTA_OVERRIDES', OPERATORS = 'PPAP_OPS_OPERATORS', REVIEWERS = 'PPAP_CLAUSE_REVIEWERS', INTAKE = 'PPAP_INTAKE_PAUSED'
// Where each platform item is shown; set per enterprise or on the people page, the rest are not listed as items.
const elsewhere = new Set([ALLOWLIST, OVERRIDES, OPERATORS, REVIEWERS, INTAKE])
const billingItems = ['PPAP_USAGE_CHARGE_ENABLED', 'FEISHU_FREE_TRIAL_QUOTA_POINTS']
const feishuItems = ['PPAP_FEISHU_NOTIFICATIONS_ENABLED']
const pluginItems = ['PPAP_MEEGO_PLUGIN_ID']
// Each plugin's secret and event token: changed per plugin in its row of the plugins table, not listed as items.
const pluginSecrets = ['PPAP_MEEGO_PLUGIN_SECRET', 'PPAP_MEEGO_PLUGINS', 'PPAP_MEEGO_EVENT_TOKENS']
export const WHITELIST = 'PPAP_TENANT_MODEL_ALLOWED_BASE_URLS'

/** A plugin credential a change replaces, as the change log reads it. */
export type PluginPart = {plugin_id: string; part: 'default' | 'secret' | 'event_token'; before: string | boolean | null; after: string | boolean | null}
export type Failure = {code?: string; status?: number; names?: string[]; plugins?: PluginPart[]; models?: string[]; paused?: boolean; unfinished?: number; behind?: number; revision?: number; reason?: string}

/** The admission list as stored: enterprise keys separated by commas. */
export const listed = (value?: string | null) => (value || '').split(',').map(key => key.trim()).filter(Boolean)
/** An enterprise's own free points as stored: a JSON object of points by enterprise; unreadable reads as none. */
export function overridesOf(value?: string | null): Record<string, number> {
  try {
    const found = JSON.parse(value || '{}')
    return found && typeof found === 'object' && !Array.isArray(found) ? Object.fromEntries(Object.entries(found).filter(([, points]) => typeof points === 'number')) as Record<string, number> : {}
  } catch {return {}}
}

export function labelOf(items: Item[] | undefined, name: string) {
  const item = items?.find(row => row.name === name)
  if (!item) return name === OPERATORS ? '运营人员' : name === INTAKE ? '暂停受理' : name === REVIEWERS ? '条文审阅人' : name === ALLOWLIST ? '已开通的企业' : name
  return modelGroups.has(item.group) ? `${item.group}${item.label}` : item.label
}

export function failureText(failure: Failure, items?: Item[]): ReactNode {
  const names = (failure.names || []).map(name => labelOf(items, name)).join('、')
  switch (failure.code) {
    case 'reauthentication_required': return '修改配置要在 30 分钟内登录过。请重新登录后再保存；填过的内容，重新登录后要重新填写。'
    case 'config_revision_conflict': return `配置刚被修改过（现在是修订 ${failure.revision ?? ''}），这次没有保存。请刷新后在最新配置上重新修改。`
    case 'config_unchanged': return '和当前配置相同，没有需要保存的改动。'
    case 'config_invalid': return `这些配置的值不能用：${names}。没有保存。${(failure.names || []).some(name => name === OPERATORS || name === REVIEWERS) ? '名单里只能是用飞书登录过 PPAP 的人。' : ''}`
    case 'admission_protected': return failure.reason === 'operators_enterprise' ? '运营人员所在的企业不能关闭：关掉后运营人员自己也进不来。这次没有保存。' : '已开通的企业名单不能清空：清空后谁都进不来。这次没有保存。'
    case 'not_found': return '没有这份修订。请刷新后重试。'
    case 'config_name_unknown': return `后台不管理这些配置：${names}。`
    case 'model_check_failed': return `用新配置调用${(failure.models || []).map(model => ({text: '文本模型', vision: '识图模型', coding: '深度模式模型'} as Record<string, string>)[model] || model).join('、')}没有成功，没有保存。请核对端点、模型和密钥。`
    case 'execution_switch_not_ready': return <>改模型、端点或推理强度会改变已受理审核的执行环境，需要先暂停受理、等已受理的审核和文件检查处理完、各服务都加载了当前修订。现在：{failure.paused ? '已暂停受理' : '还在受理'}，未处理完的审核和文件检查 {failure.unfinished ?? 0} 项{failure.unfinished ? <>（<a href="/ops/running" className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go('/ops/running')}}}>查看</a>）</> : null}，未加载当前修订的服务 {failure.behind ?? 0} 个。</>
    case 'instances_not_current': return `还有 ${failure.behind ?? 0} 个服务没加载当前修订。各服务约 1 分钟内会加载，加载后再恢复受理。`
    case 'secret_confirmation_required': return '替换密钥需要再确认一次。'
    case 'plugin_default_kept': return '默认插件不能移除。先在另一个插件那一行点「设为默认」。'
    case 'plugin_serving_spaces': return '还有生效的飞书项目空间在用这个插件，不能移除。先在付费企业的企业页「入口」里停用这些空间。'
    case 'plugin_secret_required': return '新添加的插件要填插件密钥。'
    case 'web_session_required': case 'platform_operator_required': return '只有平台运营人员在网页登录后可以修改配置。'
    default: return failure.status && failure.status >= 500 ? '服务暂时不可用，配置没有保存。请稍后重试。' : '配置没有保存，请刷新后重试。'
  }
}

/** Save a change; asks once more before replacing a secret and tells how a refusal can be resolved. */
/** Saving a change, with the second confirmation of the secrets it replaces. A confirmation covers only the secrets it
 * named: when the server names others (what is being saved changed), it is asked again, unticked. */
export function useSave(onSaved: (saved: Saved) => void) {
  const [busy, setBusy] = useState(false), [failure, setFailure] = useState<Failure | null>(null)
  const [confirm, setConfirm] = useState<Confirm | null>(null), [checked, setChecked] = useState(false)
  async function save(path: string, method: 'PUT' | 'POST', body: Record<string, unknown>) {
    setBusy(true); setFailure(null)
    try {
      const saved = await write<Saved>(path, method, {...body, confirm_secrets: confirm && checked ? confirm.names : []})
      setConfirm(null); setChecked(false); onSaved(saved)
    } catch (cause) {
      const refusal = cause as Failure
      if (refusal.code === 'secret_confirmation_required' && refusal.names?.length) {setConfirm({names: refusal.names, plugins: refusal.plugins || []}); setChecked(false)}
      else setFailure(refusal)
    } finally {setBusy(false)}
  }
  /** Anything changed in what is being saved: the earlier refusal and confirmation no longer apply. */
  const reset = () => {setFailure(null); setConfirm(null); setChecked(false)}
  return {busy, failure, confirm, checked, setChecked, save, reset}
}

export function Refusal({failure, items}: {failure: Failure; items?: Item[]}) {
  return <Alert variant="destructive"><AlertDescription><p>{failureText(failure, items)}</p>{failure.code === 'reauthentication_required' && <Button asChild size="sm" variant="outline"><a href={signInAgain()}>重新登录</a></Button>}</AlertDescription></Alert>
}

/** The secrets a change replaces or clears, waiting for the second confirmation. */
export type Confirm = {names: string[]; plugins: PluginPart[]}

/** Each secret by its business name; plugin credentials one plugin at a time. */
function confirmParts({names, plugins}: Confirm, items?: Item[]) {
  const parts = names.filter(name => ![...pluginItems, ...pluginSecrets].includes(name) || !plugins.length).map(name => labelOf(items, name))
  for (const {plugin_id, part, after} of plugins) {
    if (part === 'default') parts.push(after ? `插件 ${plugin_id} 改为默认插件` : `插件 ${plugin_id} 不再是默认插件`)
    else parts.push(`插件 ${plugin_id} 的${part === 'secret' ? '密钥' : '事件验签'}${after ? '' : '（清除）'}`)
  }
  return parts
}

export function SecretConfirm({confirm, items, checked, onChecked}: {confirm: Confirm; items?: Item[]; checked: boolean; onChecked: (value: boolean) => void}) {
  return <Alert><AlertTitle>确认改动密钥</AlertTitle><AlertDescription>
    <p>这次会替换或清除：{confirmParts(confirm, items).join('、')}。保存后各服务约 1 分钟内生效；页面只显示指纹，看不到原文。要退回，可以在修改记录里撤回这份修订。</p>
    <Label><Checkbox checked={checked} onCheckedChange={value => onChecked(value === true)}/>我确认这些密钥的改动</Label>
  </AlertDescription></Alert>
}

/** A switch as the services read it (pydantic's truthy words). */
export const isOn = (value?: string | null) => ['true', '1', 'yes', 'on'].includes((value ?? '').trim().toLowerCase())

/** The value as the page shows it: a secret only as set or not and its fingerprint. */
function Shown({item}: {item: Item}) {
  if (item.secret) return item.set ? <span className="inline-flex flex-wrap items-center gap-1.5"><Badge variant="secondary">已设置</Badge><span className="font-mono text-xs text-muted-foreground">指纹 {item.fingerprint}</span></span> : <Badge variant="outline">未设置</Badge>
  if (!item.set && item.kind === 'effort' && !item.default) return <span className="text-muted-foreground">未设置，由模型决定</span>
  if (!item.set) return <span className="text-muted-foreground">未设置{item.default ? `，按默认：${item.kind === 'bool' ? (isOn(item.default) ? '开' : '关') : item.kind === 'int' ? number(Number(item.default)) : item.kind === 'effort' ? effortName(item.default) : item.default}` : ''}</span>
  if (item.kind === 'bool') return <span>{isOn(item.value) ? '开' : '关'}</span>
  if (item.value === '') return <span className="text-muted-foreground">空</span>
  return <span className="font-mono text-xs break-all whitespace-pre-wrap">{item.value}</span>
}

const fieldValue = (item: Item) => item.secret ? '' : item.value ?? ''
// The deep mode reads its effort from a closed set and uses medium while unset; the direct calls leave it to the model.
const DEEP_EFFORT = 'PPAP_MODEL_CODING_REASONING_EFFORT'

function Field({item, value, clear, name, onValue, onClear}: {item: Item; value: string; clear: boolean; name: boolean; onValue: (value: string) => void; onClear: (value: boolean) => void}) {
  const id = `ops-${item.name}`
  const label = <Label htmlFor={id}>{item.label}{name && <span className="font-mono text-xs font-normal text-muted-foreground">{item.name}</span>}</Label>
  if (item.kind === 'bool') return <div className="flex items-center justify-between gap-3">{label}<Switch id={id} checked={isOn(value)} onCheckedChange={next => onValue(next ? 'true' : 'false')}/></div>
  if (item.secret) return <div className="grid gap-1.5">{label}
    <Input id={id} type="password" autoComplete="new-password" spellCheck={false} disabled={clear} placeholder={item.set ? `已设置（指纹 ${item.fingerprint}），留空不改` : '未设置，留空不改'} value={value} onChange={event => onValue(event.target.value)}/>
    {item.set && <Label><Checkbox checked={clear} onCheckedChange={next => onClear(next === true)}/>清除这项密钥</Label>}
  </div>
  // Reasoning effort: one of the values the model service accepts, or unset (the deep mode's default, else the model's).
  if (item.kind === 'effort') return <div className="grid gap-1.5">{label}
    <Select value={value || 'model'} onValueChange={next => onValue(next === 'model' ? '' : next)}>
      <SelectTrigger id={id} className="w-full"><SelectValue/></SelectTrigger>
      <SelectContent><SelectItem value="model">{item.name === DEEP_EFFORT ? `默认：${effortName(item.default || 'medium')}` : '由模型决定'}</SelectItem>{(item.name === DEEP_EFFORT ? deepEfforts : directEfforts).map(effort => <SelectItem key={effort} value={effort}>{effortName(effort)}</SelectItem>)}</SelectContent>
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
function EditDialog({items, revision, title, names, onClose, onSaved}: {items: Item[]; revision: number; title: string; names: boolean; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const [values, setValues] = useState(() => Object.fromEntries(items.map(item => [item.name, fieldValue(item)])))
  const [cleared, setCleared] = useState<Record<string, boolean>>({})
  const {busy, failure, confirm, checked, setChecked, save, reset} = useSave(onSaved)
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
  const submit = () => void save('/ops/config', 'PUT', body())
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent className="sm:max-w-xl">
      <DialogHeader><DialogTitle>{title}</DialogTitle><DialogDescription>保存后成为新的修订，各服务约 1 分钟内加载，不用重启。{model && ' 保存前会用新配置把改到的模型各调用一次，调用失败就不保存。'}</DialogDescription></DialogHeader>
      {execution && <Alert><AlertDescription>改端点、模型或推理强度前，先点页面上方的「暂停受理」，等已受理的审核处理完；改完、各服务加载后再恢复受理。</AlertDescription></Alert>}
      <form id="ops-edit" className="grid gap-4" onSubmit={event => {event.preventDefault(); submit()}} onChange={reset}>
        {items.map(item => <Field key={item.name} item={item} name={names} value={values[item.name]} clear={Boolean(cleared[item.name])} onValue={value => {setValues(current => ({...current, [item.name]: value})); reset()}} onClear={value => {setCleared(current => ({...current, [item.name]: value})); reset()}}/>)}
      </form>
      {confirm && <SecretConfirm confirm={confirm} items={items} checked={checked} onChecked={setChecked}/>}
      {failure && <Refusal failure={failure} items={items}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button type="submit" form="ops-edit" disabled={busy || Boolean(confirm && !checked)}>{busy ? (model ? '正在检查模型并保存…' : '正在保存…') : confirm ? '确认并保存' : '保存'}</Button></DialogFooter>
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

/** The items of one part, each with its value and a change of its own; setting names only where engineers look. */
function Items({label, items, revision, names = false, onEdit}: {label: string; items: Item[]; revision?: Revision | null; names?: boolean; onEdit: (title: string, items: Item[]) => void}) {
  return <Bleed><Table stack="phone" bleed aria-label={label} className="md:table-fixed">
    <TableHeader variant="muted"><TableRow interactive={false}><TableHead className="w-80">配置</TableHead><TableHead>当前值</TableHead><TableHead className="w-20 text-right">操作</TableHead></TableRow></TableHeader>
    <TableBody>{items.map(item => <TableRow key={item.name}>
      <TableCell lead className="align-top whitespace-normal"><span className="block">{item.label}</span>{names && <span className="block font-mono text-xs break-all text-muted-foreground">{item.name}</span>}</TableCell>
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

const goTo = (href: string) => (event: MouseEvent) => {if (plainClick(event)) {event.preventDefault(); go(href)}}

/** Each whitelisted endpoint with the enterprises whose own model uses it. */
function Whitelist({item, models, revision, onEdit}: {item: Item; models: Models | null; revision?: Revision | null; onEdit: (title: string, items: Item[]) => void}) {
  const endpoints = listed(item.value)
  return <section id="ops-model-whitelist" aria-labelledby="ops-whitelist-title" className="space-y-2.5">
    <div className="flex flex-wrap items-center justify-between gap-2"><h2 id="ops-whitelist-title" className="text-base font-medium">{item.label}</h2>{revision && <Button size="sm" variant="outline" onClick={() => onEdit(`修改${item.label}`, [item])}>修改</Button>}</div>
    <p className="text-xs text-muted-foreground">平台模型和企业自带模型的端点都只能用这里列出的地址。删掉地址会让用它的企业模型不可用，删之前先暂停受理。</p>
    {endpoints.length ? <Bleed><Table stack="phone" bleed aria-label={item.label}>
      <TableHeader variant="muted"><TableRow interactive={false}><TableHead>端点</TableHead><TableHead>在用它的企业自带模型</TableHead></TableRow></TableHeader>
      <TableBody>{endpoints.map(url => {
        const users = (models?.models || []).filter(model => model.base_url === url)
        return <TableRow key={url}>
          <TableCell lead className="align-top whitespace-normal"><span className="font-mono text-xs break-all">{url}</span></TableCell>
          <TableCell label="在用它的企业自带模型" className="align-top whitespace-normal">{users.length ? <span className="flex flex-wrap gap-x-3 gap-y-1">{users.map(model => <TenantName key={model.tenant_key} tenant={model} hint={models?.hints[model.tenant_key]} href={tenantAddress(model.tenant_key, 'settings')}/>)}</span> : <span className="text-muted-foreground">{models ? '没有' : '—'}</span>}</TableCell>
        </TableRow>
      })}</TableBody>
    </Table></Bleed> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">白名单是空的：平台模型和企业自带模型都不能设置端点。</p>}
  </section>
}

/** Enterprises with free points of their own, with what they used; changed on each enterprise's page. */
function OwnQuotas({value, usage}: {value?: string | null; usage: Usage | null}) {
  const own = Object.entries(overridesOf(value))
  const rows = new Map((usage?.tenants || []).map(tenant => [tenant.tenant_key, tenant]))
  return <section aria-labelledby="ops-own-quotas" className="space-y-2.5">
    <h2 id="ops-own-quotas" className="text-base font-medium">单独额度的企业 <span className="text-sm font-normal text-muted-foreground">{own.length}</span></h2>
    <p className="text-xs text-muted-foreground">其余企业用上方的共享免费额度。在企业页「设置」里修改或恢复为共享额度。</p>
    {own.length ? <Bleed><Table stack="phone" bleed aria-label="单独额度的企业">
      <TableHeader variant="muted"><TableRow interactive={false}><TableHead>企业</TableHead><TableHead className="text-right">单独额度</TableHead><TableHead className="text-right">已用</TableHead></TableRow></TableHeader>
      <TableBody>{own.map(([key, points]) => {
        const row = rows.get(key)
        return <TableRow key={key}>
          <TableCell lead className="align-top"><TenantName tenant={{tenant_key: key, name: row?.name ?? null}} hint={row?.hint} href={tenantAddress(key, 'settings')}/></TableCell>
          <TableCell label="单独额度" className="align-top text-right"><span className="tabular-nums">{number(points)} 点</span></TableCell>
          <TableCell label="已用" className="align-top text-right">{row?.free ? <span className="tabular-nums">{number(row.free.used)} 点</span> : <span className="text-muted-foreground">{usage ? '未取得' : '—'}</span>}</TableCell>
        </TableRow>
      })}</TableBody>
    </Table></Bleed> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">没有企业设置单独额度。</p>}
  </section>
}

/** Every Feishu Project space ever registered, with the enterprise that pays; changed on each enterprise's page. */
function SpacesOverview({onDenied}: {onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Spaces>('/ops/meego-spaces', onDenied, '飞书项目空间读取未完成。')
  return <section aria-labelledby="ops-spaces-title" className="space-y-2.5">
    <h2 id="ops-spaces-title" className="text-base font-medium">飞书项目空间 {data && <span className="text-sm font-normal text-muted-foreground">{data.spaces.length} 个，{data.spaces.filter(space => space.state === 'active').length} 个生效</span>}</h2>
    <p className="text-xs text-muted-foreground">插件只服务这里生效的空间。在付费企业的企业页「入口」里登记或停用。</p>
    {error && <Alert variant="destructive"><AlertDescription><p>{error}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取飞书项目空间…" kind="table"/>}
    {data && (data.spaces.length ? <Bleed><Table stack="phone" bleed aria-label="飞书项目空间">
      <TableHeader variant="muted"><TableRow interactive={false}><TableHead>空间</TableHead><TableHead>付费企业</TableHead><TableHead>插件 ID</TableHead><TableHead>工作项类型</TableHead><TableHead>状态</TableHead></TableRow></TableHeader>
      <TableBody>{data.spaces.map(space => <TableRow key={`${space.plugin_id}/${space.project_key}`}>
        <TableCell lead className="align-top whitespace-normal"><SpaceName space={space}/></TableCell>
        <TableCell label="付费企业" className="align-top"><TenantName tenant={{tenant_key: space.tenant_key, name: space.tenant_name}} hint={data.hints[space.tenant_key]} href={tenantAddress(space.tenant_key, 'entries')}/></TableCell>
        <TableCell label="插件 ID" className="align-top"><span className="font-mono text-xs break-all">{space.plugin_id}</span></TableCell>
        <TableCell label="工作项类型" className="align-top whitespace-normal"><SpaceTypes keys={space.work_item_type_keys} names={space.work_item_type_names}/></TableCell>
        <TableCell label="状态" className="align-top"><SpaceState space={space}/></TableCell>
      </TableRow>)}</TableBody>
    </Table></Bleed> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">还没有登记飞书项目空间。</p>)}
  </section>
}

type Plugin = Config['plugins'][number]
/** What a plugin change replaces, in words: its secret or its event token, wherever either is stored. */

/** The Feishu Project plugins PPAP serves, each by its ID with its secret's and event token's fingerprints; each is
 * changed in its own row, so changing one never asks for another's secret. */
function Plugins({plugins, revision, onSaved}: {plugins: Config['plugins']; revision: number; onSaved: (saved: Saved) => void}) {
  const [editing, setEditing] = useState<{plugin?: Plugin} | null>(null), [removing, setRemoving] = useState<Plugin | null>(null), [defaulting, setDefaulting] = useState<Plugin | null>(null)
  const print = (value: string | null) => value ? <span className="font-mono text-xs">指纹 {value}</span> : <Badge variant="outline">未设置</Badge>
  const saved = (result: Saved) => {setEditing(null); setRemoving(null); setDefaulting(null); onSaved(result)}
  return <>
    {plugins.length ? <Bleed><Table stack="phone" bleed aria-label="飞书项目插件">
      <TableHeader variant="muted"><TableRow interactive={false}><TableHead>插件 ID</TableHead><TableHead>插件密钥</TableHead><TableHead>事件验签</TableHead><TableHead className="w-32">操作</TableHead></TableRow></TableHeader>
      <TableBody>{plugins.map(plugin => <TableRow key={plugin.plugin_id}>
        <TableCell lead className="align-top"><span className="font-mono text-xs break-all">{plugin.plugin_id}</span>{plugin.default && <Badge variant="secondary" className="ml-2">默认</Badge>}</TableCell>
        <TableCell label="插件密钥" className="align-top">{print(plugin.secret_fingerprint)}</TableCell>
        <TableCell label="事件验签" className="align-top">{print(plugin.event_token_fingerprint)}</TableCell>
        <TableCell className="align-top"><span className="inline-flex gap-1">
          <Button size="sm" variant="ghost" aria-label={`修改插件 ${plugin.plugin_id} 的密钥`} onClick={() => setEditing({plugin})}>修改</Button>
          {!plugin.default && <Button size="sm" variant="ghost" aria-label={`把插件 ${plugin.plugin_id} 设为默认`} onClick={() => setDefaulting(plugin)}>设为默认</Button>}
          {!plugin.default && <Button size="sm" variant="ghost" aria-label={`移除插件 ${plugin.plugin_id}`} onClick={() => setRemoving(plugin)}>移除</Button>}
        </span></TableCell>
      </TableRow>)}</TableBody>
    </Table></Bleed> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">没有设置飞书项目插件。</p>}
    <Button size="sm" variant="outline" onClick={() => setEditing({})}>添加插件</Button>
    {editing && <PluginDialog plugin={editing.plugin} listed={plugins.map(plugin => plugin.plugin_id)} revision={revision} onClose={() => setEditing(null)} onSaved={saved}/>}
    {removing && <RemovePluginDialog plugin={removing} revision={revision} onClose={() => setRemoving(null)} onSaved={saved}/>}
    {defaulting && <DefaultPluginDialog plugin={defaulting} current={plugins.find(plugin => plugin.default)?.plugin_id} revision={revision} onClose={() => setDefaulting(null)} onSaved={saved}/>}
  </>
}

/** Add a plugin, or replace one plugin's secret or event token; a field left empty keeps what is set. */
function PluginDialog({plugin, listed, revision, onClose, onSaved}: {plugin?: Plugin; listed: string[]; revision: number; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const [id, setId] = useState(''), [secret, setSecret] = useState(''), [token, setToken] = useState('')
  const {busy, failure, confirm, checked, setChecked, save, reset: changed} = useSave(onSaved)
  const submit = () => void save('/ops/config/plugins', 'POST', {base_revision: revision, plugin_id: plugin ? plugin.plugin_id : id.trim(), secret: secret || null, event_token: token || null})
  // Adding a plugin already listed would replace its secret: that is 「修改」 on its row.
  const taken = !plugin && listed.includes(id.trim())
  const keep = (fingerprint: string | null) => fingerprint ? `已设置（指纹 ${fingerprint}），留空不改` : '未设置，留空不改'
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>{plugin ? `修改插件 ${plugin.plugin_id}` : '添加飞书项目插件'}</DialogTitle><DialogDescription>只改这个插件，其他插件的密钥不动。保存后成为新的修订，各服务约 1 分钟内加载。插件 ID、密钥和验签在飞书项目开发者后台的插件信息里。</DialogDescription></DialogHeader>
      <form id="ops-plugin" className="grid gap-4" onSubmit={event => {event.preventDefault(); submit()}}>
        {!plugin && <div className="grid gap-1.5"><Label htmlFor="ops-plugin-id">插件 ID</Label><Input id="ops-plugin-id" spellCheck={false} required aria-invalid={taken} aria-describedby={taken ? 'ops-plugin-taken' : undefined} value={id} onChange={event => {setId(event.target.value); changed()}}/>{taken && <p id="ops-plugin-taken" className="text-xs text-destructive">这个插件已在列表里。要换它的密钥或验签，点它那一行的「修改」。</p>}</div>}
        <div className="grid gap-1.5"><Label htmlFor="ops-plugin-secret">插件密钥</Label><Input id="ops-plugin-secret" type="password" autoComplete="new-password" spellCheck={false} required={!plugin} placeholder={plugin ? keep(plugin.secret_fingerprint) : ''} value={secret} onChange={event => {setSecret(event.target.value); changed()}}/></div>
        <div className="grid gap-1.5"><Label htmlFor="ops-plugin-token">事件验签</Label><Input id="ops-plugin-token" type="password" autoComplete="new-password" spellCheck={false} placeholder={plugin ? keep(plugin.event_token_fingerprint) : '不收飞书项目事件可以不填'} value={token} onChange={event => {setToken(event.target.value); changed()}}/></div>
      </form>
      {confirm && <SecretConfirm confirm={confirm} checked={checked} onChecked={setChecked}/>}
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button type="submit" form="ops-plugin" disabled={busy || taken || Boolean(confirm && !checked) || (!plugin && (!id.trim() || !secret)) || (Boolean(plugin) && !secret && !token)}>{busy ? '正在保存…' : confirm ? '确认并保存' : '保存'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

function DefaultPluginDialog({plugin, current, revision, onClose, onSaved}: {plugin: Plugin; current?: string; revision: number; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const {busy, failure, confirm, checked, setChecked, save} = useSave(onSaved)
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>把插件 {plugin.plugin_id} 设为默认</DialogTitle><DialogDescription>飞书项目的请求没带插件 ID 时，改按这个插件处理{current ? `；插件 ${current} 不再是默认，照常服务` : ''}。各插件的密钥和验签不变。保存后成为新的修订，各服务约 1 分钟内加载。</DialogDescription></DialogHeader>
      {confirm && <SecretConfirm confirm={confirm} checked={checked} onChecked={setChecked}/>}
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button disabled={busy || Boolean(confirm && !checked)} onClick={() => void save('/ops/config/plugins', 'POST', {base_revision: revision, plugin_id: plugin.plugin_id, make_default: true})}>{busy ? '正在保存…' : confirm ? '确认并保存' : '设为默认'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

function RemovePluginDialog({plugin, revision, onClose, onSaved}: {plugin: Plugin; revision: number; onClose: () => void; onSaved: (saved: Saved) => void}) {
  const {busy, failure, confirm, checked, setChecked, save} = useSave(onSaved)
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>移除插件 {plugin.plugin_id}</DialogTitle><DialogDescription>移除后 PPAP 不再服务这个插件，它的密钥和验签一起删掉。还有生效空间在用它时不能移除。</DialogDescription></DialogHeader>
      {confirm && <SecretConfirm confirm={confirm} checked={checked} onChecked={setChecked}/>}
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button variant="destructive" disabled={busy || Boolean(confirm && !checked)} onClick={() => void save('/ops/config/plugins', 'POST', {base_revision: revision, plugin_id: plugin.plugin_id, remove: true})}>{busy ? '正在移除…' : '移除'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

const configTabs = ['models', 'billing', 'feishu', 'deploy'] as const

export function OpsConfig({onDenied}: {onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Config>('/ops/config', onDenied, '配置读取未完成。')
  const models = useOpsRead<Models>('/ops/tenant-models', onDenied, '企业自带模型读取未完成。')
  const usage = useOpsRead<Usage>('/ops/usage', onDenied)
  // A dialog saves against the revision it was opened on, whatever a later read brings.
  const [editing, setEditing] = useState<{title: string; items: Item[]; revision: number} | null>(null), [intake, setIntake] = useState<{paused: boolean; revision: number} | null>(null), [lateOpen, setLateOpen] = useState(false)
  const [round, setRound] = useState(0)
  const refresh = () => {reload(); models.reload(); usage.reload(); setRound(value => value + 1)}
  useEffect(() => {document.title = '配置 · PPAP 运营后台'}, [])
  const parts = useMemo(() => {
    const items = (data?.items || []).filter(item => !elsewhere.has(item.name))
    const groups = new Map<string, Item[]>()
    for (const item of items) if (modelGroups.has(item.group)) groups.set(item.group, [...groups.get(item.group) || [], item])
    const pick = (names: string[]) => names.map(name => items.find(item => item.name === name)).filter((item): item is Item => Boolean(item))
    const placed = new Set([...items.filter(item => modelGroups.has(item.group)).map(item => item.name), WHITELIST, ...billingItems, ...feishuItems, ...pluginItems, ...pluginSecrets])
    return {
      models: [...groups], whitelist: items.find(item => item.name === WHITELIST), billing: pick(billingItems), feishu: pick(feishuItems), 
      // The wiring the platform needs and any item not placed elsewhere: shown with its name, for engineers.
      wiring: items.filter(item => !placed.has(item.name)),
    }
  }, [data])
  const [tab, setTab] = useTab(configTabs)
  const saved = (result: Saved) => {setEditing(null); setIntake(null); showToast(`已保存为修订 ${result.revision.id}，各服务约 1 分钟内加载。`); reload()}
  const edit = (title: string, items: Item[]) => {if (data?.revision) setEditing({title, items, revision: data.revision.id})}
  const stale = data?.may_change_until ? new Date(data.may_change_until).getTime() < Date.now() : true
  const revision = data?.revision
  const live = data?.instances.filter(row => row.reporting) || [], late = data?.instances.filter(row => !row.reporting) || []
  const loaded = live.filter(row => row.revision === revision?.id && !row.failure).length
  const showServices = (event: MouseEvent) => {if (plainClick(event)) {event.preventDefault(); setTab('deploy')}}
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
        <span>已受理还没处理完的审核和文件检查 <span className="font-medium tabular-nums">{data.intake.unfinished}</span> 项{data.intake.unfinished > 0 && <> · <a href="/ops/running" className="text-primary hover:underline" onClick={goTo('/ops/running')}>查看进行中</a></>}</span>
        <span>{live.length ? <>各服务 <span className="font-medium tabular-nums">{loaded} / {live.length}</span> 已加载当前修订</> : '还没有服务上报'} · <a href="?tab=deploy" className="text-primary hover:underline" onClick={showServices}>查看各服务</a></span>
        {revision && <Button size="sm" variant="outline" className="ml-auto" onClick={() => setIntake({paused: data.intake.paused, revision: revision.id})}>{data.intake.paused ? '恢复受理' : '暂停受理'}</Button>}
        <p className="basis-full text-xs text-muted-foreground">改平台模型的端点、模型或推理强度前先暂停受理，等没处理完的变成 0；改完、各服务加载后再恢复。企业自带模型不用暂停受理。</p>
      </section>
      <Tabs value={tab} onValueChange={setTab}>
        <div className="pb-1"><TabsList variant="line" aria-label="配置分类" className="flex-wrap justify-start group-data-horizontal/tabs:h-auto [&>[role=tab]]:flex-none">
          <TabsTrigger value="models">模型</TabsTrigger><TabsTrigger value="billing">计费</TabsTrigger><TabsTrigger value="feishu">飞书</TabsTrigger><TabsTrigger value="deploy">部署</TabsTrigger>
        </TabsList></div>
        <TabsContent value="models" className="mt-1"><div className="space-y-6">
          <section aria-label="平台模型" className="space-y-2.5">
            <Models groups={parts.models} revision={revision} onEdit={edit}/>
            <p className="text-xs text-muted-foreground">深度模式模型的端点、模型和密钥都未设置时用文本模型；要单独设置时，端点和模型须一起设置。改一个用途时，它的端点、模型、密钥和推理强度一起保存，保存前会试调。</p>
          </section>
          {parts.whitelist && <Whitelist item={parts.whitelist} models={models.data} revision={revision} onEdit={edit}/>}
          <TenantModelsOverview key={round} data={models.data} loading={models.loading} error={models.error} onReload={models.reload}/>
        </div></TabsContent>
        <TabsContent value="billing" className="mt-1"><div className="space-y-6">
          <Items label="计费" items={parts.billing} revision={revision} onEdit={edit}/>
          <OwnQuotas value={data.items.find(item => item.name === OVERRIDES)?.value} usage={usage.data}/>
        </div></TabsContent>
        <TabsContent value="feishu" className="mt-1"><div className="space-y-6">
          <Items label="飞书" items={parts.feishu} revision={revision} onEdit={edit}/>
          <SpacesOverview key={round} onDenied={onDenied}/>
        </div></TabsContent>
        <TabsContent value="deploy" className="mt-1"><div className="space-y-6">
          <p className="text-xs text-muted-foreground">平台和飞书之间的接线，以及部署本身；只有这里列出配置名。</p>
          <section aria-labelledby="ops-wiring" className="space-y-2.5"><h2 id="ops-wiring" className="text-base font-medium">接线</h2><Items label="接线" items={parts.wiring} revision={revision} names onEdit={edit}/></section>
          <section aria-labelledby="ops-plugins" className="space-y-2.5">
            <h2 id="ops-plugins" className="text-base font-medium">飞书项目插件</h2>
            <p className="text-xs text-muted-foreground">PPAP 只服务下表列出的插件。飞书项目的请求没带插件 ID 时按默认插件处理；没设默认插件时，这样的请求不会被受理。默认插件不能移除；要换默认，在另一个插件那一行点「设为默认」。</p>
            {revision && <Plugins plugins={data.plugins} revision={revision.id} onSaved={saved}/>}
          </section>
          <section aria-labelledby="ops-services" className="space-y-2.5">
            <h2 id="ops-services" className="text-base font-medium">各服务加载的修订</h2>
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
          </section>
          <Disclosure summary={`部署里的引导项（${data.bootstrap.length}）`}>
            <p className="text-xs text-muted-foreground">后台不能查看或修改。登录后台本身和别的服务要用到它们，所以留在部署清单或部署 Secret 里，后台只列名称和位置。</p>
            <ul className="grid gap-1 text-sm sm:grid-cols-2">{data.bootstrap.map(row => <li key={row.name} className="flex flex-wrap items-baseline gap-2"><span className="font-mono text-xs">{row.name}</span><span className="text-xs text-muted-foreground">{row.location}</span></li>)}</ul>
          </Disclosure>
        </div></TabsContent>
      </Tabs>
    </>}
    {editing && <EditDialog key={editing.title} title={editing.title} items={editing.items} revision={editing.revision} names={editing.items.some(item => parts.wiring.includes(item))} onClose={() => setEditing(null)} onSaved={saved}/>}
    {intake && <IntakeDialog paused={intake.paused} revision={intake.revision} onClose={() => setIntake(null)} onSaved={saved}/>}
  </section>
}
