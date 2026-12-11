// 「PPAP 预审」 in a node form: one line like a field value — the value of 「PPAP 审核结论」, where things stand, and at
// most one action — and below it the round's items by file. Submitting only sends the command; PPAP reads the
// attachments, checks and starts the audit on its own, so the person may leave. An unknown receipt is read back by its
// request id, never sent again blindly.
import { Button, Spin, Tag, Typography } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useRef, useState, type ComponentProps, type ReactNode } from 'react';
import { toast, useReturn } from '../../shared/feedback';
import { itemPath, workItem, type Item } from '../../shared/host';
import { call, explain, newId, PpapError, refused, say, startSession } from '../../shared/ppap';
import { ItemList, ItemTable } from './Items';
import { moving, view, type RoundItems, type Submission, type Summary, type Tone } from './status';
import './style.css';

const { Text, Paragraph } = Typography;

// Checked by workItem(); a form of a work item not yet created has no workItemId. nodeId is there in a node form.
type Where = { spaceId?: unknown; workItemId?: unknown; nodeId?: unknown };
type WatchKey = { key: string; type: string };
type Off = () => void;
/** web: the node form on a computer. full: the whole page a phone opens from the host's 「查看详情」. */
export type Layout = 'web' | 'full';
export type Props = {
  context: () => Promise<Where>;
  /** The host's listener for work item field changes. */
  watch?: (options: { watchKeys: WatchKey[] }, callback: () => void) => Promise<Off>;
  layout?: Layout;
};
type Screen = { kind: 'loading' } | { kind: 'error'; text: string; retry: boolean } | { kind: 'new' } | { kind: 'ready'; item: Item; summary: Summary };

type TagColor = ComponentProps<typeof Tag>['color'];
/** The items of one round as read: being read, not readable now, or read (null when PPAP had none for that round). */
type Read = { round: string; state: 'reading' | 'failed' | 'read'; items: RoundItems | null };

const POLL_MS = 5000;
const toneType: Record<Tone, 'secondary' | 'warning' | 'danger' | 'tertiary' | undefined> = { normal: undefined, muted: 'secondary', warning: 'warning', danger: 'danger' };

async function readBack(path: string): Promise<Submission | null> {
  try {
    return (await call<{ submission: Submission }>(path)).submission;
  } catch (error) {
    if (error instanceof PpapError && error.status === 404) return null;
    throw error;
  }
}

