// 企业自带模型 (#421): which enterprises run on their own model, setting, changing and removing one, and the record of
// each change. The key is written, never read back: only its fingerprint shows. A change is the person's own act, as
// for the configuration, and is refused while the enterprise still has accepted work that froze its current model.
import {useState, type ReactNode} from 'react'
import {apiUrl} from '../api'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Checkbox} from '../components/ui/checkbox'
import {Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '../components/ui/dialog'
import {Input} from '../components/ui/input'
import {Label} from '../components/ui/label'
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '../components/ui/select'
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '../components/ui/table'
import {ReadSkeleton} from '../components/read-skeleton'
import {showToast} from '../components/toast'
import {usageTime} from '../audit/usage-contract'
import {TenantName, go, plainClick, tenantAddress, useOpsRead} from './usage'

type Overview = components['schemas']['OpsTenantModels']
type Model = components['schemas']['OpsTenantModel']
type Setting = components['schemas']['OpsTenantModelSetting']
type Change = components['schemas']['OpsTenantModelChange']
type Tenant = components['schemas']['OpsTenant']
type Use = 'text' | 'vision' | 'coding'
type Failure = {code?: string; status?: number; fields?: string[]; models?: string[]; unfinished?: number}

const ZONE = 'Asia/Shanghai'
const time = (value: string) => usageTime(value, ZONE)
const signInAgain = () => `${apiUrl}/login/feishu?return_to=${encodeURIComponent(location.href)}`
const uses: [Use, string][] = [['text', '文本'], ['vision', '识图'], ['coding', '深度模式']]
const directEfforts = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']
const deepEfforts = ['low', 'medium', 'high', 'xhigh']
const effortText = (use: Use, effort: string) => effort || (use === 'coding' ? '未设置（按 medium）' : '未设置')
const unsetChoice = (use: Use) => use === 'coding' ? '未设置（按 medium）' : '未设置（由模型决定）'
const tenantLabel = (tenant: Pick<Tenant, 'name' | 'tenant_key'>) => tenant.name || `未取得名称（${tenant.tenant_key}）`
const actions = {created: '新设', changed: '修改', deleted: '删除'} as const
const fieldNames: Record<string, string> = {base_url: '端点', text_model: '文本模型', vision_model: '识图模型', coding_model: '深度模式模型', api_key: '密钥', text_effort: '文本推理强度', vision_effort: '识图推理强度', coding_effort: '深度模式推理强度'}

/** A write to the back office; its refusal keeps the server's detail so the dialog can say what to do. */
async function send(path: string, method: 'PUT' | 'DELETE', body: unknown) {
  const response = await fetch(apiUrl + path, {method, credentials: 'include', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})
  const result = await response.json().catch(() => ({}))
  if (!response.ok) throw Object.assign(new Error(result.error || 'tenant_model_write_failed'), {...result, code: result.error, status: response.status})
  return result as components['schemas']['OpsTenantModelSaved']
}

const Running = () => <a href="/ops/running" className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); go('/ops/running')}}}>查看进行中</a>

function failureText(failure: Failure): ReactNode {
  const fields = (failure.fields || []).map(name => fieldNames[name] || name).join('、')
  switch (failure.code) {
    case 'reauthentication_required': return '修改企业模型要在 30 分钟内登录过。请重新登录后再保存，重新登录后需要重新填写。'
    case 'tenant_work_unfinished': return <>这家企业还有已受理还没处理完的审核和文件检查 {failure.unfinished ?? 0} 项，现在改会让它们失败，这次没有保存。等它们处理完再改（<Running/>）。</>
    case 'tenant_model_unchanged': return '和当前设置相同，没有需要保存的改动。'
    case 'tenant_model_key_required': return '请填写密钥：新设或换端点时都要重新填写。'
    case 'model_endpoint_not_allowed': return '这个端点不在模型端点白名单里。'
    case 'invalid_model_endpoint': return '端点地址不能用。'
    case 'invalid_model_model': return `这些模型名不能用：${fields}。`
    case 'invalid_reasoning_effort': return `这些推理强度不能用：${fields}。`
    case 'invalid_model_credential': return '密钥不能用：不能含空格或中文等字符。'
    case 'model_check_failed': return `用这套配置调用${(failure.models || []).map(model => ({text: '文本模型', vision: '识图模型'} as Record<string, string>)[model] || model).join('、')}没有成功，没有保存。请核对端点、模型、推理强度和密钥。`
    case 'tenant_not_found': return '没有这家企业：企业要先有人用飞书登录过 PPAP。'
    case 'model_credential_encryption_unavailable': return '服务缺少加密主密钥，不能保存密钥。'
    case 'web_session_required': case 'platform_operator_required': return '只有平台运营人员在网页登录后可以修改。'
    default: return failure.status && failure.status >= 500 ? '服务暂时不可用，没有保存。请稍后重试。' : '没有保存，请刷新后重试。'
  }
}

