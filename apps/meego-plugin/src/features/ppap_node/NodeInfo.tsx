import { IconDownloadStroked, IconExcel, IconFile, IconPdf, IconWord } from '@douyinfe/semi-icons';
import { Button, Pagination } from '@douyinfe/semi-ui';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { toast } from '../../shared/feedback';
import { onHost, request } from '../../hosted/client';
import { evidenceUnavailable, lostAccess, refused, say } from '../../shared/ppap';
import type { Face } from './Frame';
import { identifiableInRound, type Round, type SavedFile, type fileLinks } from './status';

function FileIcon({ name }: { name: string }) {
  if (/\.pdf$/i.test(name)) return <IconPdf className="ppap-red" />;
  if (/\.xls[xm]?$/i.test(name)) return <IconExcel className="ppap-green" />;
  if (/\.docx?$/i.test(name)) return <IconWord className="ppap-blue" />;
  return <IconFile />;
}

const PAGE_SIZE = 8;

type Download = Pick<Face, 'onRefused' | 'reload'> & { round: Round; node: boolean; packageAvailable?: boolean };

function FileResult({ file, download }: { file: SavedFile; download: Download | null }) {
  const { result, reference, report_id, report_state } = file;
  if (reference) return null;
  if (!result) return <span className="ppap-no-result">本轮未单列结果</span>;
  const { rating, conclusion, ng, pending } = result;
  const same = rating === conclusion || (rating === '通过' && conclusion === 'PASS') || (rating === '不通过' && conclusion === 'NG');
  const verdict = conclusion === 'NG' ? '不符合（NG）' : conclusion === 'PASS' ? '符合（PASS）' : conclusion;
  const grade = (value: string) => value === '待审核' ? '待判断' : value;
  const clauses = [ng ? `不符合 ${ng} 条` : '', pending ? `待判断 ${pending} 条` : ''].filter(Boolean);
  const progress = report_state === 'pending' ? '生成中' : report_state === 'failed' ? '生成失败' : '';
  return <>
    <span className="ppap-file-result">
      <span><span className="ppap-file-label">{rating ? '总评' : '结论'} </span><strong>{grade(rating || verdict)}</strong></span>
      {rating && !same && <span className="ppap-muted"><span>结论 </span>{grade(verdict)}</span>}
      {rating === '通过' && !!pending && <span className="ppap-muted">计入待判断</span>}
    </span>
    <span className="ppap-file-clauses"><span className="ppap-file-label">需处理条款 </span>
      <span className="ppap-clause-counts">
        {clauses.length ? clauses.map(text => <span key={text}>{text}</span>) : ng === 0 && pending === 0 ? '无' : '未取得条款数'}
      </span>
    </span>
    {download && <div className="ppap-file-report">
      {report_id ? <Report {...download} key={report_id} reportId={report_id} file={file} /> : progress ?
        <span className="ppap-muted"><span className="ppap-file-label">单件报告 </span>{progress}</span> :
        <div className="ppap-muted">本轮无可下载的单件报告。{download.packageAvailable && <a href="#ppap-package">前往{download.node ? '节点报告' : '整包'}下载</a>}</div>}
    </div>}
  </>;
}

export type Files = {
  entries: SavedFile[];
  refreshing: boolean;
  quoting: boolean;
  results: boolean;
  download: Download | null;
};

export type FilePage = number | { source: string; link: string };

