const HOST_TIMEOUT_MS = 31000
// The user-identity scopes the app has enabled (same list as product.feishu.USER_SCOPES), plus the two this host
// login asked for before. Feishu grants a person only what was asked for on an authorization.
const OAUTH_SCOPE = [
  'offline_access',
  'auth:user.id:read',
  'tenant:tenant:readonly',
  'partner_ai:credential:write',
  'partner_ai:tenant_ai_item:read',
  'partner_ai:usage_record:write',
  'drive:drive',
  'drive:drive.metadata:readonly',
  'drive:drive.search:readonly',
  'drive:file',
  'drive:file:readonly',
  'drive:file:upload',
  'drive:file:download',
  'docs:doc',
  'docs:document.comment:write_only',
  'docs:document.media:upload',
  'docs:permission.member:auth',
  'docs:permission.setting:read',
  'docs:permission.setting:write_only',
  'docx:document',
  'docx:document:create',
  'docx:document:readonly',
  'docx:document:write_only',
  'docx:document.block:convert',
]

type HostWindow = Window & {
  h5sdk?: {ready?: (cb: () => void) => void; error?: (cb: (err: unknown) => void) => void}
  tt?: {requestAccess?: (options: {
    appID: string
    scopeList: string[]
    success: (result: {code?: string}) => void
    fail: (err: unknown) => void
  }) => void}
  __PPAP_FEISHU_HOST__?: {login: () => Promise<string>}
}

export function isFeishuHost(win: Window = window): boolean {
  const host = win as HostWindow
  if (host.__PPAP_FEISHU_HOST__) return true
  return Boolean(host.h5sdk && host.tt && typeof host.tt.requestAccess === 'function')
}

/**
 * Whether the page runs inside the Feishu client, known at first render: the client marks its
 * user agent (Lark/Feishu); the web SDK confirms it once loaded. Only the page frame depends on it.
 */
export function openedInFeishu(win: Window = window): boolean {
  return /\b(?:Lark|Feishu)\//i.test(win.navigator.userAgent) || isFeishuHost(win)
}

function hostUnavailable(): Error {
  return new Error('当前环境不是飞书宿主')
}

async function waitForSdk(win: HostWindow): Promise<void> {
  if (!win.h5sdk?.ready) return
  await new Promise<void>((resolve, reject) => {
    const timer = win.setTimeout(() => reject(new Error('飞书登录初始化超时，请稍后重试')), HOST_TIMEOUT_MS)
    try {
      win.h5sdk?.ready?.(() => { win.clearTimeout(timer); resolve() })
    } catch {
      win.clearTimeout(timer)
      reject(new Error('飞书登录初始化失败，请稍后重试'))
    }
  })
}

export async function requestHostCode(appId: string, win: Window = window): Promise<string> {
  const host = win as HostWindow
  if (host.__PPAP_FEISHU_HOST__ && typeof host.__PPAP_FEISHU_HOST__.login === 'function') {
    const code = String(await host.__PPAP_FEISHU_HOST__.login() || '').trim()
    if (!code) throw new Error('未获取到飞书授权码，请重试')
    return code
  }
  if (!appId.trim()) throw hostUnavailable()
  if (!host.tt?.requestAccess) throw hostUnavailable()
  await waitForSdk(host)
  return new Promise<string>((resolve, reject) => {
    try {
      host.tt?.requestAccess?.({
        appID: appId.trim(),
        scopeList: OAUTH_SCOPE,
        success(result) {
          const code = typeof result?.code === 'string' ? result.code.trim() : ''
          if (!code) { reject(new Error('未获取到飞书授权码，请重试')); return }
          resolve(code)
        },
        fail(err) { reject(new Error(`飞书授权失败（${feishuFailure(err)}）`)) },
      })
    } catch (err) {
      reject(new Error(`飞书授权失败（${feishuFailure(err)}）`))
    }
  })
}

/** What Feishu said when it refused: its error code and message, shown so a failure can be diagnosed. */
export function feishuFailure(err: unknown): string {
  if (err instanceof Error) return err.message || err.name
  if (err && typeof err === 'object') {
    const value = err as Record<string, unknown>
    const code = value.errno ?? value.errCode ?? value.code
    const message = value.errString ?? value.errMsg ?? value.message
    const text = [code, message].filter(part => part !== undefined && part !== null && part !== '').join(' ')
    if (text) return text
    try { return JSON.stringify(err).slice(0, 200) } catch { /* fall through */ }
  }
  return String(err ?? '未知错误')
}
