// The round's items as PPAP wrote them into 「PPAP 审核意见」, one group per file so the supplier fixes one file at a time.
// Pure display of GET …/items: the text is the record's, drawn as plain text; numbers are the record's k-n.
import { Collapse, List, Table, Typography } from '@douyinfe/semi-ui';
import { type ItemGroup, type ShownRow, shownRows } from './status';

const { Text, Paragraph } = Typography;

type Row = ShownRow & { group: string };

// Place, what the original shows and what is needed share what these leave, evenly: at the narrowest table each has
// about 190, room for a sheet's name and its first cells on the three lines a place shows. A number such as 「1-156」
// needs 72 with Semi's cell padding (16 each side).
const NUMBER = 72;
const BASIS = 136;
// The table is never narrower than this: a narrower control scrolls it sideways (style.css keeps it full width).
const TABLE = 780;
// A round this large starts with its groups closed, so their titles read as a contents list of the files.
const MANY_GROUPS = 8;
const MANY_ITEMS = 30;
const large = (groups: ItemGroup[]) => groups.length > MANY_GROUPS || groups.reduce((sum, group) => sum + group.count, 0) > MANY_ITEMS;

const more = (rows: number) => ({ rows, expandable: true, collapsible: true, expandText: '展开', collapseText: '收起' });

/** 「控制计划（CP-A100.xlsx）· 2 处」, the record's group title; a group with only pointers has no count. The group row
 * lays its parts out as flex items, which drop a leading space: the one after 「缺少的文件」 does not break. 「· 2 处」
 * wraps as one piece, never apart from its count. */
function Heading({ group }: { group: ItemGroup }) {
  if (group.kind === 'missing') return <><Text strong>缺少的文件</Text><Text type="tertiary" className="ppap-nowrap">{'\u00a0'}· {group.count} 份</Text></>;
  const name = group.file ? `${group.document}（${group.file}）` : group.document;
  return <>
    <Text strong>{name}</Text>
    {group.count > 0 && <Text type="tertiary" className="ppap-nowrap">{group.file ? '' : '\u00a0'}·{'\u00a0'}{group.count}{'\u00a0'}处</Text>}
    {group.field_name && <Text type="tertiary">{'\u00a0'}· 附件栏「{group.field_name}」</Text>}
  </>;
}

/** 「《控制计划》第 12 条」 never breaks inside 「第 12 条」. */
function Basis({ text }: { text: string }) {
  return <Text>{text.split(/(第 \d+ 条)/).map((part, index) => (index % 2 ? <span key={index} className="ppap-nowrap">{part}</span> : part))}</Text>;
}

// A group's 「另见」 are one row, one cell across the row; the other cells give way to it.
const across = { children: null, props: { colSpan: 0 } };
const text = (rows: number, key: 'location' | 'problem' | 'fix') => (_: unknown, row: Row) =>
  row.kind === 'see_also' ? across : <Paragraph style={{ margin: 0 }} ellipsis={more(rows)}>{row[key]}</Paragraph>;

/** The web table: grouped by file, a group's header opens and closes it. Its box scrolls when the round is longer than
 * the host lets the control be (style.css); the header stays at the top of the box. */
export function ItemTable({ groups, round, open }: { groups: ItemGroup[]; round: number; open: boolean }) {
  const byKey = new Map(groups.map(group => [group.key, group]));
  const rows: Row[] = groups.flatMap(group => shownRows(group).map(row => ({ ...row, group: group.key })));
  return <div className="ppap-items" role="group" aria-label={`第 ${round} 轮要改的地方`}>
    <Table<Row> size="small" pagination={false} dataSource={rows} scroll={{ x: TABLE }} sticky={{ top: 0 }}
      rowKey={(row?: Row) => (row?.kind === 'item' ? row.number : `${row?.group}:see`)}
      groupBy="group" clickGroupedRowToExpand defaultExpandAllGroupRows={open && !large(groups)}
      renderGroupSection={key => {
        const group = byKey.get(String(key));
        return group ? <Heading group={group} /> : null;
      }}
      columns={[
        {
          title: '编号', dataIndex: 'number', width: NUMBER,
          render: (_: unknown, row: Row) => (row.kind === 'see_also'
            ? { children: <Text type="tertiary">{row.line}</Text>, props: { colSpan: 5 } }
            : <Text className="ppap-nowrap">{row.number}</Text>),
        },
        { title: '位置', dataIndex: 'location', render: text(3, 'location') },
        { title: '原件上是什么', dataIndex: 'problem', render: text(4, 'problem') },
        { title: '要改成什么', dataIndex: 'fix', render: text(4, 'fix') },
        {
          title: '依据', dataIndex: 'basis', width: BASIS,
          render: (_: unknown, row: Row) => (row.kind === 'see_also' ? across : <Basis text={row.basis} />),
        },
      ]} />
  </div>;
}

const listed = (row: ShownRow) => <List.Item main={row.kind === 'see_also'
  ? <Text type="tertiary">{row.line}</Text>
  : <div className="ppap-item">
    {/* A place can list hundreds of cells: long text opens in place, as in the web table. */}
    {/* The colon is a suffix, which an ellipsis never cuts: a cut place still ends before the problem starts. */}
    {row.location && <Paragraph style={{ margin: 0 }} ellipsis={{ ...more(3), suffix: '：' }}>{`${row.number}）${row.location}`}</Paragraph>}
    <Paragraph style={{ margin: 0 }} ellipsis={more(4)}>{row.location ? row.problem : `${row.number}）${row.problem}`}</Paragraph>
    <Paragraph type="tertiary" style={{ margin: 0 }} ellipsis={more(4)}>{row.fix}</Paragraph>
  </div>} />;

/** The phone's page: the same groups as a list. Each item's number and place, what the original shows and
 * what is needed are three paragraphs that open on their own, so a long place never hides what is wrong. As in the web
 * table, groups start open only when the state shows the items open and the round is not large; otherwise they start
 * closed, their titles a contents list, and a title opens its group. */
export function ItemList({ groups, round, open }: { groups: ItemGroup[]; round: number; open: boolean }) {
  return <div className="ppap-item-list" aria-label={`第 ${round} 轮要改的地方`} role="group">
    {open && !large(groups)
      ? groups.map(group => <List key={group.key} size="small" split header={<Heading group={group} />} dataSource={shownRows(group)} renderItem={listed} />)
      : <Collapse>
        {groups.map(group => <Collapse.Panel key={group.key} itemKey={group.key} header={<span><Heading group={group} /></span>}>
          <List size="small" split dataSource={shownRows(group)} renderItem={listed} />
        </Collapse.Panel>)}
      </Collapse>}
  </div>;
}
