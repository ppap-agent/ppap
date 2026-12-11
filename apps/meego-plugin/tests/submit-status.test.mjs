import assert from 'node:assert/strict';
import { test } from 'node:test';
import { duration, moving, shownRows, tagColor, UNCONFIRMED, view } from '../src/features/ppap_node/status.ts';

const round = { id: 'r', number: 2, state: 'completed', outcome: 'complete', supplier_items: 3, check_items: 0, settled: true };
const submission = (state, extra = {}) => ({ request_id: 'q', state, reason_code: null, reason: null, submitted_at: '2026-12-10T00:00:00Z', submitted_by: '张三', ...extra });
const summary = extra => ({
  configured: true, materials: { count: 3 }, submission: null, round: null, field_conclusion: null, field_conclusion_color: null,
  can_submit: true, block: null, node: null, work_item: null, writeback: null, estimate: null, ...extra,
});
const words = { node_done: '本节点已完成，资料已交给 SQE 审批。', meego_space_not_configured: '空间管理员还没有为这类工作项设置 PPAP 预审，请联系空间管理员。' };
const reason = (code, message) => message || words[code] || '';
const show = (value, options = {}) => view(value, { reason, ...options });
const blocked = code => ({ can_submit: false, block: { code, message: null } });
const NOT_STARTED = '本节点还没开始，现在上传的文件不会保存。等节点开始后再上传资料、提交预审。';
const NOT_MET = '第 2 轮需修改 3 处，改好后更新「PPAP 资料」，再提交预审。';
const SET_BY_A_PERSON = '结论为不符合，原因见评论和「PPAP 审核意见」，改好后更新「PPAP 资料」，再提交预审。';

