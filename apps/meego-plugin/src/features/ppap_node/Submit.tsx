// 「PPAP 预审」 in a node form: one line like a field value — the value of 「PPAP 审核结论」, where things stand, and at
// most one action. Submitting only sends the command; PPAP reads the attachments, checks and starts the audit on its
// own, so the person may leave. An unknown receipt is read back by its request id, never sent again blindly.
import { Button, Spin, Tag, Typography } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useRef, useState, type ComponentProps } from 'react';
import { confirm, toast, useReturn } from '../../shared/feedback';
import { itemPath, workItem, type Item } from '../../shared/host';
import { call, explain, newId, PpapError, refused, say, startSession } from '../../shared/ppap';
import { caution, moving, view, type Submission, type Summary, type Tone } from './status';
import './style.css';

const { Text } = Typography;

// Checked by workItem(); a form of a work item not yet created has no workItemId. nodeId is there in a node form.
type Where = { spaceId?: unknown; workItemId?: unknown; nodeId?: unknown };
type WatchKey = { key: string; type: string };
type Off = () => void;
export type Props = {
  context: () => Promise<Where>;
  /** The host's listener for work item field changes. */
  watch?: (options: { watchKeys: WatchKey[] }, callback: () => void) => Promise<Off>;
};
type Screen = { kind: 'loading' } | { kind: 'error'; text: string; retry: boolean } | { kind: 'new' } | { kind: 'ready'; item: Item; summary: Summary };

type TagColor = ComponentProps<typeof Tag>['color'];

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

export default function Submit({ context, watch }: Props) {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [busy, setBusy] = useState(false);
  const [doubt, setDoubt] = useState(false);
  const [stale, setStale] = useState(false);
  const item = useRef<Item | null>(null);
  const node = useRef('');
  const shown = useRef(false);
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
      if (current !== turn.current) return;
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

  async function submit() {
    if (!ready || busy) return;
    const path = `${itemPath(ready.item)}/submissions`;
    const again = unconfirmed.current;
    // A new submission audits and charges every file: ask first when what the last round raised is still as it was.
    // Reading back one already sent asks nothing.
    const ask = again ? null : caution(ready.summary);
    if (ask) {
      setBusy(true);
      const go = await confirm(ask).finally(() => setBusy(false));
      if (!go) return;
    }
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

  if (screen.kind === 'loading') {
    return <div className="ppap-submit" role="status" aria-label="正在读取"><Spin size="small" /></div>;
  }
  if (screen.kind === 'new') {
    return <section className="ppap-submit" aria-label="PPAP 预审"><Text type="tertiary">工作项创建后才能提交预审。</Text></section>;
  }
  if (screen.kind === 'error') {
    return <section className="ppap-submit" aria-label="PPAP 预审">
      <Text className="ppap-submit-text" role="alert">{screen.text}</Text>
      {screen.retry && <Button type="tertiary" onClick={() => { setScreen({ kind: 'loading' }); void load(); }}>重试</Button>}
    </section>;
  }

  const shownLine = view(screen.summary, { unconfirmed: doubt, reason: explain });
  const { tag, action } = shownLine;
  return <section className="ppap-submit" aria-label="PPAP 预审">
    {tag && <Tag color={tag.color as TagColor} type={tag.solid ? 'solid' : 'light'}>{tag.text}</Tag>}
    {shownLine.spinning && <Spin size="small" />}
    <Text className="ppap-submit-text" type={toneType[shownLine.tone]} role="status">
      {shownLine.text}
      {stale && <Text type="quaternary"> · 暂未刷新</Text>}
    </Text>
    {action && <Button theme={action.primary ? 'solid' : 'light'} type={action.primary ? 'primary' : 'tertiary'}
      disabled={action.disabled || busy} loading={busy} onClick={() => void submit()}>{action.label}</Button>}
  </section>;
}
