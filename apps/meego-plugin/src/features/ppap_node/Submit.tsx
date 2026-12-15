import { Button } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { toast } from '../../shared/feedback';
import { itemPath } from '../../shared/host';
import { call, evidenceUnavailable, explain, lostAccess, newId, PpapError, refused, say } from '../../shared/ppap';
import { Frame, Head, type Face } from './Frame';
import { Review } from './Review';
import { ReadButton } from './Reader';
import { AuditDetails } from './Items';
import { NodeInfo, Report } from './NodeInfo';
import { REFRESH, view, type Submission, type Summary } from './status';

type Props = Face & {
  /** Show what a command answered before the summary is read again. */
  patch: (change: (summary: Summary) => Summary) => void;
};
type Receipt = { submission: Submission };
type SubmitCommand = { request_id: string; expected_basis: string };

async function readBack(path: string): Promise<Receipt | null> {
  try {
    const known = await call<Receipt>(path);
    return known.submission ? known : null;
  } catch (error) {
    if (error instanceof PpapError && error.status === 404 && error.code === 'submission_not_found') return null;
    throw error;
  }
}

export default function Submit({ at, item, summary, behind, reload, beforeWrite, patch, onRefused }: Props) {
  const [busy, setBusy] = useState(false);
  const [reviewing, setReviewing] = useState(false);
  const [doubt, setDoubt] = useState(false);
  // Check a missing receipt by its original request id. A newer submission or changed selection supersedes it.
  const unconfirmed = useRef<{ command: SubmitCommand; before: string | null } | null>(null);
  useEffect(() => {
    const pending = unconfirmed.current;
    if (!pending) return;
    const latest = summary.submission?.request_id ?? null;
    if ((latest && latest !== pending.before) || pending.command.expected_basis !== summary.submission_basis) {
      unconfirmed.current = null;
      setDoubt(false);
    }
  }, [summary]);

  const shown = view(summary, { unconfirmed: doubt, reason: explain });
  const where = itemPath(item);

  async function submit() {
    if (busy || (unconfirmed.current && !doubt)) return;
    const path = `${where}/submissions`;
    const again = unconfirmed.current;
    const command: SubmitCommand = again?.command ?? {
      request_id: newId(),
      expected_basis: summary.submission_basis,
    };
    const id = command.request_id;
    const pending = again ?? { command, before: summary.submission?.request_id ?? null };
    unconfirmed.current = pending;
    // Still this request's to settle: a summary read meanwhile did not already show what became of it.
    const open = () => unconfirmed.current?.command.request_id === id;
    setBusy(true);
    try {
      let receipt = again ? await readBack(`${path}/${encodeURIComponent(id)}`) : null;
      if (!receipt) {
        if (!summary.can_submit || !command.expected_basis || command.expected_basis !== summary.submission_basis || !open()) {
          unconfirmed.current = null;
          setDoubt(false);
          return;
        }
        try {
          receipt = await call<Receipt>(path, { method: 'POST', body: command, beforeWrite });
          if (!receipt.submission) throw new Error('Missing audit submission receipt');
        } catch (error) {
          if (refused(error)) {
            unconfirmed.current = null;
            throw error;
          }
          receipt = await readBack(`${path}/${encodeURIComponent(id)}`);
          if (!receipt) {
            // PPAP answered in its own words and holds no submission under this id: nothing was done, and its
            // sentence (Feishu Project could not be read just now, say) is what the person needs.
            const said = error instanceof PpapError ? explain(error.code, error.text) : '';
            if (said) {
              if (open()) unconfirmed.current = null;
              setDoubt(false);
              toast('error', said);
            } else if (open()) setDoubt(true);
            return;
          }
        }
      }
      unconfirmed.current = null;
      setDoubt(false);
      const known = receipt.submission;
      if (known.state === 'blocked') toast('error', explain(known.reason_code, known.reason) || '这次审核未开始。');
      else toast('success', '已收到审核申请');
      patch(previous => previous.submission_basis === command.expected_basis && (previous.submission?.request_id ?? null) === pending.before
        ? { ...previous, submission: known } : previous);
    } catch (error) {
      if (lostAccess(error)) onRefused(say(error), evidenceUnavailable(error));
      else if (open()) setDoubt(true);
      else if (refused(error)) {
        setDoubt(false);
        toast('error', say(error));
      }
    } finally {
      setBusy(false);
      void reload();
    }
  }

  const action = behind && !doubt ? null : shown.action;
  const refresh = !action && behind;
  const button = action ? <Button theme={action.primary ? 'solid' : 'light'} type={action.primary ? 'primary' : 'tertiary'}
    block={at === 'full'} disabled={busy} loading={busy}
    onClick={() => void (action.reload ? reload() : submit())}>{action.label}</Button>
    : refresh ? <Button type="tertiary" block={at === 'full'} onClick={() => void reload()}>{REFRESH}</Button> : null;
  const read = at === 'web' && !behind && shown.tag && summary.round && !summary.evidence_limited
    && !summary.checking_materials && shown.showItems && ((summary.pending ?? 0) > 0 || summary.round.supplier_items !== 0)
    && typeof window.JSSDK.modal?.open === 'function';
  return <Frame at={at} action={at === 'full' ? button : null}>
    <Head shown={shown} standard={summary.standard} behind={behind}>
      {read && summary.round ? <ReadButton key={'read/' + summary.round.id} item={item} round={summary.round.id} /> : null}
      {!behind && shown.tag && summary.report_available && summary.round && !summary.evidence_limited && !summary.checking_materials &&
        <Report key={summary.round.id} item={item} round={summary.round} reviewed={!!summary.review_revision}
          beforeWrite={beforeWrite} onRefused={onRefused} reload={reload} />}
      {at !== 'full' && button}
    </Head>
    <NodeInfo summary={summary} behind={behind} />
    {shown.tag && summary.can_review && summary.round && !summary.evidence_limited && !summary.checking_materials &&
      <div hidden={behind}>
        <Review key={summary.round.id} item={item} summary={summary} round={summary.round.id}
          onReviewing={setReviewing} beforeWrite={beforeWrite} onRefused={onRefused} reload={reload} />
      </div>}
    <AuditDetails reviewing={reviewing} item={item} summary={summary} showItems={shown.showItems} reload={reload} onRefused={onRefused} />
  </Frame>;
}
