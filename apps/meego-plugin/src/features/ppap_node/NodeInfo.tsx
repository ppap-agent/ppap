import { Button } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { toast } from '../../shared/feedback';
import { request } from '../../hosted/client';
import { evidenceUnavailable, lostAccess, refused, say } from '../../shared/ppap';
import type { Face } from './Frame';
import type { Round, SavedFile } from './status';

export function SavedFiles({ entries }: { entries: SavedFile[] }) {
  const references = entries.filter(file => file.reference).length;
  return <details className="ppap-scope-files">
    <summary>查看已保存的资料 · {entries.length - references} 份送审{references > 0 && `，${references} 份仅比对`}</summary>
    <ul>{entries.map(({ name, reference, field_name }, i) => <li key={i}>
      <span>{reference ? '仅比对' : '送审'}</span>
      <span>{name}</span>
      <span className="ppap-file-meta">{field_name}</span>
    </li>)}</ul>
  </details>;
}

/** Download only the authorized PDF, without opening a PPAP account session or sharing a link. */
export function Report({ round, onRefused, reload }: Pick<Face, 'onRefused' | 'reload'> & { round: Round }) {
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
      await request('report', round.id);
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
