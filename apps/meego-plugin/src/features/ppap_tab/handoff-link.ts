export type TaskLinkTarget = {roundId?: string | null; fileId?: string | null; clauseId?: string | null};

/** Only frozen identifiers travel to the Web client. It reauthenticates and resolves the target from the authorized task. */
export function webTaskLink(webUrl: string, taskId: string, {roundId, fileId, clauseId}: TaskLinkTarget = {}): string {
  const target = new URL(`/tasks/${encodeURIComponent(taskId)}`, webUrl);
  if (roundId) target.searchParams.set('expectedRound', roundId);
  if (fileId) target.searchParams.set('file', fileId);
  if (clauseId) {
    target.searchParams.set('clause', clauseId);
    target.searchParams.set('focus', 'review');
  }
  const entry = new URL('/enter-current', webUrl);
  entry.searchParams.set('return_to', target.href);
  return entry.href;
}
