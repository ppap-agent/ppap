import { Button, Typography } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { toast } from '../../shared/feedback';
import { itemPath } from '../../shared/host';
import { evidenceUnavailable, lostAccess, refused, reportPdf, say } from '../../shared/ppap';
import type { Face } from './Frame';
import type { Round, Summary } from './status';

export function NodeInfo({ summary, behind }: { summary: Summary; behind: boolean }) {
  if (behind) return null;
  const { completion, required_missing: missing, materials } = summary;
  const entries = materials?.entries;
  const warning = completion?.state === 'unknown' || completion?.state === 'blocked';
  return <>
    {summary.audit_conclusion && summary.block?.message && ['node_input_unknown', 'node_input_missing', 'basis_unavailable'].includes(summary.block.code) &&
      <div className="ppap-completion ppap-caution">{summary.block.message}</div>}
    {!!missing?.length && <div>
      {summary.block?.code === 'unsupported_attachment_format' && '请同时补齐以下必填项并保存。'}
      <ul aria-label="待补齐的必填项" className="ppap-missing">
        {missing.map((name, i) => <li key={i}>{name}</li>)}
      </ul>
    </div>}
    {completion?.message && <div className={warning ? 'ppap-completion ppap-caution' : 'ppap-completion'} role="status" aria-label="节点递交条件">
      <Typography.Text type={warning ? undefined : 'secondary'}>{completion.message}</Typography.Text>
    </div>}
    {!!entries?.length && <details className="ppap-scope-files">
      <summary>查看已保存的资料</summary>
      <ul>{entries.map(({ name, reference, field_name }, i) => <li key={i}>
        <span>{reference ? '仅比对' : '送审'}</span>
        <span>{name}</span>
        <span className="ppap-file-meta">{field_name}</span>
      </li>)}</ul>
    </details>}
  </>;
}

/** Download only the authorized PDF, without opening a PPAP account session or sharing a link. */
export function Report({ item, round, reviewed, beforeWrite: checkContext, onRefused, reload }: Pick<Face, 'item' | 'beforeWrite' | 'onRefused' | 'reload'> & { round: Round; reviewed: boolean }) {
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState('');
  const live = useRef(true);
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);

  async function download() {
    setBusy(true);
    setFailure('');
    try {
      await checkContext();
      const pdf = await reportPdf(itemPath(item) + '/report?round_id=' + encodeURIComponent(round.id));
      if (!live.current) return;
      await checkContext();
      if (!live.current) return;
      const link = document.createElement('a');
      link.href = URL.createObjectURL(pdf);
      link.download = `PPAP-${item.work_item_id}-第${round.number}轮原始报告.pdf`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 60000);
    } catch (error) {
      if (!live.current) return;
      if (lostAccess(error)) onRefused(say(error), evidenceUnavailable(error));
      else if (refused(error)) {
        toast('error', say(error));
        await reload();
      } else setFailure(say(error));
    } finally {
      if (live.current) setBusy(false);
    }
  }

  return <>
    <Button className="ppap-read" theme="borderless" size="small" loading={busy} disabled={busy}
      onClick={download}>下载第 {round.number} 轮{reviewed && '原始'}整包报告</Button>
    {failure && <div className="ppap-report-error" role="alert">{failure}</div>}
  </>;
}
