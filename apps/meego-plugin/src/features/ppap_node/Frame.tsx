import { Spin, Tag, Typography } from '@douyinfe/semi-ui';
import type { ReactNode } from 'react';
import type { Item } from '../../shared/host';
import type { Summary, Tone, View } from './status';

const { Text } = Typography;

/** Desktop form, mobile detail page, or the desktop read-only modal. */
export type Layout = 'web' | 'full' | 'reader';
/** What the entry hands each face: where it is, the server's latest summary, and how to read it again. */
export type Face = {
  at: Layout;
  item: Item;
  summary: Summary;
  /** The summary could not be read again: what is shown may be out of date. */
  behind: boolean;
  reload: () => Promise<void>;
  beforeWrite: () => Promise<void>;
  /** Access to the work item's result was refused. Clear the control before offering a refresh. */
  onRefused: (text: string, retry?: boolean) => void;
};

const toneType: Record<Tone, 'secondary' | 'warning' | 'danger' | undefined> = { normal: undefined, muted: 'secondary', warning: 'warning', danger: 'danger' };

/** The control's box. The phone's page keeps its margins, and its action in the bar at the bottom of the screen, in
 * every state. */
export function Frame({ at, children, action = null }: { at: Layout; children: ReactNode; action?: ReactNode }) {
  if (at === 'full') {
    return <section className="ppap-node ppap-full" aria-label="PPAP 审核">
      {children}
      {action && <div className="ppap-full-action">{action}</div>}
    </section>;
  }
  return <section className="ppap-node" aria-label="PPAP 审核">{children}</section>;
}

export function Head({ shown, standard, behind, children = null }: { shown: View; standard: string | null; behind: boolean; children?: ReactNode }) {
  const { tag } = shown;
  return <div className="ppap-submit">
    <div className="ppap-status" role="status" aria-label="审核摘要">
      {tag && <Tag color={tag.color} type="light">{tag.text}</Tag>}
      {shown.spinning && <Spin size="small" />}
      <div className="ppap-message">
        {shown.phrases?.map(({ text, emphasis }, index) =>
          <Text key={index} className={emphasis && `ppap-${emphasis}`}
            type={emphasis === 'meta' ? 'secondary' : emphasis === 'note' ? toneType[shown.tone] : undefined}
            strong={emphasis === 'cost' || emphasis === 'decision'}>{text}</Text>
        ) ?? <Text type={toneType[shown.tone]}>{shown.text}</Text>}
        {standard && <Text className="ppap-meta" type="secondary">{standard}</Text>}
        {behind && <Text type="warning">暂未刷新，显示的是上次读取的内容。</Text>}
      </div>
    </div>
    {children}
  </div>;
}
