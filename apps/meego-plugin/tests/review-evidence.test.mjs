import assert from 'node:assert/strict';
import test from 'node:test';
import { canCite, citationKey, frozenReviewFiles, machineReviewCitations } from '../src/features/ppap_tab/review-evidence.ts';

const row = (id, selection = 'selected') => ({ selection, file: { id } });
const task = {
  round_id: 'round',
  confirmation_scope: { target_file_version_ids: ['target'], reference_file_version_ids: ['ref'], excluded_files: [{file_version_id: 'excluded', reason: 'out'}] },
  files: [row('target'), row('ref'), row('excluded', 'removed'), row('live')],
};

test('a citation can only point to selected, authorized target and reference versions in the frozen round', () => {
  assert.deepEqual(frozenReviewFiles(task).map(row => row.file.id), ['target','ref']);
  assert.deepEqual(frozenReviewFiles({ ...task, round_id: null }), []);
  assert.deepEqual(frozenReviewFiles({ ...task, confirmation_scope: null }), []);
  const ids = new Set(frozenReviewFiles(task).map(row => row.file.id));
  assert.equal(canCite({ file_version_id:'ref', location:'第 1 页', excerpt:'18.5 mm' }, ids), true);
  assert.equal(canCite({ file_version_id:'live', location:'第 1 页', excerpt:'18.5 mm' }, ids), false);
  assert.equal(canCite({ file_version_id:'ref', location:'第 1 页', excerpt:' ' }, ids), false);
  assert.equal(canCite({ file_version_id:'ref', location:'第 1 页', excerpt:'🧮'.repeat(4000) }, ids), true);
  assert.equal(canCite({ file_version_id:'ref', location:'第 1 页', excerpt:'🧮'.repeat(4001) }, ids), false);
});

test('only located exact machine evidence in scope is suggested, with duplicates collapsed', () => {
  const located = { file_version_id:'ref', label:'第 1 页', locator:{kind:'pdf_page',page:1}, excerpt:'18.5 mm' };
  const suggestions = machineReviewCitations([
    located, { ...located }, { ...located, file_version_id:'live' },
    { ...located, locator:null, label:'近似位置' },
  ], new Set(['target','ref']));
  assert.deepEqual(suggestions, [{ file_version_id:'ref', location:'第 1 页', excerpt:'18.5 mm' }]);
  assert.notEqual(citationKey(suggestions[0]), citationKey({ ...suggestions[0], file_version_id:'target' }));
});
