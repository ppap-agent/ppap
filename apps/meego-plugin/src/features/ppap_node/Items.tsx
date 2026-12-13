import { Button, Collapse, List, Spin, Typography } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { itemPath, type Item } from '../../shared/host';
import { call, evidenceUnavailable, lostAccess, PpapError, say } from '../../shared/ppap';
import { filesChanged, shownRows, type ItemGroup, type Items, type RoundItems, type ShownRow, type Summary } from './status';

const { Text, Paragraph } = Typography;

// A round this large starts with its groups closed, so their titles read as a contents list of the files.
const MANY_GROUPS = 8;
const MANY_ITEMS = 30;
const large = (groups: ItemGroup[]) => groups.length > MANY_GROUPS || groups.reduce((sum, group) => sum + group.count, 0) > MANY_ITEMS;

function Heading({ group }: { group: ItemGroup }) {
  if (group.kind === 'missing') return <><Text strong>缺少的文件</Text><Text type="tertiary" className="ppap-nowrap">{'\u00a0'}· {group.count} 份</Text></>;
  const name = group.file ? `${group.document}（${group.file}）` : group.document;
  return <span>
    <Text strong>{name}</Text>
    {group.count > 0 && <Text type="tertiary" className="ppap-nowrap">{group.file ? '' : '\u00a0'}·{'\u00a0'}{group.count}{'\u00a0'}处</Text>}
    {group.field_name && <Text type="tertiary">{'\u00a0'}· 附件栏「{group.field_name}」</Text>}
  </span>;
}

function listed(row: ShownRow) {
  if (row.kind === 'see_also') return <List.Item main={<Text type="tertiary">{row.line}</Text>} />;
  return <List.Item main={<div className="ppap-item">
    <div className="ppap-source">
      <Text type="secondary" className="ppap-nowrap">{row.number}</Text>
      {row.location && <Paragraph type="secondary">{row.location}</Paragraph>}
    </div>
    {row.problem && <Text>{row.problem}</Text>}
    {row.fix && <Text strong>{row.fix}</Text>}
    {row.basis && <Text type="tertiary" size="small">{row.basis}</Text>}
  </div>} />;
}

/** Same file, location, instructions and basis in either host. The node keeps the original attachment in reach. */
function ItemList({ groups, round, open }: { groups: ItemGroup[]; round: number; open: boolean }) {
  return <div className="ppap-item-list" aria-label={`第 ${round} 轮要改的地方`} role="group">
    <Collapse defaultActiveKey={open && !large(groups) ? groups.map(group => group.key) : []}>
      {groups.map(group => <Collapse.Panel key={group.key} itemKey={group.key} header={<Heading group={group} />}>
        <List size="small" split dataSource={shownRows(group)} renderItem={listed} />
      </Collapse.Panel>)}
    </Collapse>
  </div>;
}

type Refuse = (text: string, retry?: boolean) => void;
type Read = { round: string; state: 'reading' | 'failed' | 'read'; items: RoundItems | null };

function RoundDetails({ where, round, expanded, recorded, onRefused }: {
  where: string; round: string; expanded: boolean; recorded: boolean; onRefused: Refuse;
}) {
  const [read, setRead] = useState<Read | null>(null);
  const [retries, setRetries] = useState(0);
  const kept = useRef(new Map<string, RoundItems>());

  useEffect(() => {
    const known = kept.current.get(round);
    if (known) {
      setRead({ round, state: 'read', items: known });
      return;
    }
    let live = true;
    setRead({ round, state: 'reading', items: null });
    call<RoundItems>(`${where}/items`).then(items => {
      if (!live) return;
      if (items.state === 'unavailable') {
        onRefused('当前账号无法核对历史意见所依据的全部资料。', true);
        return;
      }
      // The response can be newer than the summary. Only draw the round the summary names.
      const same = items.state === 'shown' && items.round?.id === round;
      if (same) kept.current.set(round, items);
      setRead({ round, state: 'read', items: same ? items : null });
    }).catch(error => {
      if (!live) return;
      if (lostAccess(error) || (error instanceof PpapError && error.status === 403)) onRefused(say(error), evidenceUnavailable(error));
      else setRead({ round, state: 'failed', items: null });
    });
    return () => { live = false; };
  }, [round, retries, where, onRefused]);

  if (!read || read.round !== round || read.state === 'reading') return <Spin size="small" />;
  if (read.state === 'failed') return <div className="ppap-items-failed">
    <Text type="tertiary">{recorded ? '条目暂时读不到，全文见详情页「PPAP 审核意见」。' : '条目暂时读不到。'}</Text>
    <Button type="tertiary" size="small" onClick={() => setRetries(value => value + 1)}>重试</Button>
  </div>;
  const result = read.items;
  if (!result?.round || !result.groups.length) return null;
  return <>
    {!expanded && <Text type="tertiary" size="small">以下是第 {result.round.number} 轮的意见</Text>}
    <ItemList key={`${round}:${expanded}`} groups={result.groups} round={result.round.number} open={expanded} />
  </>;
}

export function AuditDetails({ item, summary, items, onRefused }: { item: Item; summary: Summary; items: Items; onRefused: Refuse }) {
  if (summary.evidence_limited || summary.checking_materials) return null;
  const { audit_only, review } = summary;
  const changed = filesChanged(summary);
  const outside = summary.voided ? undefined : summary.unaudited_fields;
  const current = !changed && !summary.voided && (!audit_only || (summary.audit_conclusion && summary.submission?.state !== 'blocked'));
  const checks = current && summary.checks;
  const missingChecks = current && (audit_only || review?.here) && (summary.pending ?? 0) > 0 && !checks;
  const opinion = !audit_only && !summary.voided && (!changed || review?.state === 'done') ? review : null;
  const round = items === 'collapsed' || items === 'expanded' ? summary.items_round : null;
  const outsideTitle = audit_only ? '未纳入审核的附件' : '未纳入预审的附件';

  if (!round && items !== 'record' && !outside?.length && !checks && !missingChecks && !opinion?.conclusion && !opinion?.opinion) return null;
  return <div className="ppap-items-area">
    {items === 'record' && <Text type="tertiary">这一轮的条目见「PPAP 审核意见」。</Text>}
    {round && <RoundDetails where={itemPath(item)} round={round} expanded={items === 'expanded'} recorded={summary.writeback === 'done'} onRefused={onRefused} />}
    {(checks || missingChecks) && <section aria-label="PPAP 核对项">
      {audit_only && <strong>核对项</strong>}
      <p className="ppap-native-note">{checks || (audit_only ? '暂未读到核对项，请刷新。' : '未读到 PPAP 核对项，请刷新或在飞书核对查看权限。')}</p>
    </section>}
    {!!outside?.length && <section aria-label={outsideTitle}>
      <strong>{outsideTitle}</strong>
      {outside.map(({ name, count }, index) => <p key={index} className="ppap-native-note">{name} · {count} 份</p>)}
    </section>}
    {(opinion?.conclusion || opinion?.opinion) && <section aria-label="我的飞书评审意见">
      <strong>我的评审意见</strong>
      {opinion.conclusion && <p className="ppap-native-note">{opinion.conclusion}</p>}
      {opinion.opinion && <p className="ppap-native-note">{opinion.opinion}</p>}
    </section>}
  </div>;
}
