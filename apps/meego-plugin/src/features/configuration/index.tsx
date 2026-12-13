// Configuration uses a fresh auth code per request and never creates a host session.
import { Banner, Button, Empty, Select, Spin, Tag, Typography } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { pluginId, PPAP_API_URL } from '../../shared/config';
import { useVisiblePanel } from '../../shared/visible-panel';
import { toast, useReturn } from '../../shared/feedback';
import { mountEntry } from '../../shared/mount-entry';
import { PpapError, refused, replyError, say } from '../../shared/ppap';
import { audited, problems, same, tabled, unavailableTypes, uses, type Settings } from './settings';
import { Mappings, type Sources } from './Mappings';
import './style.css';

const { Text } = Typography;

type FieldRow = { key?: string; name: string; state: string; detail?: string | null };
type Allowance = 'none' | 'available' | 'exhausted';
type Plan = Sources & {
  space: { name: string; allowance?: Allowance };
  work_item_types: { key: string; name: string }[];
  work_item_type_key: string | null;
  /** Types whose settings are already saved, when PPAP says so. */
  configured_types?: string[];
  fields: FieldRow[];
};
type Change = { apply?: true; settings?: Settings };
type Status = 'done' | 'todo' | 'configured' | 'editing';

const READY = new Set(['ready', 'created']);
const FIXABLE = new Set(['missing', 'options_missing']);
const allowanceText: Record<Allowance, string> = {
  none: '本空间尚未统一批准用点。可在「PPAP 批准计划」按工作项或单次提交批准。',
  available: '本空间已批准用点。额度和使用情况见「PPAP 批准计划」。',
  exhausted: '本空间额度已用完。可在「PPAP 批准计划」查看单项批准或调整上限。',
};
const statusTag: Record<Status, ReactNode> = {
  configured: <Tag color="green" type="light">已配置</Tag>,
  editing: <Tag color="blue" type="light">编辑中</Tag>,
  done: <Tag color="green" type="light">已就绪</Tag>,
  todo: <Tag color="orange" type="light">待处理</Tag>,
};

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

// Why PPAP did not save the mapping, for the codes that may come without a sentence of their own.
const NOT_SAVED: Record<string, string> = {
  invalid_space_settings: '这份设置不完整，没有保存。请刷新页面后重新填写。',
  customer_not_offered: '这个审核标准现在不能选，请重新选择审核标准。',
  type_not_in_customer: '有的文件类型不属于所选择审核标准，请重新选择审核标准后再核对一遍。',
  field_bound_twice: '有一个栏被选了两次，一个栏只能选一次。',
  field_not_attachment: '「文件放在哪个栏」里只能选附件栏，请重新选。',
};

function failureText(error: unknown): string {
  if (!(error instanceof PpapError)) return '没有读到飞书项目里的设置，请稍后重试。';
  if (error.code === 'space_unknown') return '没有取得当前空间，请从空间的插件管理里重新打开设置。';
  if (error.code === 'space_switched') return '当前空间已切换，请重新打开设置。';
  if (error.code === 'configuration_mismatch') return '读到的设置不是所选的工作项类型，请重试。';
  return closed(error) || error.text || NOT_SAVED[error.code] || say(error);
}

function mappingProblem(plan: Plan, saved: Settings): string {
  const customer = plan.customers.find(row => row.code === saved.customer);
  if (!customer) return '原来选的审核标准当前不可用，请重新选择审核标准。';
  const kinds = plan.reference_kinds ?? [];
  const types = audited(customer, kinds);
  const fields = uses(saved, types, kinds);
  if (unavailableTypes(saved, types, kinds).length || problems(fields, plan.catalog ?? []).size)
    return '部分已保存的映射当前不可用，请核对后修改。';
  if (!saved.type_fields.some(row => !row.reference)) return '目前只有比对资料。请至少关联一个送审附件栏。';
  return '';
}

