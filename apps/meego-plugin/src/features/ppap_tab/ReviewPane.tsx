// A complete authorized round is searched before the list is paged; detail always names its frozen file.
import { Banner, Button, Input, Radio, RadioGroup, Space, Tag, Typography } from '@douyinfe/semi-ui';
import { HostLink } from './HostLink';
import { useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Issue, openFacts } from './Issue';
import type { ReviewDraft } from './ReviewForm';
import { bucketColor, bucketLabel, byUrgency, reviewOf } from './model';
import type { Check, FactView, Task, TaskFile } from './model';
import { taskLink } from './ppap';
import type { WorkspaceTarget } from './Workspace';

const { Text } = Typography;
const PAGE = 12;
type Row = { row: TaskFile; check: Check };
type Selected = { fileId: string; clauseId: string };
const identity = ({ row, check }: Row): Selected => ({ fileId: row.file.id, clauseId: check.rule_item.id });
const isSelected = (entry: Row, selected: Selected | null) => entry.row.file.id === selected?.fileId && entry.check.rule_item.id === selected.clauseId;

export function PageButtons({ offset, count, more, previous, next, children }: { offset: number; count: number; more: boolean; previous: () => void; next: () => void; children?: string }) {
  if (!offset && !more) return null;
  return <nav aria-label={children ?? '检查项分页'} className="workspace-pager">
    <Button size="small" disabled={!offset} onClick={previous}>上一页</Button>
    <Text size="small">{count ? `第 ${offset + 1}–${offset + count} 项` : '本页无记录'}</Text>
    <Button size="small" disabled={!more} onClick={next}>下一页</Button>
  </nav>;
}

