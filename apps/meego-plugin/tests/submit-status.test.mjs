import assert from 'node:assert/strict';
import { test } from 'node:test';
import { caution, duration, moving, tagColor, UNCONFIRMED, view } from '../src/features/ppap_node/status.ts';

const round = { id: 'r', number: 2, state: 'completed', outcome: null, supplier_items: 3, settled: true };
const submission = (state, extra = {}) => ({ request_id: 'q', state, reason_code: null, reason: null, submitted_at: '2026-12-10T00:00:00Z', submitted_by: '张三', ...extra });
const summary = extra => ({
  configured: true, materials: { count: 3 }, submission: null, round: null, field_conclusion: null, field_conclusion_color: null,
  can_submit: true, block: null, node: null, work_item: null, writeback: null, estimate: null, ...extra,
});
const words = { node_done: '本节点已完成，资料已交给 SQE 审批。', meego_space_not_configured: '空间管理员还没有为这类工作项设置 PPAP 预审，请联系空间管理员。' };
const reason = (code, message) => message || words[code] || '';
const show = (value, options = {}) => view(value, { reason, ...options });
const blocked = code => ({ can_submit: false, block: { code, message: null } });

test('each state is one sentence with at most one action, first match wins', () => {
  const primary = (label, disabled = false) => ({ label, primary: true, disabled });
  const secondary = (label, disabled = false) => ({ label, primary: false, disabled });
  const cases = [
    ['node done', summary({ node: { id: 'n', state: 'done' }, field_conclusion: '符合', round }), '本节点已完成。', null, '符合'],
    ['node done by block', summary({ ...blocked('node_done'), field_conclusion: '符合', round }), '本节点已完成。', null, '符合'],
    ['work item ended', summary({ work_item: { ended: true }, field_conclusion: '不符合', round }), '工作项已结束。', null, '不符合'],
    ['blocked', summary(blocked('meego_space_not_configured')), words.meego_space_not_configured, null, null],
    ['preparing', summary({ submission: submission('preparing') }), '正在审核 3 份文件，结果会写进「PPAP 审核意见」。', null, null],
    ['running', summary({ submission: submission('accepted'), round: { ...round, state: 'running', supplier_items: null } }), '正在审核 3 份文件，结果会写进「PPAP 审核意见」。', null, null],
    ['accepted, round not yet seen', summary({ submission: submission('accepted') }), '正在审核 3 份文件，结果会写进「PPAP 审核意见」。', null, null],
    ['running with the files taken out', summary({ round: { ...round, state: 'running' }, materials: { count: 0 }, ...blocked('materials_empty') }), '正在审核，结果会写进「PPAP 审核意见」。', null, null],
    ['running, files unknown', summary({ round: { ...round, state: 'running' }, materials: null }), '正在审核，结果会写进「PPAP 审核意见」。', null, null],
    ['putting the result together', summary({ round: { ...round, settled: false }, field_conclusion: '不符合' }), '正在审核 3 份文件，结果会写进「PPAP 审核意见」。', null, null],
    ['waiting', summary({ round, submission: submission('waiting'), materials: { count: 3, changed: true } }), '已提交，等待空间管理员批准后开始审核。', null, null],
    ['refused', summary({ submission: submission('blocked', { reason: '企业的 PPAP 点数不足，请联系空间管理员。' }) }), '企业的 PPAP 点数不足，请联系空间管理员。', secondary('重新提交预审'), null],
    ['still being written', summary({ round, writeback: 'pending', field_conclusion: '不符合' }), '正在审核 3 份文件，结果会写进「PPAP 审核意见」。', null, null],
    ['not written', summary({ round, writeback: 'failed', field_conclusion: '不符合' }), '结果还没写进工作项，请联系空间管理员。', null, null],
    ['not written, files changed since', summary({ round, writeback: 'failed', materials: { count: 4, changed: true } }), '资料改过，重新提交预审后才能完成本节点。', primary('重新提交预审'), null],
    ['incomplete', summary({ round: { ...round, outcome: 'incomplete' } }), '上一轮没有审完，请重新提交预审。', primary('重新提交预审'), null],
    ['failed', summary({ round: { ...round, state: 'failed' } }), '上一轮没有审完，请重新提交预审。', primary('重新提交预审'), null],
    ['changed after the round', summary({ round, materials: { count: 4, changed: true }, field_conclusion: '符合' }), '资料改过，重新提交预审后才能完成本节点。', primary('重新提交预审'), null],
    ['changed, but what the round raised is still there', summary({ round, materials: { count: 4, changed: true, unfixed: { names: ['控制计划.xlsx', 'PFMEA.xlsx'], missing: 0 } }, field_conclusion: '不符合' }), '上一轮要改的 2 份文件还没替换，见「PPAP 审核意见」。', secondary('重新提交预审'), null],
    ['changed, a file not replaced and one not handed in', summary({ round, materials: { count: 3, changed: true, unfixed: { names: ['控制计划.xlsx'], missing: 1 } } }), '上一轮要改的 1 份文件还没替换、1 份还没补交，见「PPAP 审核意见」。', secondary('重新提交预审'), null],
    ['changed, everything raised replaced', summary({ round, materials: { count: 4, changed: true, unfixed: null } }), '资料改过，重新提交预审后才能完成本节点。', primary('重新提交预审'), null],
    ['changed after the submission', summary({ round, submission: submission('waiting'), materials: { count: 4, submission_changed: true } }), '资料改过，重新提交预审后才能完成本节点。', primary('重新提交预审'), null],
    ['field of earlier files', summary({ round, field_conclusion: '人工放行', field_stale: true }), '资料改过，重新提交预审后才能完成本节点。', primary('重新提交预审'), null],
    ['not met', summary({ round, field_conclusion: '不符合' }), '需修改 3 处，见「PPAP 审核意见」，改好替换文件后重新提交。', secondary('重新提交预审'), '不符合'],
    ['met', summary({ round, field_conclusion: '符合' }), '可以完成本节点。', null, '符合'],
    ['for SQE', summary({ round, field_conclusion: '待审核' }), '可以完成本节点。', null, '待审核'],
    ['released', summary({ round, field_conclusion: '人工放行' }), '可以完成本节点。', null, '人工放行'],
    ['not met, set by a person without items', summary({ round: { ...round, supplier_items: 0 }, field_conclusion: '不符合' }), '需修改，见「PPAP 审核意见」，改好替换文件后重新提交。', secondary('重新提交预审'), '不符合'],
    ['not met, files taken out to replace them', summary({ round, field_conclusion: '不符合', materials: { count: 0 }, ...blocked('materials_empty') }), '需修改 3 处，见「PPAP 审核意见」，改好替换文件后重新提交。', secondary('重新提交预审', true), '不符合'],
    ['no files', summary({ materials: { count: 0 }, ...blocked('materials_empty') }), '把应交文件上传到「PPAP 资料」，再提交预审。', primary('提交预审', true), null],
    ['changed to no files', summary({ round, materials: { count: 0, changed: true }, ...blocked('materials_empty') }), '把应交文件上传到「PPAP 资料」，再提交预审。', primary('提交预审', true), null],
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
  assert.equal(show(summary({ submission: submission('blocked', { reason: 'x' }), ...blocked('work_item_audit_in_progress') })).text, '正在审核 3 份文件，结果会写进「PPAP 审核意见」。');
  assert.equal(show(summary({ round, field_conclusion: '不符合', ...blocked('work_item_audit_in_progress'), submission: submission('accepted') })).text, '正在审核 3 份文件，结果会写进「PPAP 审核意见」。');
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
  const running = summary({ submission: submission('preparing'), estimate: { per_file_seconds: { low: 60, high: 100 } } });
  assert.equal(show(running).text, '正在审核 3 份文件，约 5 分钟，结果会写进「PPAP 审核意见」。');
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

test('submitting again asks first only while something the last round raised is still as it was', () => {
  assert.equal(caution(summary({ round, field_conclusion: '不符合' })), null);
  assert.equal(caution(summary({ round, materials: { count: 3, unfixed: null } })), null);
  assert.deepEqual(caution(summary({ round, materials: { count: 4, changed: true, unfixed: { names: ['控制计划.xlsx', 'PFMEA.xlsx'], missing: 0 } } })), {
    title: '重新提交预审', content: '《控制计划.xlsx》《PFMEA.xlsx》还是上一轮的文件。重新提交会审核全部 4 份文件并扣点。', confirmText: '仍然提交',
  });
  assert.equal(caution(summary({ round, materials: { count: 3, unfixed: { names: [], missing: 1 } } })).content, '还有 1 份文件没有补交。重新提交会审核全部 3 份文件并扣点。');
});
