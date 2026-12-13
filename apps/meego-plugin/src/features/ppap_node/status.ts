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
  /** The number of items to judge in this round, or null when its opinion was not kept. */
  check_items?: number | null;
  /** The round's result is kept, or its writeback to the work item is over; false while either is under way. */
  settled?: boolean;
};

/** Why Feishu Project did not do something, as PPAP words it. */
export type Why = { code: string; message: string | null };
/** The latest round's hand-in: completing the node the files were submitted from, in the submitter's name. */
export type Handin = { state: 'done' | 'refused' | 'unknown'; reason: Why | null; node: { key: string; name: string } | null };
export type Summary = {
  configured: boolean;
  /** `count`: the files to audit, in the fields bound to a document type. `references`: the files only compared
   * against. `changed`: the files are no longer those the latest round read. `submission_changed`: they are no longer
   * those the submission preparing or waiting read, which will then not start. */
  materials: { count: number; references?: number; changed?: boolean | null; submission_changed?: boolean } | null;
  submission: Submission | null;
  round: Round | null;
  field_conclusion: string | null;
  /** This entry only starts audits. It has no configured action to move the workflow. */
  audit_only?: boolean;
  /** Conclusion of a completed audit on the current materials, independent of the native field. */
  audit_conclusion?: '符合' | '不符合' | '待审核' | null;
  /** Counts of the frozen files actually used by the completed audit. */
  audited_count?: number | null;
  reference_count?: number | null;
  /** The colour of the field's current option as Feishu Project keeps it, such as `red-1`. */
  field_conclusion_color?: string | null;
  /** The value in 「PPAP 审核结论」 belongs to earlier files. */
  field_stale?: boolean;
  evidence_limited?: boolean;
  checking_materials?: boolean;
  has_previous_rejections?: boolean;
  submission_basis?: string;
  audit_points?: number;
  can_submit: boolean;
  block: { code: string; message: string | null } | null;
  /** The node this control sits in, when PPAP could read it. */
  node?: { id: string; state: 'unreached' | 'ongoing' | 'in_progress' | 'done' } | null;
  work_item?: { ended: boolean } | null;
  /** Where writing the latest round's result into the work item stands. */
  writeback?: 'done' | 'pending' | 'failed' | null;
  /** One file's audit time in this enterprise (median and 90th percentile seconds), when enough were measured. */
  estimate?: { per_file_seconds: { low: number; high: number } | null } | null;
  /** The readable round whose items PPAP kept (GET …/items has them), else null. */
  items_round?: string | null;
  /** What the control is here for this person; a server that does not say means submitting. */
  mode?: 'submit' | 'readonly';
  handin?: Handin | null;
  /** The pre-audit passed, its conclusion still stands and the node is not completed: 「提交」 only completes the node. */
  can_complete?: boolean;
  voided?: { cause: 'materials' | 'reopened' } | null;
  return_reason?: string | null;
  pending?: number;
  unaudited_fields?: { name: string; count: number }[];
  checks?: string | null;
  review?: {
    state: 'ongoing' | 'done';
    here: boolean;
    label?: string;
    label_key?: string;
    opinion?: string;
    conclusion?: string;
  } | null;
};

/** One row of a file's group: an item numbered k-n, or a pointer to an item numbered in another file's group. */
export type ItemRow =
  | { kind: 'item'; number: string; location: string; problem: string; fix: string; basis: string }
  | { kind: 'see_also'; number: string; target: string; target_document: string };
export type ItemGroup = { field_name?: string; key: string; kind: 'file' | 'missing'; document: string; file: string | null; count: number; rows: ItemRow[] };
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
export type RoundItems = { state: 'shown' | 'none' | 'unavailable'; round: { id: string; number: number } | null; groups: ItemGroup[] };

