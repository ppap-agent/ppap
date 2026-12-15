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
  /** `incomplete`: the round did not finish; there is no audit conclusion. */
  outcome?: string | null;
  supplier_items: number | null;
  /** The number of items to judge in this round, or null when its opinion was not kept. */
  check_items?: number | null;
  /** The round's result is kept, or its writeback to the work item is over; false while either is under way. */
  settled?: boolean;
};

export type SavedFile = { field_name: string; name: string; reference: boolean };
export type Summary = {
  annual?: boolean;
  required_missing?: string[];
  completion?: { state: 'blocked' | 'eligible' | 'unknown' | 'unchanged'; message: string } | null;
  report_available?: boolean;
  report_pending?: boolean;
  can_review?: boolean;
  review_revision?: number;
  watch_fields?: { key: string; type: string }[];
  /** Files to audit and files to compare. The change flags refer to the round and to the waiting submission. */
  materials: { entries?: SavedFile[]; count: number; references?: number; changed?: boolean | null; submission_changed?: boolean } | null;
  submission: Submission | null;
  round: Round | null;
  audit_conclusion?: '符合' | '不符合' | '待审核' | null;
  /** Counts of frozen files used in the audit. */
  audited_count?: number | null;
  reference_count?: number | null;
  evidence_limited?: boolean;
  checking_materials?: boolean;
  submission_basis: string;
  audit_points?: number;
  can_submit: boolean;
  block: { code: string; message: string | null } | null;
  work_item?: { ended: boolean } | null;
  writeback?: 'done' | 'pending' | 'failed' | null;
  estimate?: { per_file_seconds: { low: number; high: number } | null } | null;
  items_round?: string | null;
  voided?: { cause: 'materials' } | null;
  pending?: number;
  unaudited_fields?: { name: string; count: number }[];
  standard: string | null;
  watch_field_keys: string[];
};

/** One row of a file's group: an item numbered k-n, or a pointer to an item numbered in another file's group. */
export type ItemRow =
  | { kind: 'check'; number: string; location: string; check: string }
  | { kind: 'item'; number: string; location: string; problem: string; fix: string; basis: string }
  | { kind: 'see_also'; number: string; target: string; target_document: string };
export type ItemGroup = { field_name?: string; key: string; kind: 'file' | 'missing' | 'check'; document: string; file: string | null; count: number; rows: ItemRow[] };
type SeeAlso = Extract<ItemRow, { kind: 'see_also' }>;
/** A group's row as the control draws it: its items, then its 「另见」 as one line. */
export type ShownRow = Exclude<ItemRow, SeeAlso> | { kind: 'see_also'; number: string; line: string };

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
  const items = group.rows.filter((row): row is Exclude<ItemRow, SeeAlso> => row.kind !== 'see_also');
  const seen = group.rows.filter((row): row is SeeAlso => row.kind === 'see_also');
  return seen.length ? [...items, { kind: 'see_also', number: seen[0].number, line: seeAlsoLine(seen) }] : items;
}
/** Only one round of authorized detail, including any changes to the native checks field. */
export type RoundItems = { state: 'shown' | 'none' | 'unavailable'; round: { id: string; number: number } | null; groups: ItemGroup[];
  checks_state: 'none' | 'shown' | 'native' | 'unavailable';
  checks?: string;
  check_groups?: ItemGroup[];
};

export type Tone = 'normal' | 'muted' | 'warning' | 'danger';
export type Action = { label: string; primary: boolean; reload?: boolean };
export const REFRESH = '刷新';
type Phrase = { text: string; emphasis?: 'cost' | 'note' | 'scope' | 'decision' | 'meta' };
export type View = {
  phrases?: Phrase[];
  tag: { text: string; color: 'green' | 'red' | 'orange' } | null;
  text: string;
  tone: Tone;
  action: Action | null;
  spinning: boolean;
  showItems: boolean;
};

export type Reason = (code: string | null | undefined, message?: string | null) => string;

const again: Action = { label: REFRESH, primary: false, reload: true };
const UNREADABLE = new Set(['meego_unavailable', 'meego_unreadable']);
const conclusionColors = { 符合: 'green', 不符合: 'red', 待审核: 'orange' } as const;

