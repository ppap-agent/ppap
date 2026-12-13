// The review node's form: what its owner reads (GET …/review), what they have chosen so far, the whole round's result
// those choices make, and whether the form can be sent (POST …/review). No rendering and no runtime imports, so node
// tests can load it.

export type Stance = 'approved' | 'conditional' | 'rejected';
/** From the mildest to the strictest: the whole round's result is the strictest stance taken. */
export const STANCES: Stance[] = ['approved', 'conditional', 'rejected'];
/** One item's stance, and the whole round's result as the customer's 「认可状态」 names it. */
export const STANCE_LABELS: Record<Stance, string> = { approved: '认可', conditional: '条件认可', rejected: '不认可' };
export const DECISION_LABELS: Record<Stance, string> = { approved: '完全认可', conditional: '条件认可', rejected: '不认可' };
// PPAP's own limits: one sentence, and how many items a reviewer may add.
export const WORDS_LIMIT = 500;
export const ADDED_LIMIT = 50;

export type Option = { label: string; value: string };
export type ReviewItem = {
  key: string; number: string | null; document: string | null; file: string | null;
  field_name: string | null; location: string | null; text: string;
};
/** Which of the customer's fields the space set up: the inputs a conditional approval then needs. */
export type Form = {
  category?: { type: 'select' | 'text' | null; options?: Option[] } | null;
  deadline?: boolean;
  list?: boolean;
  /** The fields an added item may point to. */
  fields?: { field_key: string; name: string }[];
};
export type ReviewState = 'writing' | 'node_pending' | 'awaiting_node' | 'signature_unverified' | 'command_unverified' | 'completion_unverified' | 'visit_unverified' | 'review_reopened' | 'done' | 'returned' | 'failed' | 'unknown';
export type Outcome = { decision: Stance | null; state: ReviewState; reason: { code: string; message: string | null } | null };
export type ReviewRead = {
  node_began_at: string | null;
  review_scope?: string;
  personal_confirmation?: boolean;
  /** Fields with files PPAP has no rules for: theirs to look at. */
  input_files?: { audited: string[]; references: string[] };
  unaudited_fields: { name: string; count: number }[];
  items: ReviewItem[];
  /** What this reviewer sent back last time, as written then; nothing says whether it was fixed. */
  previous_rejected: { text: string; words: string }[];
  form: Form;
  review: Outcome | null;
} & (
  | { stale: false; round: { id: string; number: number; conclusion: string | null; released: boolean }; overview: { audited: number; pending: number } }
  | { stale: true; round: { id: string }; overview?: { audited: number; pending: number } }
);

export type Choice = { stance: Stance | null; words: string };
export type Added = Choice & { id: string; text: string; field_key: string | null };
/** What the reviewer has filled in. Nothing is chosen for them: an item without a choice has no entry. */
export type Draft = { choices: Record<string, Choice>; added: Added[]; category: string; deadline: string; note: string };
export const emptyDraft = (): Draft => ({ choices: {}, added: [], category: '', deadline: '', note: '' });

const taken = (keys: string[], draft: Draft): (Stance | null)[] =>
  [...keys.map(key => draft.choices[key]?.stance ?? null), ...draft.added.map(item => item.stance)];

/** The whole round's result: the strictest stance among those taken; with none taken, a full approval. */
export function overall(stances: Iterable<Stance | null | undefined>): Stance {
  let strictest = 0;
  for (const stance of stances) strictest = Math.max(strictest, stance ? STANCES.indexOf(stance) : 0);
  return STANCES[strictest];
}

/** How many of the items, the added ones included, have a stance. */
export function progress(keys: string[], draft: Draft): { chosen: number; total: number } {
  const all = taken(keys, draft);
  return { chosen: all.filter(Boolean).length, total: all.length };
}

/** What this confirmation will be, once every item has a stance; a rejection is certain as soon as one item has it. */
export function result(keys: string[], draft: Draft, stale = false): Stance | null {
  if (stale) return 'rejected';
  const all = taken(keys, draft);
  const now = overall(all);
  return now === 'rejected' || all.every(Boolean) ? now : null;
}

const day = (value: string) => {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const date = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(date.getTime()) && date.toISOString().slice(0, 10) === value;
};

