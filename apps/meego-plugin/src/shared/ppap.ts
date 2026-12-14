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
let sessionVersion = 0;

export function startSession(): Promise<void> {
  token = '';
  return exchange(++sessionVersion);
}

async function exchange(version: number): Promise<void> {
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
  if (version !== sessionVersion) throw new PpapError('session_changed', 401);
  token = body.token;
}

type RequestOptions = { method?: string; body?: unknown; beforeWrite?: () => Promise<void> };

async function send(path: string, init: RequestOptions, renewed = false): Promise<Response> {
  if (init.beforeWrite) await init.beforeWrite();
  const version = sessionVersion;
  const response = await fetch(`${PPAP_API_URL}${path}`, {
    method: init.method || 'GET',
    credentials: 'omit',
    headers: { Authorization: `Bearer ${token}`, ...(init.body === undefined ? {} : { 'Content-Type': 'application/json' }) },
    body: init.body === undefined ? undefined : JSON.stringify(init.body),
  });
  // An expired session was not acted on: renew it from a fresh auth code and send the same request once more.
  if (response.status === 401 && !renewed) {
    if (version !== sessionVersion) throw new PpapError('session_changed', 401);
    await exchange(version);
    return send(path, init, true);
  }
  if (!response.ok) throw await replyError(response, 'request_failed');
  return response;
}

export async function call<T>(path: string, init: RequestOptions = {}): Promise<T> {
  const response = await send(path, init);
  return (await response.json().catch(() => ({}))) as T;
}

export async function reportPdf(path: string): Promise<Blob> {
  const response = await send(path, {});
  const pdf = await response.blob();
  if (!pdf.size || !pdf.type.startsWith('application/pdf')) throw new PpapError('report_unavailable', 0);
  return pdf;
}

/** PPAP answered and refused: nothing was done, so the person may act again. Anything else may have been done. */
export function refused(error: unknown): boolean {
  return error instanceof PpapError && error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429;
}

/** A fresh work-item summary can still be read when only a historical opinion was refused. */
export function evidenceUnavailable(error: unknown): boolean {
  return error instanceof PpapError && error.status === 403 && error.code === 'meego_evidence_unavailable';
}

/** The account can no longer read this work item. A missing receipt or a refusal of one action is separate. */
export function lostAccess(error: unknown): boolean {
  return error instanceof PpapError && (error.status === 401 || error.code === 'meego_work_item_not_found' || error.code === 'meego_access_denied' || evidenceUnavailable(error) || error.code === 'meego_space_not_registered');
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
  meego_disabled: 'PPAP 暂未开放飞书项目接入，请联系空间管理员。',
  meego_auth_failed: '无法确认你的飞书项目身份，请刷新页面后重试。',
  meego_access_denied: '你的账号不能访问这个工作项，请联系空间管理员。',
  meego_space_admin_required: '只有本空间管理员可以查看和批准。',
  // Why a submission cannot be made comes with PPAP's own sentence; these are failures that come without one.
  submission_not_waiting: '这条提交已经不在等待批准，请看最新列表。',
  approval_not_found: '这条批准已经撤回或用完了，请看最新列表。',
  invalid_approval: '上限请填 500 的整数倍，或清空表示不设上限。',
  no_bound_fields: '这类工作项还没有设置哪种文件传到哪个栏，请联系空间管理员。',
  // PPAP sends its own sentence with these; the wording here is only for a reply that comes without one.
  meego_unavailable: '暂时读不到飞书项目，请稍后再点。',
  meego_unreadable: '暂时读不到飞书项目，请稍后再点。',
  work_item_context_changed: '当前工作项或账号已变更，请刷新后再发起审核。',
  file_not_auditable: '要审的栏里有一份文件不能审核，这次没有开始审核，也没有计点，请换一份能打开的文件后重新提交。',
  file_in_two_fields: '同一份文件放进了两个栏，这次没有开始审核，也没有计点，请只在对的那个栏里留一份后重新提交。',
  meego_work_item_not_found: '找不到这个工作项，可能已被删除，或者你看不到它。',
  report_unavailable: '尚未取得整包报告，请稍后重试。',
  work_item_busy: '这个工作项正在处理另一次操作，请稍等几秒再点。',
  invalid_submission_request: '这次提交没有发出去，请刷新页面后再发起审核。',
};

/** What a person reads for a failure: PPAP's own sentence, else our wording for known codes. */
export const say = (failure: unknown) =>
  (failure instanceof PpapError && (failure.text || errorText[failure.code])) || '操作没有完成，请稍后重试。';

/** A reason PPAP states for a submission or a block is shown as given; our wording only when it gives none. */
export const explain = (code: string | null | undefined, message?: string | null) =>
  message || (code && errorText[code]) || '';
