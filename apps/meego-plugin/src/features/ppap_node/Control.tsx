import { IconAlertCircle, IconInfoCircle } from '@douyinfe/semi-icons';
import { Button, RadioGroup, Spin } from '@douyinfe/semi-ui';
import { useVisiblePanel } from '../../shared/visible-panel';
import { useCallback, useEffect, useRef, useState } from 'react';
import { onHost, request, supportsDownloads } from '../../hosted/client';
import { lostAccess, PpapError, refused, say } from '../../shared/ppap';
import { AuditDetails } from './Items';
import { Frame, type Face, type Layout } from './Frame';
import Submit, { type PendingSubmissions } from './Submit';
import { moving, view, type Summary } from './status';
import './style.css';

type Props = { layout: Layout; readerRound?: string; fullScreen: boolean };
type Screen = { kind: 'loading'; nodes?: Summary['available_nodes'] } | { kind: 'error'; text: string; retry: boolean } | { kind: 'new' } | { kind: 'ready'; summary: Summary; revision: number };

const POLL_MS = 5000;

export default function Control(props: Props) {
  // A host may reuse the iframe. Mount a fresh form, including a new session and empty inputs.
  const [visit, setVisit] = useState(0);
  const reopen = useCallback(() => setVisit(previous => previous + 1), []);
  const panel = useVisiblePanel<HTMLDivElement>(props.layout === 'control' || props.layout === 'tab');
  const form = <AuditForm key={visit} {...props} reopen={reopen} />;
  if (props.layout === 'reader') return <main className="ppap-reading">
    {form}
  </main>;
  return props.layout === 'mobile' ? form : <div ref={panel}>{form}</div>;
}

function AuditForm({ layout: at, fullScreen, readerRound, reopen }: Props & { reopen: () => void }) {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [submitting, setSubmitting] = useState(false);
  const node = useRef<string>();
  // Switching nodes unmounts the form displaying the submission, but does not settle its receipt.
  const pending = useRef<PendingSubmissions>(new Map());
  const [behind, setBehind] = useState<Face['behind']>(false);
  const shown = useRef(false);
  // Something of the work item was refused to this person: the refusal stays until the control is opened again.
  const denied = useRef(false);
  const turn = useRef(0);
  const refuse = useCallback((text: string, retry = false) => {
    denied.current = true;
    shown.current = false;
    setScreen({ kind: 'error', text, retry });
  }, []);

  const load = useCallback(async (poll = false) => {
    if (denied.current) return;
    const current = ++turn.current;
    try {
      const summary = await request('summary', node.current);
      if (current !== turn.current || denied.current) return;
      if (!summary) {
        setScreen({ kind: 'new' });
        return;
      }
      if (at === 'tab') node.current = summary.node_id ?? undefined;
      const previous = pending.current.get(summary.node_id);
      if (previous && (previous.expected_basis !== summary.submission_basis || previous.request_id === summary.submission?.request_id)) {
        pending.current.delete(summary.node_id);
      }
      shown.current = true;
      setBehind(false);
      // Reread native checks on explicit refresh and on changes to delivery or report visibility.
      setScreen(previous => {
        const unchanged = poll && previous.kind === 'ready'
          && previous.summary.writeback === summary.writeback && previous.summary.report_pending === summary.report_pending
          && previous.summary.report_available === summary.report_available && !!previous.summary.file_counts === !!summary.file_counts;
        return { kind: 'ready', summary, revision: unchanged ? previous.revision : current };
      });
    } catch (error) {
      if (denied.current || current !== turn.current) return;
      if (lostAccess(error) || (error instanceof PpapError && (error.status === 403 || error.code === 'meego_node_required'))) {
        refuse(say(error));
        return;
      }
      // Only a failed reread without an intervening host change may keep the previous summary.
      if (shown.current) setBehind('failed');
      else setScreen({ kind: 'error', text: say(error), retry: !refused(error) });
    }
  }, [at, refuse]);

  const queued = useRef<ReturnType<typeof setTimeout>>();
  const soon = useCallback(() => {
    // Neither the quote nor the result can describe the changed selection until it is read back.
    turn.current++;
    shown.current = false;
    setBehind('changing');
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
  const reports = at === 'control' || at === 'reader' ? 'none' : at === 'tab' && supportsDownloads() ? 'all' : 'package';
  const active = ready ? moving(ready.summary, reports) : false;
  useEffect(() => {
    if (!active) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    const tick = async () => {
      if (document.visibilityState === 'visible') await load(true);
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

  const nodes = ready?.summary.available_nodes ?? (screen.kind === 'loading' ? screen.nodes : undefined);
  const picker = at === 'tab' && nodes && nodes.length > 0 && (nodes.length > 1 || nodes[0].node_id !== node.current) &&
    <RadioGroup className="ppap-nodes" aria-label="审核节点"
    value={node.current} disabled={submitting} options={nodes.map(n => ({
      value: n.node_id, label: nodes.some(other => other !== n && other.name === n.name) ? n.name + ' · ' + n.node_id : n.name,
    }))}
    onChange={event => {
      node.current = String(event.target.value);
      shown.current = false;
      setScreen({ kind: 'loading', nodes });
      void load();
    }} />;
  if (screen.kind !== 'ready') {
    const retry = screen.kind === 'error' && (screen.retry || !!node.current) &&
      <Button type="tertiary" block={at === 'mobile'} onClick={() => {
        if (denied.current || !screen.retry) return reopen();
        setScreen({ kind: 'loading' });
        void load();
      }}>刷新</Button>;
    return <>{picker}<Frame at={at} action={at === 'mobile' && retry}>
      <div className="ppap-submit">
        {screen.kind === 'loading' ? <div className="ppap-status" role="status" aria-label="正在读取"><Spin />正在读取审核信息…</div>
          : screen.kind === 'new' ? <div className="ppap-status"><IconInfoCircle className="ppap-symbol" />工作项创建后才能发起审核。</div>
          : <div className="ppap-status" role="alert"><IconAlertCircle className="ppap-symbol ppap-red" />{screen.text}</div>}
        {at !== 'mobile' && retry}
      </div>
    </Frame></>;
  }

  const { summary, revision } = screen;
  if (at === 'reader') {
    const shown = view({ ...summary, can_submit: false }, { reports });
    if (!shown.showItems || !readerRound || summary.round?.id !== readerRound || behind)
      return <p role="alert">无法确认本轮结果，请关闭后在工作项中刷新。</p>;
    return <Frame at={at}>
      {summary.node_id && <strong>{nodes?.find(n => n.node_id === summary.node_id)?.name}</strong>}
      <AuditDetails at={at} revision={revision} summary={summary} shown={shown} behind={false} onRefused={refuse} />
    </Frame>;
  }
  return <>{picker}<Submit key={summary.node_id} at={at} reports={reports} revision={revision} summary={summary} behind={behind} reload={load}
    pending={pending.current} busy={submitting} setBusy={setSubmitting} fullScreen={fullScreen} patch={patch} onRefused={refuse} /></>;
}
