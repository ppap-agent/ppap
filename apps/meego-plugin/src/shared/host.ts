// What the Feishu Project host tells an entry about where it runs. Kept free of runtime imports so node tests can load it.

export type Item = { project_key: string; work_item_type_key: string; work_item_id: string };

export function isMobileHost() {
  return /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent)
    || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
}

/** The work item of a control, button or tab context; a form of a work item not yet created has none. */
export function workItem(value: unknown): Item {
  if (!value || typeof value !== 'object') throw new Error('work_item_context_missing');
  const { spaceId, workObjectId, workItemId } = value as Record<string, unknown>;
  const id = typeof workItemId === 'number' && Number.isSafeInteger(workItemId) ? String(workItemId) : workItemId;
  if (typeof spaceId !== 'string' || !spaceId || typeof workObjectId !== 'string' || !workObjectId
    || typeof id !== 'string' || !/^[1-9]\d*$/.test(id)) throw new Error('work_item_context_missing');
  return { project_key: spaceId, work_item_type_key: workObjectId, work_item_id: id };
}

export const itemPath = (item: Item) =>
  '/integrations/meego/work-items/' + [item.project_key, item.work_item_type_key, item.work_item_id].map(encodeURIComponent).join('/');
