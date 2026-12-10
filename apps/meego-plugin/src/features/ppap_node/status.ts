// The work item's PPAP standing as the server states it (GET …/summary). The card only words it; it never decides
// whether a submission may be made. Kept free of runtime imports so node tests can load it.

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
  conclusion: string | null;
  supplier_items: number | null;
  customer_items: number | null;
  finished_at: string | null;
  /** The round's result is stored, or its writeback to the work item is over; false while either is still under way. */
  settled?: boolean;
};

export type Summary = {
  configured: boolean;
  /** `changed`: the attachments are no longer those the latest accepted round read. `submission_changed`: they are no
   * longer those the submission under way read, which is then not accepted. */
  materials: { count: number; changed?: boolean; submission_changed?: boolean } | null;
  submission: Submission | null;
  round: Round | null;
  field_conclusion: string | null;
  /** The value in 「PPAP 审核结论」 belongs to earlier files, not to the current ones. */
  field_stale?: boolean;
  can_submit: boolean;
  block: { code: string; message: string | null } | null;
};

export const RELEASED = '人工放行';

/** The latest conclusion: the SQE's release in the field stands for the finished round, unless the field still holds
 * a value for earlier files. A running round has none yet; a finished one whose result is still being put together
 * shows none until it is final, since its first figures may still change. */
export function shownConclusion({ round, field_conclusion, field_stale }: Summary): string | null {
  if (!round || round.state === 'running' || round.settled === false) return null;
  return !field_stale && field_conclusion === RELEASED ? RELEASED : round.conclusion;
}

/** The finished round's counts, once they are final. */
export function shownCounts({ round }: Summary): string {
  if (round?.state !== 'completed' || round.settled === false || round.supplier_items === null || round.customer_items === null) return '';
  return `需修改 ${round.supplier_items} 处 · 需客户判断 ${round.customer_items} 处`;
}

/** A submission made after the latest round is under way: it carries the files as they are now. */
const inFlight = ({ submission }: Summary) => submission?.state === 'preparing' || submission?.state === 'waiting';

/** The latest round's conclusion is about files that have since been replaced, also while a newer submission is under way. */
export const outdated = (summary: Summary) => Boolean(summary.materials?.changed);

/** What the person should know beyond the state: files changed since the last audit (to submit again, unless a
 * submission made since is under way; the conclusion shown is then still the earlier files'), a field that is not
 * about them. */
export function notes(summary: Summary): string[] {
  const replaced = outdated(summary);
  const pending = inFlight(summary);
  const resubmit = pending && Boolean(summary.materials?.submission_changed);
  return [
    resubmit && '资料在提交后有改动，这次提交不会被受理，请重新提交预审。',
    replaced && !pending && '资料在上次预审后有改动，请重新提交预审。',
    replaced && pending && shownConclusion(summary) !== null && '显示的是资料改动前那一轮的结论。',
    summary.field_stale && '「PPAP 审核结论」里还是上一版资料的结果。',
  ].filter((note): note is string => Boolean(note));
}

export type Tone = 'progress' | 'waiting' | 'blocked' | 'done' | 'idle';

/** One line of where things stand. A submission not yet accepted is newer than the latest round. */
export function stateLine({ submission, round }: Summary, reason: (submission: Submission) => string): { text: string; tone: Tone } {
  if (submission?.state === 'preparing') return { text: '准备中：正在读取资料并核对', tone: 'progress' };
  if (submission?.state === 'waiting') return { text: '等待空间管理员批准', tone: 'waiting' };
  if (submission?.state === 'blocked') {
    const why = reason(submission);
    return { text: why ? `未受理：${why}` : '未受理', tone: 'blocked' };
  }
  if (round?.state === 'running') return { text: '审核中', tone: 'progress' };
  if (round?.state === 'completed') return round.settled === false ? { text: '审核完成，正在整理意见表', tone: 'progress' } : { text: '已完成', tone: 'done' };
  if (round?.state === 'failed') return { text: '审核没有完成，可以重新提交', tone: 'blocked' };
  if (submission?.state === 'accepted') return { text: '已受理，即将开始审核', tone: 'progress' };
  return { text: '还没有提交预审', tone: 'idle' };
}

/** Something will change without the person doing anything: the card keeps reading. */
export function moving(summary: Summary): boolean {
  const { submission, round } = summary;
  return inFlight(summary) || round?.state === 'running' || round?.settled === false
    || (submission?.state === 'accepted' && !round);
}
