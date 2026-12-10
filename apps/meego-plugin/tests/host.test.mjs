import assert from 'node:assert/strict';
import { test } from 'node:test';
import { itemPath, workItem } from '../src/shared/host.ts';

test('control and work-item button resolve the same work item; a form of a work item not yet created fails', () => {
  const sdk = { spaceId: 'space', workObjectId: 'type', workItemId: 8 };
  assert.deepEqual(workItem(sdk), { project_key: 'space', work_item_type_key: 'type', work_item_id: '8' });
  assert.deepEqual(workItem({ ...sdk, nodeId: 'node' }), workItem(sdk));
  assert.throws(() => workItem({ ...sdk, workItemId: undefined }), /work_item_context_missing/);
  assert.equal(itemPath(workItem({ ...sdk, workObjectId: 'a/b' })), '/integrations/meego/work-items/space/a%2Fb/8');
});
