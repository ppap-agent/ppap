// The operators' back office (/ops, #390): a page of its own with its own top bar, not part of PPAP Audit's navigation.
// Only platform operators read it; anyone else signed in is told so and may switch accounts.
import {useEffect, useRef, useState, type ReactNode} from 'react'
import {createRoot} from 'react-dom/client'
import '../index.css'
import {apiUrl, connect, request, type PrincipalPublic} from '../api'
import {iconArrowRight, iconChevronDown, iconRightFromBracket, iconWandMagicSparkles} from '../components/icons'
import {Icon} from '../components/ui/icon'
import {Button} from '../components/ui/button'
import {Alert, AlertDescription} from '../components/ui/alert'
import {ReadSkeleton} from '../components/read-skeleton'
import {TooltipProvider} from '../components/ui/tooltip'
import {DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger} from '../components/ui/dropdown-menu'
import {Toaster} from '../components/toast'
import {go, plainClick} from './usage'
import {OpsConfig} from './config'
import {OpsChanges} from './changes'
import {OpsPeople} from './people'
import {OpsEnterprises} from './tenant'
import {OpsRunning} from './running'

type Page = 'enterprises' | 'running' | 'config' | 'changes' | 'people'
const pages: {page: Page; href: string; label: string}[] = [
  {page: 'enterprises', href: '/ops', label: '企业'},
  {page: 'running', href: '/ops/running', label: '进行中'},
  {page: 'config', href: '/ops/config', label: '配置'},
  {page: 'changes', href: '/ops/changes', label: '修改记录'},
  {page: 'people', href: '/ops/people', label: '人员'},
]
function readPage(): Page {
  const path = location.pathname.replace(/\/+$/, '')
  // The operators page moved to 人员; an old link lands there.
  if (path === '/ops/operators') history.replaceState(history.state, '', '/ops/people')
  return path === '/ops/running' ? 'running' : path === '/ops/config' ? 'config' : path === '/ops/changes' ? 'changes' : path === '/ops/people' || path === '/ops/operators' ? 'people' : 'enterprises'
}
function usePage() {
  const [page, setPage] = useState(readPage)
  useEffect(() => {
    const changed = () => setPage(readPage())
    window.addEventListener('popstate', changed); return () => window.removeEventListener('popstate', changed)
  }, [])
  return page
}

const Brand = () => <span className="flex shrink-0 items-center gap-2 text-lg font-semibold"><span aria-hidden="true" className="flex size-6.5 items-center justify-center rounded-md bg-linear-135 from-brand-light to-primary text-primary-foreground"><Icon icon={iconWandMagicSparkles} className="size-3.5"/></span>PPAP 运营后台</span>
const signInHref = () => `${apiUrl}/login/feishu?return_to=${encodeURIComponent(location.href)}`

function AccountMenu({principal, onLogout}: {principal: PrincipalPublic; onLogout: () => void}) {
  const name = principal.display_name || '运营账号'
  return <DropdownMenu>
    <DropdownMenuTrigger asChild><Button variant="ghost" aria-label={`${name}，账号菜单`}>
      <span aria-hidden="true" className="flex size-7 shrink-0 items-center justify-center rounded-full bg-primary-soft text-xs text-primary">{name.slice(0, 1)}</span>
      <span className="max-w-40 min-w-0 whitespace-normal [overflow-wrap:anywhere] max-xl:sr-only">{name}</span><Icon icon={iconChevronDown}/>
    </Button></DropdownMenuTrigger>
    <DropdownMenuContent align="end"><DropdownMenuLabel>{name}</DropdownMenuLabel><DropdownMenuSeparator/>
      <DropdownMenuItem onSelect={onLogout}><Icon icon={iconRightFromBracket}/>退出登录</DropdownMenuItem>
    </DropdownMenuContent>
  </DropdownMenu>
}

function Frame({principal, onLogout, navigation = true, page = 'enterprises', children}: {principal?: PrincipalPublic; onLogout?: () => void; navigation?: boolean; page?: Page; children: ReactNode}) {
  return <TooltipProvider><div className="flex min-h-dvh flex-col bg-canvas text-sm text-foreground">
    <a href="#ops-main" className="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50 focus:rounded-md focus:bg-background focus:p-3 focus-visible:ring-2 focus-visible:ring-ring">跳到主要内容</a>
    <header className="sticky top-0 z-30 flex h-14 shrink-0 items-center gap-7 border-b bg-card px-6 max-xl:gap-3 max-xl:px-4 max-md:h-auto max-md:flex-wrap max-md:gap-y-0 max-md:px-3 max-md:pt-2">
      <Brand/>
      {/* Pages of the back office are places to go: links, the current one marked; its underline sits on the bar's edge.
          On a phone they take a row of their own under the brand and the account, so every page stays in sight. */}
      {principal && navigation && <nav aria-label="运营后台导航" className="min-w-0 self-stretch overflow-x-auto overflow-y-hidden max-md:order-last max-md:h-11 max-md:basis-full"><ul className="flex h-full gap-1 max-md:justify-between max-md:gap-0">{pages.map(item => <li key={item.page} className="flex">
        <a href={item.href} aria-current={item.page === page ? 'page' : undefined} onClick={event => {if (plainClick(event)) {event.preventDefault(); go(item.href)}}}
          className="relative flex items-center rounded-sm px-2 text-sm max-md:px-1 font-medium whitespace-nowrap text-foreground/60 transition-colors outline-none after:absolute after:inset-x-2 after:bottom-0 max-md:after:inset-x-1 after:h-0.5 after:rounded-full after:bg-foreground after:opacity-0 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset aria-[current=page]:text-foreground aria-[current=page]:after:opacity-100">{item.label}</a>
      </li>)}</ul></nav>}
      {principal && onLogout && <div className="ml-auto"><AccountMenu principal={principal} onLogout={onLogout}/></div>}
    </header>
    <main id="ops-main" className="mx-auto flex w-full max-w-[90rem] min-w-0 flex-1 flex-col p-4 max-xl:p-3">{children}</main>
  </div><Toaster/></TooltipProvider>
}