export type Tone = 'normal' | 'muted' | 'warning' | 'danger';
/** `reload`: the button reads the standing again instead of submitting. */
export type Action = { label: string; primary: boolean; disabled: boolean; reload?: boolean };
export const SUBMIT = '提交';
const START_AUDIT = '发起审核';
const COMPLETE_NODE = '完成递交';
export const REFRESH = '刷新';
/** The whole round's result as the customer's 「认可状态」 names it. */
export type Items = 'hidden' | 'record' | 'collapsed' | 'expanded';
export type View = {
  tag: { text: string; color: string; solid: boolean; afterReview: boolean } | null;
  text: string;
  tone: Tone;
  action: Action | null;
  completesNode?: true;
  spinning: boolean;
  items: Items;
  /** A single note about the whole submission replaces the repeated count and list. */
  returnNote?: string;

};
/** Words for a reason code, preferring the sentence PPAP sent. */
export type Reason = (code: string | null | undefined, message?: string | null) => string;

export const UNCONFIRMED = '没有确认 PPAP 收到这次提交，请再点一次。';
function reviewNotice({ review, pending }: Summary): string | undefined {
  if (!review) return;
  const stage = review.state === 'done' ? '飞书评审已完成' : '飞书评审进行中' + (pending ? '，预审列出 ' + pending + ' 项待判断' : '');
  return review.label ? stage + '。认可状态为「' + review.label + '」。' : stage + '。';
}

const NOT_READ = '暂时读不到飞书项目，请稍后再点「刷新」。';
const SETTLED = new Set(['符合', '待审核']);
// Blocks a later state words better than its reason: work under way, an ended node or work item, no files.
const WORDED_LATER = new Set(['work_item_audit_in_progress', 'submission_preparing', 'materials_empty', 'node_done', 'work_item_ended']);
// Feishu Project could not be read just now: nothing is known of the node or the conclusion, so nothing is offered but
// reading again.
const UNREADABLE = new Set(['meego_unavailable', 'meego_unreadable', 'node_not_recognized']);
const again: Action = { label: REFRESH, primary: false, disabled: false, reload: true };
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

const line = (text: string, extra: Partial<View> = {}): View =>
  ({ tag: null, text, tone: 'normal', action: null, spinning: false, items: 'hidden', ...extra });

/** Items of the latest round are drawn when PPAP kept them; a round written before that has them in the record only,
 * and points there only when it has items to fix. */
function items(summary: Summary, wanted: 'collapsed' | 'expanded'): Items {
  const { round, writeback } = summary;
  if (summary.items_round) {
    // Without a saved opinion the summary counts raw audit results and has no check_items count.
    const counted = round?.id === summary.items_round && round.settled && round.outcome === 'complete' && round.check_items != null;
    return counted && round.supplier_items === 0 ? 'hidden' : wanted;
  }
  const listed = (round?.supplier_items ?? 0) > 0;
  return listed && round?.state === 'completed' && round.outcome === 'complete' && writeback === 'done' ? 'record' : 'hidden';
}

/** The value of 「PPAP 审核结论」 in its own option colour; none while the field is empty. */
export function tagOf(summary: Summary): View['tag'] {
  if (!summary.field_conclusion) return null;
  const afterReview = Boolean(summary.review);
  return { text: summary.field_conclusion, ...tagColor(summary.field_conclusion_color), afterReview };
}
/** How many items wait for a decision in the latest round. */
const waiting = (summary: Summary) => summary.pending ?? summary.round?.check_items ?? 0;
/** The files are no longer those the latest round's conclusion is about. */
export const filesChanged = ({ audit_only, voided, materials, field_stale }: Summary) =>
  voided?.cause === 'materials' || Boolean(materials?.changed) || (!audit_only && Boolean(field_stale));
const sentence = (text: string) => (/[。！？.!?]$/.test(text) ? text : `${text}。`);

// Why Feishu Project did not complete the node, when PPAP sends a code without its own sentence.
const NOT_COMPLETED: Record<string, string> = {
  required: '表单里还有必填的栏没填',
  conditions: '本节点的流转条件还没满足',
};

