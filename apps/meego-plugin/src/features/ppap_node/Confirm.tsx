// The review node, for its owner: what PPAP audited, the fields it did not, what they sent back last time, and every
// item that waits for them. They take a stance on each item — nothing is chosen for them — may add items of their own,
// and click 「确认」 once: PPAP then writes the result into the customer's fields and completes this node, or sends
// the files back to the supplier, in their name. The form says which of the two before the click.
import { Button, Collapse, Input, List, Radio, RadioGroup, Spin, Tag, TextArea, Typography } from '@douyinfe/semi-ui';
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import * as Project from '@lark-project/ui-kit-plugin';
import { toast } from '../../shared/feedback';
import { itemPath } from '../../shared/host';
import { call, evidenceUnavailable, explain, lostAccess, newId, PpapError, refused, say } from '../../shared/ppap';
import { Frame, Head, type Face } from './Frame';
import {
  ADDED_LIMIT, byFile, DECISION_LABELS, emptyDraft, forecast, missing, payload, result, STANCE_LABELS, STANCES, WORDS_LIMIT,
  type Added, type Choice, type Draft, type Outcome, type ReviewItem, type ReviewRead, type Stance,
} from './review';
import { tagOf, reviewNotice, type View } from './status';

const { Text, Paragraph } = Typography;

type Props = Face & {
  /** PPAP says this person does not own the node: they read, as everyone else does. */
  onNotOwner: () => void;
  onRefused: (text: string, retry?: boolean) => void;
};
type Screen = { kind: 'reading' } | { kind: 'failed'; text: string } | { kind: 'read'; read: ReviewRead };
type Group = ReturnType<typeof byFile>[number];
type Line = Pick<View, 'tag' | 'text' | 'tone' | 'spinning'>;

const confirmLabel = { approved: '确认完全认可', conditional: '确认条件认可', rejected: '确认退回供应商' };
const STALE = '递交后文件已变，本轮结论已失效。';
const RETURN_CHANGED = '资料或流程再次变化，本次未退回。请核对当前附件后重新填写原因。';
const UNSETTLED = '尚未核实签字结果。再次确认只会提交原决定。';
const SCOPE_CHANGED = '资料或评审流程已变化，请重新核对后再决定。';

/** One item's three stances, none chosen at first, and the sentence a reservation or a rejection goes with. */
function StanceInput({ name, choice, disabled, onChange }: { name: string; choice: Choice | undefined; disabled: boolean; onChange: (change: Partial<Choice>) => void }) {
  const stance = choice?.stance ?? null;
  return <div className="ppap-stance">
    <RadioGroup type="button" buttonSize="small" value={stance ?? undefined} disabled={disabled} aria-label={`${name}的表态`}
      onChange={event => onChange({ stance: event.target.value as Stance })}>
      {STANCES.map(value => <Radio key={value} value={value}>{STANCE_LABELS[value]}</Radio>)}
    </RadioGroup>
    {stance && stance !== 'approved' && <TextArea autosize={{ minRows: 1, maxRows: 6 }} rows={1} value={choice?.words ?? ''} maxLength={WORDS_LIMIT} disabled={disabled}
      aria-label={`${name}：给供应商的话`} placeholder={stance === 'rejected' ? '写给供应商的话（必填）' : '给供应商的说明（可不写）'}
      onChange={words => onChange({ words })} />}
  </div>;
}

/** 「控制计划（U08-CP.xlsx）· 7. 控制计划」: the file's type, the file, and the field it sits in. */
function GroupTitle({ group }: { group: Group }) {
  const name = group.file ? `${group.document ?? '文件'}（${group.file}）` : group.document ?? '不针对某一份文件';
  return <span>
    <Text strong>{name}</Text>
    {group.field_name && <Text type="tertiary">{'\u00a0'}· {group.field_name}</Text>}
    {group.ambiguous && <Text type="warning"> · 本轮有同名文件，请按原件和位置核对</Text>}
  </span>;
}