function savedSummary(plan: Plan, saved: Settings) {
  const customer = plan.customers.find(row => row.code === saved.customer);
  const types = audited(customer, plan.reference_kinds ?? []);
  const without = types.filter(type => !saved.type_fields.some(row => !row.reference && row.type_code === type.code));
  const references = saved.type_fields.filter(row => row.reference).length;
  return <div className="configuration-lines">
    <Text>{customer?.name} · 已关联 {types.length - without.length} / {types.length} 种资料{references > 0 && ` · ${references} 个附件栏仅用于比对`}</Text>
    {without.length > 0 && <details>
      <summary>查看未送审的 {without.length} 种资料</summary>
      <ul className="configuration-excluded">{without.map(type => <li key={type.code}>{type.name}</li>)}</ul>
    </details>}
  </div>;
}

/** The fields item: ready, what is missing (PPAP adds it), or one sentence per field PPAP cannot fix. */
function fieldsItem(fields: FieldRow[]): { status: Status; text: ReactNode; fixable: boolean } {
  const names = (rows: FieldRow[]) => rows.map(field => `「${field.name}」`).join('');
  if (fields.every(field => READY.has(field.state))) return {
    status: 'done', text: <Text type="secondary">{fields.map(field => field.name).join('、')}</Text>, fixable: false,
  };
  const missing = fields.filter(field => field.state === 'missing');
  const options = fields.filter(field => field.state === 'options_missing');
  const other = fields.filter(field => !READY.has(field.state) && !FIXABLE.has(field.state));
  return {
    status: 'todo',
    fixable: missing.length + options.length > 0,
    text: <span className="configuration-lines">
      {missing.length > 0 && <Text type="secondary">缺少{names(missing)}。</Text>}
      {options.map(field => <Text key={field.name} type="tertiary">「{field.name}」{field.detail || '缺少选项。'}</Text>)}
      {other.map(field => <Text key={field.name} type="tertiary">「{field.name}」：{field.detail || '需要在飞书项目里核对。'}</Text>)}
    </span>,
  };
}

