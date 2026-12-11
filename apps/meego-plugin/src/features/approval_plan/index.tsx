// 「PPAP 批准计划」: the space's navigation page where a space admin decides which submissions are audited, up to how
// many PPAP points. What needs the admin comes first: submissions waiting for approval and results not written into
// their work items. The entry is visible to every member; PPAP shows the plan to space admins only.
import { Banner, Button, Descriptions, Empty, InputNumber, Spin, Table, Tag, Typography } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { confirm, toast, useReturn } from '../../shared/feedback';
import { mountEntry } from '../../shared/mount-entry';
import { call, PpapError, refused, say, startSession } from '../../shared/ppap';
import { beijingDay, beijingMinute } from '../../shared/time';
import './style.css';

const { Title, Text } = Typography;

type Scope = 'submission' | 'work_item' | 'space';
type WorkItemLink = { ref?: string; name: string; url: string; project_key?: string; work_item_type_key?: string; work_item_id?: string };
type Waiting = {
  submission_id: string; work_item: WorkItemLink; target_count: number; points: number;
  submitted_by: string | null; submitted_at: string;
  /** An approval in force covers it (it starts shortly); false with a reason when its points do not. */
  covered?: boolean; reason?: string | null;
};
type Approval = {
  id: string; scope: Scope; target: string; work_item: WorkItemLink | null;
  max_points: number | null; used_points: number; exhausted?: boolean; approved_by: string | null; approved_at: string;
};
/** A round's result PPAP could not write into its work item: waiting for someone who may write it, or stopped. */
type Writeback = { work_item: WorkItemLink; round_number: number; state: 'waiting' | 'failed'; reason: string | null };
type Plan = {
  waiting: Waiting[]; waiting_points: number; approvals: Approval[];
  points: { total: number; used: number; remaining: number }; points_per_file?: number; suggested_max_points: number | null;
  writebacks?: Writeback[];
};
/** Where the submissions that waited and that this approval covers went in the approving request. */
type Settled = { accepted: number; waiting: number; not_accepted: number };
type Screen = { kind: 'loading' } | { kind: 'error'; text: string } | { kind: 'admins_only' } | { kind: 'plan'; plan: Plan };
type Body = { scope: Scope; target?: string; max_points: number | null };

const MAX_POINTS = 100_000_000;
// The tables share one width, which the page has at 1200 and 1440 (about 860 and 920 beside Feishu Project's
// navigation); narrower pages scroll them sideways with the action column pinned in view.
const TABLE_WIDTH = 820;
// The two actions of a waiting submission side by side, with the cell's padding: a narrower column pushes them over
// the 文件 column.
const WAITING_ACTIONS = 280;
const number = (value: number) => value.toLocaleString('zh-CN');
const CAP_RULE = '上限请填 500 的整数倍，或清空表示不设上限。';
const APPROVAL_UNSURE = '不确定是否已批准，已重新读取，请核对。';
const exhausted = (approval: Approval) => approval.exhausted ?? (approval.max_points !== null && approval.used_points >= approval.max_points);
const usage = (approval: Approval) => approval.max_points === null
  ? `已用 ${number(approval.used_points)} 点 · 不设上限` : `已用 ${number(approval.used_points)} / ${number(approval.max_points)} 点`;
const approvedBy = (approval: Approval) => `${approval.approved_by || '空间管理员'} ${beijingDay(approval.approved_at)}`;
const nameOf = (item: WorkItemLink | null | undefined) => item?.name || '工作项';

/** What a decision did to the submissions that waited and that it covers, as PPAP answered it. */
function report(done: string, settled: Settled | undefined) {
  const parts = [
    settled?.accepted && `${settled.accepted} 条提交开始审核`,
    settled?.waiting && `${settled.waiting} 条仍在等待`,
    settled?.not_accepted && `${settled.not_accepted} 条没有开始，原因见工作项`,
  ].filter(Boolean);
  toast(settled?.waiting || settled?.not_accepted ? 'warning' : 'success', parts.length ? `${done}，${parts.join('，')}` : done);
}

function openItem(item: WorkItemLink) {
  const id = Number(item.work_item_id);
  const byUrl = () => {
    if (!item.url) return;
    void Promise.resolve().then(() => window.JSSDK.navigation.open(item.url, '_blank')).catch(() => window.open(item.url, '_blank', 'noopener'));
  };
  if (item.project_key && item.work_item_type_key && Number.isSafeInteger(id) && id > 0) {
    void Promise.resolve()
      .then(() => window.JSSDK.navigation.openWorkItemDetailPage({ spaceId: item.project_key!, workObjectId: item.work_item_type_key!, workItemId: id }))
      .catch(byUrl);
  } else byUrl();
}

