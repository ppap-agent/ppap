import assert from 'node:assert/strict';
import { test } from 'node:test';
import { noRoundLabel, noConclusionLabel, conclusionLabel, pendingNote } from '../src/shared/audit-display.ts';

test('unstarted, missing result and a recorded unknown are distinct; none is passing', () => {
  assert.equal(new Set([noRoundLabel, noConclusionLabel, conclusionLabel.UNKNOWN, conclusionLabel.PASS]).size, 4);
});

test('a file note distinguishes settled facts from its machine-only result', () => {
  const audit = {
    conclusion: 'UNKNOWN', confirmed_conclusion: 'PASS',
    counts: { unknown_count: 2, not_covered_count: 1 },
    checks: [{ outcome: 'PASS' }, { outcome: 'uncovered' }],
  };
  assert.equal(pendingNote(audit), '另 1 项待审核');
  assert.equal(pendingNote(audit, true), '');
});
