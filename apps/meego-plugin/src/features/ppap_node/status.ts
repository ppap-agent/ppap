// The work item's PPAP standing as the server states it (GET …/summary?node_id=), worded as one line: the value of
// 「PPAP 审核结论」, one sentence and at most one action, and whether the round's items are drawn below it. The control
// never decides whether a submission may be made; the conclusion is only ever the field's. Kept free of runtime imports
// so node tests can load it.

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
  /** What SQE checks at approval in this round; null when the round's opinion was not kept. */
  check_items?: number | null;
  /** The round's result is kept, or its writeback to the work item is over; false while either is under way. */
  settled?: boolean;
};

export type Summary = {
  configured: boolean;
  /** `changed`: the attachments are no longer those the latest round read. `submission_changed`: they are no longer
   * those the submission preparing or waiting read, which will then not start. */
  materials: { count: number; changed?: boolean; submission_changed?: boolean } | null;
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
  /** The document types the space expects for this work item type, in the customer's order. */
  required_documents?: string[];
  /** The round whose items PPAP kept and wrote into the work item (GET …/items has them), else null. */
  items_round?: string | null;
};

/** One row of a file's group: an item numbered k-n, or a pointer to an item numbered in another file's group. */
export type ItemRow =
  | { kind: 'item'; number: string; location: string; problem: string; fix: string; basis: string }
  | { kind: 'see_also'; number: string; target: string; target_document: string };
export type ItemGroup = { key: string; kind: 'file' | 'missing'; document: string; file: string | null; count: number; rows: ItemRow[] };
type SeeAlso = Extract<ItemRow, { kind: 'see_also' }>;
/** A group's row as the control draws it: its items, then its 「另见」 as one line. */
export type ShownRow = Extract<ItemRow, { kind: 'item' }> | { kind: 'see_also'; number: string; line: string };

/** 「1-21～1-25、1-32」: three or more numbers in a row as a span. */
function spans(numbers: string[]): string {
  const value = (number: string) => Number(number.slice(number.lastIndexOf('-') + 1));
  const parts: string[] = [];
  let start = 0;
  numbers.forEach((number, index) => {
    if (index + 1 < numbers.length && value(numbers[index + 1]) === value(number) + 1) return;
    const run = numbers.slice(start, index + 1);
    parts.push(...(run.length >= 3 ? [`${run[0]}～${run[run.length - 1]}`] : run));
    start = index + 1;
  });
  return parts.join('、');
}

/** A group's 「另见」 as one line, each group pointed to once after its numbers, as the record writes it:
 * 「另见 1-21～1-25（潜在过程失效模式及后果分析）、1-123（控制计划）」. */
export function seeAlsoLine(rows: SeeAlso[]): string {
  const targets = new Map<string, SeeAlso[]>();
  for (const row of rows) targets.set(row.target, [...(targets.get(row.target) ?? []), row]);
  return `另见 ${[...targets.values()].map(same => `${spans(same.map(row => row.number))}（${same[0].target_document}）`).join('、')}`;
}

/** A group's items, then its 「另见」 as one line at the group's end. */
export function shownRows(group: ItemGroup): ShownRow[] {
  const items = group.rows.filter((row): row is Extract<ItemRow, { kind: 'item' }> => row.kind === 'item');
  const seen = group.rows.filter((row): row is SeeAlso => row.kind === 'see_also');
  return seen.length ? [...items, { kind: 'see_also', number: seen[0].number, line: seeAlsoLine(seen) }] : items;
}
/** GET …/items: the round's items as written into 「PPAP 审核意见」. */
export type RoundItems = { state: 'shown' | 'none'; round: { id: string; number: number } | null; groups: ItemGroup[] };

export type Tone = 'normal' | 'muted' | 'warning' | 'danger';
export type Action = { label: string; primary: boolean; disabled: boolean };
/** hidden: no items, nothing said of them. record: the round's items were not kept, 「PPAP 审核意见」 has them.
 * collapsed / expanded: GET …/items is drawn, its groups closed or open at first. */
export type Items = 'hidden' | 'record' | 'collapsed' | 'expanded';
export type View = {
  tag: { text: string; color: string; solid: boolean } | null;
  text: string;
  tone: Tone;
  action: Action | null;
  spinning: boolean;
  items: Items;
};
/** Words for a reason code, preferring the sentence PPAP sent. */
export type Reason = (code: string | null | undefined, message?: string | null) => string;

export const UNCONFIRMED = '没有确认 PPAP 收到这次提交，请再点一次。';
const SETTLED = new Set(['符合', '待审核', '人工放行']);
// Blocks a later state words better than its reason: work under way, an ended node or work item, no files.
const WORDED_LATER = new Set(['work_item_audit_in_progress', 'submission_preparing', 'materials_empty', 'node_done', 'work_item_ended']);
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

const line = (text: string, extra: Partial<View> = {}): View => ({ tag: null, text, tone: 'normal', action: null, spinning: false, items: 'hidden', ...extra });

