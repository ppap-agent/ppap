// PPAP Product API client for the Meego plugin. The host session token lives in
// memory only and is exchanged again from a fresh Meego auth code when it expires.
import { pluginId, PPAP_API_URL } from './config';
import { webTaskLink, type TaskLinkTarget } from './handoff-link';

export type SessionReply =
  // identity 'meego': a member of a registered installation acting with the Feishu Project identity alone, without a PPAP account.
  | { state: 'connected'; token: string; expires_at: string; display_name: string; meego_name: string; web_url: string; identity?: 'meego' | 'ppap' }
  | { state: 'connect_required'; connect_url: string; expires_at: string; meego_name: string };

export class PpapError extends Error {
  constructor(public code: string, public status: number) {
    super(code);
  }
}

let token = '';
let webUrl = '';
let member = false;
// Which Feishu Project app this page belongs to: the plugin, or the AI node app whose card reuses the plugin's.
// Auth codes are issued per app; the person's PPAP connection is the same for both.
let hostApp: 'plugin' | 'ai_node' = 'plugin';

export function setHostApp(app: 'plugin' | 'ai_node'): void {
  hostApp = app;
}

export function webBase(): string {
  return webUrl;
}

/** Acting with the Feishu Project identity alone: may see and prepare, but an audit starts only once the enterprise approves it. */
export function actingAsMember(): boolean {
  return member;
}

/** A link for a person of the space's enterprise to connect their own PPAP account. */
export const connectLink = () => call<{ connect_url: string }>('/integrations/meego/connect-link', { method: 'POST' });

export async function startSession(): Promise<SessionReply> {
  const { code } = await window.JSSDK.utils.getAuthCode();
  const plugin = hostApp === 'ai_node' ? '' : pluginId();
  const response = await fetch(`${PPAP_API_URL}/integrations/meego/session`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ code, ...(hostApp === 'ai_node' ? { app: 'ai_node' } : {}), ...(plugin ? { plugin_id: plugin } : {}) }),
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new PpapError(String(body.error || 'session_failed'), response.status);
  if (body.state === 'connected') {
    token = body.token;
    webUrl = body.web_url;
    member = body.identity === 'meego';
  }
  return body as SessionReply;
}

async function send(path: string, init: { method?: string; body?: unknown }, retried = false, waited = 0): Promise<Response> {
  const response = await fetch(`${PPAP_API_URL}${path}`, {
    method: init.method || 'GET',
    // A file goes as its own bytes; everything else is JSON.
    headers: { Authorization: `Bearer ${token}`, ...(init.body === undefined ? {} : { 'Content-Type': init.body instanceof Blob ? init.body.type || 'application/octet-stream' : 'application/json' }) },
    body: init.body === undefined ? undefined : init.body instanceof Blob ? init.body : JSON.stringify(init.body),
  });
  if (response.status === 401 && !retried) {
    const renewed = await startSession();
    if (renewed.state !== 'connected') throw new PpapError('connect_required', 401);
    return send(path, init, true, waited);
  }
  // 503 with Retry-After means the request was not handled yet (for example another request is
  // renewing the same Feishu authorization). Waiting and sending the same request again is safe;
  // requests that change data carry their own request id.
  // The browser cannot read Retry-After across origins, so the error code says it.
  if (response.status === 503 && waited < 3) {
    const body = await response.clone().json().catch(() => ({}));
    if (['provider_refresh_in_progress', 'provider_temporarily_unavailable'].includes(String(body.detail || body.error))) {
      await new Promise(resolve => setTimeout(resolve, 1500 * (waited + 1)));
      return send(path, init, retried, waited + 1);
    }
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new PpapError(String((body as { error?: string }).error || 'request_failed'), response.status);
  }
  return response;
}

export async function call<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  const response = await send(path, init);
  return (await response.json().catch(() => ({}))) as T;
}

/** Frozen originals and reports are read as bytes with the host session, never through a cookie link. */
export async function bytes(path: string): Promise<Blob> {
  return (await send(path, {})).blob();
}