/** 「预审已通过，但本节点还没完成：…」: the pre-audit need not run again, the next 「提交」 only completes the node. */
function held(summary: Summary, reason: Reason): string {
  const why = summary.handin?.state === 'refused' ? summary.handin.reason : null;
  if (!why) return `预审已通过，本节点还没完成。点「完成递交」，不会重新审核。`;
  const said = sentence(reason(why.code, why.message) || NOT_COMPLETED[why.code] || '飞书项目没有让本节点完成');
  return `预审已通过，但本节点还没完成：${said}补好后点「完成递交」，不会重新审核。`;
}

/** The state of a hand-in that took place in Feishu Project. */
function handed(summary: Summary): string {
  const visit = reviewNotice(summary);
  if (filesChanged(summary)) {
    if (summary.review?.state === 'done') return visit + '递交后资料已变。';
    return '递交后文件已变，本轮预审已失效。';
  }
  if (visit) return visit;
  const pending = waiting(summary);
  return pending > 0 ? `已递交，有 ${pending} 项待判断。` : '已递交。';
}

function submissionScope(materials: Summary['materials']): string {
  if (!materials?.count) return '';
  const { count, references = 0 } = materials;
  return `将审核 ${count} 份文件${references > 0 ? `，另有 ${references} 份只用来比对` : ''}。`;
}

const syncing = () => line('正在同步审核结果，无需重新提交。', { tone: 'muted', spinning: true });

function auditOnly(summary: Summary, reason: Reason, writable: boolean): View {
  const { submission, round, materials, block, audit_conclusion: conclusion, audited_count, reference_count, writeback, voided } = summary;
  const code = block?.code ?? null;
  const count = materials?.count ?? 0;
  const start: Action | null = writable && summary.can_submit && code !== 'audit_current'
    ? { label: START_AUDIT, primary: true, disabled: false } : null;
  const preparing = submission?.state === 'preparing' || code === 'submission_preparing';
  const waiting = submission?.state === 'waiting' && !materials?.submission_changed;
  const quiet = (text: string, extra: Partial<View> = {}) => line(text, { tone: 'muted', ...extra });

  if (submission?.state === 'blocked') {
    return line(reason(submission.reason_code, submission.reason) || '这次审核未开始。', { tone: 'danger', action: start });
  }
  if (!voided && summary.checking_materials) return quiet('正在核对当前资料。', { spinning: true });
  if (!voided && summary.evidence_limited) return quiet('当前账号无法核对本轮审核所依据的全部资料。', { action: start ?? again });
  if (preparing) return quiet('正在准备审核。', { spinning: true });
  if (waiting) return quiet('审核申请等待空间管理员批准。');
  if (round?.state === 'running' || (submission?.state === 'accepted' && !round) || code === 'work_item_audit_in_progress') {
    const about = duration(summary.estimate, count);
    return quiet(`正在审核${count ? ` ${count} 份文件` : ''}${about ? `，${about}` : ''}。`, { spinning: true });
  }

  const changed = filesChanged(summary) || (submission?.state === 'waiting' && materials?.submission_changed);
  if (changed) return line(start ? '资料已变更，可以发起新审核。' : '资料已变更，之前的审核结果已失效。', { tone: 'warning', action: start });
  if (voided) return line('本轮审核结果已失效。', { tone: 'warning', action: start });
  if (conclusion && round?.state === 'completed' && round.outcome === 'complete') {
    const tag = { text: conclusion, color: { 符合: 'green', 不符合: 'red', 待审核: 'orange' }[conclusion], solid: false, afterReview: false };
    const fixes = round.supplier_items ?? 0;
    const pending = summary.pending ?? 0;
    const parts = [`第 ${round.number} 轮审核已完成`, audited_count == null ? '' : `已审核 ${audited_count} 份文件`,
      reference_count ? `${reference_count} 份仅用于比对` : '', fixes ? `需修改 ${fixes} 处` : '', pending ? `有 ${pending} 项待判断` : ''];
    const written = writeback === 'pending' ? '正在将结果写入飞书。' : writeback === 'failed' ? '结果未写入飞书，请联系空间管理员。' : '';
    return line(`${parts.filter(Boolean).join('，')}。${written}`, {
      tag, spinning: writeback === 'pending', tone: writeback === 'failed' ? 'warning' : 'normal',
      items: summary.items_round === round.id && round.supplier_items !== 0 ? 'expanded' : 'hidden',
      action: pending > 0 && !summary.checks ? again : null,
    });
  }

  if (code && UNREADABLE.has(code)) return line(reason(code, block?.message) || NOT_READ, { tone: 'warning', action: again });
  if (round?.settled === false && round.state === 'completed') return quiet('正在整理审核结果。', { spinning: true });
  if (round?.state === 'failed' || round?.outcome === 'incomplete') {
    return line(`第 ${round.number} 轮未审完。`, { tone: 'warning', action: start });
  }
  if (writeback === 'pending') return syncing();
  if (writeback === 'failed') return line('结果未写入飞书，请联系空间管理员。', { tone: 'warning' });
  if (code === 'audit_current') return quiet('当前资料已审核，暂时读不到审核结论。', { action: again });
  if (code === 'node_done') return quiet('本节点已完成。');
  if (code === 'work_item_ended') return quiet('工作项已结束。');
  if (code === 'node_not_started') return quiet('本节点还没开始。');
  if (!start && code && code !== 'materials_empty') return quiet(reason(code, block?.message) || '当前无法发起审核。');
  if (!count) return quiet(writable ? '没有可审核的文件。请在表单的附件栏上传文件。' : '没有可审核的文件。');
  return start ? line(submissionScope(materials), { action: start }) : quiet('当前资料还没有审核结果。');
}

