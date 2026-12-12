// Configuration uses a fresh auth code per request and never creates a host session.
import { Banner, Button, Empty, List, Select, Spin, Tag, Typography } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { pluginId, PPAP_API_URL } from '../../shared/config';
import { useVisiblePanel } from '../../shared/visible-panel';
import { toast, useReturn } from '../../shared/feedback';
import { mountEntry } from '../../shared/mount-entry';
import { PpapError, refused, replyError, say } from '../../shared/ppap';
import { audited, problems, REVIEW_KEYS, same, tabled, unavailableTypes, uses, type Settings } from './settings';
import { Mappings, type Sources } from './Mappings';
import './style.css';

const { Title, Text } = Typography;

type FieldRow = { key?: string; name: string; state: string; detail?: string | null };
type Allowance = 'none' | 'available' | 'exhausted';
type Plan = Sources & {
  space: { name: string; allowance?: Allowance };
  work_item_types: { key: string; name: string }[];
  work_item_type_key: string | null;
  /** Types whose settings are already saved, when PPAP says so. */
  configured_types?: string[];
  review_paths?: ('direct' | 'precheck')[];
  fields: FieldRow[];
};
type Change = { apply?: true; settings?: Settings };
type Status = 'done' | 'todo' | 'configured' | 'editing';

const READY = new Set(['ready', 'created']);
const FIXABLE = new Set(['missing', 'options_missing']);
const allowanceText: Record<Allowance, string> = {
  none: '尚未批准整空间用点。可在「PPAP 批准计划」按工作项或单次提交批准。',
  available: '整空间已批准用点。提交时，PPAP 按文件数核对可用点数。授权范围和上限见「PPAP 批准计划」。',
  exhausted: '整空间批准的点数已用完。可在「PPAP 批准计划」查看单项批准或调整上限。',
};
const statusTag: Record<Status, ReactNode> = {
  configured: <Tag color="green" type="light">已配置</Tag>,
  editing: <Tag color="blue" type="light">编辑中</Tag>,
  done: <Tag color="green" type="light">已完成</Tag>,
  todo: <Tag color="orange" type="light">待处理</Tag>,
};
function workflowNote(paths: Plan['review_paths']): string {
  if (!paths) return '未能核对资料评审路径。';
  if (!paths.length) return '尚未登记资料评审路径。请由接入负责人核对流程模板及递交、评审节点。';
  if (paths.includes('precheck')) return paths.includes('direct')
    ? '已登记直连与独立预审流程。请按实际使用的模板分别核对，独立预审尚未启用自动送审。'
    : '已登记独立预审节点。尚未启用自动送审，请勿增加第二个提交入口。';
  return '已登记资料递交到评审的直连路径。实际工作项还需匹配已登记的模板版本。';
}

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
  field_type_mismatch: '「评审结果写到哪」里有栏的类型不对：认可状态要单选栏，分类要单选栏或文本栏，截止日期要日期栏，清单要附件栏。',
  approval_options_invalid: '认可状态的三个选项要各不相同，并且都是这个栏里的选项。',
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
  if (unavailableTypes(saved, types, kinds).length || problems(saved, fields, plan.catalog ?? []).size)
    return '部分已保存的映射当前不可用，请核对后修改。';
  return '';
}