export function save(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

export function newId(): string {
  return crypto.randomUUID();
}

export async function waitFor<T>(read: () => Promise<T>, done: (value: T) => boolean, onTick?: (value: T) => void, limitMs = 30 * 60 * 1000): Promise<T> {
  const started = Date.now();
  let delay = 1500;
  for (;;) {
    const value = await read();
    onTick?.(value);
    if (done(value)) return value;
    if (Date.now() - started > limitMs) throw new PpapError('wait_timeout', 0);
    await new Promise(resolve => setTimeout(resolve, delay));
    delay = Math.min(delay * 1.5, 10000);
  }
}

export const taskLink = (taskId: string, target?: TaskLinkTarget) => webTaskLink(webUrl, taskId, target);

const errorText: Record<string, string> = {
  meego_tenant_unknown: '无法确认这个飞书项目所属的企业，请联系管理员确认插件已获准“获取安装企业信息”。',
  meego_plugin_unknown: '这个企业的 PPAP 插件尚未开通，请联系管理员。',
  tenant_not_allowed: '你的企业尚未开通 PPAP 新版，请联系管理员。',
  meego_disabled: 'PPAP 暂未开放飞书项目接入。',
  meego_auth_failed: '无法确认你的飞书项目身份，请刷新页面后重试。',
  meego_access_denied: '你没有这个工作项的访问权限。',
  file_too_large: '附件超过 200 MB，无法导入。',
  connect_required: '连接已失效，请重新连接 PPAP。',
  approval_required: '开始审核需要空间所属企业批准。',
  already_connected: '你已经连接了 PPAP 账号，请刷新页面。',
  not_connected: '你还没有连接 PPAP 账号。',
  writeback_in_progress: '正在写回，请稍后刷新查看。',
  meego_task_exists: '这个工作项已有审核，请继续现有任务。',
  work_item_audit_in_progress: '这个工作项正在审核，等这一轮结束后再提交。',
  meego_material_changed: '工作项附件已变更，请核对资料后再试。',
  meego_writeback_unknown: '写回结果暂时无法确认，请先在评论区查看，不要重复写回。',
  round_incomplete: '审核尚未全部完成，暂时不能写回。',
  round_has_errors: '审核出现技术错误，不能写回。',
  wait_timeout: '处理时间较长，请稍后回来查看。',
  writeback_target_missing: '这一次审核不是从这个工作项发起的，不能写回。',
  access_denied: '没有权限：这项操作只有发起人或空间所属企业的成员可以做。',
  review_conflict: '这条复核刚被更新过，已为你载入最新内容，请核对后再保存。',
  invalid_review: '复核内容不完整或过长，请检查后再保存。',
  validation_failed: '有附件无法读取，请检查文件后重试。',
  task_revision_conflict: '审核内容刚发生变化，请核对后再确认。',
  customer_required: '请先选择审核客户。',
  task_not_zero_match: '还有可以审核的资料，不能直接结束。',
  release_not_needed: '结论已是“符合”，写回后流程会自动进入下一步，不需要放行。',
  release_older_round: '只能放行这个工作项最近一轮的审核。',
  material_field_missing: '这个工作项没有可以放资料的附件字段，请让空间管理员添加“PPAP 资料”附件字段。',
  empty_file: '文件是空的。',
  invalid_file_name: '文件名不合法。',
  writeback_older_round: '这个工作项已有更新的审核，只能写回最近一轮。',
  release_no_waiting_node: '流程里没有等待 PPAP 的节点，不需要放行。',
  release_round_incomplete: '这次审核出现技术错误或尚未完成，没有可放行的结论，请重新审核。',
  fact_revision_conflict: '有人刚确认了这次审核的其他事实，请刷新后再确认。',
  fact_question_changed: '这个问题已更新，请刷新后再确认。',
  fact_question_expired: '这个问题已不需要确认，请刷新。',
  fact_answer_conflict: '这个事实已经有人确认过，请刷新查看。',
  fact_answers_requires_completed: '审核完成后才能确认原件事实。',
  invalid_fact_answer_request: '回答内容无效，请检查后再确认。',
  meego_ai_node_disabled: '流程里的 PPAP 节点尚未配置完成，请联系管理员。',
  invalid_release: '请填写放行理由（500 字以内）。',
};

export const say = (failure: unknown) => (failure instanceof PpapError && errorText[failure.code]) || '操作没有完成，请稍后重试。';