/** Where things stand in the node the files are submitted from, by priority: the first state that holds is shown. */
function standing(summary: Summary, reason: Reason): View {
  const { submission, round, materials, block, field_conclusion: conclusion, handin, voided } = summary;
  const code = block?.code ?? null;
  const count = materials?.count ?? 0;
  const tag = tagOf(summary);
  const empty = count === 0 || code === 'materials_empty';
  const submit = (primary: boolean): Action => ({ label: SUBMIT, primary, disabled: !summary.can_submit });
  const upload = line('表单里还没有要审核的文件，上传后再点「提交」。', { tone: 'muted', action: { label: SUBMIT, primary: true, disabled: true } });

  if (summary.checking_materials) return line('正在核对当前资料。', { spinning: true });
  if (summary.evidence_limited) {
    const notice = '当前账号无法核对历史意见所依据的全部资料。';
    const available = summary.can_submit && submission?.state !== 'preparing' && !(submission?.state === 'waiting' && !materials?.submission_changed);
    if (available) return line('无法核对原件的历史意见已隐藏。', { action: submit(true) });
    if (submission?.state === 'waiting') return line(`${notice}已提交的资料正在等待批准。`);
    if (submission?.state === 'preparing') return line(`${notice}已提交的资料正在准备审核。`);
    return line(notice, { action: again });
  }

  const earlier = () => items(summary, 'collapsed');
  // Without the node's state, a hand-in that still stands says as much.
  if (summary.node?.state === 'done' || code === 'node_done' || (!summary.node && handin?.state === 'done' && !voided)) {
    // A node completed without any round handed nothing in through PPAP.
    if (!round) return line('本节点已完成。', { tag, tone: 'muted' });
    return line(handed(summary), { tag: filesChanged(summary) ? null : tag, tone: 'muted', items: earlier() });
  }
  if (summary.work_item?.ended || code === 'work_item_ended') return line('工作项已结束。', { tag, tone: 'muted', items: earlier() });
  if (code && UNREADABLE.has(code)) return line(reason(code, block?.message) || NOT_READ, { tone: 'warning', action: again });
  if (code && !WORDED_LATER.has(code)) return line(reason(code, block?.message) || '现在不能提交，请联系空间管理员。');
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
  const returnNote = voided?.cause === 'reopened' ? summary.return_reason ?? undefined : undefined;
  if (submission?.state === 'blocked') {
    return line(reason(submission.reason_code, submission.reason) || '这次提交没有开始审核，请重新提交。', {
      returnNote, tone: 'danger', action: summary.can_submit ? submit(false) : null, items: earlier(),
    });
  }
  if (summary.writeback === 'pending') return syncing();
  if (round?.state === 'failed' || round?.outcome === 'incomplete') {
    return empty ? upload : line(`第 ${round.number} 轮没有审完，请重新提交。`, { tone: 'warning', action: submit(true) });
  }
  if (voided?.cause === 'reopened') {
    return line('递交节点已重新打开，请更新资料后提交。', { returnNote, tone: 'warning', action: submit(true), items: earlier() });
  }
  if (filesChanged(summary) || (submission?.state === 'waiting' && materials?.submission_changed)) {
    return empty ? upload : line('文件改过，请重新提交，通过后才能递交。', { tone: 'warning', action: submit(true), items: earlier() });
  }
  // The node's completion was asked for and Feishu Project has not said what became of it: read again shortly.
  if (handin?.state === 'unknown') {
    // PPAP will not ask again by itself here: the person may, and the click only completes the node.
    if (summary.can_complete) {
      return line(`预审已通过，没有确认本节点是否已完成。可以再点「完成递交」，不会重新审核。`,
        { tag, tone: 'warning', completesNode: true, action: { label: COMPLETE_NODE, primary: true, disabled: false } });
    }
    return line('预审已通过，正在完成本节点。', { tag, tone: 'muted', spinning: true });
  }
  // A result that could not be written is the admin's to retry; files changed since make it moot (above).
  if (summary.writeback === 'failed') return line('结果还没写进工作项，请联系空间管理员。', { tone: 'muted' });
  if (conclusion === '不符合') {
    const n = round?.supplier_items;
    const some = typeof n === 'number' && n > 0;
    const drawn = some ? items(summary, 'expanded') : 'hidden';
    const pending = waiting(summary);
    const then = pending > 0 ? `，另有 ${pending} 项待判断。` : '，';
    // A conclusion a person set matches no round's items: no round is named.
    const text = some && round
      ? `第 ${round.number} 轮需修改 ${n} 处${then}改好后在对应的栏里换上新文件，再点「提交」。`
      : `结论为不符合，原因见评论和「PPAP 审核意见」${then}改好后再点「提交」。`;
    return line(text, { tag, action: submit(false), items: drawn });
  }
  if (conclusion && SETTLED.has(conclusion)) {
    if (handin?.state === 'refused' && handin.reason?.code === 'permission') {
      return line(`预审已通过。上次递交因权限不足未完成，请有权限的人在飞书节点点「完成」，无需重新审核。`, { tag });
    }
    if (summary.can_complete) return line(held(summary, reason), { tag, completesNode: true, action: { label: COMPLETE_NODE, primary: true, disabled: false } });
    const pending = waiting(summary);
    return line(`预审已通过，可以完成本节点。${pending > 0 ? `有 ${pending} 项待判断。` : ''}`, { tag });
  }
  if (empty) return upload;
  // A round written with no conclusion (the field lacks its option, or a person cleared it): its items stay in view.
  return line(submissionScope(materials), { action: submit(true), items: round ? earlier() : 'hidden' });
}

