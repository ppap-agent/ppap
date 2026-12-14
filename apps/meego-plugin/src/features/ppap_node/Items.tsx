import { Button, Collapse, Spin, Typography } from '@douyinfe/semi-ui';
import { useEffect, useState } from 'react';
import { itemPath, type Item } from '../../shared/host';
import { call, evidenceUnavailable, lostAccess, PpapError, say } from '../../shared/ppap';
import { shownRows, type ItemGroup, type RoundItems, type ShownRow, type Summary } from './status';

const { Text } = Typography;

// A round this large starts with its groups closed, so their titles read as a contents list of the files.
const MANY_GROUPS = 8;
const MANY_ITEMS = 30;
const large = (groups: ItemGroup[]) => groups.length > MANY_GROUPS || groups.reduce((sum, group) => sum + group.count, 0) > MANY_ITEMS;

function Heading({ group, compact = false }: { group: ItemGroup; compact?: boolean }) {
  const missing = group.kind === 'missing';
  const unit = missing ? '份' : group.kind === 'check' ? '项' : '处';
  const title = missing ? '缺少的文件' : group.file || group.document;
  const category = group.document;
  const showCategory = category && category !== group.field_name && title !== category && !title.startsWith(`${category}.`);
  return <span className="ppap-file">
    <span className="ppap-file-name">
      <strong>{title}</strong>
      {showCategory && <span className="ppap-file-meta">{category}</span>}
      {group.field_name && <span className="ppap-file-meta">附件栏「{group.field_name}」</span>}
    </span>
    {!compact && group.count > 0 && <span className="ppap-count">{group.count} {unit}</span>}
  </span>;
}

function Entry({ row, file }: { row: ShownRow; file?: ItemGroup }) {
  if (row.kind === 'see_also') return <li className="ppap-related">{row.line}</li>;
  return <li className="ppap-item">
    <div className="ppap-source">
      {file && <Heading group={file} compact />}
      <span className="ppap-location">
        <span className="ppap-number">{row.number}</span>
        {row.location && <span>{row.location}</span>}
      </span>
    </div>
    {row.kind === 'check' ? <div className="ppap-check-text">{row.check}</div> : <dl className="ppap-opinion">
      {row.problem && <><dt>问题</dt><dd>{row.problem}</dd></>}
      {row.fix && <><dt>整改要求</dt><dd className="ppap-fix">{row.fix}</dd></>}
      {row.basis && <><dt>依据</dt><dd className="ppap-basis">{row.basis}</dd></>}
    </dl>}
  </li>;
}

/** The original attachments stay in the native work-item form. */
function ItemList({ groups, round }: { groups: ItemGroup[]; round: number }) {
  const first = groups[0];
  const single = groups.length === 1 && first.rows.length === 1 ? first.rows[0] : null;
  const entries = (group: ItemGroup) => <ul className="ppap-entries">
    {shownRows(group).map((row, index) => <Entry row={row} key={index} />)}
  </ul>;
  return <div className="ppap-item-list" aria-label={`第 ${round} 轮${groups[0]?.kind === 'check' ? '核对项' : '要改的地方'}`} role="group">
    {single && single.kind !== 'see_also' ? <ul className="ppap-single">
      <Entry row={single} file={first} />
    </ul> : groups.length === 1 ? <>
      <Heading group={first} />
      {entries(first)}
    </> : <Collapse defaultActiveKey={!large(groups) ? groups.map(group => group.key) : []}>
      {groups.map(group => <Collapse.Panel key={group.key} itemKey={group.key} header={<Heading group={group} />}>
        {entries(group)}
      </Collapse.Panel>)}
    </Collapse>}
  </div>;
}

type Refuse = (text: string, retry?: boolean) => void;
type Read = 'reading' | 'failed' | 'stale' | RoundItems;

