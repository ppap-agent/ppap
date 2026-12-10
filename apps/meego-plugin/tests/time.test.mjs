import assert from 'node:assert/strict';
import { test } from 'node:test';
import { beijingDay } from '../src/shared/time.ts';

test('the day is Beijing’s, not the UTC day PPAP sends', () => {
  assert.equal(beijingDay('2026-12-09T23:30:00+00:00'), '2026-12-10');
  assert.equal(beijingDay('2026-12-10T15:59:59Z'), '2026-12-10');
  assert.equal(beijingDay('2026-12-10T16:00:00Z'), '2026-12-11');
});
