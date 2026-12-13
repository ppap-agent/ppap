// What the two views of 「PPAP 预审」 share: the control's box in a node form or on a phone's page, and its first line.
import { Spin, Tag, Typography } from '@douyinfe/semi-ui';
import type { ComponentProps, ReactNode } from 'react';
import type { Item } from '../../shared/host';
import type { Summary, Tone, View } from './status';

const { Text } = Typography;

/** web: the node form on a computer. full: the whole page a phone opens from the host's 「查看详情」. */
export type Layout = 'web' | 'full';
/** What the entry hands each face: where it is, the server's latest summary, and how to read it again. */
export type Face = {
  at: Layout;
  item: Item;
  /** The node the control sits in, as the host names it; empty outside a node form. */
  node: string;
  summary: Summary;
  /** The summary could not be read again: what is shown may be out of date. */
  behind: boolean;
  reload: () => Promise<void>;
  beforeWrite: () => Promise<void>;
  /** Access to the work item's result was refused. Clear the control before offering a refresh. */
  onRefused: (text: string, retry?: boolean) => void;
};

type TagColor = ComponentProps<typeof Tag>['color'];
const toneType: Record<Tone, 'secondary' | 'warning' | 'danger' | undefined> = { normal: undefined, muted: 'secondary', warning: 'warning', danger: 'danger' };

/** The control's box. The phone's page keeps its margins, and its action in the bar at the bottom of the screen, in
 * every state. */
export function Frame({ at, children, action = null }: { at: Layout; children: ReactNode; action?: ReactNode }) {
  if (at === 'full') {
    return <section className="ppap-node ppap-full" aria-label="PPAP 预审">
      {children}
      {action && <div className="ppap-full-action">{action}</div>}
    </section>;
  }
  return <section className="ppap-node ppap-web" aria-label="PPAP 预审">{children}</section>;
}

/** One line like a field value: the value of 「PPAP 审核结论」, where things stand, and what follows it on the line. */
export function Head({ shown, behind, children = null }: { shown: Pick<View, 'tag' | 'text' | 'tone' | 'spinning' | 'returnNote'>; behind: boolean; children?: ReactNode }) {
  const { tag } = shown;
  const conclusion = tag && <Tag color={tag.color as TagColor} type={tag.solid ? 'solid' : 'light'}>{tag.text}</Tag>;
  return <div className="ppap-submit">
    {!tag?.afterReview && conclusion}
    {shown.spinning && <Spin size="small" />}
    {shown.returnNote && <div className="ppap-submit-text ppap-return-note" role="status">
      <Text strong>飞书退回原因</Text>
      <Text>{shown.returnNote}</Text>
    </div>}
    <Text className={shown.returnNote ? undefined : 'ppap-submit-text'} type={toneType[shown.tone]} role={shown.returnNote ? undefined : "status"}>
      {shown.text}
      {behind && <Text type="quaternary"> · 暂未刷新</Text>}
    </Text>
    {tag?.afterReview && <Text type="tertiary">预审结论 {conclusion}</Text>}
    {children}
  </div>;
}
