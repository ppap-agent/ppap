import assert from 'node:assert/strict';
import { test } from 'node:test';
import { moving, notes, outdated, shownConclusion, shownCounts, stateLine } from '../src/features/ppap_node/status.ts';

const round = { id: 'r', number: 2, state: 'completed', conclusion: '不符合', supplier_items: 3, customer_items: 1, finished_at: '2026-12-10T00:00:00Z' };
const submission = (state, extra = {}) => ({ request_id: 'q', state, reason_code: null, reason: null, submitted_at: '2026-12-10T00:00:00Z', submitted_by: '张三', ...extra });
const summary = extra => ({ configured: true, materials: { count: 3 }, submission: null, round: null, field_conclusion: null, can_submit: true, block: null, ...extra });
const reason = row => row.reason ?? '';

test('a release in the field stands for the finished round; a running round shows no conclusion', () => {
  assert.equal(shownConclusion(summary({ round })), '不符合');
  assert.equal(shownConclusion(summary({ round, field_conclusion: '人工放行' })), '人工放行');
  assert.equal(shownConclusion(summary({ round, field_conclusion: '符合' })), '不符合');
  assert.equal(shownConclusion(summary({ round: { ...round, state: 'running', conclusion: null }, field_conclusion: '人工放行' })), null);
  assert.equal(shownConclusion(summary({})), null);
  // A field still holding the result for earlier files is not this round's release.
  assert.equal(shownConclusion(summary({ round, field_conclusion: '人工放行', field_stale: true })), '不符合');
});

test('changed files ask for a new submission unless one made since is under way; a stale field is named', () => {
  const changed = { count: 4, changed: true };
  assert.deepEqual(notes(summary({ round, materials: changed })), ['资料在上次预审后有改动，请重新提交预审。']);
  assert.equal(outdated(summary({ round, materials: changed })), true);
  for (const state of ['preparing', 'waiting']) {
    // No call to submit again, but the conclusion shown is still the earlier files': not coloured, and said so.
    assert.deepEqual(notes(summary({ round, materials: changed, submission: submission(state) })), ['显示的是资料改动前那一轮的结论。'], state);
    assert.equal(outdated(summary({ round, materials: changed, submission: submission(state) })), true, state);
    assert.deepEqual(notes(summary({ round: { ...round, settled: false }, materials: changed, submission: submission(state) })), [], state);
  }
  assert.deepEqual(notes(summary({ round, materials: changed, submission: submission('blocked') })), ['资料在上次预审后有改动，请重新提交预审。']);
  // Files changed after the submission under way read them: that one will not be accepted.
  assert.deepEqual(notes(summary({ materials: { count: 4, submission_changed: true }, submission: submission('waiting') })), ['资料在提交后有改动，这次提交不会被受理，请重新提交预审。']);
  assert.deepEqual(notes(summary({ materials: { count: 4, submission_changed: true }, submission: submission('blocked') })), []);
  assert.deepEqual(notes(summary({ round, field_stale: true })), ['「PPAP 审核结论」里还是上一版资料的结果。']);
  assert.deepEqual(notes(summary({ round })), []);
});

test('a submission not yet accepted is newer than the round; an accepted one shows its round', () => {
  const cases = [
    [summary({}), '还没有提交预审', false],
    [summary({ round, submission: submission('preparing') }), '准备中：正在读取资料并核对', true],
    [summary({ round, submission: submission('waiting') }), '等待空间管理员批准', true],
    [summary({ round, submission: submission('blocked', { reason: '企业的 PPAP 点数不足' }) }), '未受理：企业的 PPAP 点数不足', false],
    [summary({ round: { ...round, state: 'running' }, submission: submission('accepted') }), '审核中', true],
    [summary({ round, submission: submission('accepted') }), '已完成', false],
    [summary({ submission: submission('accepted') }), '已受理，即将开始审核', true],
    [summary({ round, submission: submission('replaced') }), '已完成', false],
    [summary({ round: { ...round, state: 'failed' } }), '审核没有完成，可以重新提交', false],
    // Finished but its result not yet stored, or its writeback still going: the card keeps reading.
    [summary({ round: { ...round, settled: false } }), '审核完成，正在整理意见表', true],
    [summary({ round: { ...round, state: 'failed', settled: false } }), '审核没有完成，可以重新提交', true],
    [summary({ round: { ...round, settled: true } }), '已完成', false],
  ];
  for (const [value, text, polls] of cases) {
    assert.equal(stateLine(value, reason).text, text);
    assert.equal(moving(value), polls, text);
  }
});

test('until a finished round is settled its first conclusion and counts are not shown', () => {
  // As PPAP sends it: the machine's first figures are there before the opinion sheet is kept.
  for (const state of ['completed', 'failed']) {
    const settling = summary({ round: { ...round, state, conclusion: '符合', supplier_items: 0, customer_items: 0, settled: false } });
    assert.equal(shownConclusion(settling), null, state);
    assert.equal(shownCounts(settling), '', state);
  }
  assert.equal(shownConclusion(summary({ round: { ...round, settled: false }, field_conclusion: '人工放行' })), null);
  assert.equal(shownConclusion(summary({ round: { ...round, settled: true } })), '不符合');
  assert.equal(shownCounts(summary({ round: { ...round, settled: true } })), '需修改 3 处 · 需客户判断 1 处');
  assert.equal(shownCounts(summary({ round })), '需修改 3 处 · 需客户判断 1 处');
  assert.equal(shownCounts(summary({ round: { ...round, state: 'failed' } })), '');
  assert.equal(shownCounts(summary({ round: { ...round, state: 'running', supplier_items: null, customer_items: null } })), '');
});
