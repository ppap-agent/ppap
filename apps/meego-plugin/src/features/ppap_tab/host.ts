import type { Item } from './data';
import type { WorkspaceTarget } from './Workspace';

export const REVIEW_ENTRY = 'ppapReview';

export type EntryContext = {
  item: Item;
  initial?: WorkspaceTarget;
};

export type Host = {
  read: () => Promise<EntryContext>;
  desktopTab: boolean;
  close?: () => Promise<void>;
};

export function isMobileHost() {
  return /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent)
    || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
}

export function workItem(value: unknown): Item {
  if (!value || typeof value !== 'object') throw new Error('work_item_context_missing');
  const { spaceId, workObjectId, workItemId } = value as Record<string, unknown>;
  const id = typeof workItemId === 'number' && Number.isSafeInteger(workItemId) ? String(workItemId) : workItemId;
  if (typeof spaceId !== 'string' || !spaceId || typeof workObjectId !== 'string' || !workObjectId
    || typeof id !== 'string' || !/^[1-9]\d*$/.test(id)) throw new Error('work_item_context_missing');
  return { project_key: spaceId, work_item_type_key: workObjectId, work_item_id: id };
}

export function reviewContext(value: unknown): EntryContext {
  if (!value || typeof value !== 'object') throw new Error('work_item_context_missing');
  const { item, initial } = value as Partial<EntryContext>;
  if (!item || initial?.view !== 'attention'
    || ![initial.taskId, initial.roundId, initial.fileId, initial.clauseId].every(id => typeof id === 'string' && id.length > 0)) {
    throw new Error('work_item_context_missing');
  }
  return {
    item: workItem({ spaceId: item.project_key, workObjectId: item.work_item_type_key, workItemId: item.work_item_id }),
    initial: { view: 'attention', taskId: initial.taskId, roundId: initial.roundId, fileId: initial.fileId, clauseId: initial.clauseId },
  };
}
