import assert from 'node:assert/strict';
import { test } from 'node:test';
import { duration, glance, moving, shownRows, tagColor, UNCONFIRMED, view } from '../src/features/ppap_node/status.ts';

const round = { id: 'r', number: 2, state: 'completed', outcome: 'complete', supplier_items: 3, check_items: 0, settled: true };
const submission = (state, extra = {}) => ({ request_id: 'q', state, reason_code: null, reason: null, submitted_at: '2026-12-10T00:00:00Z', submitted_by: '张三', ...extra });
const summary = extra => ({
  configured: true, materials: { count: 3 }, submission: null, round: null, field_conclusion: null, field_conclusion_color: null,
  can_submit: true, block: null, node: null, work_item: null, writeback: null, estimate: null, ...extra,
});
const words = { node_done: '本节点已完成。', meego_space_not_configured: '空间管理员还没有为这类工作项设置 PPAP 预审，请联系空间管理员。' };
const reason = (code, message) => message || words[code] || '';
const show = (value, options = {}) => view(value, { reason, ...options });
const blocked = code => ({ can_submit: false, block: { code, message: null } });
// PPAP's own sentence for a node not yet started, shown as it comes.
const NOT_STARTED = '本节点还没开始，现在上传的文件不会保存。等节点开始后再上传文件、提交。';
const NOT_MET = '第 2 轮需修改 3 处，改好后在对应的栏里换上新文件，再点「提交」。';
const SET_BY_A_PERSON = '结论为不符合，原因见评论和「PPAP 审核意见」，改好后再点「提交」。';
const CHANGED = '文件改过，请重新提交，通过后才能递交。';
const REOPENED = '本节点被退回，上一轮的结论已作废，请重新提交。';
const EMPTY = '表单里还没有要审核的文件，上传后再点「提交」。';
const handin = (state, reason = null) => ({ state, reason, node: { key: 'state_supply', name: 'PPAP资料递交' } });
const returned = { items: [{ field_name: '17.5 供应商零件追溯说明', file: 'TRACE.pdf', words: '请补上文字说明' }] };

