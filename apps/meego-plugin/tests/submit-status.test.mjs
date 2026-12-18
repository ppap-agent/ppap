import assert from 'node:assert/strict';
import { test } from 'node:test';
import { duration, moving, groupRows, fileLinks, reconcile, settle, view } from '../src/features/ppap_node/status.ts';

const round = { id: 'r', number: 2, state: 'completed', outcome: 'complete', supplier_items: 3, missing_items: 0, settled: true };
const submission = (state, extra = {}) => ({ request_id: 'q', state, reason: null, ...extra });
const summary = extra => ({
  materials: { count: 3 }, submission: null, round: null, submission_basis: 'selection',
  can_submit: true, block: null, ...extra,
});

test('a late answer settles only its original node and cannot dismiss another attempt', () => {
  const first = { request_id: 'a', expected_basis: 'selection' };
  const second = { request_id: 'b', expected_basis: 'other' };
  const pending = new Map([['supplier', first], ['trial', second]]);
  reconcile(pending, summary({ node_id: 'trial', submission_basis: 'other' }));
  assert.equal(pending.get('supplier'), first);
  assert.ok(settle(pending, 'supplier', first));
  assert.equal(pending.has('supplier'), false);
  assert.equal(pending.get('trial'), second);
  const newer = { request_id: 'c', expected_basis: 'selection' };
  pending.set('supplier', newer);
  assert.equal(settle(pending, 'supplier', first), false);
  assert.equal(pending.get('supplier'), newer);
});

test('retry uses the original request until a receipt is known or the quoted materials change', () => {
  const command = { request_id: 'q', expected_basis: 'selection' };
  for (const result of [{ submission: submission('blocked') }, { submission: submission('accepted') }, { submission_basis: 'changed' }]) {
    const pending = new Map([['trial', command]]);
    reconcile(pending, summary({ node_id: 'trial', submission: submission('accepted', { request_id: 'previous' }) }));
    assert.deepEqual(pending.get('trial'), command);
    reconcile(pending, summary({ node_id: 'trial', ...result }));
    assert.equal(pending.has('trial'), false);
  }
});

test('a submission shows the scope and maximum charge before submission', () => {
  const ready = summary({ materials: { count: 3, references: 1 }, audit_points: 1500 });
  assert.equal(view(ready).action.label, '发起审核');
  assert.match(view(ready).text, /审核\s*3\s*份.*1\s*份.*比对/);
  assert.match(view(ready).text, /最多.*企业.*1,?500\s*点/);
  assert.equal(view({ ...ready, submission_basis: '' }).action, null);
  const ended = { ...ready, work_item: { ended: true } };
  assert.equal(view(ended).action, null);
});

test('a submission shows preparation and audit progress', () => {
  const estimate = { per_file_seconds: { low: 60, high: 100 } };
  assert.equal(duration(null, 3), '');
  assert.equal(duration(estimate, 3), '约 5 分钟');
  assert.equal(duration(estimate, 0), '');
  assert.equal(duration({ per_file_seconds: { low: 1200, high: 1800 } }, 4), '约 2 小时');
  for (const [phase, text] of [
    ['preparing', '正在准备审核。'],
    ['accepted', '正在审核 3 份文件，约 5 分钟。'],
  ]) {
    const value = summary({ estimate, submission: submission(phase), can_submit: false });
    assert.equal(view(value).text, text);
    assert.equal(view(value).action, null);
    assert.equal(moving(value), true);
  }
});

test('only the selected scope controls progress, polling and the next submission', () => {
  const nodes = [{ node_id: 'supplier', name: '递交' }, { node_id: 'trial', name: '试装' }];
  const supplier = summary({ available_nodes: nodes, node_id: 'supplier', can_submit: false, block: { code: 'submission_preparing' } });
  const trial = summary({ available_nodes: nodes, node_id: 'trial', materials: { count: 1, references: 1 }, audit_points: 500 });
  assert.equal(view(supplier).action, null);
  assert.equal(moving(supplier), true);
  assert.equal(view(trial).action?.label, '发起审核');
  assert.match(view(trial).text, /500\s*点/);
  assert.equal(moving(trial), false);
});

