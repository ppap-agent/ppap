import assert from 'node:assert/strict';
import { test } from 'node:test';
import { byFile, emptyDraft, forecast, missing, overall, payload, progress, ready, result } from '../src/features/ppap_node/review.ts';

const keys = ['2-S1', '2-S2'];
const chosen = (first, second, extra = {}) => ({
  ...emptyDraft(),
  choices: { ...(first ? { '2-S1': { stance: first, words: '' } } : {}), ...(second ? { '2-S2': { stance: second, words: '' } } : {}) },
  ...extra,
});
const own = (extra = {}) => ({ id: 'own-1', text: '反应计划待补', field_key: null, stance: 'approved', words: '', ...extra });
const plain = { category: { type: null }, deadline: false, list: false, fields: [] };
const customer = {
  category: { type: 'select', options: [{ label: '供应商原因', value: 'opt_supplier' }, { label: '客户原因', value: 'opt_customer' }] },
  deadline: true, list: true, fields: [{ field_key: 'field_cp', name: '7. 控制计划' }],
};

test('the whole result is the strictest stance taken; with nothing to judge it is a full approval', () => {
  assert.equal(overall([]), 'approved');
  assert.equal(overall(['approved', 'approved']), 'approved');
  assert.equal(overall(['approved', 'conditional', 'approved']), 'conditional');
  assert.equal(overall(['conditional', 'rejected', 'approved']), 'rejected');
  // An item without a stance does not make the result milder or stricter.
  assert.equal(overall([null, 'conditional', undefined]), 'conditional');
});

test('the result is shown once every item has a stance; a rejection is certain as soon as one item has it', () => {
  assert.equal(result(keys, emptyDraft()), null);
  assert.equal(result(keys, chosen('approved', null)), null);
  assert.equal(result(keys, chosen('conditional', null)), null);
  assert.equal(result(keys, chosen('rejected', null)), 'rejected');
  assert.equal(result(keys, chosen('approved', 'approved')), 'approved');
  assert.equal(result(keys, chosen('approved', 'conditional')), 'conditional');
  // An added item counts as any other: without its stance the result is not known yet.
  assert.equal(result(keys, chosen('approved', 'approved', { added: [own({ stance: null })] })), null);
  assert.equal(result(keys, chosen('approved', 'approved', { added: [own({ stance: 'conditional' })] })), 'conditional');
  // Nothing to judge: confirming is a full approval. Files changed after the hand-in: only a rejection.
  assert.equal(result([], emptyDraft()), 'approved');
  assert.equal(result(keys, emptyDraft(), true), 'rejected');
  assert.deepEqual(progress(keys, chosen('approved', null, { added: [own({ stance: null })] })), { chosen: 1, total: 3 });
});

test('「确认」 waits for every stance, a sentence with each rejection, and what a conditional approval needs', () => {
  assert.equal(ready([], emptyDraft(), plain), true);
  assert.equal(missing(keys, emptyDraft(), plain), '还有 2 项没有表态。');
  assert.equal(missing(keys, chosen('approved', null), plain), '还有 1 项没有表态。');
  assert.equal(ready(keys, chosen('approved', 'approved'), plain), true);
  // A rejection needs its sentence to the supplier; blanks are not one.
  const rejected = chosen('approved', 'rejected');
  assert.equal(missing(keys, rejected, plain), '不认可的项要写一句给供应商的话。');
  rejected.choices['2-S2'].words = '   ';
  assert.equal(ready(keys, rejected, plain), false);
  rejected.choices['2-S2'].words = '请补上文字说明';
  assert.equal(ready(keys, rejected, plain), true);
  // A reservation may go without a sentence.
  assert.equal(ready(keys, chosen('approved', 'conditional'), plain), true);
  // An added item needs its text and its stance, and its sentence when rejected.
  assert.equal(missing(keys, chosen('approved', 'approved', { added: [own({ text: ' ' })] }), plain), '自己补的那一项还没写内容。');
  assert.equal(missing(keys, chosen('approved', 'approved', { added: [own({ stance: null })] }), plain), '还有 1 项没有表态。');
  assert.equal(missing(keys, chosen('approved', 'approved', { added: [own({ stance: 'rejected' })] }), plain), '不认可的项要写一句给供应商的话。');
  assert.equal(ready([], { ...emptyDraft(), added: [own()] }, plain), true);
  assert.equal(missing([], { ...emptyDraft(), added: Array.from({ length: 51 }, (_, index) => own({ id: `own-${index}` })) }, plain), '自己补的最多 50 项。');
  assert.equal(missing(keys, chosen('approved', 'conditional', { choices: { '2-S1': { stance: 'approved', words: '' }, '2-S2': { stance: 'conditional', words: '字'.repeat(501) } } }), plain), '每句话最多 500 字。');
});

