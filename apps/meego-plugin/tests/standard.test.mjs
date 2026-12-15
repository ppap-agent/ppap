import assert from 'node:assert/strict';
import { test } from 'node:test';
import { emptySettings, problem, same, sameInputs, sameScope } from '../src/features/configuration/settings.ts';

const option = (key) => ({ key, name: key });
const field = (field_key, type) => ({ field_key, type, name: field_key });
const type = (code) => ({ code, name: code });
const plan = {
  customers: [
    { code: 'nio', types: [type('T01a'), type('T11')], reference_kinds: [] },
    { code: 'li', types: [type('T01'), type('T11')], reference_kinds: [] },
    { code: 'uaes', types: [type('T11')], reference_kinds: [type('图纸')] },
  ],
  catalog: ['cp', 'file', 'other'].map(key => field(key, 'attachment')),
  output_catalog: [
    { ...field('quality', 'select'), options: ['ok', 'bad', 'manual'].map(option) },
    ...['feedback', 'review', 'issues'].map(key => field(key, 'multi_text')),
  ],
};
const outputs = {
  conclusion: { field_key: 'quality', options: { PASS: 'ok', NG: 'bad', UNKNOWN: 'manual' } },
  checks: 'review', opinion: 'issues', feedback: { cp: 'feedback' },
};
const input = (field_key, type_code, reference = false) => ({ field_key, type_code, reference });
const cp = input('cp', 'T11');
const drawing = input('file', '图纸', true);
const uaes = { customer: 'uaes', outputs, type_fields: [cp, drawing] };

test('every standard starts without bindings and limits purposes to its own catalog', () => {
  for (const [customer, type_code] of [['li', 'T01'], ['nio', 'T01a'], ['uaes', 'T11']]) {
    const initial = emptySettings(customer);
    assert.deepEqual(initial.type_fields, []);
    assert.ok(problem(plan, initial));
    const settings = { customer, outputs, type_fields: [input('cp', type_code)] };
    assert.equal(problem(plan, settings), '');
    assert.ok(problem(plan, { ...settings, type_fields: [input('cp', customer === 'li' ? 'T01a' : 'T01')] }));
  }
});

test('each actual field has one purpose, only references allow multiple sources', () => {
  assert.equal(problem(plan, { ...uaes, type_fields: [cp, drawing, input('other', '图纸', true)] }), '');
  for (const type_fields of [[drawing], [cp, input('cp', '图纸', true)], [cp, input('file', 'T11')], [cp, input('absent', '图纸', true)]])
    assert.ok(problem(plan, { ...uaes, type_fields }));
});

test('writeback needs separate compatible destinations and three distinct options', () => {
  assert.equal(problem(plan, uaes), '');
  for (const change of [
    { checks: 'quality' }, { checks: 'issues' }, { feedback: { cp: 'review' } }, { feedback: { file: 'feedback' } },
    { conclusion: { ...outputs.conclusion, options: { ...outputs.conclusion.options, UNKNOWN: 'bad' } } },
    { conclusion: { ...outputs.conclusion, options: { ...outputs.conclusion.options, PASS: 'stale' } } },
  ]) assert.ok(problem(plan, { ...uaes, outputs: { ...outputs, ...change } }));
});

test('a read-back must match the complete binding, including node and option identity', () => {
  const node = { kind: 'node', template_id: 'a', node_id: 'upload' };
  assert.ok(!sameScope(node, { ...node, template_id: 'b' }));
  assert.ok(!sameScope(node, { ...node, node_id: 'another' }));
  assert.ok(!sameScope(node, { kind: 'work_item' }));
  assert.ok(same(uaes, { ...uaes, type_fields: [drawing, cp] }));
  assert.ok(!same(uaes, { ...uaes, outputs: { ...outputs, feedback: {} } }));
  assert.ok(!same(uaes, { ...uaes, outputs: { ...outputs, conclusion: { ...outputs.conclusion, options: { PASS: 'bad', NG: 'ok', UNKNOWN: 'manual' } } } }));
});

test('C-class handoff binds explicit, independent fields and changes which audit can be delivered', () => {
  const available = {
    ...plan,
    output_catalog: [...plan.output_catalog, { ...field('grade', 'select'), options: ['a', 'b', 'c'].map(option) }],
    basis_catalog: ['part', 'product', 'grade', 'quality'].map(option),
  };
  const handoff = { class_field: 'grade', class_options: { A: 'a', B: 'b', C: 'c' }, sqe_role: 'sqe', basis_fields: ['part', 'product'] };
  const configured = change => ({ ...uaes, outputs: { ...outputs, handoff: { ...handoff, ...change } } });
  assert.equal(problem(available, configured({})), '');
  for (const change of [
    { class_field: 'quality' }, { class_options: { A: 'a', B: 'b', C: 'a' } }, { sqe_role: '' },
    ...[[], ['part', 'part'], ['grade'], ['quality'], ['unknown']].map(basis_fields => ({ basis_fields })),
  ]) assert.ok(problem(available, configured(change)));
  assert.ok(!sameInputs(uaes, configured({})));
  const original = configured({ basis_fields: ['part', 'product', 'factory'] });
  assert.ok(same(original, configured({ basis_fields: ['part', 'factory', 'product'] })));
  assert.ok(!sameInputs(original, configured({ basis_fields: ['factory', 'part', 'product'] })));
  assert.ok(!sameInputs(original, configured({ basis_fields: ['part', 'product'] })));
  for (const change of [{ basis_fields: ['product', 'part'] }, { sqe_role: 'another' }, { class_options: { A: 'b', B: 'a', C: 'c' } }]) {
    assert.ok(!sameInputs(configured({}), configured(change)));
    assert.ok(!same(configured({}), configured(change)));
  }
});
