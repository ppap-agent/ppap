import { Button, Checkbox, Input } from '@douyinfe/semi-ui';
import { useId } from 'react';
import { Select } from './Select';
import { conclusions, grades, type Handoff, type Input as Mapping, type Option, type Outputs, type Plan, type Settings, type Verdict } from './settings';

type ChoiceProps = {
  label: string;
  options: Option[];
  selected?: string;
  busy: boolean;
  readOnly?: boolean;
  optional?: boolean;
  onChange: (key: string) => void;
};

function title(option: Option, options: Option[]) {
  return options.some(o => o.key !== option.key && o.name === option.name)
    ? option.name + ' · ' + option.key : option.name;
}

export function Choice({ label, options, selected, busy, readOnly, optional, onChange }: ChoiceProps) {
  const id = useId();
  const current = options.find(o => o.key === selected);
  const unavailable = !!selected && !current;
  const missing = selected + '（已不可用）';
  return <div className="configuration-cell">
    <span id={id}>{label}</span>
    {readOnly ? <strong>{current ? title(current, options) : unavailable ? missing : '未设置'}</strong> :
      <Select aria-labelledby={id} placeholder={optional ? '不单独写入' : '请选择'} value={selected || undefined}
        disabled={busy} filter showClear={optional} invalid={unavailable}
        optionList={options.map(o => ({ value: o.key, label: title(o, options) }))}
        onChange={value => { if (value || optional) onChange(String(value ?? '')); }} />}
    {!readOnly && unavailable && <span role="alert">{missing}</span>}
  </div>;
}

type Props = { plan: Plan; draft: Settings; busy: boolean; readOnly: boolean; change: (settings: Settings) => void };

const column = ({ field_key, name }: { field_key: string; name: string }) => ({ key: field_key, name });
const purposeKey = (row: Mapping) => row.type_code && (row.reference ? 'reference/' : 'audit/') + row.type_code;

export function Mappings({ plan, draft, busy, readOnly, change }: Props) {
  const { customer, type_fields: rows, outputs } = draft;
  const standard = plan.customers.find(c => c.code === customer);
  const purposes = [
    ...(standard?.types ?? []).map(t => ({ ...t, reference: false })),
    ...(standard?.reference_kinds ?? []).map(t => ({ ...t, reference: true })),
  ].map(t => ({ ...t, key: purposeKey({ field_key: '', type_code: t.code, reference: t.reference }),
    name: (t.reference ? '仅比对 · ' : '送审 · ') + t.name }));
  const all = plan.catalog.map(column);
  const fields = all.map(option => ({ ...option, name: title(option, all) }));
  const available = fields.filter(field => !rows.some(row => row.field_key === field.key));
  const texts = plan.output_catalog.filter(f => f.type === 'multi_text').map(column);
  const shared = { busy, readOnly };
  const remaining = purposes.filter(t => t.reference || !rows.some(row => purposeKey(row) === t.key));

  function update(index: number, next?: Mapping) {
    const feedback = { ...outputs.feedback };
    const source = rows[index].field_key;
    if (next?.field_key !== source || next.reference) delete feedback[source];
    const type_fields = rows.slice();
    if (next) type_fields[index] = next;
    else type_fields.splice(index, 1);
    change({ ...draft, type_fields, outputs: { ...outputs, feedback } });
  }

  return <section>
    <h2>送审资料</h2>
    {!readOnly && (fields.length ? <p>仅接入已选附件栏。每栏可上传多份同类原件。{standard?.reference_kinds.length ? '仅比对的资料不单独计点。' : ''}</p> :
      <p role="alert">当前范围没有可用的附件栏。请先在飞书项目表单中添加附件字段。</p>)}
    {rows.map((row, index) => {
      const purpose = purposes.find(t => t.key === purposeKey(row));
      const choices = purposes.filter(t => t === purpose || remaining.includes(t));
      const target = outputs.feedback[row.field_key];
      return <div className="configuration-source" key={index}>
        <div className="configuration-grid">
          <Choice {...shared} label="原生附件栏" selected={row.field_key}
            options={fields.filter(f => f.key === row.field_key || available.includes(f))}
            onChange={field_key => update(index, { ...row, field_key })} />
          <Choice {...shared} label="资料用途" selected={purposeKey(row)} options={choices}
            onChange={key => {
              const chosen = choices.find(t => t.key === key);
              if (chosen) update(index, { ...row, type_code: chosen.code, reference: chosen.reference });
            }} />
          {row.field_key && !row.reference && (!readOnly || target) &&
            <Choice {...shared} label="附件旁反馈（可选）" selected={target} options={texts} optional
              onChange={key => {
                const feedback = { ...outputs.feedback };
                if (key) feedback[row.field_key] = key;
                else delete feedback[row.field_key];
                change({ ...draft, outputs: { ...outputs, feedback } });
              }} />}
        </div>
        {!readOnly && <div className="ppap-row">
          <p>{purpose?.detail}</p>
          <Button theme="borderless" type="tertiary" disabled={busy} onClick={() => update(index)}>移除</Button>
        </div>}
      </div>;
    })}
    {!readOnly && remaining.length > 0 && available.length > 0 && <div>
      <Button disabled={busy || rows.some(row => !row.field_key || !row.type_code)}
        onClick={() => change({ ...draft, type_fields: [...rows, { field_key: '', type_code: '', reference: false }] })}>
        添加资料
      </Button>
    </div>}
    {available.length > 0 && <details>
      <summary>未接入的附件栏（{available.length}）</summary>
      <ul className="configuration-excluded">{available.map(field => <li key={field.key}>{field.name}</li>)}</ul>
    </details>}
  </section>;
}

