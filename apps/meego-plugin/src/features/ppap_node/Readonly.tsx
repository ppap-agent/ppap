import { Button } from '@douyinfe/semi-ui';
import { explain } from '../../shared/ppap';
import { Frame, Head, type Face } from './Frame';
import { AuditDetails } from './Items';
import { glance, REFRESH } from './status';

export default function Readonly({ at, item, summary, behind, reload, onRefused }: Face) {
  const shown = glance(summary, explain);
  const again = (shown.action?.reload || (summary.audit_only ? behind : summary.review)) && !summary.checking_materials
    ? <Button type="tertiary" block={at === 'full'} onClick={() => void reload()}>{REFRESH}</Button> : null;
  return <Frame at={at} action={at === 'full' ? again : null}>
    <Head shown={shown} behind={behind}>{at !== 'full' && again}</Head>
    <AuditDetails item={item} summary={summary} items={shown.items} onRefused={onRefused} />
  </Frame>;
}
