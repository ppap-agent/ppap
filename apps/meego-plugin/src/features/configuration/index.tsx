// The plugin's configuration page: what a space admin has to have in place before suppliers can submit, as a list.
// PPAP checks and fixes what it can (the customer's rules and required files, the fields); the rest is done in Feishu
// Project and only described. Every request carries a fresh auth code; no session.
import { Banner, Button, Checkbox, Empty, Form, List, Select, Spin, Tag, Typography } from '@douyinfe/semi-ui';
import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react';
import { pluginId, PPAP_API_URL } from '../../shared/config';
import { toast, useReturn } from '../../shared/feedback';
import { mountEntry } from '../../shared/mount-entry';
import { PpapError, refused, replyError, say } from '../../shared/ppap';
import './style.css';

const { Title, Text } = Typography;

type FieldRow = { key?: string; name: string; state: string; detail?: string | null };
type Customer = { key: string; name: string; types: { code: string; name: string }[] };
type Settings = { customer: string; required_types: string[]; updated_by?: string | null; updated_at?: string | null };
type Plan = {
  space: { name: string };
  work_item_types: { key: string; name: string }[];
  work_item_type_key: string | null;
  /** Types whose customer and required files are already saved, when PPAP says so. */
  configured_types?: string[];
  fields: FieldRow[];
  customers: Customer[];
  settings: Settings | null;
};
type Change = { apply?: true; settings?: { customer: string; required_types: string[] } };
type Status = 'done' | 'todo' | 'manual';

const READY = new Set(['ready', 'created']);
const FIXABLE = new Set(['missing', 'options_missing']);
const statusTag: Record<Status, ReactNode> = {
  done: <Tag color="green" type="light">已完成</Tag>,
  todo: <Tag color="orange" type="light">待处理</Tag>,
  manual: <Tag color="grey" type="light">需手动</Tag>,
};
// What only Feishu Project can do; PPAP cannot check it, only describe it. Each step on a line of its own.
const MANUAL: { title: string; steps: string[] }[] = [
  { title: '交资料节点表单', steps: [
    '在供应商交资料的节点表单里，依次放「PPAP 资料」字段和「PPAP 预审」控件。不放「PPAP 审核意见」和「PPAP 审核结论」。',
    '给这个节点加一个到达事件，把「PPAP 资料」的编辑权限放开给供应商角色和空间管理员。',
  ] },
  { title: '流转条件', steps: [
    '给这个节点设完成条件，只加一条：「PPAP 审核结论」同时选中 符合、待审核、人工放行 三项（几条条件要同时成立，拆成三条就永远完成不了）。',
    '失败提示写：「PPAP 审核结论」为符合、待审核或人工放行时才能完成。请在「PPAP 预审」里提交预审，按列出的各项改好后再提交。',
  ] },
  { title: '结论字段权限', steps: ['「PPAP 审核结论」只给 SQE 和空间管理员编辑，供应商只读。'] },
  { title: 'SQE 审批节点', steps: [
    '节点表单依次放「PPAP 审核结论」「PPAP 核对项」「PPAP 资料」。',
    '「节点流转 → 节点必填字段」里选「整体完成结论」。',
    'SQE 在整体完成意见里写逐项核对结论。这是 SQE 的做法，飞书项目不强制：节点设置里的「需填写整体完成意见」拦不住不写意见就完成。',
    '加一个到达事件，把「PPAP 资料」限制为只有空间管理员能改。',
  ] },
  { title: '详情页', steps: ['工作项详情的 PPAP 分组改为单栏，依次放「PPAP 审核结论」「PPAP 审核意见」，不放「PPAP 资料」。'] },
];

async function request(space: string, type: string | null, change: Change = {}): Promise<Plan> {
  const { code } = await window.JSSDK.utils.getAuthCode();
  const plugin = pluginId();
  const response = await fetch(PPAP_API_URL + '/integrations/meego/configuration', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'omit',
    body: JSON.stringify({ code, ...(plugin && { plugin_id: plugin }), project_key: space, ...(type && { work_item_type_key: type }), ...change }),
  });
  if (!response.ok) throw await replyError(response, 'configuration_failed');
  const plan: Plan = await response.json();
  if (type && plan.work_item_type_key !== type) throw new PpapError('configuration_mismatch', 0);
  return plan;
}

/** Failures that end the page: nothing on it can be done by this person. */
function closed(error: unknown): string {
  if (!(error instanceof PpapError)) return '';
  // Only PPAP registers a space; its admins cannot.
  if (error.code === 'meego_space_not_registered') return '这个空间还没开通 PPAP，请联系 PPAP 开通。';
  if (error.status === 403 && ['meego_access_denied', 'meego_space_admin_required', 'access_denied'].includes(error.code)) return '只有本空间管理员可以修改 PPAP 设置。';
  return '';
}

