// The plugin's configuration page: the space admin prepares the PPAP fields of a work item type and chooses
// the customer's rules and the files suppliers must hand in. Every request carries a fresh auth code; no session.
import { Banner, Button, CheckboxGroup, List, Select, Spin, Tag, Typography } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { pluginId, PPAP_API_URL } from '../../shared/config';
import { mountEntry } from '../../shared/mount-entry';
import { PpapError, refused, replyError, say } from '../../shared/ppap';
import { beijingDay } from '../../shared/time';
import './style.css';

const { Title, Text } = Typography;

type TagColor = 'green' | 'orange' | 'red' | 'grey';
const fieldStates: Record<string, { text: string; color: TagColor }> = {
  ready: { text: '已就绪', color: 'green' },
  created: { text: '已创建', color: 'green' },
  missing: { text: '待创建', color: 'orange' },
  options_missing: { text: '待补选项', color: 'orange' },
  conflict: { text: '需手动处理', color: 'red' },
  failed: { text: '未完成', color: 'red' },
  unknown: { text: '结果待核实', color: 'grey' },
};
const fixable = new Set(['missing', 'options_missing']);

type FieldRow = { key?: string; name: string; state: string; detail?: string | null };
type Customer = { key: string; name: string; types: { code: string; name: string }[] };
type Settings = { customer: string; required_types: string[]; updated_by?: string | null; updated_at?: string | null };
type Plan = {
  space: { name: string };
  work_item_types: { key: string; name: string }[];
  work_item_type_key: string | null;
  fields: FieldRow[];
  customers: Customer[];
  settings: Settings | null;
};
type Change = { apply?: true; settings?: { customer: string; required_types: string[] } };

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

function failureText(error: unknown): string {
  if (!(error instanceof PpapError)) return '未能读取飞书中的设置，请稍后重新检查。';
  if (error.code === 'space_unknown') return '未取得当前空间，请从空间的插件管理里重新打开设置。';
  if (error.code === 'space_switched') return '当前空间已切换，请重新打开设置。';
  if (error.code === 'configuration_mismatch') return '读到的设置不属于所选工作项类型，请重新检查。';
  // Only PPAP registers a space; its admins cannot.
  if (error.code === 'meego_space_not_registered') return '这个空间还没开通 PPAP，请联系 PPAP 开通。';
  if (error.status === 403 && ['meego_access_denied', 'meego_space_admin_required', 'access_denied'].includes(error.code)) {
    return '只有本空间管理员可以修改 PPAP 设置。';
  }
  return say(error);
}

