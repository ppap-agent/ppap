// The server's basis digest binds task, creator, revision, frozen file scope,
// rules and cost. A tab and its fullscreen panel may be separate JS realms:
// derive the same UUID for a basis and its last observed refusal without storage.
import type { Task } from './model';

type Receipt = { request_id: string; state: 'pending' | 'accepted' | 'rejected'; reason?: string | null };
export type ConfirmTask = Task & { acceptance?: Receipt };
export type ConfirmResult =
  | { state: 'accepted' | 'changed'; message: string }
  | { state: 'rejected'; message: string; request: string }
  | { state: 'unknown'; request: string; message: string; pending: boolean; submitted?: true };
type Api = {
  read: (taskId: string, request?: string) => Promise<ConfirmTask>;
  send: (taskId: string, request: string, revision: number, digest: string) => Promise<ConfirmTask>;
};

async function requestFor(digest: string, rejected?: string) {
  if (rejected) {
    const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(`ppap:confirm:${digest}:${rejected}`));
    digest = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
  }
  return `${digest.slice(0, 8)}-${digest.slice(8, 12)}-8${digest.slice(13, 16)}-8${digest.slice(17, 20)}-${digest.slice(20, 32)}`;
}

// The store emits ordered immutable version IDs on both sides of admission.
// Normalize only object key order; check exclusion reasons as well as IDs.
function frozenScope(task: ConfirmTask) {
  const scope = task.confirmation_scope;
  return scope && JSON.stringify([scope.target_file_version_ids, scope.reference_file_version_ids,
    scope.excluded_files.map(row => [row.file_version_id, row.reason]), Boolean(task.deep_mode)]);
}

function receipt(task: ConfirmTask, before: ConfirmTask, request: string): ConfirmResult {
  if (task.id === before.id && task.acceptance?.request_id === request) {
    if (task.acceptance.state === 'accepted' && task.round_id && (task.state === 'reviewing' && task.completion_reason === null || task.state === 'completed' && task.completion_reason === 'processed') && before.confirmation_scope?.target_file_version_ids.length && frozenScope(task) === frozenScope(before)) {
      return { state: 'accepted', message: '已确认受理，请查看本轮进度。' };
    }
    if (task.acceptance.state === 'rejected' && !task.round_id && task.state === 'pending_confirm') {
      return { state: 'rejected', request, message: task.acceptance.reason || '本次未受理，请核对最新资料和规则。' };
    }
    if (task.acceptance.state === 'pending' && !task.round_id && task.state === 'pending_confirm') return unknown(request, true);
  }
  return unknown(request);
}
function unknown(request: string, pending = false): ConfirmResult {
  return { pending, state: 'unknown', request, message: '尚未取得受理回执。请读取原请求的结果，不要重复开始审核。' };
}

/** An ambiguous write is followed by an exact receipt read, never a second POST. */
export async function readAcceptance(api: Api, before: ConfirmTask, request: string): Promise<ConfirmResult> {
  try {
    return receipt(await api.read(before.id, request), before, request);
  } catch {
    return unknown(request);
  }
}

export async function confirmScope(task: ConfirmTask, api: Api, verifyMaterials: () => Promise<boolean>, intent: { seenRejection?: string; retryRequest?: string } = {}): Promise<ConfirmResult> {
  const digest = task.confirmation_basis_digest, revision = task.input_revision;
  if (!task.creator.mine || task.state !== 'pending_confirm' || !task.confirmation_scope?.target_file_version_ids.length ||
      !digest || !/^[a-f0-9]{64}$/.test(digest) || revision === undefined) {
    return { state: 'changed', message: '本页没有可确认的送审范围，请重新核对。' };
  }
  // Re-opened tabs/modals must read server state before dispatching; an
  // outstanding acceptance can originate on a different PPAP surface.
  const latest = await api.read(task.id);
  if (latest.id !== task.id || !latest.creator.mine || latest.state !== 'pending_confirm' || latest.round_id ||
      latest.input_revision !== revision || latest.confirmation_basis_digest !== digest) {
    return { state: 'changed', message: '任务或审核依据已变，请查看最新状态后再核对。' };
  }
  if (latest.acceptance?.state === 'pending') return readAcceptance(api, task, latest.acceptance.request_id);
  const rejected = latest.acceptance?.state === 'rejected' ? latest.acceptance.request_id : undefined;
  const seen = intent.seenRejection ?? (task.acceptance?.state === 'rejected' ? task.acceptance.request_id : undefined);
  if (rejected && rejected !== seen) return receipt(latest, task, rejected); // Show this refusal before offering a new command.
  const request = await requestFor(digest, rejected);
  if (intent.retryRequest && intent.retryRequest !== request) return readAcceptance(api, task, intent.retryRequest);
  if (!await verifyMaterials()) return { state: 'changed', message: '附件或确认页面已变，本次未提交。请重新选择资料并核对范围。' };
  try {
    const result = receipt(await api.send(task.id, request, revision, digest), task, request);
    if (result.state !== 'unknown') return result;
  } catch {
    // This includes a committed rejection whose HTTP response was lost.
  }
  const result = await readAcceptance(api, task, request);
  return result.state === 'unknown' ? { ...result, submitted: true } : result;
}
