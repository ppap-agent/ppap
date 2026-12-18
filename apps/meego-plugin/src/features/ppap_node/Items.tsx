import { IconArrowUp } from '@douyinfe/semi-icons';
import { Button, Spin, Typography } from '@douyinfe/semi-ui';
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { request } from '../../hosted/client';
import { evidenceUnavailable, lostAccess, PpapError, say } from '../../shared/ppap';
import { Head, useReadingHeight, type Face, type OpenChecks } from './Frame';
import { takeCheckTarget } from './Reader';
import { SavedFiles, type FilePage, type Files } from './NodeInfo';
import { checkLabels, fileLinks, groupId, groupRows, type Destination, type ItemGroup, type RoundItems, type Opinion, type View } from './status';
import './items.css';

const { Text } = Typography;

const large = (groups: ItemGroup[]) => groups.length > 5 || groups.reduce((sum, group) => sum + group.count, 0) > 30;
const fileTitle = (group: ItemGroup) => group.kind === 'missing' ? '缺少的文件' : group.file || group.document;

function destinations(groups: ItemGroup[], checks: ItemGroup[], hasChecks: boolean) {
  const anchors: Partial<Record<Destination, string>> = {};
  if (groups.length) anchors.fixes = 'ppap-fixes';
  const missing = groups.findIndex(group => group.kind === 'missing');
  if (missing !== -1) anchors.missing = groupId(groups[missing], missing);
  if (hasChecks) {
    // Older sheets and handwritten notes have no per-row classification.
    anchors.checks = 'ppap-checks';
    checks.forEach((group, index) => {
      groupRows(group).items.forEach((row, i) => {
        if (row.kind === 'check' && row.category) anchors[row.category] ??= `${groupId(group, index)}-row-${i}`;
      });
    });
    anchors.customer ??= anchors.checks;
    anchors.rule ??= anchors.checks;
    anchors.technical ??= anchors.checks;
  }
  return anchors;
}

const amount = (group: ItemGroup) => `${group.count} ${group.kind === 'missing' ? '份' : group.kind === 'check' ? '项' : '处'}`;

function Heading({ group }: { group: ItemGroup }) {
  const title = fileTitle(group);
  const category = group.document;
  const showCategory = category && category !== group.field_name && title !== category && !title.startsWith(`${category}.`);
  return <span className="ppap-file">
    <span className="ppap-file-name">
      <strong>{title}</strong>
      {showCategory && <span className="ppap-file-meta">{category}</span>}
      {group.field_name && <span className="ppap-file-meta">附件栏「{group.field_name}」</span>}
    </span>
    {group.count > 0 && <span className="ppap-count">{amount(group)}</span>}
  </span>;
}

function Entry({ row, id, origin }: { row: Opinion; id: string; origin?: string }) {
  return <li className="ppap-item">
    <div className="ppap-location">
      <span className="ppap-number" id={id} tabIndex={-1}>{row.number}</span>
      {row.kind === 'check' && row.category && <strong className={row.category === 'technical' ? 'ppap-technical' : undefined}>
        {checkLabels[row.category]}
      </strong>}
      {origin && <a href={`#${origin}`}>返回引用处</a>}
    </div>
    <dl className="ppap-opinion">
      {row.kind === 'check' ? <><dt>核对内容</dt><dd className="ppap-check-text">{row.check}</dd></> : <>
        {row.fix && <><dt>整改要求</dt><dd className="ppap-fix">{row.fix}</dd></>}
        {row.problem && <><dt>问题</dt><dd>{row.problem}</dd></>}
      </>}
      {row.location && <><dt>位置</dt><dd className="ppap-basis">{row.location}</dd></>}
      {row.kind === 'item' && row.basis && <><dt>依据</dt><dd className="ppap-basis">{row.basis}</dd></>}
    </dl>
  </li>;
}

