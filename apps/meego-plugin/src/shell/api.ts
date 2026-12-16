// PPAP API client for the plugin. Everyone acts with their own Feishu Project identity: a fresh auth code is
// exchanged for a session token, kept in memory only, and exchanged again once when the token expires.
import { pluginId, PPAP_API_URL } from '../shared/config';

import { PpapError, replyError } from '../shared/ppap';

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

export async function reportFile(path: string, beforeWrite: () => Promise<void>, archive: boolean) {
  const response = await send(path, { beforeWrite });
  const file = await response.blob();
  const media = archive ? 'application/zip' : 'application/pdf';
  if (!file.size || file.type.split(';')[0] !== media) throw new PpapError('report_unavailable', 0);
  const encoded = response.headers.get('Content-Disposition')?.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
  const name = encoded ? decodeURIComponent(encoded) : '';
  return { file, name };
}

export async function configure(space: string, change: import('../shared/channel').Configuration, check: () => Promise<void>) {
  const { code } = await window.JSSDK.utils.getAuthCode();
  await check();
  const response = await fetch(PPAP_API_URL + '/integrations/meego/configuration', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'omit',
    body: JSON.stringify({ ...change, project_key: space, plugin_id: pluginId() || undefined, code }),
  });
  if (!response.ok) throw await replyError(response, 'configuration_failed');
  return response.json();
}
