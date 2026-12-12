// The node the files are handed in from: one line like a field value — the value of 「PPAP 审核结论」, where things
// stand, and 「提交」 — and below it what SQE sent back and the round's items by file. Submitting only sends the
// command; PPAP reads the files in the fields, audits them and, when the round passes, completes the node in the
// submitter's name, so the person may leave. An unknown receipt is read back by its request id, never sent again
// blindly. The review node's owner also finds 「放行」 here, for a round that did not pass.
import { Button, List, Spin, Typography } from '@douyinfe/semi-ui';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { confirm, toast } from '../../shared/feedback';
import { itemPath } from '../../shared/host';
import { call, evidenceUnavailable, explain, lostAccess, newId, PpapError, refused, say } from '../../shared/ppap';
import { Frame, Head, type Face } from './Frame';
import { ItemList, ItemTable } from './Items';
import { view, type Handin, type Returned, type RoundItems, type Submission, type Summary } from './status';

const { Text, Paragraph } = Typography;

type Props = Face & {
  /** Show what a command answered before the summary is read again. */
  patch: (change: (summary: Summary) => Summary) => void;
  /** PPAP refused this person the work item's items: the whole control says so. */
  onRefused: (text: string, retry?: boolean) => void;
};
/** What 「提交」 answers: a submission taken, or — when the round had already passed — the node's completion. */
type Receipt = { submission?: Submission; handin?: Handin };
type SubmitCommand = { request_id: string; intent: 'audit' | 'complete_node'; expected_basis?: string; node_id?: string };
/** The items of one round as read: being read, not readable now, or read (null when PPAP had none for that round). */
type Read = { round: string; state: 'reading' | 'failed' | 'read'; items: RoundItems | null };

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

/** 「退回的 n 项」: the field each is in and what SQE wrote to the supplier. One about the files as a whole has no field. */
function ReturnedList({ items }: { items: Returned[] }) {
  const title = `退回的 ${items.length} 项`;
  return <div className="ppap-returned" role="group" aria-label={title}>
    <List size="small" split header={<Text strong>{title}</Text>} dataSource={items} renderItem={(item: Returned) => <List.Item main={<div className="ppap-item">
      {(item.field_name || item.file) && <span>
        <Text strong>{item.field_name || item.file}</Text>
        {item.field_name && item.file && <Text type="tertiary">{'\u00a0'}· {item.file}</Text>}
      </span>}
      <Paragraph style={{ margin: 0 }}>{item.words}</Paragraph>
    </div>} />} />
  </div>;
}

