// Everyone who neither submits nor confirms in this node: the conclusion, the counts and where the round stands, in
// one line with nothing to do. The items waiting for SQE are a number here, never their text.
import { Button } from '@douyinfe/semi-ui';
import { explain } from '../../shared/ppap';
import { Frame, Head, type Face } from './Frame';
import { glance } from './status';

export default function Readonly({ at, summary, behind, reload }: Face) {
  const shown = glance(summary, explain);
  // The one thing ever offered here: reading again when Feishu Project could not be read.
  const again = shown.action?.reload ? <Button type="tertiary" block={at === 'full'} onClick={() => void reload()}>{shown.action.label}</Button> : null;
  if (at === 'full') return <Frame at={at} action={again}><Head shown={shown} behind={behind} /></Frame>;
  return <Frame at={at}><Head shown={shown} behind={behind}>{again}</Head></Frame>;
}
