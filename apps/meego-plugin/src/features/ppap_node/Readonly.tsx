import { Button } from '@douyinfe/semi-ui';
import { explain } from '../../shared/ppap';
import { Frame, Head, type Face } from './Frame';
import { glance, REFRESH } from './status';

export default function Readonly({ at, summary, behind, reload }: Face) {
  const shown = glance(summary, explain);
  const review = summary.review;
  const again = (shown.action?.reload || review) && !summary.checking_materials
    ? <Button type="tertiary" block={at === 'full'} onClick={() => void reload()}>{REFRESH}</Button> : null;
  const safe = !summary.evidence_limited && !summary.checking_materials && !summary.voided;
  const changed = summary.field_stale || summary.materials?.changed;
  const outside = safe && review?.here ? review.unaudited_fields : undefined;
  const checks = safe && !changed && review?.checks;
  const missingChecks = safe && !changed && review?.here && review.pending > 0 && !checks;
  const opinion = safe && (!changed || review?.state === 'done') ? review : null;
  return <Frame at={at} action={at === 'full' ? again : null}>
    <Head shown={shown} behind={behind}>{at !== 'full' && again}</Head>
    {(outside?.length || checks || missingChecks || opinion?.conclusion || opinion?.opinion) && <div className="ppap-items-area">
      {!!outside?.length && <section aria-label="未纳入预审的附件">
        <strong>未纳入预审的附件</strong>
        {outside.map(({ name, count }, index) => <p key={index} className="ppap-native-note">{name} · {count} 份</p>)}
      </section>}
      {(checks || missingChecks) && <section aria-label="PPAP 核对项">
        <p className="ppap-native-note">{checks || '未读到 PPAP 核对项，请刷新或在飞书核对查看权限。'}</p>
      </section>}
      {(opinion?.conclusion || opinion?.opinion) && <section aria-label="我的飞书评审意见">
        <strong>我的评审意见</strong>
        {opinion.conclusion && <p className="ppap-native-note">{opinion.conclusion}</p>}
        {opinion.opinion && <p className="ppap-native-note">{opinion.opinion}</p>}
      </section>}
    </div>}
  </Frame>;
}