export function ReviewPane({ task, facts, stale, initial, fileFilter, reviewDrafts, onChanged, onExpand }: {
  task: Task; facts: FactView | null; stale: boolean; initial?: WorkspaceTarget; fileFilter?: string;
  reviewDrafts: Map<string, ReviewDraft>; onChanged: () => Promise<void>; onExpand?: (target: WorkspaceTarget) => void;
}) {
  const requested = Boolean(initial?.fileId || initial?.clauseId);
  const [scope, setScope] = useState<'attention' | 'all'>(() =>
    requested || !task.files.some(row => row.selection === 'selected' &&
      (!fileFilter || fileFilter === row.file.id) && row.audit?.checks.some(check => check.attention))
      ? 'all' : 'attention');
  const [query, setQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<Selected | null>(() => requested ? { fileId: initial?.fileId ?? '', clauseId: initial?.clauseId ?? '' } : null);
  const [trail, setTrail] = useState<Selected[]>([]);
  const activeButton = useRef<HTMLButtonElement | null>(null);
  const listHeading = useRef<HTMLHeadingElement>(null);
  const detailHeading = useRef<HTMLHeadingElement>(null);
  const returnY = useRef<number | null>(null);
  const all = useMemo(() => task.files.filter(row => row.selection === 'selected' && row.audit)
    .flatMap(row => row.audit!.checks.map(check => ({ row, check }))).sort((a,b) => byUrgency(a.check, b.check)), [task]);
  const current = selected ? all.find(entry => isSelected(entry, selected)) : undefined;
  const [onlyFile, setOnlyFile] = useState(fileFilter);
  const q = query.trim().toLocaleLowerCase();
  const filtered = all.filter(({ row, check }) => (!onlyFile || row.file.id === onlyFile) && (scope === 'all' || check.attention) &&
    (!q || [row.file.original_filename, check.rule_item.id, check.rule_item.category, check.rule_item.rule_to_check].some(value => value.toLocaleLowerCase().includes(q))));
  const first = Math.min(offset, Math.max(0, Math.floor((filtered.length - 1) / PAGE) * PAGE));
  const page = filtered.slice(first, first + PAGE);
  const exact: WorkspaceTarget | null = current && task.round_id
    ? { view: 'attention', taskId: task.id, roundId: task.round_id, ...identity(current) } : null;
  useLayoutEffect(() => {
    if (selected) {
      detailHeading.current?.focus();
    } else if (returnY.current !== null) {
      (activeButton.current?.isConnected ? activeButton.current : listHeading.current)?.focus({ preventScroll: true });
      window.scrollTo(0, returnY.current);
      returnY.current = null;
    }
  }, [selected]);
  const back = () => {
    if (trail.length) {
      setSelected(trail[trail.length - 1]);
      setTrail(trail.slice(0, -1));
      return;
    }
    if (returnY.current === null) returnY.current = 0;
    setSelected(null);
  };
  const openPrerequisite = (fileId: string, clauseId: string) => {
    if (selected && (selected.fileId !== fileId || selected.clauseId !== clauseId)) {
      setTrail(previous => [...previous, selected]);
      setSelected({ fileId, clauseId });
    }
  };

  return <section className={'section review-pane' + (selected ? ' reading' : '')} aria-label="本轮检查项">
    <div className={'split' + (selected ? ' has-detail' : '')}>
      <section className="issues" aria-label="检查项列表">
        <div className="section-head"><h3 ref={listHeading} tabIndex={-1}>检查项</h3>
          <RadioGroup type="button" buttonSize="small" aria-label="显示范围" value={scope} onChange={event => { setScope(event.target.value as 'attention'|'all'); setOffset(0); setTrail([]); setSelected(null); }}>
            <Radio value="attention">待处理</Radio><Radio value="all">全部检查项</Radio>
          </RadioGroup></div>
        {onlyFile && <div><Text>当前文件：{task.files.find(row => row.file.id === onlyFile)?.file.original_filename ?? '文件不可用'}</Text> <Button size="small" theme="borderless" onClick={() => { setOnlyFile(undefined); setOffset(0); }}>显示所有文件</Button></div>}
        <Input aria-label="搜索本轮检查项" placeholder="搜索文件、条款或要求" showClear value={query} onChange={value => { setQuery(value); setOffset(0); setTrail([]); setSelected(null); }} />
        {!filtered.length && <Text type="tertiary">{q ? '没有符合筛选条件的检查项。' : scope === 'attention' ? '本轮没有待处理的检查项。' : '本轮没有检查项。'}</Text>}
        <ul className="review-rows">{page.map(entry => {
          const { row, check } = entry;
          return <li key={JSON.stringify([row.file.id, check.rule_item.id])}>
            <button className="review-select" type="button" data-file={row.file.id} data-clause={check.rule_item.id} aria-current={isSelected(entry, selected) || undefined}
              onClick={event => { activeButton.current = event.currentTarget; returnY.current = window.scrollY; setTrail([]); setSelected(identity(entry)); }}>
              <span className="review-filename">{row.file.original_filename} · {check.rule_item.id}</span>
              <span className="review-label">{check.rule_item.rule_to_check}</span>
              <Space spacing={4} wrap><Tag size="small" color={bucketColor(check.outcome)}>{bucketLabel(check.outcome)}</Tag>
                {openFacts(facts, check).length > 0 && <Tag size="small">待确认事实</Tag>}
                {check.confirmation && <Tag size="small">依据确认的事实</Tag>}
                {check.objected ? <Tag size="small">复核有异议</Tag> : reviewOf(check) && <Tag size="small">已复核</Tag>}
              </Space>
            </button>
          </li>;
        })}</ul>
        <PageButtons offset={first} count={page.length} more={first + PAGE < filtered.length}
          previous={() => setOffset(Math.max(0, first - PAGE))} next={() => setOffset(first + PAGE)} />
      </section>
      <section className="detail" aria-label="选中的检查项">
        {selected ? <>
          <h3 className="detail-title" tabIndex={-1} ref={detailHeading}>检查项详情</h3>
          {current && exact ? <>
            <div className="detail-actions">
              {onExpand && <Button size="small" onClick={() => onExpand(exact)}>展开复核</Button>}
              <HostLink href={taskLink(task.id, exact)}>在 PPAP 网页查看</HostLink>
            </div>
            <Issue key={JSON.stringify([task.round_id, selected.fileId, selected.clauseId])} task={task} row={current.row} check={current.check}
              position={current.row.audit!.checks.indexOf(current.check) + 1} stale={stale} facts={facts} reviewDrafts={reviewDrafts} onBack={back} backLabel={trail.length ? '返回原检查项' : undefined} onChanged={onChanged} onOpenClause={openPrerequisite} />
          </> : <>
            <Banner type="warning" closeIcon={null} description="该文件或条款不在当前可读的冻结结果中，没有打开其他检查项。" />
            <Button onClick={back}>{trail.length ? '返回原检查项' : '返回问题列表'}</Button>
          </>}
        </> : <Text type="tertiary" className="placeholder">选择一项，对照原件核对并记录复核。</Text>}
      </section>
    </div>
  </section>;
}