function Gate({title, children}: {title: string; children: ReactNode}) {
  return <section className="m-auto flex w-full max-w-md flex-col gap-5 px-2 pb-16"><h1 className="text-xl font-semibold tracking-tight">{title}</h1>{children}</section>
}

const signInFailures: Record<string, string> = {
  cancelled: '已取消飞书授权，登录后才能查看运营后台。',
  tenant_not_allowed: '这个飞书企业尚未开通 PPAP，请换用运营人员的飞书账号登录。',
}

function OpsApp() {
  // A sign-in that came back refused says why once, then the address is cleaned.
  const [signInFailure] = useState(() => {
    const reason = new URL(location.href).searchParams.get('auth_error')
    return reason ? Object.hasOwn(signInFailures, reason) ? signInFailures[reason] : '飞书登录未完成，请重新登录。' : ''
  })
  const [principal, setPrincipal] = useState<PrincipalPublic | null>(null)
  const [state, setState] = useState<'reading' | 'signed-out' | 'ready' | 'failed'>('reading'), [error, setError] = useState(''), [revision, setRevision] = useState(0)
  const [canSignIn, setCanSignIn] = useState(false), [denied, setDenied] = useState(false)
  const epoch = useRef(0)
  const page = usePage()
  useEffect(() => {
    const url = new URL(location.href)
    if (url.searchParams.has('auth_error')) {url.searchParams.delete('auth_error'); history.replaceState(history.state, '', url)}
    const current = ++epoch.current
    setState('reading'); setDenied(false)
    void (async () => {
      try {
        const config = await connect('/ops/runtime-config.json')
        if (epoch.current !== current) return
        setCanSignIn(config.login === 'feishu')
        const user = await request<PrincipalPublic>('/me').catch(cause => {if ((cause as {code?: string}).code === 'unauthenticated') return null; throw cause})
        if (epoch.current !== current) return
        setPrincipal(user); setState(user ? 'ready' : 'signed-out')
      } catch (cause) {if (epoch.current === current) {setError(cause instanceof TypeError ? '暂时无法连接 PPAP 服务，请重试。' : cause instanceof Error ? cause.message : '无法连接 PPAP 服务'); setState('failed')}}
    })()
  }, [revision])
  useEffect(() => {
    const expired = () => {epoch.current++; setPrincipal(null); setState('signed-out')}
    window.addEventListener('ppap-session-expired', expired)
    return () => window.removeEventListener('ppap-session-expired', expired)
  }, [])
  async function logout() {
    try {await request('/logout', 'POST'); epoch.current++; setPrincipal(null); setState('signed-out')}
    catch (cause) {setError(cause instanceof Error ? cause.message : '退出未完成'); setState('failed')}
  }
  const signIn = <Button asChild><a href={signInHref()}>使用飞书登录<Icon icon={iconArrowRight}/></a></Button>
  if (state === 'ready' && principal) {
    if (denied) return <Frame principal={principal} onLogout={() => void logout()} navigation={false}><Gate title="只有平台运营人员可以打开运营后台"><p className="text-sm text-muted-foreground">当前登录的飞书账号不在运营人员名单里。需要查看时，请退出后用运营人员的账号登录。</p><Button variant="outline" onClick={() => void logout()}>退出登录</Button></Gate></Frame>
    const onDenied = () => setDenied(true)
    return <Frame principal={principal} onLogout={() => void logout()} page={page}>{page === 'running' ? <OpsRunning onDenied={onDenied}/> : page === 'config' ? <OpsConfig onDenied={onDenied}/> : page === 'changes' ? <OpsChanges onDenied={onDenied}/> : page === 'people' ? <OpsPeople onDenied={onDenied}/> : <OpsEnterprises onDenied={onDenied}/>}</Frame>
  }
  return <Frame>{state === 'reading' ? <ReadSkeleton label="正在确认登录状态…" kind="inline" className="m-auto"/> : <Gate title="登录 PPAP 运营后台">
    {state === 'failed' ? <><Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>{canSignIn && signIn}<Button variant={canSignIn ? 'outline' : 'default'} onClick={() => setRevision(value => value + 1)}>重试</Button></>
      : canSignIn ? <>{signInFailure && <Alert variant="destructive"><AlertDescription>{signInFailure}</AlertDescription></Alert>}<p className="text-sm text-muted-foreground">查看各企业的用量、入口和设置，维护线上配置。只有平台运营人员可以使用，登录后回到当前页面。</p>{signIn}</>
      : <><Alert><AlertDescription>当前无法使用飞书登录，请稍后重试。</AlertDescription></Alert><Button onClick={() => setRevision(value => value + 1)}>重试</Button></>}
  </Gate>}</Frame>
}

createRoot(document.getElementById('ops')!).render(<OpsApp/>)
