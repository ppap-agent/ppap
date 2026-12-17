import { Button } from '@douyinfe/semi-ui';
import { useId, useLayoutEffect, useRef, useState } from 'react';
import type { Input } from '../../shared/channel';
import { toast } from '../../shared/feedback';
import { request } from '../../hosted/client';
import { evidenceUnavailable, explain, lostAccess, PpapError, refused, say } from '../../shared/ppap';
import { Frame, type Face } from './Frame';
import { ReadButton } from './Reader';
import { AuditDetails } from './Items';
import { Report } from './NodeInfo';
import { REFRESH, view, type Reports, type Submission, type Summary } from './status';

type Props = Face & {
  reports: Reports;
  pending: PendingSubmissions;
  /** Show what a command answered before the summary is read again. */
  patch: (change: (summary: Summary) => Summary) => void;
};
type Receipt = { submission: Submission };
export type PendingSubmissions = Map<Summary['node_id'], Input<'submit'>>;

async function readBack(id: string): Promise<Receipt | null> {
  try {
    const known = await request('receipt', id);
    return known.submission ? known : null;
  } catch (error) {
    if (error instanceof PpapError && error.status === 404 && error.code === 'submission_not_found') return null;
    throw error;
  }
}

export default function Submit({ at, reports, pending, fullScreen, revision, summary, behind, reload, patch, onRefused }: Props) {
  const [busy, setBusy] = useState(false);
  // The host routes receipt lookups to the selected node. Resume only on the original node.
  const live = useRef(true);
  useLayoutEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);
  const node = summary.node_id;
  const again = pending.get(node);
  const doubt = !!again && !busy;
  const shown = view(summary, { unconfirmed: doubt, reports });

  async function submit() {
    if (busy || pending.get(node) !== again) return;
    const command = again ?? {
      request_id: crypto.randomUUID(),
      expected_basis: summary.submission_basis,
    };
    const id = command.request_id;
    pending.set(node, command);
    // Still this request's to settle: a summary read meanwhile did not already show what became of it.
    const open = () => live.current && pending.get(node) === command;
    setBusy(true);
    try {
      let receipt = again ? await readBack(id) : null;
      if (!receipt) {
        if (!open()) return;
        if (!summary.can_submit || !command.expected_basis || command.expected_basis !== summary.submission_basis) {
          pending.delete(node);
          return;
        }
        try {
          receipt = await request('submit', command);
          if (!receipt.submission) throw new Error('Missing audit submission receipt');
        } catch (error) {
          if (!open()) return;
          if (refused(error)) {
            pending.delete(node);
            throw error;
          }
          receipt = await readBack(id);
          if (!open()) return;
          if (!receipt) {
            // PPAP answered in its own words and holds no submission under this id: nothing was done, and its
            // sentence (Feishu Project could not be read just now, say) is what the person needs.
            const said = explain(error);
            if (said) {
              pending.delete(node);
              toast('error', said);
            }
            return;
          }
        }
      }
      if (!open()) return;
      pending.delete(node);
      const known = receipt.submission;
      if (known.state === 'blocked') toast('error', known.reason || '这次审核未开始。');
      else toast('success', '已收到本次提交');
      patch(previous => previous.submission_basis === command.expected_basis ? { ...previous, submission: known } : previous);
    } catch (error) {
      if (!live.current) return;
      if (lostAccess(error)) onRefused(say(error), evidenceUnavailable(error));
      else if (!open() && refused(error)) toast('error', say(error));
    } finally {
      if (live.current) {
        setBusy(false);
        void reload();
      }
    }
  }

  const action = behind === 'changing' || (behind && !doubt) ? null : shown.action;
  const refresh = !action && behind === 'failed';
  const chargeId = useId();
  const button = action ? <Button theme={action.primary ? 'solid' : 'light'} type={action.primary ? 'primary' : 'tertiary'}
    aria-describedby={shown.charge ? chargeId : undefined} block={at === 'mobile'} disabled={busy} loading={busy}
    onClick={() => void (action.reload ? reload() : submit())}>{action.label}</Button>
    : refresh ? <Button type="tertiary" block={at === 'mobile'} onClick={() => void reload()}>{REFRESH}</Button> : null;
  const mobile = at === 'mobile';
  const current = shown.tag && !summary.evidence_limited && !summary.checking_materials ? summary.round : null;
  const report = reports !== 'none' && !behind && current ? {
    round: current, onRefused, reload, packageAvailable: summary.report_available, node: !!summary.node_id,
  } : null;
  const read = behind !== 'failed' && !mobile && shown.showItems && fullScreen
    && ((summary.pending ?? 0) > 0 || summary.round?.supplier_items !== 0) ? summary.items_round : null;
  const entries = summary.materials?.entries;
  const files = entries?.length && behind !== 'failed' && !(at === 'control' && current)
    ? { entries, refreshing: !!behind, quoting: !!action && !action.reload, results: !behind && !!shown.ratings, download: reports === 'all' ? report : null }
    : undefined;
  const command = button && <>
    {action && shown.charge && <span className="ppap-cost" id={chargeId}>{shown.charge}</span>}
    {button}
  </>;
  return <Frame at={at} action={mobile && command} refreshing={behind === 'changing'}>
    {at === 'tab' && summary.available_nodes?.length === 1 && summary.node_id === summary.available_nodes[0].node_id && <strong>{summary.available_nodes[0].name}</strong>}
    <AuditDetails at={at} revision={revision} summary={summary} shown={shown} behind={behind} onRefused={onRefused}
      files={files}>
      {read && <ReadButton disabled={!!behind} key={'read/' + read} round={read} />}
      {report?.packageAvailable && <Report key={report.round.id} {...report} />}
      {reports === 'all' && report && summary.bundle_available && <Report key={'bundle/' + report.round.id} {...report} reportId="bundle" />}
      {!mobile && command}
    </AuditDetails>
  </Frame>;
}
