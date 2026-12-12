import assert from 'node:assert/strict';
import { test } from 'node:test';
import { forStandard, problems, review } from '../src/features/configuration/settings.ts';

test('compatible bindings survive a change of standard and an incompatible field is never repurposed silently', () => {
  const row = (field_key, type_code, reference = false) => ({ field_key, type_code, reference });
  const cp = row('control', 'CP');
  const drawing = row('drawing', 'DR', true);
  const saved = { type_fields: [cp, drawing, row('sample', 'old')] };
  const proposals = [row('sample', 'new'), row('other', 'CP'), drawing];
  const next = forStandard(saved, proposals, [{ code: 'CP' }, { code: 'new' }], [{ code: 'DR' }]);
  assert.deepEqual(next.retained, [cp, drawing]);
  assert.deepEqual(next.guesses, []);
});

test('a binary destination cannot represent conditional approval', () => {
  const mapped = review({ approval_field_key: 'decision', approved_option: 'yes', rejected_option: 'no' });
  const field = { field_key: 'decision', type: 'select', options: [{ value: 'yes' }, { value: 'no' }] };
  const issues = () => problems({ review_fields: mapped, type_fields: [] }, new Map(), [field]);
  assert.ok(issues().size);
  field.options.push({ value: 'conditional' });
  assert.ok(issues().size);
  mapped.conditional_option = 'conditional';
  assert.equal(issues().size, 0);
});
