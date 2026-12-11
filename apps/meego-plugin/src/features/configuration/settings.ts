// What the configuration page saves for one work item type, and the form's working copy of it. No rendering here.

export type Named = { code: string; name: string };
export type Customer = Named & { types: Named[] };
export type CatalogField = {
  field_key: string; name: string; type: 'attachment' | 'select' | 'date' | 'text';
  options?: { label: string; value: string }[];
};
export type TypeField = { field_key: string; type_code: string; reference: boolean };

export const REVIEW_KEYS = [
  'approval_field_key', 'approved_option', 'conditional_option', 'rejected_option',
  'category_field_key', 'deadline_field_key', 'list_field_key',
] as const;
export type ReviewKey = typeof REVIEW_KEYS[number];
export type ReviewFields = Record<ReviewKey, string | null>;

export type Settings = { customer: string; type_fields: TypeField[]; review_fields: ReviewFields };
export type Saved = Settings & { updated_by?: string | null; updated_at?: string | null };
/** PPAP's guess from the field names; nothing of it is in force until it is saved. */
export type Suggested = { type_fields?: Record<string, TypeField[]>; review_fields?: Partial<ReviewFields> };

/** The form's copy: one field per audited type, any number of fields per kind of reference material. */
export type Draft = { customer: string; bound: Record<string, string>; refs: Record<string, string[]>; review: ReviewFields };
/** The guess a draft started from, kept to mark the rows that still are the guess. */
export type Seed = { bound: Record<string, string>; refs: Record<string, string[]>; review: Partial<ReviewFields> };

/** Saved settings that already say where files go. A version before the tables kept only the customer: what such
 * settings hold is no answer yet, so the page treats them as not set up and offers its guess. */
export const tabled = (saved: Saved | null | undefined): saved is Saved => Boolean(saved && saved.type_fields.length > 0);

export const review = (given?: Partial<ReviewFields> | null): ReviewFields =>
  Object.fromEntries(REVIEW_KEYS.map(key => [key, given?.[key] || null])) as ReviewFields;

/** The types a customer's files are audited as: reference material has no rules of its own, so it is not among them. */
export const audited = (customer: Customer | undefined, kinds: Named[]): Named[] =>
  (customer?.types ?? []).filter(type => !kinds.some(kind => kind.code === type.code));

/** Rows as the two halves of the first table. A row naming a type or kind not on offer is left out. */
export function halves(rows: TypeField[] | undefined, types: Named[], kinds: Named[]): Pick<Draft, 'bound' | 'refs'> {
  const bound: Record<string, string> = {};
  const refs: Record<string, string[]> = {};
  for (const row of rows ?? []) {
    if (row.reference) {
      if (kinds.some(kind => kind.code === row.type_code)) (refs[row.type_code] ??= []).push(row.field_key);
    } else if (types.some(type => type.code === row.type_code)) bound[row.type_code] ??= row.field_key;
  }
  return { bound, refs };
}

export function settingsOf(draft: Draft, types: Named[], kinds: Named[]): Settings {
  return {
    customer: draft.customer,
    type_fields: [
      ...types.filter(type => draft.bound[type.code]).map(type => ({ field_key: draft.bound[type.code], type_code: type.code, reference: false })),
      ...kinds.flatMap(kind => (draft.refs[kind.code] ?? []).map(field_key => ({ field_key, type_code: kind.code, reference: true }))),
    ],
    review_fields: review(draft.review),
  };
}

/** Whether two settings say the same, whatever the order of their rows. */
export function same(a: Settings | null | undefined, b: Settings | null | undefined): boolean {
  const plain = (settings: Settings) => JSON.stringify([
    settings.customer,
    (settings.type_fields ?? []).map(row => [Boolean(row.reference), row.type_code, row.field_key].join('\n')).sort(),
    REVIEW_KEYS.map(key => settings.review_fields?.[key] || null),
  ]);
  return Boolean(a && b) && plain(a!) === plain(b!);
}

export type Use = { row: string; label: string };

/** Who uses each attachment field: an audited type, a kind of reference material, or the list of conditions. */
export function uses(draft: Draft, types: Named[], kinds: Named[]): Map<string, Use[]> {
  const found = new Map<string, Use[]>();
  const add = (field: string | null | undefined, use: Use) => { if (field) found.set(field, [...(found.get(field) ?? []), use]); };
  for (const type of types) add(draft.bound[type.code], { row: `type:${type.code}`, label: type.name });
  for (const kind of kinds) for (const field of draft.refs[kind.code] ?? []) add(field, { row: `ref:${kind.code}`, label: `${kind.name}（只用来比对）` });
  add(draft.review.list_field_key, { row: 'review:list_field_key', label: '条件认可清单' });
  return found;
}

export const RESULTS: { key: ReviewKey; name: string }[] = [
  { key: 'approved_option', name: '完全认可' },
  { key: 'conditional_option', name: '条件认可' },
  { key: 'rejected_option', name: '不认可' },
];

/** What has to be put right before saving, by row: a field or an option chosen twice, a field that is gone. */
export function problems(draft: Draft, types: Named[], kinds: Named[], catalog: CatalogField[]): Map<string, string[]> {
  const found = new Map<string, string[]>();
  const add = (row: string, text: string) => found.set(row, [...(found.get(row) ?? []), text]);
  const known = new Map(catalog.map(field => [field.field_key, field]));
  for (const [field, users] of uses(draft, types, kinds)) {
    if (!known.has(field)) users.forEach(use => add(use.row, '原来选的栏在飞书项目里找不到了，请重新选或清空。'));
    else if (users.length > 1) {
      const text = `「${known.get(field)!.name}」同时选给了${users.map(use => `「${use.label}」`).join('和')}，一个栏只能选一次。`;
      users.forEach(use => add(use.row, text));
    }
  }
  for (const key of ['approval_field_key', 'category_field_key', 'deadline_field_key'] as const) {
    if (draft.review[key] && !known.has(draft.review[key]!)) add(`review:${key}`, '原来选的栏在飞书项目里找不到了，请重新选或清空。');
  }
  for (const result of RESULTS) {
    const twins = RESULTS.filter(other => draft.review[result.key] && draft.review[other.key] === draft.review[result.key]);
    if (twins.length > 1) add(`review:${result.key}`, `${twins.map(twin => `「${twin.name}」`).join('和')}选了同一个选项，三种结果要各用一个。`);
  }
  return found;
}