test('each state is one sentence with at most one action, first match wins', () => {
  const primary = (disabled = false) => ({ label: '提交', primary: true, disabled });
  const complete = { label: '完成递交', primary: true, disabled: false };
  const secondary = (disabled = false) => ({ label: '提交', primary: false, disabled });
  const cases = [
    ['node done without a round', summary({ node: { id: 'n', state: 'done' }, field_conclusion: '符合' }), '本节点已完成。', null, '符合'],
    ['handed in', summary({ node: { id: 'n', state: 'done' }, field_conclusion: '符合', round, handin: handin('done') }), '已递交。', null, '符合'],
    ['handed in, node done by block', summary({ ...blocked('node_done'), field_conclusion: '符合', round }), '已递交。', null, '符合'],
    ['handed in, the node not readable', summary({ field_conclusion: '符合', round, handin: handin('done') }), '已递交。', null, '符合'],
    // The supplier is told how many items wait for SQE, never what they say.
    ['handed in, items waiting for SQE', summary({ node: { id: 'n', state: 'done' }, field_conclusion: '待审核', round, review: { pending: 2, decision: null, state: null } }), '已递交，有 2 项待 SQE 判断。', null, '待审核'],
    ['handed in, the count from the round', summary({ node: { id: 'n', state: 'done' }, field_conclusion: '待审核', round: { ...round, check_items: 1 } }), '已递交，有 1 项待 SQE 判断。', null, '待审核'],
    ['handed in, SQE confirmed', summary({ node: { id: 'n', state: 'done' }, field_conclusion: '待审核', round, review: { pending: 2, decision: 'conditional', state: 'done' } }), '已递交。SQE 的评审结果：条件认可。评审节点已完成。', null, '待审核'],
    ['handed in, the review node is pending', summary({ node: { id: 'n', state: 'done' }, round, review: { pending: 0, decision: 'approved', state: 'node_pending' } }), '已递交。SQE 的评审结果：完全认可。评审节点尚未完成。', null, null],
    ['completed node with an unverified visit', summary({ node: { id: 'n', state: 'done' }, round, review: { pending: 0, decision: 'approved', state: 'completion_unverified' } }), '飞书中的评审节点已完成。本轮 SQE 决定已保存，尚无法确认这次节点完成对应本轮决定。', null, null],
    ['handed in, files changed since', summary({ node: { id: 'n', state: 'done' }, round, voided: { cause: 'materials' }, review: { pending: 2, decision: null, state: null } }), '已递交。递交之后文件改过，结论已作废，SQE 确认时只能退回。', null, null],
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
    ['refused', summary({ submission: submission('blocked', { reason: '企业的 PPAP 点数不足，请联系空间管理员。' }) }), '企业的 PPAP 点数不足，请联系空间管理员。', secondary(), null],
    ['refused without a reason', summary({ submission: submission('blocked') }), '这次提交没有开始审核，请重新提交。', secondary(), null],
    ['not written', summary({ round, writeback: 'failed', field_conclusion: '不符合' }), '结果还没写进工作项，请联系空间管理员。', null, null],
    ['not written, files changed since', summary({ round, writeback: 'failed', materials: { count: 4, changed: true } }), CHANGED, primary(), null],
    ['incomplete', summary({ round: { ...round, outcome: 'incomplete' } }), '第 2 轮没有审完，请重新提交。', primary(), null],
    ['failed', summary({ round: { ...round, state: 'failed' } }), '第 2 轮没有审完，请重新提交。', primary(), null],
    ['changed after the round', summary({ round, materials: { count: 4, changed: true }, field_conclusion: '符合' }), CHANGED, primary(), null],
    ['changed after the submission', summary({ round, submission: submission('waiting'), materials: { count: 4, submission_changed: true } }), CHANGED, primary(), null],
    ['field of earlier files', summary({ round, field_conclusion: '人工放行', field_stale: true }), CHANGED, primary(), null],
    ['voided by changed files', summary({ round, voided: { cause: 'materials' } }), CHANGED, primary(), null],
    // Sent back from the review node's control: the count; the items are listed below the line.
    ['sent back by SQE', summary({ round, voided: { cause: 'returned' }, returned, handin: handin('done') }), 'SQE 退回了 1 项，改好后再点「提交」。', primary(), null],
    ['sent back, files being replaced', summary({ round, voided: { cause: 'returned' }, returned, materials: { count: 0, changed: true }, ...blocked('materials_empty') }), 'SQE 退回了 1 项，改好后再点「提交」。', primary(true), null],
    // Reopened by the customer's own switch or by hand: no items, only that it must be submitted again.
    ['reopened by other means', summary({ round, voided: { cause: 'reopened' }, returned: null, handin: handin('done') }), REOPENED, primary(), null],
    ['not met', summary({ round, field_conclusion: '不符合' }), NOT_MET, secondary(), '不符合'],
    ['passed, the node still to complete', summary({ round, field_conclusion: '符合', can_complete: true }), '预审已通过，本节点还没完成。点「完成递交」，不会重新审核。', complete, '符合'],
    ['passed, a required field empty', summary({ round, field_conclusion: '待审核', can_complete: true, handin: handin('refused', { code: 'required', message: '必填的「2.1 工程更改附件」还没填' }) }),
      '预审已通过，但本节点还没完成：必填的「2.1 工程更改附件」还没填。补好后点「完成递交」，不会重新审核。', complete, '待审核'],
    // 「提交」 then only completes the node, whatever else holds a new submission up.
    ['passed, completing is not submitting', summary({ round, field_conclusion: '符合', can_complete: true, can_submit: false }), '预审已通过，本节点还没完成。点「完成递交」，不会重新审核。', complete, '符合'],
    ['released, the node still to complete', summary({ round, field_conclusion: '人工放行', can_complete: true, handin: handin('refused', { code: 'required', message: '「2. 工程更改」还没填。' }) }),
      '已放行，但本节点还没完成：「2. 工程更改」还没填。补好后点「完成递交」，不会重新审核。', complete, '人工放行'],
    ['passed, completing the node', summary({ round, field_conclusion: '符合', handin: handin('unknown') }), '预审已通过，正在完成本节点。', null, '符合'],
    ['passed, nothing known of the node', summary({ round, field_conclusion: '符合' }), '预审已通过，可以完成本节点。', null, '符合'],
    ['for SQE, nothing known of the node', summary({ round: { ...round, check_items: 2 }, field_conclusion: '待审核' }), '预审已通过，可以完成本节点。有 2 项待 SQE 判断。', null, '待审核'],
    ['released by hand', summary({ round, field_conclusion: '人工放行' }), '已放行，可以完成本节点。', null, '人工放行'],
    ['not met, set by a person without items', summary({ round: { ...round, supplier_items: 0 }, field_conclusion: '不符合' }), SET_BY_A_PERSON, secondary(), '不符合'],
    ['not met, no round counted', summary({ round: { ...round, supplier_items: null }, field_conclusion: '不符合' }), SET_BY_A_PERSON, secondary(), '不符合'],
    ['not met, no round at all', summary({ field_conclusion: '不符合' }), SET_BY_A_PERSON, secondary(), '不符合'],
    ['not met, files taken out to replace them', summary({ round, field_conclusion: '不符合', materials: { count: 0 }, ...blocked('materials_empty') }), NOT_MET, secondary(true), '不符合'],
    ['no files', summary({ materials: { count: 0 }, ...blocked('materials_empty') }), EMPTY, primary(true), null],
    ['changed to no files', summary({ round, materials: { count: 0, changed: true }, ...blocked('materials_empty') }), EMPTY, primary(true), null],
    ['written, its conclusion empty (option missing, or cleared)', summary({ round, writeback: 'done' }), '将审核 3 份文件。', primary(), null],
    ['first time', summary({}), '将审核 3 份文件。', primary(), null],
    ['first time, with files only compared against', summary({ materials: { count: 20, references: 2 } }), '将审核 20 份文件，另有 2 份只用来比对。', primary(), null],
  ];
  for (const [name, value, text, action, tag] of cases) {
    const shown = show(value);
    assert.equal(shown.text, text, name);
    assert.deepEqual(shown.action, action, name);
    assert.equal(shown.tag?.text ?? null, tag, name);
    for (const old of ['PPAP 资料', '提交预审', '应交']) assert.ok(!shown.text.includes(old) && !(shown.action?.label ?? '').includes(old), `${name}: ${old}`);
  }
});