const named = (item: ReviewItem) => item.number ?? item.key;

function changedContext(previous: ReviewRead, current: ReviewRead) {
  if (previous.round.id !== current.round.id) return '轮次已变，请查看当前资料后再决定。';
  if (previous.node_began_at !== current.node_began_at) return '评审节点已变化，请核对当前资料后重新决定。';
  if (previous.stale !== current.stale) return '资料已变，请查看当前资料后再决定。';
  if ((!current.review || current.review.state === 'failed') && previous.review_scope !== current.review_scope) return SCOPE_CHANGED;
  return '';
}

export default function Confirm({ at, item, node, summary, behind, reload, beforeWrite, onNotOwner, onRefused }: Props) {
  const [screen, setScreen] = useState<Screen>({ kind: 'reading' });
  const [draft, setDraft] = useState<Draft>(emptyDraft);
  const [busy, setBusy] = useState(false);
  // What the last click answered; until then, what PPAP has of this round's review.
  const [answered, setAnswered] = useState<Outcome | null>(null);
  const [notice, setNotice] = useState('');
  // A missing receipt can only be retried with the original decision and request id.
  const [unresolved, setUnresolved] = useState<Record<string, unknown> | null>(null);
  const locked = busy || Boolean(unresolved);
  const added = useRef(0);
  const focusAdded = useCallback((row: HTMLDivElement | null) => {
    if (!row) return;
    row.querySelector('textarea')?.focus({ preventScroll: true });
    row.scrollIntoView({ block: 'center' });
  }, []);
  const leave = useRef({ onNotOwner, onRefused, reload });
  leave.current = { onNotOwner, onRefused, reload };
  const path = `${itemPath(item)}/review`;
  const query = node ? `?node_id=${encodeURIComponent(node)}` : '';

  const read = useCallback(async (fresh: boolean, expected?: ReviewRead) => {
    try {
      const got = await call<ReviewRead>(path + query);
      const changed = expected && changedContext(expected, got);
      if (changed) {
        setUnresolved(null);
        setNotice(changed);
        setDraft(emptyDraft());
        setAnswered(null);
        setScreen({ kind: 'read', read: got });
        void leave.current.reload();
        return got;
      }
      if (fresh || got.review) setUnresolved(null);
      if (fresh) {
        setDraft(emptyDraft());
        setAnswered(null);
      } else if (got.review) setAnswered(null);
      setScreen({ kind: 'read', read: got });
      return got;
    } catch (error) {
      // Not theirs to confirm, or no round is open for confirming any more (sent back or voided meanwhile): asking
      // again would answer the same, so this node only reads and the summary says where things stand now.
      if (error instanceof PpapError && (error.code === 'review_not_owner' || error.code === 'review_not_open')) {
        leave.current.onNotOwner();
        if (error.code === 'review_not_open') void leave.current.reload();
      } else if (lostAccess(error) || (error instanceof PpapError && error.status === 403)) leave.current.onRefused(say(error), evidenceUnavailable(error));
      else setScreen(previous => (previous.kind === 'read' ? previous : { kind: 'failed', text: say(error) }));
      return null;
    }
  }, [path, query]);
  useEffect(() => {
    void read(true);
  }, [read]);

  // Reflow can move the focused response behind the decision bar. Scroll only this panel, never the host.
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const box = panel.current;
    if (!box || at !== 'web') return;
    const observer = new ResizeObserver(() => {
      const active = document.activeElement;
      if (!active || !box.contains(active)) return;
      const rect = (active.closest('.ppap-stance') ?? active).getBoundingClientRect();
      const area = box.getBoundingClientRect();
      if (rect.bottom > area.bottom) box.scrollTop += Math.ceil(rect.bottom - area.bottom);
      else if (rect.top < area.top) box.scrollTop -= Math.ceil(area.top - rect.top);
    });
    observer.observe(box);
    return () => observer.disconnect();
  }, [at, screen.kind]);

  if (screen.kind === 'reading') return <Frame at={at}><div className="ppap-submit" role="status" aria-label="正在读取"><Spin size="small" /></div></Frame>;
  if (screen.kind === 'failed') {
    const retry = <Button type="tertiary" block={at === 'full'} onClick={() => { setScreen({ kind: 'reading' }); void read(true); }}>重试</Button>;
    const line = <Text className="ppap-submit-text" role="alert">{screen.text}</Text>;
    return at === 'full' ? <Frame at={at} action={retry}><div className="ppap-submit">{line}</div></Frame> : <Frame at={at}><div className="ppap-submit">{line}{retry}</div></Frame>;
  }

  const got = screen.read;
  const { form, stale } = got;
  const settled = answered ?? got.review;

  /** `again`: the review is already PPAP's; only what is left of it — completing the node — is done. */
  async function send(again: boolean) {
    if (busy) return;
    const body = unresolved ?? { request_id: newId(), expected_round_id: got.round.id, ...(node ? { node_id: node } : {}),
      ...(!again && got.review_scope ? { expected_review_scope: got.review_scope } : {}),
      ...(again ? {} : { expected_node_began_at: got.node_began_at, ...payload(keys, draft, form, stale) }) };
    setBusy(true);
    setNotice('');
    try {
      const { review } = await call<{ review: Outcome }>(path, { method: 'POST', body, beforeWrite });
      setUnresolved(null);
      setAnswered(review);
      if (review.state === 'done') toast('success', `已确认：${review.decision ? DECISION_LABELS[review.decision] : '已完成'}`);
      else if (review.state === 'returned') toast('success', '已退回给供应商');
      if (review.state === 'done' || review.state === 'returned' || reviewNotice(review)) void reload();
    } catch (error) {
      if (!refused(error)) {
        // PPAP may have it: what it has is read back, and the next click asks under the same id.
        const now = await read(false, got);
        if (now && changedContext(got, now)) return;
        if (!now?.review) {
          setUnresolved(body);
          const said = error instanceof PpapError ? explain(error.code, error.text) : '';
          setNotice(said ? `${said} ${UNSETTLED}` : UNSETTLED);
        }
        return;
      }
      setUnresolved(null);
      const code = error instanceof PpapError ? error.code : '';
      if (code === 'review_not_owner') return leave.current.onNotOwner();
      if (lostAccess(error)) return leave.current.onRefused(say(error), evidenceUnavailable(error));
      if (code !== 'review_scope_changed') toast('error', say(error));
      // What the form was filled in against is no longer so: read it again and start over.
      if (code === 'decision_round_changed' || code === 'review_visit_changed' || code === 'review_scope_changed' || code === 'review_items_changed' || code === 'review_materials_changed' || code === 'review_not_open') {
        if (code === 'review_visit_changed' || code === 'review_scope_changed') {
          const change = code === 'review_scope_changed' ? SCOPE_CHANGED : '评审节点已变化，请核对当前资料后重新决定。';
          setNotice(stale ? RETURN_CHANGED : change);
          setDraft(emptyDraft());
          setScreen({ kind: 'reading' });
        }
        await read(true);
        void reload();
      }
    } finally {
      setBusy(false);
    }
  }

  const tag = stale ? null : tagOf(summary, settled);
  const said = (line: Line, action: ReactNode = null) => (at === 'full'
    ? <Frame at={at} action={action}><Head shown={line} behind={behind} /></Frame>
    : <Frame at={at}><Head shown={line} behind={behind}>{action}</Head></Frame>);
  const retry = <Button theme="solid" type="primary" block={at === 'full'} disabled={busy} loading={busy} onClick={() => void send(true)}>再试一次</Button>;

  // After the click: where the confirmation stands. The summary read next changes what this node shows.
  const visit = reviewNotice(settled);
  if (visit) return said({ tag, text: visit, tone: settled?.state === 'awaiting_node' ? 'normal' : 'warning', spinning: false });
  if (settled?.state === 'done') {
    return said({ tag, text: `已确认：${settled.decision ? DECISION_LABELS[settled.decision] : '已完成'}，本节点已完成。`, tone: 'muted', spinning: false });
  }
  if (settled?.state === 'returned') return said({ tag: null, text: '已退回，资料回到供应商手里，等他重新提交。', tone: 'muted', spinning: false });
  if (settled?.state === 'node_pending') {
    const why = explain(settled.reason?.code, settled.reason?.message) || '飞书项目没有让本节点完成';
    const decision = settled.decision ? `（${DECISION_LABELS[settled.decision]}）` : '';
    return said({ tag, text: `评审结果${decision}已写入，但本节点还没完成：${/[。！？.!?]$/.test(why) ? why : `${why}。`}请在飞书评审节点办理。`, tone: 'warning', spinning: false });
  }
  if (settled?.state === 'writing' || settled?.state === 'unknown') {
    return said({ tag, text: '上一次确认还没做完。点「再试一次」接着做完，已经写好的不会重写。', tone: 'warning', spinning: false }, retry);
  }
  if (!got.node_began_at) return said({ tag, text: '暂时无法核对这次评审节点的开始时间，请刷新后再确认。', tone: 'warning', spinning: false },
    <Button type="tertiary" onClick={() => void read(true)}>刷新</Button>);

  // A missing decision or two rows sharing a key would change the scope of the signature.
  const keys = got.items?.map(entry => entry.key);
  if (!stale && (!keys || got.overview?.pending !== keys.length || keys.some(key => !key) || new Set(keys).size !== keys.length)) {
    return said({ tag: null, text: '待判断项与本轮资料不一致，请刷新后再评审。', tone: 'warning', spinning: false },
      <Button type="tertiary" onClick={() => void read(true)}>刷新</Button>);
  }

  const failed = settled?.state === 'failed'
    ? `上一次确认没有做成：${explain(settled.reason?.code, settled.reason?.message) || '飞书项目拒绝了这次操作'}`
    : '';
  const alert = (notice || failed) && <Text type={notice ? 'warning' : 'danger'} role="alert">{notice || failed}</Text>;
  const decision = result(keys, draft, stale);
  const lacking = missing(keys, draft, form, stale);
  const choose = (key: string, change: Partial<Choice>) => setDraft(previous => ({
    ...previous, choices: { ...previous.choices, [key]: { ...(previous.choices[key] ?? { stance: null, words: '' }), ...change } },
  }));
  const amend = (id: string, change: Partial<Added>) => setDraft(previous => ({
    ...previous, added: previous.added.map(entry => (entry.id === id ? { ...entry, ...change } : entry)),
  }));

  const roundLabel = stale ? '不认可（待确认）' : `第 ${got.round.number} 轮 · ${decision ? DECISION_LABELS[decision] + '（待确认）' : '尚未签字'}`;
  const confirm = <Button theme="solid" type="primary" block={at === 'full'} disabled={Boolean(lacking) || busy || !decision} loading={busy} onClick={() => void send(false)}>
    {decision ? confirmLabel[decision] : '确认评审'}
  </Button>;
  const conditional = !stale && decision === 'conditional';
  const category = form.category?.type ?? null;
  // The web host owns these popups outside the iframe. Mobile resources use the device's pickers.
  const DatePicker = at === 'web' && Project?.DatePicker;
  const Select = at === 'web' && Project?.Select;
  const setDeadline = (deadline: string) => setDraft(previous => ({ ...previous, deadline }));
  const foot = <div className="ppap-review-foot">
    <div className="ppap-review-result" role="group" aria-label="这一次的整体结果">
      <Text strong>{unresolved ? '签字结果待核实' : roundLabel}</Text>
      {decision && <Text type="tertiary">{forecast(decision, form, stale, got.personal_confirmation)}</Text>}
      {lacking && (!stale || draft.note.trim()) && <Text type={decision ? 'warning' : 'tertiary'}>{lacking}</Text>}
    </div>
    {conditional && category === 'select' && <RadioGroup aria-label="条件认可的分类" value={draft.category || undefined} disabled={locked}
      onChange={event => setDraft(previous => ({ ...previous, category: String(event.target.value) }))}>
      {(form.category?.options ?? []).map(option => <Radio key={option.value} value={option.value}>{option.label}</Radio>)}
    </RadioGroup>}
    {conditional && category === 'text' && <Input aria-label="条件认可的分类" placeholder="条件认可的分类" value={draft.category} maxLength={WORDS_LIMIT} disabled={locked}
      className="ppap-category" onChange={value => setDraft(previous => ({ ...previous, category: value }))} />}
    {conditional && form.deadline && <label className="ppap-deadline">
      <Text>截止日期</Text>
      {DatePicker
        ? <DatePicker format="yyyy-MM-dd" placeholder="选择日期" disabled={locked} showClear inputReadOnly
            value={draft.deadline ? new Date(`${draft.deadline}T00:00:00`) : undefined}
            onChange={(_, date) => setDeadline(date ?? '')} onClear={() => setDeadline('')} />
        : <input type="date" disabled={locked} value={draft.deadline} onChange={e => setDeadline(e.target.value)} />}
    </label>}
    {at !== 'full' && confirm}
  </div>;
  // On a phone the result and 「确认」 stay in the bar at the bottom of the screen, whatever the list's length.
  const bar = at === 'full' ? <>{foot}{confirm}</> : null;

  if (stale) {
    const body = <>
      <Head shown={{ tag: null, text: notice || STALE, tone: 'normal', spinning: false }} behind={behind} />
      {!notice && alert}
      <TextArea autosize rows={2} maxLength={WORDS_LIMIT} aria-label="给供应商的话" placeholder="退回原因（必填）" value={draft.note} disabled={locked}
        onChange={value => setDraft(previous => ({ ...previous, note: value }))} />
      {at !== 'full' && foot}
    </>;
    return <Frame at={at} action={bar}>{body}</Frame>;
  }

  const groups = byFile(got.items, got.input_files);
  const { audited } = got.overview;
  const pending = keys.filter(key => !draft.choices[key]?.stance).length;
  const first = `第 ${got.round.number} 轮${got.round.released ? '经人工放行递交，' : ''}已审 ${audited} 份文件，`;
  const head: Line = {
    tag, tone: 'normal', spinning: false,
    text: pending < keys.length
      ? `${first}已表态 ${keys.length - pending} / ${keys.length} 项。`
      : pending > 0
        ? `${first}${got.round.released ? '预审没过的和待判断的共' : '有'} ${pending} 项待你判断。`
        : `${first}没有要你判断的项。`,
  };

  const unaudited = got.unaudited_fields.length > 0 && <div className="ppap-review-note" role="group" aria-label="系统没审的栏">
    <Text strong>以下资料未经系统审核，请你核对</Text>
    {got.unaudited_fields.map(field => <Tag key={field.name} color="white">{field.name} · {field.count} 份</Tag>)}
  </div>;

  const previous = got.previous_rejected;
  const before = `上一轮你不认可的 ${previous.length} 项`;
  // As written then, side by side with nothing: PPAP does not say whether any of it was fixed.
  const earlier = previous.length > 0 && <Collapse>
    <Collapse.Panel itemKey="previous" header={<Text strong>{before}</Text>}>
      <List size="small" split aria-label={before} dataSource={previous} renderItem={(entry: ReviewRead['previous_rejected'][number]) => <List.Item main={<div className="ppap-item">
        <Paragraph style={{ margin: 0 }} type="tertiary">{entry.text}</Paragraph>
        <Paragraph style={{ margin: 0 }}>{`你写的：${entry.words}`}</Paragraph>
      </div>} />} />
    </Collapse.Panel>
  </Collapse>;

  const items = got.items.length > 0 && <div className="ppap-item-list ppap-judgments" role="group" aria-label="待你表态的项">
    <Collapse defaultActiveKey={groups.map(group => group.key)}>
      {groups.map(group => <Collapse.Panel key={group.key} itemKey={group.key} header={<GroupTitle group={group} />}>
        <List size="small" split dataSource={group.items} renderItem={(entry: ReviewItem) =>
          <List.Item main={<div className="ppap-judgment">
            <div className="ppap-item">
              <Text type="secondary">{named(entry)}{entry.location && ` · ${entry.location}`}</Text>
              <Paragraph style={{ margin: 0 }}>{entry.text}</Paragraph>
            </div>
            <StanceInput name={named(entry)} choice={draft.choices[entry.key]} disabled={locked} onChange={change => choose(entry.key, change)} />
          </div>} />} />
      </Collapse.Panel>)}
    </Collapse>
  </div>;

  const fields = form.fields ?? [];
  const own = draft.added.map((entry, index) => <div key={entry.id} ref={focusAdded} className="ppap-added" role="group" aria-label={`你补的第 ${index + 1} 项`}>
    <TextArea autosize rows={1} maxLength={WORDS_LIMIT} aria-label="补的内容" placeholder="写下你要补的问题或要求" value={entry.text} disabled={locked}
      onChange={value => amend(entry.id, { text: value })} />
    <div className="ppap-added-row">
      {fields.length > 0 && <label className="ppap-field-choice">
        <Text>所在的栏</Text>
        {Select
          ? <Select placeholder="可不选" showClear filter disabled={locked} value={entry.field_key ?? undefined}
              optionList={fields.map(field => ({ value: field.field_key, label: field.name }))}
              onClear={() => amend(entry.id, { field_key: null })}
              onChange={value => amend(entry.id, { field_key: typeof value === 'string' ? value : null })} />
          : <select disabled={locked} value={entry.field_key ?? ''} onChange={e => amend(entry.id, { field_key: e.target.value || null })}>
              <option value="">可不选</option>
              {fields.map(field => <option key={field.field_key} value={field.field_key}>{field.name}</option>)}
            </select>}
      </label>}
      <StanceInput name={`你补的第 ${index + 1} 项`} choice={entry} disabled={locked} onChange={change => amend(entry.id, change)} />
      <Button theme="borderless" type="tertiary" size="small" disabled={locked}
        onClick={() => setDraft(previous => ({ ...previous, added: previous.added.filter(other => other.id !== entry.id) }))}>删掉</Button>
    </div>
  </div>);
  const add = draft.added.length < ADDED_LIMIT && <div>
    <Button theme="light" type="tertiary" size="small" disabled={locked}
      onClick={() => {
        const entry = { id: `own-${++added.current}`, text: '', field_key: null, stance: null, words: '' };
        setDraft(previous => ({ ...previous, added: [...previous.added, entry] }));
      }}>
      补一项
    </Button>
  </div>;

  const body = <div ref={panel} className="ppap-review-body">
    {got.input_files && <Collapse>
      <Collapse.Panel itemKey="inputs" header="本轮文件">
        <div>
          <Text strong>已审核</Text>
          <ul>{got.input_files.audited.map((name, i) => <li key={i}>{name}</li>)}</ul>
          {got.input_files.references.length > 0 && <>
            <Text strong>仅用于比对</Text>
            <ul>{got.input_files.references.map((name, i) => <li key={i}>{name}</li>)}</ul>
          </>}
        </div>
      </Collapse.Panel>
    </Collapse>}
    {unaudited}
    {items}
    {own}
    {add}
    {earlier}
  </div>;
  return <Frame at={at} action={bar}>
    <Head shown={head} behind={behind} />
    {alert}
    {body}
    {at !== 'full' && foot}
  </Frame>;
}
