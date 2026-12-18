import { Button } from '@douyinfe/semi-ui';
import { useId, useLayoutEffect, useRef, useState } from 'react';
import type { Output } from '../../shared/channel';
import { toast } from '../../shared/feedback';
import { request } from '../../hosted/client';
import { evidenceUnavailable, explain, lostAccess, PpapError, refused, say } from '../../shared/ppap';
import { Frame, type Face } from './Frame';
import { ReadButton, useReader } from './Reader';
import { AuditDetails } from './Items';
import { Report } from './NodeInfo';
import { REFRESH, settle, view, type PendingSubmissions, type Reports, type Submission, type Summary } from './status';

type Props = Face & {
  reports: Reports;
  pending: PendingSubmissions;
  setPosting: (posting: boolean) => void;
  /** Show what a command answered before the summary is read again. */
  patch: (change: (summary: Summary) => Summary) => void;
};

function confirmed(receipt: Output<'receipt'>, id: string): Submission {
  if (receipt?.submission?.request_id !== id) throw new Error('Unconfirmed audit submission receipt');
  return receipt.submission;
}

async function readBack(id: string): Promise<Submission | null> {
  try {
    return confirmed(await request('receipt', id), id);
  } catch (error) {
    if (error instanceof PpapError && error.status === 404 && error.code === 'submission_not_found') return null;
    throw error;
  }
}

export default function Submit({ at, reports, pending, setPosting, fullScreen, revision, summary, behind, reload, patch, onRefused }: Props) {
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
    const command = again ? { ...again } : {
      request_id: crypto.randomUUID(),
      expected_basis: summary.submission_basis,
    };
    const id = command.request_id;
    pending.set(node, command);
    // A reply belongs to the original node even if its form has been unmounted.
    const finish = () => settle(pending, node, command);
    setBusy(true);
    try {
      let known = again ? await readBack(id) : null;
      if (!known) {
        if (!live.current || pending.get(node) !== command) return;
        if (!summary.can_submit || !command.expected_basis || command.expected_basis !== summary.submission_basis) {
          finish();
          return;
        }
        try {
          // The shell pins the active node during POST. Receipt lookups do not need that lock.
          setPosting(true);
          known = confirmed(await request('submit', command).finally(() => setPosting(false)), id);
        } catch (error) {
          if (refused(error)) {
            if (finish()) throw error;
            return;
          }
          if (!live.current || pending.get(node) !== command) return;
          known = await readBack(id);
          if (!known) {
            // PPAP answered in its own words and holds no submission under this id: nothing was done, and its
            // sentence (Feishu Project could not be read just now, say) is what the person needs.
            const said = explain(error);
            if (said && finish() && live.current) toast('error', said);
            return;
          }
        }
      }
      if (!finish()) return;
      patch(previous => previous.node_id === node && previous.submission_basis === command.expected_basis ? { ...previous, submission: known } : previous);
      if (!live.current) return;
      if (known.state === 'blocked') toast('error', known.reason || '这次审核未开始。');
      else toast('success', '已收到本次提交');
    } catch (error) {
      if (!live.current) return;
      if (lostAccess(error)) onRefused(say(error), evidenceUnavailable(error));
      else if (pending.get(node) !== command && refused(error)) toast('error', say(error));
    } finally {
      if (live.current) {
        setBusy(false);
        void reload();
      }
    }
  }

  const action = behind === 'changing' || (behind && !doubt) ? null : shown.action;
  const chargeId = useId();
  // Keep read recovery separate from submission so repeated input cannot start a paid audit.
  const refresh = (action?.reload || (behind === 'failed' && !action)) &&
    <Button type="tertiary" disabled={busy} onClick={() => void reload()}>{REFRESH}</Button>;
  const button = action && !action.reload && <Button key={action.label} theme={action.primary ? 'solid' : 'light'} type={action.primary ? 'primary' : 'tertiary'}
    aria-describedby={shown.charge ? chargeId : undefined} block={at === 'mobile'} disabled={busy} loading={busy}
    onClick={() => void submit()}>{action.label}</Button>;
  const mobile = at === 'mobile';
  const current = shown.tag && !summary.evidence_limited && !summary.checking_materials ? summary.round : null;
  const report = reports !== 'none' && !behind && current ? {
    round: current, onRefused, reload, packageAvailable: summary.report_available, node: !!summary.node_id,
  } : null;
  const open = useReader(summary, behind !== 'failed' && !mobile && !!shown.showItems && fullScreen
    && ((summary.pending ?? 0) > 0 || summary.round?.supplier_items !== 0));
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
      files={files} refresh={refresh} openChecks={at === 'control' ? open : undefined}>
      {open && <ReadButton disabled={!!behind} open={open} />}
      {report?.packageAvailable && <Report key={report.round.id} {...report} />}
      {reports === 'all' && report && summary.bundle_available && <Report key={'bundle/' + report.round.id} {...report} reportId="bundle" />}
      {!mobile && command}
    </AuditDetails>
  </Frame>;
}