/** The control's line. A submission whose receipt never arrived is said so, keeping the action to click again. */
export function view(summary: Summary, { unconfirmed = false, reason }: { unconfirmed?: boolean; reason: Reason }): View {
  const shown = summary.audit_only ? auditOnly(summary, reason, true) : standing(summary, reason);
  if (!unconfirmed) {
    if (shown.action && !shown.action.disabled && !shown.action.reload && !shown.completesNode && summary.audit_points) {
      const scope = submissionScope(summary.materials);
      const quote = `${scope}受理时最多计 ${summary.audit_points} 点。`;
      return { ...shown, text: shown.text === scope ? quote : shown.text + quote };
    }
    return shown;
  }
  const action = summary.audit_only ? { label: '重试审核申请', primary: true, disabled: false }
    : shown.action && !shown.action.reload ? shown.action : { label: SUBMIT, primary: true, disabled: false };
  const text = summary.audit_only ? '暂未确认是否收到审核申请。重试会先核对此次申请。' : UNCONFIRMED;
  return { ...shown, text, tone: 'warning', spinning: false, action };
}

export function glance(summary: Summary, reason: Reason): View {
  if (summary.audit_only) return auditOnly(summary, reason, false);
  const { submission, round, block, field_conclusion: conclusion, handin, voided, review } = summary;
  const code = block?.code ?? null;
  const quiet = (text: string, extra: Partial<View> = {}) => line(text, { tone: 'muted', ...extra });
  if (summary.checking_materials) return quiet('正在核对当前资料。', { spinning: true });
  if (summary.evidence_limited) return quiet('当前账号无法核对历史意见所依据的全部资料。', { action: again });
  if (review && !voided) {
    const changed = filesChanged(summary);
    if (!changed || review.state === 'done') {
      const notice = reviewNotice(summary)!;
      return changed ? quiet(notice + '递交后资料已变。') : quiet(notice, { tag: tagOf(summary) });
    }
  }
  if (summary.work_item?.ended || code === 'work_item_ended') return quiet('工作项已结束。', { tag: tagOf(summary) });
  if (code && UNREADABLE.has(code)) return line(reason(code, block?.message) || NOT_READ, { tone: 'warning', action: again });
  // PPAP's sentence for a node not started speaks to whoever uploads and submits there. Here nobody does: the node is
  // said not to have started, then where the round stands, as in any other node.
  if (code === 'node_not_started') {
    const stands = glance({ ...summary, block: null }, reason);
    return { ...stands, text: `本节点还没开始。${round || submission ? stands.text : ''}` };
  }
  if (code && !WORDED_LATER.has(code)) return quiet(reason(code, block?.message) || '现在看不到预审的情况，请联系空间管理员。');
  const busy = submission?.state === 'preparing' || submission?.state === 'accepted' && !round || round?.state === 'running'
    || round?.settled === false;
  if (busy) return quiet(round && round.state === 'running' ? `第 ${round.number} 轮正在审核。` : '正在审核。', { spinning: true });
  if (summary.writeback === 'pending') return syncing();
  if (!round) return quiet(submission?.state === 'waiting' ? '已提交，等待空间管理员批准后开始审核。' : '还没有提交过。');
  const k = `第 ${round.number} 轮`;
  if (round.state === 'failed' || round.outcome === 'incomplete') return quiet(`${k}没有审完，等待重新提交。`);
  if (voided?.cause === 'reopened') return quiet(`${k}：递交节点被退回，等待重新提交。`);
  const done = handin?.state === 'done';
  if (filesChanged(summary)) return quiet(done ? `${k}：递交后文件已变，本轮预审已失效。` : `${k}：文件改过，等待重新提交。`);
  const tag = tagOf(summary);
  const n = round.supplier_items ?? 0;
  const m = waiting(summary);
  const counts = [n > 0 ? `需修改 ${n} 处` : '', m > 0 ? `有 ${m} 项待判断` : ''].filter(Boolean).join('，');
  const stage = done ? '已递交，等评审节点的负责人确认。'
    : conclusion === '不符合' ? '预审没过。'
      : conclusion && SETTLED.has(conclusion) ? '预审已通过，递交节点还没完成。' : '';
  return quiet(`${k}${counts ? `${counts}。` : stage ? '：' : '已审完。'}${stage}`, { tag });
}

/** Something will change without the person doing anything: the control keeps reading. */
export function moving(summary: Summary): boolean {
  const { submission, round, writeback, handin, evidence_limited, checking_materials } = summary;
  if (evidence_limited) return Boolean(checking_materials) || submission?.state === 'preparing' || submission?.state === 'waiting';
  return submission?.state === 'preparing' || submission?.state === 'waiting' || round?.state === 'running'
    || round?.settled === false || (submission?.state === 'accepted' && !round) || writeback === 'pending'
    || (!summary.audit_only && handin?.state === 'unknown');
}