test('each state is one sentence with at most one action, first match wins', () => {
  const primary = (label, disabled = false) => ({ label, primary: true, disabled });
  const secondary = (label, disabled = false) => ({ label, primary: false, disabled });
  const cases = [
    ['node done', summary({ node: { id: 'n', state: 'done' }, field_conclusion: '符合', round }), '本节点已完成。', null, '符合'],
    ['node done by block', summary({ ...blocked('node_done'), field_conclusion: '符合', round }), '本节点已完成。', null, '符合'],
    ['work item ended', summary({ work_item: { ended: true }, field_conclusion: '不符合', round }), '工作项已结束。', null, '不符合'],
    ['blocked', summary(blocked('meego_space_not_configured')), words.meego_space_not_configured, null, null],
    // The node has not started: PPAP's sentence, no button, whatever an earlier round left.
    ['node not started', summary({ node: { id: 'n', state: 'unreached' }, can_submit: false, block: { code: 'node_not_started', message: NOT_STARTED } }), NOT_STARTED, null, null],
    ['node not started, an earlier round to fix', summary({ round, field_conclusion: '不符合', can_submit: false, block: { code: 'node_not_started', message: NOT_STARTED } }), NOT_STARTED, null, null],
    ['preparing', summary({ submission: submission('preparing') }), '已提交，正在准备审核 3 份文件。', null, null],
    ['preparing by block', summary({ round, field_conclusion: '不符合', ...blocked('submission_preparing') }), '已提交，正在准备审核 3 份文件。', null, null],
    ['preparing, files unknown', summary({ submission: submission('preparing'), materials: null }), '已提交，正在准备审核。', null, null],
    ['running', summary({ submission: submission('accepted'), round: { ...round, state: 'running', supplier_items: null } }), '正在审核 3 份文件，结果出来后列在这里。', null, null],
    ['accepted, round not yet seen', summary({ submission: submission('accepted') }), '正在审核 3 份文件，结果出来后列在这里。', null, null],
    ['running with the files taken out', summary({ round: { ...round, state: 'running' }, materials: { count: 0 }, ...blocked('materials_empty') }), '正在审核，结果出来后列在这里。', null, null],
    ['running, files unknown', summary({ round: { ...round, state: 'running' }, materials: null }), '正在审核，结果出来后列在这里。', null, null],
    ['putting the result together', summary({ round: { ...round, settled: false }, field_conclusion: '不符合' }), '正在审核 3 份文件，结果出来后列在这里。', null, null],
    ['waiting', summary({ round, submission: submission('waiting'), materials: { count: 3, changed: true } }), '已提交，等待空间管理员批准后开始审核。', null, null],
    ['refused', summary({ submission: submission('blocked', { reason: '企业的 PPAP 点数不足，请联系空间管理员。' }) }), '企业的 PPAP 点数不足，请联系空间管理员。', secondary('重新提交预审'), null],
    ['still being written', summary({ round, writeback: 'pending', field_conclusion: '不符合' }), '正在审核 3 份文件，结果出来后列在这里。', null, null],
    ['not written', summary({ round, writeback: 'failed', field_conclusion: '不符合' }), '结果还没写进工作项，请联系空间管理员。', null, null],
    ['not written, files changed since', summary({ round, writeback: 'failed', materials: { count: 4, changed: true } }), '资料改过，重新提交预审后才能完成本节点。', primary('重新提交预审'), null],
    ['incomplete', summary({ round: { ...round, outcome: 'incomplete' } }), '第 2 轮没有审完，请重新提交预审。', primary('重新提交预审'), null],
    ['failed', summary({ round: { ...round, state: 'failed' } }), '第 2 轮没有审完，请重新提交预审。', primary('重新提交预审'), null],
    ['changed after the round', summary({ round, materials: { count: 4, changed: true }, field_conclusion: '符合' }), '资料改过，重新提交预审后才能完成本节点。', primary('重新提交预审'), null],
    ['changed after the submission', summary({ round, submission: submission('waiting'), materials: { count: 4, submission_changed: true } }), '资料改过，重新提交预审后才能完成本节点。', primary('重新提交预审'), null],
    ['field of earlier files', summary({ round, field_conclusion: '人工放行', field_stale: true }), '资料改过，重新提交预审后才能完成本节点。', primary('重新提交预审'), null],
    ['not met', summary({ round, field_conclusion: '不符合' }), NOT_MET, secondary('重新提交预审'), '不符合'],
    ['met', summary({ round, field_conclusion: '符合' }), '可以完成本节点。', null, '符合'],
    ['for SQE', summary({ round, field_conclusion: '待审核' }), '可以完成本节点。', null, '待审核'],
    ['for SQE, with items SQE checks', summary({ round: { ...round, check_items: 2 }, field_conclusion: '待审核' }), '可以完成本节点。另有 2 项由 SQE 在审批时核对。', null, '待审核'],
    ['met, items SQE checks are not said', summary({ round: { ...round, check_items: 2 }, field_conclusion: '符合' }), '可以完成本节点。', null, '符合'],
    ['released', summary({ round, field_conclusion: '人工放行' }), '可以完成本节点。', null, '人工放行'],
    ['not met, set by a person without items', summary({ round: { ...round, supplier_items: 0 }, field_conclusion: '不符合' }), SET_BY_A_PERSON, secondary('重新提交预审'), '不符合'],
    ['not met, no round counted', summary({ round: { ...round, supplier_items: null }, field_conclusion: '不符合' }), SET_BY_A_PERSON, secondary('重新提交预审'), '不符合'],
    ['not met, no round at all', summary({ field_conclusion: '不符合' }), SET_BY_A_PERSON, secondary('重新提交预审'), '不符合'],
    ['not met, files taken out to replace them', summary({ round, field_conclusion: '不符合', materials: { count: 0 }, ...blocked('materials_empty') }), NOT_MET, secondary('重新提交预审', true), '不符合'],
    ['no files', summary({ materials: { count: 0 }, ...blocked('materials_empty') }), '把应交文件上传到「PPAP 资料」，再提交预审。', primary('提交预审', true), null],
    ['changed to no files', summary({ round, materials: { count: 0, changed: true }, ...blocked('materials_empty') }), '把应交文件上传到「PPAP 资料」，再提交预审。', primary('提交预审', true), null],
    ['written, its conclusion empty (option missing, or cleared)', summary({ round, writeback: 'done' }), '将审核「PPAP 资料」里的 3 份文件。', primary('重新提交预审'), null],
    ['first time', summary({}), '将审核「PPAP 资料」里的 3 份文件。', primary('提交预审'), null],
  ];
  for (const [name, value, text, action, tag] of cases) {
    const shown = show(value);
    assert.equal(shown.text, text, name);
    assert.deepEqual(shown.action, action, name);
    assert.equal(shown.tag?.text ?? null, tag, name);
  }
});

