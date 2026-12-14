import assert from 'node:assert/strict';
import { test } from 'node:test';
import { duration, moving, shownRows, view } from '../src/features/ppap_node/status.ts';

const round = { id: 'r', number: 2, state: 'completed', outcome: 'complete', supplier_items: 3, settled: true };
const submission = (state, extra = {}) => ({ request_id: 'q', state, reason_code: null, reason: null, ...extra });
const summary = extra => ({
  materials: { count: 3 }, submission: null, round: null, submission_basis: 'selection',
  can_submit: true, block: null, ...extra,
});
const reason = (_code, message) => message || '';
const show = (value, options = {}) => view(value, { reason, ...options });

test('an audit application shows the scope and maximum charge before submission', () => {
  const ready = summary({ materials: { count: 3, references: 1 }, audit_points: 1500 });
  assert.equal(show(ready).action.label, '发起审核');
  assert.match(show(ready).text, /将审核 3 份文件，另有 1 份只用来比对。受理时最多计 1500 点。/);
  const unreadable = { ...ready, can_submit: false, block: { code: 'meego_unavailable', message: '暂时读不到飞书项目。' } };
  assert.equal(show(unreadable).text, '暂时读不到飞书项目。');
  assert.equal(show(unreadable).action.reload, true);
  assert.equal(show({ ...ready, submission_basis: '' }).action, null);
  const ended = { ...ready, work_item: { ended: true } };
  assert.equal(show(ended).action, null);
});

test('the application waits for approval, then reports real audit progress', () => {
  const estimate = { per_file_seconds: { low: 60, high: 100 } };
  assert.equal(duration(null, 3), '');
  assert.equal(duration(estimate, 3), '约 5 分钟');
  assert.equal(duration(estimate, 0), '');
  assert.equal(duration({ per_file_seconds: { low: 1200, high: 1800 } }, 4), '约 2 小时');
  for (const [phase, text] of [
    ['preparing', '正在准备审核。'],
    ['waiting', '审核申请等待空间管理员批准。'],
    ['accepted', '正在审核 3 份文件，约 5 分钟。'],
  ]) {
    const value = summary({ estimate, submission: submission(phase), can_submit: false });
    assert.equal(show(value).text, text);
    assert.equal(show(value).action, null);
    assert.equal(moving(value), true);
  }
});

test('a blocked application keeps its reason and quotes the current scope only when retry is available', () => {
  const rejected = summary({
    submission: submission('blocked', { reason: '附件无法打开。' }),
    materials: { count: 3, references: 1 }, audit_points: 1500,
  });
  assert.equal(moving(rejected), false);
  const retry = show(rejected);
  assert.ok(retry.action && !retry.action.reload);
  assert.match(retry.text, /附件无法打开/);
  assert.match(retry.text, /审核\s*3\s*份/);
  assert.match(retry.text, /1\s*份.*比对/);
  assert.match(retry.text, /最多.*1500\s*点/);

  const unavailable = show({ ...rejected, can_submit: false });
  assert.equal(unavailable.action, null);
  assert.match(unavailable.text, /附件无法打开/);
  assert.doesNotMatch(unavailable.text, /3\s*份|1\s*份|1500\s*点/);
});

test('an unknown receipt offers to check and retry that application', () => {
  const result = show(summary({}), { unconfirmed: true });
  assert.equal(result.action.label, '重试审核申请');
  assert.match(result.text, /暂未确认.*先核对/);
});

test('the current round uses frozen counts and distinguishes finding, check and writeback states', () => {
  const audited = summary({
    audit_conclusion: '不符合', round, items_round: round.id, pending: 2, audited_count: 2, reference_count: 1,
    can_submit: false, block: { code: 'audit_current', message: null },
  });
  const result = show(audited);
  assert.equal(result.tag?.text, '不符合');
  for (const fact of [/2 份文件/, /1 份仅用于比对/, /需修改 3 处/, /2 项.*判断/]) assert.match(result.text, fact);
  assert.equal(result.action, null);
  assert.equal(result.showItems, true);
  assert.equal(show({ ...audited, items_round: 'another-round' }).showItems, false);
  assert.equal(show({ ...audited, items_round: null }).action.reload, true);
  const writing = { ...audited, writeback: 'pending' };
  assert.match(show(writing).text, /正在将结果写入飞书/);
  assert.equal(moving(writing), true);
  const unsynced = { ...audited, writeback: 'failed' };
  assert.equal(show(unsynced).tag?.text, '不符合');
  assert.match(show(unsynced).text, /未写入飞书/);
  assert.equal(moving(unsynced), false);
  assert.equal(show({ ...audited, round: { ...round, supplier_items: 0 } }).showItems, true);
});