export function Destinations({ plan, draft, busy, readOnly, change }: Props) {
  const { outputs } = draft;
  const { conclusion, checks, opinion } = outputs;
  const selects = plan.output_catalog.filter(f => f.type === 'select');
  const texts = plan.output_catalog.filter(f => f.type === 'multi_text').map(column);
  const options = selects.find(f => f.field_key === conclusion.field_key)?.options ?? [];
  const shared = { busy, readOnly };
  const set = (values: Partial<Outputs>) => change({ ...draft, outputs: { ...outputs, ...values } });
  return <section>
    <h2>审核结果</h2>
    {!readOnly && <p>请选择已有的单选字段和两个富文本字段。缺少字段或选项时，请在飞书项目的字段管理中设置，并限制核对项的可见范围。</p>}
    <div className="configuration-grid">
      <Choice {...shared} label="审核结论" selected={conclusion.field_key} options={selects.map(column)}
        onChange={key => { if (key !== conclusion.field_key) set({ conclusion: { field_key: key, options: { PASS: '', NG: '', UNKNOWN: '' } } }); }} />
      <Choice {...shared} label="审核意见" selected={opinion} options={texts} onChange={opinion => set({ opinion })} />
      <Choice {...shared} label="核对项" selected={checks} options={texts} onChange={checks => set({ checks })} />
    </div>
    {conclusion.field_key && <div className="configuration-grid">
      {(Object.keys(conclusions) as Verdict[]).map(code => <Choice key={code} {...shared}
        label={'「' + conclusions[code] + '」写为'} options={options} selected={conclusion.options[code]}
        onChange={key => set({ conclusion: { ...conclusion, options: { ...conclusion.options, [code]: key } } })} />)}
    </div>}
  </section>;
}

export function HandoffSetup({ plan, draft, busy, readOnly, change }: Props) {
  const basisId = useId();
  const roleId = useId();
  const { outputs } = draft;
  const { handoff, conclusion } = outputs;
  if (!handoff && readOnly) return null;
  const select = plan.output_catalog.filter(f => f.type === 'select' && f.field_key !== conclusion.field_key);
  const options = select.find(f => f.field_key === handoff?.class_field)?.options ?? [];
  const reserved = [handoff?.class_field, conclusion.field_key, outputs.checks, outputs.opinion, ...Object.values(outputs.feedback)];
  const fields = (plan.basis_catalog ?? []).filter(f => !reserved.includes(f.key));
  const [part = '', ...additional] = handoff?.basis_fields ?? [];
  const shared = { busy, readOnly };
  function set(next: Handoff | undefined) {
    const updated = { ...outputs };
    if (next) updated.handoff = next;
    else delete updated.handoff;
    change({ ...draft, outputs: updated });
  }
  return <section>
    {readOnly ? <h2>C 类零件递交条件</h2> :
      <Checkbox checked={!!handoff} disabled={busy} onChange={event => set(event.target.checked ? {
        class_field: '', class_options: { A: '', B: '', C: '' }, sqe_role: '', basis_fields: [],
      } : undefined)}>仅 C 类零件须审核符合后递交</Checkbox>}
    {handoff && <>
      <p>读取上游零件分级。未能确认分级时，提示风险并沿用原流程。请在飞书项目配置节点完成条件，并限制零件分级和审核结论的编辑权限。</p>
      <div className="configuration-grid">
        <Choice {...shared} label="零件分级" selected={handoff.class_field} options={select.map(column)}
          onChange={key => {
            if (key !== handoff.class_field) set({ ...handoff, class_field: key, class_options: { A: '', B: '', C: '' } });
          }} />
        <div className="configuration-cell">
          <span id={roleId}>SQE 复核角色标识</span>
          {readOnly ? <strong>{handoff.sqe_role}</strong> :
            <Input aria-labelledby={roleId} value={handoff.sqe_role} disabled={busy}
              onChange={value => set({ ...handoff, sqe_role: value.trim() })} />}
        </div>
      </div>
      {handoff.class_field && <div className="configuration-grid">
        {grades.map(grade => <Choice {...shared} key={grade} label={grade + ' 类对应选项'} selected={handoff.class_options[grade]}
          options={options} onChange={key => set({ ...handoff, class_options: { ...handoff.class_options, [grade]: key } })} />)}
      </div>}
      <div className="configuration-grid">
        <Choice {...shared} label="零件号" selected={part} options={fields.filter(f => !additional.includes(f.key))}
          onChange={key => set({ ...handoff, basis_fields: [key, ...additional] })} />
        <div className="configuration-cell">
          <span id={basisId}>其他审核依据（可选）</span>
          {readOnly ? <strong>{additional.map(key => fields.find(f => f.key === key)?.name ?? key + '（已不可用）').join('、') || '无'}</strong> :
            <Select aria-labelledby={basisId} value={additional} disabled={busy} filter multiple showClear
              placeholder="选择决定审核范围的字段"
              optionList={fields.filter(f => f.key !== part).map(f => ({ value: f.key, label: title(f, fields) }))}
              onChange={value => set({ ...handoff, basis_fields: [part, ...(Array.isArray(value) ? value : value ? [value] : [])] })} />}
        </div>
      </div>
      <p>仅选择会影响审核的字段。所选内容变化后需要重新审核。</p>
    </>}
  </section>;
}
