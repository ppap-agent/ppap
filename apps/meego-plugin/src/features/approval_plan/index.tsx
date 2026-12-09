// 「PPAP 批准计划」: the space's navigation page where the enterprise that pays decides which submissions are audited.
// The entry is visible to every member of the space; what it shows is PPAP's answer for the person who opened it.
import { useEffect, useRef, useState } from 'react';
import { Button } from '@douyinfe/semi-ui';
import { conclusionLabel, noConclusionLabel } from '../../shared/audit-display';
import { HostLink } from '../ppap_tab/HostLink';
import { mountEntry } from '../ppap_tab/mount-entry';
import { call, connectLink, PpapError, say, startSession } from '../ppap_tab/ppap';
import './style.css';

type Scope = 'submission' | 'work_item' | 'space';
type Waiting = {
  id: string; work_item: string; work_item_name: string; work_item_url: string; submitted_by: string | null;
  target_count: number; points: number; ordinal: number; previous_conclusion: keyof typeof conclusionLabel | null;
};
type Approval = {
  id: string; scope: Scope; work_item: string | null; work_item_name: string; work_item_url: string | null;
  max_audits: number | null; used_audits: number; approved_by: string | null; approved_at: string;
};
type Plan = { approvals: Approval[]; waiting: Waiting[]; waiting_points: number };
type Screen =
  | { kind: 'loading' } | { kind: 'error'; text: string } | { kind: 'connect'; url: string }
  // Without a PPAP account of the space's enterprise nothing of the plan is shown.
  | { kind: 'outside'; member: boolean } | { kind: 'plan'; plan: Plan };

// The suggested approval: this work item, up to a few audits, so a revision does not wait again.
const SUGGESTED_AUDITS = 3;

const itemName = (row: { work_item_name: string; work_item: string | null }) => row.work_item_name || `工作项 ${(row.work_item || '').split('/').pop()}`;
const day = (iso: string) => iso.slice(0, 10);

