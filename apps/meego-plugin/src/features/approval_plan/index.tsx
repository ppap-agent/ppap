// 「PPAP 用点授权」: the space's navigation page where a space admin decides which submissions are audited, up to how
// many PPAP points. What needs the admin comes first: submissions waiting for approval and results not written into
// their work items. The entry is visible to every member; PPAP shows the plan to space admins only.
import { Banner, Button, Empty, InputNumber, Progress, Spin, Tag, Typography } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useVisiblePanel } from '../../shared/visible-panel';
import { confirm, toast, useReturn } from '../../shared/feedback';
import { Help } from '../../shared/client-ui';
import { mountEntry } from '../../shared/mount-entry';
import { call, PpapError, refused, say, startSession } from '../../shared/ppap';
import { beijingDay, beijingMinute } from '../../shared/time';
import './style.css';

const { Text } = Typography;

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
  direct_points?: boolean;
  waiting: Waiting[]; approvals: Approval[];
  points: { remaining: number | null }; points_per_file?: number; suggested_max_points: number | null;
  writebacks?: Writeback[];
};
/** Where the submissions that waited and that this approval covers went in the approving request. */
type Settled = { accepted: number; waiting: number; not_accepted: number };
type Screen = { kind: 'loading' } | { kind: 'error'; text: string } | { kind: 'admins_only' } | { kind: 'plan'; plan: Plan };
type Body = { scope: Scope; target?: string; max_points: number | null };

const MAX_POINTS = 100_000_000;
const number = (value: number) => value.toLocaleString('zh-CN');
const APPROVAL_UNSURE = '未收到批准回执，请核对当前批准范围后再操作。';
const exhausted = (approval: Approval) => approval.exhausted ?? (approval.max_points !== null && approval.used_points >= approval.max_points);
const usage = (approval: Approval) => approval.max_points === null
  ? `已用 ${number(approval.used_points)} 点 · 不设上限` : `已用 ${number(approval.used_points)} / ${number(approval.max_points)} 点`;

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

function Attribution({ approval }: { approval: Approval }) {
  return <div className="plan-attribution">
    <span>批准人</span>
    <span>{approval.approved_by || '空间管理员'}{' '}<time dateTime={approval.approved_at}>{beijingDay(approval.approved_at)}</time></span>
  </div>;
}

const enterpriseBalance = (points: number | null) => points === null ? '企业余额待确认' : `企业余额 ${number(points)} 点`;

function SpaceBalance({ approval, balance, step }: { approval: Approval; balance: number | null; step: number }) {
  const cap = approval.max_points;
  const left = cap === null ? null : Math.max(0, cap - approval.used_points);
  const files = balance === null ? null : Math.floor(Math.max(0, Math.min(left ?? balance, balance)) / step);
  const used = cap ? approval.used_points / cap * 100 : 0;
  const summary = balance === null || files === null ? '暂时无法估算可审核份数' : files > 0 ? `约可审核 ${number(files)} 份文件`
    : balance < step ? '企业点数不足，暂时无法审核' : '剩余额度不足一份文件';
  return <>
    <div className="plan-balance">
      <strong>{left === null ? '不设上限' : <>{number(left)} <span>点</span></>}</strong>
      <Text type={files ? 'secondary' : 'warning'}>{summary}</Text>
      <Help label="计点规则" text="按企业与空间可用点数的较小值估算。同栏相同文件只计一次，比对资料免费。" />
    </div>
    <div className="plan-usage">
      {cap !== null && <Progress aria-label="空间额度使用比例" aria-valuetext={usage(approval)}
        percent={Math.min(100, used)} showInfo={false} stroke={exhausted(approval) ? 'var(--semi-color-warning)' : 'var(--semi-color-primary)'} />}
      <div className="plan-line">
        <span>{cap === null ? `已用 ${number(approval.used_points)} 点` : usage(approval)}</span>
        {cap !== null && <span>{Number(used.toFixed(1))}%</span>}
      </div>
    </div>
    <div className="plan-line plan-meta">
      <div className="plan-rate">
        <span>{enterpriseBalance(balance)}</span>
        <span>每份文件 {number(step)} 点</span>
      </div>
      <Attribution approval={approval} />
    </div>
  </>;
}