/** 「约 5 分钟」 for the files, from the slower end of the measured time; empty without an estimate. */
export function duration(estimate: Summary['estimate'], count: number): string {
  const high = estimate?.per_file_seconds?.high;
  if (typeof high !== 'number' || !Number.isFinite(high) || high < 0 || !(count > 0)) return '';
  const seconds = high * count;
  if (seconds >= 90 * 60) return `约 ${Math.round(seconds / 1800) / 2} 小时`;
  return `约 ${Math.max(1, Math.ceil(seconds / 60))} 分钟`;
}

const line = (text: string, extra: Partial<View> = {}): View =>
  ({ tag: null, text, tone: 'normal', action: null, spinning: false, showItems: false, ...extra });

/** The current attachments do not match the round. */
export const filesChanged = ({ voided, materials }: Summary) =>
  voided?.cause === 'materials' || Boolean(materials?.changed);

// A replaced file can hide the old round while its accepted receipt remains visible.
function running({ round, block, submission, voided }: Summary): boolean {
  return round?.state === 'running' || block?.code === 'work_item_audit_in_progress'
    || (!round && !voided && submission?.state === 'accepted');
}

function submissionScope(materials: Summary['materials']): string {
  if (!materials?.count) return '';
  const { count, references = 0 } = materials;
  return `将审核 ${count} 份文件${references > 0 ? `，另有 ${references} 份只用来比对` : ''}。`;
}

function describe(shown: View, ...phrases: Phrase[]): View {
  return { ...shown, text: phrases.map(part => part.text).join(''), phrases: phrases.filter(part => part.text) };
}

const syncing = () => line('正在同步审核结果，无需重新提交。', { tone: 'muted', spinning: true });
const workItemEnded = ({ work_item, block }: Summary) => work_item?.ended || block?.code === 'work_item_ended';

function auditStatus(summary: Summary, reason: Reason): View {
  const { submission, round, materials, block, audit_conclusion: conclusion, audited_count, reference_count, writeback } = summary;
  const code = block?.code ?? null;
  const count = materials?.count ?? 0;
  const ended = workItemEnded(summary);
  const start: Action | null = !ended && summary.can_submit && summary.submission_basis && count > 0 && code !== 'audit_current'
    ? { label: '发起审核', primary: true } : null;
  const preparing = submission?.state === 'preparing' || code === 'submission_preparing';
  const waiting = submission?.state === 'waiting' && !materials?.submission_changed;
  const quiet = (text: string, extra: Partial<View> = {}) => line(text, { tone: 'muted', ...extra });

  if (code && UNREADABLE.has(code)) return line(reason(code, block?.message) || '暂时读不到飞书项目，请稍后刷新。', { tone: 'warning', action: again });
  if (ended && (filesChanged(summary) || submission?.state === 'blocked')) return quiet('工作项已结束。');
  if (submission?.state === 'blocked' && !code) {
    return line(reason(submission.reason_code, submission.reason) || '这次审核未开始。', { tone: 'danger', action: start });
  }
  if (summary.checking_materials && !summary.voided) return quiet('正在核对当前资料。', { spinning: true });
  if (summary.evidence_limited && !summary.voided) return quiet('当前账号无法核对本轮审核所依据的全部资料。', { action: start ?? again });
  if (preparing) return quiet('正在准备审核。', { spinning: true });
  if (waiting && code === 'meego_contract_inactive' && block?.message) return quiet(block.message);
  if (waiting && summary.annual) return line('费用依据已变化，请确认后重新发起。', { tone: 'warning', action: start });
  if (waiting) return quiet('审核申请等待空间管理员批准。');
  if (running(summary)) {
    if (filesChanged(summary)) return quiet('资料已变更，上一轮结束后可重新审核。', { spinning: true });
    const about = duration(summary.estimate, count);
    return quiet(`正在审核${count ? ` ${count} 份文件` : ''}${about ? `，${about}` : ''}。`, { spinning: true });
  }

  const changed = filesChanged(summary) || (submission?.state === 'waiting' && materials?.submission_changed);
  if (changed && !start && block?.message) return line(block.message, { tone: 'warning' });
  if (changed) return line(start ? '资料已变更，可以发起新审核。' : '资料已变更，之前的审核结果已失效。', { tone: 'warning', action: start });
  if (conclusion && round?.state === 'completed' && round.outcome === 'complete') {
    const tag = { text: conclusion, color: conclusionColors[conclusion] };
    const fixes = round.supplier_items ?? 0;
    const pending = summary.pending ?? 0;
    const context = [`第 ${round.number} 轮`, audited_count == null ? '' : `已检查 ${audited_count} 份文件`,
      reference_count ? `${reference_count} 份仅用于比对` : ''];
    const decision = [fixes ? `需修改 ${fixes} 处` : '', pending ? `${pending} 项需人工判断` : ''];
    const written = writeback === 'pending' ? '正在将结果写入飞书。' : writeback === 'failed' ? '结果未写入飞书，请联系空间管理员。' : '';
    const report = summary.report_pending ? '正在生成整包报告。' : '';
    const detailsUnavailable = (fixes > 0 || pending > 0) && summary.items_round !== round.id;
    const details = detailsUnavailable ? '暂时无法读取审核明细，请刷新。' : '';
    return describe(line('', {
      tag, spinning: writeback === 'pending', tone: writeback === 'failed' ? 'warning' : 'normal',
      showItems: summary.items_round === round.id,
      action: detailsUnavailable ? again : null,
    }), { text: decision.filter(Boolean).join(' · '), emphasis: 'decision' },
    { text: context.filter(Boolean).join(' · '), emphasis: 'meta' },
    { text: written + details + report, emphasis: 'note' });
  }

  if (round?.settled === false && round.state === 'completed') return quiet('正在整理审核结果。', { spinning: true });
  if (round?.state === 'failed' || round?.outcome === 'incomplete') {
    return line(`第 ${round.number} 轮未审完。`, { tone: 'warning', action: start });
  }
  if (writeback === 'pending') return syncing();
  if (writeback === 'failed') return line('结果未写入飞书，请联系空间管理员。', { tone: 'warning' });
  if (code === 'audit_current') return quiet('当前资料已审核，暂时读不到审核结论。', { action: again });
  if (ended) return quiet('工作项已结束。');
  if (!start && code && code !== 'materials_empty') return quiet(reason(code, block?.message) || '当前无法发起审核。');
  if (!count) return quiet('没有可审核的文件。请在表单的附件栏上传文件。');
  return start ? line(submissionScope(materials), { action: start }) : quiet('当前资料还没有审核结果。');
}

