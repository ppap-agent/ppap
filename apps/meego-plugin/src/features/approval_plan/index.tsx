// 「PPAP 批准计划」: the space's navigation page where a space admin decides which submissions are audited and
// sees the enterprise's PPAP points. The entry is visible to every member; PPAP shows the plan to space admins only.
import { Banner, Button, InputNumber, List, Modal, RadioGroup, Spin, Tag, Typography } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { conclusionLabel } from '../../shared/audit-display';
import { mountEntry } from '../../shared/mount-entry';
import { call, PpapError, refused, say, startSession } from '../../shared/ppap';
import { beijingDay } from '../../shared/time';
import './style.css';

const { Title, Text } = Typography;

type Scope = 'submission' | 'work_item' | 'space';
type WorkItemLink = { ref?: string; name: string; url: string };
type Waiting = {
  submission_id: string; work_item: WorkItemLink; target_count: number; points: number;
  submitted_by: string | null; submitted_at: string; attempt: number; previous_conclusion: string | null;
};
type Approval = {
  id: string; scope: Scope; target: string; work_item: WorkItemLink | null;
  max_audits: number | null; used: number; approved_by: string | null; approved_at: string;
};
/** A round's result PPAP could not write into its work item: waiting for someone who may write it, or stopped. */
type Writeback = { work_item: WorkItemLink; round_number: number; state: 'waiting' | 'failed'; reason: string | null };
type Plan = {
  waiting: Waiting[]; waiting_points: number; approvals: Approval[];
  points: { total: number; used: number; remaining: number }; suggested_max_audits: number;
  writebacks?: Writeback[];
};
/** Where the submissions that waited and that this approval covers went in the approving request. */
type Settled = { accepted: number; waiting: number; not_accepted: number };
type Screen = { kind: 'loading' } | { kind: 'error'; text: string } | { kind: 'admins_only' } | { kind: 'plan'; plan: Plan };
type Notice = { text: string; type: 'success' | 'warning' };
type Body = { scope: Scope; target?: string; max_audits: number | null };
// What the admin is deciding: an approval for a waiting submission, a new limit for an approval in force, or its withdrawal.
type Decision = { row: Waiting; scope: Scope; cap: number | null } | { approval: Approval; cap: number | null } | { withdraw: Approval };

const MAX_CAP = 10000;
const number = (value: number) => value.toLocaleString('zh-CN');
const conclusionText = (value: string | null) => (value ? conclusionLabel[value as keyof typeof conclusionLabel] ?? value : '');
const validCap = (cap: number | null) => cap === null || (Number.isInteger(cap) && cap >= 1 && cap <= MAX_CAP);
const capOf = (value: number | string) => (value === '' || value === null || value === undefined ? null : Number(value));
const used = (approval: Approval) => approval.max_audits === null ? `已审核 ${approval.used} 次，不设上限` : `已审核 ${approval.used} / ${approval.max_audits} 次`;

/** What a decision did to the submissions that waited and that it covers, as PPAP answered it. */
function outcome(done: string, settled: Settled | undefined): Notice {
  const parts = [
    settled?.accepted && `${settled.accepted} 份开始审核`,
    settled?.waiting && `${settled.waiting} 份仍在等待`,
    settled?.not_accepted && `${settled.not_accepted} 份未受理（原因见对应工作项的「PPAP 预审」）`,
  ].filter(Boolean);
  return { text: done + (parts.length ? parts.join('，') + '。' : ''), type: settled?.not_accepted || settled?.waiting ? 'warning' : 'success' };
}

/** The approval in force for this scope of a waiting submission: approving it again only changes its limit. */
function inForce(plan: Plan, row: Waiting, scope: Scope): Approval | undefined {
  if (scope === 'space') return plan.approvals.find(approval => approval.scope === 'space');
  if (scope === 'work_item') return row.work_item.ref ? plan.approvals.find(approval => approval.scope === 'work_item' && approval.target === row.work_item.ref) : undefined;
  return undefined;
}

/** A new approval starts from the suggested limit; one in force keeps its own until the admin changes it. */
const capFor = (plan: Plan, row: Waiting, scope: Scope) => {
  const approval = inForce(plan, row, scope);
  return approval ? approval.max_audits : plan.suggested_max_audits ?? null;
};

function scopeName(approval: Approval): string {
  if (approval.scope === 'space') return '整个空间';
  const name = approval.work_item?.name || '工作项';
  return approval.scope === 'submission' ? `${name}（这一次）` : name;
}

