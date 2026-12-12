import { Banner, Button, Select, Table, Tag, Typography } from '@douyinfe/semi-ui';
import { useId, useState, type ReactNode } from 'react';
import { labeled } from '../../shared/column';
import {
  audited, canRepresentResults, forStandard, halves, problems, RESULTS, review, REVIEW_FIELD_TYPES, REVIEW_KEYS, same, settingsOf, tabled, unavailableTypes, uses,
  type CatalogField, type Customer, type Draft, type Named, type ReviewKey, type Saved, type Seed, type Settings, type Suggested, type Use,
} from './settings';

const { Text, Paragraph } = Typography;

export type Sources = {
  customers: Customer[]; reference_kinds?: Named[]; catalog?: CatalogField[];
  settings: Saved | null; suggested?: Suggested | null;
};
type State = { draft: Draft; seed: Seed };
type Option = { value: string; label: string };
type Row = { key: string; name: ReactNode; cell: ReactNode };

/** The saved rows when the customer is the saved one; else PPAP's guess for that customer, marked as a guess. */
function withCustomer(sources: Sources, state: State, code: string): State {
  const kinds = sources.reference_kinds ?? [];
  const types = audited(sources.customers.find(row => row.code === code), kinds);
  const saved = sources.settings;
  const proposals = saved?.customer === code ? [] : sources.suggested?.type_fields?.[code] ?? [];
  const { retained, guesses } = forStandard(saved, proposals, types, kinds);
  const rows = halves([...retained, ...guesses], types, kinds);
  return { draft: { ...state.draft, customer: code, ...rows }, seed: { ...state.seed, ...halves(guesses, types, kinds) } };
}

function opening(sources: Sources): State {
  const saved = tabled(sources.settings) ? sources.settings : null;
  const guess = sources.suggested?.review_fields ?? {};
  const blank: State = {
    draft: { customer: '', bound: {}, refs: {}, review: review(saved ? saved.review_fields : guess) },
    seed: { bound: {}, refs: {}, review: saved ? {} : guess },
  };
  const customer = sources.settings?.customer;
  return customer && sources.customers.some(row => row.code === customer) ? withCustomer(sources, blank, customer) : blank;
}

const alike = (a: string[] = [], b: string[] = []) => a.length === b.length && a.every(value => b.includes(value));

/** A searchable choice of fields or options, with what is wrong about it underneath. */
function Choice({ label, value, multiple, options, placeholder, none, disabled, errors, onChange }: {
  label: string; value: string | string[] | null | undefined; multiple?: boolean; options: Option[]; placeholder: string;
  /** What choosing nothing means, as the first entry of a single choice: the clear mark only shows under a mouse. */
  none?: string; disabled?: boolean; errors?: string[]; onChange: (value: string[]) => void;
}) {
  // Semi names a Select only through aria-labelledby.
  const id = useId();
  const chosen = ([] as string[]).concat(value || []);
  // Keep the saved choice visible until the admin replaces or clears it.
  const gone = chosen.filter(key => !options.some(option => option.value === key)).map(key => ({ value: key, label: '原选择当前不可用' }));
  return <div className="configuration-cell">
    <span id={id} className="ppap-hidden">{label}</span>
    <Select aria-labelledby={id} filter showClear multiple={multiple} maxTagCount={3} value={multiple ? chosen : chosen[0]}
      optionList={[...(none && !multiple ? [{ value: '', label: none }] : []), ...options, ...gone]} placeholder={placeholder} emptyContent="没有可选的" disabled={disabled}
      validateStatus={errors?.length ? 'error' : 'default'} style={{ width: '100%' }}
      onChange={next => onChange(([] as string[]).concat((next as string | string[] | undefined) || []).filter(Boolean))} />
    {errors?.map(text => <Text key={text} type="danger" size="small">{text}</Text>)}
  </div>;
}

const columns = (first: string, second: string) => [
  { title: first, dataIndex: 'name', width: '42%' },
  { ...labeled(second), dataIndex: 'cell' },
];

