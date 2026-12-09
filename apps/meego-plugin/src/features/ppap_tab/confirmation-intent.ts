// The server's basis digest binds task, creator, revision, frozen file scope,
// rules and cost. A tab and its fullscreen panel may be separate JS realms:
// derive the same UUID for a basis and its last observed refusal without storage.
import type { Task } from './model';

type Receipt = { request_id: string; state: 'pending' | 'accepted' | 'rejected'; reason?: string | null };
// A member acting with the Feishu Project identity alone submits; the enterprise that pays approves (#388).
export type Submission = { id: string; state: 'waiting' | 'accepted' | 'replaced' | 'rejected'; reason?: string | null; input_revision: number; target_count: number; points: number; submitted_at: string };
export type ConfirmTask = Task & { acceptance?: Receipt; submission?: Submission };
export type ConfirmResult =
  | { state: 'accepted' | 'changed' | 'submitted'; message: string }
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
  if (task.id === before.id && task.submission?.id === request && !task.round_id && task.state === 'pending_confirm') {
    // Submitted is not accepted: nothing is frozen or charged until the enterprise approves.
    if (task.submission.state === 'waiting') return { state: 'submitted', message: '已提交，等待企业批准。批准后会自动开始审核。' };
    if (task.submission.state === 'rejected') return { state: 'changed', message: notAccepted(task.submission) };
  }
  return unknown(request);
}
const refusals: Record<string, string> = {
  meego_material_changed: '提交后工作项的附件有变化，这次提交未受理。请重新选择资料后再提交。',
  meego_material_unavailable: '批准时无法核对工作项的附件，这次提交未受理。请确认你仍能访问这个工作项后再提交。',
  task_confirmation_changed: '审核依据在提交后有更新，这次提交未受理。请核对后再提交。',
};
/** Why a submission that an approval covered was still not accepted, in the submitter's terms. */
export const notAccepted = (submission: Submission) => refusals[submission.reason || ''] || '这次提交未受理。请核对资料和规则后再提交。';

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

export async function confirmScope(task: ConfirmTask, api: Api, canSubmit: () => Promise<boolean>, intent: { seenRejection?: string; retryRequest?: string } = {}): Promise<ConfirmResult> {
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
  if (!await canSubmit()) return { state: 'changed', message: '确认页面已关闭，本次未提交。请重新核对送审范围。' };
  try {
    const result = receipt(await api.send(task.id, request, revision, digest), task, request);
    if (result.state !== 'unknown') return result;
  } catch {
    // This includes a committed rejection whose HTTP response was lost.
  }
  const result = await readAcceptance(api, task, request);
  return result.state === 'unknown' ? { ...result, submitted: true } : result;
}
