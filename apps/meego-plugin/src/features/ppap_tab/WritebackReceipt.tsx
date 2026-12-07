import { Button } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useRef, useState } from 'react';
import { call } from './ppap';

type Receipt = {
  round_id: string;
  comment: 'present' | 'not_observed' | 'unknown';
  field: 'matches' | 'different_or_empty' | 'not_configured' | 'unknown';
  reports: { state: 'observed' | 'legacy_unattributed' | 'not_configured' | 'unknown'; found: number | null; total: number };
};

const commentText = {
  present: '已读到本轮评论',
  not_observed: '暂未看到本轮评论',
  unknown: '暂无法核对评论',
};
const fieldText = {
  matches: '当前字段值与本轮结论一致',
  different_or_empty: '当前字段值为空或与本轮不同',
  not_configured: '未配置本轮所需的结论选项',
  unknown: '暂无法核对结论字段',
};

export function WritebackReceipt({ roundId, readAfter = 0 }: { roundId: string; readAfter?: number }) {
  const [receipt, setReceipt] = useState<Receipt>();
  const [loading, setLoading] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const seq = useRef(0);
  const read = useCallback(async () => {
    const current = ++seq.current;
    setLoading(true);
    setUnknown(false);
    try {
      const reply = await call<Receipt>(`/integrations/meego/rounds/${encodeURIComponent(roundId)}/writeback`);
      if (current !== seq.current) return;
      if (reply.round_id !== roundId) throw new Error('wrong round receipt');
      setReceipt(reply);
    } catch {
      if (current === seq.current) {
        setReceipt(undefined);
        setUnknown(true);
      }
    } finally {
      if (current === seq.current) setLoading(false);
    }
  }, [roundId]);
  useEffect(() => {
    if (readAfter > 0) void read();
    return () => { seq.current += 1; };
  }, [read, readAfter]);

  const current = receipt?.round_id === roundId ? receipt : undefined;
  return <div className="section" aria-label="写回回执">
    <div><Button size="small" theme="borderless" loading={loading} onClick={() => void read()}>核对写回回执</Button></div>
    {unknown && <div role="status">暂时无法读回本轮写回状态。可再次核对，无需重发。</div>}
    {current && !loading && <ul className="writeback-destinations" aria-live="polite">
      <li>评论：{commentText[current.comment]}</li>
      <li>结论：{fieldText[current.field]}</li>
      <li>报告：{current.reports.state === 'observed' ? `已按轮次标识找到 ${current.reports.found} / ${current.reports.total} 份`
        : current.reports.state === 'legacy_unattributed' ? `已确认 ${current.reports.found} / ${current.reports.total} 份；另有旧附件无法确认轮次`
        : current.reports.state === 'not_configured' ? '未配置报告附件字段' : '暂无法核对报告附件'}</li>
    </ul>}
  </div>;
}
