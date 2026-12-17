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
    ...['cp', 'file', 'report'].map(key => field(key, 'multi_file')),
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

test('a report can use a dedicated attachment outside the input node but cannot become an audit or comparison input', () => {
  const withReport = report => ({ ...uaes, outputs: { ...outputs, report } });
  const next = withReport('report');
  assert.equal(problem(plan, next), '');
  assert.ok(sameInputs(uaes, next));
  assert.ok(!same(uaes, next));
  for (const key of ['cp', 'file', 'review', 'missing']) assert.ok(problem(plan, withReport(key)));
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

test('changing the delivery destination keeps the same inputs, changing the material scope does not', () => {
  const next = { ...uaes, outputs: { ...outputs, feedback: {} } };
  assert.ok(sameInputs(uaes, next));
  assert.ok(!same(uaes, next));
  assert.ok(!sameInputs(uaes, { ...uaes, type_fields: [cp] }));
  assert.ok(!sameInputs(uaes, { ...uaes, type_fields: [cp, input('other', '图纸', true)] }));
  const cpOnly = { ...uaes, type_fields: [cp] };
  assert.ok(!sameInputs(cpOnly, { ...cpOnly, customer: 'li' }));
});