test('only a recorded debit is shown, separately from any next submission', () => {
  const active = summary({
    round: { ...round, state: 'running' }, can_submit: false,
    materials: { count: 4, references: 2 }, audited_count: 2, reference_count: 0,
    charged_points: 1000, audit_points: 2000, estimate: { per_file_seconds: { high: 60 } },
  });
  assert.match(view(active).text, /正在审核 2 份.*约 2 分钟.*未使用比对资料.*已扣 1,?000 点/);
  assert.doesNotMatch(view(active).text, /2,?000|4 份/);
  const reviewed = { ...active, round, audit_conclusion: '不符合', items_round: 'r' };
  assert.match(view(reviewed).text, /已检查 2 份.*已扣 1,?000 点/);
  assert.match(view({ ...reviewed, charged_points: 0 }).text, /未扣点/);
  for (const change of [{ charged_points: undefined }, { evidence_limited: true }, { voided: { cause: 'materials' } }]) {
    assert.doesNotMatch(view({ ...reviewed, ...change }).text, /已扣|未扣/);
  }
  const retry = view({ ...reviewed, round: { ...round, outcome: 'incomplete' }, can_submit: true });
  assert.match(retry.text, /送审 2 份.*已扣 1,?000 点.*将审核 4 份.*最多.*2,?000 点/);
});

test('a blocked submission keeps its reason and quotes the current scope only when retry is available', () => {
  const rejected = summary({
    submission: submission('blocked', { reason: '附件无法打开。' }),
    materials: { count: 3, references: 1 }, audit_points: 1500,
  });
  assert.equal(moving(rejected), false);
  const retry = view(rejected);
  assert.ok(retry.action && !retry.action.reload);
  assert.match(retry.text, /附件无法打开/);
  assert.match(retry.text, /审核\s*3\s*份/);
  assert.match(retry.text, /1\s*份.*比对/);
  assert.match(retry.text, /最多.*1,?500\s*点/);

  const unavailable = view({ ...rejected, can_submit: false });
  assert.equal(unavailable.action, null);
  assert.match(unavailable.text, /附件无法打开/);
  assert.doesNotMatch(unavailable.text, /3\s*份|1\s*份|1,?500\s*点/);
});

test('an unknown receipt offers to check and retry that submission', () => {
  const result = view(summary({}), { unconfirmed: true });
  assert.equal(result.action.label, '重试提交');
  assert.match(result.text, /暂未确认.*先核对/);
});

test('the current round uses frozen counts and distinguishes finding, check and writeback states', () => {
  const audited = summary({
    audit_conclusion: '不符合', round, items_round: round.id, pending: 2, audited_count: 2, reference_count: 1,
    can_submit: false, block: { code: 'audit_current', message: null },
  });
  const result = view(audited);
  assert.equal(result.tag?.text, '不符合');
  for (const fact of [/2 份文件/, /1 份仅用于比对/, /需修改 3 处/, /核对项 2 项/]) assert.match(result.text, fact);
  assert.equal(result.action, null);
  assert.equal(result.showItems, true);
  assert.equal(view({ ...audited, items_round: 'another-round' }).showItems, false);
  assert.equal(view({ ...audited, items_round: null }).action.reload, true);
  const writing = { ...audited, writeback: 'pending' };
  assert.match(view(writing).text, /正在将结果写入飞书/);
  assert.equal(moving(writing), true);
  const unsynced = { ...audited, writeback: 'failed' };
  assert.equal(view(unsynced).tag?.text, '不符合');
  assert.match(view(unsynced).text, /未写入飞书/);
  assert.equal(moving(unsynced), false);
  assert.equal(view({ ...audited, round: { ...round, supplier_items: 0 } }).showItems, true);
});

test('delivery recovery does not invalidate the audit or ask for another submission', () => {
  const audited = summary({ round, items_round: 'r', audit_conclusion: '不符合', can_submit: false });
  for (const writeback of ['recovering', 'partial', 'configuration', 'partial_failed', 'failed']) {
    const state = { ...audited, writeback };
    const result = view(state);
    assert.equal(result.tag?.text, '不符合');
    assert.equal(result.showItems, true);
    assert.equal(result.action, null);
    assert.equal(moving(state), false);
    if (writeback.startsWith('partial')) assert.match(result.text, /部分.*已写入/);
    if (['recovering', 'partial'].includes(writeback)) {
      assert.match(result.text, /自动恢复.*无需.*重新送审/);
      assert.doesNotMatch(result.text, /管理员/);
    } else {
      assert.match(result.text, /管理员/);
      assert.doesNotMatch(result.text, /自动恢复/);
    }
  }
});

