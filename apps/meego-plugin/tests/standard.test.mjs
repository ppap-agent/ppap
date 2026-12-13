import assert from 'node:assert/strict';
import { test } from 'node:test';
import { forStandard, problems, settingsOf } from '../src/features/configuration/settings.ts';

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

test('recognition reads a current native select field without mapping its options', () => {
  const field = { field_key: 'decision', type: 'select', options: [{ value: 'yes' }, { value: 'no' }] };
  const settings = settingsOf({ customer: 'UAES', bound: {}, refs: {}, review: { approval_field_key: 'decision' } }, [], []);
  assert.deepEqual(settings.review_fields, { approval_field_key: 'decision' });
  assert.equal(problems(settings, new Map(), [field]).size, 0);
  assert.ok(problems(settings, new Map(), []).has('review:approval_field_key'));
  assert.ok(problems(settings, new Map(), [{ ...field, type: 'attachment' }]).has('review:approval_field_key'));
  const unbound = { ...settings, review_fields: { approval_field_key: null } };
  assert.equal(problems(unbound, new Map(), []).size, 0);
});