function Configuration() {
  const [plan, setPlan] = useState<Plan | null>(null);
  const [selected, select] = useState<string | null>(null);
  const [busy, setBusy] = useState<'read' | 'apply' | 'save' | null>('read');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [customer, setCustomer] = useState<string | null>(null);
  const [types, setTypes] = useState<string[]>([]);
  const latest = useRef(0);
  const writing = useRef(false);
  const space = useRef('');

  async function run(type: string | null, change: Change = {}) {
    if (writing.current) return;
    const id = ++latest.current;
    const writes = Boolean(change.apply || change.settings);
    writing.current = writes;
    setBusy(change.apply ? 'apply' : change.settings ? 'save' : 'read');
    setError(''); setNotice(''); select(type);
    try {
      const { spaceId } = await window.JSSDK.configuration.getContext();
      if (!spaceId) throw new PpapError('space_unknown', 0);
      if (space.current && space.current !== spaceId) throw new PpapError('space_switched', 0);
      space.current = spaceId;
      let result: Plan;
      let confirmed = writes;
      try {
        result = await request(spaceId, type, change);
      } catch (failure) {
        if (!writes || refused(failure)) throw failure;
        // The write may have gone through. Read what is there now; never send it again.
        confirmed = false;
        if (latest.current === id) setNotice(change.apply ? '没有收到补齐字段的回执，已重新读取，请核对下面的结果。' : '没有收到保存的回执，已重新读取，请核对后再保存。');
        result = await request(spaceId, type);
      }
      if (latest.current !== id) return;
      if (!type && !result.work_item_type_key && result.work_item_types.length === 1) {
        result = await request(spaceId, result.work_item_types[0].key);
        if (latest.current !== id) return;
      }
      setPlan(result); select(result.work_item_type_key);
      if (confirmed && change.settings) setNotice('已保存。');
    } catch (failure) {
      if (latest.current === id) {
        if (!writes) setPlan(null);
        setError(failureText(failure));
      }
    } finally {
      if (latest.current === id) { writing.current = false; setBusy(null); }
    }
  }

  useEffect(() => { void run(null); return () => { ++latest.current; }; }, []);

  // The form shows what is saved for the chosen type; it starts over when that changes.
  const saved = plan?.settings ?? null;
  const savedKey = `${plan?.work_item_type_key ?? ''}|${saved ? `${saved.customer}:${saved.required_types.join(',')}` : ''}`;
  useEffect(() => {
    setCustomer(saved?.customer ?? null);
    setTypes(saved?.required_types ?? []);
  }, [savedKey]);

  const current = plan && selected && plan.work_item_type_key === selected ? plan : null;
  const fields = current?.fields ?? [];
  const canApply = fields.some(field => fixable.has(field.state));
  const chosen = current?.customers.find(row => row.key === customer) ?? null;
  const required = chosen ? chosen.types.filter(type => types.includes(type.code)).map(type => type.code) : [];

  function chooseCustomer(key: string) {
    setCustomer(key);
    // Every type of the customer's list is expected until the admin narrows it down.
    setTypes(current?.customers.find(row => row.key === key)?.types.map(type => type.code) ?? []);
  }

  return <main className="ppap-page ppap-configuration">
    <Title heading={4}>PPAP 预审设置</Title>
    <Text type="secondary">为本空间的工作项准备 PPAP 预审：补齐字段，选好客户规则和应交文件。这里的操作不会开始审核，也不扣点数。</Text>

    {plan && <section aria-label="空间">
      <div className="ppap-row"><Text type="tertiary">空间</Text><Text strong>{plan.space.name}</Text></div>
      {plan.work_item_types.length > 1
        ? <div className="ppap-row configuration-field">
          <Text type="tertiary" id="configuration-type">工作项类型</Text>
          <Select aria-labelledby="configuration-type" placeholder="请选择" value={selected ?? undefined} disabled={busy === 'apply' || busy === 'save'}
            optionList={plan.work_item_types.map(type => ({ value: type.key, label: type.name }))}
            onChange={value => void run(String(value))} style={{ minWidth: 200, maxWidth: '100%' }} />
        </div>
        : <div className="ppap-row"><Text type="tertiary">工作项类型</Text><Text>{plan.work_item_types[0]?.name ?? '当前空间没有可用的工作项类型。'}</Text></div>}
    </section>}

    {busy && <div className="ppap-row configuration-status" role="status"><Spin size="small" />
      <Text type="tertiary">{busy === 'apply' ? '正在补齐字段，随后从飞书读回结果…' : busy === 'save' ? '正在保存…' : '正在读取飞书中的设置…'}</Text></div>}
    {notice && <Banner type="info" description={notice} closeIcon={null} />}
    {error && <Banner type="danger" description={error} closeIcon={null} />}

    {fields.length > 0 && <section aria-label="字段">
      <Title heading={5}>字段</Title>
      <List dataSource={fields} renderItem={field => {
        const state = fieldStates[field.state] ?? { text: '需核对', color: 'grey' as TagColor };
        return <List.Item main={<div>
          <div className="ppap-row"><Text strong>{field.name}</Text><Tag color={state.color}>{state.text}</Tag></div>
          {field.detail && <Text type="tertiary" size="small">{field.detail}</Text>}
        </div>} />;
      }} />
      {canApply && <div className="ppap-row configuration-actions">
        <Button theme="solid" type="primary" disabled={!!busy} onClick={() => void run(selected, { apply: true })}>补齐字段</Button>
        <Text type="tertiary" size="small">创建缺少的字段，并给「PPAP 审核结论」补上缺少的选项。</Text>
      </div>}
    </section>}

    {current && <section aria-label="客户与应交文件">
      <Title heading={5}>客户与应交文件</Title>
      <Text type="tertiary" size="small">供应商提交时按这里选的客户规则审核，缺交的应交文件会写进意见表。</Text>
      <div className="ppap-row configuration-field">
        <Text type="tertiary" id="configuration-customer">客户</Text>
        <Select aria-labelledby="configuration-customer" placeholder="选择客户" value={customer ?? undefined} disabled={!!busy}
          optionList={current.customers.map(row => ({ value: row.key, label: row.name }))}
          onChange={value => chooseCustomer(String(value))} style={{ minWidth: 200, maxWidth: '100%' }} />
      </div>
      {chosen && <div className="configuration-field">
        <Text type="tertiary" id="configuration-types">应交文件（{required.length} / {chosen.types.length}）</Text>
        <CheckboxGroup aria-labelledby="configuration-types" className="configuration-types" value={required} disabled={!!busy}
          options={chosen.types.map(type => ({ value: type.code, label: type.name }))}
          onChange={values => setTypes(values.map(String))} />
      </div>}
      <div className="ppap-row configuration-actions">
        <Button theme="solid" type="primary" disabled={!!busy || !chosen || required.length === 0}
          onClick={() => chosen && void run(selected, { settings: { customer: chosen.key, required_types: required } })}>保存</Button>
        {chosen && required.length === 0 && <Text type="warning" size="small">至少选一种应交文件。</Text>}
        {saved?.updated_at && <Text type="tertiary" size="small">上次由{saved.updated_by || '空间管理员'}于 {beijingDay(saved.updated_at)} 保存</Text>}
      </div>
    </section>}

    <section aria-label="使用说明">
      <Title heading={5}>使用说明</Title>
      <ol className="ppap-steps">
        <li>在工作项详情页布局里加入「PPAP 资料」「PPAP 审核结论」「PPAP 审核意见」「PPAP 意见表」「PPAP 轮次」五个字段。「PPAP 轮次」是第几轮预审，受理时由 PPAP 写入。</li>
        <li>在供应商交资料的节点表单里放入「PPAP 资料」字段和「PPAP 预审」控件，资料放在上面，供应商在节点里上传后直接提交预审。</li>
        <li>给这个节点设置完成条件：「PPAP 审核结论」为 符合、待审核 或 人工放行 时才能完成。</li>
        <li>「PPAP 审核结论」的编辑权限只给 SQE 角色和空间管理员。机器判错时，由 SQE 改为「人工放行」。PPAP 以批准人或其他空间管理员的身份写入审核结果；他们都不能编辑这个字段时，结果写不进工作项，字段里会留着上一轮的结论。</li>
        <li>在这个节点之后加一个 SQE 审批节点，SQE 在待办里看意见表并审批。在该节点的「节点流转」里把「整体完成结论」设为节点必填字段，审批时必须选通过、未通过或有条件通过。</li>
        <li>把「PPAP 批准计划」页面固定到空间左侧导航。空间管理员在那里批准用量、查看点数。</li>
        <li>建议建一个按「PPAP 审核结论」分组的视图，方便 SQE 找到待审核和不符合的工作项；再加一个统计各结论数量的图表。要列出等 SQE 审批的工作项，视图条件用「进行中节点」包含 SQE 审批节点，不要用「流程节点」，后者会把已结束的工作项也列进来。</li>
        <li>建议再按「PPAP 轮次」建一个视图或图表，看各工作项改了几轮、哪些工作项轮次多，方便 SQE 跟进。</li>
      </ol>
    </section>

    {!busy && <div className="ppap-row configuration-actions"><Button onClick={() => void run(plan ? selected : null)}>重新检查</Button></div>}
  </main>;
}

export default function main() {
  return mountEntry(<Configuration />);
}