function savedSummary(plan: Plan, saved: Settings) {
  const customer = plan.customers.find(row => row.code === saved.customer);
  const types = audited(customer, plan.reference_kinds ?? []);
  const without = types.filter(type => !saved.type_fields.some(row => !row.reference && row.type_code === type.code));
  const references = saved.type_fields.filter(row => row.reference).length;
  const written = REVIEW_KEYS.filter(key => key.endsWith('_field_key') && saved.review_fields?.[key]).length;
  return <div className="configuration-lines">
    <Text>{customer?.name} · {types.length} 种文件里 {types.length - without.length} 种已有栏{references > 0 && ` · ${references} 个栏只用来比对`}</Text>
    {without.length > 0 && <details>
      <summary>查看未送审的 {without.length} 种资料</summary>
      <Text type="secondary">{without.map(type => type.name).join('、')}</Text>
    </details>}
    <Text type="secondary">{written ? `评审结果写到 ${written} 个栏` : '评审结果不写进栏，确认时只完成或退回节点'}</Text>
  </div>;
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
        else toast('warning', '有字段没有补齐，原因见「字段」一项');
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
    <Title heading={5}>PPAP 预审设置</Title>
    {types && types.length > 1 && <span id="configuration-type" className="ppap-hidden">工作项类型</span>}
    {types && types.length > 1 && <Select aria-labelledby="configuration-type" value={selected ?? undefined} disabled={busy !== null}
      optionList={types.map(type => ({ value: type.key, label: type.name }))}
      onChange={value => { setEditing(false); setNotice(''); setRefusal(''); void run(String(value)); }} style={{ minWidth: 180, maxWidth: '100%' }} />}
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
  const items: { title: string; status: Status; text: ReactNode; action?: ReactNode; body?: ReactNode }[] = [
    {
      title: '字段',
      status: fields.status,
      text: fields.text,
      action: fields.fixable && <Button theme="solid" type="primary" loading={busy === 'apply'} disabled={busy !== null}
        onClick={() => void run(plan.work_item_type_key, { apply: true })}>补齐字段</Button>,
    },
    {
      title: '审核标准与字段',
      status: editing ? 'editing' : saved && !issue ? 'configured' : 'todo',
      text: issue || (saved
        ? !open && savedSummary(plan, saved)
        : '选择审核标准，核对每类文件放在哪个栏、评审结果写到哪，然后保存。'),
      action: !open && <Button disabled={busy !== null} onClick={() => setEditing(true)}>修改</Button>,
      body: open && <Mappings key={plan.work_item_type_key} sources={plan} busy={busy !== null} refusal={refusal} onEdit={() => setRefusal('')}
        onSave={settings => void run(plan.work_item_type_key, { settings })}
        onCancel={saved ? () => { setEditing(false); setRefusal(''); } : undefined} />,
    },
  ];

  return <main ref={panel} className="ppap-page ppap-configuration">
    {head(plan.work_item_types, plan.work_item_type_key)}
    {notice && <Banner type="info" description={notice} onClose={() => setNotice('')} />}
    {failure && <Empty description={<span role="alert">{failure.text}</span>}>
      <Button disabled={busy !== null} onClick={() => void run(failure.type)}>重试</Button>
    </Empty>}
    <div hidden={Boolean(failure)}>
      <div className="configuration-context">
        <Text>{allowance ?? '整空间用点授权待核对，请查看「PPAP 批准计划」。'}</Text>
      </div>
      <List aria-label="预审设置清单" dataSource={items} renderItem={item => <List.Item
        header={statusTag[item.status]}
        main={<div className="configuration-item">
          <Text strong>{item.title}</Text>
          {typeof item.text === 'string' ? <Text type="tertiary">{item.text}</Text> : item.text}
          {item.body}
        </div>}
        extra={item.action || undefined} />} />
      <section className="configuration-native" aria-label="原生流程与权限">
        <Text strong>原生流程与权限</Text>
        <Text>{workflowNote(plan.review_paths)}</Text>
        <Text type="secondary">本页无法核实实际表单和权限。首次启用或更改流程后，请供应商和 SQE 分别核对自己的入口。</Text>
        <details>
          <summary>查看原生配置说明</summary>
          <div className="configuration-native-step">
            <Text strong>供应商</Text>
            <Text type="secondary">在原附件栏提交和整改，能读全「PPAP 审核意见」。退回后附件栏应解锁。使用「PPAP 预审」提交时，核对资料范围和用点，避免重复入口。</Text>
          </div>
          <div className="configuration-native-step">
            <Text strong>评审与流转</Text>
            <Text type="secondary">限制「PPAP 审核结论」的编辑权限和「PPAP 核对项」的查看权限。只有评审负责人能人工放行，放行后仍需评审签字。换件或节点重开后，旧结论不能通过原生按钮、接口或自动化推动流转。</Text>
          </div>
        </details>
      </section>
    </div>
  </main>;
}

export default function main() {
  return mountEntry(<Configuration />);
}
