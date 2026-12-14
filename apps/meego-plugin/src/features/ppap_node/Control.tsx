import { Button, Spin, Typography } from '@douyinfe/semi-ui';
import { useVisiblePanel } from '../../shared/visible-panel';
import { useCallback, useEffect, useRef, useState } from 'react';
import { itemPath, workItem, type Item } from '../../shared/host';
import { call, explain, lostAccess, PpapError, refused, say, startSession } from '../../shared/ppap';
import { AuditDetails } from './Items';
import { Frame, Head, type Layout } from './Frame';
import Submit from './Submit';
import { moving, view, type Summary } from './status';
import './style.css';

const { Text } = Typography;

// A work item must exist before its audit can start.
type Where = { spaceId?: unknown; workObjectId?: unknown; workItemId?: unknown; nodeId?: string };
type WatchKey = { key: string; type: string };
type Off = () => void;
export type { Layout };
export type Props = {
  context: () => Promise<Where>;
  /** The host's listener for work item field changes. */
  watch?: (options: { watchKeys: WatchKey[] }, callback: () => void) => Promise<Off>;
  layout?: Layout;
  readerRound?: string;
};
type Screen = { kind: 'loading' } | { kind: 'error'; text: string; retry: boolean } | { kind: 'new' } | { kind: 'ready'; item: Item; summary: Summary };

const POLL_MS = 5000;
// The host rejects a whole listener if one field is unsupported by onWorkItemFormValueChanged.
const unsupported = new Set(['multi_text', 'signal', 'multi_signal', 'vote_boolean', 'vote_option', 'vote_option_multi']);

export default function Control(props: Props) {
  // A host may reuse the iframe. Mount a fresh form, including a new session and empty inputs.
  const [visit, setVisit] = useState(0);
  const reopen = useCallback(() => setVisit(previous => previous + 1), []);
  const panel = useVisiblePanel<HTMLDivElement>(props.layout === 'web');
  const form = <AuditForm key={visit} {...props} reopen={reopen} />;
  if (props.layout === 'reader') return <main className="ppap-reading">
    <h1>PPAP 审核结果</h1>
    {form}
  </main>;
  return props.layout === 'full' ? form : <div ref={panel}>{form}</div>;
}

async function viewerKey() {
  if (!window.JSSDK.Context?.load) return '';
  const { loginUser } = await window.JSSDK.Context.load();
  return JSON.stringify([loginUser?.tenantId, loginUser?.id]);
}