function failureText(error: unknown): string {
  if (!(error instanceof PpapError)) return '没有读到飞书项目里的设置，请稍后重试。';
  if (error.code === 'space_unknown') return '没有取得当前空间，请从空间的插件管理里重新打开设置。';
  if (error.code === 'space_switched') return '当前空间已切换，请重新打开设置。';
  if (error.code === 'configuration_mismatch') return '读到的设置不是所选的工作项类型，请重试。';
  return closed(error) || say(error);
}

/** The fields item: ready, what is missing (PPAP adds it), or one sentence per field PPAP cannot fix. */
function fieldsItem(fields: FieldRow[]): { status: Status; text: ReactNode; fixable: boolean } {
  const names = (rows: FieldRow[]) => rows.map(field => `「${field.name}」`).join('');
  if (fields.every(field => READY.has(field.state))) return { status: 'done', text: `${names(fields)}已就绪。`, fixable: false };
  const missing = fields.filter(field => field.state === 'missing');
  const options = fields.filter(field => field.state === 'options_missing');
  const other = fields.filter(field => !READY.has(field.state) && !FIXABLE.has(field.state));
  return {
    status: 'todo',
    fixable: missing.length + options.length > 0,
    text: <span className="configuration-lines">
      {missing.length > 0 && <Text type="tertiary">缺少{names(missing)}。</Text>}
      {options.map(field => <Text key={field.name} type="tertiary">「{field.name}」{field.detail || '缺少选项。'}</Text>)}
      {other.map(field => <Text key={field.name} type="tertiary">「{field.name}」：{field.detail || '需要在飞书项目里核对。'}</Text>)}
    </span>,
  };
}

function RulesForm({ customers, saved, busy, onSave, onCancel }: {
  customers: Customer[]; saved: Settings | null; busy: boolean;
  onSave: (settings: { customer: string; required_types: string[] }) => void; onCancel: () => void;
}) {
  return <Form className="configuration-form" labelPosition="top" initValues={{ customer: saved?.customer, types: saved?.required_types ?? [] }}
    onSubmit={values => onSave({ customer: values.customer, required_types: values.types })}>
    {({ values, formApi }) => {
      const chosen = customers.find(row => row.key === values.customer) ?? null;
      const all = chosen?.types.map(type => type.code) ?? [];
      const picked: string[] = (values.types ?? []).filter((code: string) => all.includes(code));
      return <>
        <Form.Select field="customer" label="客户" aria-label="客户" placeholder="选择客户" disabled={busy} style={{ width: 240, maxWidth: '100%' }}
          optionList={customers.map(row => ({ value: row.key, label: row.name }))}
          // Every type of the customer's list is expected until the admin narrows it down.
          onChange={key => formApi.setValue('types', customers.find(row => row.key === key)?.types.map(type => type.code) ?? [])} />
        {chosen && <>
          <Checkbox className="configuration-all" checked={picked.length === all.length} indeterminate={picked.length > 0 && picked.length < all.length}
            disabled={busy} onChange={event => formApi.setValue('types', event.target.checked ? all : [])}>全选（{picked.length} / {all.length}）</Checkbox>
          <Form.CheckboxGroup field="types" label="应交文件" noLabel direction="horizontal" disabled={busy}
            options={chosen.types.map(type => ({ value: type.code, label: type.name }))} />
        </>}
        <div className="ppap-row">
          <Button htmlType="submit" theme="solid" type="primary" loading={busy} disabled={busy || !chosen || picked.length === 0}>保存</Button>
          <Button disabled={busy} onClick={onCancel}>取消</Button>
          {chosen && picked.length === 0 && <Text type="warning" size="small">至少选一种应交文件。</Text>}
        </div>
      </>;
    }}
  </Form>;
}

