// Reading one work item's PPAP picture: its attachments, the enterprise's audits of it, and what
// decides the expected document types. Shared by the detail tab and the node card.
import type { CustomerCatalog, RegisteredCustomer, Rule } from './ledger';
import type { Attachment, AuditSummary, FactView, Task } from './model';
import { call } from './ppap';
import type { ItemSummary } from './summary';

export type Item = { project_key: string; work_item_type_key: string; work_item_id: string };
// The work item's PPAP AI node, when its flow has one; null when it has none. `outside`: a person
// completed it in Feishu Project, without PPAP's writeback or release.
export type AiNode = { status: 'idle' | 'running' | 'done' | 'stopped' | 'completed' | 'removed'; outside?: boolean } | null;
// Said the same way wherever the node is shown.
export const outsideText = '这个节点是在飞书项目里直接完成的，没有经过 PPAP 的写回或人工放行。';
// A person's release of a round's PPAP node; kept apart from the round's own conclusion.
export type Release = { by: string; reason: string; at: string };
export type WorkspaceView = 'history' | 'materials' | 'attention' | 'confirm';
export type Data = { view: WorkspaceView; summary: ItemSummary; attachments: Attachment[]; fields: Record<string, string>; tasks: Task[]; written: string[] | null; sources: Record<string, string>; rules: Rule[]; customers: RegisteredCustomer[] | null; typeNames: Record<string, string> | null; defaultCustomer: string | null; aiNode: AiNode; releases: Record<string, Release>; facts: FactView | null };

export const itemPath = (item: Item) =>
  '/integrations/meego/work-items/' + [item.project_key, item.work_item_type_key, item.work_item_id].map(encodeURIComponent).join('/');

export const loadSummary = (item: Item) => call<ItemSummary>(`${itemPath(item)}/summary`);
export type HistoryPage = { audits: AuditSummary[]; next_offset: number | null };
export const loadHistory = (item: Item, offset = 0) => call<HistoryPage>(`${itemPath(item)}/history?offset=${offset}`);
type RoundDetails = { task: Task; sources: Record<string, string>; release: Release | null };
export const loadRound = (item: Item, taskId: string) => call<RoundDetails>(`${itemPath(item)}/tasks/${encodeURIComponent(taskId)}`);

/** Only after entering a workspace. Never hydrate history page rows just to render the summary. */
export async function loadWorkItem(item: Item, names: Record<string, string>, summary: ItemSummary, view: WorkspaceView = 'materials'): Promise<Data> {
  const tasks = view === 'materials' ? [summary.active, summary.last]
    : view === 'confirm' ? [summary.active] : view === 'attention' ? [summary.last] : [];
  const wanted = tasks.flatMap(task => task ? [task.id] : []);
  const materials = view === 'materials';
  const needsScope = materials || view === 'confirm';
  const [files, details, rules, customer, register, facts] = await Promise.all([
    needsScope ? call<{ files: Attachment[] }>(`${itemPath(item)}/files`) : { files: [] as Attachment[] },
    Promise.all(wanted.map(id => loadRound(item, id))),
    needsScope ? call<{ rules: Rule[] }>('/rules').catch(() => ({ rules: [] as Rule[] })) : { rules: [] as Rule[] },
    materials ? call<{ customer_preference: string | null }>('/audit-customers/default').catch(() => null) : null,
    needsScope ? call<CustomerCatalog>('/audit-customers').catch(() => null) : null,
    view === 'attention' && summary.last?.round_id ? call<FactView>(`/audit-rounds/${summary.last.round_id}/fact-answers`).catch(() => null) : null,
  ]);
  if (materials) await Promise.all([...new Set(files.files.map(file => file.field_key))].map(async key => {
    if (key && !Object.prototype.hasOwnProperty.call(names, key)) {
      try {
        const field = await window.JSSDK.Field.load({ spaceId: item.project_key, workObjectId: item.work_item_type_key, fieldId: key });
        names[key] = field.name;
      } catch { /* Field labels are optional. Preserve the underlying attachments. */ }
    }
  }));
  return {
    view, summary, attachments: files.files, fields: { ...names }, tasks: details.map(row => row.task),
    written: summary.comment_written === null ? null : summary.comment_written && summary.last?.round_id ? [summary.last.round_id] : [],
    sources: Object.assign({}, ...details.map(row => row.sources)),
    rules: rules.rules, customers: register?.customers ?? null, typeNames: register?.type_names ?? null, defaultCustomer: customer?.customer_preference ?? null,
    aiNode: summary.ai_node, releases: Object.fromEntries(details.flatMap(({ task, release }) => task.round_id && release ? [[task.round_id, release]] : [])), facts,
  };
}