test('what SQE sent back is listed only when the control sent it back; 「放行」 only for the review node\'s owner', () => {
  assert.equal(show(summary({ round, voided: { cause: 'returned' }, returned })).returned, true);
  assert.equal(show(summary({ round, voided: { cause: 'reopened' }, returned: null })).returned, false);
  assert.equal(show(summary({ round, voided: { cause: 'materials' } })).returned, false);
  assert.equal(show(summary({ round, field_conclusion: '不符合' })).returned, false);
  const syncing = summary({ round, writeback: 'pending', field_conclusion: '不符合' });
  for (const shown of [show(syncing), glance(syncing, reason)]) {
    assert.match(shown.text, /同步/);
    assert.equal(shown.action, null);
    assert.equal(shown.tag, null);
  }
  const denied = show(summary({ round, field_conclusion: '符合', can_complete: true, handin: handin('refused', { code: 'permission', message: null }) }));
  assert.match(denied.text, /权限.*飞书.*完成/);
  assert.equal(denied.action, null);
  assert.equal(denied.tag?.text, '符合');
  // The supplier's summary says nothing of letting the round through.
  assert.equal(show(summary({ round, field_conclusion: '不符合' })).release, false);
  assert.equal(show(summary({ round, field_conclusion: '不符合', can_release: false })).release, false);
  assert.equal(show(summary({ round, field_conclusion: '不符合', can_release: true })).release, true);
  // Not while a newer submission is on its way, whatever the summary still allows for the round before it.
  assert.equal(show(summary({ round, field_conclusion: '不符合', can_release: true, submission: submission('preparing') })).release, false);
  assert.equal(show(summary({ round, field_conclusion: '符合', can_release: true })).release, false);
});