function ItemList({ groups, round, directory, showSource }: {
  groups: ItemGroup[]; round: number; directory?: string; showSource?: (page: FilePage) => void;
}) {
  const [jump, setJump] = useState<{ from: string; to: string }>();
  const title = groups[0].kind === 'check' ? '核对项' : '要改的地方';
  const files = groups.map((group, i) => ({ group, id: groupId(group, i), ...groupRows(group) }));
  const targets = new Map(files.map(({ group, id, items }) => [
    group.key, new Map(items.map((row, i) => [row.number, `${id}-row-${i}`])),
  ]));
  return <div className="ppap-item-list" aria-label={`第 ${round} 轮${title}`} role="group">
    {files.map(({ group, id, items, references }) => <div className="ppap-file-group" key={group.key}>
      <h4 id={id} tabIndex={-1}>
        <Heading group={group} />
        {directory && <a href={directory} aria-label="返回文件目录" onClick={event => {
          if (showSource && group.source_key) {
            event.preventDefault();
            showSource({ source: group.source_key, link: 'source-' + id });
          }
        }}><IconArrowUp /></a>}
      </h4>
      <ul className="ppap-entries">
        {items.map((row, i) => {
          const rowId = `${id}-row-${i}`;
          return <Entry row={row} key={row.number} id={rowId} origin={jump?.to === rowId ? jump.from : undefined} />;
        })}
        {Array.from(references, ([key, { numbers, document }], i) =>
          <li className="ppap-related" key={key}>另见 {numbers.map((number, j) => {
            const to = targets.get(key)?.get(number);
            const from = `${id}-ref-${i}-${j}`;
            return <span key={number}>{j > 0 && '、'}{to
              ? <a id={from} href={`#${to}`} onClick={() => setJump({ from, to })}>{number}</a>
              : number}</span>;
          })}（{document}）</li>)}
      </ul>
    </div>)}
  </div>;
}

type Details = Pick<Face, 'at' | 'revision' | 'summary' | 'behind' | 'onRefused'> & {
  shown: View; children?: ReactNode; files?: Files; refresh?: ReactNode; openChecks?: OpenChecks;
};
type Read = 'reading' | 'failed' | { items: RoundItems; checksRevision: number };

// Keep the same file or opinion in view across a reread or reflow, until the reader moves on.
function useReadingPosition(refreshing: boolean, read: Read) {
  const { ref, minHeight } = useReadingHeight<HTMLDivElement>(refreshing);
  const mark = useRef<{ id: string; label: string | null }>();
  useLayoutEffect(() => {
    const node = ref.current;
    if (!node) return;
    const cancel = () => { mark.current = undefined; };
    const events = ['keydown', 'pointerdown', 'wheel', 'touchstart'];
    events.forEach(event => document.addEventListener(event, cancel, { passive: true }));
    const stop = () => events.forEach(event => document.removeEventListener(event, cancel));
    if (refreshing) return stop;
    const measure = (heading: Element) => {
      const height = Math.ceil(heading.getBoundingClientRect().height);
      heading.classList.toggle('ppap-tall', height > 176);
      heading.parentElement?.style.setProperty('--ppap-heading-height', height > 176 ? '0px' : height + 'px');
    };
    const observer = new ResizeObserver(entries => {
      for (const { target } of entries) if (target !== node) measure(target);
      const active = document.activeElement;
      if (active && node.contains(active) && active.id === mark.current?.id) active.scrollIntoView();
    });
    observer.observe(node);
    node.querySelectorAll('h4').forEach(heading => {
      measure(heading);
      observer.observe(heading);
    });
    const saved = mark.current;
    const target = saved && document.getElementById(saved.id);
    if (target && node.contains(target) && target.textContent === saved.label && document.activeElement === document.body && document.hasFocus()) {
      target.focus({ preventScroll: true });
      target.scrollIntoView();
    }
    return () => { stop(); observer.disconnect(); };
  }, [ref, refreshing, read]);
  return { ref, minHeight, remember: (target: HTMLElement) => {
    mark.current = target.matches('h4, .ppap-number, .ppap-related a') ? { id: target.id, label: target.textContent } : undefined;
  } };
}

