import { Button, Spin, Typography } from '@douyinfe/semi-ui';
import { useVisiblePanel } from '../../shared/visible-panel';
import { useCallback, useEffect, useRef, useState } from 'react';
import { onHost, request } from '../../hosted/client';
import { lostAccess, PpapError, refused, say } from '../../shared/ppap';
import { AuditDetails } from './Items';
import { Frame, Head, type Layout } from './Frame';
import Submit from './Submit';
import { moving, view, type Summary } from './status';
import './style.css';

const { Text } = Typography;

type Props = { layout: Layout; readerRound?: string; fullScreen: boolean };
type Screen = { kind: 'loading' } | { kind: 'error'; text: string; retry: boolean } | { kind: 'new' } | { kind: 'ready'; summary: Summary };

const POLL_MS = 5000;

export default function Control(props: Props) {
  // A host may reuse the iframe. Mount a fresh form, including a new session and empty inputs.
  const [visit, setVisit] = useState(0);
  const reopen = useCallback(() => setVisit(previous => previous + 1), []);
  const panel = useVisiblePanel<HTMLDivElement>(props.layout === 'web');
  const form = <AuditForm key={visit} {...props} reopen={reopen} />;
  if (props.layout === 'reader') return <main className="ppap-reading">
    {form}
  </main>;
  return props.layout === 'full' ? form : <div ref={panel}>{form}</div>;
}

function AuditForm({ layout: at, fullScreen, readerRound, reopen }: Props & { reopen: () => void }) {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [behind, setBehind] = useState(false);
  const shown = useRef(false);
  // Something of the work item was refused to this person: the refusal stays until the control is opened again.
  const denied = useRef(false);
  const turn = useRef(0);
  const refuse = useCallback((text: string, retry = false) => {
    denied.current = true;
    shown.current = false;
    setScreen({ kind: 'error', text, retry });
  }, []);

  const load = useCallback(async () => {
    if (denied.current) return;
    const current = ++turn.current;
    try {
      const summary = await request('summary');
      if (current !== turn.current || denied.current) return;
      if (!summary) {
        setScreen({ kind: 'new' });
        return;
      }
      shown.current = true;
      setBehind(false);
      setScreen({ kind: 'ready', summary });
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
  }, [refuse]);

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
    void load();
    const refresh = onHost('refresh', () => void load());
    const changed = onHost('change', soon);
    return () => {
      changed();
      refresh();
      turn.current++;
      clearTimeout(queued.current);
    };
  }, [load, soon]);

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
    const shown = view(summary);
    if (!shown.tag || !readerRound || summary.round?.id !== readerRound || behind)
      return <p role="alert">无法确认本轮结果，请关闭后在工作项中刷新。</p>;
    return <Frame at={at}>
      <h1>{summary.standard || 'PPAP'} · 审核结果与依据</h1>
      <Head shown={shown} standard={null} behind={false} />
      <AuditDetails summary={summary} showItems={shown.showItems} reload={load} onRefused={refuse} />
    </Frame>;
  }
  return <Submit at={at} summary={summary} behind={behind} reload={load}
    fullScreen={fullScreen} patch={patch} onRefused={refuse} />;
}
