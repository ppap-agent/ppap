// 进行中 (#420): every enterprise's accepted work still queued or running, oldest first. These are the rows the
// configuration page counts as unfinished, so a model switch waits until this list is empty. Read-only.
import {useEffect} from 'react'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription, AlertTitle} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {Table, TableBody, TableCell, TableHead, TableHeader, TableRow} from '../components/ui/table'
import {ReadSkeleton} from '../components/read-skeleton'
import {FileName} from '../journey/file-name'
import {usageTime} from '../audit/usage-contract'
import {Refresh, TenantName, tenantAddress, useOpsRead} from './usage'

type Running = components['schemas']['OpsRunning']
type Item = components['schemas']['OpsRunningItem']

const kinds: Record<Item['kind'], string> = {audit: '审核', file_validation: '文件检查', file_analysis: '资料识别', other: '其他模型任务'}
const channels = {meego: '飞书项目', other: '飞书应用'} as const

/** Whole minutes from acceptance to the moment the list was read, by the server's clock. */
function elapsed(from: string, to: string) {
  const minutes = Math.max(0, Math.floor((new Date(to).getTime() - new Date(from).getTime()) / 60000))
  const hours = Math.floor(minutes / 60), days = Math.floor(hours / 24)
  if (days) return `${days} 天 ${hours % 24} 小时`
  if (hours) return `${hours} 小时 ${minutes % 60} 分钟`
  return minutes ? `${minutes} 分钟` : '不到 1 分钟'
}

function Files({files}: {files: string[]}) {
  if (!files.length) return <span className="text-muted-foreground">没有关联的文件</span>
  return <span className="grid gap-1">
    {files.slice(0, 3).map((name, index) => <FileName key={index} name={name} truncate/>)}
    {files.length > 3 && <span className="text-xs text-muted-foreground">另 {files.length - 3} 份</span>}
  </span>
}

export function OpsRunning({onDenied}: {onDenied: () => void}) {
  const {data, loading, error, reload} = useOpsRead<Running>('/ops/running', onDenied, '进行中的工作读取未完成。')
  useEffect(() => {document.title = '进行中 · PPAP 运营后台'}, [])
  return <section aria-labelledby="ops-running-title" className="min-w-0 space-y-3.5 rounded-lg bg-card p-5 max-xl:p-4">
    <header className="flex flex-wrap items-start justify-between gap-3">
      <div className="space-y-1">
        <h1 id="ops-running-title" className="sr-only">进行中</h1>
        <p className="text-xs text-muted-foreground">各企业已受理、还在排队或执行的审核、文件检查和资料识别，最早受理的在前。改平台模型前要等这里清空；企业自带模型只等那家企业的。</p>
      </div>
      <div className="flex items-center gap-2">
        {data && <p className="text-xs text-muted-foreground">共 {data.items.length} 项 · 北京时间 · <time dateTime={data.as_of}>更新于 {usageTime(data.as_of, data.timezone)}</time></p>}
        <Refresh loading={loading} onClick={reload} label="刷新进行中的工作"/>
      </div>
    </header>
    {error && <Alert variant="destructive"><AlertTitle>进行中的工作读取未完成</AlertTitle><AlertDescription><p>{error}{data && ' 下方是上次读取的结果。'}</p><Button variant="outline" size="sm" disabled={loading} onClick={reload}>重新读取</Button></AlertDescription></Alert>}
    {loading && !data && <ReadSkeleton label="正在读取进行中的工作…" kind="table"/>}
    {data && (data.items.length ? <div className="-mx-5 overflow-hidden border-t max-xl:-mx-4 max-md:mx-0 max-md:border-t-0"><Table stack="phone" bleed aria-label="进行中的工作" className="min-w-[64rem] max-md:min-w-0">
      <TableHeader variant="muted"><TableRow interactive={false}>
        <TableHead className="min-w-44">企业</TableHead><TableHead className="min-w-64">内容</TableHead><TableHead>发起人</TableHead><TableHead>入口</TableHead><TableHead>状态</TableHead><TableHead>受理时间</TableHead><TableHead className="text-right">已过</TableHead>
      </TableRow></TableHeader>
      <TableBody>{data.items.map(item => <TableRow key={item.id}>
        <TableCell lead className="max-w-56 align-top whitespace-normal"><TenantName tenant={item} hint={item.hint} href={item.known ? tenantAddress(item.tenant_key) : undefined}/></TableCell>
        <TableCell label="内容" className="max-w-96 align-top whitespace-normal">
          <span className="mb-1 flex items-center gap-1.5 text-xs text-muted-foreground">{kinds[item.kind]}{item.deep_mode && <Badge variant="secondary">深度模式</Badge>}</span>
          <Files files={item.files}/>
        </TableCell>
        <TableCell label="发起人" className="align-top">{item.initiator}</TableCell>
        <TableCell label="入口" className="align-top">{item.channel ? channels[item.channel] : <span className="text-muted-foreground">—</span>}</TableCell>
        <TableCell label="状态" className="align-top">{item.state === 'queued' ? <Badge variant="outline">排队中</Badge> : <Badge variant="info">执行中</Badge>}</TableCell>
        <TableCell label="受理时间" className="align-top"><time dateTime={item.accepted_at} className="tabular-nums">{usageTime(item.accepted_at, data.timezone)}</time></TableCell>
        <TableCell label="已过" className="align-top text-right"><span className="tabular-nums">{elapsed(item.accepted_at, data.as_of)}</span></TableCell>
      </TableRow>)}</TableBody>
    </Table></div> : <p className="py-12 text-center text-sm text-muted-foreground">现在没有进行中的审核、文件检查或资料识别。</p>)}
  </section>
}