export default function Submit({ context, watch, layout: at = 'web' }: Props) {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [busy, setBusy] = useState(false);
  const [doubt, setDoubt] = useState(false);
  const [stale, setStale] = useState(false);
  const item = useRef<Item | null>(null);
  const node = useRef('');
  const shown = useRef(false);
  // The round's items were refused to this person: the refusal stays until the control is opened again.
  const denied = useRef(false);
  const turn = useRef(0);
  // A submission whose receipt never arrived, and the latest submission shown when it was sent. While its fate is
  // unknown the next click reads it back under the same request id first; a summary showing it or a newer one settles it.
  const unconfirmed = useRef<{ id: string; before: string | null } | null>(null);

  const load = useCallback(async () => {
    const current = ++turn.current;
    try {
      if (!item.current) {
        await startSession();
        const where = await context();
        if (!where.workItemId) {
          if (current === turn.current) setScreen({ kind: 'new' });
          return;
        }
        item.current = workItem(where);
        node.current = typeof where.nodeId === 'string' ? where.nodeId : '';
      }
      const target = item.current;
      const query = node.current ? `?node_id=${encodeURIComponent(node.current)}` : '';
      const summary = await call<Summary>(`${itemPath(target)}/summary${query}`);
      if (current !== turn.current || denied.current) return;
      const pending = unconfirmed.current;
      const latest = summary.submission?.request_id ?? null;
      if (pending && latest && latest !== pending.before) {
        // PPAP has it, or a newer submission replaced it: the next click submits the files as they are then.
        unconfirmed.current = null;
        setDoubt(false);
      }
      shown.current = true;
      setStale(false);
      setScreen({ kind: 'ready', item: target, summary });
    } catch (error) {
      if (current !== turn.current) return;
      // A line already shown stays; only say that it may be out of date.
      if (shown.current) setStale(true);
      else setScreen({ kind: 'error', text: say(error), retry: !refused(error) });
    }
  }, [context]);

  const queued = useRef<ReturnType<typeof setTimeout>>();
  const soon = useCallback(() => {
    if (queued.current !== undefined) return;
    queued.current = setTimeout(() => {
      queued.current = undefined;
      void load();
    }, 150);
  }, [load]);

  useEffect(() => {
    void load();
    return () => {
      turn.current++;
      clearTimeout(queued.current);
    };
  }, [load]);
  // Clicking in the node form focuses this frame too: at most one read every five seconds.
  useReturn(() => void load());

  const ready = screen.kind === 'ready' ? screen : null;
  const active = ready ? moving(ready.summary) : false;
  useEffect(() => {
    if (!active) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    const tick = async () => {
      if (document.visibilityState === 'visible') await load();
      if (live) timer = setTimeout(() => void tick(), POLL_MS);
    };
    timer = setTimeout(() => void tick(), POLL_MS);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [active, load]);

  // New attachments or a person's change of the conclusion show without a reload.
  const where = ready ? itemPath(ready.item) : '';
  useEffect(() => {
    const target = item.current;
    if (!where || !target || !watch) return;
    let live = true;
    const stops: Off[] = [];
    void (async () => {
      const kind = await window.JSSDK.WorkObject.load({ spaceId: target.project_key, workObjectId: target.work_item_type_key });
      const keys = kind.fieldList
        .filter(field => field.type === 'multi_file' || (field.type === 'select' && field.name === 'PPAP 审核结论'))
        .map(field => ({ key: field.id, type: field.type }));
      // The host accepts at most ten fields per listener.
      for (let i = 0; i < keys.length && live; i += 10) {
        const stop = await watch({ watchKeys: keys.slice(i, i + 10) }, soon);
        if (live) stops.push(stop);
        else stop();
      }
    })().catch(() => undefined);
    return () => {
      live = false;
      stops.forEach(stop => stop());
    };
  }, [where, watch, soon]);

  // The round's items are read once per round, again only when a read failed and the person asks.
  const shownLine = ready ? view(ready.summary, { unconfirmed: doubt, reason: explain }) : null;
  const drawn = shownLine?.items === 'collapsed' || shownLine?.items === 'expanded';
  const wanted = ready && drawn ? ready.summary.items_round ?? null : null;
  const [read, setRead] = useState<Read | null>(null);
  const [retries, setRetries] = useState(0);
  const kept = useRef(new Map<string, RoundItems>());
  useEffect(() => {
    const target = item.current;
    if (!wanted || !target) return;
    const known = kept.current.get(wanted);
    if (known) {
      setRead({ round: wanted, state: 'read', items: known });
      return;
    }
    let live = true;
    setRead({ round: wanted, state: 'reading', items: null });
    call<RoundItems>(`${itemPath(target)}/items`).then(items => {
      if (!live) return;
      // Another round was written in between: nothing is drawn until the summary names it.
      const same = items.state === 'shown' && items.round?.id === wanted;
      if (same) kept.current.set(wanted, items);
      setRead({ round: wanted, state: 'read', items: same ? items : null });
    }).catch(error => {
      if (!live) return;
      if (error instanceof PpapError && (error.status === 401 || error.status === 403)) {
        denied.current = true;
        setScreen({ kind: 'error', text: say(error), retry: false });
      } else setRead({ round: wanted, state: 'failed', items: null });
    });
    return () => {
      live = false;
    };
  }, [wanted, retries]);

  async function submit() {
    if (!ready || busy) return;
    const path = `${itemPath(ready.item)}/submissions`;
    const again = unconfirmed.current;
    const pending = again ?? { id: newId(), before: ready.summary.submission?.request_id ?? null };
    const { id } = pending;
    unconfirmed.current = pending;
    // Still this request's to settle: a summary read meanwhile did not already show what became of it.
    const open = () => unconfirmed.current?.id === id;
    setBusy(true);
    try {
      let submission = again ? await readBack(`${path}/${encodeURIComponent(id)}`) : null;
      if (!submission) {
        try {
          const body = { request_id: id, ...(node.current ? { node_id: node.current } : {}) };
          submission = (await call<{ submission: Submission }>(path, { method: 'POST', body })).submission;
        } catch (error) {
          if (refused(error)) {
            unconfirmed.current = null;
            throw error;
          }
          submission = await readBack(`${path}/${encodeURIComponent(id)}`);
          if (!submission) {
            if (open()) setDoubt(true);
            return;
          }
        }
      }
      unconfirmed.current = null;
      setDoubt(false);
      const known = submission;
      if (known.state === 'blocked') toast('error', explain(known.reason_code, known.reason) || '这次提交没有开始审核。');
      else toast('success', '已提交预审');
      setScreen(previous => (previous.kind === 'ready' ? { ...previous, summary: { ...previous.summary, submission: known } } : previous));
    } catch (error) {
      if (open()) setDoubt(true);
      else if (refused(error)) {
        setDoubt(false);
        toast('error', say(error));
      }
    } finally {
      setBusy(false);
      void load();
    }
  }

  // The phone's page keeps its margins, and its action in the bar at the bottom of the screen, in every state.
  const whole = (content: ReactNode, action: ReactNode = null) => <section className="ppap-node ppap-full" aria-label="PPAP 预审">
    {content}
    {action && <div className="ppap-full-action">{action}</div>}
  </section>;

  if (screen.kind === 'loading') {
    const spin = <div className="ppap-submit" role="status" aria-label="正在读取"><Spin size="small" /></div>;
    return at === 'full' ? whole(spin) : spin;
  }
  if (screen.kind === 'new') {
    const line = <Text type="tertiary">工作项创建后才能提交预审。</Text>;
    return at === 'full' ? whole(<div className="ppap-submit">{line}</div>) : <section className="ppap-submit" aria-label="PPAP 预审">{line}</section>;
  }
  if (screen.kind === 'error') {
    const line = <Text className="ppap-submit-text" role="alert">{screen.text}</Text>;
    const retry = screen.retry && <Button type="tertiary" block={at === 'full'} onClick={() => { setScreen({ kind: 'loading' }); void load(); }}>重试</Button>;
    return at === 'full' ? whole(<div className="ppap-submit">{line}</div>, retry) : <section className="ppap-submit" aria-label="PPAP 预审">{line}{retry}</section>;
  }

  const shownView = shownLine!;
  const { tag, action, items } = shownView;
  const summary = screen.summary;
  const button = action && <Button theme={action.primary ? 'solid' : 'light'} type={action.primary ? 'primary' : 'tertiary'}
    block={at === 'full'} disabled={action.disabled || busy} loading={busy} onClick={() => void submit()}>{action.label}</Button>;
  const head = (trailing: ReactNode) => <>
    {tag && <Tag color={tag.color as TagColor} type={tag.solid ? 'solid' : 'light'}>{tag.text}</Tag>}
    {shownView.spinning && <Spin size="small" />}
    <Text className="ppap-submit-text" type={toneType[shownView.tone]} role="status">
      {shownView.text}
      {stale && <Text type="quaternary"> · 暂未刷新</Text>}
    </Text>
    {trailing}
  </>;

  const current = read && read.round === wanted ? read : null;
  const record = items === 'record' && <Text type="tertiary">这一轮的条目见「PPAP 审核意见」。</Text>;
  let list: ReactNode = null;
  if (wanted && (!current || current.state === 'reading')) list = <Spin size="small" />;
  else if (current?.state === 'failed') {
    list = <div className="ppap-items-failed">
      <Text type="tertiary">条目暂时读不到，全文见详情页「PPAP 审核意见」。</Text>
      <Button type="tertiary" size="small" onClick={() => setRetries(value => value + 1)}>重试</Button>
    </div>;
  } else if (current?.items?.round && current.items.groups.length) {
    const { round, groups } = current.items;
    const open = items === 'expanded';
    list = <>
      {!open && <Text type="tertiary" size="small">以下是第 {round.number} 轮的意见</Text>}
      {at === 'full'
        ? <ItemList key={`${round.id}:${items}`} groups={groups} round={round.number} open={open} />
        : <ItemTable key={`${round.id}:${items}`} groups={groups} round={round.number} open={open} />}
    </>;
  }

  const required = summary.required_documents ?? [];
  // The space's list is not all a round may ask for: a clause can need another document, listed at the end of the items.
  // Said after the list, so a one-line ellipsis cuts the note and keeps the type names.
  const lacking = Boolean(current?.items?.groups.some(group => group.kind === 'missing' && group.count > 0));
  // One string child: an expandable Paragraph joins its children to measure them, so a false child would read "false".
  const requiredLine = action && required.length > 0 && <Paragraph size="small" type="tertiary" style={{ margin: 0 }}
    ellipsis={{ rows: 1, expandable: true, collapsible: true, expandText: '展开', collapseText: '收起' }}>
    {`应交 ${required.length} 类文件：${required.join('、')}${lacking ? `。审核发现还缺的文件列在${at === 'full' ? '最后' : '表末'}「缺少的文件」` : ''}`}
  </Paragraph>;

  if (at === 'full') {
    return whole(<>
      <div className="ppap-submit">{head(null)}</div>
      {requiredLine}
      {record}
      {list}
    </>, button);
  }
  return <section className="ppap-node ppap-web" aria-label="PPAP 预审">
    <div className="ppap-submit">{head(button)}</div>
    {requiredLine}
    {record}
    {/* One box for the round line, the reading and the table. */}
    {list && <div className="ppap-items-area">{list}</div>}
  </section>;
}