function AuditForm({ context, watch, layout: at = 'web', readerRound, reopen }: Props & { reopen: () => void }) {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [behind, setBehind] = useState(false);
  const item = useRef<Item | null>(null);
  const shown = useRef(false);
  // Something of the work item was refused to this person: the refusal stays until the control is opened again.
  const denied = useRef(false);
  const turn = useRef(0);
  const viewer = useRef('');
  const node = useRef<string>();
  const closed = useRef(false);

  const checkContext = useCallback(async () => {
    if (closed.current) return false;
    const [where, person] = await Promise.all([context(), viewerKey()]);
    if (closed.current) return false;
    const target = item.current;
    if (target && person === viewer.current && where.nodeId === node.current
      && where.spaceId === target.project_key && where.workObjectId === target.work_item_type_key
      && String(where.workItemId) === target.work_item_id) return true;
    closed.current = true;
    turn.current++;
    reopen();
    return false;
  }, [context, reopen]);

  const beforeWrite = useCallback(async () => {
    try {
      if (await checkContext() && !closed.current && !denied.current) return;
    } catch {
      setBehind(true);
    }
    throw new PpapError('work_item_context_changed', 409);
  }, [checkContext]);

  const refuse = useCallback((text: string, retry = false) => {
    denied.current = true;
    shown.current = false;
    setScreen({ kind: 'error', text, retry });
  }, []);

  const load = useCallback(async () => {
    if (closed.current || denied.current) return;
    const current = ++turn.current;
    try {
      if (!item.current) {
        const [where, person] = await Promise.all([context(), viewerKey()]);
        if (current !== turn.current) return;
        await startSession();
        if (current !== turn.current) return;
        viewer.current = person;
        node.current = where.nodeId;
        if (!where.workItemId) {
          setScreen({ kind: 'new' });
          return;
        }
        item.current = workItem(where);
      } else if (!await checkContext() || current !== turn.current) return;
      const target = item.current;
      const summary = await call<Summary>(`${itemPath(target)}/summary`);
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
    // Drop the previous quote as soon as the host reports a change, including during an older read.
    turn.current++;
    setBehind(true);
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
    // The host can reuse this control for another work item or viewer.
    void window.JSSDK.Context?.load?.().then(host => {
      if (closed.current) return;
      // A transition can end the same work item without changing its ID.
      stop = host.watch(() => {
        if (denied.current && item.current) void checkContext().catch(() => setBehind(true));
        else void load();
      });
    }).catch(() => undefined);
    return () => {
      closed.current = true;
      stop?.();
      turn.current++;
      clearTimeout(queued.current);
    };
  }, [load, checkContext]);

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

  // A different template can have different attachment fields on the same work-item type.
  const watched = JSON.stringify(ready?.summary.watch_fields ??
    (ready?.summary.watch_field_keys ?? []).map(key => ({ key, type: 'multi_file' })));
  const where = ready ? itemPath(ready.item) : '';
  useEffect(() => {
    if (!where || !watch) return;
    let live = true;
    const stops: Off[] = [];
    // A role notification invalidates this view. Only the server can grant access again.
    void watch({ watchKeys: [{ key: 'role_owners', type: 'control' }] }, () => {
      if (live && !denied.current) refuse('工作项角色已变更，请刷新后继续。', true);
    }).then(stop => { if (live) stops.push(stop); else stop(); }).catch(() => undefined);
    void (async () => {
      const keys = (JSON.parse(watched) as WatchKey[]).filter(f => f.key !== 'role_owners' && !unsupported.has(f.type));
      // The host accepts at most ten fields per listener.
      for (let i = 0; i < keys.length && live; i += 10) {
        const stop = await watch({ watchKeys: keys.slice(i, i + 10) }, soon).catch(() => undefined);
        if (!stop) continue;
        if (live) stops.push(stop);
        else stop();
      }
    })().catch(() => undefined);
    return () => {
      live = false;
      stops.forEach(stop => stop());
    };
  }, [where, watched, watch, soon, refuse]);

  const patch = useCallback((change: (summary: Summary) => Summary) => {
    setScreen(previous => (previous.kind === 'ready' ? { ...previous, summary: change(previous.summary) } : previous));
  }, []);

  if (screen.kind !== 'ready') {
    const retry = screen.kind === 'error' && screen.retry &&
      <Button type="tertiary" block={at === 'full'} onClick={reopen}>刷新</Button>;
    return <Frame at={at} action={at === 'full' && retry}>
      <div className="ppap-submit">
        {screen.kind === 'loading' ? <div className="ppap-status" role="status" aria-label="正在读取"><Spin size="small" /></div>
          : screen.kind === 'new' ? <Text type="secondary">工作项创建后才能发起审核。</Text>
          : <Text className="ppap-status" role="alert">{screen.text}</Text>}
        {at !== 'full' && retry}
      </div>
    </Frame>;
  }

  const { summary } = screen;
  if (at === 'reader') {
    const shown = view(summary, { reason: explain });
    if (!shown.tag || !readerRound || summary.round?.id !== readerRound || behind)
      return <p role="alert">无法确认本轮结果，请关闭后在工作项中刷新。</p>;
    return <Frame at={at}>
      <Head shown={shown} standard={summary.standard} behind={false} />
      <AuditDetails item={screen.item} summary={summary} showItems={shown.showItems} reload={load} onRefused={refuse} />
    </Frame>;
  }
  return <Submit at={at} item={screen.item} summary={summary} behind={behind} reload={load}
    beforeWrite={beforeWrite} patch={patch} onRefused={refuse} />;
}
