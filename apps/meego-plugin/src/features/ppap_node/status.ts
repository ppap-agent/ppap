// The work item's PPAP standing as the server states it (GET …/summary?node_id=), worded as one line: the value of
// 「PPAP 审核结论」, one sentence and at most one action. The control never decides whether a submission may be made;
// the conclusion is only ever the field's. Kept free of runtime imports so node tests can load it.

export type Submission = {
  request_id: string;
  state: 'preparing' | 'waiting' | 'accepted' | 'blocked' | 'replaced';
  reason_code: string | null;
  reason: string | null;
  submitted_at: string;
  submitted_by: string | null;
};

export type Round = {
  id: string;
  number: number;
  state: 'running' | 'completed' | 'failed';
  /** `incomplete`: the round did not finish; the conclusion field is left empty. */
  outcome?: string | null;
  supplier_items: number | null;
  /** The round's result is kept, or its writeback to the work item is over; false while either is under way. */
  settled?: boolean;
};

export type Summary = {
  configured: boolean;
  /** `changed`: the attachments are no longer those the latest round read. `submission_changed`: they are no longer
   * those the submission preparing or waiting read, which will then not start. `unfixed`: what the latest round, ended
   * 不符合, asked to change that is still as it was: attachments not replaced, documents not handed in. */
  materials: {
    count: number; changed?: boolean; submission_changed?: boolean;
    unfixed?: { names: string[]; missing: number } | null;
  } | null;
  submission: Submission | null;
  round: Round | null;
  field_conclusion: string | null;
  /** The colour of the field's current option as Feishu Project keeps it, such as `red-1`. */
  field_conclusion_color?: string | null;
  /** The value in 「PPAP 审核结论」 belongs to earlier files. */
  field_stale?: boolean;
  can_submit: boolean;
  block: { code: string; message: string | null } | null;
  /** The node this control sits in, when PPAP could read it. */
  node?: { id: string; state: 'unreached' | 'in_progress' | 'done' } | null;
  work_item?: { ended: boolean } | null;
  /** Where writing the latest round's result into the work item stands. */
  writeback?: 'done' | 'pending' | 'failed' | null;
  /** One file's audit time in this enterprise (median and 90th percentile seconds), when enough were measured. */
  estimate?: { per_file_seconds: { low: number; high: number } | null } | null;
};

export type Tone = 'normal' | 'muted' | 'warning' | 'danger';
export type Action = { label: string; primary: boolean; disabled: boolean };
export type View = {
  tag: { text: string; color: string; solid: boolean } | null;
  text: string;
  tone: Tone;
  action: Action | null;
  spinning: boolean;
};

/** Words for a reason code, preferring the sentence PPAP sent. */
export type Reason = (code: string | null | undefined, message?: string | null) => string;

export const UNCONFIRMED = '没有确认 PPAP 收到这次提交，请再点一次。';
const SETTLED = new Set(['符合', '待审核', '人工放行']);
const IN_PROGRESS = new Set(['work_item_audit_in_progress', 'submission_preparing']);
// Blocks a later state words better than its reason: work under way, an ended node or work item, no files.
const WORDED_LATER = new Set([...IN_PROGRESS, 'materials_empty', 'node_done', 'work_item_ended']);
// Feishu Project option colours Semi's Tag also has.
const COLORS = new Set(['amber', 'blue', 'cyan', 'green', 'grey', 'indigo', 'light-blue', 'lime', 'orange', 'pink', 'purple', 'red', 'violet', 'yellow']);

/** A Feishu Project option colour (`red-1` light, `red-3` solid) as a Semi tag colour; grey when unknown. */
export function tagColor(color: string | null | undefined): { color: string; solid: boolean } {
  const match = /^([a-z]+(?:-[a-z]+)?)-([13])$/.exec(color ?? '');
  return match && COLORS.has(match[1]) ? { color: match[1], solid: match[2] === '3' } : { color: 'grey', solid: false };
}

/** 「约 5 分钟」 for the files, from the slower end of the measured time; empty without an estimate. */
export function duration(estimate: Summary['estimate'], count: number): string {
  const high = estimate?.per_file_seconds?.high;
  if (typeof high !== 'number' || !Number.isFinite(high) || high < 0 || !(count > 0)) return '';
  const seconds = high * count;
  if (seconds >= 90 * 60) return `约 ${Math.round(seconds / 1800) / 2} 小时`;
  return `约 ${Math.max(1, Math.ceil(seconds / 60))} 分钟`;
}

const line = (text: string, extra: Partial<View> = {}): View => ({ tag: null, text, tone: 'normal', action: null, spinning: false, ...extra });

