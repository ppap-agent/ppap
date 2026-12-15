export type Option = { key: string; name: string };
type Purpose = { code: string; name: string; detail?: string };
export type Customer = Purpose & { types: Purpose[]; reference_kinds: Purpose[] };
type Field = { field_key: string; name: string };
export type Input = { field_key: string; type_code: string; reference: boolean };
export const conclusions = { PASS: '符合', NG: '不符合', UNKNOWN: '待审核' };
export type Verdict = keyof typeof conclusions;
export const grades = ['A', 'B', 'C'] as const;
export type Handoff = {
  class_field: string;
  class_options: Record<typeof grades[number], string>;
  sqe_role: string;
  basis_fields: string[];
};
export type Outputs = {
  handoff?: Handoff;
  conclusion: { field_key: string; options: Record<Verdict, string> };
  opinion: string;
  checks: string;
  feedback: Record<string, string>;
};
export type Settings = { customer: string; type_fields: Input[]; outputs: Outputs };
export type Scope = { kind: 'work_item' } | { kind: 'node'; template_id?: string; node_id?: string };
export type SavedScope = { scope: Scope; customer: string; revision: number };
export type Plan = {
  space: { name: string; allowance?: 'none' | 'available' | 'exhausted' };
  work_item_types: Option[];
  work_item_type_key: string | null;
  customers: Customer[];
  templates: Option[];
  nodes: Option[];
  configured_scopes: SavedScope[];
  catalog: Field[];
  basis_catalog?: (Option & { type: string })[];
  output_catalog: (Field & { type: 'multi_text' | 'select'; options?: Option[] })[];
  settings: (Settings & SavedScope) | null;
};

export function sameScope(a: Scope, b: Scope) {
  return a.kind === 'node' ? b.kind === 'node' && a.template_id === b.template_id && a.node_id === b.node_id
    : b.kind === 'work_item';
}

export function emptySettings(customer: string): Settings {
  return { customer, type_fields: [], outputs: {
    conclusion: { field_key: '', options: { PASS: '', NG: '', UNKNOWN: '' } },
    opinion: '', checks: '', feedback: {},
  } };
}

export function edit({ customer, type_fields, outputs }: Settings): Settings {
  return { customer, type_fields, outputs };
}

export function sameInputs(a: Settings, b: Settings) {
  const rows = (s: Settings) => s.type_fields.map(f => JSON.stringify([f.field_key, f.type_code, f.reference])).sort();
  const policy = ({ outputs: { handoff } }: Settings) => handoff &&
    [handoff.class_field, grades.map(grade => handoff.class_options[grade]), handoff.sqe_role, handoff.basis_fields[0], handoff.basis_fields.slice(1).sort()];
  return a.customer === b.customer && JSON.stringify(rows(a)) === JSON.stringify(rows(b))
    && JSON.stringify(policy(a)) === JSON.stringify(policy(b));
}

export function same(a: Settings, b: Settings) {
  function values({ checks, opinion, feedback, conclusion }: Outputs) {
    const { PASS, NG, UNKNOWN } = conclusion.options;
    return JSON.stringify([checks, opinion, conclusion.field_key, PASS, NG, UNKNOWN, Object.entries(feedback).sort()]);
  }
  return sameInputs(a, b) && values(a.outputs) === values(b.outputs);
}

export function problem(plan: Plan, draft: Settings): string {
  const { customer, type_fields: rows, outputs: { conclusion, checks, opinion, feedback } } = draft;
  const standard = plan.customers.find(c => c.code === customer);
  if (!standard) return '请选择审核标准。';
  if (rows.some(row => !row.field_key || !row.type_code)) return '请选择附件栏和资料用途，或移除空行。';
  const audited = rows.filter(row => !row.reference);
  if (!audited.length) return '请至少添加一种送审资料。';
  if (new Set(rows.map(f => f.field_key)).size !== rows.length) return '每个附件栏只能选择一次。';
  if (new Set(audited.map(f => f.type_code)).size !== audited.length) return '每种送审资料只能对应一个附件栏。';
  if (rows.some(row => !plan.catalog.some(f => f.field_key === row.field_key) ||
    !(row.reference ? standard.reference_kinds : standard.types).some(t => t.code === row.type_code)))
    return '部分附件栏或用途不在当前范围，请重新选择。';
  if (!conclusion.field_key || !checks || !opinion) return '请选择结论、审核意见和核对项的写入位置。';
  const choices = plan.output_catalog.find(f => f.type === 'select' && f.field_key === conclusion.field_key)?.options;
  const { PASS, NG, UNKNOWN } = conclusion.options;
  const ids = [PASS, NG, UNKNOWN];
  if (new Set(ids).size !== 3 || ids.some(id => !id || !choices?.some(o => o.key === id)))
    return '请为三种结论分别选择不同的单选选项。';
  const targets = [checks, opinion, ...Object.values(feedback)];
  if (new Set(targets).size !== targets.length) return '审核意见、核对项和每个附件栏的反馈必须写入不同的字段。';
  if (targets.some(key => !plan.output_catalog.some(f => f.type === 'multi_text' && f.field_key === key)))
    return '部分结果字段不可用，请重新选择富文本字段。';
  if (Object.keys(feedback).some(key => !audited.some(row => row.field_key === key)))
    return '附件旁反馈只适用于已选择的送审资料。';
  const handoff = draft.outputs.handoff;
  if (handoff) {
    const { class_field, class_options, sqe_role, basis_fields } = handoff;
    const field = plan.output_catalog.find(f => f.type === 'select' && f.field_key === class_field);
    if (!field || class_field === conclusion.field_key) return '请单独选择上游的零件分级字段。';
    const options = grades.map(grade => class_options[grade]);
    if (new Set(options).size !== grades.length || options.some(key => !key || !field.options?.some(o => o.key === key)))
      return '请为 A、B、C 类分别指定不同的零件分级选项。';
    if (!sqe_role.trim()) return '请指定有权核实证据的 SQE 角色。';
    if (!basis_fields[0]) return '请选择零件号字段。';
    if (new Set(basis_fields).size !== basis_fields.length) return '请勿重复使用审核依据字段。';
    const reserved = new Set([class_field, conclusion.field_key, ...targets]);
    if (basis_fields.some(key => reserved.has(key) || !plan.basis_catalog?.some(f => f.key === key)))
      return '请重新选择审核依据，不能使用零件分级或审核结果字段。';
  }
  return '';
}
