import { IconAlertCircle, IconAlertTriangle, IconChecklistStroked, IconHelpCircle, IconInfoCircle, IconTickCircle } from '@douyinfe/semi-icons';
import { Spin } from '@douyinfe/semi-ui';
import { useLayoutEffect, useRef, type ReactNode } from 'react';
import type { Entry } from '../../shared/channel';
import { checkLabels, type Destination, type Summary, type View } from './status';
import type { CheckTarget } from './Reader';

export type Layout = Exclude<Entry, 'configuration'>;
export type Face = {
  at: Layout;
  fullScreen: boolean;
  summary: Summary;
  revision: number;
  behind: false | 'changing' | 'failed';
  reload: () => Promise<void>;
  /** Access to the work item's result was refused. Clear the control before offering a refresh. */
  onRefused: (text: string, retry?: boolean) => void;
};

// Keep the scroll range while hiding stale data, including the host page around the iframe.
export function useReadingHeight<T extends HTMLElement>(refreshing: boolean | undefined, content?: string | null) {
  const ref = useRef<T>(null);
  const height = useRef(0);
  useLayoutEffect(() => {
    const node = ref.current;
    if (!node || refreshing !== false) return;
    const observer = new ResizeObserver(() => { height.current = Math.ceil(node.getBoundingClientRect().height); });
    observer.observe(node);
    return () => observer.disconnect();
  }, [refreshing, content]);
  return { ref, minHeight: refreshing ? height.current : undefined };
}

export function Frame({ at, children, action, refreshing }: { at: Layout; children: ReactNode; action?: ReactNode; refreshing?: boolean }) {
  const { ref, minHeight } = useReadingHeight<HTMLElement>(refreshing);
  return <section ref={ref} className={`ppap-node ppap-${at}`} aria-label="PPAP 审核" style={{ minHeight }}>
    {children}
    {action && <div className="ppap-full-action">{action}</div>}
  </section>;
}

const outcomeIcons = { green: IconTickCircle, orange: IconHelpCircle, red: IconAlertCircle };

function StatusIcon({ shown, behind }: { shown: View; behind: boolean }) {
  if (behind) return <IconAlertTriangle className="ppap-symbol ppap-orange" />;
  if (shown.tag) {
    const Icon = outcomeIcons[shown.tag.color];
    return <Icon className={`ppap-symbol ppap-${shown.tag.color}`} />;
  }
  if (shown.spinning) return <Spin />;
  if (shown.tone === 'danger') return <IconAlertCircle className="ppap-symbol ppap-red" />;
  if (shown.tone === 'warning') return <IconAlertTriangle className="ppap-symbol ppap-orange" />;
  if (shown.action?.primary) return <IconChecklistStroked className="ppap-symbol ppap-blue" />;
  return <IconInfoCircle className="ppap-symbol" />;
}

export type OpenChecks = (target: CheckTarget) => void;

export function Head({ shown, standard, behind, targets, children, refresh, openChecks }: {
  targets: Partial<Record<Destination, string>>;
  openChecks?: OpenChecks;
  shown: View; standard: string | null; behind: Face['behind']; children?: ReactNode; refresh?: ReactNode;
}) {
  const { tag, phrases, tone } = shown;
  return <div className="ppap-submit" id="ppap-summary" tabIndex={-1}>
    {refresh}
    <div className="ppap-status" role="status" aria-label="审核摘要">
      {behind === 'changing' ? <><Spin size="small" /><span className="ppap-note">正在更新资料…</span></> : <>
        <StatusIcon shown={shown} behind={!!behind} />
        <div className="ppap-message">
          {behind === 'failed' && <span className="ppap-warning">摘要刷新失败，当前显示上次摘要。</span>}
          {tag && <h2>{tag.text}</h2>}
          {phrases?.map(({ text, emphasis, target }, index) =>
            emphasis === 'title' ? <h2 key={index}>{text}</h2> :
            target && targets[target] && !behind
            ? <a className="ppap-decision" key={target} href={`#${targets[target]}`}>{text}</a>
            : !behind && openChecks && target && (target === 'checks' || target in checkLabels)
            ? <button className="ppap-decision" type="button" key={target} id={`ppap-open-${target}`}
                aria-haspopup="dialog" onClick={() => openChecks(target as CheckTarget)}>{text}</button>
            : <span key={index} className={emphasis === 'note' ? `ppap-note ppap-${tone}` : `ppap-${emphasis}`}>
              {tag && shown.spinning && emphasis === 'note' && <Spin size="small" />}
              {Array.isArray(text) ? text.map(fact => <span key={fact}>{fact}</span>) : text}
              {emphasis === 'meta' && standard && <span>{standard}</span>}
            </span>
          ) ?? <span className={`ppap-primary-text ppap-${tone}`}>{shown.text}</span>}
          {!behind && !!shown.ratings?.length && <span className="ppap-meta">
            <strong>文件总评</strong>{shown.ratings.map(label => <span key={label}>{label}</span>)}
          </span>}
          {standard && !phrases?.some(part => part.emphasis === 'meta') && <span className="ppap-meta">{standard}</span>}
        </div>
      </>}
    </div>
    <div className="ppap-actions">{children}</div>
  </div>;
}