test('replacement and loss of evidence hide the result while preserving applicable recovery', () => {
  const old = summary({ audit_conclusion: '不符合', round, items_round: round.id, audit_points: 1500 });
  const waiting = submission('waiting');
  for (const change of [{ materials: { count: 3, changed: true } }, { voided: { cause: 'materials' } },
    { materials: { count: 3, submission_changed: true }, submission: waiting }]) {
    const value = { ...old, ...change };
    const result = show(value);
    assert.equal(result.tag, null);
    assert.equal(result.showItems, false);
    assert.match(result.text, /资料已变更.*最多计 1500 点/);
    assert.equal(result.action.label, '发起审核');
    assert.equal(moving(value), false);
  }
  const replaced = { ...old, evidence_limited: true, round: null, submission: submission('accepted'), voided: { cause: 'materials' } };
  assert.equal(show(replaced).action?.label, '发起审核');
  assert.equal(show(replaced).showItems, false);
  assert.equal(moving(replaced), false);
  const running = { ...replaced, can_submit: false, block: { code: 'work_item_audit_in_progress' } };
  assert.equal(show(running).action, null);
  assert.match(show(running).text, /资料已变更/);
  assert.doesNotMatch(show(running).text, /正在审核/);
  assert.equal(moving(running), true);
  const ended = { ...replaced, can_submit: false, block: { code: 'work_item_ended' } };
  assert.equal(show(ended, { unconfirmed: true }).action, null);
  assert.match(show(ended).text, /已结束/);
  const limited = { ...old, evidence_limited: true, can_submit: false, round: null, submission: submission('accepted') };
  assert.equal(show(limited).tag, null);
  assert.equal(show(limited).showItems, false);
  assert.equal(show(limited).action.reload, true);
  assert.equal(moving(limited), false);
  assert.equal(moving({ ...limited, checking_materials: true }), true);
});

test('an incomplete round offers an authorized retry without a conclusion', () => {
  const failed = show(summary({ round: { ...round, outcome: 'incomplete' }, audit_points: 1500 }));
  assert.match(failed.text, /未审完.*最多计 1500 点/);
  assert.equal(failed.tag, null);
  assert.equal(failed.showItems, false);
  assert.equal(failed.action.label, '发起审核');
});

test("a group's 「另见」 are one line at its end, each group pointed to once, as the record writes them", () => {
  const see = (number, target, target_document) => ({ kind: 'see_also', number, target, target_document });
  const item = { kind: 'item', number: '1-40', location: 'B5', problem: '缺编号', fix: '写明编号。', basis: '《清单》第 1 条' };
  const rows = [item, ...['1-18', '1-19', '1-20', '1-21', '1-22', '1-29'].map(number => see(number, 'g5', '潜在过程失效模式及后果分析')), see('1-121', 'g8', '过程特殊特性清单 · SCL.xlsx'), see('1-122', 'g8', '过程特殊特性清单 · SCL.xlsx')];
  const shown = shownRows({ key: 'g9', kind: 'file', document: '过程特殊特性清单', file: 'SCL-2.xlsx', count: 1, rows });
  assert.deepEqual(shown, [item, { kind: 'see_also', number: '1-18', line: '另见 1-18～1-22、1-29（潜在过程失效模式及后果分析）、1-121、1-122（过程特殊特性清单 · SCL.xlsx）' }]);
  assert.deepEqual(shownRows({ key: 'g1', kind: 'file', document: '控制计划', file: 'CP.xlsx', count: 1, rows: [item] }), [item]);
});

test('contract coverage replaces the per-file quote for initial and replacement submissions', () => {
  for (const changed of [false, true]) {
    const ready = summary({ annual: true, materials: { count: 2, references: 1, changed }, audit_points: 1000 });
    const first = show(ready);
    assert.ok(first.action?.primary);
    assert.match(first.text, /2 份.*1 份.*比对.*年度总包/);
    assert.doesNotMatch(first.text, /1000|批准/);
    assert.match(show({ ...ready, annual: false }).text, /1000/);
    const previous = show({ ...ready, submission: submission('waiting') });
    assert.ok(previous.action?.primary);
    assert.match(previous.text, /重新发起.*年度总包/);
    assert.doesNotMatch(show({ ...ready, submission: submission('waiting') }).text, /批准/);
  }
});

test('missing native inputs prevent audit, but a pending C-class audit only blocks node completion', () => {
  const value = summary({ completion: { state: 'blocked', message: '待审核' } });
  assert.ok(show(value).action?.primary);
  assert.equal(show({ ...value, required_missing: ['工程更改'], can_submit: false }).action?.reload, true);
  assert.equal(show({ ...value, completion: { state: 'unknown', message: '未确认分级' } }).action?.primary, true);
});

test('unreadable inputs are never described as missing files or a ready replacement', () => {
  for (const code of ['node_input_unknown', 'basis_unavailable']) {
    const output = show(summary({ can_submit: false, block: { code, message: '暂时无法读取。' }, materials: { changed: true, count: 0 } }));
    assert.equal(output.text, '暂时无法读取。');
    assert.ok(output.action?.reload);
  }
});

test('outside the annual coverage period the server block still explains a replacement', () => {
  const block = { code: 'meego_contract_inactive', message: '合同尚未生效。' };
  const output = show(summary({ can_submit: false, block, materials: { changed: true, count: 1 } }));
  assert.equal(output.text, block.message);
  assert.equal(output.action, null);
  const waiting = show(summary({ can_submit: false, block, submission: submission('waiting') }));
  assert.equal(waiting.text, block.message);
});
