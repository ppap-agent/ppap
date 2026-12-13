import { Button } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState } from 'react';
import { toast } from '../../shared/feedback';
import { itemPath } from '../../shared/host';
import { call, evidenceUnavailable, explain, lostAccess, newId, PpapError, refused, say } from '../../shared/ppap';
import { Frame, Head, type Face } from './Frame';
import { AuditDetails } from './Items';
import { REFRESH, view, type Handin, type Submission, type Summary } from './status';

type Props = Face & {
  /** Show what a command answered before the summary is read again. */
  patch: (change: (summary: Summary) => Summary) => void;
};
/** What 「提交」 answers: a submission taken, or — when the round had already passed — the node's completion. */
type Receipt = { submission?: Submission; handin?: Handin };
type SubmitCommand = { request_id: string; intent: 'audit' | 'complete_node'; expected_basis?: string; node_id?: string };

async function readBack(path: string): Promise<Receipt | null> {
  try {
    const known = await call<Receipt>(path);
    return known.submission ? known : null;
  } catch (error) {
    if (error instanceof PpapError && error.status === 404) return null;
    throw error;
  }
}

/** What became of completing the node, said once; the line then keeps the reason in view. */
function completed(handin: Handin | undefined, done: string) {
  if (handin?.state === 'done') toast('success', done);
  else if (handin?.state === 'refused') toast('error', explain(handin.reason?.code, handin.reason?.message) || '本节点没有完成，原因见「PPAP 预审」。');
}

export default function Submit({ at, item, node, summary, behind, reload, beforeWrite, patch, onRefused }: Props) {
  const [busy, setBusy] = useState<'submit' | null>(null);
  const [doubt, setDoubt] = useState(false);
  // A click whose receipt never arrived, and what the summary showed when it was sent. While its fate is unknown the
  // next click reads it back under the same request id first; a summary showing it, a newer one, or a node no longer
  // waiting to be completed settles it.
  const unconfirmed = useRef<{ command: SubmitCommand; before: string | null } | null>(null);
  useEffect(() => {
    const pending = unconfirmed.current;
    if (!pending) return;
    const latest = summary.submission?.request_id ?? null;
    // Completing the node: it is completed, or Feishu Project refused and the line says why. Either way the click is
    // answered, and the next one is a new request.
    const completion = pending.command.intent === 'complete_node' && (summary.handin?.state === 'done' || summary.handin?.state === 'refused');
    const wrongAction = summary.audit_only && pending.command.intent === 'complete_node';
    if ((latest && latest !== pending.before) || completion || wrongAction || pending.command.expected_basis !== summary.submission_basis) {
      // PPAP has it, or a newer submission replaced it: the next click submits the files as they are then.
      unconfirmed.current = null;
      setDoubt(false);
    }
  }, [summary]);

  const shown = view(summary, { unconfirmed: doubt, reason: explain });
  const where = itemPath(item);

  async function submit() {
    if (busy || (summary.audit_only && unconfirmed.current?.command.intent === 'complete_node')) return;
    const path = `${where}/submissions`;
    const again = unconfirmed.current;
    const command: SubmitCommand = again?.command ?? {
      request_id: newId(),
      intent: shown.completesNode ? 'complete_node' : 'audit',
      expected_basis: summary.submission_basis,
      ...(node ? { node_id: node } : {}),
    };
    const id = command.request_id;
    const pending = again ?? { command, before: summary.submission?.request_id ?? null };
    unconfirmed.current = pending;
    // Still this request's to settle: a summary read meanwhile did not already show what became of it.
    const open = () => unconfirmed.current?.command.request_id === id;
    setBusy('submit');
    try {
      let receipt = again ? await readBack(`${path}/${encodeURIComponent(id)}`) : null;
      if (!receipt) {
        if (summary.audit_only && !summary.can_submit) {
          unconfirmed.current = null;
          setDoubt(false);
          return;
        }
        try {
          receipt = await call<Receipt>(path, { method: 'POST', body: command, beforeWrite });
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
      // The round had passed: PPAP only completed the node, nothing was submitted and there is no submission to follow.
      if (!known && command.intent === 'complete_node') completed(receipt.handin, '本节点已完成，资料已递交');
      else if (known) {
        if (known.state === 'blocked') toast('error', explain(known.reason_code, known.reason) || '这次提交没有开始审核。');
        else toast('success', summary.audit_only ? '已收到审核申请' : '已提交');
        patch(previous => ({ ...previous, submission: known }));
      }
    } catch (error) {
      if (lostAccess(error)) onRefused(say(error), evidenceUnavailable(error));
      else if (open()) setDoubt(true);
      else if (refused(error)) {
        setDoubt(false);
        toast('error', say(error));
      }
    } finally {
      setBusy(null);
      void reload();
    }
  }

  const { action } = shown;
  const refresh = summary.audit_only && !action && behind;
  const button = action ? <Button theme={action.primary ? 'solid' : 'light'} type={action.primary ? 'primary' : 'tertiary'}
    block={at === 'full'} disabled={action.disabled || busy !== null} loading={busy === 'submit'}
    onClick={() => void (action.reload ? reload() : submit())}>{action.label}</Button>
    : refresh ? <Button type="tertiary" block={at === 'full'} onClick={() => void reload()}>{REFRESH}</Button> : null;
  return <Frame at={at} action={at === 'full' ? button : null}>
    <Head shown={shown} behind={behind}>{at !== 'full' && button}</Head>
    <AuditDetails item={item} summary={summary} items={shown.items} onRefused={onRefused} />
  </Frame>;
}