test('whoever only reads sees the conclusion, the counts and where the round stands, never an action', () => {
  const done = { handin: handin('done') };
  const cases = [
    ['nothing yet', summary({ mode: 'readonly' }), '还没有提交过。', null],
    // The sentence about uploading and submitting is for the node the files are submitted from, not for a reader.
    ['node not started', summary({ can_submit: false, block: { code: 'node_not_started', message: NOT_STARTED } }), '本节点还没开始。', null],
    ['node not started, a round to fix', summary({ can_submit: false, block: { code: 'node_not_started', message: NOT_STARTED }, round, field_conclusion: '不符合', review: { pending: 2, decision: null, state: null } }),
      '本节点还没开始。第 2 轮需修改 3 处，有 2 项待 SQE 判断。预审没过，资料还在供应商手里。', '不符合'],
    ['node not started, auditing', summary({ can_submit: false, block: { code: 'node_not_started', message: NOT_STARTED }, submission: submission('accepted'), round: { ...round, state: 'running' } }), '本节点还没开始。第 2 轮正在审核。', null],
    ['not set up', summary(blocked('meego_space_not_configured')), words.meego_space_not_configured, null],
    ['auditing', summary({ submission: submission('accepted'), round: { ...round, state: 'running' } }), '第 2 轮正在审核。', null],
    ['waiting for approval', summary({ submission: submission('waiting') }), '已提交，等待空间管理员批准后开始审核。', null],
    ['not finished', summary({ round: { ...round, outcome: 'incomplete' } }), '第 2 轮没有审完，等供应商重新提交。', null],
    ['not met', summary({ round: { ...round, check_items: 2 }, field_conclusion: '不符合' }), '第 2 轮需修改 3 处，有 2 项待 SQE 判断。预审没过，资料还在供应商手里。', '不符合'],
    ['handed in', summary({ round: { ...round, supplier_items: 0 }, field_conclusion: '待审核', review: { pending: 1, decision: null, state: null }, ...done }), '第 2 轮有 1 项待 SQE 判断。已递交，等评审节点的负责人确认。', '待审核'],
    ['handed in, nothing to judge', summary({ round: { ...round, supplier_items: 0 }, field_conclusion: '符合', ...done }), '第 2 轮：已递交，等评审节点的负责人确认。', '符合'],
    ['released', summary({ round, field_conclusion: '人工放行', review: { pending: 5, decision: null, state: null }, ...done }), '第 2 轮有 5 项待 SQE 判断。已递交，等评审节点的负责人确认。', '人工放行'],
    ['passed, not handed in', summary({ round: { ...round, supplier_items: 0 }, field_conclusion: '符合', handin: handin('refused') }), '第 2 轮：预审已通过，递交节点还没完成。', '符合'],
    ['confirmed', summary({ round, field_conclusion: '待审核', review: { pending: 1, decision: 'approved', state: 'done' }, ...done }), '第 2 轮：SQE 已确认，完全认可。', '待审核'],
    ['confirmed, the review node not completed', summary({ round, field_conclusion: '待审核', review: { pending: 1, decision: 'conditional', state: 'node_pending' }, ...done }), '第 2 轮：SQE 已表态（条件认可），评审节点还没完成。', '待审核'],
    ['sent back', summary({ round, voided: { cause: 'returned' }, review: { pending: 1, decision: 'rejected', state: 'returned' }, ...done }), '第 2 轮：SQE 已退回，等供应商重新提交。', null],
    ['reopened', summary({ round, voided: { cause: 'reopened' }, ...done }), '第 2 轮：递交节点被退回，等供应商重新提交。', null],
    ['changed after the hand-in', summary({ round, voided: { cause: 'materials' }, ...done }), '第 2 轮：递交之后文件改过，结论已作废，等评审节点的负责人退回。', null],
    ['ended', summary({ round, field_conclusion: '符合', work_item: { ended: true } }), '工作项已结束。', '符合'],
  ];
  for (const [name, value, text, tag] of cases) {
    const shown = glance(value, reason);
    assert.equal(shown.text, text, name);
    assert.equal(shown.action, null, name);
    assert.equal(shown.tag?.text ?? null, tag, name);
    assert.equal(shown.returned || shown.release, false, name);
  }
});