test('replacement and loss of evidence hide the result while preserving applicable recovery', () => {
  const old = summary({ audit_conclusion: '不符合', round, items_round: round.id, audit_points: 1500 });
  for (const change of [{ materials: { count: 3, changed: true } }, { voided: { cause: 'materials' } }]) {
    const value = { ...old, ...change };
    const result = view(value);
    assert.equal(result.tag, null);
    assert.equal(result.showItems, false);
    assert.match(result.text, /资料已变更.*最多.*1,?500\s*点/);
    assert.equal(result.action.label, '发起审核');
    assert.equal(moving(value), false);
  }
  const replaced = { ...old, evidence_limited: true, round: null, submission: submission('accepted'), voided: { cause: 'materials' } };
  assert.equal(view(replaced).action?.label, '发起审核');
  assert.equal(view(replaced).showItems, false);
  assert.equal(moving(replaced), false);
  const running = { ...replaced, can_submit: false, block: { code: 'audit_in_progress' } };
  assert.equal(view(running).action, null);
  assert.match(view(running).text, /资料已变更/);
  assert.doesNotMatch(view(running).text, /正在审核/);
  assert.equal(moving(running), true);
  const ended = { ...replaced, can_submit: false, block: { code: 'work_item_ended' } };
  assert.equal(view(ended, { unconfirmed: true }).action, null);
  assert.match(view(ended).text, /已结束/);
  const limited = { ...old, evidence_limited: true, can_submit: false, round: null, submission: submission('accepted') };
  assert.equal(view(limited).tag, null);
  assert.equal(view(limited).showItems, false);
  assert.equal(view(limited).action.reload, true);
  assert.equal(moving(limited), false);
  assert.equal(moving({ ...limited, checking_materials: true }), true);
});

test('an incomplete round offers an authorized retry without a conclusion', () => {
  const failed = view(summary({ round: { ...round, outcome: 'incomplete' }, audit_points: 1500 }));
  assert.match(failed.text, /未审完.*最多.*1,?500\s*点/);
  assert.equal(failed.tag, null);
  assert.equal(failed.showItems, false);
  assert.equal(failed.action.label, '发起审核');
});

test('only an authorized result sheet exposes partial findings and a retry quote together', () => {
  const partial = summary({
    round: { ...round, outcome: 'incomplete' }, items_round: 'r', audit_points: 1500,
    file_counts: { passed: 0, conditional: 1, failed: 0, pending: 1, incomplete: 1 },
    customer_pending: 2, technical_pending: 1, pending: 3,
  });
  const shown = view(partial);
  assert.equal(shown.tag, null);
  assert.equal(shown.showItems, true);
  assert.ok(shown.action?.primary);
  assert.match(shown.text, /未审完.*客户.*2 项.*技术.*1 项.*最多.*1,?500\s*点/);
  for (const change of [{ items_round: 'earlier' }, { checking_materials: true }, { evidence_limited: true }, { voided: { cause: 'materials' } }]) {
    const hidden = view({ ...partial, ...change });
    assert.equal(hidden.showItems, false);
    assert.doesNotMatch(hidden.text, /技术|客户/);
  }
});

test("each cross-reference keeps its own target and number", () => {
  const see = (number, target, target_document) => ({ kind: 'see_also', number, target, target_document });
  const item = { kind: 'item', number: '1-40', location: 'B5', problem: '缺编号', fix: '写明编号。', basis: '《清单》第 1 条' };
  const rows = [item, ...['1-18', '1-19', '1-20', '1-21', '1-22', '1-29'].map(number => see(number, 'g5', '潜在过程失效模式及后果分析')), see('1-121', 'g8', '过程特殊特性清单 · SCL.xlsx'), see('1-122', 'g8', '过程特殊特性清单 · SCL.xlsx')];
  const shown = groupRows({ key: 'g9', kind: 'file', document: '过程特殊特性清单', file: 'SCL-2.xlsx', count: 1, rows });
  assert.deepEqual(shown.items, [item]);
  assert.deepEqual([...shown.references], [
    ['g5', { document: '潜在过程失效模式及后果分析', numbers: ['1-18', '1-19', '1-20', '1-21', '1-22', '1-29'] }],
    ['g8', { document: '过程特殊特性清单 · SCL.xlsx', numbers: ['1-121', '1-122'] }],
  ]);
});

test('out-of-scope attachments do not block submission or change the quote', () => {
  const ready = summary({ audit_points: 1500 });
  const withOtherFiles = view({ ...ready, unaudited_fields: [{ name: '其他证明', count: 7 }] });
  assert.ok(withOtherFiles.action?.primary);
  assert.equal(withOtherFiles.charge, view(ready).charge);
  assert.match(withOtherFiles.text, /审核\s*3\s*份/);
});

test('an unreadable selection shows only the supplied guidance and offers refresh even after an unknown receipt', () => {
  const blocked = summary({
    can_submit: false, block: { code: 'audit_fields_unavailable', message: '暂时无法读取。请联系管理员。' },
    unaudited_fields: [{ name: '其他证明', count: 7 }], audit_points: 1500,
    round, audit_conclusion: '符合', items_round: round.id,
  });
  for (const unconfirmed of [false, true]) {
    const output = view(blocked, { unconfirmed });
    assert.equal(output.text, blocked.block.message);
    assert.ok(output.action?.reload);
    assert.equal(output.tag, null);
    assert.equal(output.showItems, false);
  }
});

