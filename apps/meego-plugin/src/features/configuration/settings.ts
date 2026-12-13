// What the configuration page saves for one work item type, and the form's working copy of it. No rendering here.

export type Named = { code: string; name: string };
export type Customer = Named & { types: Named[] };
export type CatalogField = {
  field_key: string; name: string; type: 'attachment' | 'select' | 'date' | 'text';
  options?: { label: string; value: string }[];
};
export type TypeField = { field_key: string; type_code: string; reference: boolean };

export const REVIEW_KEYS = ['approval_field_key'] as const;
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

/** A customer alone does not grant access to any attachment field. */
export const tabled = (saved: Saved | null | undefined): saved is Saved => Boolean(saved && saved.type_fields.length > 0);

export const review = (given?: Partial<ReviewFields> | null): ReviewFields =>
  Object.fromEntries(REVIEW_KEYS.map(key => [key, given?.[key] || null])) as ReviewFields;

/** Keep confirmed uses across standards. A name match cannot take over a field from a different use. */
export function forStandard(saved: Saved | null, suggested: TypeField[], types: Named[], kinds: Named[]) {
  const known = saved?.type_fields ?? [];
  const retained = known.filter(row => (row.reference ? kinds : types).some(type => type.code === row.type_code));
  const guesses = suggested.filter(row => !known.some(old => old.field_key === row.field_key ||
    (!row.reference && !old.reference && old.type_code === row.type_code)));
  return { retained, guesses };
}

/** The types a customer's files are audited as: reference material has no rules of its own, so it is not among them. */
export const audited = (customer: Customer | undefined, kinds: Named[]): Named[] =>
  (customer?.types ?? []).filter(type => !kinds.some(kind => kind.code === type.code));

/** Only current audit and reference kinds are eligible. */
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
export function uses(settings: Settings, types: Named[], kinds: Named[]): Map<string, Use[]> {
  const found = new Map<string, Use[]>();
  const add = (field: string | null | undefined, use: Use) => { if (field) found.set(field, [...(found.get(field) ?? []), use]); };
  for (const { field_key, type_code, reference } of settings.type_fields) {
    const name = (reference ? kinds : types).find(type => type.code === type_code)?.name ?? type_code;
    add(field_key, { row: `${reference ? 'ref' : 'type'}:${type_code}`, label: reference ? `${name}（只用来比对）` : name });
  }

  return found;
}

/** Check the saved choices and the editable choices against the same current field catalogue. */
export function problems(settings: Settings, used: Map<string, Use[]>, catalog: CatalogField[]): Map<string, string[]> {
  const found = new Map<string, string[]>();
  const add = (row: string, text: string) => found.set(row, [...(found.get(row) ?? []), text]);
  const known = new Map(catalog.map(field => [field.field_key, field]));
  const unavailable = '当前可选栏里没有原来选的栏，请核对后重新选或清空。';
  for (const [key, users] of used) {
    const field = known.get(key);
    if (!field) users.forEach(use => add(use.row, unavailable));
    else if (field.type !== 'attachment') users.forEach(use => add(use.row, `「${field.name}」不是附件栏，请重新选或清空。`));
    else if (users.length > 1) {
      const text = `「${field.name}」同时选给了${users.map(use => `「${use.label}」`).join('和')}，一个栏只能选一次。`;
      users.forEach(use => add(use.row, text));
    }
  }
  const key = settings.review_fields.approval_field_key;
  if (key && known.get(key)?.type !== 'select') add('review:approval_field_key', '请选择当前工作项的单选栏，或清空。');
  return found;
}

export function unavailableTypes(settings: Settings, types: Named[], kinds: Named[]): TypeField[] {
  return settings.type_fields.filter(row =>
    !(row.reference ? kinds : types).some(type => type.code === row.type_code));
}
