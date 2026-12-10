// PPAP API client for the plugin. Everyone acts with their own Feishu Project identity: a fresh auth code is
// exchanged for a session token, kept in memory only, and exchanged again once when the token expires.
import { pluginId, PPAP_API_URL } from './config';

export class PpapError extends Error {
  constructor(public code: string, public status: number, public text = '') {
    super(code);
  }
}

/** The error a PPAP reply carries: a code, and possibly a sentence for people. */
export async function replyError(response: Response, fallback: string): Promise<PpapError> {
  const body = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  const code = [body.code, body.error].find(value => typeof value === 'string' && value) as string | undefined;
  return new PpapError(code ?? fallback, response.status, typeof body.message === 'string' ? body.message : '');
}

let token = '';

export async function startSession(): Promise<void> {
  const { code } = await window.JSSDK.utils.getAuthCode();
  const plugin = pluginId();
  const response = await fetch(`${PPAP_API_URL}/integrations/meego/session`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'omit',
    body: JSON.stringify({ code, ...(plugin ? { plugin_id: plugin } : {}) }),
  });
  if (!response.ok) throw await replyError(response, 'session_failed');
  const body = await response.json().catch(() => ({}));
  if (typeof body.token !== 'string' || !body.token) throw new PpapError('session_failed', response.status);
  token = body.token;
}

async function send(path: string, init: { method?: string; body?: unknown }, renewed = false): Promise<Response> {
  const response = await fetch(`${PPAP_API_URL}${path}`, {
    method: init.method || 'GET',
    credentials: 'omit',
    headers: { Authorization: `Bearer ${token}`, ...(init.body === undefined ? {} : { 'Content-Type': 'application/json' }) },
    body: init.body === undefined ? undefined : JSON.stringify(init.body),
  });
  // An expired session was not acted on: renew it from a fresh auth code and send the same request once more.
  if (response.status === 401 && !renewed) {
    await startSession();
    return send(path, init, true);
  }
  if (!response.ok) throw await replyError(response, 'request_failed');
  return response;
}

export async function call<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  const response = await send(path, init);
  return (await response.json().catch(() => ({}))) as T;
}

/** PPAP answered and refused: nothing was done, so the person may act again. Anything else may have been done. */
export function refused(error: unknown): boolean {
  return error instanceof PpapError && error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429;
}

export function newId(): string {
  return crypto.randomUUID();
}

const errorText: Record<string, string> = {
  // Members reach PPAP through their space admin; the configuration page tells admins that PPAP registers spaces.
  meego_space_not_registered: '这个空间还没开通 PPAP，请空间管理员联系 PPAP 开通。',
  meego_tenant_not_allowed: '你的企业还没有开通 PPAP，请联系空间管理员。',
  tenant_not_allowed: '你的企业还没有开通 PPAP，请联系空间管理员。',
  meego_plugin_unknown: '这个空间的 PPAP 插件还没有开通，请联系空间管理员。',
  meego_tenant_unknown: '无法确认这个空间所属的企业，请联系空间管理员。',
  meego_disabled: 'PPAP 暂未开放飞书项目接入。',
  meego_auth_failed: '无法确认你的飞书项目身份，请刷新页面后重试。',
  meego_access_denied: '你的账号不能访问这个工作项。',
  meego_space_admin_required: '只有本空间管理员可以查看和批准。',
  meego_space_not_configured: '空间管理员还没有为这类工作项设置 PPAP 预审。',
  materials_empty: '「PPAP 资料」里还没有文件，请先上传。',
  material_field_missing: '这个工作项没有「PPAP 资料」字段，请联系空间管理员。',
  submission_preparing: '上一次提交正在准备，请稍候。',
  work_item_audit_in_progress: '本轮正在审核，结束后再提交。',
  points_insufficient: '企业的 PPAP 点数不足，本次未受理，请联系空间管理员。',
  submission_not_waiting: '这条提交已经不在等待批准，请刷新查看。',
  invalid_approval: '批准内容不对，次数上限请填 1 到 10000 的整数，或不设上限。',
  file_too_large: '有附件超过大小上限，无法读取。',
};

/** What a person reads for a failure: our wording for known codes, otherwise PPAP's own sentence. */
export const say = (failure: unknown) =>
  (failure instanceof PpapError && (errorText[failure.code] || failure.text)) || '操作没有完成，请稍后重试。';

/** A reason PPAP states for a submission or a block is shown as given; our wording only when it gives none. */
export const explain = (code: string | null | undefined, message?: string | null) =>
  message || (code && errorText[code]) || '';