function ApprovalPlan() {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [space, setSpace] = useState('');
  const [accountLink, setAccountLink] = useState('');
  const [open, setOpen] = useState('');
  const [scope, setScope] = useState<Scope>('work_item');
  const [limit, setLimit] = useState(String(SUGGESTED_AUDITS));
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [failure, setFailure] = useState('');
  const latest = useRef(0);
  const path = (id = '') => `/integrations/meego/spaces/${encodeURIComponent(space)}/approvals${id && '/' + id}`;

  async function load() {
    const turn = ++latest.current;
    setScreen({ kind: 'loading' }); setFailure(''); setNotice(''); setOpen('');
    try {
      const { spaceId } = await window.JSSDK.page.getContext();
      if (!spaceId) throw new PpapError('space_unknown', 0);
      const reply = await startSession();
      if (turn !== latest.current) return;
      setSpace(spaceId);
      if (reply.state === 'connect_required') return setScreen({ kind: 'connect', url: reply.connect_url });
      if (reply.identity === 'meego') return setScreen({ kind: 'outside', member: true });
      const plan = await call<Plan>(`/integrations/meego/spaces/${encodeURIComponent(spaceId)}/approvals`);
      if (turn === latest.current) setScreen({ kind: 'plan', plan });
    } catch (error) {
      if (turn !== latest.current) return;
      if (error instanceof PpapError && error.status === 403) setScreen({ kind: 'outside', member: false });
      else setScreen({ kind: 'error', text: error instanceof PpapError && error.code === 'space_unknown' ? '未取得当前空间，请从空间左侧导航重新打开。' : say(error) });
    }
  }
  useEffect(() => { void load(); return () => { ++latest.current; }; }, []);

  function choose(row: Waiting) {
    setOpen(row.id); setScope('work_item'); setLimit(String(SUGGESTED_AUDITS)); setFailure(''); setNotice('');
  }

  async function approve(row: Waiting) {
    const count = limit.trim() === '' ? null : Number(limit);
    if (scope !== 'submission' && count !== null && !(Number.isInteger(count) && count >= 1 && count <= 10000)) return setFailure('次数上限请填 1 到 10000 的整数，或留空表示不设上限。');
    setBusy(true); setFailure('');
    try {
      const before = screen.kind === 'plan' ? screen.plan.waiting.length : 0;
      const plan = await call<Plan & { approval: Approval }>(path(), { method: 'POST', body: {
        scope, ...(scope === 'submission' ? { target: row.id } : scope === 'work_item' ? { target: row.work_item } : {}),
        ...(scope !== 'submission' && count !== null ? { max_audits: count } : {}),
      } });
      // What waited either started under the new approval or was closed because its files changed after it was submitted.
      const started = plan.approval.used_audits;
      const closed = before - plan.waiting.length - started;
      setScreen({ kind: 'plan', plan }); setOpen('');
      setNotice(`已批准${started > 0 ? `，${started} 条提交开始审核` : ''}。${closed > 0 ? `${closed} 条提交的资料在提交后有变化，没有开始审核，需要提交人重新提交。` : ''}`);
    } catch (error) {
      setFailure(error instanceof PpapError && error.code === 'usage_ai_disabled' ? '你的企业当前不能发起 PPAP 审核，请联系企业管理员。' : say(error));
    } finally { setBusy(false); }
  }

  async function withdraw(approval: Approval) {
    setBusy(true); setFailure(''); setNotice('');
    try {
      setScreen({ kind: 'plan', plan: await call<Plan>(path(approval.id), { method: 'DELETE' }) });
      setNotice('已撤回。已经开始的审核不受影响，之后的提交需要重新批准。');
    } catch (error) { setFailure(say(error)); } finally { setBusy(false); }
  }

  const head = <header><h1>PPAP 批准计划</h1><p>供应商在工作项里提交的 PPAP 审核，在这里由本企业批准。批准后才开始审核并计用量；不批准不计用量。</p></header>;
  if (screen.kind === 'loading') return <main className="ppap-plan">{head}<p role="status">正在读取批准计划…</p></main>;
  if (screen.kind === 'error') return <main className="ppap-plan">{head}<p role="alert">{screen.text}</p><div className="plan-actions"><Button onClick={() => void load()}>重试</Button></div></main>;
  if (screen.kind === 'connect') return <main className="ppap-plan">{head}
    <p>查看和批准需要先连接你的 PPAP 账号。</p>
    <div className="plan-actions"><HostLink href={screen.url}>连接 PPAP</HostLink><Button onClick={() => void load()}>我已完成连接</Button></div>
  </main>;
  if (screen.kind === 'outside') return <main className="ppap-plan">{head}
    <p role="status">这里没有需要你批准的提交。批准由空间所属企业中已连接 PPAP 账号的成员处理。</p>
    {screen.member && <div className="plan-actions">
      {accountLink ? <><HostLink href={accountLink}>连接 PPAP</HostLink><Button onClick={() => void load()}>我已完成连接</Button></>
        : <Button theme="borderless" onClick={() => void connectLink().then(reply => setAccountLink(reply.connect_url), error => setFailure(say(error)))}>我是该企业成员，连接 PPAP 账号</Button>}
    </div>}
    {failure && <p role="alert">{failure}</p>}
  </main>;

  const { plan } = screen;
  return <main className="ppap-plan">
    {head}
    {notice && <p role="status">{notice}</p>}
    {failure && !open && <p role="alert">{failure}</p>}
    <section aria-label="等待批准">
      <h2>等待批准{plan.waiting.length > 0 && `（${plan.waiting.length} 条，全部批准共 ${plan.waiting_points} 点）`}</h2>
      {plan.waiting.length === 0 ? <p>没有等待批准的提交。</p> : <ul>{plan.waiting.map(row => <li key={row.id}>
        <div className="plan-row">
          <strong><HostLink href={row.work_item_url}>{itemName(row)}</HostLink></strong>
          <span>{row.target_count} 份资料 · {row.points} 点</span>
          <span>第 {row.ordinal} 次提交</span>
          <span>{row.ordinal > 1 || row.previous_conclusion ? `上一轮${row.previous_conclusion ? conclusionLabel[row.previous_conclusion] : noConclusionLabel}` : '此前未审核'}</span>
          {row.submitted_by && <span>{row.submitted_by} 提交</span>}
          {open !== row.id && <Button theme="solid" disabled={busy} onClick={() => choose(row)}>批准…</Button>}
        </div>
        {open === row.id && <fieldset className="plan-choice" disabled={busy}>
          <legend>批准范围</legend>
          <label><input type="radio" name="scope" checked={scope === 'work_item'} onChange={() => { setScope('work_item'); setLimit(String(SUGGESTED_AUDITS)); }} /> 这个工作项：本次和之后的提交都自动开始审核</label>
          <label><input type="radio" name="scope" checked={scope === 'submission'} onChange={() => setScope('submission')} /> 仅本次提交（{row.points} 点）</label>
          <label><input type="radio" name="scope" checked={scope === 'space'} onChange={() => { setScope('space'); setLimit(''); }} /> 整个空间：所有工作项的提交都自动开始审核</label>
          {scope !== 'submission' && <label className="plan-limit">最多审核次数
            <input type="number" min={1} max={10000} inputMode="numeric" placeholder="不设上限" value={limit} onChange={event => setLimit(event.target.value)} />
            <span>用完后新的提交回到这里等待批准。留空表示不设上限。</span></label>}
          {failure && <p role="alert">{failure}</p>}
          <div className="plan-actions">
            <Button theme="solid" loading={busy} onClick={() => void approve(row)}>确认批准</Button>
            <Button disabled={busy} onClick={() => { setOpen(''); setFailure(''); }}>取消</Button>
          </div>
        </fieldset>}
      </li>)}</ul>}
    </section>
    <section aria-label="生效中的批准">
      <h2>生效中的批准</h2>
      {plan.approvals.length === 0 ? <p>还没有批准。供应商提交后会出现在上面等待批准。</p> : <ul>{plan.approvals.map(approval => <li key={approval.id}>
        <div className="plan-row">
          <strong>{approval.scope === 'space' ? '整个空间' : approval.work_item_url
            ? <HostLink href={approval.work_item_url}>{itemName(approval)}</HostLink> : itemName(approval)}{approval.scope === 'submission' && '（单次提交）'}</strong>
          <span>{approval.scope === 'submission' ? '尚未开始审核' : approval.max_audits === null ? `已审核 ${approval.used_audits} 次，不设上限` : `已审核 ${approval.used_audits} / ${approval.max_audits} 次`}</span>
          <span>{approval.approved_by || '企业成员'} 于 {day(approval.approved_at)} 批准</span>
          <Button disabled={busy} onClick={() => void withdraw(approval)}>撤回</Button>
        </div>
      </li>)}</ul>}
    </section>
    <div className="plan-actions"><Button disabled={busy} onClick={() => void load()}>刷新</Button></div>
  </main>;
}

export default function main() {
  return mountEntry(<ApprovalPlan />);
}