export function Tables({ sources, busy, refusal, onEdit, onSave, onCancel }: {
  sources: Sources; busy: boolean; refusal: string;
  onEdit: () => void; onSave: (settings: Settings) => void; onCancel?: () => void;
}) {
  const [{ draft, seed }, setState] = useState(() => opening(sources));
  const kinds = sources.reference_kinds ?? [];
  const source = sources.catalog ?? [];
  const catalog = source.map(field => source.some(other => other.field_key !== field.field_key && other.name.trim() === field.name.trim())
    ? { ...field, name: `${field.name}（${field.field_key}）` } : field);
  const customer = sources.customers.find(row => row.code === draft.customer);
  const types = audited(customer, kinds);
  const settings = settingsOf(draft, types, kinds);
  const used = uses(settings, types, kinds);
  const wrong = problems(settings, used, catalog);
  const messages = [...new Set([...wrong.values()].flat())];
  const retired = sources.settings ? unavailableTypes(sources.settings, types, kinds) : [];
  const change = (next: Partial<Draft>) => { onEdit(); setState(state => ({ ...state, draft: { ...state.draft, ...next } })); };
  const guessed = Object.keys(seed.bound).length + Object.keys(seed.refs).length + REVIEW_KEYS.filter(key => seed.review[key]).length > 0;

  const fields = (...kind: CatalogField['type'][]) => catalog.filter(field => kind.includes(field.type));
  // In the order of their numbers, as the form lists them: 「2. …」 before 「10. …」.
  const attachments = fields('attachment').sort((a, b) => a.name.localeCompare(b.name, 'zh-CN', { numeric: true }));
  /** Attachment fields for one row; a field another row already has says whose it is. */
  const free = (row: string): Option[] => attachments.map(field => {
    const others = (used.get(field.field_key) ?? []).filter((use: Use) => use.row !== row);
    return { value: field.field_key, label: others.length ? `${field.name}（已选给${others.map(use => use.label).join('、')}）` : field.name };
  });
  const named = (list: CatalogField[]): Option[] => list.map(field => ({ value: field.field_key, label: field.name }));
  const mark = (yes: unknown) => yes ? <Tag color="blue" type="light" size="small">预填</Tag> : null;
  const title = (name: string, note: string, count?: ReactNode) => <div className="configuration-lines">
    <Text strong>{name}</Text><Text type="tertiary" size="small">{note}</Text>{count && <Text>{count}</Text>}
  </div>;

  const without = types.filter(type => !draft.bound[type.code]);
  const unread = attachments.filter(field => !used.has(field.field_key));
  const fileRows: Row[] = [
    ...types.map(type => ({
      key: `type:${type.code}`,
      name: <span className="ppap-row">{type.name}
        {draft.bound[type.code] ? mark(seed.bound[type.code] === draft.bound[type.code]) : <Tag color="orange" type="light" size="small">还没有栏</Tag>}
      </span>,
      cell: <Choice label={`${type.name}的栏`} value={draft.bound[type.code]} options={free(`type:${type.code}`)} placeholder="选附件栏；留空则不审这类文件" none="不选（不审这类文件）"
        disabled={busy} errors={wrong.get(`type:${type.code}`)}
        onChange={([field]) => { const { [type.code]: _, ...rest } = draft.bound; change({ bound: field ? { ...rest, [type.code]: field } : rest }); }} />,
    })),
    ...kinds.map(kind => ({
      key: `ref:${kind.code}`,
      name: <span className="ppap-row">{kind.name}<Tag color="grey" type="light" size="small">只用来比对</Tag>
        {mark(seed.refs[kind.code]?.length && alike(seed.refs[kind.code], draft.refs[kind.code]))}
      </span>,
      cell: <Choice multiple label={`${kind.name}（只用来比对）的栏`} value={draft.refs[kind.code]} options={free(`ref:${kind.code}`)} placeholder="选附件栏，可以选几个；没有就留空"
        disabled={busy} errors={wrong.get(`ref:${kind.code}`)}
        onChange={chosen => { const { [kind.code]: _, ...rest } = draft.refs; change({ refs: chosen.length ? { ...rest, [kind.code]: chosen } : rest }); }} />,
    })),
  ];

  const approval = fields(...REVIEW_FIELD_TYPES.approval_field_key).find(field => field.field_key === draft.review.approval_field_key);
  const reviewRow = (key: ReviewKey, name: ReactNode, label: string, options: Option[], placeholder: string, off = false,
    set = (value: string | null) => change({ review: { ...draft.review, [key]: value } })): Row => ({
    key: `review:${key}`,
    name: <span className="ppap-row">{name}{mark(seed.review[key] && seed.review[key] === draft.review[key])}</span>,
    cell: <Choice label={label} value={draft.review[key]} options={options} placeholder={placeholder} none={RESULTS.some(result => result.key === key) ? undefined : "不选（不写这一项）"} disabled={busy || off}
      errors={wrong.get(`review:${key}`)} onChange={([value]) => set(value ?? null)} />,
  });
  const reviewRows: Row[] = [
    reviewRow('approval_field_key', '认可状态', '认可状态栏', named(catalog.filter(field => field === approval || canRepresentResults(field))), '选单选栏；留空则不写', false, value => {
      // The three options belong to the field: the guessed field keeps its guess; another takes the options named
      // like the results, as PPAP's guess does, and nothing where none is.
      const back: Seed['review'] = value && value === seed.review.approval_field_key ? seed.review : {};
      const options = catalog.find(field => field.field_key === value)?.options ?? [];
      const named = (name: string) => {
        const matches = options.filter(option => option.label.trim() === name);
        return matches.length === 1 ? matches[0].value : null;
      };
      change({ review: { ...draft.review, approval_field_key: value, ...Object.fromEntries(RESULTS.map(result => [result.key, back[result.key] || named(result.name)])) } });
    }),
    ...RESULTS.map(result => reviewRow(result.key,
      <span className="configuration-sub">{result.name}<Text type="tertiary" size="small">对应的选项</Text></span>, `${result.name}的选项`,
      (approval?.options ?? []).map(option => ({
        value: option.value,
        label: approval?.options?.some(other => other.value !== option.value && other.label.trim() === option.label.trim())
          ? `${option.label}（${option.value}）` : option.label,
      })), approval ? '选这个栏里的选项' : '先选认可状态栏',
      !approval && !draft.review[result.key])),
    reviewRow('category_field_key', '条件认可分类', '条件认可分类栏', named(fields(...REVIEW_FIELD_TYPES.category_field_key)), '选单选栏或文本栏；留空则不写'),
    reviewRow('deadline_field_key', '条件认可截止日期', '条件认可截止日期栏', named(fields(...REVIEW_FIELD_TYPES.deadline_field_key)), '选日期栏；留空则不写'),
    reviewRow('list_field_key', '条件认可清单', '条件认可清单栏', free('review:list_field_key'), '选附件栏；留空则不写'),
  ];

  return <div className="configuration-form">
    <Select aria-labelledby="configuration-customer" insetLabelId="configuration-customer" insetLabel="审核标准" placeholder="选择审核标准" value={draft.customer || undefined} disabled={busy} style={{ width: 280, maxWidth: '100%' }}
      optionList={sources.customers.map(row => ({ value: row.code, label: row.name }))}
      onChange={code => { onEdit(); setState(state => withCustomer(sources, state, String(code))); }} />
    {customer && <>
      {retired.length > 0 && <Banner type="warning" fullMode={false} closeIcon={null}
        description={`保存后，以下附件栏不再用于原来的资料类型：${retired.map(({ field_key }) => {
          const name = catalog.find(field => field.field_key === field_key)?.name ?? field_key;
          const next = used.get(field_key);
          return next?.length ? `${name}（改为${next.map(use => use.label).join('、')}）` : `${name}（不读取）`;
        }).join('、')}。`} />}
      {guessed && <Banner type="info" fullMode={false} closeIcon={null} description="按栏名预填，保存后生效。请逐行核对，改掉不对的再保存。" />}
      <Table className="ppap-reflow" size="small" pagination={false} rowKey="key" columns={columns('文件', '附件栏')} dataSource={fileRows}
        title={title('文件放在哪个栏', '一类文件放一个栏，一个栏只放一类。只用来比对的资料不单独出结论、不计点，审别的文件时拿来对照。',
          <>{types.length} 种文件里 {types.length - without.length} 种已有栏{without.length > 0 && <>，其余 {without.length} 种不送审</>}。</>)} />
      {unread.length > 0 && <Paragraph type="tertiary" size="small" ellipsis={{ rows: 2, expandable: true, collapsible: true }}>
        其余 {unread.length} 个附件栏不读：{unread.map(field => field.name).join('、')}
      </Paragraph>}
      <Table className="ppap-reflow" size="small" pagination={false} rowKey="key" columns={columns('评审结果', '写到哪个栏')} dataSource={reviewRows}
        title={title('评审结果写到哪', '签字后写入所选栏。认可状态只列出至少有三个选项的单选栏，三种结果须分别对应不同选项。')} />
    </>}
    {messages.length > 0 && <div className="configuration-lines" role="alert">
      {messages.map(text => <Text key={text} type="danger">{text}</Text>)}
    </div>}
    {refusal && <Banner type="danger" fullMode={false} closeIcon={null} description={refusal} />}
    <div className="ppap-row">
      <Button theme="solid" type="primary" loading={busy} disabled={busy || !customer || messages.length > 0 || same(settings, sources.settings)}
        onClick={() => onSave(settings)}>保存</Button>
      {onCancel && <Button disabled={busy} onClick={onCancel}>取消</Button>}
    </div>
  </div>;
}
