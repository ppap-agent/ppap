// 检查模型 (#421): the saved platform models or an enterprise's saved own model, each use called once. Its own action,
// apart from saving: it changes nothing and its result is shown only here, for this click, never stored.
import {Fragment, useState} from 'react'
import type {components} from '../generated/openapi'
import {Alert, AlertDescription} from '../components/ui/alert'
import {Badge} from '../components/ui/badge'
import {Button} from '../components/ui/button'
import {signInAgain, time, write} from './usage'

type Check = components['schemas']['OpsModelCheck']
type Item = components['schemas']['OpsModelCheckItem']
type Failure = {code?: string; status?: number}

const uses: Record<Item['use'], string> = {text: '文本', structured: '结构化输出', vision: '识图', coding: '深度模式'}

/** What a refusal's status usually means, in plain words. */
function refusal(status?: number | null) {
  if (status === 401 || status === 403) return '：密钥不对或没有权限'
  if (status === 404) return '：端点或模型名不对'
  if (status === 429) return '：调用太频繁或额度用完'
  if (status && status >= 500) return '：模型服务自身出错'
  return ''
}

function reasonText(item: Item) {
  switch (item.reason) {
    case 'timeout': return '超时：60 秒内没有回答'
    case 'provider_status': return `模型服务拒绝（状态码 ${item.status ?? '未知'}）${refusal(item.status)}`
    case 'invalid_output': return '回答不合要求'
    case 'request_failed': return '连不上：请求没有得到回答'
    case 'unconfigured': return '没有可用的端点、模型或密钥：没有设置，已保存的密钥读不出，或端点已不在白名单里'
    default: return '没有通过'
  }
}

function failureText(failure: Failure, what: string) {
  if (failure.code === 'tenant_model_missing') return '这家企业没有自带模型，没有可检查的。'
  if (failure.code === 'unauthenticated' || failure.code === 'web_session_required') return '登录已失效，请重新登录后再检查。'
  if (failure.code === 'platform_operator_required') return '只有平台运营人员可以检查模型。'
  if (failure.code === 'config_secret_unreadable' || failure.code === 'config_encryption_unavailable') return '已保存的密钥读不出来，没法检查。请在上面重新填写这个密钥后保存。'
  return `${what}的检查没有完成，请稍后再点一次。`
}

/** 「检查」 for one saved model setting. `subject` names what is checked; `saved` says which saved version it was. */
export function ModelCheck({path, subject, saved}: {path: string; subject: string; saved: (check: Check) => string}) {
  const [busy, setBusy] = useState(false), [check, setCheck] = useState<Check | null>(null), [failure, setFailure] = useState<Failure | null>(null)
  const run = async () => {
    setBusy(true); setCheck(null); setFailure(null)
    try {setCheck(await write<Check>(path, 'POST', {}))} catch (error) {setFailure(error as Failure)} finally {setBusy(false)}
  }
  const passed = check?.items.filter(item => item.ok).length ?? 0
  return <div className="space-y-2.5" aria-live="polite">
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
      <Button size="sm" variant="outline" disabled={busy} onClick={run}>{busy ? '正在检查…' : `检查${subject}`}</Button>
      <p className="text-xs text-muted-foreground">{busy ? '各用途同时调用一次，至多约 1 分钟。' : '用已保存的配置把文本、结构化输出、识图、深度模式各调用一次；不改配置，结果不保存。'}</p>
    </div>
    {failure && <Alert variant="destructive"><AlertDescription><p>{failureText(failure, subject)}</p>{(failure.code === 'unauthenticated' || failure.code === 'web_session_required') && <a href={signInAgain()} className="text-primary hover:underline">重新登录</a>}</AlertDescription></Alert>}
    {check && <section aria-label={`${subject}的检查结果`} className="space-y-2 rounded-md bg-muted px-3.5 py-3 text-sm">
      <p className="text-xs text-muted-foreground">查的是{saved(check)} · 检查于 <time dateTime={check.checked_at}>{time(check.checked_at)}</time> · {passed === check.items.length ? '全部通过' : `${check.items.length - passed} 项没通过`}</p>
      <dl className="grid gap-x-6 gap-y-1.5 sm:grid-cols-[8rem_1fr]">
        {check.items.map(item => <Fragment key={item.use}>
          <dt className="text-muted-foreground">{uses[item.use]}</dt>
          <dd className="flex flex-wrap items-center gap-2">{item.ok ? <Badge variant="success">通过</Badge> : <><Badge variant="destructive">失败</Badge><span>{reasonText(item)}</span></>}</dd>
        </Fragment>)}
      </dl>
    </section>}
  </div>
}