test('a conclusion that no longer stands or is not written yet is not shown; colours follow the urgency', () => {
  assert.equal(show(summary({ round, field_conclusion: '不符合', materials: { count: 3, changed: true } })).tag, null);
  assert.equal(show(summary({ round: { ...round, settled: false }, field_conclusion: '符合' })).tag, null);
  assert.equal(show(summary({ round, submission: submission('waiting'), field_conclusion: '不符合' })).tag, null);
  assert.equal(show(summary({ round: { ...round, outcome: 'incomplete' } })).tone, 'warning');
  assert.equal(show(summary({ round, voided: { cause: 'returned' }, returned })).tone, 'warning');
  assert.equal(show(summary({ round, voided: { cause: 'reopened' } })).tone, 'warning');
  assert.equal(show(summary({ round, field_conclusion: '符合', handin: handin('unknown') })).spinning, true);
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
  assert.deepEqual(shown.action, { label: '提交', primary: false, disabled: false });
  assert.equal(shown.tag.text, '不符合');
  assert.deepEqual(show(summary({}), { unconfirmed: true }).action, { label: '提交', primary: true, disabled: false });
  // A lost receipt of a click that only completes the node keeps that click.
  assert.deepEqual(show(summary({ round, field_conclusion: '符合', can_complete: true }), { unconfirmed: true }).action, { label: '完成递交', primary: true, disabled: false });
});

test('the tag takes the option colour Feishu Project keeps', () => {
  assert.deepEqual(tagColor('red-1'), { color: 'red', solid: false });
  assert.deepEqual(tagColor('green-3'), { color: 'green', solid: true });
  assert.deepEqual(tagColor('light-blue-1'), { color: 'light-blue', solid: false });
  for (const unknown of [null, undefined, '', 'red', 'red-2', 'magenta-1']) assert.deepEqual(tagColor(unknown), { color: 'grey', solid: false }, String(unknown));
  assert.deepEqual(show(summary({ round, field_conclusion: '不符合', field_conclusion_color: 'red-1' })).tag, { text: '不符合', color: 'red', solid: false, afterReview: false });
});

test('the pre-review field follows a completed SQE decision in both node views', () => {
  for (const state of ['done', 'awaiting_node', 'completion_unverified', 'review_reopened']) {
    const value = summary({ round, node: { id: 'n', state: 'done' }, field_conclusion: '待审核', review: { pending: 0, decision: 'approved', state } });
    for (const line of [show(value), glance(value, reason)]) {
      assert.equal(line.tag.text, '待审核');
      assert.equal(line.tag.afterReview, state === 'done');
    }
  }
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
    // Completing the node was asked for and nothing is known of it yet.
    [summary({ round, handin: { state: 'unknown', reason: null, node: null } }), true],
    [summary({ round, handin: { state: 'refused', reason: null, node: null } }), false],
    [summary({ round, handin: { state: 'done', reason: null, node: null } }), false],
  ];
  for (const [value, expected] of cases) assert.equal(moving(value), expected, JSON.stringify([value.submission, value.round, value.writeback, value.handin]));
});