export default function Submit({ at, item, node, summary, behind, reload, beforeWrite, patch, onRefused }: Props) {
  const [busy, setBusy] = useState<'submit' | 'release' | null>(null);
  const releasing = useRef(false);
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
    if ((latest && latest !== pending.before) || completion || pending.command.expected_basis !== summary.submission_basis) {
      // PPAP has it, or a newer submission replaced it: the next click submits the files as they are then.
      unconfirmed.current = null;
      setDoubt(false);
    }
  }, [summary]);

  // The round's items are read once per round, again only when a read failed and the person asks.
  const shown = view(summary, { unconfirmed: doubt, reason: explain });
  const drawn = shown.items === 'collapsed' || shown.items === 'expanded';
  const wanted = drawn ? summary.items_round ?? null : null;
  const [read, setRead] = useState<Read | null>(null);
  const [retries, setRetries] = useState(0);
  const kept = useRef(new Map<string, RoundItems>());
  const where = itemPath(item);
  // How many places the round asks the supplier to fix.
  const failed = summary.round?.supplier_items ?? 0;
  useEffect(() => {
    if (!wanted) return;
    const known = kept.current.get(wanted);
    if (known) {
      setRead({ round: wanted, state: 'read', items: known });
      return;
    }
    let live = true;
    setRead({ round: wanted, state: 'reading', items: null });
    call<RoundItems>(`${where}/items`).then(items => {
      if (!live) return;
      if (items.state === 'unavailable') {
        kept.current.clear();
        onRefused('当前账号无法核对历史意见所依据的全部资料。', true);
        return;
      }
      // Another round was written in between: nothing is drawn until the summary names it.
      const same = items.state === 'shown' && items.round?.id === wanted;
      if (same) kept.current.set(wanted, items);
      setRead({ round: wanted, state: 'read', items: same ? items : null });
    }).catch(error => {
      if (!live) return;
      if (lostAccess(error) || (error instanceof PpapError && error.status === 403)) onRefused(say(error), evidenceUnavailable(error));
      else setRead({ round: wanted, state: 'failed', items: null });
    });
    return () => {
      live = false;
    };
  }, [wanted, retries, where, onRefused]);

  async function submit() {
    if (busy) return;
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
      if (!known) completed(receipt.handin, '本节点已完成，资料已递交');
      else {
        if (known.state === 'blocked') toast('error', explain(known.reason_code, known.reason) || '这次提交没有开始审核。');
        else toast('success', '已提交');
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

  async function release() {
    // Taken before the question is asked: a second click while it is open must not ask again.
    if (busy || releasing.current) return;
    releasing.current = true;
    setBusy('release');
    try {
      const agreed = await confirm({
        title: '放行这一轮资料？',
        content: `预审没过${failed > 0 ? `，有 ${failed} 处要改` : ''}。放行后，资料照现在的样子递交到评审节点，没过的各项由你逐项表态。`,
        confirmText: '放行',
      });
      if (!agreed) return;
      try {
        const body = { request_id: newId(), expected_round_id: summary.round?.id, expected_basis: summary.submission_basis, ...(node ? { node_id: node } : {}) };
        const { handin } = await call<{ handin?: Handin }>(`${where}/release`, { method: 'POST', body, beforeWrite });
        completed(handin, '已放行，资料已递交');
      } catch (error) {
        // PPAP's own sentence first, also when what became of it is not known.
        if (lostAccess(error)) onRefused(say(error), evidenceUnavailable(error));
        else if (refused(error)) toast('error', say(error));
        else toast('warning', (error instanceof PpapError && explain(error.code, error.text)) || '没有确认放行有没有完成，请看最新状态。');
      } finally {
        void reload();
      }
    } finally {
      releasing.current = false;
      setBusy(null);
    }
  }

  const { action, items } = shown;
  const button = action && <Button theme={action.primary ? 'solid' : 'light'} type={action.primary ? 'primary' : 'tertiary'}
    block={at === 'full'} disabled={action.disabled || busy !== null} loading={busy === 'submit'}
    onClick={() => void (action.reload ? reload() : submit())}>{action.label}</Button>;
  // Only the review node's owner is told of it; the supplier's control has nothing here.
  const letThrough = shown.release && !doubt && <div className="ppap-submit ppap-release">
    <Text className="ppap-submit-text" type="secondary">
      {`预审没过${failed > 0 ? `，有 ${failed} 处要改` : ''}。你是评审节点的负责人，可以放行：资料照现在的样子递交，没过的各项由你逐项表态。`}
    </Text>
    <Button theme="light" type="primary" block={at === 'full'} disabled={busy !== null} loading={busy === 'release'} onClick={() => void release()}>放行</Button>
  </div>;
  const returned = shown.returned && summary.returned ? <ReturnedList items={summary.returned.items} /> : null;

  const current = read && read.round === wanted ? read : null;
  const record = items === 'record' && <Text type="tertiary">这一轮的条目见「PPAP 审核意见」。</Text>;
  let list: ReactNode = null;
  if (wanted && (!current || current.state === 'reading')) list = <Spin size="small" />;
  else if (current?.state === 'failed') {
    list = <div className="ppap-items-failed">
      <Text type="tertiary">条目暂时读不到，全文见详情页「PPAP 审核意见」。</Text>
      <Button type="tertiary" size="small" onClick={() => setRetries(value => value + 1)}>重试</Button>
    </div>;
  } else if (current?.items?.round && current.items.groups.length) {
    const { round, groups } = current.items;
    const open = items === 'expanded';
    list = <>
      {!open && <Text type="tertiary" size="small">以下是第 {round.number} 轮的意见</Text>}
      {at === 'full'
        ? <ItemList key={`${round.id}:${items}`} groups={groups} round={round.number} open={open} />
        : <ItemTable key={`${round.id}:${items}`} groups={groups} round={round.number} open={open} />}
    </>;
  }

  if (at === 'full') {
    return <Frame at={at} action={button}>
      <Head shown={shown} behind={behind} />
      {letThrough}
      {returned}
      {record}
      {list}
    </Frame>;
  }
  return <Frame at={at}>
    <Head shown={shown} behind={behind}>{button}</Head>
    {letThrough}
    {returned}
    {record}
    {/* One box for the round line, the reading and the table. */}
    {list && <div className="ppap-items-area">{list}</div>}
  </Frame>;
}