function WorkItemName({ item }: { item: WorkItemLink }) {
  if (!item.url) return <Text strong>{item.name || '工作项'}</Text>;
  return <Text strong link={{ href: item.url, target: '_blank', rel: 'noopener noreferrer', onClick: event => {
    if (typeof window.JSSDK?.navigation?.open !== 'function' || event.metaKey || event.ctrlKey) return;
    event.preventDefault();
    void Promise.resolve().then(() => window.JSSDK.navigation.open(item.url, '_blank')).catch(() => window.open(item.url, '_blank', 'noopener'));
  } }}>{item.name || '工作项'}</Text>;
}

function CapInput({ value, onChange }: { value: number | null; onChange: (cap: number | null) => void }) {
  return <div className="plan-cap">
    <Text type="tertiary">最多审核次数</Text>
    <InputNumber aria-label="最多审核次数" min={1} max={MAX_CAP} precision={0} placeholder="不设上限" showClear
      value={value ?? ''} onChange={next => onChange(capOf(next))} style={{ width: 160 }} />
    <Text type="tertiary" size="small">用完后，新的提交回到这里等待批准。清空表示不设上限。</Text>
  </div>;
}

function ApprovalPlan() {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [space, setSpace] = useState('');
  const [spaceCap, setSpaceCap] = useState<number | null>(null);
  const [decision, setDecision] = useState<Decision | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [failure, setFailure] = useState('');
  const latest = useRef(0);
  const prefilled = useRef(false);
  const path = (spaceId: string, id = '') => `/integrations/meego/spaces/${encodeURIComponent(spaceId)}/approvals${id && '/' + encodeURIComponent(id)}`;

  async function read(spaceId: string) {
    const turn = ++latest.current;
    try {
      const plan = await call<Plan>(path(spaceId));
      if (turn !== latest.current) return;
      setScreen({ kind: 'plan', plan });
      // The suggested limit fills the form once; what the admin typed stays across refreshes.
      if (!prefilled.current) {
        prefilled.current = true;
        setSpaceCap(plan.suggested_max_audits ?? null);
      }
    } catch (error) {
      if (turn !== latest.current) return;
      if (error instanceof PpapError && error.code === 'meego_space_admin_required') setScreen({ kind: 'admins_only' });
      else setScreen({ kind: 'error', text: say(error) });
    }
  }

  async function load() {
    const turn = ++latest.current;
    setScreen({ kind: 'loading' }); setNotice(null); setFailure('');
    try {
      const { spaceId } = await window.JSSDK.page.getContext();
      if (!spaceId) throw new PpapError('space_unknown', 0);
      await startSession();
      if (turn !== latest.current) return;
      setSpace(spaceId);
      await read(spaceId);
    } catch (error) {
      if (turn !== latest.current) return;
      if (error instanceof PpapError && error.code === 'meego_space_admin_required') setScreen({ kind: 'admins_only' });
      else setScreen({ kind: 'error', text: error instanceof PpapError && error.code === 'space_unknown' ? '未取得当前空间，请从空间左侧导航重新打开。' : say(error) });
    }
  }
  useEffect(() => { void load(); return () => { ++latest.current; }; }, []);

  /** Send one decision. An unknown outcome is settled by reading the plan again, never by sending it twice. */
  async function decide(body: Body, done: string) {
    if (body.scope !== 'submission' && !validCap(body.max_audits)) {
      setFailure(`次数上限请填 1 到 ${MAX_CAP} 的整数，或清空表示不设上限。`);
      return false;
    }
    setBusy(true); setFailure(''); setNotice(null);
    try {
      setNotice(outcome(done, (await call<{ settled?: Settled }>(path(space), { method: 'POST', body })).settled));
      return true;
    } catch (error) {
      setFailure(refused(error) ? say(error) : '没有收到批准的回执，已重新读取批准计划，请核对后再操作。');
      return !refused(error);
    } finally {
      setBusy(false);
      await read(space);
    }
  }

  async function withdraw(approval: Approval) {
    setBusy(true); setFailure(''); setNotice(null);
    try {
      await call(path(space, approval.id), { method: 'DELETE' });
      setNotice({ text: '已撤回。已经开始的审核不受影响，之后的提交要重新批准。', type: 'success' });
    } catch (error) {
      setFailure(refused(error) ? say(error) : '没有收到撤回的回执，已重新读取批准计划，请核对后再操作。');
    } finally {
      setBusy(false);
      await read(space);
    }
    return true;
  }

  async function confirm() {
    if (!decision) return;
    const closed = 'withdraw' in decision ? await withdraw(decision.withdraw) : 'approval' in decision
      ? await decide({ scope: decision.approval.scope, ...(decision.approval.target ? { target: decision.approval.target } : {}), max_audits: decision.cap }, '已修改次数上限。')
      : await decide({
        scope: decision.scope,
        ...(decision.scope === 'submission' ? { target: decision.row.submission_id } : decision.scope === 'work_item' ? { target: decision.row.work_item.ref } : {}),
        max_audits: decision.scope === 'submission' ? null : decision.cap,
      }, '已批准。');
    if (closed) setDecision(null);
  }

  const head = <>
    <Title heading={4}>PPAP 批准计划</Title>
    <Text type="secondary">供应商在工作项里提交预审后，经空间管理员批准才开始审核，并按送审文件扣企业的 PPAP 点数。</Text>
  </>;
  if (screen.kind === 'loading') return <main className="ppap-page ppap-plan">{head}<div className="ppap-row plan-status" role="status"><Spin size="small" /><Text type="tertiary">正在读取批准计划…</Text></div></main>;
  if (screen.kind === 'admins_only') return <main className="ppap-page ppap-plan">{head}<section><Text role="status">只有本空间管理员可以查看和批准。</Text></section></main>;
  if (screen.kind === 'error') return <main className="ppap-page ppap-plan">{head}
    <section><Text type="danger" role="alert">{screen.text}</Text><div className="ppap-row"><Button onClick={() => void load()}>重试</Button></div></section>
  </main>;

  const { plan } = screen;
  const spaceApproval = plan.approvals.find(approval => approval.scope === 'space');
  const writebacks = plan.writebacks ?? [];
  const again = decision && 'row' in decision ? inForce(plan, decision.row, decision.scope) : undefined;
  return <main className="ppap-page ppap-plan">
    {head}
    {notice && <Banner type={notice.type} description={notice.text} closeIcon={null} />}
    {failure && !decision && <Banner type="danger" description={failure} closeIcon={null} />}

    <section aria-label="PPAP 点数">
      <Title heading={5}>PPAP 点数</Title>
      <div className="plan-points">
        <div><Text type="tertiary">总额</Text><Text strong>{number(plan.points.total)}</Text></div>
        <div><Text type="tertiary">已用</Text><Text strong>{number(plan.points.used)}</Text></div>
        <div><Text type="tertiary">剩余</Text><Text strong>{number(plan.points.remaining)}</Text></div>
      </div>
    </section>

    {!spaceApproval && <section aria-label="批准整个空间">
      <Title heading={5}>批准整个空间</Title>
      <Text type="secondary">批准后，本空间所有工作项的提交都直接开始审核，直到用完次数上限。</Text>
      <CapInput value={spaceCap} onChange={setSpaceCap} />
      <div className="ppap-row">
        <Button theme="solid" type="primary" loading={busy} disabled={busy}
          onClick={() => void decide({ scope: 'space', max_audits: spaceCap }, '已批准整个空间。')}>批准整个空间</Button>
      </div>
    </section>}

    <section aria-label="生效中的批准">
      <Title heading={5}>生效中的批准</Title>
      {plan.approvals.length === 0 ? <Text type="tertiary">还没有批准。</Text>
        : <List dataSource={plan.approvals} renderItem={approval => <List.Item
          main={<div className="plan-item">
            {approval.scope !== 'space' && approval.work_item ? <WorkItemName item={{ ...approval.work_item, name: scopeName(approval) }} /> : <Text strong>{scopeName(approval)}</Text>}
            <Text type="secondary">{approval.scope === 'submission' ? '这一次提交' : used(approval)}</Text>
            <Text type="tertiary" size="small">{approval.approved_by || '空间管理员'} 于 {beijingDay(approval.approved_at)} 批准</Text>
          </div>}
          extra={<div className="ppap-row">
            {approval.scope !== 'submission' && <Button disabled={busy} onClick={() => { setFailure(''); setDecision({ approval, cap: approval.max_audits }); }}>修改上限</Button>}
            <Button type="danger" disabled={busy} onClick={() => { setFailure(''); setDecision({ withdraw: approval }); }}>撤回</Button>
          </div>} />} />}
    </section>

    <section aria-label="等待批准">
      <Title heading={5}>等待批准{plan.waiting.length > 0 && `（${plan.waiting.length} 条，共 ${number(plan.waiting_points)} 点）`}</Title>
      {plan.waiting.length === 0 ? <Text type="tertiary">没有等待批准的提交。</Text>
        : <List dataSource={plan.waiting} renderItem={row => <List.Item
          main={<div className="plan-item">
            <WorkItemName item={row.work_item} />
            <Text type="secondary">{row.target_count} 份文件 · {number(row.points)} 点</Text>
            <Text type="tertiary" size="small">
              第 {row.attempt} 轮 · {row.previous_conclusion ? `上一轮${conclusionText(row.previous_conclusion)}` : '此前未审核'}
              {row.submitted_by ? ` · ${row.submitted_by}` : ''} · {beijingDay(row.submitted_at)}
            </Text>
          </div>}
          extra={<Button theme="solid" type="primary" disabled={busy} onClick={() => {
            // With the whole space approved and its limit used up, this one submission is the likely decision.
            const scope: Scope = spaceApproval ? 'submission' : 'space';
            setFailure(''); setDecision({ row, scope, cap: capFor(plan, row, scope) });
          }}>批准</Button>} />} />}
    </section>

    {writebacks.length > 0 && <section aria-label="没写进工作项的结果">
      <Title heading={5}>没写进工作项的结果</Title>
      <Text type="secondary">这些审核结果还留在 PPAP，没有写进对应工作项。</Text>
      <List dataSource={writebacks} renderItem={row => <List.Item main={<div className="plan-item">
        <div className="ppap-row">
          <WorkItemName item={row.work_item} />
          <Text type="secondary">第 {row.round_number} 轮</Text>
          <Tag color={row.state === 'failed' ? 'red' : 'orange'}>{row.state === 'failed' ? '已停止' : '等待写入'}</Tag>
        </div>
        {row.reason && <Text type="tertiary" size="small">{row.reason}</Text>}
      </div>} />} />
    </section>}

    <div className="ppap-row plan-refresh"><Button disabled={busy} onClick={() => void read(space)}>刷新</Button></div>

    {/* Kept inside a phone's width; the host's narrow navigation page is no wider. */}
    <Modal style={{ maxWidth: 'calc(100vw - 24px)' }} visible={decision !== null} title={!decision ? '' : 'withdraw' in decision ? '撤回批准' : 'approval' in decision ? '修改次数上限' : '批准'}
      okText={decision && 'withdraw' in decision ? '撤回' : '确认'} okButtonProps={decision && 'withdraw' in decision ? { type: 'danger' } : undefined} cancelText="取消"
      confirmLoading={busy} onOk={() => void confirm()} onCancel={() => { setDecision(null); setFailure(''); }} maskClosable={false}>
      {decision && ('withdraw' in decision
        ? <Text>撤回「{scopeName(decision.withdraw)}」的批准？已经开始的审核不受影响，之后的提交要重新批准。</Text>
        : 'approval' in decision ? <div className="plan-decision">
          <Text>{scopeName(decision.approval)}：{used(decision.approval)}</Text>
          <Text type="tertiary" size="small">只改次数上限，已审核的次数照算；要从零算起，先撤回再批准。</Text>
          <CapInput value={decision.cap} onChange={cap => setDecision({ ...decision, cap })} />
        </div>
        : <div className="plan-decision">
          <Text strong>{decision.row.work_item.name || '工作项'}</Text>
          <RadioGroup aria-label="批准范围" direction="vertical" value={decision.scope}
            onChange={event => {
              const scope = event.target.value as Scope;
              setDecision({ ...decision, scope, cap: capFor(plan, decision.row, scope) });
            }}
            options={[
              { value: 'submission', label: `这一次（${number(decision.row.points)} 点）` },
              ...(decision.row.work_item.ref ? [{ value: 'work_item', label: '这个工作项：之后的提交也直接审核' }] : []),
              { value: 'space', label: '整个空间：所有工作项的提交都直接审核' },
            ]} />
          {again && <Text type="tertiary" size="small">这个范围已经批准过，{used(again)}。确认后只改次数上限，已审核的次数照算；要从零算起，先撤回再批准。</Text>}
          {decision.scope !== 'submission' && <CapInput value={decision.cap} onChange={cap => setDecision({ ...decision, cap })} />}
        </div>)}
      {failure && decision && <Text type="danger" role="alert">{failure}</Text>}
    </Modal>
  </main>;
}

export default function main() {
  return mountEntry(<ApprovalPlan />);
}
