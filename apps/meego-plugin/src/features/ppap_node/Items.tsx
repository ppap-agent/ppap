import { Button, Collapse, List, Spin, Typography } from '@douyinfe/semi-ui';
import { useEffect, useState } from 'react';
import { itemPath, type Item } from '../../shared/host';
import { call, evidenceUnavailable, lostAccess, PpapError, say } from '../../shared/ppap';
import { shownRows, type ItemGroup, type RoundItems, type ShownRow, type Summary } from './status';

const { Text, Paragraph } = Typography;

// A round this large starts with its groups closed, so their titles read as a contents list of the files.
const MANY_GROUPS = 8;
const MANY_ITEMS = 30;
const large = (groups: ItemGroup[]) => groups.length > MANY_GROUPS || groups.reduce((sum, group) => sum + group.count, 0) > MANY_ITEMS;

function Heading({ group }: { group: ItemGroup }) {
  if (group.kind === 'missing') return <><Text strong>缺少的文件</Text><Text type="tertiary" className="ppap-nowrap">{'\u00a0'}· {group.count} 份</Text></>;
  const name = !group.document ? group.file : group.file ? `${group.document}（${group.file}）` : group.document;
  return <span>
    <Text strong>{name}</Text>
    {group.count > 0 && <Text type="tertiary" className="ppap-nowrap">{group.file ? '' : '\u00a0'}·{'\u00a0'}{group.count}{'\u00a0'}{group.kind === 'check' ? '项' : '处'}</Text>}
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
    {row.kind === 'check' ? <Text>{row.check}</Text> : <>
      {row.problem && <Text>{row.problem}</Text>}
      {row.fix && <Text strong>{row.fix}</Text>}
      {row.basis && <Text type="tertiary" size="small">{row.basis}</Text>}
    </>}
  </div>} />;
}

/** The original attachments stay in the native work-item form. */
function ItemList({ groups, round }: { groups: ItemGroup[]; round: number }) {
  return <div className="ppap-item-list" aria-label={`第 ${round} 轮${groups[0]?.kind === 'check' ? '核对项' : '要改的地方'}`} role="group">
    <Collapse defaultActiveKey={!large(groups) ? groups.map(group => group.key) : []}>
      {groups.map(group => <Collapse.Panel key={group.key} itemKey={group.key} header={<Heading group={group} />}>
        <List size="small" split dataSource={shownRows(group)} renderItem={listed} />
      </Collapse.Panel>)}
    </Collapse>
  </div>;
}

type Refuse = (text: string, retry?: boolean) => void;
type Read =
  | { round: string; state: 'reading' | 'failed' | 'stale' }
  | { round: string; state: 'read'; groups: ItemGroup[]; number: number };

function RoundDetails({ where, round, recorded, reload, onRefused }: {
  where: string; round: string; recorded: boolean; reload: () => Promise<void>; onRefused: Refuse;
}) {
  const [read, setRead] = useState<Read | null>(null);
  const [retries, setRetries] = useState(0);

  useEffect(() => {
    let live = true;
    setRead({ round, state: 'reading' });
    call<RoundItems>(`${where}/items`).then(items => {
      if (!live) return;
      if (items.state === 'unavailable') {
        onRefused('当前账号无法核对历史意见所依据的全部资料。', true);
        return;
      }
      // The response can be newer than the summary. Only draw the round the summary names.
      if (items.state === 'shown' && items.round?.id === round && items.groups.length) {
        setRead({ round, state: 'read', groups: items.groups, number: items.round.number });
      } else {
        setRead({ round, state: 'stale' });
      }
    }).catch(error => {
      if (!live) return;
      if (lostAccess(error) || (error instanceof PpapError && error.status === 403)) onRefused(say(error), evidenceUnavailable(error));
      else setRead({ round, state: 'failed' });
    });
    return () => { live = false; };
  }, [round, retries, where, onRefused]);

  if (!read || read.round !== round || read.state === 'reading') return <Spin size="small" />;
  if (read.state === 'read') {
    return <ItemList key={round} groups={read.groups} round={read.number} />;
  }
  return <div className="ppap-items-failed">
    <Text type="tertiary">{read.state === 'failed' && recorded
      ? '条目暂时读不到。可在飞书查看已写入的「PPAP 审核意见」。' : '当前未读到整改明细。'}</Text>
    <Button type="tertiary" size="small" onClick={async () => {
      if (read.state === 'stale') await reload();
      setRetries(value => value + 1);
    }}>{read.state === 'stale' ? '刷新' : '重试'}</Button>
  </div>;
}

export function AuditDetails({ item, summary, current, showItems, reload, onRefused }: { item: Item; summary: Summary; current: boolean; showItems: boolean; reload: () => Promise<void>; onRefused: Refuse }) {
  if (summary.evidence_limited || summary.checking_materials) return null;
  const checks = current && summary.checks;
  const missingChecks = current && (summary.pending ?? 0) > 0 && !checks;
  const outside = summary.unaudited_fields;
  const round = showItems ? summary.items_round : null;

  if (!round && !outside?.length && !checks && !missingChecks) return null;
  return <div className="ppap-items-area">
    {round && <RoundDetails key={round} where={itemPath(item)} round={round} recorded={summary.writeback === 'done'} reload={reload} onRefused={onRefused} />}
    {(checks || missingChecks) && <section aria-label="PPAP 核对项">
      <strong>核对项</strong>
      {checks && summary.round && summary.check_groups?.length
        ? <ItemList key={summary.round.id} groups={summary.check_groups} round={summary.round.number} />
        : <p className="ppap-native-note">{checks || '当前未读到核对项，请刷新或在飞书核对查看权限。'}</p>}
    </section>}
    {!!outside?.length && <section aria-label="未纳入审核的附件">
      <strong>未纳入审核的附件</strong>
      {outside.map(({ name, count }, index) => <p key={index} className="ppap-native-note">{name} · {count} 份</p>)}
    </section>}
  </div>;
}
