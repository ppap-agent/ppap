import { Button } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { toast } from '../../shared/feedback';
import { itemPath } from '../../shared/host';
import { evidenceUnavailable, lostAccess, refused, reportPdf, say } from '../../shared/ppap';
import type { Face } from './Frame';
import type { Round, SavedFile } from './status';

export function SavedFiles({ entries }: { entries: SavedFile[] }) {
  return <details className="ppap-scope-files">
    <summary>查看已保存的资料</summary>
    <ul>{entries.map(({ name, reference, field_name }, i) => <li key={i}>
      <span>{reference ? '仅比对' : '送审'}</span>
      <span>{name}</span>
      <span className="ppap-file-meta">{field_name}</span>
    </li>)}</ul>
  </details>;
}

/** Download only the authorized PDF, without opening a PPAP account session or sharing a link. */
export function Report({ item, round, beforeWrite: checkContext, onRefused, reload }: Pick<Face, 'item' | 'beforeWrite' | 'onRefused' | 'reload'> & { round: Round }) {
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
      link.download = `PPAP-${item.work_item_id}-第${round.number}轮整包报告.pdf`;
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
      onClick={download}>下载第 {round.number} 轮整包报告</Button>
    {failure && <div className="ppap-report-error" role="alert">{failure}</div>}
  </>;
}
