import { Button } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useRef, useState } from 'react';
import { actingAsMember, call } from './ppap';

type Receipt = {
  round_id: string;
  comment: 'present' | 'not_observed' | 'unknown';
  field: 'matches' | 'different_or_empty' | 'not_configured' | 'unknown';
  reports: { state: 'observed' | 'legacy_unattributed' | 'not_configured' | 'unknown'; found: number | null; total: number };
};

export type WritebackLine = { text: string; quiet: boolean; reread: boolean };
const NOT_WRITTEN = '结论还没写回工作项。';

/** One sentence for the hero. A reread only helps when this read could not decide. */
export function writebackLine(receipt: Receipt | undefined, commentWritten: boolean | null, failed: boolean): WritebackLine {
  if (!receipt) {
    if (failed) return { text: '还不能确认写回结果。', quiet: false, reread: true };
    if (commentWritten === true) return { text: '结论已写回工作项。', quiet: true, reread: false };
    if (commentWritten === false) return { text: NOT_WRITTEN, quiet: false, reread: false };
    return { text: '还不能确认写回结果。', quiet: false, reread: false };
  }
  const reports = receipt.reports;
  const counted = reports.state === 'observed' || reports.state === 'legacy_unattributed';
  const missing = counted && reports.found != null ? Math.max(0, reports.total - reports.found) : null;
  const uncertain = receipt.comment === 'unknown' || receipt.field === 'unknown' || reports.state === 'unknown' || (counted && reports.found == null);
  if (uncertain) return { text: '还不能确认写回结果。', quiet: false, reread: true };
  if (receipt.comment === 'not_observed') return { text: NOT_WRITTEN, quiet: false, reread: false };
  if (receipt.field === 'different_or_empty') return { text: '评论已写回。结论字段和这一轮不一致。', quiet: false, reread: false };
  if (missing != null && missing > 0) return { text: `结论已写回。${missing} 份报告还没挂到这一轮。`, quiet: false, reread: false };
  if (reports.state === 'legacy_unattributed') return { text: '结论已写回。另有旧附件对不上这一轮。', quiet: false, reread: false };
  return { text: '结论已写回工作项。', quiet: true, reread: false };
}

export function WritebackReceipt({ roundId, readAfter = 0, commentWritten }: {
  roundId: string;
  readAfter?: number;
  commentWritten: boolean | null;
}) {
  const [receipt, setReceipt] = useState<Receipt>();
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const seq = useRef(0);
  const read = useCallback(async () => {
    const current = ++seq.current;
    setLoading(true);
    setFailed(false);
    try {
      const reply = await call<Receipt>(`/integrations/meego/rounds/${encodeURIComponent(roundId)}/writeback`);
      if (current !== seq.current) return;
      if (reply.round_id !== roundId) throw new Error('wrong round receipt');
      setReceipt(reply);
    } catch {
      if (current === seq.current) {
        setReceipt(undefined);
        setFailed(true);
      }
    } finally {
      if (current === seq.current) setLoading(false);
    }
  }, [roundId]);
  useEffect(() => {
    void read();
    return () => { seq.current += 1; };
  }, [read, readAfter]);

  const current = receipt?.round_id === roundId ? receipt : undefined;
  const found = writebackLine(current, commentWritten, failed);
  // A member who submitted writes nothing back: PPAP does it after the round ends, in the enterprise's name.
  const line = actingAsMember() && found.text === NOT_WRITTEN ? { ...found, text: '结论还没写回工作项，PPAP 会自动写回，无需你操作。' } : found;
  return <div className="writeback-line" aria-label="写回回执">
    <p className={line.quiet ? 'is-quiet' : undefined} role="status">{line.text}</p>
    {line.reread && <Button size="small" theme="borderless" type="tertiary" loading={loading} onClick={() => void read()}>重新核对</Button>}
  </div>;
}
