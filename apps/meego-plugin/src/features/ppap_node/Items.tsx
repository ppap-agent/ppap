// The round's items as PPAP wrote them into 「PPAP 审核意见」, one group per file so the supplier fixes one file at a time.
// Pure display of GET …/items: the text is the record's, drawn as plain text; numbers are the record's k-n.
import { Collapse, List, Typography } from '@douyinfe/semi-ui';
import { type ItemGroup, type ShownRow, shownRows } from './status';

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
      {row.location && <Paragraph type="secondary" ellipsis={{ rows: 3, expandable: true, collapsible: true, expandText: '展开', collapseText: '收起' }}>{row.location}</Paragraph>}
    </div>
    {row.problem && <Text>{row.problem}</Text>}
    {row.fix && <Text strong>{row.fix}</Text>}
    {row.basis && <Text type="tertiary" size="small">{row.basis}</Text>}
  </div>} />;
}

/** Same file, location, instructions and basis in either host. The node keeps the original attachment in reach. */
export function ItemList({ groups, round, open }: { groups: ItemGroup[]; round: number; open: boolean }) {
  return <div className="ppap-item-list" aria-label={`第 ${round} 轮要改的地方`} role="group">
    <Collapse defaultActiveKey={open && !large(groups) ? groups.map(group => group.key) : []}>
      {groups.map(group => <Collapse.Panel key={group.key} itemKey={group.key} header={<Heading group={group} />}>
        <List size="small" split dataSource={shownRows(group)} renderItem={listed} />
      </Collapse.Panel>)}
    </Collapse>
  </div>;
}
