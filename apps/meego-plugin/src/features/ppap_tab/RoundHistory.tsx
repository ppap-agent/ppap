// History is paged by the work-item API. Never deduce it from the few tasks used in today's workspace.
import { Banner, Button, Spin, Typography } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { loadHistory, loadRound } from './data';
import type { HistoryPage, Item } from './data';
import type { AuditSummary, FactView, Task } from './model';
import { when } from './model';
import { call, say } from './ppap';
import { PageButtons, ReviewPane } from './ReviewPane';
import type { ReviewDraft } from './ReviewForm';
import type { WorkspaceTarget } from './Workspace';

type Expand = (target: WorkspaceTarget) => void;
type ReviewDrafts = Map<string, ReviewDraft>;
type FrozenTarget = { id: string; round_id: string };

/** A history row and a host modal both reopen their exact saved version under this viewer's own work-item authorization. */
export function FrozenReview({ item, target, initial, onExpand, reviewDrafts }: { item: Item; target: FrozenTarget; initial?: WorkspaceTarget; onExpand?: Expand; reviewDrafts: ReviewDrafts }) {
  const [task, setTask] = useState<Task | null>(null);
  const [error, setError] = useState('');
  const [facts, setFacts] = useState<FactView | null>(null);
  const [factsUnavailable, setFactsUnavailable] = useState(false);
  const [retry, setRetry] = useState(0);
  const { id, round_id } = target;
  useEffect(() => {
    let live = true;
    setError('');
    loadRound(item, id).then(async ({ task: found }) => {
      if (!live) return;
      if (found.id !== id || found.round_id !== round_id) {
        setTask(null); setError('无法核实所选冻结轮次，没有打开其他任务。');
      } else {
        setTask(found); setFacts(null); setFactsUnavailable(false);
        // Read this round's original facts only after work-item membership and identity match.
        try {
          const result = await call<FactView>(`/audit-rounds/${encodeURIComponent(round_id)}/fact-answers`);
          if (!live) return;
          if (result.round_id === round_id) setFacts(result);
          else setFactsUnavailable(true);
        } catch { if (live) setFactsUnavailable(true); }
      }
    }, failure => { if (live) { setTask(null); setError(say(failure)); } });
    return () => { live = false; };
  }, [item, id, round_id, retry]);
  const refresh = useCallback(async () => { setRetry(n => n + 1); }, []);
  if (error) return <Banner type="warning" closeIcon={null} description={<>{error} <Button size="small" onClick={() => setRetry(n => n + 1)}>重新读取轮次</Button></>} />;
  if (!task || task.id !== id || task.round_id !== round_id) return <Spin aria-label="正在读取冻结轮次" />;
  return <>
    {factsUnavailable && <p role="status">暂时无法读取这个轮次的原件事实；未显示事实确认操作。</p>}
    <ReviewPane key={round_id} task={task} reviewDrafts={reviewDrafts} stale={false} facts={facts} initial={initial} onExpand={onExpand} onChanged={refresh} />
  </>;
}

export function RoundHistory({ item, onExpand, reviewDrafts }: { item: Item; onExpand?: Expand; reviewDrafts: ReviewDrafts }) {
  const [offsets, setOffsets] = useState([0]);
  const offset = offsets[offsets.length - 1];
  const [page, setPage] = useState<HistoryPage | null>(null);
  const [wanted, select] = useState<(AuditSummary & FrozenTarget) | null>(null);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const selectedButton = useRef<HTMLButtonElement | null>(null);
  const detailHeading = useRef<HTMLHeadingElement>(null);
  const returnY = useRef(0);
  useEffect(() => {
    let live = true;
    setPage(null); setError('');
    loadHistory(item, offset).then(value => { if (live) setPage(value); }, failure => { if (live) setError(say(failure)); });
    return () => { live = false; };
  }, [item, offset, retry]);
  useLayoutEffect(() => {
    if (wanted) detailHeading.current?.focus();
    else if (selectedButton.current?.isConnected) {
      selectedButton.current.focus({ preventScroll: true });
      window.scrollTo(0, returnY.current);
    }
  }, [wanted]);
  return <section className="section" aria-label="历史轮次">
    <div hidden={Boolean(wanted)}><h3>审核轮次</h3>
      {error ? <Banner type="warning" closeIcon={null} description={<>{error} <Button size="small" onClick={() => setRetry(n => n+1)}>重试</Button></>} />
        : !page ? <Spin aria-label="正在读取历史轮次" /> : !page.audits.length && <Typography.Text type="tertiary">没有已受理的轮次。</Typography.Text>}
      <ul className="review-rows">{page?.audits.map(entry => <li key={entry.id}>
        <button type="button" className="review-select" disabled={!entry.round_id} onClick={e => {
          if (!entry.round_id) return;
          selectedButton.current = e.currentTarget; returnY.current = window.scrollY; select({ ...entry, round_id: entry.round_id });
        }}>
          <strong>{entry.number}</strong><span>{when(entry.created_at)}</span>
        </button>
      </li>)}</ul>
      {page && <PageButtons offset={offset} count={page.audits.length} more={page.next_offset !== null} previous={() => setOffsets(s => s.slice(0,-1))}
        next={() => { if (page.next_offset !== null) setOffsets(s => [...s,page.next_offset!]); }}>审核轮次分页</PageButtons>}
    </div>
    {wanted && <>
      <div><Button size="small" onClick={() => select(null)}>返回轮次列表</Button></div>
      <h3 ref={detailHeading} tabIndex={-1}>历史轮次：{wanted.number}</h3>
      <FrozenReview key={wanted.round_id} item={item} target={wanted} reviewDrafts={reviewDrafts} onExpand={onExpand} />
    </>}
  </section>;
}