function Configuration() {
  const panel = useVisiblePanel<HTMLElement>();
  const [plan, setPlan] = useState<Plan | null>(null);
  const [busy, setBusy] = useState<'read' | 'apply' | 'save' | null>('read');
  const [failure, setFailure] = useState<{ text: string; final: boolean; type: string | null } | null>(null);
  const [notice, setNotice] = useState('');
  const [editing, setEditing] = useState(false);
  const [refusal, setRefusal] = useState('');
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
    if (writes) { setNotice(''); setRefusal(''); }
    // Keep the draft until a read confirms the save.
    if (change.settings) setEditing(true);
    try {
      const { spaceId } = await window.JSSDK.configuration.getContext();
      if (!spaceId) throw new PpapError('space_unknown', 0);
      if (space.current && space.current !== spaceId) throw new PpapError('space_switched', 0);
      space.current = spaceId;
      let result: Plan;
      try {
        result = await request(spaceId, type, change);
      } catch (error) {
        if (!writes || refused(error)) throw error;
        // The write may have gone through. Read what is there now; never send it again.
        result = await request(spaceId, type);
      }
      if (latest.current !== id) return;
      const confirmed = writes && (!change.settings || same(result.settings, change.settings));
      if (change.settings && !confirmed) setNotice('当前保存的设置与刚才提交的内容不一致。请核对后再保存。');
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
        if (result.fields.length && result.fields.every(field => READY.has(field.state))) toast('success', '字段已补齐');
        else toast('warning', '有字段没有补齐，请检查结果写回字段');
      }
    } catch (error) {
      if (latest.current !== id) return;
      const accessLost = error instanceof PpapError && [401, 403].includes(error.status);
      if (change.settings && refused(error) && !accessLost && !closed(error)) setRefusal(failureText(error));
      else if (writes && refused(error) && !accessLost && !closed(error)) toast('error', failureText(error));
      else {
        const final = Boolean(closed(error)) || (error instanceof PpapError && error.code === 'space_switched');
        if (final || accessLost) {
          setPlan(null); setEditing(false);
        }
        setFailure({ text: failureText(error), final, type });
      }
    } finally {
      if (latest.current === id) { writing.current = false; setBusy(null); }
    }
  }

  useEffect(() => { void run(null); return () => { ++latest.current; }; }, []);
  useReturn(() => { if (plan && !busy) void run(failure ? failure.type : plan.work_item_type_key); });

  const head = (types?: Plan['work_item_types'], selected?: string | null) => <div className="configuration-head">
    <h1>PPAP 审核设置</h1>
    {!!types?.length && <div className="configuration-choice">
      <span id="configuration-type">工作项类型</span>
      {types.length === 1 ? <Text strong>{types[0].name}</Text> :
        <Select aria-labelledby="configuration-type" value={selected ?? undefined} disabled={busy !== null}
          dropdownClassName="configuration-options" optionList={types.map(type => ({ value: type.key, label: type.name }))}
          onChange={value => { setEditing(false); setNotice(''); setRefusal(''); void run(String(value)); }} />}
    </div>}
  </div>;

  if (!plan) {
    return <main ref={panel} className="ppap-page ppap-configuration">
      {head()}
      {failure ? <Empty className="configuration-empty" description={<span role="alert">{failure.text}</span>}>
        {!failure.final && <Button disabled={busy !== null} onClick={() => void run(failure.type)}>重试</Button>}
      </Empty> : <div className="configuration-status" role="status" aria-label="正在读取"><Spin /></div>}
    </main>;
  }
  if (plan.work_item_types.length === 0) {
    return <main ref={panel} className="ppap-page ppap-configuration">{head()}<Empty className="configuration-empty" description="这个空间没有可用的工作项类型。" /></main>;
  }

  const saved = tabled(plan.settings) ? plan.settings : null;
  const fields = fieldsItem(plan.fields);
  const issue = saved ? mappingProblem(plan, saved) : '';
  const open = editing || !saved;
  const allowance = plan.space.allowance && allowanceText[plan.space.allowance];
  const status = editing ? 'editing' : saved && !issue ? 'configured' : 'todo';
  return <main ref={panel} className="ppap-page ppap-configuration">
    {head(plan.work_item_types, plan.work_item_type_key)}
    {notice && <Banner type="info" description={notice} onClose={() => setNotice('')} />}
    {failure && <Empty description={<span role="alert">{failure.text}</span>}>
      <Button disabled={busy !== null} onClick={() => void run(failure.type)}>重试</Button>
    </Empty>}
    <div hidden={Boolean(failure)}>
      <div className="configuration-context">
        <Text type={plan.space.allowance === 'available' ? 'secondary' : 'warning'}>
          {allowance ?? '请在「PPAP 批准计划」核对本空间的用点授权。'}
        </Text>
      </div>
      <ul className="configuration-sections" aria-label="审核设置清单">
        <li>
          <div className="configuration-heading">
            <h2>结果写回字段</h2>{statusTag[fields.status]}
            {fields.fixable && <Button theme="solid" type="primary" loading={busy === 'apply'} disabled={busy !== null}
              onClick={() => void run(plan.work_item_type_key, { apply: true })}>补齐字段</Button>}
          </div>
          {fields.text}
        </li>
        <li>
          <div className="configuration-heading">
            <h2>审核标准与附件栏</h2>{statusTag[status]}
            {!open && <Button disabled={busy !== null} onClick={() => setEditing(true)}>修改</Button>}
          </div>
          {issue && <Text type="warning">{issue}</Text>}
          {open ? <Mappings key={plan.work_item_type_key} sources={plan} busy={busy !== null} refusal={refusal}
            onEdit={() => { setRefusal(''); setNotice(''); }}
            onSave={settings => void run(plan.work_item_type_key, { settings })}
            onCancel={saved ? () => { setEditing(false); setRefusal(''); setNotice(''); } : undefined} />
            : savedSummary(plan, saved)}
        </li>
      </ul>
      <details className="configuration-native">
        <summary>审核入口与权限</summary>
        <Text type="secondary">把审核控件放在工作项附件栏附近。用实际办理人的账号确认能看到相应附件、发起审核并读取结果。</Text>
      </details>
    </div>
  </main>;
}

export default function main() {
  return mountEntry(<Configuration />);
}
