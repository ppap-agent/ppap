// 企业页「入口」(#430): the two ways an enterprise uses PPAP. The Feishu app: who signed in and through which channels
// (web, Docs add-on, MCP). Feishu Project: the spaces this enterprise pays for, who used them, and registering or
// disabling a space. Registering asks for nothing PPAP can find itself: the administrator who confirms the space is one
// who opened the plugin there, and the paying enterprise is this one.
import {useState, type ReactNode} from 'react'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Checkbox} from '../components/ui/checkbox'
import {Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '../components/ui/dialog'
import {RadioGroup, RadioGroupItem} from '../components/ui/radio-group'
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '../components/ui/table'
import {ReadSkeleton} from '../components/read-skeleton'
import {showToast} from '../components/toast'
import {Bleed, Identifiers, go, plainClick, signInAgain, time, useOpsRead, write} from './usage'

type Entries = components['schemas']['OpsTenantEntries']
type Space = components['schemas']['OpsSpace']
type Candidates = components['schemas']['OpsSpaceCandidates']
type Candidate = components['schemas']['OpsSpaceCandidate']
type Failure = {code?: string; status?: number; submissions?: number; writebacks?: number; approvals?: number}

const channelNames = {web: '网页', docs: '云文档插件', mcp: 'MCP'} as const
const stateNames = {active: '生效', disabled: '已停用', uninstalled: '插件已卸载'} as const

export function SpaceState({space}: {space: Pick<Space, 'state'>}) {
  return <Badge variant={space.state === 'active' ? 'success' : space.state === 'uninstalled' ? 'warning' : 'outline'}>{stateNames[space.state]}</Badge>
}

/** The work item types a space is registered for, by the names Feishu Project gave; none means any type. */
export function SpaceTypes({keys, names}: {keys: string[] | null | undefined; names: Record<string, string> | null | undefined}) {
  if (!keys?.length) return <span>不限<span className="block text-xs text-muted-foreground">由空间管理员在插件里选</span></span>
  return <span className="flex flex-wrap gap-1">{keys.map(key => <Badge key={key} variant="secondary">{names?.[key] || '类型名称未记录'}</Badge>)}</span>
}

/** A space by its names, with the identifiers to check it against with a customer behind a button. */
export function SpaceName({space}: {space: Pick<Space, 'project_name' | 'project_key' | 'meego_tenant_name' | 'meego_tenant_key'>}) {
  return <span className="inline-flex min-w-0 items-start gap-0.5">
    <span className="min-w-0"><Named name={space.project_name}/><span className="block text-xs text-muted-foreground">{space.meego_tenant_name || '飞书项目企业未取得名称'}</span></span>
    <Identifiers label={`${space.project_name || '这个空间'}的标识`} rows={[{name: '空间标识', value: space.project_key}, {name: '飞书项目企业标识', value: space.meego_tenant_key}]}/>
  </span>
}

const Named = ({name, fallback = '未取得名称'}: {name: string | null | undefined; fallback?: string}) => <span className={name ? '' : 'text-muted-foreground'}>{name || fallback}</span>
const When = ({value}: {value: string | null | undefined}) => value ? <time dateTime={value} className="tabular-nums">{time(value)}</time> : <span className="text-muted-foreground">—</span>

function spaceFailure(failure: Failure): ReactNode {
  switch (failure.code) {
    case 'reauthentication_required': return '登记和停用空间要在 30 分钟内登录过。请重新登录后再操作。'
    case 'space_work_unfinished': return `这个空间还有没处理完的提交 ${failure.submissions ?? 0} 项、写回 ${failure.writebacks ?? 0} 项，生效的批准 ${failure.approvals ?? 0} 项，现在不能停用。`
    case 'space_not_registered': return '这个空间现在没有生效的登记，可能刚被停用。已刷新，请再看一下。'
    case 'space_already_registered': return '这个空间已经登记过了。'
    case 'installation_conflict': return '这个空间或它所在的飞书项目企业已经登记在别的企业下，没有登记。'
    case 'prior_approvals_present': return '这个空间留有以前登记时生效的批准，现在不能重新登记。'
    case 'enterprise_not_allowed': return '这家企业还没开通准入。先在「设置」里开通，再登记空间。'
    case 'space_not_found': return '飞书项目里找不到这个空间，或插件已不在这个空间里。'
    case 'space_admin_not_found': return '还没找到在职的空间管理员：请这个空间的管理员在空间里打开一次 PPAP 插件，再来登记。'
    case 'invalid_work_item_type': return '所选的工作项类型这个空间里没有。'
    case 'unknown_plugin': return 'PPAP 还没设置这个插件的密钥，不服务它。先在「配置 › 部署 › 飞书项目插件」里添加这个插件，再来登记。'
    case 'installation_mismatch': return '飞书项目返回的安装信息和这次登记对不上，没有登记。'
    case 'meego_unavailable': return '飞书项目暂时连不上，没有登记。请稍后重试。'
    case 'web_session_required': case 'platform_operator_required': return '只有平台运营人员在网页登录后可以操作。'
    default: return failure.status && failure.status >= 500 ? '服务暂时不可用，没有保存。请稍后重试。' : '没有保存，请刷新后重试。'
  }
}

function SpaceRefusal({failure}: {failure: Failure}) {
  return <Alert variant="destructive"><AlertDescription><p>{spaceFailure(failure)}</p>
    {failure.code === 'reauthentication_required' && <Button asChild size="sm" variant="outline"><a href={signInAgain()}>重新登录</a></Button>}
    {failure.code === 'unknown_plugin' && <Button asChild size="sm" variant="outline"><a href="/ops/config?tab=deploy" onClick={event => {if (plainClick(event)) {event.preventDefault(); go('/ops/config?tab=deploy')}}}>打开飞书项目插件配置</a></Button>}
  </AlertDescription></Alert>
}

export function TenantEntries({tenantKey, admitted, onDenied}: {tenantKey: string; admitted: boolean; onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Entries>(`/ops/tenants/${encodeURIComponent(tenantKey)}/entries`, onDenied, '入口读取未完成。')
  const [disabling, setDisabling] = useState<Space | null>(null), [registering, setRegistering] = useState(false)
  const done = (message: string) => {setDisabling(null); setRegistering(false); showToast(message); reload()}
  return <div className="space-y-6">
    {error && <Alert variant="destructive"><AlertTitle>入口读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取入口…" kind="table"/>}
    {data && <>
      <section aria-labelledby="ops-entry-feishu" className="space-y-2.5">
        <h2 id="ops-entry-feishu" className="text-base font-medium">飞书应用 <span className="text-sm font-normal text-muted-foreground">{data.feishu.length} 人</span></h2>
        <p className="text-xs text-muted-foreground">用 PPAP 飞书应用登录过的人：网页、云文档插件和 MCP。网页和云文档插件按每次登录计，MCP 按授权和最近一次续期计。北京时间。</p>
        {data.feishu.length ? <Bleed><Table stack="phone" bleed aria-label="飞书应用登录过的人">
          <TableHeader variant="muted"><TableRow interactive={false}><TableHead>姓名</TableHead><TableHead>用过的渠道</TableHead><TableHead>首次登录</TableHead><TableHead>最近登录</TableHead></TableRow></TableHeader>
          <TableBody>{data.feishu.map((person, index) => <TableRow key={`${person.name}-${index}`}>
            <TableCell lead><Named name={person.name} fallback="姓名未记录"/></TableCell>
            <TableCell label="用过的渠道">{person.channels.length ? person.channels.map(channel => channelNames[channel]).join('、') : <span className="text-muted-foreground">—</span>}</TableCell>
            <TableCell label="首次登录"><When value={person.first_at}/></TableCell>
            <TableCell label="最近登录"><When value={person.last_at}/></TableCell>
          </TableRow>)}</TableBody>
        </Table></Bleed> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">还没有人用 PPAP 飞书应用登录过。</p>}
      </section>
      <section aria-labelledby="ops-entry-meego" className="space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="ops-entry-meego" className="text-base font-medium">飞书项目空间 <span className="text-sm font-normal text-muted-foreground">{data.spaces.filter(space => space.state === 'active').length} 个生效</span></h2>
          <Button size="sm" variant="outline" disabled={!admitted} onClick={() => setRegistering(true)}>登记空间</Button>
        </div>
        <p className="text-xs text-muted-foreground">{admitted ? '这家企业付费的空间。插件只服务生效的空间；空间里有没处理完的提交或生效的批准时不能停用。' : '这家企业还没开通准入，开通后才能登记空间。'}</p>
        {data.spaces.length ? <Bleed><Table stack="phone" bleed aria-label="飞书项目空间">
          <TableHeader variant="muted"><TableRow interactive={false}><TableHead>空间</TableHead><TableHead>插件 ID</TableHead><TableHead>工作项类型</TableHead><TableHead>状态</TableHead><TableHead>启用时间</TableHead><TableHead className="w-20 text-right">操作</TableHead></TableRow></TableHeader>
          <TableBody>{data.spaces.map(space => <TableRow key={`${space.plugin_id}/${space.project_key}`}>
            <TableCell lead className="align-top whitespace-normal"><SpaceName space={space}/></TableCell>
            <TableCell label="插件 ID" className="align-top"><span className="font-mono text-xs break-all">{space.plugin_id}</span></TableCell>
            <TableCell label="工作项类型" className="align-top whitespace-normal"><SpaceTypes keys={space.work_item_type_keys} names={space.work_item_type_names}/></TableCell>
            <TableCell label="状态" className="align-top"><SpaceState space={space}/>{space.disabled_at && <span className="mt-1 block text-xs text-muted-foreground"><When value={space.disabled_at}/></span>}</TableCell>
            <TableCell label="启用时间" className="align-top">{space.enabled_at ? <When value={space.enabled_at}/> : <span className="text-xs text-muted-foreground">上线前已登记</span>}</TableCell>
            <TableCell className="align-top text-right">{space.state === 'active' && <Button size="sm" variant="ghost" aria-label={`停用${space.project_name || '这个空间'}`} onClick={() => setDisabling(space)}>停用</Button>}</TableCell>
          </TableRow>)}</TableBody>
        </Table></Bleed> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">还没有登记飞书项目空间。</p>}
      </section>
      <section aria-labelledby="ops-entry-members" className="space-y-2.5">
        <h2 id="ops-entry-members" className="text-base font-medium">飞书项目里用过的人 <span className="text-sm font-normal text-muted-foreground">{data.members.length} 人</span></h2>
        <p className="text-xs text-muted-foreground">在这家企业的空间里打开过 PPAP 插件的人，按飞书项目身份计。</p>
        {data.members.length ? <Bleed><Table stack="phone" bleed aria-label="飞书项目里用过的人">
          <TableHeader variant="muted"><TableRow interactive={false}><TableHead>姓名</TableHead><TableHead>飞书项目企业</TableHead><TableHead>首次使用</TableHead><TableHead>最近使用</TableHead></TableRow></TableHeader>
          <TableBody>{data.members.map((member, index) => <TableRow key={`${member.name}-${index}`}>
            <TableCell lead><Named name={member.name} fallback="姓名未记录"/></TableCell>
            <TableCell label="飞书项目企业"><Named name={member.meego_tenant_name}/></TableCell>
            <TableCell label="首次使用"><When value={member.first_at}/></TableCell>
            <TableCell label="最近使用"><When value={member.last_at}/></TableCell>
          </TableRow>)}</TableBody>
        </Table></Bleed> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">还没有人在飞书项目里用过 PPAP。</p>}
      </section>
    </>}
    {disabling && <DisableDialog space={disabling} onClose={() => setDisabling(null)} onDone={() => done(`已停用${disabling.project_name || '这个空间'}。`)} onGone={() => {setDisabling(null); reload()}}/>}
    {registering && <RegisterDialog tenantKey={tenantKey} onDenied={onDenied} onClose={() => setRegistering(false)} onDone={name => done(`已登记${name}，插件马上可以在这个空间里用。`)}/>}
  </div>
}

function DisableDialog({space, onClose, onDone, onGone}: {space: Space; onClose: () => void; onDone: () => void; onGone: () => void}) {
  const [busy, setBusy] = useState(false), [failure, setFailure] = useState<Failure | null>(null)
  async function disable() {
    setBusy(true); setFailure(null)
    try {await write('/ops/meego-spaces/disable', 'POST', {plugin_id: space.plugin_id, project_key: space.project_key}); onDone()}
    catch (cause) {if ((cause as Failure).code === 'space_not_registered') onGone(); else setFailure(cause as Failure)}
    finally {setBusy(false)}
  }
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent>
      <DialogHeader><DialogTitle>停用{space.project_name || '这个空间'}</DialogTitle><DialogDescription>停用后，这个空间里打开 PPAP 插件会显示还没开通，不能再提交；已有的审核记录保留。要再用就重新登记。</DialogDescription></DialogHeader>
      {failure && <SpaceRefusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button variant="destructive" disabled={busy} onClick={() => void disable()}>{busy ? '正在停用…' : '停用'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

/** The spaces this enterprise's Feishu Project has the plugin installed in and PPAP does not serve, one to register. */
function RegisterDialog({tenantKey, onDenied, onClose, onDone}: {tenantKey: string; onDenied: () => void; onClose: () => void; onDone: (name: string) => void}) {
  const {data, loading, error, reload} = useOpsRead<Candidates>(`/ops/tenants/${encodeURIComponent(tenantKey)}/meego-candidates`, onDenied, '可登记的空间读取未完成。')
  const [chosen, setChosen] = useState(''), [limited, setLimited] = useState(false), [types, setTypes] = useState<string[]>([])
  const [busy, setBusy] = useState(false), [failure, setFailure] = useState<Failure | null>(null)
  const id = (space: Candidate) => `${space.plugin_id}/${space.project_key}`
  const space = data?.spaces.find(candidate => id(candidate) === chosen)
  const blocked = (candidate: Candidate) => !candidate.admin_found || candidate.prior_approvals
  async function register() {
    if (!space) return
    setBusy(true); setFailure(null)
    try {
      await write('/ops/meego-spaces', 'POST', {tenant_key: tenantKey, plugin_id: space.plugin_id, project_key: space.project_key, work_item_type_keys: limited ? types : []})
      onDone(space.project_name || '这个空间')
    } catch (cause) {setFailure(cause as Failure)}
    finally {setBusy(false)}
  }
  return <Dialog open onOpenChange={open => {if (!open && !busy) onClose()}}>
    <DialogContent className="sm:max-w-2xl">
      <DialogHeader><DialogTitle>登记飞书项目空间</DialogTitle><DialogDescription>列出这家企业的飞书项目里装了 PPAP 插件、还没生效登记的空间。登记后插件马上服务这个空间，费用记在这家企业；核对用的空间管理员从在这个空间打开过插件的人里找。</DialogDescription></DialogHeader>
      {error && <Alert variant="destructive"><AlertDescription><p>{error}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
      {loading && !data && <ReadSkeleton label="正在向飞书项目读取装了插件的空间…" kind="table"/>}
      {data && data.unreadable_tenants > 0 && <Alert><AlertDescription><p>有 {data.unreadable_tenants} 个飞书项目企业暂时读不到装了插件的空间，下面可能不全。</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
      {data && (data.spaces.length ? <div className="max-h-80 overflow-y-auto"><RadioGroup aria-label="要登记的空间" value={chosen} onValueChange={value => {setChosen(value); setLimited(false); setTypes([]); setFailure(null)}}>
        {data.spaces.map(candidate => <label key={id(candidate)} htmlFor={`space-${id(candidate)}`} className="flex cursor-pointer items-start gap-3 rounded-md border px-3.5 py-3 text-sm has-disabled:cursor-not-allowed has-disabled:opacity-60 has-data-checked:border-primary">
          <RadioGroupItem id={`space-${id(candidate)}`} value={id(candidate)} disabled={blocked(candidate)} className="mt-0.5"/>
          <span className="grid min-w-0 flex-1 gap-0.5">
            <span className="font-medium"><Named name={candidate.project_name}/></span>
            <span className="text-xs text-muted-foreground">{candidate.meego_tenant_name || '飞书项目企业未取得名称'} · 插件 <span className="font-mono">{candidate.plugin_id}</span></span>
            {!candidate.admin_found && <span className="text-xs text-warning">还没找到在职的空间管理员：请空间管理员在这个空间打开一次 PPAP 插件后再登记。</span>}
            {candidate.prior_approvals && <span className="text-xs text-warning">留有以前登记时生效的批准，现在不能重新登记。</span>}
            {!blocked(candidate) && <span className="text-xs text-success">可以登记</span>}
          </span>
        </label>)}
      </RadioGroup></div> : <p className="rounded-md bg-muted px-3.5 py-3 text-sm text-muted-foreground">没有可以登记的空间：插件要先装在空间里，并且这家企业的人在飞书项目里打开过插件。</p>)}
      {space && <fieldset className="grid gap-2">
        <legend className="mb-1 text-sm font-medium">工作项类型</legend>
        <RadioGroup aria-label="工作项类型" value={limited ? 'limited' : 'any'} onValueChange={value => setLimited(value === 'limited')}>
          <label className="flex items-center gap-2 text-sm"><RadioGroupItem value="any"/>不限（由空间管理员在插件里选）</label>
          <label className="flex items-center gap-2 text-sm has-disabled:opacity-60"><RadioGroupItem value="limited" disabled={!space.types.length}/>只用于以下类型{!space.types.length && '（没读到这个空间的类型）'}</label>
        </RadioGroup>
        {limited && <div className="grid gap-1.5 pl-6 sm:grid-cols-2">{space.types.map(type => <label key={type.key} className="flex items-center gap-2 text-sm"><Checkbox checked={types.includes(type.key)} onCheckedChange={value => setTypes(current => value === true ? [...current, type.key] : current.filter(key => key !== type.key))}/>{type.name}</label>)}</div>}
      </fieldset>}
      {failure && <SpaceRefusal failure={failure}/>}
      <DialogFooter><Button variant="outline" disabled={busy} onClick={onClose}>取消</Button><Button disabled={busy || !space || (limited && !types.length)} onClick={() => void register()}>{busy ? '正在核对并登记…' : '登记'}</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}