test('only states 2, 10 and 11 show the field, never a round conclusion; colours follow the urgency', () => {
  assert.equal(show(summary({ round, field_conclusion: '不符合', materials: { count: 3, changed: true } })).tag, null);
  assert.equal(show(summary({ round: { ...round, settled: false }, field_conclusion: '符合' })).tag, null);
  assert.equal(show(summary({ round, submission: submission('waiting'), field_conclusion: '不符合' })).tag, null);
  assert.equal(show(summary({ round: { ...round, outcome: 'incomplete' } })).tone, 'warning');
  assert.equal(show(summary({ submission: submission('blocked', { reason: 'x' }) })).tone, 'danger');
  assert.equal(show(summary({ submission: submission('preparing') })).spinning, true);
  // A refused submission offers to submit again only when that is possible now.
  assert.equal(show(summary({ submission: submission('blocked', { reason: 'x' }), ...blocked('work_item_audit_in_progress') })).text, '正在审核 3 份文件，结果出来后列在这里。');
  assert.equal(show(summary({ round, field_conclusion: '不符合', ...blocked('work_item_audit_in_progress'), submission: submission('accepted') })).text, '正在审核 3 份文件，结果出来后列在这里。');
});

test('an unknown receipt asks to click again and keeps the action', () => {
  const shown = show(summary({ round, field_conclusion: '不符合' }), { unconfirmed: true });
  assert.equal(shown.text, UNCONFIRMED);
  assert.equal(shown.tone, 'warning');
  assert.deepEqual(shown.action, { label: '重新提交预审', primary: false, disabled: false });
  assert.equal(shown.tag.text, '不符合');
  assert.deepEqual(show(summary({}), { unconfirmed: true }).action, { label: '提交预审', primary: true, disabled: false });
});

test('the tag takes the option colour Feishu Project keeps', () => {
  assert.deepEqual(tagColor('red-1'), { color: 'red', solid: false });
  assert.deepEqual(tagColor('green-3'), { color: 'green', solid: true });
  assert.deepEqual(tagColor('light-blue-1'), { color: 'light-blue', solid: false });
  for (const unknown of [null, undefined, '', 'red', 'red-2', 'magenta-1']) assert.deepEqual(tagColor(unknown), { color: 'grey', solid: false }, String(unknown));
  assert.deepEqual(show(summary({ round, field_conclusion: '不符合', field_conclusion_color: 'red-1' })).tag, { text: '不符合', color: 'red', solid: false });
});

test('the time estimate is said only when PPAP measured enough audits', () => {
  assert.equal(duration(null, 3), '');
  assert.equal(duration({ per_file_seconds: null }, 3), '');
  assert.equal(duration({ per_file_seconds: { low: 60, high: 100 } }, 3), '约 5 分钟');
  assert.equal(duration({ per_file_seconds: { low: 1, high: 2 } }, 1), '约 1 分钟');
  assert.equal(duration({ per_file_seconds: { low: 1200, high: 1800 } }, 4), '约 2 小时');
  assert.equal(duration({ per_file_seconds: { low: 60, high: 100 } }, 0), '');
  const estimate = { per_file_seconds: { low: 60, high: 100 } };
  assert.equal(show(summary({ submission: submission('accepted'), estimate })).text, '正在审核 3 份文件，约 5 分钟，结果出来后列在这里。');
  // Preparing may still turn into waiting for approval: no time is promised before the audit starts.
  assert.equal(show(summary({ submission: submission('preparing'), estimate })).text, '已提交，正在准备审核 3 份文件。');
});

test('the control keeps reading while something will change without the person', () => {
  const cases = [
    [summary({}), false],
    [summary({ submission: submission('preparing') }), true],
    [summary({ submission: submission('waiting') }), true],
    [summary({ submission: submission('accepted') }), true],
    [summary({ round: { ...round, state: 'running' } }), true],
    [summary({ round: { ...round, settled: false } }), true],
    [summary({ round }), false],
    [summary({ round, submission: submission('blocked') }), false],
    [summary({ round, writeback: 'pending' }), true],
    [summary({ round, writeback: 'failed' }), false],
  ];
  for (const [value, expected] of cases) assert.equal(moving(value), expected, JSON.stringify([value.submission, value.round, value.writeback]));
});