test('a conditional approval asks for the category and the deadline only where the space set those fields up', () => {
  const conditional = extra => chosen('approved', 'conditional', extra);
  assert.equal(missing(keys, conditional(), customer), '请选条件认可的分类。');
  assert.equal(missing(keys, conditional({ category: 'not-an-option' }), customer), '请选条件认可的分类。');
  assert.equal(missing(keys, conditional({ category: 'opt_supplier' }), customer), '请填条件认可的截止日期。');
  assert.equal(missing(keys, conditional({ category: 'opt_supplier', deadline: '2027-02-30' }), customer), '请填条件认可的截止日期。');
  assert.equal(ready(keys, conditional({ category: 'opt_supplier', deadline: '2027-01-10' }), customer), true);
  assert.equal(missing(keys, conditional(), { ...plain, category: { type: 'text' } }), '请填条件认可的分类。');
  assert.equal(ready(keys, conditional({ category: '供应商原因' }), { ...plain, category: { type: 'text' } }), true);
  assert.equal(ready(keys, conditional(), plain), true);
  // Neither is asked for a full approval or a rejection.
  assert.equal(ready(keys, chosen('approved', 'approved'), customer), true);
  const rejected = chosen('conditional', 'rejected');
  rejected.choices['2-S2'].words = '请重新提交';
  assert.equal(ready(keys, rejected, customer), true);
});

test('files changed after the hand-in leave one sentence to write, and nothing else is sent', () => {
  assert.equal(missing(keys, emptyDraft(), customer, true), '写一句话，告诉供应商为什么退回。');
  assert.equal(ready(keys, { ...emptyDraft(), note: '  ' }, customer, true), false);
  const draft = { ...chosen('approved', 'approved'), note: ' 递交后文件有改动，请重新提交 ' };
  assert.equal(ready(keys, draft, customer, true), true);
  assert.deepEqual(payload(keys, draft, customer, true), { note: '递交后文件有改动，请重新提交' });
});

test('the request carries every stance, words only with a reservation or a rejection, and the conditional fields only then', () => {
  const draft = {
    ...emptyDraft(),
    choices: { '2-S1': { stance: 'conditional', words: ' 下次变更时补 ' }, '2-S2': { stance: 'approved', words: '写过又改回认可' } },
    added: [own({ text: ' 控制计划的反应计划待下次变更时补充 ', stance: 'conditional', field_key: 'field_cp' }), own({ id: 'own-2', text: '另一条' })],
    category: 'opt_supplier', deadline: '2027-01-10',
  };
  assert.deepEqual(payload(keys, draft, customer), {
    items: [{ key: '2-S1', stance: 'conditional', words: '下次变更时补' }, { key: '2-S2', stance: 'approved' }],
    added: [{ text: '控制计划的反应计划待下次变更时补充', stance: 'conditional', field_key: 'field_cp' }, { text: '另一条', stance: 'approved' }],
    category: 'opt_supplier', deadline: '2027-01-10',
  });
  // Left over from a stance since changed: neither goes with a full approval, nor where the space has no such field.
  const approved = { ...draft, choices: { '2-S1': { stance: 'approved', words: '' }, '2-S2': { stance: 'approved', words: '' } }, added: [] };
  assert.deepEqual(payload(keys, approved, customer), { items: [{ key: '2-S1', stance: 'approved' }, { key: '2-S2', stance: 'approved' }], added: [] });
  assert.deepEqual(Object.keys(payload(keys, draft, plain)), ['items', 'added']);
  assert.deepEqual(payload([], emptyDraft(), customer), { items: [], added: [] });
});

test('what 「确认」 will do is said before the click', () => {
  assert.match(forecast('approved', customer), /以你的身份提交本次评审/);
  assert.doesNotMatch(forecast('approved', customer), /并完成本节点/);
  assert.match(forecast('conditional', customer), /条件认可清单.*以你的身份提交本次评审/);
  assert.doesNotMatch(forecast('conditional', plain), /清单/);
  assert.match(forecast('rejected', customer), /退回给供应商/);
  assert.match(forecast('rejected', customer, true), /供应商.*原因.*重新提交/);
  assert.match(forecast('conditional', customer, false, true), /清单.*个人确认/);
  assert.doesNotMatch(forecast('rejected', customer, false, true), /个人确认/);
  assert.equal(forecast(null, customer), '');
});

test('a shared filename cannot put distinct originals under a single decision heading', () => {
  const items = ['3-S1', '3-S2'].map(key => ({ key, file: 'CP.xlsx', document: '控制计划', field_name: null }));
  const groups = byFile(items, { audited: ['CP.xlsx'], references: ['CP.xlsx'] });
  assert.deepEqual(groups.map(group => group.items.map(row => row.key)), [['3-S1'], ['3-S2']]);
  assert.ok(groups.every(group => group.ambiguous));
});

test('items are grouped by file in the order PPAP lists them; the title names the field all of them sit in', () => {
  const item = (key, document, file, field_name) => ({ key, number: key, document, file, field_name, location: '', text: key });
  const groups = byFile([
    item('1', '控制计划', 'CP.xlsx', '7. 控制计划'), item('2', '零件提交保证书', 'PSW.pdf', '18. PSW'),
    item('3', '控制计划', 'CP.xlsx', '7. 控制计划'), item('4', '控制计划', 'CP-2.xlsx', null), item('5', '缺少的文件', null, null),
  ]);
  assert.deepEqual(groups.map(group => [group.document, group.file, group.field_name, group.items.map(entry => entry.key)]), [
    ['控制计划', 'CP.xlsx', '7. 控制计划', ['1', '3']], ['零件提交保证书', 'PSW.pdf', '18. PSW', ['2']],
    ['控制计划', 'CP-2.xlsx', null, ['4']], ['缺少的文件', null, null, ['5']],
  ]);
});
