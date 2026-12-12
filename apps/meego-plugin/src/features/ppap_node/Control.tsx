// 「PPAP 预审」 in a node form. The same control sits in the node the files are handed in from and in the review node;
// PPAP says what it is here for this person (`summary.mode`): submitting, confirming once as the review node's owner,
// or only reading. This entry reads the summary and keeps it fresh; each face draws its own.
import { Button, Spin, Typography } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useReturn } from '../../shared/feedback';
import { itemPath, workItem, type Item } from '../../shared/host';
import { call, lostAccess, PpapError, refused, say, startSession } from '../../shared/ppap';
import Confirm from './Confirm';
import { Frame, type Layout } from './Frame';
import Readonly from './Readonly';
import Submit from './Submit';
import { moving, type Summary } from './status';
import './style.css';

const { Text } = Typography;

// Checked by workItem(); a form of a work item not yet created has no workItemId. nodeId is there in a node form.
type Where = { spaceId?: unknown; workObjectId?: unknown; workItemId?: unknown; nodeId?: unknown };
type WatchKey = { key: string; type: string };
type Off = () => void;
export type { Layout };
export type Props = {
  context: () => Promise<Where>;
  /** The host's listener for work item field changes. */
  watch?: (options: { watchKeys: WatchKey[] }, callback: () => void) => Promise<Off>;
  layout?: Layout;
};
type Screen = { kind: 'loading' } | { kind: 'error'; text: string; retry: boolean } | { kind: 'new' } | { kind: 'ready'; item: Item; summary: Summary };

const POLL_MS = 5000;

export default function Control(props: Props) {
  // A host may reuse the iframe. Mount a fresh form, including a new session and empty inputs.
  const [visit, setVisit] = useState(0);
  const reopen = useCallback(() => setVisit(previous => previous + 1), []);
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const element = panel.current;
    if (!element || window.top === window || typeof IntersectionObserver === 'undefined') return;
    // The desktop node can be wider than the pane showing it. Observe the unmodified frame, so resizing
    // the content cannot hide the fact that the host has given us more room again.
    const observer = new IntersectionObserver(entries => {
      const { intersectionRect: visible, boundingClientRect: frame } = entries[entries.length - 1];
      if (visible.width && visible.height) {
        const inset = Math.max(0, Math.ceil(visible.left - frame.left));
        element.style.marginLeft = inset ? `${inset}px` : '';
        element.style.maxWidth = visible.width < frame.width ? `${Math.floor(visible.right - frame.left) - inset}px` : '';
      }
    }, { threshold: Array.from({ length: 501 }, (_, i) => i / 500) });
    observer.observe(document.documentElement);
    return () => observer.disconnect();
  }, [props.layout]);
  const form = <NodeForm key={visit} {...props} reopen={reopen} />;
  return props.layout === 'full' ? form : <div ref={panel}>{form}</div>;
}

async function viewerKey() {
  if (!window.JSSDK.Context?.load) return '';
  const { loginUser } = await window.JSSDK.Context.load();
  return JSON.stringify([loginUser?.tenantId, loginUser?.id]);
}

