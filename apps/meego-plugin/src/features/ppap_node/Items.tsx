import { IconArrowUp } from '@douyinfe/semi-icons';
import { Button, Spin, Typography } from '@douyinfe/semi-ui';
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { request } from '../../hosted/client';
import { evidenceUnavailable, lostAccess, PpapError, say } from '../../shared/ppap';
import { Head, type Face } from './Frame';
import { groupRows, type ItemGroup, type RoundItems, type Opinion, type View } from './status';
import './items.css';

const { Text } = Typography;

const large = (groups: ItemGroup[]) => groups.length > 5 || groups.reduce((sum, group) => sum + group.count, 0) > 30;
const fileTitle = (group: ItemGroup) => group.kind === 'missing' ? '缺少的文件' : group.file || group.document;
const groupId = (group: ItemGroup, index: number) => (group.kind === 'check' ? 'checks-' : 'fixes-') + index;

function Heading({ group }: { group: ItemGroup }) {
  const unit = group.kind === 'missing' ? '份' : group.kind === 'check' ? '项' : '处';
  const title = fileTitle(group);
  const category = group.document;
  const showCategory = category && category !== group.field_name && title !== category && !title.startsWith(`${category}.`);
  return <span className="ppap-file">
    <span className="ppap-file-name">
      <strong>{title}</strong>
      {showCategory && <span className="ppap-file-meta">{category}</span>}
      {group.field_name && <span className="ppap-file-meta">附件栏「{group.field_name}」</span>}
    </span>
    {group.count > 0 && <span className="ppap-count">{group.count} {unit}</span>}
  </span>;
}

function Entry({ row, id, origin }: { row: Opinion; id: string; origin?: string }) {
  return <li className="ppap-item">
    <div className="ppap-location">
      <span className="ppap-number" id={id} tabIndex={-1}>{row.number}</span>
      {row.location && <span>{row.location}</span>}
      {origin && <a href={`#${origin}`}>返回引用处</a>}
    </div>
    {row.kind === 'check' ? <div className="ppap-check-text">{row.check}</div> : <dl className="ppap-opinion">
      {row.problem && <><dt>问题</dt><dd>{row.problem}</dd></>}
      {row.fix && <><dt>整改要求</dt><dd className="ppap-fix">{row.fix}</dd></>}
      {row.basis && <><dt>依据</dt><dd className="ppap-basis">{row.basis}</dd></>}
    </dl>}
  </li>;
}

function ItemList({ groups, round, indexed }: { groups: ItemGroup[]; round: number; indexed: boolean }) {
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
        {indexed && <a href="#ppap-contents" aria-label="返回文件目录"><IconArrowUp /></a>}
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
  shown: View; children?: ReactNode;
};
type Read = 'reading' | 'failed' | { items: RoundItems; checksRevision: number };