function Cap({ value, step, onChange }: { value: number | null; step: number; onChange: (cap: number | null) => void }) {
  return <InputNumber aria-label="上限（点）" value={value ?? ''} placeholder="不设上限" min={step} max={MAX_POINTS} step={step} precision={0}
    showClear hideButtons suffix="点" className="plan-input"
    formatter={value => String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ',')} parser={value => value.replace(/,/g, '')}
    onChange={next => onChange(next === '' || next === null || next === undefined ? null : Number(next))} />;
}

function ApprovalPlan() {
  const panel = useVisiblePanel<HTMLElement>();
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [space, setSpace] = useState('');
  const [spaceCap, setSpaceCap] = useState<number | null>(null);
  // An approval whose limit is being changed in place, and the new limit.
  const [editing, setEditing] = useState<{ id: string; cap: number | null } | null>(null);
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
      else setScreen({ kind: 'error', text: say(error) });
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
  const capRule = `上限请填 ${number(step)} 的整数倍，或清空表示不设上限。`;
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
      await read(space);
      setBusy(false);
    }
  }

  async function approveSpace() {
    if (!validCap(spaceCap)) return;
    const limit = spaceCap === null ? '不设上限。' : `上限 ${number(spaceCap)} 点（约 ${number(Math.floor(spaceCap / step))} 份文件）。`;
    if (!await confirm({ title: '批准本空间', content: `${limit}批准后，符合条件的审核申请可以直接开始。每份文件扣 ${number(step)} 点。`, confirmText: '批准' })) return;
    await send({ scope: 'space', max_points: spaceCap }, '已批准', APPROVAL_UNSURE);
  }

  async function approveOnce(row: Waiting) {
    const points = number(row.points);
    if (!await confirm({ title: '只批准这一次', content: `「${nameOf(row.work_item)}」这次提交 ${row.target_count} 份文件，受理时扣 ${points} 点。`, confirmText: `批准 ${points} 点` })) return;
    await send({ scope: 'submission', target: row.submission_id, max_points: null }, '已批准', APPROVAL_UNSURE);
  }

  async function approveItem(plan: Plan, row: Waiting) {
    const cap = plan.suggested_max_points ?? null;
    const limit = cap === null ? '不设上限' : `上限 ${number(cap)} 点`;
    const points = number(row.points);
    if (!await confirm({ title: '批准这个工作项', content: `「${nameOf(row.work_item)}」这次提交 ${row.target_count} 份文件，受理时扣 ${points} 点。工作项${limit}。额度充足时，后续提交自动审核。`, confirmText: `批准 ${points} 点` })) return;
    await send({ scope: 'work_item', target: row.work_item.ref, max_points: cap }, '已批准', APPROVAL_UNSURE);
  }

  async function saveCap(approval: Approval, cap: number | null) {
    if (!validCap(cap)) return;
    const used = number(approval.used_points);
    const scope = approval.scope === 'space' ? '本空间' : `工作项「${nameOf(approval.work_item)}」`;
    const limit = cap === null ? '不设上限' : `上限改为 ${number(cap)} 点`;
    const content = `${scope}${limit}，已用 ${used} 点。保存后，符合条件的等待申请将自动受理，每份文件扣 ${number(step)} 点。`;
    if (!await confirm({ title: '修改上限', content, confirmText: '保存' })) return;
    if (await send({ scope: approval.scope, ...(approval.target ? { target: approval.target } : {}), max_points: cap }, '已修改上限', '未收到修改回执，请核对当前上限后再操作。')) setEditing(null);
  }

  async function withdraw(approval: Approval) {
    const which = approval.scope === 'space' ? '本空间'
      : `「${nameOf(approval.work_item)}」${approval.scope === 'submission' ? '本次提交' : ''}`;
    if (!await confirm({ title: '撤回批准', content: `撤回${which}的批准？已开始的审核不受影响。其他有效批准仍可用于后续提交。`, confirmText: '撤回', danger: true })) return;
    setBusy(true); setLost('');
    try {
      await call(path(space, approval.id), { method: 'DELETE' });
      toast('success', '已撤回');
      setEditing(null);
    } catch (error) {
      if (refused(error)) toast('error', say(error));
      else setLost('未收到撤回回执，请核对当前批准范围后再操作。');
    } finally {
      await read(space);
      setBusy(false);
    }
  }

  const page = (body: ReactNode) => <main ref={panel} className="ppap-page ppap-plan">
    <h1 className="ppap-hidden">PPAP 用点授权</h1>
    {body}
  </main>;
  if (screen.kind === 'loading') return page(<div className="plan-status" role="status" aria-label="正在读取"><Spin /></div>);
  if (screen.kind === 'admins_only') return page(<Empty className="plan-empty" description="只有本空间管理员可以查看和批准。" />);
  if (screen.kind === 'error') return page(<Empty className="plan-empty" description={<span role="alert">{screen.text}</span>}>
    {lost && <Text type="warning">{lost}</Text>}
    <Button onClick={() => void load()}>重新读取</Button>
  </Empty>);

  const { plan } = screen;
  const spaceApproval = plan.approvals.find(approval => approval.scope === 'space');
  const others = plan.approvals.filter(approval => approval.scope !== 'space');
  const writebacks = plan.writebacks ?? [];
  const itemApproved = (ref: string | undefined) => Boolean(ref) && others.some(approval => approval.scope === 'work_item' && approval.target === ref);

  const pending = plan.waiting.filter(row => !row.covered);
  const automatic = plan.waiting.length - pending.length;
  const perItem = others.some(approval => approval.scope === 'work_item');
  const single = others.some(approval => approval.scope === 'submission');
  const scopeNote = [
    ...(single ? ['单次'] : []),
    ...(perItem ? ['工作项'] : []),
    ...(spaceApproval ? ['空间'] : []),
  ];
  const capEditor = (approval: Approval) => editing?.id === approval.id && <div className="plan-edit">
    <div className="ppap-row">
      <Text>上限</Text>
      <Cap value={editing.cap} step={step} onChange={cap => setEditing({ id: approval.id, cap })} />
      <Button theme="solid" type="primary" disabled={busy || !validCap(editing.cap)} onClick={() => void saveCap(approval, editing.cap)}>保存</Button>
      <Button disabled={busy} onClick={() => setEditing(null)}>取消</Button>
    </div>
    {!validCap(editing.cap) ? <Text type="danger" size="small" role="alert">{capRule}</Text> : <Text type="secondary" size="small">{capRule}</Text>}
  </div>;
  const startEditing = (approval: Approval) => { setEditing({ id: approval.id, cap: approval.max_points }); };

  const actions = (approval: Approval) => editing?.id !== approval.id && <div className="plan-controls">
    {!plan.direct_points && approval.scope !== 'submission' &&
      <Button size="small" theme={exhausted(approval) ? 'solid' : 'light'} disabled={busy} onClick={() => startEditing(approval)}>
        {exhausted(approval) ? '提高上限' : '修改上限'}
      </Button>}
    <Button size="small" theme="borderless" type="tertiary" disabled={busy} onClick={() => void withdraw(approval)}>撤回</Button>
  </div>;

  return page(<>
    <Text type="secondary">{plan.direct_points
      ? `${enterpriseBalance(plan.points.remaining)}，每份送审文件 ${number(step)} 点。本空间无需用点审批。`
      : '本页仅管理按次用点。年度总包覆盖的审核不扣点，无需在此批准。'}</Text>
    {lost && <Banner type="warning" description={lost} onClose={() => setLost('')} />}

    {!plan.direct_points && plan.waiting.length > 0 && <section className="plan-section" aria-label="等待批准">
      <div className="plan-line">
        {pending.length > 0 && <h2>等待批准 · {pending.length} 条提交，共 {number(pending.reduce((sum, row) => sum + row.points, 0))} 点</h2>}
        {automatic > 0 && <Text type="secondary">{automatic} 条提交即将自动开始审核</Text>}
      </div>
      <ul className="plan-records">
        {plan.waiting.map(row => <li key={row.submission_id} className="plan-line">
          <div className="plan-cell">
            <div className="ppap-row">
              <WorkItemName item={row.work_item} />
              <Text>{row.target_count} 份文件 · {number(row.points)} 点</Text>
            </div>
            <div className="plan-attribution">
              <span>{row.submitted_by || '—'} 提交</span>
              <time dateTime={row.submitted_at}>{beijingMinute(row.submitted_at)}</time>
            </div>
            {row.covered && <Text type="secondary">即将开始审核</Text>}
            {row.covered === false && row.reason && <Text type="warning">{row.reason}</Text>}
          </div>
          {!row.covered && <div className="ppap-row">
            <Button size="small" disabled={busy} onClick={() => void approveOnce(row)}>只批准这一次</Button>
            {row.work_item.ref && !itemApproved(row.work_item.ref) &&
              <Button size="small" type="tertiary" disabled={busy} onClick={() => void approveItem(plan, row)}>批准这个工作项</Button>}
          </div>}
        </li>)}
      </ul>
    </section>}

    {writebacks.length > 0 && <section className="plan-section" aria-label="没写进工作项的结果">
      <h2>尚未写入工作项的结果 · {writebacks.length} 条</h2>
      <ul className="plan-records">
        {writebacks.map(row => <li key={`${row.work_item.ref ?? row.work_item.name}:${row.round_number}`} className="plan-cell">
          <div className="ppap-row">
            <WorkItemName item={row.work_item} />
            <Text type="secondary">第 {row.round_number} 轮</Text>
            {row.state === 'failed' ? <Tag color="red" type="light">写入失败</Tag> : <Tag color="orange" type="light">等待写入</Tag>}
          </div>
          {row.reason && <Text type="secondary">{row.reason}</Text>}
        </li>)}
      </ul>
    </section>}

    {!plan.direct_points && <section className="plan-section plan-space" aria-label="本空间批准">
      <div className="plan-line">
        <h2>{spaceApproval ? '本空间剩余额度' : '本空间审核额度'}</h2>
        {spaceApproval && actions(spaceApproval)}
      </div>
      {spaceApproval ? <>
        <SpaceBalance approval={spaceApproval} balance={plan.points.remaining} step={step} />
        {capEditor(spaceApproval)}
      </> : <>
        <Text type="secondary">{enterpriseBalance(plan.points.remaining)}，每份文件 {number(step)} 点。批准后，企业余额和空间额度都足够时，提交自动开始审核。</Text>
        <div className="ppap-row">
          <Text>上限</Text>
          <Cap value={spaceCap} step={step} onChange={setSpaceCap} />
          <Button theme="solid" type="primary" loading={busy} disabled={busy || !validCap(spaceCap)} onClick={() => void approveSpace()}>批准本空间</Button>
        </div>
        {!validCap(spaceCap) ? <Text type="danger" size="small" role="alert">{capRule}</Text> : <Text type="secondary" size="small">{capRule}</Text>}
      </>}
    </section>}

    {plan.direct_points && spaceApproval && <section className="plan-section">
      <h2>原空间批准</h2>
      <Text>直接扣点期间不使用原批准额度。</Text>
      {actions(spaceApproval)}
    </section>}

    {others.length > 0 && <section className="plan-section plan-grants" aria-label="其他批准">
      <h2>{single && perItem ? '单次与工作项批准' : single ? '单次批准' : '工作项批准'}</h2>
      {!plan.direct_points && scopeNote.length > 1 && <Text type="secondary" size="small">
        {scopeNote.length === 2 && !single ? '优先使用工作项额度。额度不足时，改用空间额度支付整次审核。'
          : `按${scopeNote.join('、')}的顺序，使用能覆盖本次全部点数的第一项批准。`}
      </Text>}
      <ul className="plan-records">
        {others.map(approval => <li key={approval.id}>
          <div className="plan-grant">
            <div className="plan-cell">
              {approval.work_item ? <WorkItemName item={approval.work_item} /> : <Text>{nameOf(null)}</Text>}
              <Attribution approval={approval} />
            </div>
            <div className="plan-grant-usage">
              {approval.scope === 'submission' ? <Tag>仅本次提交</Tag> : usage(approval)}
            </div>
            {actions(approval)}
          </div>
          {capEditor(approval)}
        </li>)}
      </ul>
    </section>}
  </>);
}

export default function main() {
  return mountEntry(<ApprovalPlan />, true);
}