function NodeForm({ context, watch, layout: at = 'web', reopen }: Props & { reopen: () => void }) {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [behind, setBehind] = useState(false);
  // PPAP answered that this round is not this person's to confirm after all (not the node's owner, or the round is no
  // longer open for it): they read, as everyone else does. Kept per round, so the next hand-in is asked about anew.
  const [reader, setReader] = useState<string | null>(null);
  const item = useRef<Item | null>(null);
  const node = useRef('');
  const shown = useRef(false);
  // Something of the work item was refused to this person: the refusal stays until the control is opened again.
  const denied = useRef(false);
  const turn = useRef(0);
  const viewer = useRef('');
  const closed = useRef(false);

  const checkContext = useCallback(async () => {
    if (closed.current) return false;
    const [where, person] = await Promise.all([context(), viewerKey()]);
    if (closed.current) return false;
    const target = item.current;
    if (target && person === viewer.current
      && where.spaceId === target.project_key && where.workObjectId === target.work_item_type_key
      && String(where.workItemId) === target.work_item_id && (where.nodeId ?? '') === node.current) return true;
    closed.current = true;
    turn.current++;
    reopen();
    return false;
  }, [context, reopen]);

  const beforeWrite = useCallback(async () => {
    try {
      if (await checkContext() && !denied.current) return;
    } catch {
      setBehind(true);
    }
    throw new PpapError('node_not_recognized', 409);
  }, [checkContext]);

  const refuse = useCallback((text: string, retry = false) => {
    denied.current = true;
    shown.current = false;
    setScreen({ kind: 'error', text, retry });
  }, []);

  const load = useCallback(async () => {
    if (closed.current) return;
    const current = ++turn.current;
    try {
      if (!item.current) {
        const [where, person] = await Promise.all([context(), viewerKey()]);
        if (current !== turn.current) return;
        await startSession();
        if (current !== turn.current) return;
        viewer.current = person;
        if (!where.workItemId) {
          setScreen({ kind: 'new' });
          return;
        }
        item.current = workItem(where);
        node.current = typeof where.nodeId === 'string' ? where.nodeId : '';
      } else if (!await checkContext() || current !== turn.current) return;
      const target = item.current;
      const query = node.current ? `?node_id=${encodeURIComponent(node.current)}` : '';
      const summary = await call<Summary>(`${itemPath(target)}/summary${query}`);
      if (current !== turn.current || denied.current) return;
      shown.current = true;
      setBehind(false);
      setScreen({ kind: 'ready', item: target, summary });
    } catch (error) {
      if (denied.current || current !== turn.current) return;
      if (lostAccess(error) || (error instanceof PpapError && error.status === 403)) {
        refuse(say(error));
        return;
      }
      // Keep the last readable state during a transient refresh failure.
      if (shown.current) setBehind(true);
      else setScreen({ kind: 'error', text: say(error), retry: !refused(error) });
    }
  }, [context, refuse, checkContext]);

  const queued = useRef<ReturnType<typeof setTimeout>>();
  const soon = useCallback(() => {
    if (queued.current !== undefined) return;
    queued.current = setTimeout(() => {
      queued.current = undefined;
      void load();
    }, 150);
  }, [load]);

  useEffect(() => {
    closed.current = false;
    void load();
    let stop: Off | undefined;
    // A selection change is only a hint. The selected node can differ from this control's node.
    void window.JSSDK.Context?.load?.().then(host => {
      if (closed.current) return;
      stop = host.watch(() => {
        if (!item.current) void load();
        else void checkContext().catch(() => setBehind(true));
      });
    }).catch(() => undefined);
    return () => {
      closed.current = true;
      stop?.();
      turn.current++;
      clearTimeout(queued.current);
    };
  }, [load, checkContext]);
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

  const patch = useCallback((change: (summary: Summary) => Summary) => {
    setScreen(previous => (previous.kind === 'ready' ? { ...previous, summary: change(previous.summary) } : previous));
  }, []);

  if (screen.kind === 'loading') {
    const spin = <div className="ppap-submit" role="status" aria-label="正在读取"><Spin size="small" /></div>;
    return at === 'full' ? <Frame at={at}>{spin}</Frame> : spin;
  }
  if (screen.kind === 'new') {
    const line = <Text type="tertiary">工作项创建后才能提交。</Text>;
    return at === 'full' ? <Frame at={at}><div className="ppap-submit">{line}</div></Frame> : <section className="ppap-submit" aria-label="PPAP 预审">{line}</section>;
  }
  if (screen.kind === 'error') {
    const line = <Text className="ppap-submit-text" role="alert">{screen.text}</Text>;
    const retry = screen.retry && <Button type="tertiary" block={at === 'full'} onClick={() => { denied.current = false; setScreen({ kind: 'loading' }); void load(); }}>重试</Button>;
    return at === 'full' ? <Frame at={at} action={retry}><div className="ppap-submit">{line}</div></Frame> : <section className="ppap-submit" aria-label="PPAP 预审">{line}{retry}</section>;
  }

  const { summary } = screen;
  const face = { at, item: screen.item, node: node.current, summary, behind, reload: load, beforeWrite };
  const mode = summary.mode ?? 'submit';
  // The form is one round's, and only while its files are those handed in: a change starts it over.
  const round = `${summary.round?.id ?? ''}:${summary.voided?.cause ?? ''}:${summary.materials?.changed ? 'changed' : ''}:${Boolean(summary.evidence_limited)}:${Boolean(summary.has_previous_rejections)}`;
  if (mode === 'confirm' && reader !== round) return <Confirm key={round} {...face} onNotOwner={() => setReader(round)} onRefused={refuse} />;
  if (mode === 'submit') return <Submit key={summary.evidence_limited ? 'limited' : 'visible'} {...face} patch={patch} onRefused={refuse} />;
  return <Readonly {...face} />;
}