function RoundDetails({ round, revision, summary, onRefused, at, shown, behind, children }: Details & { round?: string | null }) {
  const [read, setRead] = useState<Read>('reading');
  const [retries, setRetries] = useState(0);
  const hasFixes = (summary.round?.supplier_items ?? 0) > 0;
  const waiting = summary.writeback === 'pending';
  const checksRevision = summary.pending ? revision : 0;

  useEffect(() => {
    if (!round) return;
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
  }, [round, retries, onRefused, hasFixes, checksRevision]);

  const outside = !behind && !summary.evidence_limited && !summary.checking_materials ? summary.unaudited_fields : undefined;
  const data = typeof read === 'string' ? null : read;
  const refreshing = !!data && (behind === 'changing' || data.checksRevision !== checksRevision);
  const { groups = [], checks_state, checks, check_groups } = data?.items ?? {};
  const structured = !behind && !refreshing && checks_state === 'shown' ? check_groups ?? [] : [];
  const native = !behind && !refreshing && checks_state === 'native' && checks;
  const hasChecks = !!(structured.length || native);
  const hasOpinions = groups.length > 0;
  // Keep the scroll range while replacing native text, without leaving stale text in the document.
  const area = useRef<HTMLDivElement>(null);
  const height = useRef(0);
  useLayoutEffect(() => {
    const node = area.current;
    if (!node || refreshing) return;
    const observer = new ResizeObserver(() => { height.current = node.offsetHeight; });
    observer.observe(node);
    return () => observer.disconnect();
  }, [refreshing, round]);
  const reader = at === 'reader';
  const indexed = reader && groups.length + structured.length > 1 && large(groups.concat(structured));
  const titles = new Map<string, number>();
  if (indexed) {
    for (const group of [...groups, ...structured]) {
      const title = fileTitle(group);
      titles.set(title, (titles.get(title) ?? 0) + 1);
    }
  }
  const list = (files: ItemGroup[]) => data?.items.round && <ItemList groups={files} round={data.items.round.number} indexed={indexed} />;
  const back = (indexed || (hasChecks && hasOpinions) || large([...groups, ...structured])) &&
    <a href="#ppap-summary">返回摘要</a>;
  return <>
    <Head shown={shown} standard={summary.standard} behind={behind} targets={{ fixes: hasOpinions, checks: hasChecks }}>
      {children}
    </Head>
    {(round || !!outside?.length) && <div className="ppap-items-area" ref={area}
      style={refreshing ? { minHeight: height.current, alignContent: 'start' } : undefined}>
      {!!outside?.length && <section className="ppap-excluded" aria-label="未纳入审核的附件">
        <h3>未纳入审核的附件</h3>
        <ul className="ppap-outside">
          {outside.map(({ name, count }, index) => <li key={index}><span>{name}</span><span className="ppap-count">{count} 份</span></li>)}
        </ul>
        <span>{summary.block?.code === 'audit_fields_unavailable' ? '这些附件不影响送审。' : '不影响送审，无需删除。'}</span>
      </section>}
      {round && read === 'reading' && <div role="status" aria-label="读取审核明细"><Spin size="small" /></div>}
      {read === 'failed' && <div className="ppap-items-failed" role="alert">
        <Text type="secondary">暂时无法读取审核明细。</Text>
        <Button type="tertiary" size="small" onClick={() => setRetries(value => value + 1)}>重试</Button>
      </div>}
      {indexed && <nav id="ppap-contents" aria-label="文件目录" tabIndex={-1}>
        {[groups, structured].map((files, kind) => files.length > 0 && <div key={kind}>
          <strong>{!groups.length || !structured.length ? '文件目录' : kind === 0 ? '整改意见' : '核对项'}</strong>
          <ul>{files.map((group, index) => <li key={group.key}>
            <a href={`#${groupId(group, index)}`}>
              {fileTitle(group)}
              {(titles.get(fileTitle(group)) ?? 0) > 1 && <span> · {group.field_name || group.document}（第 {index + 1} 组）</span>}
            </a>
          </li>)}</ul>
        </div>)}
      </nav>}
      {hasOpinions && <section aria-label="整改意见">
        <div className="ppap-section-title"><h3 id="ppap-fixes" tabIndex={-1}>整改意见</h3>{back}</div>
        {list(groups)}
      </section>}
      {(hasChecks || (refreshing && !!summary.pending) || (!waiting && checks_state === 'unavailable')) &&
        <section aria-label="PPAP 核对项">
        <div className="ppap-section-title"><h3 id="ppap-checks" tabIndex={-1}>核对项</h3>{back}</div>
        {refreshing ? <div role="status" aria-label="读取核对项"><Spin size="small" /></div>
          : structured.length ? list(structured) : native ? <div className="ppap-native-note">{native}</div>
          : <Text type="secondary">当前无法查看核对项。</Text>}
      </section>}
    </div>}
  </>;
}

export function AuditDetails(props: Details) {
  const { shown, summary } = props;
  const round = shown.showItems && !summary.evidence_limited && !summary.checking_materials ? summary.items_round : null;
  return <RoundDetails key={round} {...props} round={round} />;
}
