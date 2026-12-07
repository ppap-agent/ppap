import type { Check, Citation, Task } from './model';

export const CITATION_LIMIT = 20;
export const CITATION_TEXT_LIMIT = 4000;

export function frozenReviewFiles(task: Task) {
  const scope = task.confirmation_scope;
  if (!task.round_id || !scope) return [];
  const included = new Set([...scope.target_file_version_ids, ...scope.reference_file_version_ids]);
  return task.files.filter(row => row.selection === 'selected' && included.has(row.file.id));
}

export const citationKey = (citation: Citation) =>
  JSON.stringify([citation.file_version_id, citation.location, citation.excerpt]);

export function canCite(citation: Citation, sources: ReadonlySet<string>) {
  return sources.has(citation.file_version_id) && [citation.location, citation.excerpt].every(value =>
    value.trim().length > 0 && Array.from(value).length <= CITATION_TEXT_LIMIT);
}

/** Suggestions only: none become a person's citations without their explicit selection. */
export function machineReviewCitations(items: Check['evidence'], sources: ReadonlySet<string>) {
  const options = new Map<string, Citation>();
  for (const item of items) {
    if (!item.locator || !item.label || !item.excerpt) continue;
    const citation = { file_version_id: item.file_version_id, location: item.label, excerpt: item.excerpt };
    if (canCite(citation, sources)) options.set(citationKey(citation), citation);
  }
  return [...options.values()];
}
