import type { Input } from '../../shared/channel';

export type Submission = {
  request_id: string;
  state: 'preparing' | 'accepted' | 'blocked';
  reason: string | null;
};

export type Round = {
  id: string;
  number: number;
  state: 'running' | 'completed' | 'failed';
  /** `incomplete`: the round did not finish; there is no audit conclusion. */
  outcome?: string | null;
  supplier_items: number | null;
  missing_items?: number | null;
  /** The round's result is kept, or its writeback to the work item is over; false while either is under way. */
  settled?: boolean;
};

export type SavedFile = {
  source_key?: string;
  /** Omitted for ordinary entries. Null means the round cannot be attributed to an individual copy. */
  in_round?: boolean | null;
  field_name: string;
  name: string;
  display_name?: string;
  reference: boolean;
  purpose?: string;
  max_points?: number;
  result?: { conclusion: string; rating?: string; ng?: number; pending?: number };
  report_id?: string;
  report_state?: 'pending' | 'failed' | 'unavailable';
};
export const identifiableInRound = (file: SavedFile) => file.in_round !== false && file.in_round !== null;

export type Summary = {
  node_id: string | null;
  available_nodes: { node_id: string; name: string }[];
  report_available?: boolean;
  report_pending?: boolean;
  bundle_available?: boolean;
  file_counts?: { passed: number; conditional: number; failed: number; pending: number; incomplete: number };
  /** Files to audit and files to compare. */
  materials: { entries?: SavedFile[]; count: number; references?: number; changed?: boolean | null } | null;
  submission: Submission | null;
  round: Round | null;
  audit_conclusion?: '符合' | '不符合' | '尚有未确定项' | null;
  /** Counts of frozen files used in the audit. */
  audited_count?: number | null;
  reference_count?: number | null;
  evidence_limited?: boolean;
  checking_materials?: boolean;
  submission_basis: string;
  audit_points?: number;
  charged_points?: number | null;
  can_submit: boolean;
  block: { code: string; message: string | null } | null;
  work_item?: { ended: boolean } | null;
  writeback?: 'done' | 'pending' | 'recovering' | 'partial' | 'configuration' | 'partial_failed' | 'failed' | null;
  estimate?: { per_file_seconds: { low: number; high: number } | null } | null;
  items_round?: string | null;
  voided?: { cause: 'materials' } | null;
  pending?: number;
  customer_pending?: number;
  rule_pending?: number;
  technical_pending?: number;
  unaudited_fields?: { name: string; count: number }[];
  standard: string | null;
  watch_field_keys: string[];
};

export type PendingSubmissions = Map<Summary['node_id'], Input<'submit'>>;

/** A confirmed receipt or refusal can settle only the request it answers. */
export function settle(pending: PendingSubmissions, node: Summary['node_id'], command: Input<'submit'>) {
  return pending.get(node) === command && pending.delete(node);
}

export function reconcile(pending: PendingSubmissions, summary: Summary) {
  const command = pending.get(summary.node_id);
  if (command && (command.expected_basis !== summary.submission_basis || command.request_id === summary.submission?.request_id)) {
    pending.delete(summary.node_id);
  }
}

/** Who can end an undecided check: the customer for this part, the rule owner for every file written that way, PPAP. */
export const checkLabels = { customer: '待客户裁决', rule: '规则待澄清', technical: '技术原因未完成' } as const;
export type CheckCategory = keyof typeof checkLabels;

/** One row of a file's group: an item numbered k-n, or a pointer to an item numbered in another file's group. */
export type ItemRow =
  | { kind: 'check'; number: string; location: string; check: string; category?: CheckCategory }
  | { kind: 'item'; number: string; location: string; problem: string; fix: string; basis: string }
  | { kind: 'see_also'; number: string; target: string; target_document: string };
export type ItemGroup = { source_key?: string; field_name?: string; key: string; kind: 'file' | 'missing' | 'check'; document: string; file: string | null; count: number; rows: ItemRow[] };
export type Opinion = Exclude<ItemRow, { kind: 'see_also' }>;

export const groupId = (group: ItemGroup, index: number) => (group.kind === 'check' ? 'checks-' : 'fixes-') + index;

