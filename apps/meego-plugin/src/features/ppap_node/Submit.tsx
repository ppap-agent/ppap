// 「提交预审」 on a work item: the latest conclusion, why a submission is not possible now, and one action.
// Submitting only sends the command; PPAP reads the attachments, checks and starts the audit on its own,
// so the person may leave. An unknown receipt is read back by its request id, never sent again blindly.
import { Button, Spin, Tag, Typography } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useRef, useState } from 'react';
import { itemPath, workItem, type Item } from '../../shared/host';
import { call, explain, newId, PpapError, refused, say, startSession } from '../../shared/ppap';
import { moving, notes, outdated, shownConclusion, shownCounts, stateLine, type Submission, type Summary, type Tone } from './status';
import './style.css';

const { Text } = Typography;

// Checked by workItem(); a form of a work item not yet created has no workItemId.
type Where = { spaceId?: unknown; workItemId?: unknown };
type WatchKey = { key: string; type: string };
type Off = () => void;
export type Props = {
  context: () => Promise<Where>;
  /** The host's listener for work item field changes, where this entry has one. */
  watch?: (options: { watchKeys: WatchKey[] }, callback: () => void) => Promise<Off>;
  /** Present when the card runs in the host's modal (a button): closed once the submission is in PPAP's hands. */
  close?: () => Promise<void>;
};
type Screen = { kind: 'loading' } | { kind: 'error'; text: string } | { kind: 'new' } | { kind: 'ready'; item: Item; summary: Summary };

const POLL_MS = 5000;
const conclusionColor: Record<string, 'green' | 'red' | 'orange' | 'blue'> = { 符合: 'green', 不符合: 'red', 待审核: 'orange', 人工放行: 'blue' };
const toneType: Record<Tone, 'secondary' | 'warning' | 'danger' | 'tertiary'> = { progress: 'secondary', waiting: 'warning', blocked: 'danger', done: 'secondary', idle: 'tertiary' };
const reason = (submission: Submission) => explain(submission.reason_code, submission.reason);
const handedOver: Record<string, string> = {
  waiting: '已提交，等待空间管理员批准。',
  accepted: '已受理，开始审核。结果会写回这个工作项。',
};

async function readBack(path: string): Promise<Submission | null> {
  try {
    return (await call<{ submission: Submission }>(path)).submission;
  } catch (error) {
    if (error instanceof PpapError && error.status === 404) return null;
    throw error;
  }
}