function RoundDetails({ round, revision, summary, onRefused, at, shown, behind, children, files, refresh, openChecks }: Details & { round?: string | null }) {
  const [read, setRead] = useState<Read>('reading');
  const [page, setPage] = useState<FilePage>(1);
  const [retries, setRetries] = useState(0);
  const hasFixes = (summary.round?.supplier_items ?? 0) > 0;
  const waiting = summary.writeback === 'pending';
  const task = at === 'control';
  const checksRevision = !task && summary.pending ? revision : 0;

  useEffect(() => {
    if (!round) return;
    // A refresh must establish the current round before retrying its details, even for the same round.
    if (behind) {
      if (behind === 'failed' || task) setRead('reading');
      return;
    }
    let live = true;
    setRead(previous => typeof previous === 'string' ? 'reading' : previous);
    request('items', round).then(items => {
      if (!live) return;
      if (items.state === 'unavailable') {
        onRefused('当前账号无法核对历史意见所依据的全部资料。', true);
        return;
      }
      if (items.state === 'shown' && items.round?.id === round && (!hasFixes || items.groups.length)) setRead({ items, checksRevision });
      else onRefused('无法确认本轮审核明细。', true);
    }).catch(error => {
      if (!live) return;
      if (lostAccess(error) || (error instanceof PpapError && error.status === 403)) onRefused(say(error), evidenceUnavailable(error));
      else if (error instanceof PpapError && error.status === 409) onRefused('无法确认本轮审核明细。', true);
      else setRead('failed');
    });
    return () => { live = false; };
  }, [round, behind, retries, onRefused, hasFixes, checksRevision, task]);

  const outside = behind ? undefined : summary.unaudited_fields;
  const data = typeof read === 'string' ? null : read;
  const refreshing = !!data && (behind === 'changing' || data.checksRevision !== checksRevision);
  const { groups = [], checks_state, checks, check_groups } = behind || refreshing ? {} : data?.items ?? {};
  const structured = !task && checks_state === 'shown' ? check_groups ?? [] : [];
  const native = !task && checks_state === 'native' && checks;
  const hasChecks = !!(structured.length || native);
  const hasOpinions = groups.length > 0;
  const { ref: area, minHeight, remember } = useReadingPosition(refreshing, read);
  const targets = destinations(groups, structured, hasChecks);
  const missingChecks = !behind && !refreshing && !!data && !!summary.pending && !hasChecks;
  const unclassified = (!!summary.customer_pending && targets.customer === targets.checks)
    || (!!summary.rule_pending && targets.rule === targets.checks)
    || (!!summary.technical_pending && targets.technical === targets.checks);
  useLayoutEffect(() => {
    if (at !== 'reader' || !round || behind || refreshing || !data) return;
    const target = takeCheckTarget(summary);
    if (!target) return;
    // Use the same native fragment as an in-page link. The position stays
    // marked even when the host focuses its own close button.
    location.replace('#' + (targets[target] ?? 'ppap-checks'));
  }, [at, round, behind, refreshing, data, summary, targets]);
  const long = large(groups.concat(structured));
  const indexed = !files && long && groups.length + structured.length > 1;
  const links = fileLinks(groups, structured);
  const directory = indexed ? '#ppap-contents' : files && links.size ? '#ppap-sources' : undefined;
  const list = (section: ItemGroup[]) => data?.items.round && <ItemList groups={section} round={data.items.round.number}
    directory={directory} showSource={files && setPage} />;
  const back = (long || (hasChecks && hasOpinions)) &&
    <a href="#ppap-summary">返回摘要</a>;
  const content = <>
    <Head shown={task ? { ...shown, ratings: undefined } : shown} standard={summary.standard} behind={behind} refresh={refresh} targets={targets} openChecks={openChecks}>
      {children}
    </Head>
    {task && !behind && shown.showItems && !!summary.pending && !openChecks &&
      <span className="ppap-muted">当前无法打开全屏，请在工作项的「PPAP 审核」页签查看核对项。</span>}
    {files && <SavedFiles {...files} links={links} page={page} setPage={setPage} />}
    {(round || !!outside?.length) && <div className="ppap-items-area" ref={area} onFocus={event => remember(event.target)}
        style={refreshing ? { minHeight, alignContent: 'start' } : undefined}>
        {!!outside?.length && <section className="ppap-excluded" aria-label="未纳入审核的附件">
          <h3>未纳入审核的附件</h3>
          <ul className="ppap-outside">
            {outside.map(({ name, count }, index) => <li key={index}><span>{name}</span><span className="ppap-count">{count} 份</span></li>)}
          </ul>
          <span>{summary.block?.code === 'audit_fields_unavailable' ? '这些附件不影响送审。' : '不影响送审，无需删除。'}</span>
        </section>}
        {!behind && round && read === 'reading' && <div role="status" aria-label="读取审核明细"><Spin size="small" /></div>}
        {!behind && read === 'failed' && <div className="ppap-retry" role="alert">
          <Text type="secondary">暂时无法读取审核明细。</Text>
          <Button type="tertiary" size="small" onClick={() => setRetries(value => value + 1)}>重试</Button>
        </div>}
        {indexed && <nav id="ppap-contents" aria-label="文件目录" tabIndex={-1}>
          {[groups, structured].map((files, kind) => files.length > 0 && <div key={kind}>
            <strong>{!groups.length || !structured.length ? '文件目录' : kind === 0 ? '整改意见' : '核对项'}</strong>
            <ul>{files.map((group, index) => <li key={group.key}>
              <a href={`#${groupId(group, index)}`}>
                {fileTitle(group)}
                {files.some(other => other !== group && fileTitle(other) === fileTitle(group)) && <span> · {group.field_name || group.document}（第 {index + 1} 组）</span>}
                {group.count > 0 && <span className="ppap-index-count"> · {amount(group)}</span>}
              </a>
            </li>)}</ul>
          </div>)}
        </nav>}
        {hasOpinions && <section aria-label="整改意见">
          <div className="ppap-section-title">
            <h3 id="ppap-fixes" tabIndex={-1}>整改意见</h3>
            {task && !summary.work_item?.ended && <span className="ppap-muted">在对应附件栏更新资料，保存后重新送审。</span>}
            {back}
          </div>
          {list(groups)}
        </section>}
        {!task && (hasChecks || (refreshing && !!summary.pending) || missingChecks || (!waiting && checks_state === 'unavailable')) &&
          <section aria-label="PPAP 核对项">
          <div className="ppap-section-title"><h3 id="ppap-checks" tabIndex={-1}>核对项</h3>{back}</div>
          {at === 'reader' && hasChecks && (native || unclassified) &&
            <span className="ppap-muted">无法按类别定位，请查看下方原文。</span>}
          {refreshing ? <div role="status" aria-label="读取核对项"><Spin size="small" /></div>
            : structured.length ? list(structured) : native ? <div className="ppap-native-note">{native}</div>
            : waiting ? <Text type="secondary">核对项正在写入，请稍后重新查看。</Text>
            : <Text type="secondary">当前无法查看核对项。{at === 'reader' && '请关闭全屏后重新打开。如仍不可见，请联系空间管理员核对字段和权限。'}</Text>}
        </section>}
        {long && <div className="ppap-section-end">
          {directory && <a href={directory}>返回文件目录</a>}
          {back}
        </div>}
    </div>}
  </>;
  return round && (task || at === 'tab') ? <div className="ppap-scroll">{content}</div> : content;
}

export function AuditDetails(props: Details) {
  const { shown, summary } = props;
  const needsItems = props.at !== 'control' || summary.round?.supplier_items !== 0;
  const round = needsItems && shown.showItems && !summary.evidence_limited && !summary.checking_materials ? summary.items_round : null;
  return <RoundDetails key={round ?? summary.submission_basis} {...props} round={round} />;
}
