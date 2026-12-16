import { IconDownloadStroked, IconExcel, IconFile, IconPdf, IconWord } from '@douyinfe/semi-icons';
import { Button, Pagination } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { toast } from '../../shared/feedback';
import { request } from '../../hosted/client';
import { evidenceUnavailable, lostAccess, refused, say } from '../../shared/ppap';
import type { Face } from './Frame';
import type { Round, SavedFile } from './status';

function FileIcon({ name }: { name: string }) {
  if (/\.pdf$/i.test(name)) return <IconPdf className="ppap-red" />;
  if (/\.xls[xm]?$/i.test(name)) return <IconExcel className="ppap-green" />;
  if (/\.docx?$/i.test(name)) return <IconWord className="ppap-blue" />;
  return <IconFile />;
}

const PAGE_SIZE = 8;

export function SavedFiles({ entries, refreshing }: { entries: SavedFile[]; refreshing: boolean }) {
  const [page, setPage] = useState(1);
  const list = useRef<HTMLElement>(null);
  const current = Math.min(page, Math.ceil(entries.length / PAGE_SIZE));
  const start = (current - 1) * PAGE_SIZE;
  const end = Math.min(start + PAGE_SIZE, entries.length);
  function turn(next: number) {
    setPage(next);
    list.current?.focus({ preventScroll: true });
    list.current?.scrollIntoView({ block: 'start' });
  }
  const references = entries.filter(file => file.reference).length;
  const label = references === entries.length ? '仅比对文件' : references ? '送审与比对文件' : '送审文件';
  const mixed = references > 0 && references < entries.length;
  return <section ref={list} tabIndex={-1} className="ppap-scope-files" aria-label="已保存的资料"
    style={refreshing ? { visibility: 'hidden' } : undefined}>
    {entries.length > PAGE_SIZE && <div className="ppap-file-pages">
      <span aria-live="polite">第 {start + 1}{end > start + 1 && `–${end}`} 份，共 {entries.length} 份</span>
      <Pagination size="small" total={entries.length} currentPage={current} pageSize={PAGE_SIZE}
        hoverShowPageSelect={false} onPageChange={turn} />
    </div>}
    <div className="ppap-file-columns" aria-hidden="true">
      <span>{label}</span><span>来源附件栏</span>{mixed && <span>用途</span>}
    </div>
    <ul aria-label={label}>{entries.slice(start, end).map(({ name, display_name, reference, field_name }, i) => <li key={i}>
      <span className="ppap-original"><FileIcon name={name} /><span>{display_name || name}</span></span>
      <span className="ppap-file-origin"><span className="ppap-origin-label">附件栏 </span><span>{field_name}</span></span>
      {mixed && <span className="ppap-file-use">{reference ? '仅比对' : '送审'}</span>}
    </li>)}</ul>
    {end < entries.length && <Button theme="borderless" block onClick={() => turn(current + 1)}>
      继续查看后 {Math.min(PAGE_SIZE, entries.length - end)} 份资料
    </Button>}
  </section>;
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
    <Button className="ppap-read" theme="light" icon={<IconDownloadStroked />} loading={busy} disabled={busy}
      onClick={download}>下载第 {round.number} 轮整包报告</Button>
    {failure && <div className="ppap-report-error" role="alert">{failure}</div>}
  </>;
}