/** Items of the latest round are drawn when PPAP kept them; a round written before that has them in the record only,
 * and points there only when it has items to fix. */
function items(summary: Summary, wanted: 'collapsed' | 'expanded'): Items {
  if (summary.items_round) return wanted;
  const { round, writeback } = summary;
  const listed = (round?.supplier_items ?? 0) > 0;
  return listed && round?.state === 'completed' && round.outcome === 'complete' && writeback === 'done' ? 'record' : 'hidden';
}

/** Where things stand, by priority: the first state that holds is the one shown. */
function standing(summary: Summary, reason: Reason): View {
  const { submission, round, materials, block, field_conclusion: conclusion } = summary;
  const code = block?.code ?? null;
  const count = materials?.count ?? 0;
  const tag = conclusion ? { text: conclusion, ...tagColor(summary.field_conclusion_color) } : null;
  const empty = count === 0 || code === 'materials_empty';
  const upload = line('把应交文件上传到「PPAP 资料」，再提交预审。', { tone: 'muted', action: { label: '提交预审', primary: true, disabled: true } });
  const again = (primary: boolean): Action => ({ label: '重新提交预审', primary, disabled: !summary.can_submit });

  const earlier = () => items(summary, 'collapsed');
  if (summary.node?.state === 'done' || code === 'node_done') return line('本节点已完成。', { tag, tone: 'muted', items: earlier() });
  if (summary.work_item?.ended || code === 'work_item_ended') return line('工作项已结束。', { tag, tone: 'muted', items: earlier() });
  if (code && !WORDED_LATER.has(code)) return line(reason(code, block?.message) || '现在不能提交预审，请联系空间管理员。');
  const auditing = () => {
    const about = duration(summary.estimate, count);
    const files = count > 0 ? ` ${count} 份文件` : '';
    return line(`正在审核${files}，${about ? about + '，' : ''}结果出来后列在这里。`, { tone: 'muted', spinning: true });
  };
  // Before PPAP knows whether the space admin must approve it, a submission is not yet an audit: saying so would read as
  // going backwards when it then waits for approval.
  if (submission?.state === 'preparing' || code === 'submission_preparing') {
    return line(`已提交，正在准备审核${count > 0 ? ` ${count} 份文件` : ''}。`, { tone: 'muted', spinning: true });
  }
  if (round?.state === 'running' || round?.settled === false
    || (submission?.state === 'accepted' && !round) || code === 'work_item_audit_in_progress') return auditing();
  if (submission?.state === 'waiting' && !materials?.submission_changed) return line('已提交，等待空间管理员批准后开始审核。', { tone: 'muted', items: earlier() });
  if (submission?.state === 'blocked') {
    return line(reason(submission.reason_code, submission.reason) || '这次提交没有开始审核，请重新提交预审。', {
      tone: 'danger', action: summary.can_submit ? again(false) : null, items: earlier(),
    });
  }
  // The result still being written into the work item is the audit finishing, not a failure.
  if (summary.writeback === 'pending') return auditing();
  if (round?.state === 'failed' || round?.outcome === 'incomplete') {
    return empty ? upload : line(`第 ${round.number} 轮没有审完，请重新提交预审。`, { tone: 'warning', action: again(true) });
  }
  if (materials?.changed || (submission?.state === 'waiting' && materials?.submission_changed) || summary.field_stale) {
    return empty ? upload : line('资料改过，重新提交预审后才能完成本节点。', { tone: 'warning', action: again(true), items: earlier() });
  }
  // A result that could not be written is the admin's to retry; files changed since make it moot (above).
  if (summary.writeback === 'failed') return line('结果还没写进工作项，请联系空间管理员。', { tone: 'muted' });
  if (conclusion === '不符合') {
    const n = round?.supplier_items;
    const some = typeof n === 'number' && n > 0;
    const drawn = some ? items(summary, 'expanded') : 'hidden';
    // A conclusion a person set matches no round's items: no round is named.
    const text = some && round
      ? `第 ${round.number} 轮需修改 ${n} 处，改好后更新「PPAP 资料」，再提交预审。`
      : '结论为不符合，原因见评论和「PPAP 审核意见」，改好后更新「PPAP 资料」，再提交预审。';
    return line(text, { tag, action: again(false), items: drawn });
  }
  if (conclusion && SETTLED.has(conclusion)) {
    const checks = round?.check_items;
    const more = conclusion === '待审核' && typeof checks === 'number' && checks > 0 ? `另有 ${checks} 项由 SQE 在审批时核对。` : '';
    const released = conclusion === '人工放行' && (round?.supplier_items ?? 0) > 0;
    return line(`可以完成本节点。${more}`, { tag, items: released ? earlier() : 'hidden' });
  }
  if (empty) return upload;
  const files = `将审核「PPAP 资料」里的 ${count} 份文件。`;
  // A round written with no conclusion (the field lacks its option, or a person cleared it): its items stay in view.
  if (round) return line(files, { action: again(true), items: earlier() });
  return line(files, { action: { label: '提交预审', primary: true, disabled: !summary.can_submit } });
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