/** The first thing still missing before the form can be sent, as a sentence for the reviewer; null when nothing is. */
export function missing(keys: string[], draft: Draft, form: Form, stale = false): string | null {
  if (stale) {
    if (!draft.note.trim()) return '写一句话，告诉供应商为什么退回。';
    return draft.note.length > WORDS_LIMIT ? `这句话最多 ${WORDS_LIMIT} 字。` : null;
  }
  if (draft.added.length > ADDED_LIMIT) return `自己补的最多 ${ADDED_LIMIT} 项。`;
  if (draft.added.some(item => !item.text.trim())) return '自己补的那一项还没写内容。';
  const { chosen, total } = progress(keys, draft);
  if (chosen < total) return `还有 ${total - chosen} 项没有表态。`;
  const all = [...keys.map(key => draft.choices[key]), ...draft.added];
  if (all.some(choice => choice.stance === 'rejected' && !choice.words.trim())) return '不认可的项要写一句给供应商的话。';
  if (all.some(choice => choice.words.length > WORDS_LIMIT) || draft.added.some(item => item.text.length > WORDS_LIMIT)) return `每句话最多 ${WORDS_LIMIT} 字。`;
  if (overall(all.map(choice => choice.stance)) === 'conditional') {
    const category = form.category?.type ?? null;
    if (category === 'select' && !(form.category?.options ?? []).some(option => option.value === draft.category)) return '请选条件认可的分类。';
    if (category === 'text' && !draft.category.trim()) return '请填条件认可的分类。';
    if (form.deadline && !day(draft.deadline)) return '请填条件认可的截止日期。';
  }
  return null;
}

/** Every item has a stance and what the stances need is filled in: 「确认」 can be clicked. */
export const ready = (keys: string[], draft: Draft, form: Form, stale = false): boolean => missing(keys, draft, form, stale) === null;

// Words go with a reservation or a rejection only: an approval says nothing to the supplier.
const said = ({ stance, words }: Choice) => (stance !== 'approved' && words.trim() ? { words: words.trim() } : {});

/** The body of POST …/review, less the request id and the node. A round whose files changed carries one sentence only. */
export function payload(keys: string[], draft: Draft, form: Form, stale = false): Record<string, unknown> {
  if (stale) return { note: draft.note.trim() };
  const items = keys.map(key => ({ key, stance: draft.choices[key]?.stance, ...said(draft.choices[key] ?? { stance: null, words: '' }) }));
  const added = draft.added.map(item => ({ text: item.text.trim(), stance: item.stance, ...said(item), ...(item.field_key ? { field_key: item.field_key } : {}) }));
  const conditional = overall(taken(keys, draft)) === 'conditional';
  const category = conditional && form.category?.type ? draft.category.trim() : '';
  return { items, added, ...(category ? { category } : {}), ...(conditional && form.deadline && draft.deadline ? { deadline: draft.deadline } : {}) };
}

/** What clicking 「确认」 will do, said before it is clicked. */
export function forecast(decision: Stance | null, form: Form, stale = false, personal = false): string {
  if (stale) return '确认后资料退回给供应商：他在递交节点看到你写的这句话，要重新提交。';
  if (decision === 'rejected') return '确认后资料退回给供应商：他在递交节点看到所在的栏和你写的话，改好后重新提交。';
  if (!decision) return '';
  const list = decision === 'conditional' && form.list ? '和条件认可清单' : '';
  const effect = personal ? '本次只代表你个人确认，会签进度以飞书为准。' : '节点按飞书的审批规则流转。';
  return `确认后写入评审结果${list}，并以你的身份提交本次评审。${effect}`;
}

type FileGroup = Pick<ReviewItem, 'document' | 'file' | 'field_name'> & { key: string; ambiguous: boolean; items: ReviewItem[] };

/** A filename shared by different frozen inputs is not an original's identity. */
export function byFile(items: ReviewItem[], inputs?: ReviewRead['input_files']): FileGroup[] {
  const seen = new Set<string>();
  const repeated = new Set<string>();
  for (const name of inputs ? [...inputs.audited, ...inputs.references] : []) {
    if (seen.has(name)) repeated.add(name);
    seen.add(name);
  }
  const groups = new Map<string, FileGroup>();
  for (const item of items) {
    const ambiguous = item.file !== null && repeated.has(item.file);
    const key = JSON.stringify([item.document, item.file, item.field_name, ambiguous ? item.key : null]);
    const group = groups.get(key) ?? { key, ambiguous, document: item.document, file: item.file, field_name: item.field_name, items: [] };
    group.items.push(item);
    groups.set(key, group);
  }
  return [...groups.values()];
}