export default function Submit({ context, watch, close }: Props) {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [stale, setStale] = useState(false);
  const item = useRef<Item | null>(null);
  const shown = useRef(false);
  const turn = useRef(0);
  // A submission whose receipt never arrived, and the latest submission shown when it was sent. While its fate is
  // unknown the next click reads it back under the same request id first; a summary showing it or a newer one settles it.
  const unconfirmed = useRef<{ id: string; before: string | null } | null>(null);
  // The request this modal waits on before closing.
  const mine = useRef<string | null>(null);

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
      }
      const target = item.current;
      const summary = await call<Summary>(`${itemPath(target)}/summary`);
      if (current !== turn.current) return;
      const pending = unconfirmed.current;
      const latest = summary.submission?.request_id ?? null;
      if (pending && latest && latest !== pending.before) {
        // PPAP has it, or a newer submission replaced it: the next click submits the files as they are then.
        if (latest === pending.id) mine.current = pending.id;
        unconfirmed.current = null;
        setNotice('');
      }
      shown.current = true;
      setStale(false);
      setScreen({ kind: 'ready', item: target, summary });
    } catch (error) {
      if (current !== turn.current) return;
      // A card already shown stays; only say that it may be out of date.
      if (shown.current) setStale(true);
      else setScreen({ kind: 'error', text: say(error) });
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
    const back = () => {
      if (document.visibilityState === 'visible') soon();
    };
    document.addEventListener('visibilitychange', back);
    window.addEventListener('focus', back);
    return () => {
      turn.current++;
      clearTimeout(queued.current);
      document.removeEventListener('visibilitychange', back);
      window.removeEventListener('focus', back);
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

  // New attachments or a person's change of the conclusion show without a reload, where the host can tell.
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

  // In a modal, close once the submission is accepted or waits for the space's approval; a refusal stays to be read.
  const latest = ready?.summary.submission;
  useEffect(() => {
    if (!close || !latest || latest.request_id !== mine.current) return;
    if (latest.state === 'blocked' || latest.state === 'replaced') {
      mine.current = null;
      return;
    }
    const text = handedOver[latest.state];
    if (!text) return;
    mine.current = null;
    void Promise.resolve()
      .then(() => window.JSSDK.toast.success(text))
      .catch(() => undefined)
      .then(() => close())
      .catch(() => setNotice('请关闭这个窗口。'));
  }, [close, latest]);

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
    setNotice('');
    try {
      let submission = again ? await readBack(`${path}/${encodeURIComponent(id)}`) : null;
      if (!submission) {
        try {
          submission = (await call<{ submission: Submission }>(path, { method: 'POST', body: { request_id: id } })).submission;
        } catch (error) {
          if (refused(error)) {
            unconfirmed.current = null;
            throw error;
          }
          submission = await readBack(`${path}/${encodeURIComponent(id)}`);
          if (!submission) {
            if (open()) setNotice('没有确认 PPAP 收到这次提交，请再点一次「提交预审」。');
            return;
          }
        }
      }
      unconfirmed.current = null;
      mine.current = id;
      const known = submission;
      setScreen(previous => (previous.kind === 'ready' ? { ...previous, summary: { ...previous.summary, submission: known } } : previous));
    } catch (error) {
      if (open()) setNotice('暂时无法确认提交结果。请稍后再点「提交预审」，会先核对这一次，不会重复提交。');
      else if (refused(error)) setNotice(say(error));
    } finally {
      setBusy(false);
      void load();
    }
  }

  if (screen.kind === 'loading') {
    return <div className="ppap-submit" data-modal={Boolean(close)}>
      <div className="ppap-submit-line" role="status"><Spin size="small" /><Text type="tertiary">正在读取 PPAP 预审…</Text></div>
    </div>;
  }
  if (screen.kind === 'new') {
    return <div className="ppap-submit" data-modal={Boolean(close)}><Text type="tertiary">工作项创建后才能提交预审。</Text></div>;
  }
  if (screen.kind === 'error') {
    return <div className="ppap-submit" data-modal={Boolean(close)}>
      <Text type="tertiary" role="alert">{screen.text}</Text>
      <div className="ppap-submit-action"><Button size="small" onClick={() => { setScreen({ kind: 'loading' }); void load(); }}>重试</Button></div>
    </div>;
  }

  const { summary } = screen;
  const { round, block, materials } = summary;
  const conclusion = shownConclusion(summary);
  const state = stateLine(summary, reason);
  const blocked = !summary.can_submit ? explain(block?.code, block?.message) || '现在不能提交预审。' : '';
  const facts = [`资料 ${materials?.count ?? 0} 份`, round && `第 ${round.number} 轮`].filter(Boolean).join(' · ');
  const counts = shownCounts(summary);
  // A conclusion about files since replaced stays visible as the last round's, without its colour, also while a
  // newer submission waits.
  const color = !outdated(summary) && conclusion ? conclusionColor[conclusion] ?? 'grey' : 'grey';

  return <section className="ppap-submit" data-modal={Boolean(close)} aria-label="PPAP 预审">
    <div className="ppap-submit-line">
      {conclusion && <Tag color={color} size="large">{conclusion}</Tag>}
      <Text type="secondary">{facts}</Text>
    </div>
    {counts && <Text size="small">{counts}</Text>}
    {notes(summary).map(note => <Text key={note} type="warning" size="small">{note}</Text>)}
    <div className="ppap-submit-line" role="status">
      {state.tone === 'progress' && <Spin size="small" />}
      <Text type={toneType[state.tone]}>{state.text}</Text>
    </div>
    <div className="ppap-submit-action">
      <Button theme="solid" type="primary" disabled={!summary.can_submit || busy} loading={busy} onClick={() => void submit()}>提交预审</Button>
      {blocked && <Text type="warning" size="small">{blocked}</Text>}
    </div>
    {notice && <Text type="danger" size="small" role="alert">{notice}</Text>}
    {stale && <Text type="tertiary" size="small">暂时无法刷新，稍后会再读取。</Text>}
  </section>;
}
