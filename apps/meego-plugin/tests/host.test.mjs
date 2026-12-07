import assert from 'node:assert/strict';
import { test } from 'node:test';
import { reviewContext, workItem } from '../src/features/ppap_tab/host.ts';

test('tab and work-item button resolve the same work item; a config-only context fails', () => {
  const sdk = { spaceId: 'space', workObjectId: 'type', workItemId: 8 };
  assert.deepEqual(workItem(sdk), { project_key: 'space', work_item_type_key: 'type', work_item_id: '8' });
  assert.deepEqual(workItem({ ...sdk, nodeId: 'node' }), workItem(sdk));
  assert.throws(() => workItem({ ...sdk, workItemId: undefined }), /work_item_context_missing/);
});

test('the host review opener keeps an exact frozen address and no incidental payload', () => {
  const item = workItem({ spaceId: 'space', workObjectId: 'type', workItemId: 8 });
  const initial = { view: 'attention', taskId: 'task', roundId: 'round', fileId: 'file', clauseId: 'clause' };
  assert.deepEqual(reviewContext({ item, initial: { ...initial, preview: 'payload' } }), { item, initial });
  for (const key of ['taskId', 'roundId', 'fileId', 'clauseId']) {
    assert.throws(() => reviewContext({ item, initial: { ...initial, [key]: null } }), /work_item_context_missing/);
    assert.throws(() => reviewContext({ item, initial: { ...initial, [key]: 1 } }), /work_item_context_missing/);
  }
});
