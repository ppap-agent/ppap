// This address carries a locator, never authorization. Both endpoints check the signed-in user's access.
export type MeegoIntakeAddress = {project_key: string; work_item_type_key: string; work_item_id: string};
const key = 'meegoWorkItem';
const segment = /^[A-Za-z0-9_-]{1,128}$/;
export function readMeegoIntakeAddress(url: URL): MeegoIntakeAddress | null {
  // The existing recognition controller records its task/request address before the POST.
  // Keep this locator on that preparation receipt, not on an ordinary existing-task link.
  if (url.pathname !== '/tasks/new' && !(/^\/tasks\/[^/]+$/.test(url.pathname) && url.searchParams.has('recognitionRequest'))) return null;
  const value = url.searchParams.get(key);
  const parts = value?.split('/') ?? [];
  if (parts.length !== 3 || !parts.every(part => segment.test(part)) || !/^[1-9][0-9]*$/.test(parts[2])) return null;
  return {project_key: parts[0], work_item_type_key: parts[1], work_item_id: parts[2]};
}
export function meegoWebIntakePath(item: MeegoIntakeAddress) {
  return '/integrations/meego/work-items/' + [item.project_key, item.work_item_type_key, item.work_item_id].map(encodeURIComponent).join('/') + '/web-intake';
}
export function meegoWebIntakeLink(webUrl: string, item: MeegoIntakeAddress) {
  const target = new URL('/tasks/new', webUrl);
  target.searchParams.set(key, [item.project_key, item.work_item_type_key, item.work_item_id].join('/'));
  const entry = new URL('/enter-current', webUrl);
  entry.searchParams.set('return_to', target.href);
  return entry.href;
}