test('separate confirmed corrections and missing files from customer checks and technical issues', () => {
  const receipt = summary({
    round: { ...round, outcome: 'incomplete', supplier_items: 108, missing_items: 6 },
    items_round: 'r', pending: 620, customer_pending: 619, technical_pending: 1,
  });
  const result = view(receipt);
  assert.match(result.text, /需修改 102 处.*补交 6 份.*待客户裁决 619 项.*技术原因未完成 1 项/);
  const old = view({ ...receipt, round: { ...receipt.round, missing_items: null }, customer_pending: undefined, technical_pending: undefined });
  assert.match(old.text, /整改意见 108 项.*核对项 620 项/);
  assert.doesNotMatch(old.text, /判断|裁决|需修改|补交/);
});

test('wording the rule owner settles is counted apart from what the customer decides for this part', () => {
  const audited = summary({
    round: { ...round, supplier_items: 0 }, items_round: 'r', audit_conclusion: '尚有未确定项',
    customer_pending: 5, rule_pending: 103, technical_pending: 30, pending: 138, can_submit: false,
  });
  assert.match(view(audited).text, /待客户裁决 5 项.*规则待澄清 103 项.*技术原因未完成 30 项/);
  // Nothing for the customer to decide: the reader is not told to.
  const none = view({ ...audited, customer_pending: 0, pending: 133 });
  assert.match(none.text, /规则待澄清 103 项/);
  assert.doesNotMatch(none.text, /客户裁决/);
  // A server from before the category sends no such count: nothing is called a rule question.
  assert.doesNotMatch(view({ ...audited, rule_pending: undefined, pending: 35 }).text, /规则待澄清/);
});

test('a finished round with open decisions is distinct from an audit in progress', () => {
  const audited = summary({
    round: { ...round, supplier_items: 0 }, items_round: 'r', audit_conclusion: '尚有未确定项',
    customer_pending: 5, technical_pending: 0, pending: 5, can_submit: false,
    file_counts: { passed: 0, conditional: 0, failed: 0, pending: 3, incomplete: 0 },
  });
  const shown = view(audited);
  assert.equal(shown.tag?.text, audited.audit_conclusion);
  assert.match(shown.text, /客户裁决 5 项/);
  assert.match(shown.text, /无需整改/);
  for (const change of [
    { technical_pending: 1, pending: 6 }, { technical_pending: undefined }, { pending: 6 }, { audit_conclusion: '不符合' },
    { round }, { round: { ...audited.round, supplier_items: null } },
    { round: { ...audited.round, outcome: 'incomplete' } },
  ]) assert.doesNotMatch(view({ ...audited, ...change }).text, /无需整改/);
  assert.match(shown.ratings.join(' '), /待判断 3 份/);
  assert.equal(shown.action, null);
  assert.equal(moving(audited), false);
});

test('single PDF generation keeps only an entry serving single PDFs active', () => {
  const audited = summary({
    round, items_round: 'r', audit_conclusion: '不符合', report_available: true,
    materials: { count: 1, entries: [{ report_state: 'pending' }] },
  });
  assert.equal(moving(audited, 'all'), true);
  for (const in_round of [null, false]) {
    const ignored = { ...audited, materials: { count: 1, entries: [{ in_round, report_state: 'pending' }] } };
    assert.equal(moving(ignored, 'all'), false);
  }
  for (const reports of ['none', 'package']) {
    assert.equal(moving(audited, reports), false);
    assert.doesNotMatch(view(audited, { reports }).text, /生成/);
  }
  const generating = { ...audited, report_available: false, report_pending: true };
  assert.equal(moving(generating, 'none'), false);
  assert.doesNotMatch(view(generating, { reports: 'none' }).text, /生成/);
  assert.equal(moving(generating, 'package'), true);
  assert.match(view(generating, { reports: 'package' }).text, /生成整包报告/);
  assert.equal(moving({ ...audited, materials: { count: 1, entries: [{ report_state: 'failed' }] } }, 'all'), false);
});

test('one file can link to both kinds of detail without borrowing rows from a namesake', () => {
  const group = { kind: 'file', file: 'CP.xlsx', count: 2, rows: [] };
  const links = fileLinks(
    [{ ...group, source_key: 'one' }, { ...group, source_key: 'two' }, group, { ...group, kind: 'missing' }],
    [{ ...group, kind: 'check', source_key: 'two', count: 3 }],
  );
  assert.equal(links.size, 2);
  assert.equal(links.get('one').length, 1);
  assert.equal(links.get('two').length, 2);
  assert.deepEqual(new Set([...links.values()].flat().map(link => link.id)).size, 3);
  assert.match(links.get('two')[1].label, /核对 3 项/);
});