test('each state draws the round\'s items or not; only a round to fix opens them', () => {
  const kept = { items_round: 'r', writeback: 'done' };
  const cases = [
    ['handed in', summary({ ...kept, round, node: { id: 'n', state: 'done' }, field_conclusion: '符合' }), 'collapsed'],
    ['sent back', summary({ ...kept, round, voided: { cause: 'returned' }, returned }), 'collapsed'],
    ['reopened', summary({ ...kept, round, voided: { cause: 'reopened' } }), 'collapsed'],
    ['passed, the node still to complete', summary({ ...kept, round, field_conclusion: '符合', can_complete: true }), 'hidden'],
    ['released, the node still to complete', summary({ ...kept, round, field_conclusion: '人工放行', can_complete: true }), 'collapsed'],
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

test('a handed-in round skips the list only when its own saved opinion counts zero supplier items', () => {
  const done = { node: { id: 'n', state: 'done' }, items_round: 'r', writeback: 'done' };
  const empty = { ...round, supplier_items: 0, check_items: 1 };
  assert.equal(show(summary({ ...done, round: empty })).items, 'hidden');
  for (const changes of [{ check_items: null }, { check_items: undefined }, { supplier_items: null }, { id: 'other' }, { settled: undefined }, { outcome: null }]) {
    assert.equal(show(summary({ ...done, round: { ...empty, ...changes } })).items, 'collapsed');
  }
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

test('a round to fix says both of its numbers: what to change, and how much waits for SQE', () => {
  const failed = extra => summary({ field_conclusion: '不符合', round, ...extra });
  assert.equal(show(failed({ review: { pending: 2, decision: null, state: null } })).text,
    '第 2 轮需修改 3 处，另有 2 项待 SQE 判断。改好后在对应的栏里换上新文件，再点「提交」。');
  // Nothing waits: nothing is said of it.
  assert.equal(show(failed({ review: { pending: 0, decision: null, state: null } })).text, NOT_MET);
  assert.equal(show(failed({})).text, NOT_MET);
  // A conclusion with no items to list still says how much waits.
  assert.equal(show(failed({ round: { ...round, supplier_items: 0 }, review: { pending: 1, decision: null, state: null } })).text,
    '结论为不符合，原因见评论和「PPAP 审核意见」，另有 1 项待 SQE 判断。改好后再点「提交」。');
  // It is a number for everyone, the review node's owner included: 「放行」 comes with it, not instead of it.
  const owner = show(failed({ can_release: true, review: { pending: 2, decision: null, state: null } }));
  assert.ok(owner.text.includes('需修改 3 处') && owner.text.includes('另有 2 项待 SQE 判断') && owner.release);
});

test('a completion whose fate is unknown keeps 「完成递交」 when the person may complete the node, and never spins on', () => {
  const unknown = extra => summary({ field_conclusion: '符合', round, handin: handin('unknown'), ...extra });
  const offered = show(unknown({ can_complete: true, can_submit: false }));
  assert.equal(offered.text, '预审已通过，没有确认本节点是否已完成。可以再点「完成递交」，不会重新审核。');
  assert.deepEqual(offered.action, { label: '完成递交', primary: true, disabled: false });
  assert.equal(offered.spinning, false);
  assert.equal(show(unknown({ can_complete: true, field_conclusion: '人工放行' })).text.startsWith('已放行，没有确认本节点是否已完成。'), true);
  // PPAP is still at it: nothing to click, read again shortly.
  const waiting = show(unknown({ can_complete: false }));
  assert.equal(waiting.text, '预审已通过，正在完成本节点。');
  assert.equal(waiting.action, null);
  assert.equal(waiting.spinning, true);
  assert.equal(moving(unknown({ can_complete: true })), true);
});

test('a submission that did not start still lists what SQE sent back', () => {
  const stopped = extra => summary({ round, voided: { cause: 'returned' }, submission: submission('blocked', { reason_code: 'attachment_unreadable', reason: '附件《TRACE.pdf》读不到，这次没有开始审核，请检查附件后重新提交。' }), ...extra });
  const shown = show(stopped({ returned }));
  // PPAP's own sentence names the file.
  assert.equal(shown.text, '附件《TRACE.pdf》读不到，这次没有开始审核，请检查附件后重新提交。');
  assert.equal(shown.returned, true);
  assert.deepEqual(shown.action, { label: '提交', primary: false, disabled: false });
  assert.equal(show(stopped({ returned: null })).returned, false);
  assert.equal(show(stopped({ returned: { items: [] } })).returned, false);
});

test('Feishu Project not readable just now is said as PPAP says it, with reading again as the only action', () => {
  const sentence = '暂时读不到飞书项目，请稍后再点。';
  const unreadable = extra => summary({ can_submit: false, block: { code: 'meego_unavailable', message: sentence }, ...extra });
  const again = { label: '刷新', primary: false, disabled: false, reload: true };
  // Whatever an earlier read left behind, nothing is offered as if the node and the conclusion were known.
  for (const extra of [{}, { field_conclusion: '符合', round, can_complete: true }, { field_conclusion: '不符合', round, can_release: true }, { round, returned }]) {
    const shown = show(unreadable(extra));
    assert.equal(shown.text, sentence);
    assert.deepEqual(shown.action, again);
    assert.equal(shown.release, false);
    assert.equal(shown.returned, false);
    assert.ok(!shown.text.includes('将审核'));
  }
  // Without PPAP's sentence the control has its own.
  assert.equal(show(unreadable({ block: { code: 'meego_unavailable', message: null } })).text, '暂时读不到飞书项目，请稍后再点「刷新」。');
  // PPAP's own codes for it: the conclusion or the workflow not read, the control's node not recognised.
  for (const [code, words] of [['meego_unreadable', sentence], ['node_not_recognized', '认不出这个控件所在的节点，这次没有提交，请刷新页面后再点。']]) {
    const shown = show(unreadable({ block: { code, message: words }, field_conclusion: '符合', round, can_complete: false }));
    assert.equal(shown.text, words);
    assert.deepEqual(shown.action, again);
  }
  // The same for whoever only reads here.
  const read = glance(unreadable({ mode: 'readonly', field_conclusion: '待审核', round }), reason);
  assert.equal(read.text, sentence);
  assert.deepEqual(read.action, again);
  // A click whose receipt is unknown is still asked again as a submission, not as a refresh.
  assert.deepEqual(show(unreadable({}), { unconfirmed: true }).action, { label: '提交', primary: true, disabled: false });
});

test('only an outstanding source check keeps a restricted completed round polling', () => {
  const limited = summary({ evidence_limited: true, can_submit: false, submission: submission('accepted') });
  assert.equal(moving(limited), false);
  assert.equal(show(limited).action.reload, true);
  const checking = { ...limited, checking_materials: true };
  assert.equal(moving(checking), true);
  for (const shown of [show(checking), glance(checking, reason)]) {
    assert.equal(shown.text, '正在核对当前资料。');
    assert.equal(shown.spinning, true);
    assert.equal(shown.action, null);
  }
  const ready = { ...limited, can_submit: true, audit_points: 1500 };
  assert.equal(show(ready).text.match(/3 份文件/g)?.length, 1);
  assert.match(show(ready).text, /1500 点/);
  assert.equal(show(ready).action.label, '提交');
  assert.equal(show(ready).action.disabled, false);
});

test('unconfirmed return gives the supplier and observers a live status without a resubmission action', () => {
  const value = summary({ round, node: { id: 'n', state: 'done' }, handin: handin('done'),
    voided: { cause: 'returned' }, review: { decision: 'rejected', state: 'writing', pending: 1 } });
  for (const visible of [show(value), glance(value, reason)]) {
    assert.equal(visible.text, 'SQE 已决定退回，系统正在核对递交节点。');
    assert.equal(visible.action, null);
  }
  assert.equal(moving(value), true);
});
