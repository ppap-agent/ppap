import { IconPlus } from '@douyinfe/semi-icons';
import { Button } from '@douyinfe/semi-ui';
import { useId } from 'react';
import { Select } from './Select';
import { conclusions, type Input as Mapping, type Option, type Outputs, type Plan, type Settings, type Verdict } from './settings';

type ChoiceProps = {
  label: string;
  options: Option[];
  selected?: string;
  busy: boolean;
  readOnly?: boolean;
  optional?: string;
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
  const choices = readOnly ? [] : options.map(o => ({ value: o.key, label: title(o, options) }));
  if (optional) choices.unshift({ value: '', label: optional });
  return <div className="configuration-cell">
    <span id={id}>{label}</span>
    {readOnly ? <strong className={unavailable ? 'configuration-warning' : undefined}>{current ? title(current, options) : unavailable ? missing : optional ?? '未设置'}</strong> :
      <Select aria-labelledby={id} placeholder="请选择" value={selected || (optional ? '' : undefined)}
        disabled={busy} filter showClear={!!optional && !!selected} invalid={unavailable} optionList={choices}
        onChange={value => { if (value || optional) onChange(String(value ?? '')); }} />}
    {!readOnly && unavailable && <span role="alert">{missing}</span>}
  </div>;
}

type Props = { plan: Plan; draft: Settings; busy: boolean; readOnly: boolean; change: (settings: Settings) => void };

const column = ({ field_key, name }: { field_key: string; name: string }) => ({ key: field_key, name });
const distinguish = (option: Option, _: number, all: Option[]) => ({ ...option, name: title(option, all) });
const purposeKey = (row: Mapping) => row.type_code && (row.reference ? 'reference/' : 'audit/') + row.type_code;

export function Mappings({ plan, draft, busy, readOnly, change }: Props) {
  const { customer, type_fields: rows, outputs } = draft;
  const standard = plan.customers.find(c => c.code === customer);
  const purposes = [
    ...(standard?.types ?? []).map(t => ({ ...t, reference: false })),
    ...(standard?.reference_kinds ?? []).map(t => ({ ...t, reference: true })),
  ].map(t => ({ ...t, key: purposeKey({ field_key: '', type_code: t.code, reference: t.reference }),
    name: (t.reference ? '仅比对 · ' : '送审 · ') + t.name }));
  const fields = plan.catalog.map(column).map(distinguish).filter(field => field.key !== outputs.report);
  const available = fields.filter(field => !rows.some(row => row.field_key === field.key));
  const texts = plan.output_catalog.filter(f => f.type === 'multi_text').map(column);
  const shared = { busy, readOnly };
  const remaining = purposes.filter(t => t.reference || !rows.some(row => purposeKey(row) === t.key));
  const showFeedback = !readOnly || rows.some(row => outputs.feedback[row.field_key]);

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
    {!readOnly && (fields.length ? <p>每个附件栏对应一种资料，可上传多份同类原件。{standard?.reference_kinds.length ? '仅比对的资料不计点。' : ''}</p> :
      <p role="alert">当前范围没有可用的附件栏。请先在飞书项目表单中添加附件字段。</p>)}
    {!!rows.length && <div className="configuration-sources" data-feedback={showFeedback} data-edit={!readOnly}>
      <div className="configuration-columns" aria-hidden="true">
        <span>原生附件栏</span><span>资料用途</span>
        {showFeedback && <span>附件旁反馈{!readOnly && '（可选）'}</span>}
      </div>
      {rows.map((row, index) => {
        const purpose = purposes.find(t => t.key === purposeKey(row));
        const choices = purposes.filter(t => t === purpose || remaining.includes(t));
        const target = outputs.feedback[row.field_key];
        const source = fields.find(f => f.key === row.field_key)?.name;
        return <div className="configuration-source" role="group" aria-label={source || '新资料'} key={index}>
          <Choice {...shared} label="原生附件栏" selected={row.field_key}
            options={fields.filter(f => f.key === row.field_key || available.includes(f))}
            onChange={field_key => update(index, { ...row, field_key })} />
          <Choice {...shared} label="资料用途" selected={purposeKey(row)} options={choices}
            onChange={key => {
              const chosen = choices.find(t => t.key === key);
              if (chosen) update(index, { ...row, type_code: chosen.code, reference: chosen.reference });
            }} />
          {showFeedback && row.field_key && !row.reference && (!readOnly || target) ?
            <Choice {...shared} label={readOnly ? '附件旁反馈' : '附件旁反馈（可选）'} selected={target} options={texts} optional="不单独写入"
              onChange={key => {
                const feedback = { ...outputs.feedback };
                if (key) feedback[row.field_key] = key;
                else delete feedback[row.field_key];
                change({ ...draft, outputs: { ...outputs, feedback } });
              }} /> : showFeedback && <span className="configuration-feedback">{row.reference ? '不适用' : '未设置'}</span>}
          {!readOnly && <Button theme="borderless" type="tertiary" disabled={busy} aria-label={'移除' + (source || '此行')} onClick={() => update(index)}>移除</Button>}
          {!readOnly && purpose?.detail && <p>{purpose.detail}</p>}
        </div>;
      })}
    </div>}
    {!readOnly && remaining.length > 0 && available.length > 0 &&
      <Button className="configuration-add" icon={<IconPlus />} disabled={busy || rows.some(row => !row.field_key || !row.type_code)}
        onClick={() => change({ ...draft, type_fields: [...rows, { field_key: '', type_code: '', reference: false }] })}>
        添加资料
      </Button>}
    {available.length > 0 && <section className="configuration-unused" aria-label="未接入的附件栏">
      <h3>未接入的附件栏（{available.length}）</h3>
      <ul className="configuration-excluded">{available.map(field => <li key={field.key}>{field.name}</li>)}</ul>
    </section>}
  </section>;
}

export function Destinations({ plan, draft, busy, readOnly, change }: Props) {
  const { outputs } = draft;
  const { conclusion, checks, opinion, report } = outputs;
  const selects = plan.output_catalog.filter(f => f.type === 'select');
  const texts = plan.output_catalog.filter(f => f.type === 'multi_text').map(column);
  const reports = plan.output_catalog.filter(f => f.type === 'multi_file').map(column).map(distinguish)
    .filter(field => !draft.type_fields.some(row => row.field_key === field.key));
  const options = selects.find(f => f.field_key === conclusion.field_key)?.options ?? [];
  const shared = { busy, readOnly };
  const set = (values: Partial<Outputs>) => change({ ...draft, outputs: { ...outputs, ...values } });
  return <section className="configuration-destinations">
    <h2>审核结果写回</h2>
    {!readOnly && <p>审核结论写入单选字段，审核意见和核对项分别写入两个富文本字段。请在飞书项目的字段管理中补齐字段和选项，并限制核对项的可见范围。</p>}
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
    <div className={readOnly ? undefined : 'configuration-grid'}>
      <Choice {...shared} label={readOnly ? '本轮整包报告' : '本轮整包报告（可选）'} selected={report}
        options={reports} optional="仅在插件下载" onChange={key => set({ report: key || undefined })} />
      {!readOnly && <p>
        如需自动写入 PDF，请{reports.length ? '选择' : '先在飞书项目添加'}专用附件栏。
        仅向有权查看全部原件和核对项的人开放只读权限，允许写回账号上传和移除文件。PPAP 收到换件通知后才会撤下旧报告。
      </p>}
    </div>
  </section>;
}
