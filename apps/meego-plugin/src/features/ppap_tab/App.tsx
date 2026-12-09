import { Button, Spin } from '@douyinfe/semi-ui';
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import './index.css';
import { loadSummary, loadWorkItem } from './data';
import type { Data, Item } from './data';
import { Guide } from './Guide';
import { HostLink } from './HostLink';
import { REVIEW_ENTRY } from './host';
import type { EntryContext, Host } from './host';
import { call, connectLink, say, startSession, taskLink } from './ppap';
import { summaryLines } from './summary';
import type { ItemSummary } from './summary';
import type { ReviewDraft } from './ReviewForm';
import type { WorkspaceTarget, WorkspaceView } from './Workspace';

export type { Data, Item };
const Workspace = lazy(async () => ({ default: (await import('./Workspace')).Workspace }));
type Screen = { kind: 'loading' } | { kind: 'connect'; url: string } | { kind: 'error'; text: string } | { kind: 'ready'; context: EntryContext };

export default function App({ host }: { host: Host }) {
  const [screen, setScreen] = useState<Screen>({ kind: 'loading' });
  const [user, setUser] = useState('');
  const [member, setMember] = useState(false);
  const [accountLink, setAccountLink] = useState('');
  const [guide, setGuide] = useState(false);
  const reviewDrafts = useRef(new Map<string, ReviewDraft>()).current;
  const [leaving, setLeaving] = useState(false);
  const [summary, setSummary] = useState<ItemSummary | null>(null);
  const [target, setTarget] = useState<WorkspaceTarget>();
  const [data, setData] = useState<Data | null>(null);
  const [detailError, setDetailError] = useState('');
  const [summaryError, setSummaryError] = useState('');
  const [webFallback, setWebFallback] = useState<WorkspaceTarget>();
  const names = useRef<Record<string, string>>({});
  const summarySequence = useRef(0);
  const detailSequence = useRef(0);
  const opening = useRef(false);
  const view = useRef<WorkspaceView>();
  const reconnecting = useRef(false);
  const context = screen.kind === 'ready' ? screen.context : null;
  const item = context?.item;

  const connect = useCallback(async () => {
    if (reconnecting.current) return;
    reconnecting.current = true;
    setScreen({ kind: 'loading' });
    try {
      const entry = await host.read();
      const reply = await startSession();
      if (reply.state === 'connect_required') return setScreen({ kind: 'connect', url: reply.connect_url });
      setUser(reply.display_name);
      setMember(reply.identity === 'meego');
      setAccountLink('');
      setTarget(entry.initial);
      setScreen({ kind: 'ready', context: entry });
    } catch (failure) {
      setScreen({ kind: 'error', text: failure instanceof Error && failure.message === 'work_item_context_missing' ? '无法确定当前飞书工作项或复核位置。请从原工作项重新打开。' : say(failure) });
    } finally {
      reconnecting.current = false;
    }
  }, [host]);
  useEffect(() => void connect(), [connect]);

  const readSummary = useCallback(async () => {
    if (!item) return;
    const seq = ++summarySequence.current;
    try {
      const next = await loadSummary(item);
      if (seq !== summarySequence.current) return;
      setSummary(next);
      setSummaryError('');
      return next;
    } catch (failure) {
      if (seq === summarySequence.current) setSummaryError(say(failure));
      return undefined;
    }
  }, [item]);

  const readDetails = useCallback(async (next: ItemSummary) => {
    if (!item || !view.current) return;
    const seq = ++detailSequence.current;
    try {
      const result = await loadWorkItem(item, names.current, next, view.current);
      if (seq !== detailSequence.current) return;
      setData(result);
      setDetailError('');
    } catch (failure) {
      if (seq === detailSequence.current) setDetailError(say(failure));
    }
  }, [item]);

  const refresh = useCallback(async () => {
    const next = await readSummary();
    if (next) await readDetails(next);
  }, [readSummary, readDetails]);
  useEffect(() => {
    if (!context) return;
    view.current = context.initial?.view;
    void refresh();
    return () => {
      summarySequence.current += 1;
      detailSequence.current += 1;
    };
  }, [context, refresh]);

  useEffect(() => {
    if (!context && screen.kind !== 'connect') return;
    let queued: ReturnType<typeof setTimeout> | undefined;
    const back = () => {
      if (document.visibilityState !== 'visible' || queued !== undefined) return;
      queued = setTimeout(() => {
        queued = undefined;
        if (screen.kind === 'connect') void connect();
        else void refresh();
      }, 150);
    };
    document.addEventListener('visibilitychange', back);
    window.addEventListener('focus', back);
    return () => {
      clearTimeout(queued);
      document.removeEventListener('visibilitychange', back);
      window.removeEventListener('focus', back);
    };
  }, [context, screen.kind, connect, refresh]);

  const keys = (summary?.attachment_field_keys ?? []).join(',');
  useEffect(() => {
    if (!host.desktopTab || !keys) return;
    let live = true;
    const stops: Array<() => void> = [];
    const fields = keys.split(',');
    // The SDK accepts at most ten fields per listener, not ten per work item.
    for (let i = 0; i < fields.length; i += 10) {
      void Promise.resolve().then(() => window.JSSDK.tab.onWorkItemFormValueChanged(
        { watchKeys: fields.slice(i, i + 10).map(key => ({ key, type: 'multi_file' as never })) },
        () => void refresh(),
      )).then(stop => live ? stops.push(stop) : stop()).catch(() => undefined);
    }
    return () => {
      live = false;
      stops.forEach(stop => stop());
    };
  }, [host.desktopTab, keys, refresh]);

  const moving = summary?.active?.state === 'matching' || summary?.active?.state === 'reviewing'
    || Boolean(data?.tasks.some(task => task.files.some(row => row.audit && ['pending', 'generating'].includes(row.audit.report.state))));
  useEffect(() => {
    if (!moving) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      if (document.visibilityState === 'visible') await refresh();
      if (live) timer = setTimeout(() => void poll(), 5000);
    };
    timer = setTimeout(() => void poll(), 5000);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [moving, refresh]);

  function open(next: WorkspaceTarget) {
    setTarget(next);
    setDetailError('');
    view.current = next.view;
    if (summary && !data) void readDetails(summary);
  }

  async function openWide(next: WorkspaceTarget) {
    if (!item || opening.current || !next.taskId || !next.roundId || !next.fileId || !next.clauseId) return;
    opening.current = true;
    setWebFallback(undefined);
    try {
      await window.JSSDK.modal.open<EntryContext>({
        entry: REVIEW_ENTRY,
        context: { item, initial: next },
        fullScreen: true,
        maskClosable: false,
        afterClose: () => {
          opening.current = false;
          void refresh();
        },
      });
    } catch {
      opening.current = false;
      setWebFallback(next);
    }
  }

  async function closeEntry() {
    try { await host.close?.(); }
    catch { setDetailError('请使用飞书项目的返回或关闭按钮。'); }
  }

  async function disconnect() {
    await call('/integrations/meego/connection', { method: 'DELETE' });
    view.current = undefined;
    summarySequence.current += 1;
    detailSequence.current += 1;
    setData(null);
    setSummary(null);
    setTarget(undefined);
    reviewDrafts.clear();
    setWebFallback(undefined);
    await connect();
  }

  if (screen.kind === 'loading') return <p className="ppap muted" role="status"><Spin size="small" /> 正在连接 PPAP…</p>;
  if (screen.kind === 'error') return <section className="ppap"><p role="alert">{screen.text}</p><div><Button onClick={() => void connect()}>重试</Button></div></section>;
  if (screen.kind === 'connect') return (
    <section className="ppap narrow">
      <h2>连接 PPAP</h2>
      <p>首次使用需要连接你的 PPAP 账号。审核会按你在 PPAP 的权限和额度执行。</p>
      <div className="actions">
        <HostLink href={screen.url}>连接 PPAP</HostLink>
        <Button onClick={() => void connect()}>我已完成连接</Button>
        <Button theme="borderless" onClick={() => setGuide(true)}>使用说明</Button>
      </div>
      <Guide visible={guide} onClose={() => setGuide(false)} />
    </section>
  );
  if (!item || !summary) return <section className="ppap">
    {summaryError ? <><p role="alert">{summaryError}</p><div><Button onClick={() => void refresh()}>重试</Button></div></>
      : <p role="status"><Spin size="small" /> 正在读取这个工作项的审核摘要…</p>}
  </section>;

  const lines = summaryLines(summary);
  const initialView = summary.active?.state === 'pending_confirm' && summary.active.creator.mine
    ? { view: 'confirm' as const, taskId: summary.active.id }
    : { view: summary.active || !summary.last ? 'materials' as const : 'attention' as const };
  // What another person prepared and nobody accepted is not a round in progress: the materials are where this person starts their own.
  const othersDraft = summary.active?.state === 'pending_confirm' && !summary.active.creator.mine;
  const primary = initialView.view === 'confirm' ? '核对并确认' : othersDraft ? '查看资料' : summary.active ? '查看本轮进度' : summary.last ? (summary.last.attention_count ? '查看待处理' : '查看审核结果') : '查看资料';

  return (
    <main className="ppap">
      <header className="work-item-heading" data-host-close={Boolean(host.close)} aria-label="审核摘要">
        <div className="work-item-title">
          <h2>{context?.initial ? '复核检查项' : 'PPAP 审核'}</h2>
          {host.close ? <Button size="small" onClick={() => reviewDrafts.size ? setLeaving(true) : void closeEntry()}>返回工作项</Button>
            : !target && <Button theme="borderless" size="small" onClick={() => open({ view: 'history' })}>查看轮次</Button>}
        </div>
        {!context?.initial && <>
          <strong>{lines.current}</strong>
          {lines.previous && <div className="muted">{lines.previous}</div>}
          {lines.receipt && !target && <div className="muted small">{lines.receipt}</div>}
          {lines.stale && <div className="work-item-note">{lines.stale}</div>}
        </>}
        {!target && <>
          <div className="actions"><Button theme="solid" type="primary" onClick={() => open(initialView)}>{primary}</Button></div>
          <nav aria-label="审核视图" className="actions">
            <Button theme="borderless" onClick={() => open({ view: 'attention' })}>待处理{summary.last?.attention_count == null ? '' : ` ${summary.last.attention_count}`}</Button>
            <Button theme="borderless" onClick={() => open({ view: 'materials' })}>资料 {summary.attachment_count}</Button>
            <Button theme="borderless" onClick={() => open({ view: 'history' })}>轮次</Button>
          </nav>
        </>}
      </header>
      {member && !target && <section className="work-item-note" aria-label="当前身份">
        <p>你正以飞书项目身份使用。你提交的审核由空间所属企业批准后开始；该企业的成员可以连接自己的 PPAP 账号。</p>
        <div className="actions">
          {accountLink ? <><HostLink href={accountLink}>连接 PPAP</HostLink><Button onClick={() => void connect()}>我已完成连接</Button></>
            : <Button theme="borderless" onClick={() => void connectLink().then(reply => setAccountLink(reply.connect_url), failure => setSummaryError(say(failure)))}>连接 PPAP 账号</Button>}
        </div>
      </section>}
      {leaving && <section className="work-item-note" role="alert">
        <p>这次复核还有未保存的修改。返回工作项会放弃这些修改。</p>
        <div className="actions"><Button onClick={() => setLeaving(false)}>继续复核</Button>
          <Button type="danger" onClick={() => void closeEntry()}>放弃修改并返回</Button></div>
      </section>}
      {summaryError && <p role="alert">暂未读到最新状态。<Button theme="borderless" onClick={() => void refresh()}>刷新</Button></p>}
      {webFallback?.taskId && <div role="status" className="work-item-note">飞书未能展开复核窗口。
        <HostLink href={taskLink(webFallback.taskId, webFallback)}>在 PPAP 网页查看</HostLink>
      </div>}
      {target && detailError && <p role="alert">{detailError} <Button theme="borderless" onClick={() => void refresh()}>重试</Button></p>}
      {target && !data && !detailError && <p role="status"><Spin size="small" /> 正在读取审核详情…</p>}
      {target && data && <Suspense fallback={<p role="status"><Spin size="small" /> 正在打开审核详情…</p>}>
        <Workspace
          item={item}
          data={data}
          user={user}
          stalled={false}
          refresh={refresh}
          initial={target}
          reviewDrafts={reviewDrafts}
          onViewChange={next => {
            if (view.current === next) return;
            view.current = next;
            void readDetails(summary);
          }}
          onExpand={host.desktopTab ? next => void openWide(next) : undefined}
          onDisconnect={member ? undefined : () => void disconnect().catch(failure => setDetailError(say(failure)))}
        />
      </Suspense>}
    </main>
  );
}