function Refusal({failure}: {failure: Failure}) {
  return <Alert variant="destructive"><AlertDescription><p>{failureText(failure)}</p>{failure.code === 'reauthentication_required' && <Button asChild size="sm" variant="outline"><a href={signInAgain()}>重新登录</a></Button>}</AlertDescription></Alert>
}

/** Each use's model and reasoning effort, one line per use. */
function Uses({setting}: {setting: Setting}) {
  return <span className="grid gap-0.5">{uses.map(([use, label]) => <span key={use} className="text-xs"><span className="text-muted-foreground">{label}</span> <span className="font-mono">{setting.models[use]}</span><span className="text-muted-foreground"> · {effortText(use, setting.efforts[use])}</span></span>)}</span>
}

const Fingerprint = ({value}: {value: string}) => value ? <span className="font-mono text-xs">指纹 {value}</span> : <span className="text-xs text-muted-foreground">指纹未记录</span>

/** The enterprises on their own model, on the configuration page beside the platform's models. */
export function TenantModels({endpoints, onWhitelist, onDenied}: {endpoints: string[]; onWhitelist: () => void; onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Overview>('/ops/tenant-models', onDenied, '企业自带模型读取未完成。')
  const [editing, setEditing] = useState<{model?: Model} | null>(null), [removing, setRemoving] = useState<Model | null>(null)
  const own = new Set((data?.models || []).map(row => row.tenant_key))
  const free = (data?.tenants || []).filter(tenant => !own.has(tenant.tenant_key))
  const done = (message: string) => {setEditing(null); setRemoving(null); showToast(message); reload()}
  const stale = () => done('这家企业的自带模型刚被别人改过，这次没有保存。已载入最新的设置，请重新操作。')
  return <section aria-label="企业自带模型" className="min-w-0 space-y-2.5">
    {/* The tab names this section; its own heading would repeat it. */}
    <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2"><p className="max-w-3xl flex-1 basis-80 text-xs text-muted-foreground">设置后，这家企业的审核、文件检查和识别都用它自己的端点、密钥和模型，不再用平台模型，照常扣点；删除后回到平台模型。这家企业还有没处理完的工作时不能修改或删除。端点从<a href="/ops/config" className="text-primary hover:underline" onClick={event => {if (plainClick(event)) {event.preventDefault(); onWhitelist()}}}>「模型」</a>里的模型端点白名单选。</p>{data && <Button size="sm" variant="outline" disabled={!free.length} onClick={() => setEditing({})}>为企业设置自带模型</Button>}</div>
    {error && <Alert variant="destructive"><AlertTitle>企业自带模型读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取企业自带模型…" kind="table"/>}
    {data && (data.models.length ? <div className="-mx-5 border-t max-xl:-mx-4 max-md:mx-0 max-md:border-t-0"><Table stack="phone" bleed aria-label="企业自带模型">
      <TableHeader variant="muted"><TableRow interactive={false}><TableHead>企业</TableHead><TableHead>端点</TableHead><TableHead>模型 · 推理强度</TableHead><TableHead>密钥</TableHead><TableHead>最近修改</TableHead><TableHead className="w-32 text-right">操作</TableHead></TableRow></TableHeader>
      <TableBody>{data.models.map(model => <TableRow key={model.tenant_key}>
        <TableCell lead className="align-top"><TenantName tenant={model} href={tenantAddress(model.tenant_key)}/></TableCell>
        <TableCell label="端点" className="align-top whitespace-normal"><span className="font-mono text-xs break-all">{model.base_url}</span></TableCell>
        <TableCell label="模型 · 推理强度" className="align-top whitespace-normal"><Uses setting={model}/></TableCell>
        <TableCell label="密钥" className="align-top"><Fingerprint value={model.fingerprint}/></TableCell>
        <TableCell label="最近修改" className="align-top"><span className="block text-xs">{model.updated_by}</span><time dateTime={model.updated_at} className="text-xs text-muted-foreground">{time(model.updated_at)}</time></TableCell>
        <TableCell className="align-top text-right"><Button size="sm" variant="ghost" onClick={() => setEditing({model})}>修改</Button><Button size="sm" variant="ghost" onClick={() => setRemoving(model)}>删除</Button></TableCell>
      </TableRow>)}</TableBody>
    </Table></div> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">还没有企业设置自带模型，各企业都用平台模型。</p>)}
    {editing && data && <ModelDialog model={editing.model} tenants={free} endpoints={endpoints} onClose={() => setEditing(null)} onStale={stale} onSaved={saved => done(`已保存${tenantLabel(saved)}的自带模型，它之后受理的工作用这套模型。`)}/>}
    {removing && <RemoveDialog model={removing} onClose={() => setRemoving(null)} onStale={stale} onRemoved={() => done(`已删除${tenantLabel(removing)}的自带模型，它之后受理的工作用平台模型。`)}/>}
  </section>
}

function EffortField({use, label, value, onValue}: {use: Use; label: string; value: string; onValue: (value: string) => void}) {
  const id = `tenant-model-${use}-effort`
  return <div className="grid gap-1.5"><Label htmlFor={id}>{label}推理强度</Label>
    <Select value={value || 'default'} onValueChange={next => onValue(next === 'default' ? '' : next)}>
      <SelectTrigger id={id} className="w-full"><SelectValue/></SelectTrigger>
      <SelectContent><SelectItem value="default">{unsetChoice(use)}</SelectItem>{(use === 'coding' ? deepEfforts : directEfforts).map(effort => <SelectItem key={effort} value={effort}>{effort}</SelectItem>)}</SelectContent>
    </Select>
  </div>
}

/** Set an enterprise's own model, or change it: a new key is confirmed once more; without one the current key stays. */
function ModelDialog({model, tenants, endpoints, onClose, onStale, onSaved}: {model?: Model; tenants: Tenant[]; endpoints: string[]; onClose: () => void; onStale: () => void; onSaved: (saved: Model) => void}) {
  const [tenant, setTenant] = useState(model?.tenant_key || '')
  const [endpoint, setEndpoint] = useState(model?.base_url || (endpoints.length === 1 ? endpoints[0] : ''))
  const [names, setNames] = useState({text: model?.models.text || '', vision: model && model.models.vision !== model.models.text ? model.models.vision : '', coding: model && model.models.coding !== model.models.text ? model.models.coding : ''})
  const [efforts, setEfforts] = useState({text: model?.efforts.text || '', vision: model?.efforts.vision || '', coding: model?.efforts.coding || ''})
  const [key, setKey] = useState(''), [confirm, setConfirm] = useState(false), [checked, setChecked] = useState(false)
  const [busy, setBusy] = useState(false), [failure, setFailure] = useState<Failure | null>(null)
  const choices = model && !endpoints.includes(model.base_url) ? [model.base_url, ...endpoints] : endpoints
  const changed = () => {setFailure(null); setConfirm(false); setChecked(false)}
  async function submit() {
    setBusy(true); setFailure(null)
    try {
      const saved = await send(`/ops/tenant-models/${encodeURIComponent(tenant)}`, 'PUT', {
        base_revision: model?.revision ?? null, base_url: endpoint, text_model: names.text.trim(),
        vision_model: names.vision.trim() || null, coding_model: names.coding.trim() || null,
        efforts, api_key: key || null, confirm_key: confirm && checked,
      })
      if (saved.model) onSaved(saved.model)
    } catch (cause) {
      const refusal = cause as Failure
      if (refusal.code === 'secret_confirmation_required') setConfirm(true)
      else if (refusal.code === 'tenant_model_conflict') onStale()
      else setFailure(refusal)
    } finally {setBusy(false)}
  }
  const ready = tenant && endpoint && names.text.trim() && (model || key)
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent className="sm:max-w-xl">
      <DialogHeader><DialogTitle>{model ? `修改${tenantLabel(model)}的自带模型` : '为企业设置自带模型'}</DialogTitle><DialogDescription>保存前会用这套配置各调用一次文本和识图模型，调用失败就不保存。这家企业还有没处理完的审核或文件检查时不能保存。</DialogDescription></DialogHeader>
      {!choices.length && <Alert><AlertDescription>模型端点白名单是空的。先在「模型」里的模型端点白名单加入这家企业模型的地址。</AlertDescription></Alert>}
      <form id="tenant-model" className="grid gap-4" onSubmit={event => {event.preventDefault(); if (ready) void submit()}}>
        {!model && <div className="grid gap-1.5"><Label htmlFor="tenant-model-tenant">企业</Label>
          <Select value={tenant} onValueChange={value => {setTenant(value); changed()}}>
            <SelectTrigger id="tenant-model-tenant" className="w-full"><SelectValue placeholder="选择用飞书登录过 PPAP 的企业"/></SelectTrigger>
            <SelectContent>{tenants.map(row => <SelectItem key={row.tenant_key} value={row.tenant_key}>{tenantLabel(row)}</SelectItem>)}</SelectContent>
          </Select>
        </div>}
        <div className="grid gap-1.5"><Label htmlFor="tenant-model-endpoint">端点</Label>
          <Select value={endpoint} onValueChange={value => {setEndpoint(value); changed()}}>
            <SelectTrigger id="tenant-model-endpoint" className="w-full"><SelectValue placeholder="模型端点白名单里的地址"/></SelectTrigger>
            <SelectContent>{choices.map(url => <SelectItem key={url} value={url}>{url}</SelectItem>)}</SelectContent>
          </Select>
        </div>
        <div className="grid gap-3 sm:grid-cols-3">{uses.map(([use, label]) => <div key={use} className="grid gap-1.5">
          <Label htmlFor={`tenant-model-${use}`}>{label}模型</Label>
          <Input id={`tenant-model-${use}`} spellCheck={false} required={use === 'text'} placeholder={use === 'text' ? '' : '不填用文本模型'} value={names[use]} onChange={event => {setNames(current => ({...current, [use]: event.target.value})); changed()}}/>
        </div>)}</div>
        <div className="grid gap-3 sm:grid-cols-3">{uses.map(([use, label]) => <EffortField key={use} use={use} label={label} value={efforts[use]} onValue={value => {setEfforts(current => ({...current, [use]: value})); changed()}}/>)}</div>
        <div className="grid gap-1.5"><Label htmlFor="tenant-model-key">密钥</Label>
          <Input id="tenant-model-key" type="password" autoComplete="new-password" spellCheck={false} placeholder={model ? `已设置（${model.fingerprint ? `指纹 ${model.fingerprint}` : '指纹未记录'}），留空沿用；换端点必须重新填写` : '这家企业的模型密钥'} value={key} onChange={event => {setKey(event.target.value); changed()}}/>
        </div>
      </form>
      {confirm && <Alert><AlertTitle>确认设置密钥</AlertTitle><AlertDescription>
        <p>这家企业之后的模型调用都用这把密钥。保存后页面只显示它的指纹，看不到原文。</p>
        <Label><Checkbox checked={checked} onCheckedChange={value => setChecked(value === true)}/>我确认为这家企业设置这把密钥</Label>
      </AlertDescription></Alert>}
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button type="submit" form="tenant-model" disabled={busy || !ready || (confirm && !checked)}>{busy ? '正在检查模型并保存…' : confirm ? '确认并保存' : '保存'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

function RemoveDialog({model, onClose, onStale, onRemoved}: {model: Model; onClose: () => void; onStale: () => void; onRemoved: () => void}) {
  const [busy, setBusy] = useState(false), [failure, setFailure] = useState<Failure | null>(null)
  async function remove() {
    setBusy(true); setFailure(null)
    try {await send(`/ops/tenant-models/${encodeURIComponent(model.tenant_key)}`, 'DELETE', {base_revision: model.revision}); onRemoved()}
    catch (cause) {if ((cause as Failure).code === 'tenant_model_conflict') onStale(); else setFailure(cause as Failure)}
    finally {setBusy(false)}
  }
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>删除{tenantLabel(model)}的自带模型</DialogTitle><DialogDescription>删除后这家企业的审核、文件检查和识别改用平台模型；密钥一并删除，之后要用需重新填写。这家企业还有没处理完的工作时不能删除。</DialogDescription></DialogHeader>
      {failure && <Refusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button variant="destructive" disabled={busy} onClick={() => void remove()}>{busy ? '正在删除…' : '删除'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

/** What one change set: every value of a new or removed setting, the values that differ for a changed one. */
function ChangeLines({change}: {change: Change}) {
  const rows: [string, (setting: Setting) => string, (value: string) => ReactNode][] = [
    ['端点', setting => setting.base_url, value => <span className="font-mono text-xs break-all">{value}</span>],
    ...uses.map(([use, label]): [string, (setting: Setting) => string, (value: string) => ReactNode] => [`${label}模型`, setting => setting.models[use], value => <span className="font-mono text-xs">{value}</span>]),
    ...uses.map(([use, label]): [string, (setting: Setting) => string, (value: string) => ReactNode] => [`${label}推理强度`, setting => effortText(use, setting.efforts[use]), value => <span className="text-xs">{value}</span>]),
    ['密钥', setting => setting.fingerprint, value => <Fingerprint value={value}/>],
  ]
  const {before, after} = change
  const shown = rows.filter(([, read]) => !before || !after || read(before) !== read(after))
  return <ul className="grid gap-2">{shown.map(([label, read, show]) => <li key={label} className="grid gap-x-4 gap-y-0.5 text-sm sm:grid-cols-[14rem_1fr]">
    <span>{label}</span>
    <span className="grid gap-0.5">{before && after
      ? <><span>{show(read(before))}</span><span className="text-muted-foreground">改为 {show(read(after))}</span></>
      : after ? <span>{show(read(after))}</span> : before && <span className="text-muted-foreground">删除前 {show(read(before))}</span>}</span>
  </li>)}</ul>
}

/** The record of enterprises' own models on the change log; nothing here is reverted. */
export function TenantModelChanges({onDenied}: {onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Overview>('/ops/tenant-models', onDenied, '企业自带模型的修改记录读取未完成。')
  return <section aria-labelledby="ops-tenant-model-changes" className="space-y-3">
    <h2 id="ops-tenant-model-changes" className="sr-only">企业自带模型</h2><p className="text-xs text-muted-foreground">企业模型的修改不能撤回；要回到旧的设置就重新填写一次。</p>
    {error && <Alert variant="destructive"><AlertDescription><p>{error}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取企业自带模型的修改记录…" kind="table"/>}
    {data && !data.changes.length && <p className="text-sm text-muted-foreground">还没有修改过企业自带模型。</p>}
    {data && data.changes.length > 0 && <ol className="divide-y border-y">{data.changes.map(change => <li key={change.id} className="space-y-2 py-3.5">
      <p className="flex flex-wrap items-center gap-x-1.5 text-sm"><TenantName tenant={change} href={tenantAddress(change.tenant_key)}/><Badge variant={change.action === 'deleted' ? 'outline' : 'secondary'}>{actions[change.action]}</Badge><span className="text-muted-foreground">· {change.author} · <time dateTime={change.created_at}>{time(change.created_at)}</time></span></p>
      <ChangeLines change={change}/>
    </li>)}</ol>}
  </section>
}