export function SavedFiles({ entries, refreshing, quoting, results, download, links, page, setPage }: Files & {
  links: ReturnType<typeof fileLinks>; page: FilePage; setPage: (page: number) => void;
}) {
  const list = useRef<HTMLElement>(null);
  const resume = useRef<HTMLElement | null>(null);
  // Capture before the change removes the old result and its download controls.
  useEffect(() => onHost('change', () => {
    const region = list.current;
    const active = document.activeElement;
    if (document.hasFocus() && active !== region && active instanceof HTMLElement && region?.contains(active)) {
      resume.current = active;
      region.focus({ preventScroll: true });
    }
  }), []);
  useLayoutEffect(() => {
    if (refreshing) return;
    const previous = resume.current;
    if (previous && document.activeElement === list.current && document.hasFocus()) {
      const next = previous.id ? document.getElementById(previous.id) : previous;
      if (next && list.current?.contains(next)) next.focus({ preventScroll: true });
    }
    resume.current = null;
  }, [refreshing]);
  const selected = typeof page === 'number' ? page : 1 + Math.floor(entries.findIndex(file => file.source_key === page.source) / PAGE_SIZE);
  const current = Math.max(1, Math.min(selected, Math.ceil(entries.length / PAGE_SIZE)));
  const start = (current - 1) * PAGE_SIZE;
  const end = Math.min(start + PAGE_SIZE, entries.length);
  useLayoutEffect(() => {
    if (typeof page === 'number') return;
    const source = document.getElementById(page.link);
    const target = source ?? list.current;
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: source ? 'center' : 'start' });
  }, [page]);
  function turn(next: number) {
    setPage(next);
    list.current?.focus({ preventScroll: true });
    list.current?.scrollIntoView({ block: 'start' });
  }
  const references = entries.filter(file => file.reference).length;
  const differs = entries.some(file => !identifiableInRound(file));
  const label = differs ? '已保存文件' : references === entries.length ? '仅比对文件' : references ? '送审与比对文件' : '送审文件';
  const priced = quoting && entries.some(file => file.max_points != null);
  return <section id="ppap-sources" ref={list} tabIndex={-1} className={`ppap-scope-files${results ? ' ppap-results' : ''}`}
    aria-label="已保存的资料" aria-busy={refreshing}>
    {entries.length > PAGE_SIZE && <div className="ppap-file-pages">
      <span aria-live="polite">第 {start + 1}{end > start + 1 && `–${end}`} 份，共 {entries.length} 份</span>
      <Pagination size="small" total={entries.length} currentPage={current} pageSize={PAGE_SIZE}
        hoverShowPageSelect={false} onPageChange={turn} />
    </div>}
    <div className="ppap-file-columns" aria-hidden="true">
      <span>{label}</span>
      {results ? <>
        <span>文件总评</span><span>需处理条款</span>
        {download && <span className="ppap-file-report">单件报告</span>}
      </> : <><span>来源附件栏</span><span>资料用途</span></>}
      {priced && <span className="ppap-file-limit">{results ? '重审上限' : '用点上限'}</span>}
    </div>
    <ul aria-label={label}>{entries.slice(start, end).map((file, i) => {
      const { name, display_name, reference, field_name, purpose, max_points, source_key } = file;
      const identifiable = identifiableInRound(file);
      const targets = identifiable && source_key && !reference && links.get(source_key);
      return <li key={start + i}>
        <div className="ppap-source">
          <div className="ppap-original"><FileIcon name={name} /><div>
            <span>{display_name || name}</span>
            {!identifiable && <div className="ppap-muted">{file.in_round === false ? '未计入本轮' : '无法逐份对应本轮结果'}</div>}
            {targets && <div className="ppap-file-links">
              {targets.map(({ id, label }) => <a key={id} id={`source-${id}`} href={`#${id}`}>{label}</a>)}
            </div>}
          </div></div>
          <span className="ppap-file-origin"><span className="ppap-file-label">附件栏 </span><span>{field_name}</span></span>
          <span className="ppap-file-use">
            <span className={reference || !purpose ? 'ppap-file-role' : 'ppap-file-label'}>{reference ? '仅比对' : '送审'}</span>
            {purpose && <span>{purpose}</span>}
          </span>
        </div>
        {results && identifiable && <FileResult file={file} download={download} />}
        {priced && <span className="ppap-file-limit">
          <span className="ppap-file-label">{results ? '重审上限' : '上限'} </span>{max_points == null ? '待确认' : `${max_points.toLocaleString('zh-CN')} 点`}
        </span>}
      </li>;
    })}</ul>
    {end < entries.length && <Button theme="borderless" block onClick={() => turn(current + 1)}>
      继续查看后 {Math.min(PAGE_SIZE, entries.length - end)} 份资料
    </Button>}
  </section>;
}

export function Report({ round, node, onRefused, reload, reportId, file }: Download & { reportId?: string; file?: SavedFile }) {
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
      if (reportId) await request('download', { round_id: round.id, report_id: reportId });
      else await request('report', round.id);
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
    <Button className="ppap-read" theme={file ? 'borderless' : 'light'} icon={<IconDownloadStroked />} loading={busy} disabled={busy}
      id={reportId ? `ppap-report-${reportId}` : 'ppap-package'}
      aria-label={file ? `下载 PDF，${file.display_name || file.name}，附件栏${file.field_name}` : undefined}
      onClick={download}>{file ? '下载 PDF' : reportId === 'bundle' ? (node ? '下载本节点全部报告（ZIP）' : '下载全部报告（ZIP）')
        : `下载第 ${round.number} 轮${node ? '节点' : '整包'}报告`}</Button>
    {failure && <div className="ppap-report-error" role="alert">{failure}</div>}
  </>;
}