function WorkItemName({ item }: { item: WorkItemLink }) {
  if (!item.url && !item.work_item_id) return <Text>{nameOf(item)}</Text>;
  return <Text link={{ href: item.url || undefined, onClick: event => {
    if (item.url && (event.metaKey || event.ctrlKey)) return;
    event.preventDefault();
    openItem(item);
  } }}>{nameOf(item)}</Text>;
}

function Cap({ value, step, onChange }: { value: number | null; step: number; onChange: (cap: number | null) => void }) {
  return <InputNumber aria-label="上限（点）" value={value ?? ''} placeholder="不设上限" min={step} max={MAX_POINTS} step={step} precision={0}
    showClear hideButtons suffix="点" style={{ width: 180 }}
    formatter={value => String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ',')} parser={value => value.replace(/,/g, '')}
    onChange={next => onChange(next === '' || next === null || next === undefined ? null : Number(next))} />;
}

function ApprovalPlan() {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [space, setSpace] = useState('');
  const [spaceCap, setSpaceCap] = useState<number | null>(null);
  // An approval whose limit is being changed in place, and the new limit.
  const [editing, setEditing] = useState<{ id: string; cap: number | null } | null>(null);
  const [capError, setCapError] = useState('');
  const [busy, setBusy] = useState(false);
  const [lost, setLost] = useState('');
  const latest = useRef(0);
  const prefilled = useRef(false);
  const path = (spaceId: string, id = '') => `/integrations/meego/spaces/${encodeURIComponent(spaceId)}/approvals${id && '/' + encodeURIComponent(id)}`;

  async function read(spaceId: string) {
    const turn = ++latest.current;
    try {
      const plan = await call<Plan>(path(spaceId));
      if (turn !== latest.current) return;
      setScreen({ kind: 'plan', plan });
      // The suggested limit fills the field once; what the admin typed stays across reads.
      if (!prefilled.current) {
        prefilled.current = true;
        setSpaceCap(plan.suggested_max_points ?? null);
      }
    } catch (error) {
      if (turn !== latest.current) return;
      if (error instanceof PpapError && error.code === 'meego_space_admin_required') setScreen({ kind: 'admins_only' });
      else setScreen(previous => (previous.kind === 'plan' ? previous : { kind: 'error', text: say(error) }));
    }
  }

  async function load() {
    const turn = ++latest.current;
    setScreen({ kind: 'loading' });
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
      else setScreen({ kind: 'error', text: error instanceof PpapError && error.code === 'space_unknown' ? '没有取得当前空间，请从空间左侧导航重新打开。' : say(error) });
    }
  }
  useEffect(() => { void load(); return () => { ++latest.current; }; }, []);
  useReturn(() => { if (space && !busy) void read(space); });

  const step = screen.kind === 'plan' ? screen.plan.points_per_file || 500 : 500;
  const validCap = (cap: number | null) => cap === null || (Number.isInteger(cap) && cap >= step && cap <= MAX_POINTS && cap % step === 0);

  /** Send one decision. An unknown outcome is settled by reading the plan again, never by sending it twice. */
  async function send(body: Body, done: string, unsure: string): Promise<boolean> {
    setBusy(true); setLost('');
    try {
      report(done, (await call<{ settled?: Settled }>(path(space), { method: 'POST', body })).settled);
      return true;
    } catch (error) {
      if (refused(error)) toast('error', say(error));
      else setLost(unsure);
      return !refused(error);
    } finally {
      setBusy(false);
      await read(space);
    }
  }

  async function approveSpace() {
    if (!validCap(spaceCap)) return setCapError(CAP_RULE);
    setCapError('');
    const limit = spaceCap === null ? '不设上限。' : `上限 ${number(spaceCap)} 点（约 ${number(Math.floor(spaceCap / step))} 份文件）。`;
    if (!await confirm({ title: '批准本空间', content: `${limit}批准后供应商的提交直接开始审核，每份文件扣 ${number(step)} 点。`, confirmText: '批准' })) return;
    await send({ scope: 'space', max_points: spaceCap }, '已批准', APPROVAL_UNSURE);
  }

  async function approveOnce(row: Waiting) {
    const points = number(row.points);
    if (!await confirm({ title: '只批准这一次', content: `「${nameOf(row.work_item)}」这次提交 ${row.target_count} 份文件，扣 ${points} 点。`, confirmText: `批准并扣 ${points} 点` })) return;
    await send({ scope: 'submission', target: row.submission_id, max_points: null }, '已批准', APPROVAL_UNSURE);
  }

  async function approveItem(plan: Plan, row: Waiting) {
    const cap = plan.suggested_max_points ?? null;
    const limit = cap === null ? '不设上限' : `上限 ${number(cap)} 点`;
    const points = number(row.points);
    // The waiting submission starts now and is the first charge against the cap.
    if (!await confirm({ title: '批准这个工作项', content: `「${nameOf(row.work_item)}」这次提交 ${row.target_count} 份文件，现在扣 ${points} 点；之后的提交都直接审核，${limit}，可在下方修改。`, confirmText: `批准并扣 ${points} 点` })) return;
    await send({ scope: 'work_item', target: row.work_item.ref, max_points: cap }, '已批准', APPROVAL_UNSURE);
  }

  async function saveCap(approval: Approval, cap: number | null) {
    if (!validCap(cap)) return setCapError(CAP_RULE);
    setCapError('');
    const used = number(approval.used_points);
    const content = cap === null ? `改为不设上限？已用的 ${used} 点照算。` : `上限改为 ${number(cap)} 点？已用的 ${used} 点照算。`;
    if (!await confirm({ title: '修改上限', content, confirmText: '保存' })) return;
    if (await send({ scope: approval.scope, ...(approval.target ? { target: approval.target } : {}), max_points: cap }, '已修改上限', '不确定上限是否已改好，已重新读取，请核对。')) setEditing(null);
  }

  async function withdraw(approval: Approval) {
    const which = approval.scope === 'space' ? '本空间' : `「${nameOf(approval.work_item)}」`;
    if (!await confirm({ title: '撤回批准', content: `撤回${which}的批准？已开始的审核不受影响，之后的提交要重新批准。`, confirmText: '撤回', danger: true })) return;
    setBusy(true); setLost('');
    try {
      await call(path(space, approval.id), { method: 'DELETE' });
      toast('success', '已撤回');
      setEditing(null);
    } catch (error) {
      if (refused(error)) toast('error', say(error));
      else setLost('不确定是否已撤回，已重新读取，请核对。');
    } finally {
      setBusy(false);
      await read(space);
    }
  }

  const head = <Title heading={5}>PPAP 批准计划</Title>;
  const page = (body: ReactNode) => <main className="ppap-page ppap-plan">{head}{body}</main>;
  if (screen.kind === 'loading') return page(<div className="plan-status" role="status" aria-label="正在读取"><Spin /></div>);
  if (screen.kind === 'admins_only') return page(<Empty className="plan-empty" description="只有本空间管理员可以查看和批准。" />);
  if (screen.kind === 'error') return page(<Empty className="plan-empty" description={<span role="alert">{screen.text}</span>}>
    <Button onClick={() => void load()}>重试</Button>
  </Empty>);

  const { plan } = screen;
  const spaceApproval = plan.approvals.find(approval => approval.scope === 'space');
  const others = plan.approvals.filter(approval => approval.scope !== 'space');
  const writebacks = plan.writebacks ?? [];
  const itemApproved = (ref: string | undefined) => Boolean(ref) && others.some(approval => approval.scope === 'work_item' && approval.target === ref);

  // Changing a limit in place: the field, 保存 and 取消.
  const capEditor = (approval: Approval) => editing?.id === approval.id && <div className="ppap-row">
    <Cap value={editing.cap} step={step} onChange={cap => setEditing({ id: approval.id, cap })} />
    <Button theme="solid" type="primary" disabled={busy} onClick={() => void saveCap(approval, editing.cap)}>保存</Button>
    <Button disabled={busy} onClick={() => { setEditing(null); setCapError(''); }}>取消</Button>
  </div>;
  const startEditing = (approval: Approval) => { setCapError(''); setEditing({ id: approval.id, cap: approval.max_points }); };

  return page(<>
    {lost && <Banner type="warning" description={lost} onClose={() => setLost('')} />}

    {plan.waiting.length > 0 && <section aria-label="等待批准">
      <Text strong>等待批准 · {plan.waiting.length} 条提交，共 {number(plan.waiting_points)} 点</Text>
      <Table size="small" pagination={false} rowKey="submission_id" dataSource={plan.waiting} scroll={{ x: TABLE_WIDTH }} columns={[
        { title: '工作项', dataIndex: 'work_item', render: (_: unknown, row: Waiting) => <div className="plan-cell">
          <WorkItemName item={row.work_item} />
          {row.covered && <Text type="tertiary" size="small">即将开始审核</Text>}
          {row.covered === false && row.reason && <Text type="warning" size="small">{row.reason}</Text>}
        </div> },
        // Who and when in one cell, as in 其他批准: the work item keeps room for its name.
        { title: '提交人 / 时间', dataIndex: 'submitted_at', width: 150, render: (_: unknown, row: Waiting) => <div className="plan-cell">
          <Text>{row.submitted_by || '—'}</Text>
          <Text type="tertiary" size="small" className="plan-nowrap">{beijingMinute(row.submitted_at)}</Text>
        </div> },
        { title: '文件', dataIndex: 'points', width: 140, render: (_: unknown, row: Waiting) => <span className="plan-nowrap">{row.target_count} 份 · {number(row.points)} 点</span> },
        // One that an approval in force covers starts on its own: nothing to decide.
        { title: '', dataIndex: 'submission_id', width: WAITING_ACTIONS, align: 'right', fixed: 'right', render: (_: unknown, row: Waiting) => !row.covered && <div className="ppap-row plan-actions">
          <Button size="small" type="tertiary" disabled={busy} onClick={() => void approveOnce(row)}>只批准这一次</Button>
          {row.work_item.ref && !itemApproved(row.work_item.ref) && <Button size="small" type="tertiary" disabled={busy} onClick={() => void approveItem(plan, row)}>批准这个工作项</Button>}
        </div> },
      ]} />
    </section>}

    {writebacks.length > 0 && <section aria-label="没写进工作项的结果">
      <Text strong>没写进工作项的结果</Text>
      <Table size="small" pagination={false} rowKey={(row?: Writeback) => `${row?.work_item.ref ?? row?.work_item.name}:${row?.round_number}`} dataSource={writebacks} scroll={{ x: TABLE_WIDTH }} columns={[
        { title: '工作项', dataIndex: 'work_item', width: 240, render: (item: WorkItemLink) => <WorkItemName item={item} /> },
        { title: '轮次', dataIndex: 'round_number', width: 90, render: (value: number) => <span className="plan-nowrap">第 {value} 轮</span> },
        { title: '状态', dataIndex: 'state', width: 100, render: (value: Writeback['state']) => value === 'failed'
          ? <Tag color="red" type="light">没写进去</Tag> : <Tag color="orange" type="light">等待写入</Tag> },
        { title: '原因', dataIndex: 'reason', render: (value: string | null) => value ? <Text type="tertiary">{value}</Text> : '—' },
      ]} />
    </section>}

    <section aria-label="本空间批准">
      <Text strong>本空间批准</Text>
      {spaceApproval ? <>
        <Descriptions layout="horizontal" column={3} size="small" data={[
          { key: '剩余点数', value: number(plan.points.remaining) },
          { key: '本空间', value: usage(spaceApproval) },
          { key: '批准', value: approvedBy(spaceApproval) },
        ]} />
        {capEditor(spaceApproval) || <div className="ppap-row">
          {exhausted(spaceApproval)
            ? <Button theme="solid" type="primary" disabled={busy} onClick={() => startEditing(spaceApproval)}>提高上限</Button>
            : <Button disabled={busy} onClick={() => startEditing(spaceApproval)}>修改上限</Button>}
          <Button type="danger" disabled={busy} onClick={() => void withdraw(spaceApproval)}>撤回</Button>
        </div>}
      </> : <>
        <Text>批准后，本空间的提交直接开始审核，每份文件扣 {number(step)} 点。剩余 {number(plan.points.remaining)} 点。</Text>
        <div className="ppap-row">
          <Cap value={spaceCap} step={step} onChange={setSpaceCap} />
          <Button theme="solid" type="primary" loading={busy} disabled={busy} onClick={() => void approveSpace()}>批准本空间</Button>
        </div>
      </>}
      {capError && (!editing || editing.id === spaceApproval?.id) && <Text type="danger" size="small" role="alert">{capError}</Text>}
    </section>

    {others.length > 0 && <section aria-label="其他批准">
      <Text strong>其他批准</Text>
      <Table size="small" pagination={false} rowKey="id" dataSource={others} scroll={{ x: TABLE_WIDTH }} columns={[
        { title: '范围', dataIndex: 'work_item', render: (_: unknown, approval: Approval) => <div className="plan-cell">
          {approval.work_item ? <WorkItemName item={approval.work_item} /> : <Text>{nameOf(null)}</Text>}
          <Text type="tertiary" size="small">{approval.scope === 'submission' ? '只这一次' : '这个工作项'}</Text>
        </div> },
        { title: '已用 / 上限', dataIndex: 'used_points', width: 180, render: (_: unknown, approval: Approval) => approval.scope === 'submission' ? '—' : usage(approval).replace('已用 ', '') },
        { title: '批准', dataIndex: 'approved_at', width: 220, render: (_: unknown, approval: Approval) => <span className="plan-nowrap">{approvedBy(approval)}</span> },
        { title: '', dataIndex: 'id', width: 200, align: 'right', fixed: 'right', render: (_: unknown, approval: Approval) => <div className="plan-cell plan-actions">
          {capEditor(approval) || <div className="ppap-row">
            {approval.scope === 'work_item' && <Button size="small" type="tertiary" disabled={busy} onClick={() => startEditing(approval)}>修改上限</Button>}
            <Button size="small" type="danger" disabled={busy} onClick={() => void withdraw(approval)}>撤回</Button>
          </div>}
          {capError && editing?.id === approval.id && <Text type="danger" size="small" role="alert">{capError}</Text>}
        </div> },
      ]} />
    </section>}
  </>);
}

export default function main() {
  return mountEntry(<ApprovalPlan />);
}