function RoundDetails({ where, round, summary, reviewing, reload, onRefused }: {
  where: string; round: string; summary: Summary; reviewing?: boolean; reload: () => Promise<void>; onRefused: Refuse;
}) {
  const [read, setRead] = useState<Read>('reading');
  const [retries, setRetries] = useState(0);
  const hasFixes = (summary.round?.supplier_items ?? 0) > 0;

  useEffect(() => {
    let live = true;
    setRead('reading');
    call<RoundItems>(where + '/items?round_id=' + encodeURIComponent(round)).then(items => {
      if (!live) return;
      if (items.state === 'unavailable') {
        onRefused('当前账号无法核对历史意见所依据的全部资料。', true);
        return;
      }
      if (items.state === 'shown' && items.round?.id === round && (!hasFixes || items.groups.length)) setRead(items);
      else setRead('stale');
    }).catch(error => {
      if (!live) return;
      if (lostAccess(error) || (error instanceof PpapError && error.status === 403)) onRefused(say(error), evidenceUnavailable(error));
      else setRead(error instanceof PpapError && error.status === 409 ? 'stale' : 'failed');
    });
    return () => { live = false; };
  }, [round, retries, where, onRefused, hasFixes]);

  if (read === 'reading') return <div role="status" aria-label="读取审核明细"><Spin size="small" /></div>;
  if (typeof read === 'string') return <div className="ppap-items-failed" role="alert">
    <Text type="secondary">{read === 'stale' ? '无法确认本轮审核明细。' : '暂时无法读取审核明细。'}</Text>
    <Button type="tertiary" size="small" onClick={async () => {
      if (read === 'stale') await reload();
      setRetries(value => value + 1);
    }}>{read === 'stale' ? '刷新' : '重试'}</Button>
  </div>;

  const { groups, checks_state, checks, check_groups } = read;
  const number = read.round!.number;
  const structured = checks_state === 'shown' && check_groups?.length ? check_groups : null;
  const native = checks_state === 'native' && checks;
  const waiting = summary.writeback === 'pending';
  const checkText = structured ? <ItemList groups={structured} round={number} />
    : native ? <div className="ppap-native-note">{native}</div> : null;
  return <>
    {groups.length > 0 && <section aria-label="整改意见">
      <h3>整改意见</h3>
      <ItemList groups={groups} round={number} />
    </section>}
    {(checkText || (!waiting && checks_state === 'unavailable')) && <section aria-label="PPAP 核对项">
      {reviewing && checkText ? <details>
        <summary>查看本轮核对项全文</summary>
        {checkText}
      </details> : <>
        {(!!groups.length || (structured && structured.length > 1)) && <h3>核对项</h3>}
        {checkText ?? <Text type="secondary">当前无法查看核对项。</Text>}
      </>}
    </section>}
  </>;
}

export function AuditDetails({ item, summary, showItems, reviewing, reload, onRefused }: {
  item: Item; summary: Summary; showItems: boolean; reviewing?: boolean; reload: () => Promise<void>; onRefused: Refuse;
}) {
  if (summary.evidence_limited || summary.checking_materials) return null;
  const outside = summary.unaudited_fields;
  const round = showItems ? summary.items_round : null;
  if (!round && !outside?.length) return null;
  // Native checks become readable only after writeback. Keep supplier-only groups open across polls.
  const waiting = (summary.pending ?? 0) > 0 && summary.writeback === 'pending';
  return <div className="ppap-items-area">
    {!!outside?.length && <section className="ppap-excluded" aria-label="未纳入审核的附件">
      <h3>未纳入审核的附件</h3>
      <ul className="ppap-outside">
        {outside.map(({ name, count }, index) => <li key={index}><span>{name}</span><span className="ppap-count">{count} 份</span></li>)}
      </ul>
    </section>}
    {round && <RoundDetails reviewing={reviewing} key={round + '/' + (summary.review_revision ?? 0) + '/' + waiting} where={itemPath(item)} round={round} summary={summary}
      reload={reload} onRefused={onRefused} />}
  </div>;
}