/** Where things stand, by priority: the first state that holds is the one shown. */
function standing(summary: Summary, reason: Reason): View {
  const { submission, round, materials, block, field_conclusion: conclusion } = summary;
  const code = block?.code ?? null;
  const count = materials?.count ?? 0;
  const tag = conclusion ? { text: conclusion, ...tagColor(summary.field_conclusion_color) } : null;
  const empty = count === 0 || code === 'materials_empty';
  const upload = line('把应交文件上传到「PPAP 资料」，再提交预审。', { tone: 'muted', action: { label: '提交预审', primary: true, disabled: true } });
  const again = (primary: boolean): Action => ({ label: '重新提交预审', primary, disabled: !summary.can_submit });

  if (summary.node?.state === 'done' || code === 'node_done') return line('本节点已完成。', { tag, tone: 'muted' });
  if (summary.work_item?.ended || code === 'work_item_ended') return line('工作项已结束。', { tag, tone: 'muted' });
  if (code && !WORDED_LATER.has(code)) return line(reason(code, block?.message) || '现在不能提交预审，请联系空间管理员。');
  const auditing = () => {
    const about = duration(summary.estimate, count);
    const files = count > 0 ? ` ${count} 份文件` : '';
    return line(`正在审核${files}，${about ? about + '，' : ''}结果会写进「PPAP 审核意见」。`, { tone: 'muted', spinning: true });
  };
  if (submission?.state === 'preparing' || round?.state === 'running' || round?.settled === false
    || (submission?.state === 'accepted' && !round) || (code !== null && IN_PROGRESS.has(code))) return auditing();
  if (submission?.state === 'waiting' && !materials?.submission_changed) return line('已提交，等待空间管理员批准后开始审核。', { tone: 'muted' });
  if (submission?.state === 'blocked') {
    return line(reason(submission.reason_code, submission.reason) || '这次提交没有开始审核，请重新提交预审。', {
      tone: 'danger', action: summary.can_submit ? again(false) : null,
    });
  }
  // The result still being written into the work item is the audit finishing, not a failure.
  if (summary.writeback === 'pending') return auditing();
  if (round?.state === 'failed' || round?.outcome === 'incomplete') {
    return empty ? upload : line('上一轮没有审完，请重新提交预审。', { tone: 'warning', action: again(true) });
  }
  if (materials?.changed || (submission?.state === 'waiting' && materials?.submission_changed) || summary.field_stale) {
    if (empty) return upload;
    const left = materials?.changed ? leftover(materials.unfixed) : '';
    return left
      ? line(`${left}，见「PPAP 审核意见」。`, { tone: 'warning', action: again(false) })
      : line('资料改过，重新提交预审后才能完成本节点。', { tone: 'warning', action: again(true) });
  }
  // A result that could not be written is the admin's to retry; files changed since make it moot (above).
  if (summary.writeback === 'failed') return line('结果还没写进工作项，请联系空间管理员。', { tone: 'muted' });
  if (conclusion === '不符合') {
    const items = round?.supplier_items;
    return line(`需修改${typeof items === 'number' && items > 0 ? ` ${items} 处` : ''}，见「PPAP 审核意见」，改好替换文件后重新提交。`, { tag, action: again(false) });
  }
  if (conclusion && SETTLED.has(conclusion)) return line('可以完成本节点。', { tag });
  if (empty) return upload;
  return line(`将审核「PPAP 资料」里的 ${count} 份文件。`, { action: { label: '提交预审', primary: true, disabled: !summary.can_submit } });
}

/** 「上一轮要改的 2 份文件还没替换、1 份还没补交」, or empty when nothing the last round raised is left as it was. */
function leftover(unfixed: { names: string[]; missing: number } | null | undefined): string {
  const names = unfixed?.names.length ?? 0;
  const missing = unfixed?.missing ?? 0;
  const parts = [names ? `${names} 份文件还没替换` : '', missing ? `${missing} 份还没补交` : ''].filter(Boolean);
  return parts.length ? `上一轮要改的 ${parts.join('、')}` : '';
}

/** What to ask before submitting again: each submission audits and charges every file, and something the last round
 * asked to change is still as it was. Null when there is nothing to ask. */
export function caution({ materials }: Summary): { title: string; content: string; confirmText: string } | null {
  const unfixed = materials?.unfixed;
  if (!unfixed || (!unfixed.names.length && !unfixed.missing)) return null;
  const files = unfixed.names.map(name => `《${name}》`).join('');
  const said = [files ? `${files}还是上一轮的文件` : '', unfixed.missing ? `还有 ${unfixed.missing} 份文件没有补交` : ''].filter(Boolean).join('，');
  const count = materials?.count ?? 0;
  return {
    title: '重新提交预审',
    content: `${said}。重新提交会审核全部 ${count} 份文件并扣点。`,
    confirmText: '仍然提交',
  };
}

/** The control's line. A submission whose receipt never arrived is said so, keeping the action to click again. */
export function view(summary: Summary, { unconfirmed = false, reason }: { unconfirmed?: boolean; reason: Reason }): View {
  const shown = standing(summary, reason);
  if (!unconfirmed) return shown;
  return { ...shown, text: UNCONFIRMED, tone: 'warning', spinning: false, action: shown.action ?? { label: '提交预审', primary: true, disabled: false } };
}

/** Something will change without the person doing anything: the control keeps reading. */
export function moving({ submission, round, writeback }: Summary): boolean {
  return submission?.state === 'preparing' || submission?.state === 'waiting' || round?.state === 'running'
    || round?.settled === false || (submission?.state === 'accepted' && !round) || writeback === 'pending';
}
