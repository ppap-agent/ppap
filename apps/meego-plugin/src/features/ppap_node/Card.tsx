// Host cards cannot select a particular plugin tab. Open the authorized task
// directly when one exists; before that, keep preparation on this work item.
import { Button, Space, Spin, Typography } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import '../ppap_tab/index.css';
import { loadSummary, outsideText } from '../ppap_tab/data';
import type { Item } from '../ppap_tab/data';
import { summaryLines, type ItemSummary } from '../ppap_tab/summary';
import { HostLink } from '../ppap_tab/HostLink';
import { workItem } from '../ppap_tab/host';
import { say, startSession, taskLink } from '../ppap_tab/ppap';

const { Text } = Typography;
type Where = { spaceId: string; workObjectId: string; workItemId: number | string };
type Props = { context?: () => Promise<Where>; lead?: ReactNode };
type State = { kind: 'loading' } | { kind: 'connect'; url: string } | { kind: 'error'; text: string }
  | { kind: 'ready'; item: Item; summary: ItemSummary };

export default function Card({ context: where, lead }: Props = {}) {
  const [state, setState] = useState<State>({ kind: 'loading' });
  const seq = useRef(0);
  const load = useCallback(async () => {
    const request = ++seq.current;
    const publish = (next: State) => { if (seq.current === request) setState(next); };
    try {
      const reply = await startSession();
      if (reply.state === 'connect_required') return publish({ kind: 'connect', url: reply.connect_url });
      const ctx = await (where ?? (() => window.JSSDK.control.getContext()))();
      if (!ctx.workItemId) return publish({ kind: 'error', text: '工作项创建后才能查看 PPAP 审核。' });
      const item = workItem(ctx);
      publish({ kind: 'ready', item, summary: await loadSummary(item) });
    } catch (failure) { publish({ kind: 'error', text: say(failure) }); }
  }, [where]);
  useEffect(() => {
    void load();
    const back = () => { if (document.visibilityState === 'visible') void load(); };
    document.addEventListener('visibilitychange', back);
    return () => { seq.current++; document.removeEventListener('visibilitychange', back); };
  }, [load]);

  if (state.kind === 'loading') return <Text type="tertiary" className="node-card"><Spin size="small" /> 正在读取 PPAP 审核…</Text>;
  if (state.kind === 'error') return <Space className="node-card"><Text type="tertiary">{state.text}</Text><Button size="small" onClick={() => void load()}>重试</Button></Space>;
  if (state.kind === 'connect') return <Space className="node-card" wrap>
    <Text type="tertiary">首次使用需连接 PPAP，返回后会重新读取工作项。</Text>
    <HostLink href={state.url}>连接 PPAP</HostLink>
    <Button size="small" onClick={() => void load()}>已连接，重新读取</Button>
  </Space>;

  const { item, summary } = state;
  const lines = summaryLines(summary);
  const task = summary.active ?? summary.last;
  const note = summary.ai_node?.outside ? outsideText : summary.last_release ? `最近一轮已由${summary.last_release.by || '发起人'}人工放行；不改变审核结论。` : null;
  const href = task ? taskLink(task.id, { roundId: task.round_id ?? undefined }) : summary.work_item_url;
  const openItem = !task && typeof window.JSSDK.navigation?.openWorkItemDetailPage === 'function' && Number.isSafeInteger(Number(item.work_item_id))
    ? () => window.JSSDK.navigation.openWorkItemDetailPage({ spaceId: item.project_key, workObjectId: item.work_item_type_key, workItemId: Number(item.work_item_id) }) : undefined;
  return <section className="node-card" aria-label="PPAP 审核摘要">
    {lead}
    <strong>{lines.current}</strong>
    {lines.previous && <div>{lines.previous}</div>}
    {lines.receipt && <Text type="tertiary" size="small">{lines.receipt}</Text>}
    {lines.stale && <Text type="warning" size="small">{lines.stale}</Text>}
    {note && <Text type="tertiary" size="small">{note}</Text>}
    {!task && <Text type="tertiary" size="small">请从本工作项的 PPAP 审核入口选择资料，核对后再开始。</Text>}
    <div><HostLink href={href} open={openItem}>{task ? '在 PPAP 网页打开本次审核' : '查看本工作项'}</HostLink></div>
  </section>;
}
