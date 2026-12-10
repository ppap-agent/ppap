import assert from 'node:assert/strict';
import { test } from 'node:test';
import { beijingDay, beijingMinute } from '../src/shared/time.ts';

test('the day is Beijing’s, not the UTC day PPAP sends', () => {
  assert.equal(beijingDay('2026-12-09T23:30:00+00:00'), '2026-12-10');
  assert.equal(beijingDay('2026-12-10T15:59:59Z'), '2026-12-10');
  assert.equal(beijingDay('2026-12-10T16:00:00Z'), '2026-12-11');
});

test('the minute is Beijing’s, on a 24-hour clock', () => {
  assert.equal(beijingMinute('2026-12-08T16:30:00Z'), '2026-12-09 00:30');
  assert.equal(beijingMinute('2026-12-10T05:07:59Z'), '2026-12-10 13:07');
});