/** Match only an identified original in this round. Names and display order are not identities. */
export function fileLinks(groups: ItemGroup[], checks: ItemGroup[]) {
  const links = new Map<string, { id: string; label: string }[]>();
  for (const section of [groups, checks]) {
    section.forEach((group, index) => {
      if (!group.source_key || group.kind === 'missing') return;
      const label = group.kind === 'check' ? `核对 ${group.count} 项` : group.count ? `整改 ${group.count} 处` : '关联意见';
      const items = links.get(group.source_key) ?? [];
      items.push({ id: groupId(group, index), label });
      links.set(group.source_key, items);
    });
  }
  return links;
}

/** Keep the target for each number, including consecutive numbers in the same document. */
export function groupRows(group: ItemGroup) {
  const items: Opinion[] = [];
  const references = new Map<string, { document: string; numbers: string[] }>();
  for (const row of group.rows) {
    if (row.kind !== 'see_also') {
      items.push(row);
      continue;
    }
    const target = references.get(row.target) ?? { document: row.target_document, numbers: [] };
    target.numbers.push(row.number);
    references.set(row.target, target);
  }
  return { items, references };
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
export type Destination = 'fixes' | 'missing' | 'checks' | CheckCategory;
type Phrase = { target?: Destination; text: string | string[]; emphasis: 'note' | 'scope' | 'decision' | 'meta' | 'title' };
export type View = {
  phrases?: Phrase[];
  ratings?: string[];
  charge?: string;
  tag: { text: string; color: 'green' | 'red' | 'orange' } | null;
  text: string;
  tone: Tone;
  action: Action | null;
  spinning: boolean;
  showItems: boolean;
};

const again: Action = { label: REFRESH, primary: false, reload: true };
const conclusionColors = { 符合: 'green', 不符合: 'red', 尚有未确定项: 'orange' } as const;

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
function running({ round, submission, voided }: Summary): boolean {
  return round?.state === 'running' || (!round && !voided && submission?.state === 'accepted');
}

function submissionScope(materials: Summary['materials']): string {
  if (!materials?.count) return '';
  const { count, references = 0 } = materials;
  return `将审核 ${count} 份文件${references > 0 ? `，另有 ${references} 份仅比对` : ''}。`;
}

function describe(shown: View, ...phrases: Phrase[]): View {
  const text = phrases.map(part => Array.isArray(part.text) ? part.text.join(' · ') : part.text).join('');
  return { ...shown, text: text + (shown.charge ?? ''), phrases: phrases.filter(part => part.text.length) };
}

const delivery: Record<NonNullable<Summary['writeback']>, string> = {
  done: '',
  pending: '正在将结果写入飞书。',
  recovering: '正在自动恢复写回，无需为此重新送审。',
  partial: '部分结果已写入飞书，其余正在自动恢复，无需为此重新送审。',
  configuration: '结果写回已暂停，请空间管理员恢复本轮原有的字段绑定。',
  partial_failed: '部分结果已写入飞书，请空间管理员检查其余字段和写入权限。',
  failed: '结果未写入飞书，请空间管理员检查结果字段和写入权限。',
};
const workItemEnded = ({ work_item, block }: Summary) => work_item?.ended || block?.code === 'work_item_ended';

function ratings(counts: Summary['file_counts']) {
  if (!counts) return;
  return [
    counts.passed ? `通过 ${counts.passed} 份` : '',
    counts.conditional ? `有条件通过 ${counts.conditional} 份` : '',
    counts.failed ? `不通过 ${counts.failed} 份` : '',
    counts.pending ? `待判断 ${counts.pending} 份` : '',
    counts.incomplete ? `未取得完整结果 ${counts.incomplete} 份` : '',
  ].filter(Boolean);
}

function auditStatus(summary: Summary, reports: Reports): View {
  const { submission, round, materials, block, audit_conclusion: conclusion, audited_count, reference_count, writeback } = summary;
  const code = block?.code ?? null;
  const count = materials?.count ?? 0;
  const ended = workItemEnded(summary);
  const start: Action | null = !ended && summary.can_submit && summary.submission_basis && count > 0 && code !== 'audit_current'
    ? { label: '发起审核', primary: true } : null;
  const preparing = submission?.state === 'preparing' || code === 'submission_preparing';
  const quiet = (text: string, extra: Partial<View> = {}) => line(text, { tone: 'muted', ...extra });

  if (ended && (filesChanged(summary) || submission?.state === 'blocked')) return quiet('工作项已结束。');
  if (submission?.state === 'blocked' && !code) {
    return line(submission.reason || '这次审核未开始。', { tone: 'danger', action: start });
  }
  if (summary.checking_materials && !summary.voided) return quiet('正在核对当前资料。', { spinning: true });
  if (summary.evidence_limited && !summary.voided) return quiet('当前账号无法核对本轮审核所依据的全部资料。', { action: start ?? again });
  if (preparing) return quiet('正在准备审核。', { spinning: true });
  const paid = summary.charged_points;
  const compared = reference_count ? `${reference_count} 份仅用于比对` : reference_count === 0 && materials?.references ? '本轮未使用比对资料' : '';
  const payment = paid == null ? '' : paid === 0 ? '本轮未扣点' : `本轮已扣 ${paid.toLocaleString('zh-CN')} 点`;
  const receipt = (text: string, extra: Partial<View>, audited = '') =>
    describe(line('', extra), { text, emphasis: 'note' }, { text: [audited, compared, payment].filter(Boolean), emphasis: 'meta' });
  if (running(summary)) {
    if (filesChanged(summary)) return quiet('资料已变更，上一轮结束后可重新审核。', { spinning: true });
    const active = audited_count ?? count;
    const about = duration(summary.estimate, active);
    return receipt(`正在审核${active ? ` ${active} 份文件` : ''}${about ? `，${about}` : ''}。`, { spinning: true, tone: 'muted' });
  }

  const changed = filesChanged(summary);
  if (changed && !start && block?.message) return line('资料已变更，之前的审核结果已失效。' + block.message, { tone: 'warning' });
  if (changed) return line(start ? '资料已变更，可以发起新审核。' : '资料已变更，之前的审核结果已失效。', { tone: 'warning', action: start });
  const written = writeback ? delivery[writeback] : '';
  const needsAdmin = writeback === 'failed' || writeback === 'partial_failed' || writeback === 'configuration';
  const incomplete = round?.outcome === 'incomplete' && round.id === summary.items_round;
  if (round?.state === 'completed' && (incomplete || (conclusion && round.outcome === 'complete'))) {
    const tag = !incomplete && conclusion ? { text: conclusion, color: conclusionColors[conclusion] } : null;
    const missing = round.missing_items ?? 0;
    const fixes = (round.supplier_items ?? 0) - missing;
    // A server from before the rule category sends no such count.
    const { customer_pending: customer, rule_pending: rule = 0, technical_pending: technical } = summary;
    const categorized = customer != null && technical != null;
    const customerOnly = conclusion === '尚有未确定项' && !incomplete && !summary.file_counts?.incomplete && round.supplier_items === 0 && !missing && customer && !rule && technical === 0
      && (summary.pending == null || summary.pending === customer);
    const context = [incomplete ? '' : `第 ${round.number} 轮`,
      audited_count == null ? '' : `${incomplete ? '送审' : '已检查'} ${audited_count} 份文件`, compared, payment];
    const report = !incomplete && reports !== 'none' && summary.report_pending && !summary.report_available
      ? (summary.node_id ? '正在生成本节点报告。' : '正在生成整包报告。') : '';
    const detailsUnavailable = (fixes > 0 || missing > 0 || !!summary.pending || !!customer || !!rule || !!technical) && summary.items_round !== round.id;
    const details = detailsUnavailable ? '暂时无法读取审核明细，请刷新。' : '';
    return describe(line('', {
      tag, ratings: ratings(summary.file_counts),
      spinning: writeback === 'pending', tone: incomplete || needsAdmin ? 'warning' : 'normal',
      showItems: summary.items_round === round.id,
      action: incomplete ? start : detailsUnavailable ? again : null,
    }),
    { text: incomplete ? `第 ${round.number} 轮未审完。暂无${summary.node_id ? '本节点' : '整包'}结论。` : '', emphasis: 'title' },
    { text: fixes ? (round.missing_items == null ? `整改意见 ${fixes} 项` : `需修改 ${fixes} 处`) : '', emphasis: 'decision', target: 'fixes' },
    { text: missing ? `需补交 ${missing} 份` : '', emphasis: 'decision', target: 'missing' },
    { text: categorized && customer ? `${checkLabels.customer} ${customer} 项` : '', emphasis: 'decision', target: 'customer' },
    { text: customerOnly ? '本轮无需整改' : '', emphasis: 'decision' },
    { text: categorized && rule ? `${checkLabels.rule} ${rule} 项` : '', emphasis: 'decision', target: 'rule' },
    { text: categorized && technical ? `${checkLabels.technical} ${technical} 项` : '', emphasis: 'decision', target: 'technical' },
    { text: !categorized && summary.pending ? `核对项 ${summary.pending} 项` : '', emphasis: 'decision', target: 'checks' },
    { text: context.filter(Boolean), emphasis: 'meta' },
    { text: written + details + report, emphasis: 'note' });
  }

  const submitted = audited_count == null ? '' : `送审 ${audited_count} 份文件`;
  if (round?.settled === false && round.state === 'completed') return receipt('正在整理审核结果。', { spinning: true, tone: 'muted' }, submitted);
  if (round?.state === 'failed' || round?.outcome === 'incomplete') {
    return receipt(`第 ${round.number} 轮未审完。${written}`, { tone: 'warning', action: start }, submitted);
  }
  if (writeback === 'pending') return receipt('正在同步审核结果，无需重新提交。', { spinning: true, tone: 'muted' }, submitted);
  if (written) return receipt(written, { tone: needsAdmin ? 'warning' : 'muted' }, submitted);
  if (code === 'audit_current') return quiet('当前资料已审核，暂时读不到审核结论。', { action: again });
  if (ended) return quiet('工作项已结束。');
  if (!start && code && code !== 'materials_empty') return quiet(block?.message || '当前无法发起审核。');
  if (!count) return quiet('没有可审核的文件。请在表单的附件栏上传文件。');
  return start ? line('', { action: start }) : quiet('当前资料还没有审核结果。');
}

export type Reports = 'none' | 'package' | 'all';

export function view(summary: Summary, { unconfirmed = false, reports = 'package' }: { unconfirmed?: boolean; reports?: Reports } = {}): View {
  // The host may have replaced a file while a previous conclusion or receipt is still on screen.
  if (summary.block?.code === 'audit_fields_unavailable') {
    return line(summary.block.message || '暂时读不到飞书项目，请稍后刷新。', { tone: 'warning', action: again });
  }
  if (summary.block?.code === 'unsupported_attachment_format') {
    return line(summary.block.message || '附件格式不支持，请核对原件。');
  }
  const shown = unconfirmed && !workItemEnded(summary)
    ? line('暂未确认提交结果。重试会先核对记录，查不到时才会再次提交。', {
        tone: 'warning', action: { label: '重试提交', primary: true },
      })
    : auditStatus(summary, reports);
  if (shown.action && !shown.action.reload) {
    const cost = summary.audit_points;
    const sameScope = shown.showItems && summary.audited_count === summary.materials?.count
      && (summary.reference_count ?? 0) === (summary.materials?.references ?? 0)
      && !summary.materials?.entries?.some(file => !identifiableInRound(file));
    const label = sameScope ? '按本轮范围重审' : shown.showItems || summary.charged_points != null ? '重新送审时' : '受理时';
    const charge = cost == null ? undefined : `${label}最多扣除企业余额 ${cost.toLocaleString('zh-CN')} 点。`;
    return describe({ ...shown, charge }, ...shown.phrases ?? [{ text: shown.text, emphasis: 'note' as const }],
      { text: sameScope ? '' : submissionScope(summary.materials), emphasis: 'scope' });
  }
  return shown;
}

/** Poll when work is still in progress. */
export function moving(summary: Summary, reports: Reports = 'package'): boolean {
  const { submission, round, writeback, checking_materials, evidence_limited, voided } = summary;
  if (submission?.state === 'preparing' || summary.block?.code === 'submission_preparing' || (checking_materials && !voided)) return true;
  if (evidence_limited && !voided) return false;
  return summary.block?.code === 'audit_in_progress' || running(summary) || round?.settled === false || writeback === 'pending'
    || (reports !== 'none' && !!summary.report_pending && !summary.report_available)
    || (reports === 'all' && !!summary.materials?.entries?.some(file => identifiableInRound(file) && file.report_state === 'pending'));
}