export function view(summary: Summary, { unconfirmed = false, reason }: { unconfirmed?: boolean; reason: Reason }): View {
  // The host may have replaced a file while a previous conclusion or receipt is still on screen.
  if (summary.block?.code === 'unsupported_attachment_format') {
    return line(reason(summary.block.code, summary.block.message) || '附件格式不支持，请核对原件。');
  }
  if ((!summary.audit_conclusion || filesChanged(summary)) && !moving(summary) && !workItemEnded(summary)) {
    const code = summary.block?.code;
    if (code === 'node_input_unknown' || code === 'basis_unavailable')
      return line(reason(code, summary.block?.message) || '暂时无法确认本节点的审核资料。', { tone: 'warning', action: again });
    if (summary.required_missing?.length)
      return line('请在节点表单补齐必填项并保存。', { tone: 'warning', action: again });
  }
  const shown = unconfirmed && !workItemEnded(summary)
    ? line('暂未确认是否收到审核申请。重试会先核对记录，查不到时会重新发送同一申请。', {
        tone: 'warning', action: { label: '重试审核申请', primary: true },
      })
    : auditStatus(summary, reason);
  if (shown.action && !shown.action.reload) {
    const scope = submissionScope(summary.materials);
    const outside = !summary.evidence_limited && !summary.checking_materials
      ? summary.unaudited_fields?.reduce((total, field) => total + field.count, 0) : 0;
    const cost = summary.audit_points;
    return describe(shown, { text: shown.text === scope ? '' : shown.text, emphasis: 'note' },
      { text: scope, emphasis: 'scope' },
      { text: outside ? `${outside} 份附件未纳入审核。` : '', emphasis: 'scope' },
      { text: summary.annual ? '年度总包已覆盖，不扣点。' : cost == null ? '' : `受理时最多计 ${cost} 点。`, emphasis: 'cost' });
  }
  return shown;
}

/** Poll when work is still in progress. */
export function moving(summary: Summary): boolean {
  const { submission, round, writeback, checking_materials, evidence_limited, materials, voided } = summary;
  const pending = submission?.state === 'preparing' ||
    (submission?.state === 'waiting' && !materials?.submission_changed && !summary.annual && summary.block?.code !== 'meego_contract_inactive');
  if (pending || (checking_materials && !voided)) return true;
  if (evidence_limited) return Boolean(voided && summary.block?.code === 'work_item_audit_in_progress');
  return running(summary) || round?.settled === false || writeback === 'pending' || summary.report_pending === true;
}