test('each state draws the round\'s items or not; only a round to fix opens them', () => {
  const kept = { items_round: 'r', writeback: 'done' };
  const cases = [
    ['node done', summary({ ...kept, round, node: { id: 'n', state: 'done' }, field_conclusion: '符合' }), 'collapsed'],
    ['work item ended', summary({ ...kept, round, work_item: { ended: true }, field_conclusion: '不符合' }), 'collapsed'],
    ['blocked', summary({ ...kept, round, ...blocked('meego_space_not_configured') }), 'hidden'],
    ['preparing', summary({ ...kept, round, submission: submission('preparing') }), 'hidden'],
    ['running', summary({ ...kept, round: { ...round, state: 'running' } }), 'hidden'],
    ['being written', summary({ ...kept, round, writeback: 'pending' }), 'hidden'],
    ['waiting', summary({ ...kept, round, submission: submission('waiting') }), 'collapsed'],
    ['refused', summary({ ...kept, round, submission: submission('blocked', { reason: 'x' }) }), 'collapsed'],
    ['incomplete', summary({ ...kept, round: { ...round, outcome: 'incomplete' } }), 'hidden'],
    ['changed', summary({ ...kept, round, materials: { count: 4, changed: true }, field_conclusion: '不符合' }), 'collapsed'],
    ['changed to no files', summary({ ...kept, round, materials: { count: 0, changed: true }, ...blocked('materials_empty') }), 'hidden'],
    ['not written', summary({ ...kept, round, writeback: 'failed' }), 'hidden'],
    ['not met', summary({ ...kept, round, field_conclusion: '不符合' }), 'expanded'],
    ['not met, set by a person', summary({ ...kept, round: { ...round, supplier_items: 0 }, field_conclusion: '不符合' }), 'hidden'],
    ['met', summary({ ...kept, round, field_conclusion: '符合' }), 'hidden'],
    ['for SQE', summary({ ...kept, round, field_conclusion: '待审核' }), 'hidden'],
    ['released with items', summary({ ...kept, round, field_conclusion: '人工放行' }), 'collapsed'],
    ['released without items', summary({ ...kept, round: { ...round, supplier_items: 0 }, field_conclusion: '人工放行' }), 'hidden'],
    ['no files', summary({ materials: { count: 0 }, ...blocked('materials_empty') }), 'hidden'],
    ['written, its conclusion empty', summary({ ...kept, round }), 'collapsed'],
    ['first time', summary({}), 'hidden'],
  ];
  for (const [name, value, items] of cases) assert.equal(show(value).items, items, name);
  // An unknown receipt keeps what the state underneath draws.
  assert.equal(show(summary({ ...kept, round, field_conclusion: '不符合' }), { unconfirmed: true }).items, 'expanded');
});

test('a round written before PPAP kept its items points to the record; any other round says nothing of items', () => {
  const written = { round, writeback: 'done', items_round: null };
  assert.equal(show(summary({ ...written, field_conclusion: '不符合' })).items, 'record');
  assert.equal(show(summary({ ...written, submission: submission('waiting') })).items, 'record');
  assert.equal(show(summary({ ...written, node: { id: 'n', state: 'done' }, field_conclusion: '符合' })).items, 'record');
  // Not written, written by an older PPAP while failing, or not finished: nothing is said.
  assert.equal(show(summary({ ...written, writeback: null, field_conclusion: '不符合' })).items, 'hidden');
  assert.equal(show(summary({ ...written, round: { ...round, outcome: null }, field_conclusion: '不符合' })).items, 'hidden');
  assert.equal(show(summary({ ...written, round: { ...round, state: 'running' }, submission: submission('waiting') })).items, 'hidden');
  assert.equal(show(summary({ ...written, field_conclusion: '符合' })).items, 'hidden');
  // A round with nothing to fix has no items in the record either.
  const none = { ...written, round: { ...round, supplier_items: 0 } };
  assert.equal(show(summary({ ...none, node: { id: 'n', state: 'done' }, field_conclusion: '符合' })).items, 'hidden');
  assert.equal(show(summary({ ...none, submission: submission('waiting') })).items, 'hidden');
});

test("a group's 「另见」 are one line at its end, each group pointed to once, as the record writes them", () => {
  const see = (number, target, target_document) => ({ kind: 'see_also', number, target, target_document });
  const item = { kind: 'item', number: '1-40', location: 'B5', problem: '缺编号', fix: '写明编号。', basis: '《清单》第 1 条' };
  const rows = [item, ...['1-18', '1-19', '1-20', '1-21', '1-22', '1-29'].map(number => see(number, 'g5', '潜在过程失效模式及后果分析')), see('1-121', 'g8', '过程特殊特性清单 · SCL.xlsx'), see('1-122', 'g8', '过程特殊特性清单 · SCL.xlsx')];
  const shown = shownRows({ key: 'g9', kind: 'file', document: '过程特殊特性清单', file: 'SCL-2.xlsx', count: 1, rows });
  assert.deepEqual(shown, [item, { kind: 'see_also', number: '1-18', line: '另见 1-18～1-22、1-29（潜在过程失效模式及后果分析）、1-121、1-122（过程特殊特性清单 · SCL.xlsx）' }]);
  assert.deepEqual(shownRows({ key: 'g1', kind: 'file', document: '控制计划', file: 'CP.xlsx', count: 1, rows: [item] }), [item]);
});
