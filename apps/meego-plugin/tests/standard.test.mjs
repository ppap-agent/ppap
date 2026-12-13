import assert from 'node:assert/strict';
import { test } from 'node:test';
import { forStandard } from '../src/features/configuration/settings.ts';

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