function Configuration() {
  const [plan, setPlan] = useState<Plan | null>(null);
  const [busy, setBusy] = useState<'read' | 'apply' | 'save' | null>('read');
  const [failure, setFailure] = useState<{ text: string; final: boolean } | null>(null);
  const [notice, setNotice] = useState('');
  const [editing, setEditing] = useState(false);
  const latest = useRef(0);
  const writing = useRef(false);
  const space = useRef('');

  async function run(type: string | null, change: Change = {}) {
    if (writing.current) return;
    const id = ++latest.current;
    const writes = Boolean(change.apply || change.settings);
    writing.current = writes;
    setBusy(change.apply ? 'apply' : change.settings ? 'save' : 'read');
    // A note asking to check an unsure write stays through reads, until the next write.
    if (writes) setNotice('');
    try {
      const { spaceId } = await window.JSSDK.configuration.getContext();
      if (!spaceId) throw new PpapError('space_unknown', 0);
      if (space.current && space.current !== spaceId) throw new PpapError('space_switched', 0);
      space.current = spaceId;
      let result: Plan;
      let confirmed = writes;
      try {
        result = await request(spaceId, type, change);
      } catch (error) {
        if (!writes || refused(error)) throw error;
        // The write may have gone through. Read what is there now; never send it again.
        confirmed = false;
        if (latest.current === id) setNotice(change.apply ? '不确定字段是否已补齐，已重新读取，请核对。' : '不确定是否已保存，已重新读取，请核对后再保存。');
        result = await request(spaceId, type);
      }
      if (latest.current !== id) return;
      // Without a choice yet: the type already set up, else the first.
      if (!type && !result.work_item_type_key && result.work_item_types.length > 0) {
        const known = new Set(result.work_item_types.map(row => row.key));
        const first = result.configured_types?.find(key => known.has(key)) ?? result.work_item_types[0].key;
        result = await request(spaceId, first);
        if (latest.current !== id) return;
      }
      setPlan(result); setFailure(null);
      if (confirmed && change.settings) { toast('success', '已保存'); setEditing(false); }
      if (confirmed && change.apply) {
        if (result.fields.every(field => READY.has(field.state))) toast('success', '字段已补齐');
        else toast('warning', '有字段没有补齐，原因见「字段」一项');
      }
    } catch (error) {
      if (latest.current !== id) return;
      if (writes && refused(error) && !closed(error)) toast('error', failureText(error));
      else setFailure({ text: failureText(error), final: Boolean(closed(error)) });
    } finally {
      if (latest.current === id) { writing.current = false; setBusy(null); }
    }
  }

  useEffect(() => { void run(null); return () => { ++latest.current; }; }, []);
  useReturn(() => { if (plan && !busy) void run(plan.work_item_type_key); });

  const head = (types?: Plan['work_item_types'], selected?: string | null) => <div className="configuration-head">
    <Title heading={5}>PPAP 预审设置</Title>
    {types && types.length > 1 && <span id="configuration-type" className="ppap-hidden">工作项类型</span>}
    {types && types.length > 1 && <Select aria-labelledby="configuration-type" value={selected ?? undefined} disabled={busy !== null}
      optionList={types.map(type => ({ value: type.key, label: type.name }))}
      onChange={value => { setEditing(false); setNotice(''); void run(String(value)); }} style={{ minWidth: 180, maxWidth: '100%' }} />}
  </div>;

  if (!plan) {
    return <main className="ppap-page ppap-configuration">
      {head()}
      {failure ? <Empty className="configuration-empty" description={<span role="alert">{failure.text}</span>}>
        {!failure.final && <Button onClick={() => void run(null)}>重试</Button>}
      </Empty> : <div className="configuration-status" role="status" aria-label="正在读取"><Spin /></div>}
    </main>;
  }
  if (plan.work_item_types.length === 0) {
    return <main className="ppap-page ppap-configuration">{head()}<Empty className="configuration-empty" description="这个空间没有可用的工作项类型。" /></main>;
  }

  const saved = plan.settings;
  const customer = saved ? plan.customers.find(row => row.key === saved.customer) : undefined;
  const fields = fieldsItem(plan.fields);
  const items: { title: string; status: Status; text: ReactNode; action?: ReactNode; body?: ReactNode }[] = [
    {
      title: '规则与应交文件',
      status: saved ? 'done' : 'todo',
      text: saved ? `${customer?.name ?? saved.customer} · 应交 ${saved.required_types.length} 类文件` : '选客户和供应商要交的文件。',
      action: !editing && (saved
        ? <Button disabled={busy !== null} onClick={() => setEditing(true)}>修改</Button>
        : <Button theme="solid" type="primary" disabled={busy !== null} onClick={() => setEditing(true)}>设置</Button>),
      body: editing && <RulesForm customers={plan.customers} saved={saved} busy={busy === 'save'} onCancel={() => setEditing(false)}
        onSave={settings => void run(plan.work_item_type_key, { settings })} />,
    },
    {
      title: '字段',
      status: fields.status,
      text: fields.text,
      action: fields.fixable && <Button theme="solid" type="primary" loading={busy === 'apply'} disabled={busy !== null}
        onClick={() => void run(plan.work_item_type_key, { apply: true })}>补齐字段</Button>,
    },
    ...MANUAL.map(({ title, steps }) => ({
      title, status: 'manual' as Status,
      text: <Text type="tertiary">{steps.map((step, i) => <Fragment key={i}>{i > 0 && <br />}{step}</Fragment>)}</Text>,
    })),
  ];

  return <main className="ppap-page ppap-configuration">
    {head(plan.work_item_types, plan.work_item_type_key)}
    {notice && <Banner type="info" description={notice} onClose={() => setNotice('')} />}
    {failure && <Banner type="danger" description={failure.text} onClose={() => setFailure(null)} />}
    <List aria-label="预审设置清单" dataSource={items} renderItem={item => <List.Item
      header={statusTag[item.status]}
      main={<div className="configuration-item">
        <Text strong>{item.title}</Text>
        {typeof item.text === 'string' ? <Text type="tertiary">{item.text}</Text> : item.text}
        {item.body}
      </div>}
      extra={item.action || undefined} />} />
  </main>;
}

export default function main() {
  return mountEntry(<Configuration />);
}
